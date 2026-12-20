"""Engine cooldowns, request pacing, the stale-result fallback and /v1/health."""

import time
from contextlib import asynccontextmanager

import fakeredis
import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from sift.api.deps import Engine
from sift.api.main import create_app
from sift.api.ratelimit import RateLimiter
from sift.config import Settings
from sift.pipeline.cache import QueryCache
from sift.providers.base import Candidate, ProviderError, QuotaManager
from sift.providers.engine_health import EngineHealth
from sift.providers.searxng import SearXNGProvider

from .conftest import FakeEmbedder, FakeIndex, FakeProvider

SX = "http://searxng:8080/search"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_blocks_cool_down_and_noise_is_ignored():
    clock = Clock()
    h = EngineHealth(cooldown_s=180, clock=clock)
    h.report([["brave", "too many requests"], ["wikidata", "timeout"], ["yahoo", "parsing error"]])
    h.report([["duckduckgo", "CAPTCHA"]])
    assert h.cooling() == ["brave", "duckduckgo"]
    assert h.disabled_param("general") == "brave__general,duckduckgo__general"
    assert h.disabled_param("videos, news") == (
        "brave__videos,brave__news,duckduckgo__videos,duckduckgo__news"
    )
    clock.t += 181
    assert h.cooling() == [] and h.disabled_param("general") is None


def test_repeat_blocks_cool_down_longer_then_reset():
    clock = Clock()
    h = EngineHealth(cooldown_s=100, max_cooldown_s=300, clock=clock)
    spans = []
    for _ in range(4):  # blocked again right after each cooldown ends
        h.report([["brave", "Suspended: too many requests"]])
        spans.append(h.snapshot()["brave"]["retry_in_s"])
        clock.t += spans[-1] + 1
    assert spans == [100, 200, 300, 300]
    clock.t += 1000  # a long healthy stretch resets the count
    h.report([["brave", "too many requests"]])
    assert h.snapshot()["brave"]["strikes"] == 1


@pytest.fixture
async def http():
    async with httpx.AsyncClient() as c:
        yield c


@respx.mock
async def test_searxng_skips_cooling_engines(http):
    route = respx.get(SX).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"url": "https://a.dev", "title": "a"}],
                    "unresponsive_engines": [["duckduckgo", "CAPTCHA"]],
                },
            ),
            httpx.Response(200, json={"results": [{"url": "https://b.dev", "title": "b"}]}),
        ]
    )
    sx = SearXNGProvider(http, "http://searxng:8080", min_gap_s=0)
    await sx.search_category("q", "general", 10)
    assert "disabled_engines" not in route.calls[0].request.url.params
    await sx.search_category("q", "videos", 10)
    assert route.calls[1].request.url.params["disabled_engines"] == "duckduckgo__videos"
    # Slow engines are cut off: general and vertical categories have their own caps.
    assert route.calls[0].request.url.params["timeout_limit"] == "2.0"
    assert route.calls[1].request.url.params["timeout_limit"] == "1.5"


@respx.mock
async def test_searxng_engine_timeout_override(http):
    route = respx.get("http://searxng:8080/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    sx = SearXNGProvider(http, "http://searxng:8080", min_gap_s=0)
    try:
        await sx.search_category("q", "general", 10, engine_timeout=1.2)
    except ProviderError:
        pass  # no results is fine here
    assert route.calls[0].request.url.params["timeout_limit"] == "1.2"


@respx.mock
async def test_searxng_empty_result_names_cooling_engines(http):
    health = EngineHealth()
    health.report([["brave", "too many requests"]])
    respx.get(SX).respond(json={"results": []})
    sx = SearXNGProvider(http, "http://searxng:8080", health=health, min_gap_s=0)
    with pytest.raises(Exception, match="brave \\(cooling down\\)"):
        await sx.search_category("q", "general", 10)


@respx.mock
async def test_searxng_requests_are_spaced(http):
    respx.get(SX).respond(json={"results": [{"url": "https://a.dev", "title": "a"}]})
    sx = SearXNGProvider(http, "http://searxng:8080", min_gap_s=0.05)
    t0 = time.monotonic()
    for _ in range(3):
        await sx.search_category("q", "general", 10)
    assert time.monotonic() - t0 >= 0.1


TEXT = "PostgreSQL jsonb is stored in a decomposed binary format that is faster to process."


@pytest.fixture
def app_client():
    wiki = FakeProvider(
        "wikipedia",
        [
            Candidate(
                "https://en.wikipedia.org/wiki/PostgreSQL",
                "PostgreSQL",
                "s",
                "wikipedia",
                content=TEXT,
            )
        ],
    )

    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        quota = QuotaManager(r, {"wikipedia": (None, "month")})
        app.state.engine = Engine(
            Settings(), [wiki], quota, embedder=FakeEmbedder(), index=FakeIndex()
        )
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        app.state.redis = r
        yield

    with TestClient(create_app(lifespan)) as c:
        c.wiki = wiki
        yield c


def test_empty_live_search_serves_last_good_result(app_client):
    first = app_client.post("/v1/search", json={"query": "jsonb format"}).json()
    assert first["results"] and first["stale"] is False

    # The fresh cache expires, then every source comes back empty.
    async def drop_fresh():
        r = app_client.app.state.redis
        for k in await r.keys("sift:qcache:*"):
            await r.delete(k)

    app_client.portal.call(drop_fresh)
    app_client.wiki.results = []
    again = app_client.post("/v1/search", json={"query": "jsonb format"}).json()
    assert again["stale"] is True and again["stale_age_s"] is not None
    assert again["results"][0]["url"] == first["results"][0]["url"]


def test_empty_with_no_history_stays_empty(app_client):
    app_client.wiki.results = []
    body = app_client.post("/v1/search", json={"query": "never seen"}).json()
    assert body["results"] == [] and body["stale"] is False


def test_health_endpoint(app_client):
    body = app_client.get("/v1/health").json()
    assert body["searxng"] is False and body["providers"] == ["wikipedia"]


def test_health_endpoint_degraded_engines(app_client):
    eng = app_client.app.state.engine
    sx = SearXNGProvider(httpx.AsyncClient(), "http://searxng:8080")
    sx.health.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    eng.fallbacks.append(sx)
    try:
        body = app_client.get("/v1/health").json()
        assert body["engines_degraded"] == ["brave"]
        assert body["engines"]["brave"]["quality"]["window"] == 0
        assert body["engines"]["brave"]["reason"].startswith("quality:")
    finally:
        eng.fallbacks.pop()


def test_engine_quality_lines():
    from sift.cli.sift import engine_quality_lines

    assert engine_quality_lines({"engines_degraded": [], "engines": {}}) == [
        ("engine quality", True, "no engine failing quietly")
    ]
    assert engine_quality_lines(
        {
            "engines_degraded": ["brave"],
            "engines": {
                "brave": {"reason": "quality: 84% broken links", "retry_in_s": 120},
            },
        }
    ) == [("engine brave", False, "quality: 84% broken links, retry in 120s")]


@respx.mock
def test_search_degraded_thin_caches_short_without_stale_and_hits_keep_notes(app_client):
    eng = app_client.app.state.engine
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(500)
    sx = SearXNGProvider(httpx.AsyncClient(), "http://searxng:8080", min_gap_s=0)
    arb = FakeProvider(
        "arbeitnow",
        [Candidate("https://jobs.example/1", "Nurse at Acme", "Vancouver nurse", "arbeitnow")],
    )
    eng.fallbacks.append(sx)
    eng.vertical_providers["arbeitnow"] = arb
    try:
        r = app_client.post(
            "/v1/search",
            json={"query": "nurse vancouver", "vertical": "jobs", "max_results": 20},
        )
        body = r.json()
        assert len(body["results"]) == 1
        assert any("searxng:sites" in n for n in body["degraded_sources"])

        async def check_redis():
            redis = app_client.app.state.redis
            qkeys = await redis.keys("sift:qcache:*")
            skeys = await redis.keys("sift:qstale:*")
            assert len(qkeys) == 1
            assert 0 < await redis.ttl(qkeys[0]) <= 3600
            assert skeys == []

        app_client.portal.call(check_redis)

        # Cache hit returns stored degraded_sources
        hit = app_client.post(
            "/v1/search",
            json={"query": "nurse vancouver", "vertical": "jobs", "max_results": 20},
        ).json()
        assert hit["cache_hit"] is True
        assert hit["degraded_sources"] == body["degraded_sources"]
    finally:
        eng.fallbacks.pop()
        eng.vertical_providers.pop("arbeitnow", None)


def test_search_healthy_and_thin_healthy_cache_normally(app_client):
    # Healthy normal search
    body1 = app_client.post("/v1/search", json={"query": "jsonb format"}).json()
    assert body1["degraded_sources"] == []

    # Thin but healthy (max_results=20, 1 result, no notes) -> normal TTL & stale written
    body2 = app_client.post(
        "/v1/search", json={"query": "jsonb format thin", "max_results": 20}
    ).json()
    assert body2["degraded_sources"] == []
    assert len(body2["results"]) == 1

    async def check_redis():
        redis = app_client.app.state.redis
        qkeys = await redis.keys("sift:qcache:*")
        skeys = await redis.keys("sift:qstale:*")
        assert len(qkeys) == 2 and len(skeys) == 2
        for k in qkeys:
            assert await redis.ttl(k) > 3600

    app_client.portal.call(check_redis)


@respx.mock
def test_search_clears_degraded_on_full_answer_and_health_has_unavailable(app_client):
    eng = app_client.app.state.engine
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    sx = SearXNGProvider(httpx.AsyncClient(), "http://searxng:8080", min_gap_s=0)
    t = [1000.0]
    sx.health = EngineHealth(clock=lambda: t[0])
    for _ in range(3):
        sx.health.report([["ddg", "CAPTCHA"]])
        t[0] += 181.0
    sx.health.report([["ddg", "CAPTCHA"]])
    assert sx.health.chronic() == ["ddg"]

    eng.fallbacks.append(sx)
    try:
        # /v1/health has engines_unavailable
        hbody = app_client.get("/v1/health").json()
        assert hbody["engines_unavailable"] == ["ddg"]

        # Full answer (max_results=5, >=3 results) with only chronic ddg -> degraded_sources == []
        respx.get("http://searxng:8080/search").respond(
            json={
                "results": [
                    {"title": f"R{i}", "url": f"https://ok.example/{i}", "engine": "yahoo"}
                    for i in range(5)
                ],
                "unresponsive_engines": [["ddg", "CAPTCHA"]],
            }
        )
        full = app_client.post(
            "/v1/search", json={"query": "python full", "vertical": "web", "max_results": 5}
        ).json()
        assert full["degraded_sources"] == []

        # Thin answer with non-chronic unresponsive engine -> one "unavailable: ..." note
        respx.get("http://searxng:8080/search").respond(
            json={
                "results": [{"title": "R0", "url": "https://ok.example/0", "engine": "yahoo"}],
                "unresponsive_engines": [["bing", "too many requests"]],
            }
        )
        thin = app_client.post(
            "/v1/search", json={"query": "python thin", "vertical": "web", "max_results": 20}
        ).json()
        assert thin["degraded_sources"] == ["unavailable: bing (too many requests)"]
    finally:
        eng.fallbacks.pop()


@respx.mock
def test_search_vertical_engines_unavailable_and_doubled_prefix_suppression(app_client):
    eng = app_client.app.state.engine
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={"results": [], "unresponsive_engines": [["yahoo", "too many requests"]]}
    )
    sx = SearXNGProvider(httpx.AsyncClient(), "http://searxng:8080", min_gap_s=0)

    class BrokenHNJobs:
        name = "hn_jobs"
        rate_limit = None

        async def search(self, *a, **kw):
            raise ProviderError("hn_jobs: ReadTimeout: ")

    arb = FakeProvider(
        "arbeitnow",
        [Candidate("https://jobs.example/1", "Nurse", "Vancouver", "arbeitnow")],
    )
    eng.fallbacks.append(sx)
    eng.vertical_providers["hn_jobs"] = BrokenHNJobs()
    eng.vertical_providers["arbeitnow"] = arb
    try:
        body = app_client.post(
            "/v1/search",
            json={"query": "nurse vancouver", "vertical": "jobs", "max_results": 20},
        ).json()
        ds = body["degraded_sources"]
        assert sum(n.startswith("unavailable: ") for n in ds) == 1
        assert "searxng:sites: no results (engines unavailable, see unavailable: note)" in ds
        assert "hn_jobs: ReadTimeout" in ds
        assert not any("engines unavailable: " in n for n in ds)
    finally:
        eng.fallbacks.pop()
        eng.vertical_providers.pop("hn_jobs", None)
        eng.vertical_providers.pop("arbeitnow", None)


def test_error_text():
    from sift.providers.base import error_text

    assert error_text("hn_jobs", httpx.ReadTimeout("")) == "hn_jobs: ReadTimeout"
    assert error_text("hn_jobs", httpx.ReadTimeout("boom")) == "hn_jobs: ReadTimeout: boom"

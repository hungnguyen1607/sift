from contextlib import asynccontextmanager

import fakeredis
from fastapi.testclient import TestClient

import sift.api.routes.find as find_route
from sift.api.deps import Engine
from sift.api.main import create_app
from sift.api.ratelimit import RateLimiter
from sift.config import Settings
from sift.pipeline.cache import QueryCache
from sift.pipeline.find.parse import UnknownType
from sift.pipeline.find.run import FindOutcome
from sift.providers.base import QuotaManager


def _client():
    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}))
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    return TestClient(create_app(lifespan))


def test_find_endpoint_returns_strict_results(monkeypatch):
    async def fake(engine, query, **kw):
        assert kw["depth"] == "deep" and kw["max_results"] is None
        return FindOutcome(
            type="person",
            interpreted_as={"type": "person", "company": "Acme"},
            results=[
                {
                    "type": "person",
                    "fields": {
                        "name": "Ada L",
                        "title": None,
                        "company": "Acme",
                        "location": None,
                        "profile_url": "https://x.example",
                        "platform": None,
                    },
                    "confidence": 0.82,
                    "confidence_label": "high",
                    "matched": {"company": True},
                    "evidence": "Ada L · Acme",
                    "sources": ["https://x.example"],
                    "conflicts": {},
                    "seen": "2026-12-17",
                }
            ],
            stats={"candidates": 1, "duplicates_merged": 0, "filtered_out": 0},
        )

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client() as c:
        r = c.post("/v1/find", json={"query": "people @acme", "depth": "deep", "max_results": None})
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "person" and body["results"][0]["fields"]["title"] is None
    assert body["interpreted_as"]["company"] == "Acme"


def test_find_unknown_type_is_422(monkeypatch):
    async def fake(engine, query, **kw):
        raise UnknownType("couldn't tell what kind of thing to find")

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client() as c:
        r = c.post("/v1/find", json={"query": "hello there"})
    assert r.status_code == 422 and "kind of thing" in r.json()["detail"]


def test_cli_find_parses():
    from sift.cli.sift import _parser

    a = _parser().parse_args(
        ["find", "vegan bakeries in osaka", "--depth", "deep", "--all", "--csv", "out.csv"]
    )
    assert (a.command, a.depth, a.all, a.csv, a.type) == ("find", "deep", True, "out.csv", "auto")


def test_find_endpoint_records_degraded_sources_from_vertical_failure():
    class FailingProvider:
        name = "arbeitnow"
        rate_limit = None

        async def search(self, *a, **kw):
            raise RuntimeError("arbeitnow down")

    with _client() as c:
        c.app.state.engine.vertical_providers["arbeitnow"] = FailingProvider()
        r = c.post("/v1/find", json={"query": "nurse vancouver", "type": "job", "depth": "quick"})
    assert r.status_code == 200
    assert "arbeitnow: arbeitnow down" in r.json()["stats"]["degraded_sources"]

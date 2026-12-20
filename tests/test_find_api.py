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


def _person_outcome():
    return FindOutcome(
        type="person",
        interpreted_as={"type": "person"},
        results=[
            {
                "type": "person",
                "fields": {
                    "name": "Ada L",
                    "title": "CTO",
                    "company": "Acme",
                    "location": None,
                    "linkedin": None,
                    "github": None,
                    "website": None,
                    "email": None,
                    "summary": None,
                },
                "confidence": 0.9,
                "confidence_label": "high",
                "matched": {},
                "evidence": None,
                "sources": ["https://acme.com/ada"],
                "conflicts": {},
                "seen": "2026-04-01",
            }
        ],
        stats={},
    )


def _client_with_store(store, **settings_kw):
    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(
            Settings(**settings_kw), [], QuotaManager(r, {}), entity_store=store
        )
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    return TestClient(create_app(lifespan))


def test_find_calls_entity_store_save(monkeypatch):
    calls = []

    class FakeStore:
        async def save(self, t, results):
            calls.append((t.name, len(results)))
            return {"inserted": 1, "updated": 0, "unchanged": 0, "changes": 0, "suppressed": 0}

    async def fake(engine, query, **kw):
        return _person_outcome()

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client_with_store(FakeStore()) as c:
        r = c.post("/v1/find", json={"query": "people at acme"})
    assert r.status_code == 200
    assert calls == [("person", 1)]
    stored = r.json()["stats"]["stored"]
    assert stored["inserted"] == 1
    assert isinstance(stored["ms"], int)


def test_find_skips_entity_store_when_off(monkeypatch):
    async def fake(engine, query, **kw):
        return _person_outcome()

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client() as c:
        r = c.post("/v1/find", json={"query": "people at acme"})
    assert r.status_code == 200
    assert r.json()["stats"]["stored"] == {"off": True}


def test_find_skips_entity_store_when_recording(monkeypatch, tmp_path):
    calls = []

    class FakeStore:
        async def save(self, t, results):
            calls.append(len(results))
            return {"inserted": 1}

    async def fake(engine, query, **kw):
        return _person_outcome()

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client_with_store(FakeStore(), find_record_dir=str(tmp_path)) as c:
        r = c.post("/v1/find", json={"query": "people at acme"})
    assert r.status_code == 200
    assert calls == []
    assert r.json()["stats"]["stored"] == {"off": True}


def test_find_succeeds_when_entity_store_errors(monkeypatch):
    class BrokenStore:
        async def save(self, t, results):
            raise RuntimeError("db down")

    async def fake(engine, query, **kw):
        return _person_outcome()

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client_with_store(BrokenStore()) as c:
        r = c.post("/v1/find", json={"query": "people at acme"})
    assert r.status_code == 200
    stored = r.json()["stats"]["stored"]
    assert "db down" in stored["error"]
    assert isinstance(stored["ms"], int)


def test_find_uses_known_companies_and_survives_error(monkeypatch):
    seen_known = []

    class KnownStore:
        async def known_companies(self):
            return {"helsing": "Helsing"}

        async def save(self, t, results):
            return {"new": 0}

    async def fake(engine, query, **kw):
        seen_known.append(kw.get("known_companies"))
        return FindOutcome(
            type="job",
            interpreted_as={"type": "job", "company": "Helsing", "company_from": "known"},
            results=[],
            stats={},
        )

    monkeypatch.setattr(find_route, "run_find", fake)
    with _client_with_store(KnownStore()) as c:
        r = c.post("/v1/find", json={"query": "helsing software engineer", "type": "job"})
    assert r.status_code == 200
    assert seen_known == [{"helsing": "Helsing"}]
    assert r.json()["interpreted_as"]["company"] == "Helsing"
    assert r.json()["interpreted_as"]["company_from"] == "known"

    class BrokenKnownStore:
        async def known_companies(self):
            raise RuntimeError("known failed")

        async def save(self, t, results):
            return {"new": 0}

    with _client_with_store(BrokenKnownStore()) as c:
        r2 = c.post("/v1/find", json={"query": "helsing software engineer", "type": "job"})
    assert r2.status_code == 200


def test_find_remembers_ats_boards_and_survives_error(monkeypatch):
    remembered = []

    class SpyBoards:
        async def remember(self, board, company):
            remembered.append((board.kind, board.slug, company))

    async def fake(engine, query, **kw):
        return FindOutcome(
            type="job",
            interpreted_as={"type": "job", "company": "Helsing"},
            results=[
                {
                    "type": "job",
                    "fields": {"title": "SWE", "company": "Helsing", "location": "Munich"},
                    "confidence": 0.9,
                    "confidence_label": "high",
                    "matched": {},
                    "evidence": None,
                    "sources": ["https://job-boards.greenhouse.io/helsing/jobs/1"],
                    "conflicts": {},
                    "seen": "2026-12-20",
                }
            ],
            stats={},
        )

    monkeypatch.setattr(find_route, "run_find", fake)

    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), ats_boards=SpyBoards())
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    with TestClient(create_app(lifespan)) as c:
        r = c.post("/v1/find", json={"query": "jobs at Helsing", "type": "job"})
    assert r.status_code == 200
    assert remembered == [("greenhouse", "helsing", "Helsing")]

    class BrokenBoards:
        async def remember(self, board, company):
            raise RuntimeError("boom")

    @asynccontextmanager
    async def lifespan_err(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), ats_boards=BrokenBoards())
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    with TestClient(create_app(lifespan_err)) as c:
        r2 = c.post("/v1/find", json={"query": "jobs at Helsing", "type": "job"})
    assert r2.status_code == 200


def test_find_remembers_each_board_once_preferring_non_empty_company(monkeypatch):
    remembered = []

    class SpyBoards:
        async def remember(self, board, company):
            remembered.append((board.kind, board.slug, company))

    async def fake(engine, query, **kw):
        return FindOutcome(
            type="job",
            interpreted_as={"type": "job", "company": "Zoox"},
            results=[
                {
                    "type": "job",
                    "fields": {"title": "A", "company": None},
                    "confidence": 0.9,
                    "confidence_label": "high",
                    "matched": {},
                    "evidence": None,
                    "sources": ["https://jobs.lever.co/zoox/1"],
                    "conflicts": {},
                    "seen": "2026-12-20",
                },
                {
                    "type": "job",
                    "fields": {"title": "B", "company": "Zoox"},
                    "confidence": 0.9,
                    "confidence_label": "high",
                    "matched": {},
                    "evidence": None,
                    "sources": ["https://jobs.lever.co/zoox/2"],
                    "conflicts": {},
                    "seen": "2026-12-20",
                },
                {
                    "type": "job",
                    "fields": {"title": "C", "company": "Zoox"},
                    "confidence": 0.9,
                    "confidence_label": "high",
                    "matched": {},
                    "evidence": None,
                    "sources": ["https://jobs.lever.co/zoox/3"],
                    "conflicts": {},
                    "seen": "2026-12-20",
                },
            ],
            stats={},
        )

    monkeypatch.setattr(find_route, "run_find", fake)

    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), ats_boards=SpyBoards())
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    with TestClient(create_app(lifespan)) as c:
        r = c.post("/v1/find", json={"query": "jobs at Zoox", "type": "job"})
    assert r.status_code == 200
    assert remembered == [("lever", "zoox", "Zoox")]

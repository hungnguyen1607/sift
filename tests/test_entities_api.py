from contextlib import asynccontextmanager
from datetime import UTC, datetime

import fakeredis
from fastapi.testclient import TestClient

from sift.api.deps import Engine
from sift.api.main import create_app
from sift.api.ratelimit import RateLimiter
from sift.config import Settings
from sift.pipeline.cache import QueryCache
from sift.providers.base import QuotaManager


def _client(store):
    @asynccontextmanager
    async def lifespan(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), entity_store=store)
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    return TestClient(create_app(lifespan))


def _now():
    return datetime(2026, 4, 1, 12, 0, tzinfo=UTC)


def test_list_and_get_entity():
    class FakeStore:
        async def search(self, *, type=None, q=None, seen_since=None, limit=50, offset=0):
            assert type == "person"
            assert q == "ada"
            return [
                {
                    "id": 7,
                    "type": "person",
                    "fields": {"name": "Ada L"},
                    "confidence": 0.9,
                    "first_seen": _now(),
                    "last_seen": _now(),
                    "seen_count": 2,
                    "updated_at": _now(),
                }
            ]

        async def get(self, entity_id: int):
            if entity_id != 7:
                return None
            return {
                "id": 7,
                "type": "person",
                "fields": {"name": "Ada L"},
                "confidence": 0.9,
                "first_seen": _now(),
                "last_seen": _now(),
                "seen_count": 2,
                "updated_at": _now(),
                "keys": ["linkedin:adal"],
                "sources": [
                    {"url": "https://acme.com/ada", "first_seen": _now(), "last_seen": _now()}
                ],
                "changes": [],
            }

    with _client(FakeStore()) as c:
        r = c.get("/v1/entities", params={"type": "person", "q": "ada"})
        assert r.status_code == 200
        assert r.json()["count"] == 1
        assert r.json()["results"][0]["id"] == 7

        r2 = c.get("/v1/entities/7")
        assert r2.status_code == 200
        assert r2.json()["keys"] == ["linkedin:adal"]

        r404 = c.get("/v1/entities/999")
        assert r404.status_code == 404


def test_changes_route_not_shadowed_by_entity_id():
    seen_kinds = []

    class FakeStore:
        async def changes(self, *, type=None, since=None, kinds=("change",), limit=100):
            seen_kinds.append(kinds)
            return [
                {
                    "id": 1,
                    "entity_id": 7,
                    "type": "person",
                    "entity_name": "Ada L",
                    "field": "title",
                    "old": "VP",
                    "new": "CTO",
                    "kind": "change",
                    "source": "https://acme.com/ada",
                    "evidence": None,
                    "observed_at": _now(),
                }
            ]

    with _client(FakeStore()) as c:
        r = c.get("/v1/entities/changes", params={"type": "person"})
        r_fills = c.get("/v1/entities/changes", params={"type": "person", "include_fills": "true"})
        r_both = c.get(
            "/v1/entities/changes",
            params={"type": "person", "include_fills": "true", "include_corrections": "true"},
        )
    assert r.status_code == 200
    assert r.json()["count"] == 1
    assert r.json()["changes"][0]["field"] == "title"
    assert r.json()["changes"][0]["kind"] == "change"
    assert r_fills.status_code == 200
    assert r_both.status_code == 200
    assert seen_kinds == [("change",), ("change", "fill"), ("change", "fill", "correction")]


def test_forget_entity():
    calls = []

    class FakeStore:
        async def forget(self, type: str, *, entity_id=None, fields=None):
            calls.append((type, entity_id, fields))
            return {"deleted": 1, "suppressed_keys": 2}

    with _client(FakeStore()) as c:
        bad = c.post("/v1/entities/forget", json={"type": "person"})
        assert bad.status_code == 422

        ok = c.post("/v1/entities/forget", json={"type": "person", "id": 7})
        assert ok.status_code == 200
        assert ok.json() == {"deleted": 1, "suppressed_keys": 2}
    assert calls == [("person", 7, None)]


def test_entities_503_when_disabled():
    with _client(None) as c:
        assert c.get("/v1/entities").status_code == 503
        assert c.get("/v1/entities/changes").status_code == 503
        assert c.get("/v1/entities/1").status_code == 503
        assert c.post("/v1/entities/forget", json={"type": "person", "id": 1}).status_code == 503


def test_health_includes_entity_store():
    class FakeStore:
        async def counts(self):
            return {"entities": 42, "by_type": {"person": 40, "job": 2}}

    with _client(FakeStore()) as c:
        r = c.get("/v1/health")
        assert r.status_code == 200
        assert r.json()["entity_store"] == {
            "enabled": True,
            "entities": 42,
            "by_type": {"person": 40, "job": 2},
        }

    with _client(None) as c_off:
        r_off = c_off.get("/v1/health")
        assert r_off.status_code == 200
        assert r_off.json()["entity_store"] == {"enabled": False}


def test_cli_entities_parser():
    from sift.cli.sift import _parser

    p = _parser()
    a1 = p.parse_args(
        ["entities", "list", "--type", "person", "--q", "ada", "--limit", "10", "--json"]
    )
    assert (a1.command, a1.action, a1.type, a1.q, a1.limit, a1.as_json) == (
        "entities",
        "list",
        "person",
        "ada",
        10,
        True,
    )
    a2 = p.parse_args(["entities", "show", "42"])
    assert (a2.command, a2.action, a2.id) == ("entities", "show", 42)
    a3 = p.parse_args(
        [
            "entities",
            "changes",
            "--type",
            "job",
            "--since",
            "2026-04-01",
            "--include-fills",
            "--include-corrections",
        ]
    )
    assert (a3.command, a3.action, a3.type, a3.since, a3.include_fills, a3.include_corrections) == (
        "entities",
        "changes",
        "job",
        "2026-04-01",
        True,
        True,
    )
    a4 = p.parse_args(["entities", "forget", "person", "--id", "7"])
    assert (a4.command, a4.action, a4.type, a4.id) == ("entities", "forget", "person", 7)


def test_health_includes_ats():
    class FakeBoards:
        async def count(self):
            return 7

        async def count_missing(self):
            return 2

    class BrokenBoards:
        async def count(self):
            raise RuntimeError("db err")

    @asynccontextmanager
    async def lifespan_ok(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), ats_boards=FakeBoards())
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    @asynccontextmanager
    async def lifespan_err(app):
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        app.state.engine = Engine(Settings(), [], QuotaManager(r, {}), ats_boards=BrokenBoards())
        app.state.query_cache = QueryCache(r)
        app.state.rate_limiter = RateLimiter(r)
        yield

    with TestClient(create_app(lifespan_ok)) as c:
        r = c.get("/v1/health")
        assert r.status_code == 200
        assert r.json()["ats"] == {"boards": 7, "missing": 2}

    with _client(None) as c_off:
        r_off = c_off.get("/v1/health")
        assert r_off.status_code == 200
        assert r_off.json()["ats"] == {"off": True}

    with TestClient(create_app(lifespan_err)) as c_err:
        r_err = c_err.get("/v1/health")
        assert r_err.status_code == 200
        assert "db err" in r_err.json()["ats"]["error"]

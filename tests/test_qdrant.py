from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from sift.config import Settings
from sift.index.qdrant import (
    PgVectorStore,
    QdrantStore,
    VectorHit,
    VectorStoreUnavailable,
    make_vector_store,
    start_vector_store,
    vector_payload,
)
from sift.index.reconcile import reconcile_vectors
from sift.index.search import LocalIndex
from sift.index.vectors import to_pg
from sift.pipeline.candidates import normalize_url
from sift.pipeline.embed import DIM


def _unit_vec(hot: int, dim: int = DIM) -> list[float]:
    v = [0.0] * dim
    v[hot] = 1.0
    return v


class _FakeConn:
    def __init__(self, fts_ids: list[int], rows_by_id: dict[int, dict]):
        self.fts_ids = fts_ids
        self.rows_by_id = rows_by_id

    async def fetch(self, sql: str, *args):
        if "websearch_to_tsquery" in sql:
            return [{"id": pid} for pid in self.fts_ids]
        if "ps.id = ANY" in sql:
            wanted = args[0]
            return [self.rows_by_id[pid] for pid in wanted if pid in self.rows_by_id]
        raise AssertionError(f"unexpected SQL: {sql}")


class _FakePool:
    def __init__(self, fts_ids: list[int], rows_by_id: dict[int, dict]):
        self.conn = _FakeConn(fts_ids, rows_by_id)

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def _row(pid: int, url: str, text: str) -> dict:
    return {
        "id": pid,
        "content": text,
        "char_start": 0,
        "char_end": len(text),
        "heading": None,
        "emb": to_pg(_unit_vec(0)),
        "url": url,
        "url_norm": normalize_url(url),
        "title": f"Title {pid}",
        "source": "docs",
        "published": datetime(2026, 1, 1, tzinfo=UTC),
        "updated": None,
    }


async def test_qdrant_store_upsert_search_and_delete():
    client = AsyncQdrantClient(":memory:")
    store = QdrantStore(client, owns_client=True)
    try:
        await store.upsert(
            [1, 2, 3],
            [_unit_vec(0), _unit_vec(1), _unit_vec(0)],
            payloads=[
                {"page_id": 10, "source": "a", "published": None},
                {"page_id": 20, "source": "b", "published": None},
                {"page_id": 10, "source": "a", "published": None},
            ],
        )
        hits = await store.search(_unit_vec(0), limit=5)
        assert {h.id for h in hits[:2]} == {1, 3}
        assert hits[0].score > hits[-1].score

        await store.delete_by_page_ids([10])
        after = await store.search(_unit_vec(0), limit=5)
        assert [h.id for h in after] == [2]
    finally:
        await store.close()


async def test_qdrant_store_widens_hnsw_ef():
    client = AsyncQdrantClient(":memory:")
    store = QdrantStore(client, owns_client=True)
    try:
        ids = list(range(1, 61))
        vecs = [_unit_vec(i % DIM) for i in ids]
        await store.upsert(ids, vecs)
        hits = await store.search(_unit_vec(1), limit=60)
        assert len(hits) == 60
    finally:
        await store.close()


async def test_make_vector_store():
    assert isinstance(make_vector_store(Settings(vector_store="pgvector")), PgVectorStore)
    qs = make_vector_store(Settings(vector_store="qdrant", qdrant_url="http://localhost:6333"))
    try:
        assert isinstance(qs, QdrantStore)
    finally:
        await qs.close()
    with pytest.raises(ValueError, match="unknown vector_store"):
        make_vector_store(Settings(vector_store="bogus"))


async def test_hybrid_rrf_fusion_matches_sql_formula():
    # FTS ranks: 10 (r=1), 20 (r=2), 30 (r=3)
    # Vec ranks: 20 (r=1), 40 (r=2), 10 (r=3)
    # RRF: 20 -> 1/62 + 1/61; 10 -> 1/61 + 1/63; 40 -> 1/62; 30 -> 1/63
    rows = {
        10: _row(10, "https://a.dev/10", "passage 10"),
        20: _row(20, "https://a.dev/20", "passage 20"),
        30: _row(30, "https://a.dev/30", "passage 30"),
        40: _row(40, "https://a.dev/40", "passage 40"),
    }

    class _StubStore:
        async def search(self, query_vec, limit):
            return [VectorHit(20, 0.95), VectorHit(40, 0.90), VectorHit(10, 0.85)]

    idx = LocalIndex(_FakePool([10, 20, 30], rows), vector_store=_StubStore())
    passages = await idx.search("test", _unit_vec(0), limit=10)
    assert [p.text for p in passages] == [
        "passage 20",
        "passage 10",
        "passage 40",
        "passage 30",
    ]


async def test_similar_with_qdrant_dedupes_pages_and_excludes():
    rows = {
        1: _row(1, "https://a.dev/excluded", "excluded"),
        2: _row(2, "https://a.dev/same", "best on same"),
        3: _row(3, "https://a.dev/same", "worse on same"),
        4: _row(4, "https://a.dev/other", "other"),
    }

    class _StubStore:
        async def search(self, query_vec, limit):
            return [
                VectorHit(1, 0.99),
                VectorHit(2, 0.95),
                VectorHit(3, 0.90),
                VectorHit(4, 0.85),
            ]

    idx = LocalIndex(_FakePool([], rows), vector_store=_StubStore())
    hits = await idx.similar(_unit_vec(0), limit=10, exclude_urls=["https://a.dev/excluded"])
    assert [(h.passage.text, h.score) for h in hits] == [
        ("best on same", 0.95),
        ("other", 0.85),
    ]


def test_cli_migrate_vectors_parses():
    from sift.cli.sift import _parser

    args = _parser().parse_args(
        ["index", "migrate-vectors", "--to", "qdrant", "--batch-size", "5000"]
    )
    assert (args.command, args.action, args.to, args.batch_size) == (
        "index",
        "migrate-vectors",
        "qdrant",
        5000,
    )
    a = _parser().parse_args(["index", "migrate-vectors", "--to", "qdrant", "--drop-pg-index"])
    assert a.drop_pg_index is True
    assert _parser().parse_args(["index", "migrate-vectors", "--to", "pgvector"]).to == "pgvector"


# ------------------------------------------------------ outages (bug-fix T1)


class _FlakyClient:
    """Stands in for AsyncQdrantClient: every call raises `error` until it's cleared."""

    def __init__(self, error=None):
        self.error = error

    async def _maybe_fail(self):
        if self.error is not None:
            raise self.error

    async def collection_exists(self, name):
        await self._maybe_fail()
        return True

    async def query_points(self, **kw):
        await self._maybe_fail()
        return SimpleNamespace(points=[])

    async def close(self):
        pass


def _refused():
    return ResponseHandlingException(httpx.ConnectError("connection refused"))


def _http_error(status):
    return UnexpectedResponse(
        status_code=status, reason_phrase="x", content=b"", headers=httpx.Headers()
    )


async def test_connection_error_becomes_unavailable():
    store = QdrantStore(_FlakyClient(_refused()))
    with pytest.raises(VectorStoreUnavailable):
        await store.search(_unit_vec(0), limit=5)
    assert store.healthy is False
    assert "ResponseHandlingException" in store.last_error


async def test_timeout_becomes_unavailable():
    store = QdrantStore(_FlakyClient(TimeoutError()))
    with pytest.raises(VectorStoreUnavailable):
        await store.ensure_ready()
    assert store.healthy is False


async def test_server_errors_become_unavailable():
    for status in (500, 503, 429):
        store = QdrantStore(_FlakyClient(_http_error(status)))
        with pytest.raises(VectorStoreUnavailable):
            await store.ensure_ready()


async def test_client_errors_are_not_hidden():
    store = QdrantStore(_FlakyClient(_http_error(400)))
    with pytest.raises(UnexpectedResponse):
        await store.ensure_ready()
    assert store.healthy is True


async def test_check_reports_and_recovers():
    client = _FlakyClient(_refused())
    store = QdrantStore(client)
    assert await store.check(timeout=1.0) is False
    assert store.healthy is False
    client.error = None
    assert await store.check(timeout=1.0) is True
    assert store.healthy is True
    assert store.last_error is None


async def test_start_vector_store_never_raises():
    assert await start_vector_store(QdrantStore(_FlakyClient(_refused()))) is False
    assert await start_vector_store(PgVectorStore()) is True


async def test_make_vector_store_makes_no_network_calls(monkeypatch):
    sent = []

    def record_sync(self, request, *a, **k):
        sent.append(str(request.url))
        raise httpx.ConnectError("blocked in test")

    async def record_async(self, request, *a, **k):
        sent.append(str(request.url))
        raise httpx.ConnectError("blocked in test")

    monkeypatch.setattr(httpx.Client, "send", record_sync)
    monkeypatch.setattr(httpx.AsyncClient, "send", record_async)
    store = make_vector_store(
        Settings(vector_store="qdrant", qdrant_url="http://qdrant.invalid:6333")
    )
    assert isinstance(store, QdrantStore)
    await store.close()
    assert sent == []


def test_vector_payload_shape():
    assert vector_payload(7, "docs", datetime(2026, 1, 1, tzinfo=UTC)) == {
        "page_id": 7,
        "source": "docs",
        "published": "2026-01-01T00:00:00+00:00",
    }
    assert vector_payload(7, None, None) == {"page_id": 7, "source": None, "published": None}


# --------------------------------------------- degraded search (bug-fix T3)


async def test_hybrid_falls_back_to_keywords_when_store_down():
    from .conftest import DownStore

    rows = {i: _row(i, f"https://a.dev/{i}", f"passage {i}") for i in (10, 20, 30)}
    idx = LocalIndex(_FakePool([10, 20, 30], rows), vector_store=DownStore())
    passages = await idx.search("test", _unit_vec(0), limit=10)
    assert [p.text for p in passages] == ["passage 10", "passage 20", "passage 30"]


async def test_similar_returns_empty_when_store_down():
    from .conftest import DownStore

    idx = LocalIndex(_FakePool([], {}), vector_store=DownStore())
    assert await idx.similar(_unit_vec(0), limit=10) == []


async def test_real_bugs_are_not_swallowed():
    class _BrokenStore:
        async def search(self, query_vec, limit):
            raise ValueError("wrong vector size")

    rows = {10: _row(10, "https://a.dev/10", "p")}
    idx = LocalIndex(_FakePool([10], rows), vector_store=_BrokenStore())
    with pytest.raises(ValueError):
        await idx.search("test", _unit_vec(0), limit=10)


# ------------------------------------------------- consistency with Postgres


class _RecordingStore(QdrantStore):
    """A QdrantStore (so isinstance checks treat it as a real store) that records
    calls and can be told to fail."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.deleted: list[list[int]] = []
        self.upserted: list[list[int]] = []

    async def delete_by_page_ids(self, page_ids):
        self.deleted.append(list(page_ids))

    async def upsert(self, ids, vectors, payloads=None):
        if self.fail:
            raise ConnectionError("qdrant is down")
        self.upserted.append(list(ids))


class _TxConn:
    """Enough of an asyncpg connection for write_page; records how the
    transaction ended (committed, or rolled back by an exception)."""

    def __init__(self):
        self.outcome = None

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                conn.outcome = "rolled back" if exc_type else "committed"
                return False

        return _Tx()

    async def fetchval(self, sql, *args):
        return 7  # page id

    async def execute(self, sql, *args):
        return None

    async def fetch(self, sql, *args):
        return [{"id": 100 + i} for i in range(len(args[1]))]  # passage ids


def _page_and_spans():
    from sift.pipeline.chunk import chunk
    from sift.pipeline.models import Page

    page = Page("https://a.dev/p", "P", "Some text about asyncio. " * 40, "docs")
    spans = chunk(page.text)
    return page, spans, [_unit_vec(0) for _ in spans]


async def test_write_page_rolls_back_postgres_when_vector_store_fails():
    from sift.index.writer import write_page

    conn = _TxConn()
    page, spans, vecs = _page_and_spans()
    with pytest.raises(ConnectionError):
        await write_page(conn, page, spans, vecs, vector_store=_RecordingStore(fail=True))
    # Rolled back, so the job's retry rewrites the page instead of `unchanged()` skipping it.
    assert conn.outcome == "rolled back"


async def test_write_page_syncs_store_inside_transaction():
    from sift.index.writer import write_page

    conn = _TxConn()
    store = _RecordingStore()
    page, spans, vecs = _page_and_spans()
    await write_page(conn, page, spans, vecs, vector_store=store)
    assert conn.outcome == "committed"
    assert store.deleted == [[7]]  # old points for the page go first
    assert store.upserted == [[100 + i for i in range(len(spans))]]


class _PrunePool:
    """Pool stand-in for refresh_index: one stale page, which no longer fetches."""

    def __init__(self):
        self.outcome = None
        self.conn = _PruneConn(self)

    async def fetch(self, sql, *args):
        assert sql.startswith("SELECT")
        return [{"url": "https://a.dev/gone", "url_norm": "https://a.dev/gone", "source": "d"}]

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


class _PruneConn:
    def __init__(self, pool):
        self.pool = pool

    def transaction(self):
        pool = self.pool

        @asynccontextmanager
        async def tx():
            try:
                yield
            except BaseException:
                pool.outcome = "rolled back"
                raise
            pool.outcome = "committed"

        return tx()

    async def fetch(self, sql, *args):
        assert "DELETE FROM pages" in sql and "RETURNING id" in sql
        return [{"id": 42}]


class _NoPages:
    async def crawl(self, seeds, *, scope=None, follow_links=True):
        return
        yield


async def _never_enqueue(kind, payload):
    raise AssertionError("nothing should be queued")


async def _prune(pool, store):
    from sift.seeds.ingest import refresh_index

    return await refresh_index(
        pool,
        _NoPages(),
        enqueue=_never_enqueue,
        older_than_days=1,
        limit=10,
        min_words=10,
        prune=True,
        vector_store=store,
    )


async def test_refresh_prune_deletes_vectors_too():
    pool, store = _PrunePool(), _RecordingStore()
    report = await _prune(pool, store)
    assert report.gone == 1
    assert store.deleted == [[42]]
    assert pool.outcome == "committed"


async def test_refresh_prune_rolls_back_when_store_down():
    from .conftest import DownStore

    pool = _PrunePool()
    with pytest.raises(VectorStoreUnavailable):
        await _prune(pool, DownStore())
    assert pool.outcome == "rolled back"


# ------------------------------------------------------- reconcile (bug-fix T7)


class _ReconcilePool:
    """Postgres stand-in for reconcile: passage id -> (page id, vector)."""

    def __init__(self, passages):
        self.passages = passages

    @asynccontextmanager
    async def acquire(self):
        yield _ReconcileConn(self)

    async def fetch(self, sql, ids):
        return [
            {
                "id": i,
                "page_id": self.passages[i][0],
                "emb": to_pg(self.passages[i][1]),
                "source": "docs",
                "published": None,
            }
            for i in sorted(ids)
            if i in self.passages
        ]


class _ReconcileConn:
    def __init__(self, pool):
        self.pool = pool

    def transaction(self):
        @asynccontextmanager
        async def tx():
            yield

        return tx()

    async def cursor(self, sql):
        ids = sorted(self.pool.passages)

        class _Cursor:
            pos = 0

            async def fetch(self, n):
                chunk = ids[self.pos : self.pos + n]
                self.pos += n
                return [{"id": i} for i in chunk]

        return _Cursor()


async def test_reconcile_finds_and_fixes_missing_and_stale():
    store = QdrantStore(AsyncQdrantClient(":memory:"), owns_client=True)
    try:
        pool = _ReconcilePool({1: (10, _unit_vec(1)), 2: (10, _unit_vec(2)), 3: (20, _unit_vec(3))})
        await store.upsert([2, 3, 4], [_unit_vec(2), _unit_vec(3), _unit_vec(4)])

        dry = await reconcile_vectors(pool, store, fix=False, batch=2)
        assert (dry.postgres, dry.store, dry.missing, dry.stale) == (3, 3, 1, 1)
        assert not dry.in_sync and "dry run" in dry.line()
        assert sorted([i async for i in store.iter_ids()]) == [2, 3, 4]  # unchanged

        fixed = await reconcile_vectors(pool, store, fix=True, batch=2)
        assert (fixed.missing, fixed.stale) == (1, 1)
        assert sorted([i async for i in store.iter_ids()]) == [1, 2, 3]

        again = await reconcile_vectors(pool, store, fix=False)
        assert again.in_sync and "in sync" in again.line()
    finally:
        await store.close()


async def test_reconcile_empty_store_and_empty_postgres():
    store = QdrantStore(AsyncQdrantClient(":memory:"), owns_client=True)
    try:
        report = await reconcile_vectors(_ReconcilePool({}), store, fix=True)
        assert (report.postgres, report.store, report.in_sync) == (0, 0, True)
    finally:
        await store.close()


# ----------------------------------------- Postgres vector index (bug-fix T8)


async def test_check_vector_setup_logs_mismatches(caplog):
    import logging

    from sift.index.maintenance import check_vector_setup

    class _Conn:
        def __init__(self, exists):
            self.exists = exists

        async def fetchval(self, sql, *args):
            return self.exists if "EXISTS" in sql else 50 * 1_048_576

    class _Pool:
        def __init__(self, exists):
            self.conn = _Conn(exists)

        @asynccontextmanager
        async def acquire(self):
            yield self.conn

    with caplog.at_level(logging.INFO, logger="sift.index.maintenance"):
        await check_vector_setup(_Pool(False), Settings(vector_store="pgvector"))
        await check_vector_setup(_Pool(True), Settings(vector_store="qdrant"))
        await check_vector_setup(_Pool(True), Settings(vector_store="pgvector"))  # fine: silent
    assert "vector index is missing" in caplog.text
    assert "--drop-pg-index" in caplog.text and "50 MB" in caplog.text
    assert len(caplog.records) == 2


def test_size_text_never_says_zero():
    from sift.index.maintenance import size_text

    assert size_text(0) == "<1 MB"
    assert size_text(300_000) == "<1 MB"
    assert size_text(50 * 1_048_576) == "50 MB"
    assert size_text(3 * 1024 * 1_048_576) == "3.0 GB"

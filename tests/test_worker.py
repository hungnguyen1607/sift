"""Worker loop: survives vector-store outages and maintenance failures, and
defers (doesn't fail) jobs during an outage."""

import asyncio
from contextlib import asynccontextmanager

import sift.worker.__main__ as worker
from sift.config import Settings
from sift.index.qdrant import PgVectorStore, VectorStoreUnavailable
from sift.worker.queue import Job

from .conftest import DownStore


class _Pool:
    @asynccontextmanager
    async def acquire(self):
        yield object()


async def _noop_evict(conn, max_pages, retention_days, *, vector_store=None):
    return 0


async def _run_serve(store, monkeypatch, *, rounds=1, run_once_result=False, evict=_noop_evict):
    """Run serve() until the sleep helper has been called `rounds` times."""
    stop = asyncio.Event()
    sleeps = []
    calls = {"run_once": 0, "maintain": 0}

    async def fake_sleep(ev, seconds):
        sleeps.append(seconds)
        if len(sleeps) >= rounds:
            stop.set()

    async def fake_run_once(pool, embedder, *, vector_store=None):
        calls["run_once"] += 1
        return run_once_result

    async def fake_queue_maintain(conn):
        calls["maintain"] += 1

    monkeypatch.setattr(worker, "_sleep_or_stop", fake_sleep)
    monkeypatch.setattr(worker, "run_once", fake_run_once)
    monkeypatch.setattr(worker.queue, "maintain", fake_queue_maintain)
    monkeypatch.setattr(worker, "evict_pages", evict)
    await asyncio.wait_for(worker.serve(_Pool(), object(), store, Settings(), stop), timeout=5)
    return calls, sleeps


async def test_serve_pauses_while_store_is_down(monkeypatch):
    calls, sleeps = await _run_serve(DownStore(), monkeypatch, rounds=2)
    assert calls["run_once"] == 0
    assert sleeps == [worker.STORE_DOWN_WAIT_S, worker.STORE_DOWN_WAIT_S]


async def test_serve_runs_jobs_when_store_is_fine(monkeypatch):
    calls, sleeps = await _run_serve(PgVectorStore(), monkeypatch)
    assert calls == {"run_once": 1, "maintain": 1}
    assert sleeps == [worker.IDLE_WAIT_S]


async def test_eviction_outage_does_not_stop_the_worker(monkeypatch):
    async def broken(conn, max_pages, retention_days, *, vector_store=None):
        raise VectorStoreUnavailable("down")

    calls, _ = await _run_serve(PgVectorStore(), monkeypatch, evict=broken)
    assert calls["run_once"] == 1


async def test_unexpected_maintenance_error_does_not_stop_the_worker(monkeypatch):
    async def broken(conn, max_pages, retention_days, *, vector_store=None):
        raise RuntimeError("boom")

    calls, _ = await _run_serve(PgVectorStore(), monkeypatch, evict=broken)
    assert calls["run_once"] == 1


def test_entity_store_settings_defaults():
    s = Settings()
    assert s.entity_store is True
    assert s.entity_store_min_confidence == 0.6
    assert s.entity_retention_days == 180


async def test_entity_purge_error_does_not_stop_maintain(monkeypatch):
    class BrokenStore:
        def __init__(self, pool):
            pass

        async def purge(self, days):
            raise RuntimeError("purge failed")

    import sift.entities.store as store_mod

    monkeypatch.setattr(store_mod, "EntityStore", BrokenStore)
    calls, _ = await _run_serve(PgVectorStore(), monkeypatch)
    assert calls["run_once"] == 1


def _patch_queue(monkeypatch, events, handler):
    job = Job(1, "index_page", {"url": "https://a.dev"}, 1)

    async def claim(conn):
        return job

    async def complete(conn, j):
        events.append("complete")

    async def fail(conn, j, error):
        events.append("fail")

    async def defer(conn, j, error, delay_s=60.0):
        events.append("defer")

    for name, fn in (("claim", claim), ("complete", complete), ("fail", fail), ("defer", defer)):
        monkeypatch.setattr(worker.queue, name, fn)
    monkeypatch.setattr(worker, "index_page", handler)
    monkeypatch.setitem(worker.HANDLERS, "index_page", handler)


async def test_run_once_defers_on_store_outage(monkeypatch):
    events = []

    async def handler(conn, embedder, payload, *, vector_store=None):
        raise VectorStoreUnavailable("down")

    _patch_queue(monkeypatch, events, handler)
    assert await worker.run_once(_Pool(), object()) is True
    assert events == ["defer"]


async def test_run_once_still_fails_other_errors(monkeypatch):
    events = []

    async def handler(conn, embedder, payload, *, vector_store=None):
        raise ValueError("bad page")

    _patch_queue(monkeypatch, events, handler)
    assert await worker.run_once(_Pool(), object()) is True
    assert events == ["fail"]

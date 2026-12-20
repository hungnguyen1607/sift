"""Background worker: python -m sift.worker"""

import asyncio
import logging
import signal
import time

from sift.config import Settings, get_settings
from sift.index.db import create_pool, migrate
from sift.index.maintenance import check_vector_setup, evict_pages
from sift.index.qdrant import (
    VectorStore,
    VectorStoreUnavailable,
    make_vector_store,
    start_vector_store,
)
from sift.pipeline.embed import FastEmbedder
from sift.worker import queue
from sift.worker.jobs import HANDLERS, index_page

log = logging.getLogger("sift.worker")

MAINTAIN_EVERY_S = 60.0
IDLE_WAIT_S = 1.0
# While the vector store is down, re-probe it this often instead of claiming
# jobs: index_page embeds a page (seconds of CPU) before writing it, and that
# write would only be rolled back.
STORE_DOWN_WAIT_S = 5.0


async def run_once(pool, embedder, *, vector_store: VectorStore | None = None) -> bool:
    """Claim and run one job. Returns False when the queue is empty."""
    async with pool.acquire() as conn:
        job = await queue.claim(conn)
        if job is None:
            return False
        handler = HANDLERS.get(job.kind)
        t0 = time.perf_counter()
        try:
            if handler is None:
                raise ValueError(f"unknown job kind {job.kind!r}")
            if handler is index_page:
                result = await handler(conn, embedder, job.payload, vector_store=vector_store)
            else:
                result = await handler(conn, embedder, job.payload)
            await queue.complete(conn, job)
            log.info("job %s %s: %s (%.1fs)", job.id, job.kind, result, time.perf_counter() - t0)
        except VectorStoreUnavailable as e:
            # An outage of a dependency, not a problem with the job: retry it
            # later without using up one of its attempts.
            log.warning("job %s %s deferred: %s", job.id, job.kind, e)
            await queue.defer(conn, job, f"{type(e).__name__}: {e}")
        except Exception as e:
            log.exception("job %s %s failed (attempt %s)", job.id, job.kind, job.attempts)
            await queue.fail(conn, job, f"{type(e).__name__}: {e}")
    return True


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def maintain(pool, settings: Settings, vector_store: VectorStore) -> None:
    """Requeue stuck jobs and evict pages. Never raises: a failure here must not
    stop the worker from processing jobs."""
    try:
        async with pool.acquire() as conn:
            await queue.maintain(conn)
            evicted = await evict_pages(
                conn,
                settings.max_pages,
                settings.page_retention_days,
                vector_store=vector_store,
            )
            if evicted:
                log.info("evicted %s pages (LRU/retention)", evicted)
        from sift.entities.store import EntityStore

        purged = await EntityStore(pool).purge(settings.entity_retention_days)
        if purged:
            log.info("purged %s entities (retention)", purged)
    except VectorStoreUnavailable as e:
        log.warning("eviction postponed, vector store unavailable: %s", e)
    except Exception:
        log.exception("maintenance failed; continuing")


async def serve(
    pool, embedder, vector_store: VectorStore, settings: Settings, stop: asyncio.Event
) -> None:
    """The worker loop, until ``stop`` is set."""
    last_maintain = float("-inf")
    while not stop.is_set():
        if time.monotonic() - last_maintain > MAINTAIN_EVERY_S:
            await maintain(pool, settings, vector_store)
            last_maintain = time.monotonic()
        if not vector_store.healthy and not await vector_store.check():
            await _sleep_or_stop(stop, STORE_DOWN_WAIT_S)
            continue
        if not await run_once(pool, embedder, vector_store=vector_store):
            await _sleep_or_stop(stop, IDLE_WAIT_S)


async def main() -> None:
    settings = get_settings()
    pool = await create_pool(settings.database_url)
    await migrate(pool)
    vector_store = make_vector_store(settings)
    await start_vector_store(vector_store)  # never raises: Qdrant is optional
    await check_vector_setup(pool, settings)
    embedder = FastEmbedder(threads=settings.worker_embed_threads, cache_dir=settings.model_cache)
    await asyncio.to_thread(embedder.warmup)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("worker ready (vector_store=%s)", settings.vector_store)
    try:
        await serve(pool, embedder, vector_store, settings, stop)
    finally:
        await vector_store.close()
        await pool.close()
        embedder.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())

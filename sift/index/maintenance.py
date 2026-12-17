"""Index maintenance: keep the local index bounded by evicting pages that
haven't been used recently (LRU). Runs in the worker; passages cascade."""

from __future__ import annotations

import logging

import asyncpg

from sift.index.qdrant import PgVectorStore, VectorStore

log = logging.getLogger(__name__)

PG_VECTOR_INDEX = "passages_embedding_idx"


async def evict_pages(
    conn: asyncpg.Connection,
    max_pages: int = 0,
    retention_days: int = 0,
    *,
    vector_store: VectorStore | None = None,
) -> int:
    """Delete pages unused for ``retention_days`` and then any beyond
    ``max_pages`` (least-recently-used first). Returns pages deleted.
    ``0`` disables that rule.

    Postgres and the vector store change in one transaction: if the store is
    down, the deletes roll back (eviction simply runs again next time), so no
    vectors are left behind for pages that no longer exist."""
    gone_ids: list[int] = []
    async with conn.transaction():
        if retention_days > 0:
            rows = await conn.fetch(
                """
                DELETE FROM pages
                WHERE last_used_at < now() - make_interval(days => $1)
                RETURNING id
                """,
                retention_days,
            )
            gone_ids.extend(int(r["id"]) for r in rows)
        if max_pages > 0:
            rows = await conn.fetch(
                """
                DELETE FROM pages WHERE id IN (
                    SELECT id FROM pages ORDER BY last_used_at DESC, id DESC OFFSET $1
                )
                RETURNING id
                """,
                max_pages,
            )
            gone_ids.extend(int(r["id"]) for r in rows)
        if gone_ids and vector_store is not None and not isinstance(vector_store, PgVectorStore):
            await vector_store.delete_by_page_ids(gone_ids)
    return len(gone_ids)


async def rebuild_hnsw(pool: asyncpg.Pool) -> None:
    """Drop and rebuild the HNSW index so a large bulk load doesn't insert into
    a live index row by row. Tries a parallel build first; if the container's
    shared memory is too small, falls back to a single-process build."""
    async with pool.acquire() as conn:
        await conn.execute("DROP INDEX IF EXISTS passages_embedding_idx")
        for workers, mem in ((2, "512MB"), (0, "256MB")):
            try:
                await conn.execute(f"SET maintenance_work_mem = '{mem}'")
                await conn.execute(f"SET max_parallel_maintenance_workers = {workers}")
                await conn.execute(
                    "CREATE INDEX passages_embedding_idx ON passages USING hnsw "
                    "(embedding halfvec_cosine_ops)"
                )
                return
            except asyncpg.PostgresError as e:
                log.warning("HNSW build failed (workers=%s, mem=%s): %s", workers, mem, e)
                await conn.execute("DROP INDEX IF EXISTS passages_embedding_idx")
        raise RuntimeError("could not build the HNSW index")


async def pg_vector_index_exists(conn: asyncpg.Connection) -> bool:
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = $1)", PG_VECTOR_INDEX
    )


async def pg_vector_index_size(conn: asyncpg.Connection) -> int:
    """Size of Postgres's vector index in bytes (0 if it doesn't exist)."""
    size = await conn.fetchval("SELECT pg_relation_size(to_regclass($1))", PG_VECTOR_INDEX)
    return int(size or 0)


def size_text(nbytes: int) -> str:
    """'50 MB', '1.2 GB', or '<1 MB' for small indexes (never a misleading '0 MB')."""
    mb = nbytes / 1_048_576
    if mb < 1:
        return "<1 MB"
    if mb < 1024:
        return f"{mb:.0f} MB"
    return f"{mb / 1024:.1f} GB"


async def drop_pg_vector_index(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {PG_VECTOR_INDEX}")


async def check_vector_setup(pool, settings) -> None:
    """Log a warning at startup when Postgres's vector index doesn't fit the
    configured vector store. Never raises."""
    try:
        async with pool.acquire() as conn:
            exists = await pg_vector_index_exists(conn)
            size = await pg_vector_index_size(conn) if exists else 0
    except Exception:
        log.exception("could not check Postgres's vector index")
        return
    if settings.vector_store == "pgvector" and not exists:
        log.error(
            "Postgres vector index is missing; vector search will scan every row. "
            "Rebuild it with: sift index migrate-vectors --to pgvector"
        )
    elif settings.vector_store == "qdrant" and exists:
        log.info(
            "Postgres still keeps its vector index (%s) although Qdrant serves "
            "vector search; free it with: sift index migrate-vectors --to qdrant --drop-pg-index",
            size_text(size),
        )

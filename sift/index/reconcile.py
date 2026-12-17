"""Keep the vector store in step with Postgres, the source of truth.

``reconcile_vectors`` finds passages missing from the store (and copies their
vectors over from Postgres, which keeps every embedding) and stale vectors with
no passage behind them (and deletes them). IDs are compared as sorted int64
arrays, ~8 bytes per passage per side: 5M passages need ~80 MB."""

from __future__ import annotations

from array import array
from dataclasses import dataclass

import numpy as np

from sift.index.qdrant import QdrantStore, vector_payload
from sift.index.vectors import from_pg

BATCH = 10_000


@dataclass(slots=True)
class ReconcileReport:
    postgres: int
    store: int
    missing: int  # in Postgres, not in the store
    stale: int  # in the store, not in Postgres
    fixed: bool

    @property
    def in_sync(self) -> bool:
        return self.missing == 0 and self.stale == 0

    def line(self) -> str:
        if self.in_sync:
            state = "in sync"
        elif self.fixed:
            state = "fixed"
        else:
            state = "differences found (dry run)"
        return (
            f"postgres {self.postgres}  vector store {self.store}  "
            f"missing {self.missing}  stale {self.stale}  {state}"
        )


async def upsert_from_postgres(pool, store: QdrantStore, ids: list[int]) -> int:
    """Copy these passages' vectors from Postgres to the store. Returns how many."""
    if not ids:
        return 0
    rows = await pool.fetch(
        "SELECT ps.id, ps.page_id, ps.embedding::text AS emb, pg.source, pg.published "
        "FROM passages ps JOIN pages pg ON pg.id = ps.page_id "
        "WHERE ps.id = ANY($1::bigint[]) ORDER BY ps.id",
        ids,
    )
    await store.upsert(
        [int(r["id"]) for r in rows],
        [from_pg(r["emb"]) or [] for r in rows],
        payloads=[vector_payload(r["page_id"], r["source"], r["published"]) for r in rows],
    )
    return len(rows)


async def reconcile_vectors(
    pool, store: QdrantStore, *, fix: bool = True, batch: int = BATCH
) -> ReconcileReport:
    """Compare passage IDs in Postgres with point IDs in the store; with ``fix``,
    delete stale points and upsert missing ones. Returns what was found."""
    pg_buf = array("q")
    async with pool.acquire() as conn, conn.transaction():
        cur = await conn.cursor("SELECT id FROM passages ORDER BY id")
        while rows := await cur.fetch(batch):
            pg_buf.extend(int(r["id"]) for r in rows)
    st_buf = array("q")
    async for point_id in store.iter_ids(batch):
        st_buf.append(point_id)
    pg = np.frombuffer(pg_buf, dtype=np.int64)  # already sorted by the query
    st = np.sort(np.frombuffer(st_buf, dtype=np.int64))
    missing = np.setdiff1d(pg, st, assume_unique=True)
    stale = np.setdiff1d(st, pg, assume_unique=True)
    if fix:
        for i in range(0, len(stale), batch):
            await store.delete_ids(stale[i : i + batch].tolist())
        for i in range(0, len(missing), batch):
            await upsert_from_postgres(pool, store, missing[i : i + batch].tolist())
    return ReconcileReport(len(pg), len(st), len(missing), len(stale), fix)

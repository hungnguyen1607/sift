"""Helpers for scripts/qdrant_integration.sh. Runs INSIDE the api container
(it is copied to /tmp/qdrant_it.py) against the throwaway sift_test database
and the compose `qdrant` service. Never points at the real database.

    python /tmp/qdrant_it.py check LABEL        # Postgres vs Qdrant consistency
    python /tmp/qdrant_it.py search-down        # local search with Qdrant unreachable
    python /tmp/qdrant_it.py evict MAX_PAGES    # evict_pages with the Qdrant store
    python /tmp/qdrant_it.py dead-page          # a stale page on a dead site (for prune)
    python /tmp/qdrant_it.py api-probe PORT     # health/search/find_similar over HTTP
    python /tmp/qdrant_it.py count SQL          # print one number from sift_test
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random

DB = "postgresql://sift:sift@postgres:5432/sift_test"
QDRANT = "http://qdrant:6333"
UNREACHABLE = "http://127.0.0.1:1"


def _store(url: str = QDRANT):
    from qdrant_client import AsyncQdrantClient

    from sift.index.qdrant import QdrantStore

    return QdrantStore(
        AsyncQdrantClient(url=url, timeout=3, check_compatibility=False), owns_client=True
    )


async def check(label: str) -> None:
    """Every passage ID in Postgres vs every vector ID in Qdrant."""
    from qdrant_client import AsyncQdrantClient

    from sift.index.db import create_pool
    from sift.index.vectors import from_pg

    pool = await create_pool(DB)
    q = AsyncQdrantClient(url=QDRANT, check_compatibility=False)
    rows = await pool.fetch("SELECT id, page_id FROM passages")
    pg = {int(r["id"]): int(r["page_id"]) for r in rows}
    pages = await pool.fetchval("SELECT count(*) FROM pages")
    qd: dict[int, object] = {}
    if await q.collection_exists("passages"):
        offset = None
        while True:
            pts, offset = await q.scroll("passages", limit=1000, offset=offset, with_payload=True)
            for p in pts:
                qd[int(p.id)] = (p.payload or {}).get("page_id")
            if offset is None:
                break
    both = sorted(set(pg) & set(qd))
    missing = set(pg) - set(qd)
    stale = set(qd) - set(pg)
    wrong_page = [i for i in both if qd[i] != pg[i]]
    bad_vec = 0
    sample = random.sample(both, min(20, len(both)))
    if sample:
        emb = {
            int(r["id"]): from_pg(r["e"])
            for r in await pool.fetch(
                "SELECT id, embedding::text AS e FROM passages WHERE id = ANY($1::bigint[])",
                sample,
            )
        }
        got = {int(p.id): p.vector for p in await q.retrieve("passages", sample, with_vectors=True)}
        for i in sample:
            a, b = emb[i], got[i]
            dot = sum(x * y for x, y in zip(a, b, strict=True))
            norm = (sum(x * x for x in a) ** 0.5) * (sum(x * x for x in b) ** 0.5)
            bad_vec += dot / norm < 0.999
    ok = not (missing or stale or wrong_page or bad_vec)
    print(
        f"[{'OK ' if ok else 'BAD'}] {label:40} pages={pages} pg_passages={len(pg)} "
        f"qdrant_points={len(qd)} missing={len(missing)} stale={len(stale)} "
        f"wrong_page={len(wrong_page)} bad_vectors={bad_vec}/{len(sample)}"
    )
    await q.close()
    await pool.close()


async def search_down() -> None:
    """Local search for 'python' with Qdrant unreachable vs keyword-only."""
    from types import SimpleNamespace

    from sift.index.db import create_pool
    from sift.index.search import LocalIndex
    from sift.pipeline.embed import FastEmbedder
    from sift.pipeline.materialize import _local_search

    pool = await create_pool(DB)
    idx = LocalIndex(pool, vector_store=_store(UNREACHABLE))
    vec = await FastEmbedder(threads=2, cache_dir="/models").embed_query("python")
    engine = SimpleNamespace(index=idx, settings=SimpleNamespace(local_candidates=10))
    got = await _local_search(engine, "python", vec)
    keyword = await idx.search("python", None, 10)
    print(f"SEARCH_DOWN results={len(got)} keyword_only={len(keyword)}")
    await pool.close()


async def evict(max_pages: int) -> None:
    from sift.index.db import create_pool
    from sift.index.maintenance import evict_pages

    pool = await create_pool(DB)
    before = await pool.fetchval("SELECT count(*) FROM pages")
    store = _store()
    error = "none"
    try:
        async with pool.acquire() as conn:
            await evict_pages(conn, max_pages=max_pages, vector_store=store)
    except Exception as e:  # noqa: BLE001 - reported, the shell script decides
        error = type(e).__name__
    after = await pool.fetchval("SELECT count(*) FROM pages")
    print(f"EVICT before={before} after={after} error={error}")
    try:
        await store.close()
    except Exception:  # noqa: BLE001
        pass
    await pool.close()


async def dead_page() -> None:
    from sift.index.db import create_pool
    from sift.index.writer import write_page
    from sift.pipeline.chunk import chunk
    from sift.pipeline.embed import FastEmbedder, embedding_input
    from sift.pipeline.models import Page

    pool = await create_pool(DB)
    store = _store()
    page = Page(
        "https://sift-gone-test.invalid/old-page",
        "Gone",
        "This site no longer exists. " * 60,
        "gone-test",
    )
    spans = chunk(page.text)
    vecs = await FastEmbedder(threads=2, cache_dir="/models").embed_passages(
        [embedding_input(page.title, s.heading, page.text[s.start : s.end]) for s in spans]
    )
    async with pool.acquire() as conn:
        await write_page(conn, page, spans, vecs, vector_store=store)
    await pool.execute(
        "UPDATE pages SET fetched_at = now() - interval '60 days' WHERE source = 'gone-test'"
    )
    print("DEAD_PAGE written")
    await store.close()
    await pool.close()


async def api_probe(port: int) -> None:
    import httpx

    base = f"http://127.0.0.1:{port}"
    out: dict = {}
    async with httpx.AsyncClient(base_url=base, timeout=60) as c:
        try:
            h = await c.get("/v1/health")
            out["health"] = h.status_code
            out["vector_store"] = (h.json().get("vector_store") or {}).get("status")
        except httpx.HTTPError as e:
            out["health"] = f"down ({type(e).__name__})"
            print("API_PROBE " + json.dumps(out))
            return
        r = await c.post(
            "/v1/search", json={"query": "python asyncio", "index_only": True, "max_results": 3}
        )
        out["search"] = r.status_code
        out["search_results"] = len(r.json().get("results", [])) if r.status_code == 200 else 0
        s = await c.post(
            "/v1/find_similar",
            json={
                "url": "https://docs.python.org/3/library/asyncio-task.html",
                "max_results": 3,
                "live": False,
            },
        )
        out["similar"] = s.status_code
    print("API_PROBE " + json.dumps(out))


async def count(sql: str) -> None:
    from sift.index.db import create_pool

    pool = await create_pool(DB)
    print(await pool.fetchval(sql))
    await pool.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").add_argument("label")
    sub.add_parser("search-down")
    sub.add_parser("evict").add_argument("max_pages", type=int)
    sub.add_parser("dead-page")
    sub.add_parser("api-probe").add_argument("port", type=int)
    sub.add_parser("count").add_argument("sql")
    a = ap.parse_args()
    if a.cmd == "check":
        asyncio.run(check(a.label))
    elif a.cmd == "search-down":
        asyncio.run(search_down())
    elif a.cmd == "evict":
        asyncio.run(evict(a.max_pages))
    elif a.cmd == "dead-page":
        asyncio.run(dead_page())
    elif a.cmd == "api-probe":
        asyncio.run(api_probe(a.port))
    elif a.cmd == "count":
        asyncio.run(count(a.sql))


if __name__ == "__main__":
    main()

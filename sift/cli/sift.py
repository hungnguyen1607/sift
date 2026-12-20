"""The `sift` CLI: crawl, index, seed, keys, stats, search and doctor.

Runs inside the container (`docker compose exec api sift …`) where Postgres,
Redis and the API are reachable. `sift search` talks to the HTTP API; the rest
use the database and Redis directly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from sift.api.auth import new_key
from sift.cli.argtypes import non_negative_float, positive_float, positive_int
from sift.config import get_settings
from sift.index.db import create_pool, migrate
from sift.pipeline.candidates import domain_of
from sift.providers.degradation import format_note
from sift.seeds.crawler import Crawler, crawl_client
from sift.seeds.devdocs import SOURCES
from sift.seeds.ingest import (
    FETCH_PER_ACCEPTED,
    CrawlReport,
    crawl_into_index,
    refresh_index,
    sitemap_seeds,
)
from sift.seeds.packs import PACKS
from sift.worker import queue

# Below this many passages `index_only` answers will be thin; `sift doctor` says so.
_THIN_INDEX_PASSAGES = 1000


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sift", description="Sift control CLI")
    sub = p.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed")
    seed_sub = seed.add_subparsers(dest="action", required=True)
    seed_sub.add_parser("list")
    seed_sub.add_parser("status")
    load = seed_sub.add_parser("load")
    load.add_argument("pack")
    load.add_argument("directory", help="local pack directory")

    keys = sub.add_parser("keys")
    keys_sub = keys.add_subparsers(dest="action", required=True)
    keys_sub.add_parser("list")
    kcreate = keys_sub.add_parser("create")
    kcreate.add_argument("--name", required=True)
    krevoke = keys_sub.add_parser("revoke")
    krevoke.add_argument("prefix")

    crawl = sub.add_parser("crawl", help="crawl sites into the local index")
    crawl.add_argument("urls", nargs="*", help="seed URLs (each crawled under its own path)")
    crawl.add_argument("--sitemap", help="crawl the pages a sitemap lists")
    crawl.add_argument("--collection", choices=["devdocs"], help="a curated set of docs sites")
    crawl.add_argument(
        "--scope", help="stay under this URL prefix (default: the seed itself) (live crawls only)"
    )
    crawl.add_argument(
        "--max-pages",
        type=positive_int,
        default=200,
        help="pages to queue (per seed URL or Common Crawl pattern; per source for a collection)",
    )
    crawl.add_argument(
        "--delay", type=float, help="seconds between requests to one host (live crawls only)"
    )
    crawl.add_argument("--source", help="label stored with the pages (default: the site's host)")
    crawl.add_argument(
        "--no-follow", action="store_true", help="fetch only the given URLs (live crawls only)"
    )
    crawl.add_argument("--min-words", type=int, help="drop pages shorter than this")
    crawl.add_argument("--dry-run", action="store_true", help="crawl and report, queue nothing")

    cc = crawl.add_argument_group("Common Crawl (import instead of crawling live)")
    cc.add_argument(
        "--commoncrawl",
        nargs="+",
        metavar="PATTERN",
        help='URL prefixes such as "react.dev/*" "docs.python.org/3/*" "*.rust-lang.org" '
        "(end paths with / or /*)",
    )
    cc.add_argument("--cc-patterns", metavar="FILE", help="file with one PATTERN [LABEL] per line")
    cc.add_argument("--cc-crawls", type=int, default=3, help="merge the newest N monthly crawls")
    cc.add_argument(
        "--cc-crawl",
        action="append",
        metavar="ID",
        help="use this crawl instead (e.g. CC-MAIN-2026-47); repeatable, newest first",
    )
    cc.add_argument("--cc-lang", default="eng", help='keep pages in this language ("" for any)')
    cc.add_argument("--cc-concurrency", type=int, default=6, help="record fetches in flight")
    cc.add_argument(
        "--cc-source",
        choices=["https", "s3"],
        default="https",
        help="https: data.commoncrawl.org (anywhere); s3: signed reads of the bucket "
        "(needs AWS credentials; only from inside AWS us-east-1)",
    )
    cc.add_argument(
        "--cc-rate",
        type=positive_float,
        help="max requests/s to Common Crawl (default 4 for https, 50 for s3)",
    )
    cc.add_argument(
        "--cc-max-wait",
        type=non_negative_float,
        default=20,
        help="minutes to wait out a Common Crawl block before stopping (default 20)",
    )
    cc.add_argument(
        "--cc-refetch",
        action="store_true",
        help="download pages that are already indexed (default: skip them, so re-runs resume)",
    )

    index = sub.add_parser("index", help="maintain the local index")
    index_sub = index.add_subparsers(dest="action", required=True)
    refresh = index_sub.add_parser("refresh", help="re-crawl the stalest indexed pages")
    refresh.add_argument("--older-than-days", type=int, default=30)
    refresh.add_argument("--limit", type=int, default=200, help="pages to re-fetch")
    refresh.add_argument("--delay", type=float, help="seconds between requests to one host")
    refresh.add_argument(
        "--prune",
        action="store_true",
        help="delete pages that no longer fetch cleanly (a transient failure looks the same)",
    )
    mig = index_sub.add_parser("migrate-vectors", help="backfill passage vectors to a vector store")
    mig.add_argument(
        "--to", required=True, choices=["qdrant", "pgvector"], help="target vector store"
    )
    mig.add_argument(
        "--drop-pg-index",
        action="store_true",
        help="with --to qdrant: drop Postgres's vector index after a verified migration",
    )
    mig.add_argument("--batch-size", type=int, default=10_000, help="rows per upsert batch")
    rec = index_sub.add_parser(
        "reconcile-vectors", help="check (and fix) that the vector store matches Postgres"
    )
    rec.add_argument("--dry-run", action="store_true", help="report differences, change nothing")

    jobs = sub.add_parser("jobs", help="inspect and retry background jobs")
    jobs_sub = jobs.add_subparsers(dest="action", required=True)
    jfailed = jobs_sub.add_parser("failed", help="list jobs that failed for good")
    jfailed.add_argument("--limit", type=int, default=20)
    jretry = jobs_sub.add_parser("retry", help="requeue failed jobs")
    jretry.add_argument("--kind", help="only this job kind (e.g. index_page)")
    jretry.add_argument("--dry-run", action="store_true", help="count them, requeue nothing")

    sub.add_parser("stats")

    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--json", action="store_true", dest="as_json")
    search.add_argument("--depth", default="basic")
    search.add_argument("--max-tokens", type=int, default=1500)
    search.add_argument(
        "--index-only", action="store_true", help="answer from the local index only (no live web)"
    )

    similar = sub.add_parser("similar", help="find pages similar to a URL")
    similar.add_argument("url")
    similar.add_argument("--max-results", type=int, default=10)
    similar.add_argument("--no-live", action="store_true", help="index only, no live widening")
    similar.add_argument("--json", action="store_true", dest="as_json")

    find = sub.add_parser("find", help="find any kind of thing; strict, cited table")
    find.add_argument("query")
    find.add_argument(
        "--type",
        default="auto",
        choices=["auto", "person", "job", "product", "place", "event", "paper"],
    )
    find.add_argument(
        "--depth", default="standard", choices=["quick", "standard", "deep", "exhaustive"]
    )
    find.add_argument("--max-results", type=positive_int, default=25)
    find.add_argument("--all", action="store_true", help="return everything found (no max)")
    find.add_argument("--min-confidence", type=float, default=0.0)
    find.add_argument("--csv", metavar="FILE", help="also write the table to a CSV file")
    find.add_argument("--json", action="store_true", dest="as_json")

    ent = sub.add_parser("entities", help="inspect and forget stored entities")
    ent_sub = ent.add_subparsers(dest="action", required=True)
    elist = ent_sub.add_parser("list", help="list or search stored entities")
    elist.add_argument("--type", choices=["person", "job", "product", "place", "event", "paper"])
    elist.add_argument("--q", help="filter by name or title substring")
    elist.add_argument("--limit", type=positive_int, default=50)
    elist.add_argument("--json", action="store_true", dest="as_json")

    eshow = ent_sub.add_parser("show", help="show one entity with sources and change history")
    eshow.add_argument("id", type=int)
    eshow.add_argument("--json", action="store_true", dest="as_json")

    echanges = ent_sub.add_parser("changes", help="list recent entity field changes")
    echanges.add_argument("--type", choices=["person", "job", "product", "place", "event", "paper"])
    echanges.add_argument("--since", help="ISO timestamp or date (e.g. 2026-04-01)")
    echanges.add_argument(
        "--include-fills", action="store_true", help="include initial field fills"
    )
    echanges.add_argument(
        "--include-corrections", action="store_true", help="include parser-fix corrections"
    )
    echanges.add_argument("--limit", type=positive_int, default=100)
    echanges.add_argument("--json", action="store_true", dest="as_json")

    eforget = ent_sub.add_parser("forget", help="delete and suppress an entity")
    eforget.add_argument("type", choices=["person", "job", "product", "place", "event", "paper"])
    eforget.add_argument("--id", type=int)
    eforget.add_argument("--name", help="entity name to match and suppress")
    eforget.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("doctor")
    return p


async def _seed_list() -> None:
    print(f"{'pack':<18} {'passages':<18} description")
    for name, info in PACKS.items():
        print(f"{name:<18} {info['size']:<18} {info['source']}")


async def _seed_status(pool) -> None:
    rows = await pool.fetch(
        "SELECT name, version, passage_count, loaded_at FROM seed_packs ORDER BY name"
    )
    if not rows:
        print("no packs loaded")
        return
    for r in rows:
        print(
            f"{r['name']} v{r['version']}  {r['passage_count']} passages  loaded {r['loaded_at']}"
        )


async def _seed_load(pool, pack: str, directory: str) -> None:
    from sift.index.qdrant import make_vector_store
    from sift.seeds.load import load_pack

    vector_store = make_vector_store(get_settings())
    try:
        result = await load_pack(pool, directory, vector_store=vector_store)
    finally:
        await vector_store.close()
    await pool.execute(
        "INSERT INTO seed_packs (name, version, passage_count) VALUES ($1, 1, $2) "
        "ON CONFLICT (name) DO UPDATE SET version = 1, passage_count = EXCLUDED.passage_count, "
        "loaded_at = now()",
        pack,
        result["passages"],
    )
    print(f"loaded {result['passages']} passages from {directory}")


async def _keys_create(pool, name: str) -> None:
    full, prefix, digest = new_key()
    await pool.execute(
        "INSERT INTO api_keys (name, prefix, key_hash) VALUES ($1, $2, $3)", name, prefix, digest
    )
    print(full)


async def _keys_list(pool) -> None:
    rows = await pool.fetch(
        "SELECT id, name, prefix, created_at, revoked_at, rpm_limit FROM api_keys ORDER BY id"
    )
    for r in rows:
        state = "revoked" if r["revoked_at"] else "active"
        print(f"{r['prefix']}  {r['name']:<20} {state}  rpm={r['rpm_limit']}")


async def _keys_revoke(pool, prefix: str) -> None:
    updated = await pool.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE prefix = $1 AND revoked_at IS NULL", prefix
    )
    print(f"revoked {updated}")


def _enqueue_to(pool):
    async def enqueue(kind: str, payload: dict) -> object:
        return await queue.enqueue(pool, kind, payload)

    return enqueue


def _show(report: CrawlReport) -> None:
    print(f"  {report.line()}", flush=True)


async def _run_job(
    crawler,
    seeds,
    *,
    header,
    scope,
    source,
    follow,
    args,
    enqueue,
    min_words,
    max_pages: int | None = None,
) -> int:
    """One crawl_into_index run with progress and Ctrl-C reporting; returns pages queued."""
    print(header, flush=True)
    report = CrawlReport()
    try:
        await crawl_into_index(
            crawler,
            seeds,
            enqueue=enqueue,
            scope=scope,
            source=source,
            max_pages=args.max_pages if max_pages is None else max_pages,
            min_words=min_words,
            follow_links=follow,
            dry_run=args.dry_run,
            progress=_show,
            report=report,
        )
    except asyncio.CancelledError:  # Ctrl-C: keep what was queued, show the counts
        print(f"interrupted: {report.line()}")
        raise
    _show(report)
    return report.queued


async def _crawl_live(args: argparse.Namespace, settings, enqueue, min_words: int) -> int:
    delay = settings.crawl_delay if args.delay is None else args.delay
    cap = FETCH_PER_ACCEPTED * args.max_pages
    queued = 0

    async with crawl_client(settings) as fetcher:
        # One crawl per (seeds, scope, source label, follow links?).
        if args.collection:
            jobs = [([s["seed"]], s["seed"], s["name"], True) for s in SOURCES]
        elif args.sitemap:
            parts = urlsplit(args.sitemap)
            scope = args.scope or f"{parts.scheme}://{parts.netloc}"
            try:
                seeds = await sitemap_seeds(fetcher, args.sitemap, scope, cap)
            except httpx.HTTPError as e:
                sys.exit(f"could not read the sitemap: {e}")
            jobs = [(seeds, scope, args.source or domain_of(args.sitemap), False)]
        else:
            follow = not args.no_follow
            jobs = [([u], args.scope or u, args.source or domain_of(u), follow) for u in args.urls]

        for seeds, scope, source, follow in jobs:
            if not seeds:
                print(f"{source}: nothing to crawl")
                continue
            queued += await _run_job(
                Crawler(fetcher, delay=delay, max_pages=cap),
                seeds,
                header=f"crawling {source}: {scope}",
                scope=scope,
                source=source,
                follow=follow,
                args=args,
                enqueue=enqueue,
                min_words=min_words,
            )
    return queued


async def _known_urls(pool, pattern: str) -> set[str]:
    """Normalized URLs under ``pattern`` that are already indexed or waiting in
    the job queue, so a re-run doesn't download them again."""
    from sift.pipeline.candidates import normalize_url
    from sift.seeds.commoncrawl import pattern_like, pattern_matches

    rows = await pool.fetch(
        "SELECT url_norm FROM pages WHERE url_norm ILIKE $1", pattern_like(pattern)
    )
    known = {r["url_norm"] for r in rows}
    queued = await pool.fetch(
        "SELECT payload->>'url' AS url FROM jobs "
        "WHERE kind = 'index_page' AND status IN ('queued', 'running')"
    )
    for r in queued:
        if r["url"]:
            norm = normalize_url(r["url"])
            if pattern_matches(pattern, norm):
                known.add(norm)
    return known


def _blocked_report(done: list[str], remaining: list[str], queued: int, reason: str) -> str:
    """What to tell the user when Common Crawl blocks an import."""
    lines = [
        f"stopped: {reason}.",
        f"  imported ({len(done)}): {', '.join(done) or '-'}",
        f"  not finished ({len(remaining)}): {', '.join(remaining) or '-'}",
        f"  {queued} pages were queued in this run and are kept.",
        "Blocks usually lift within an hour. Run the same command again then: pages "
        "already indexed are skipped, so only the rest is downloaded.",
    ]
    return "\n".join(lines)


async def _crawl_commoncrawl(
    args: argparse.Namespace, settings, enqueue, min_words: int, pool
) -> int:
    from sift.seeds.cc_http import discover_crawls, make_cc_client
    from sift.seeds.commoncrawl import (
        CommonCrawlBlocked,
        CommonCrawlError,
        CommonCrawlSource,
        pattern_source,
        read_patterns,
    )

    if args.cc_patterns:
        try:
            jobs = read_patterns(Path(args.cc_patterns))
        except (OSError, ValueError) as e:
            sys.exit(f"could not read {args.cc_patterns}: {e}")
    else:
        jobs = [(p, None) for p in args.commoncrawl]
    if not jobs:
        sys.exit(f"no patterns in {args.cc_patterns} (one PATTERN [LABEL] per line)")
    names = [label or args.source or pattern_source(p) for p, label in jobs]

    try:
        client, data_url = make_cc_client(
            user_agent=settings.user_agent,
            source=args.cc_source,
            rate=args.cc_rate,
            concurrency=args.cc_concurrency,
            max_block_s=args.cc_max_wait * 60,
        )
    except CommonCrawlError as e:
        sys.exit(f"common crawl: {e}")

    queued = 0
    done: list[str] = []
    source = None
    async with client:
        try:
            for (pattern, _label), name in zip(jobs, names, strict=True):
                known = set() if args.cc_refetch else await _known_urls(pool, pattern)
                budget = args.max_pages - len(known)
                if budget <= 0:
                    print(f"skipping {name}: already has {len(known)} pages", flush=True)
                    done.append(name)
                    continue
                if source is None:
                    # Only now, when a site actually needs downloading: a re-run
                    # where every site is done makes no Common Crawl requests.
                    crawls = args.cc_crawl or await discover_crawls(
                        client, args.cc_crawls, data_url=data_url
                    )
                    print(
                        f"common crawl: {', '.join(crawls)} via {data_url} "
                        f"(at most {client.pacer.target:g} requests/s)",
                        flush=True,
                    )
                    source = CommonCrawlSource(
                        client,
                        crawls=crawls,
                        max_pages=FETCH_PER_ACCEPTED * args.max_pages,
                        concurrency=args.cc_concurrency,
                        lang=args.cc_lang or None,
                        data_url=data_url,
                    )
                source.skip_urls = known
                source.max_pages = FETCH_PER_ACCEPTED * budget
                header = f"importing {name}: {pattern}"
                if known:
                    header += f" ({len(known)} already indexed, up to {budget} more)"
                queued += await _run_job(
                    source,
                    [pattern],
                    header=header,
                    scope=None,
                    source=name,
                    follow=False,
                    args=args,
                    enqueue=enqueue,
                    min_words=min_words,
                    max_pages=budget,
                )
                done.append(name)
        except CommonCrawlBlocked as e:
            print(_blocked_report(done, names[len(done) :], queued, str(e)), flush=True)
            sys.exit(3)
        except CommonCrawlError as e:
            sys.exit(f"could not reach Common Crawl: {e}")
    if source is not None and source.stats:
        print("skipped records: " + ", ".join(f"{k} {v}" for k, v in source.stats.most_common()))
    slowed = {k: v for k, v in client.pacer.stats.items() if k != "ok"}
    if slowed:
        print("Common Crawl slowed us down: " + ", ".join(f"{k} {v}x" for k, v in slowed.items()))
    return queued


async def _crawl(pool, args: argparse.Namespace) -> None:
    settings = get_settings()
    min_words = settings.crawl_min_words if args.min_words is None else args.min_words
    enqueue = _enqueue_to(pool)
    if args.commoncrawl or args.cc_patterns:
        queued = await _crawl_commoncrawl(args, settings, enqueue, min_words, pool)
    else:
        queued = await _crawl_live(args, settings, enqueue, min_words)

    if args.dry_run:
        print(f"dry run: {queued} pages would be queued")
    else:
        print(f"queued {queued} pages; the worker embeds them in the background (see `sift stats`)")


async def _index_refresh(pool, args: argparse.Namespace) -> None:
    from sift.index.qdrant import VectorStoreUnavailable, make_vector_store

    settings = get_settings()
    delay = settings.crawl_delay if args.delay is None else args.delay
    vector_store = make_vector_store(settings)
    try:
        async with crawl_client(settings) as fetcher:
            report = await refresh_index(
                pool,
                Crawler(fetcher, delay=delay, max_pages=args.limit),
                enqueue=_enqueue_to(pool),
                older_than_days=args.older_than_days,
                limit=args.limit,
                min_words=settings.crawl_min_words,
                prune=args.prune,
                progress=_show,
                vector_store=vector_store,
            )
    except VectorStoreUnavailable as e:
        sys.exit(f"prune postponed, nothing deleted: vector store unavailable ({e})")
    finally:
        await vector_store.close()
    print(report.line())
    if report.gone:
        note = "and were deleted" if args.prune else "(re-run with --prune to delete them)"
        print(f"{report.gone} pages no longer fetch cleanly {note}")


async def _index_migrate_vectors(pool, args: argparse.Namespace) -> None:
    from sift.index.maintenance import (
        drop_pg_vector_index,
        pg_vector_index_exists,
        pg_vector_index_size,
        rebuild_hnsw,
        size_text,
    )
    from sift.index.qdrant import VectorStoreUnavailable, qdrant_store
    from sift.index.reconcile import reconcile_vectors, upsert_from_postgres

    if args.to == "pgvector":
        print("rebuilding Postgres's vector index (can take a while)...", flush=True)
        await rebuild_hnsw(pool)
        print("done: rebuilt it; set SIFT_VECTOR_STORE=pgvector and restart api and worker")
        return

    store = qdrant_store(get_settings())
    total = 0
    try:
        await store.ensure_ready()
        async with pool.acquire() as conn, conn.transaction():
            cur = await conn.cursor("SELECT id FROM passages ORDER BY id")
            while batch := await cur.fetch(args.batch_size):
                total += await upsert_from_postgres(pool, store, [int(r["id"]) for r in batch])
                print(f"  migrated {total} vectors", flush=True)
        cleaned = await reconcile_vectors(pool, store, fix=True)
        print(f"removed {cleaned.stale} stale vectors")
        verified = await reconcile_vectors(pool, store, fix=False)
    except VectorStoreUnavailable as e:
        sys.exit(f"vector store unavailable: {e}")
    finally:
        await store.close()
    print(f"done: migrated {total} vectors to qdrant; verified: {verified.line()}")
    if not verified.in_sync:
        sys.exit(1)
    if args.drop_pg_index:
        async with pool.acquire() as conn:
            exists = await pg_vector_index_exists(conn)
            size = await pg_vector_index_size(conn) if exists else 0
        if exists:
            await drop_pg_vector_index(pool)
            print(
                f"dropped Postgres's vector index (freed {size_text(size)}); "
                "undo with: sift index migrate-vectors --to pgvector"
            )
        else:
            print("Postgres's vector index was already dropped")


async def _index_reconcile(pool, args: argparse.Namespace) -> None:
    from sift.index.qdrant import VectorStoreUnavailable, qdrant_store
    from sift.index.reconcile import reconcile_vectors

    store = qdrant_store(get_settings())
    try:
        report = await reconcile_vectors(pool, store, fix=not args.dry_run)
    except VectorStoreUnavailable as e:
        sys.exit(f"vector store unavailable: {e}")
    finally:
        await store.close()
    print(report.line())
    if args.dry_run and not report.in_sync:
        sys.exit(1)


async def _jobs_failed(pool, limit: int) -> None:
    rows = await pool.fetch(
        "SELECT id, kind, payload->>'url' AS url, left(last_error, 100) AS error "
        "FROM jobs WHERE status = 'failed' ORDER BY id DESC LIMIT $1",
        limit,
    )
    if not rows:
        print("no failed jobs")
        return
    for r in rows:
        print(f"{r['id']:>8}  {r['kind']:<12} {r['url'] or '-'}")
        print(f"          {r['error'] or ''}")


async def _jobs_retry(pool, kind: str | None, dry_run: bool) -> None:
    where = "status = 'failed'" + (" AND kind = $1" if kind else "")
    params = [kind] if kind else []
    if dry_run:
        n = await pool.fetchval(f"SELECT count(*) FROM jobs WHERE {where}", *params)
        print(f"{n} failed jobs would be requeued")
        return
    rows = await pool.fetch(
        "UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(), "
        f"last_error = NULL, updated_at = now() WHERE {where} RETURNING id",
        *params,
    )
    print(f"requeued {len(rows)} jobs")


async def _stats(pool, redis) -> None:
    pages = await pool.fetchval("SELECT count(*) FROM pages")
    passages = await pool.fetchval("SELECT count(*) FROM passages")
    queued = await pool.fetchval("SELECT count(*) FROM jobs WHERE status = 'queued'")
    running = await pool.fetchval("SELECT count(*) FROM jobs WHERE status = 'running'")
    failed = await pool.fetchval("SELECT count(*) FROM jobs WHERE status = 'failed'")
    lag = await pool.fetchval(
        "SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)::int "
        "FROM jobs WHERE status = 'queued'"
    )
    hits = int(await redis.get("sift:cache:hits") or 0)
    misses = int(await redis.get("sift:cache:misses") or 0)
    print(f"pages:     {pages}")
    print(f"passages:  {passages}")
    print(f"queue:     {queued} queued, {running} running, {failed} failed, oldest {lag}s")
    if failed:
        top = await pool.fetchrow(
            "SELECT left(last_error, 80) AS error, count(*) AS n FROM jobs "
            "WHERE status = 'failed' GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
        )
        print(f"           most common failure ({top['n']}x): {top['error']}")
        print('           list them with "sift jobs failed"; requeue with "sift jobs retry"')
    total = hits + misses
    rate = f"{100 * hits / total:.1f}%" if total else "n/a"
    print(f"cache:     {hits} hits / {misses} misses ({rate})")
    by_source = await pool.fetch(
        "SELECT source, count(*) AS n FROM pages GROUP BY source ORDER BY n DESC LIMIT 10"
    )
    if by_source:
        span = await pool.fetchrow(
            "SELECT min(fetched_at) AS oldest, max(fetched_at) AS newest FROM pages"
        )
        print(f"fetched:   {span['oldest']:%Y-%m-%d} to {span['newest']:%Y-%m-%d}")
        print("by source:")
        for r in by_source:
            print(f"  {r['source']:<24} {r['n']}")


async def _search(
    query: str, depth: str, max_tokens: int, as_json: bool, index_only: bool = False
) -> None:
    base = os.environ.get("SIFT_URL", "http://localhost:8000").rstrip("/")
    body = {"query": query, "search_depth": depth, "max_tokens": max_tokens}
    if index_only:
        body["index_only"] = True
    async with httpx.AsyncClient(base_url=base, timeout=60.0) as client:
        resp = await client.post("/v1/search", json=body)
        resp.raise_for_status()
    data = resp.json()
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    print(f"query: {query}  ({data['response_time']}s, cache_hit={data['cache_hit']})")
    for i, r in enumerate(data["results"], 1):
        print(f"[{i}] {r['title']} — {r['url']}")
        print(f"    {r['content'][:200]}")
    print(f"providers: {', '.join(data['providers_used'])}")


async def _similar(url: str, max_results: int, live: bool, as_json: bool) -> None:
    base = os.environ.get("SIFT_URL", "http://localhost:8000").rstrip("/")
    body = {"url": url, "max_results": max_results, "live": live}
    async with httpx.AsyncClient(base_url=base, timeout=60.0) as client:
        resp = await client.post("/v1/find_similar", json=body)
        if resp.status_code == 422:
            sys.exit(f"sift: {resp.json().get('detail')}")
        resp.raise_for_status()
    data = resp.json()
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    src = data["source"]
    where = "from the index" if src["from_index"] else "fetched"
    print(f"similar to: {src['title']}  ({where}, {data['response_time']}s)")
    for i, r in enumerate(data["results"], 1):
        print(f"[{i}] {r['score']:.2f} {r['origin']:<5} {r['title']} — {r['url']}")
    print(f"{data['index_hits']} from the index, {data['live_hits']} live")


def searxng_age_days(version: str, today: date) -> int | None:
    """Days since a SearXNG version string ('YYYY.M.D+...') was built."""
    m = re.match(r"^\s*(\d{4})\.(\d{1,2})\.(\d{1,2})\b", version or "")
    if not m:
        return None
    try:
        built = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return (today - built).days


def engine_quality_lines(health_json: dict) -> list[tuple[str, bool, str]]:
    """Format ``/v1/health`` degraded-engine entries as doctor check tuples."""
    degraded = health_json.get("engines_degraded") or []
    engines = health_json.get("engines") or {}
    if not degraded:
        return [("engine quality", True, "no engine failing quietly")]
    out: list[tuple[str, bool, str]] = []
    for name in degraded:
        info = engines.get(name) or {}
        reason = info.get("reason") or "quality: degraded"
        retry = info.get("retry_in_s", 0)
        out.append((f"engine {name}", False, f"{reason}, retry in {retry}s"))
    return out


async def _doctor(pool, redis, http) -> None:
    ok = True

    def check(label: str, good: bool, detail: str = "", required: bool = True):
        nonlocal ok
        if required:
            ok = ok and good
        mark = "✓" if good else ("✗" if required else "·")
        print(f"{mark} {label}" + (f"  {detail}" if detail else ""))

    try:
        await pool.fetchval("SELECT 1")
        check("database", True)
    except Exception as e:
        check("database", False, str(e))

    try:
        await redis.ping()
        check("redis", True)
    except Exception as e:
        check("redis", False, str(e))

    settings = get_settings()
    keys = {
        "stackexchange": settings.stackexchange_key,
        "github": settings.github_token,
        "brave": settings.brave_key,
        "tavily": settings.tavily_key,
        "serper": settings.serper_key,
    }
    for name, key in keys.items():
        # Optional: absent keys just mean that source is disabled, not a failure.
        check(
            f"provider key: {name}",
            bool(key),
            "set" if key else "not set (disabled)",
            required=False,
        )

    check(
        "LLM",
        bool(settings.llm_model),
        f"{settings.llm_provider or 'openai'} {settings.llm_model}"
        if settings.llm_model
        else "off (optional)",
        required=False,
    )

    for host in ("https://en.wikipedia.org", "https://api.openalex.org"):
        try:
            await http.get(host, timeout=3.0)
            check(f"outbound: {host}", True)
        except Exception as e:
            check(f"outbound: {host}", False, str(e))

    if settings.searxng_url:
        try:
            resp = await http.get(
                f"{settings.searxng_url}/search",
                params={"q": "test", "format": "json"},
                timeout=5.0,
            )
            check("searxng", resp.status_code == 200, f"{settings.searxng_url}")
            if resp.status_code == 200:
                try:
                    cfg_resp = await http.get(f"{settings.searxng_url}/config", timeout=5.0)
                    ver = str(cfg_resp.json().get("version") or "")
                    age_days = searxng_age_days(ver, date.today())
                except Exception:
                    ver, age_days = "", None
                if age_days is None:
                    check("searxng version", True, "unknown", required=False)
                else:
                    check(
                        "searxng version",
                        age_days <= 14,
                        f"{ver} ({age_days} days old)"
                        + (
                            ""
                            if age_days <= 14
                            else ": engine parsers may be broken; run scripts/update-searxng.sh"
                        ),
                        required=False,
                    )
        except Exception as e:
            check("searxng", False, f"{settings.searxng_url}: {e}")
    else:
        check("searxng", False, "not configured (set SIFT_SEARXNG_URL)")

    api_url = (os.environ.get("SIFT_URL") or "http://127.0.0.1:8000").rstrip("/")
    try:
        h_resp = await http.get(f"{api_url}/v1/health", timeout=3.0)
        if h_resp.status_code == 200:
            for label, ok, detail in engine_quality_lines(h_resp.json()):
                check(label, ok, detail, required=False)
        else:
            check("engine quality", True, "API not reachable; skipped", required=False)
    except Exception:
        check("engine quality", True, "API not reachable; skipped", required=False)

    from sift.index.qdrant import make_vector_store

    store = make_vector_store(settings)
    try:
        reachable = await store.check(timeout=3.0)
    finally:
        await store.close()
    if settings.vector_store == "qdrant":
        check(
            "vector store",
            reachable,
            f"qdrant at {settings.qdrant_url}" + ("" if reachable else f": {store.last_error}"),
        )
    else:
        check("vector store", True, "pgvector (inside Postgres)")

    pages = await pool.fetchval("SELECT count(*) FROM pages")
    passages = await pool.fetchval("SELECT count(*) FROM passages")
    check(
        "local index",
        passages >= _THIN_INDEX_PASSAGES,
        f"{pages} pages / {passages} passages"
        + ("" if passages >= _THIN_INDEX_PASSAGES else " (thin: `sift crawl` fills it)"),
        required=False,
    )

    sys.exit(0 if ok else 1)


async def _find(args: argparse.Namespace) -> None:
    base = os.environ.get("SIFT_URL", "http://localhost:8000").rstrip("/")
    body = {
        "query": args.query,
        "type": args.type,
        "depth": args.depth,
        "max_results": None if args.all else args.max_results,
        "min_confidence": args.min_confidence,
    }
    timeout = None if args.depth in ("deep", "exhaustive") else 120.0
    async with httpx.AsyncClient(base_url=base, timeout=timeout) as client:
        resp = await client.post("/v1/find", json=body)
    if resp.status_code == 422:
        sys.exit(resp.json().get("detail", "couldn't understand the question"))
    resp.raise_for_status()
    data = resp.json()
    if args.as_json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(f"{data['type']}: {json.dumps(data['interpreted_as'])}")
        st = data["stats"]
        print(
            f"{len(data['results'])} results · {st['candidates']} candidates · "
            f"{st['duplicates_merged']} duplicates merged · {st['filtered_out']} filtered · "
            f"{data['response_time']}s"
        )
        msg = format_note(st.get("degraded_sources") or [])
        if msg:
            print(msg)
        for i, r in enumerate(data["results"], 1):
            shown = [str(v) for v in list(r["fields"].values())[:4] if v not in (None, "")]
            print(f"[{i}] {' | '.join(shown)}  ({r['confidence_label']} {r['confidence']})")
            print(f"     {r['sources'][0] if r['sources'] else ''}")
    if args.csv and data["results"]:
        await asyncio.to_thread(_write_find_csv, args.csv, data["results"])
        print(f"wrote {len(data['results'])} rows to {args.csv}")


def _write_find_csv(path: str, results: list[dict]) -> None:
    """One row per result: every field, then confidence, evidence and sources."""
    import csv

    names = list(results[0]["fields"])
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([*names, "confidence", "evidence", "sources"])
        for r in results:
            w.writerow(
                [
                    *(r["fields"][k] for k in names),
                    r["confidence"],
                    r["evidence"] or "",
                    " ".join(r["sources"]),
                ]
            )


async def _entities(pool, args: argparse.Namespace) -> None:
    from datetime import datetime

    from sift.entities.store import EntityStore

    store = EntityStore(pool)
    if args.action == "list":
        rows = await store.search(type=args.type, q=args.q, limit=args.limit)
        if args.as_json:
            print(json.dumps(rows, default=str, indent=2))
            return
        for r in rows:
            label = r["fields"].get("name") or r["fields"].get("title") or "(unnamed)"
            print(
                f"{r['id']}\t{r['type']}\t{label}\tseen={r['seen_count']}\tconf={r['confidence']:.2f}"
            )
    elif args.action == "show":
        row = await store.get(args.id)
        if row is None:
            print(f"entity {args.id} not found", file=sys.stderr)
            sys.exit(1)
        if args.as_json:
            print(json.dumps(row, default=str, indent=2))
            return
        print(f"#{row['id']} ({row['type']}) seen={row['seen_count']} conf={row['confidence']:.2f}")
        for k, v in row["fields"].items():
            if v is not None:
                print(f"  {k}: {v}")
        print(f"  sources: {len(row['sources'])}, changes: {len(row['changes'])}")
    elif args.action == "changes":
        since = datetime.fromisoformat(args.since) if args.since else None
        kinds = ["change"]
        if args.include_fills:
            kinds.append("fill")
        if args.include_corrections:
            kinds.append("correction")
        rows = await store.changes(
            type=args.type, since=since, kinds=tuple(kinds), limit=args.limit
        )
        if args.as_json:
            print(json.dumps(rows, default=str, indent=2))
            return
        for c in rows:
            print(
                f"{c['observed_at']}\t#{c['entity_id']} ({c['type']}) "
                f"{c['entity_name'] or ''}: {c['field']} {c['old']!r} -> {c['new']!r}"
            )
    elif args.action == "forget":
        if args.id is None and not args.name:
            print("provide --id or --name", file=sys.stderr)
            sys.exit(2)
        fields = {"name": args.name} if args.name else None
        res = await store.forget(args.type, entity_id=args.id, fields=fields)
        if args.as_json:
            print(json.dumps(res, indent=2))
            return
        print(f"deleted={res['deleted']} suppressed_keys={res['suppressed_keys']}")


async def _dispatch(args: argparse.Namespace) -> None:
    settings = get_settings()

    # Commands that don't need the database.
    if args.command == "seed" and args.action == "list":
        await _seed_list()
        return
    if args.command == "similar":
        await _similar(args.url, args.max_results, not args.no_live, args.as_json)
        return
    if args.command == "find":
        await _find(args)
        return
    if args.command == "search":
        await _search(args.query, args.depth, args.max_tokens, args.as_json, args.index_only)
        return

    pool = await create_pool(settings.database_url)
    await migrate(pool)
    try:
        if args.command == "seed":
            if args.action == "status":
                await _seed_status(pool)
            elif args.action == "load":
                await _seed_load(pool, args.pack, args.directory)
        elif args.command == "keys":
            if args.action == "create":
                await _keys_create(pool, args.name)
            elif args.action == "list":
                await _keys_list(pool)
            elif args.action == "revoke":
                await _keys_revoke(pool, args.prefix)
        elif args.command == "crawl":
            await _crawl(pool, args)
        elif args.command == "index":
            if args.action == "refresh":
                await _index_refresh(pool, args)
            elif args.action == "migrate-vectors":
                await _index_migrate_vectors(pool, args)
            elif args.action == "reconcile-vectors":
                await _index_reconcile(pool, args)
        elif args.command == "jobs":
            if args.action == "failed":
                await _jobs_failed(pool, args.limit)
            elif args.action == "retry":
                await _jobs_retry(pool, args.kind, args.dry_run)
        elif args.command == "entities":
            await _entities(pool, args)
        elif args.command == "stats":
            from redis.asyncio import Redis

            redis = Redis.from_url(settings.redis_url, decode_responses=True)
            try:
                await _stats(pool, redis)
            finally:
                await redis.aclose()
        elif args.command == "doctor":
            from redis.asyncio import Redis

            redis = Redis.from_url(settings.redis_url, decode_responses=True)
            async with httpx.AsyncClient(follow_redirects=True) as http:
                try:
                    await _doctor(pool, redis, http)
                finally:
                    await redis.aclose()
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "crawl":  # only `crawl` has these options
        inputs = (args.urls, args.sitemap, args.collection, args.commoncrawl, args.cc_patterns)
        if sum(map(bool, inputs)) != 1:
            parser.error(
                "crawl needs exactly one of: seed URLs, --sitemap, --collection, "
                "--commoncrawl, --cc-patterns"
            )
    try:
        asyncio.run(_dispatch(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

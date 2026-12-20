"""One-off cleanup for junk and old wrongly-parsed ATS job entities."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from sift.config import get_settings
from sift.index.db import create_pool
from sift.pipeline.find.normalize import company_key
from sift.pipeline.verticals.fields import _board_slug, _is_board_index

_JUNK_TITLES = frozenset({"jobs", "careers", "greenhouse software", "greenhouse", "lever"})
_SITE_SUFFIXES = (
    " - greenhouse",
    " | greenhouse",
    " - lever",
    " | lever",
    " - ashby",
    " | ashby",
)


def _match_rule(
    title: str | None,
    company: str | None,
    location: str | None,
    sources: list[str],
    parser_version: int = 2,
) -> str | None:
    t = (title or "").strip().lower()
    if t in _JUNK_TITLES or t.startswith(("jobs - ", "jobs at ")):
        return "junk_title"
    if sources and all(_is_board_index(u) for u in sources):
        return "board_index"
    if parser_version == 1:
        slugs = [s for u in sources if (s := _board_slug(u))]
        if slugs:
            loc_key = company_key(location) if location else ""
            if loc_key and any(loc_key == company_key(slug) for slug in slugs):
                return "R1"
            if t.endswith(_SITE_SUFFIXES):
                return "R2"
            comp = (company or "").strip().lower()
            if comp and (t.endswith(f" - {comp}") or t.endswith(f" | {comp}")):
                return "R3"
    return None


def _is_junk_job(title: str | None, sources: list[str]) -> bool:
    return _match_rule(title, None, None, sources, parser_version=2) is not None


async def find_junk_job_entities(pool: Any) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT e.id, e.parser_version, e.fields->>'title' AS title, "
            "e.fields->>'company' AS company, e.fields->>'location' AS location, "
            "coalesce(array_agg(s.url ORDER BY s.url) FILTER (WHERE s.url IS NOT NULL), '{}') "
            "AS sources "
            "FROM entities e LEFT JOIN entity_sources s ON s.entity_id = e.id "
            "WHERE e.type = 'job' GROUP BY e.id ORDER BY e.id"
        )
    out: list[dict[str, Any]] = []
    for r in rows:
        sources = list(r["sources"] or [])
        rule = _match_rule(r["title"], r["company"], r["location"], sources, r["parser_version"])
        if rule:
            out.append(
                {
                    "id": r["id"],
                    "rule": rule,
                    "title": r["title"],
                    "company": r["company"],
                    "location": r["location"],
                    "sources": sources,
                }
            )
    return out


async def cleanup_board_index_jobs(
    pool: Any, *, apply: bool = False, limit: int = 15
) -> list[dict[str, Any]]:
    junk = await find_junk_job_entities(pool)
    if apply and len(junk) > limit:
        raise ValueError(f"refusing: {len(junk)} rows > limit {limit}")
    if apply and junk:
        ids = [r["id"] for r in junk]
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM entities WHERE id = ANY($1::bigint[])", ids)
    return junk


async def _run(database_url: str, apply: bool, limit: int) -> int:
    pool = await create_pool(database_url)
    try:
        try:
            junk = await cleanup_board_index_jobs(pool, apply=apply, limit=limit)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        for r in junk:
            print(
                f"{r['id']} | {r['rule']} | {r['title']} | {r['company']} | "
                f"{r['location']} | {json.dumps(r['sources'])}"
            )
        if apply:
            print(f"deleted: {len(junk)}")
        return 0
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Clean up junk and old wrongly-parsed job entities.")
    p.add_argument("--dry-run", action="store_true", help="List matching entities (default).")
    p.add_argument("--apply", action="store_true", help="Delete matching entities.")
    p.add_argument("--limit", type=int, default=15, help="Max rows allowed with --apply.")
    p.add_argument("--database-url", default=os.environ.get("SIFT_DATABASE_URL", ""))
    args = p.parse_args(argv)
    dsn = args.database_url or get_settings().database_url
    code = asyncio.run(_run(dsn, args.apply, args.limit))
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()

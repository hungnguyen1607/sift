"""Backfill ats_boards from job entity source URLs."""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import Any

from sift.config import get_settings
from sift.index.db import create_pool
from sift.providers.ats import AtsBoard, AtsBoards, board_from_url


async def backfill_ats_boards(pool: Any, *, apply: bool = False) -> list[tuple[AtsBoard, str | None]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT s.url, e.fields->>'company' AS company "
            "FROM entity_sources s JOIN entities e ON e.id = s.entity_id "
            "WHERE e.type = 'job'"
        )
    seen: dict[tuple[str, str], tuple[AtsBoard, str | None]] = {}
    for r in rows:
        b = board_from_url(r["url"])
        if b is None:
            continue
        key = (b.kind, b.slug)
        co = (r["company"] or "").strip() or None
        if key not in seen:
            seen[key] = (b, co)
        elif seen[key][1] is None and co is not None:
            seen[key] = (seen[key][0], co)

    items = sorted(seen.values(), key=lambda x: (x[0].kind, x[0].slug))
    if apply and items:
        reg = AtsBoards(pool)
        for b, co in items:
            await reg.remember(b, co)
    return items


async def _run(dsn: str, apply: bool) -> None:
    pool = await create_pool(dsn)
    try:
        items = await backfill_ats_boards(pool, apply=apply)
        for b, co in items:
            print(f"{b.kind} | {b.slug} | {co or ''}")
        print(f"total: {len(items)}")
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Backfill ats_boards from entity_sources.")
    p.add_argument("--dry-run", action="store_true", help="List boards (default).")
    p.add_argument("--apply", action="store_true", help="Write boards into ats_boards.")
    p.add_argument("--database-url", default=os.environ.get("SIFT_DATABASE_URL", ""))
    args = p.parse_args(argv)
    dsn = args.database_url or get_settings().database_url
    asyncio.run(_run(dsn, args.apply))


if __name__ == "__main__":
    main()

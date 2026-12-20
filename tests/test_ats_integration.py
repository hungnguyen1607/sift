"""Integration tests for AtsBoards and backfill against real Postgres."""

import json
import os

import pytest

from sift.index.db import create_pool, migrate
from sift.providers.ats import AtsBoard, AtsBoards

DSN = os.environ.get("SIFT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="SIFT_TEST_DATABASE_URL not set")


@pytest.fixture
async def pool():
    p = await create_pool(DSN)
    await migrate(p)
    async with p.acquire() as c:
        await c.execute(
            "TRUNCATE ats_boards, entities, entity_keys, entity_sources, "
            "entity_changes, entity_suppressions RESTART IDENTITY CASCADE"
        )
    yield p
    await p.close()


async def test_remember_preserves_existing_company_and_updates_last_seen(pool):
    reg = AtsBoards(pool)
    b = AtsBoard("greenhouse", "helsing", "helsing", False)
    await reg.remember(b, "Helsing")
    assert await reg.count() == 1
    async with pool.acquire() as conn:
        row1 = await conn.fetchrow("SELECT company, company_key, last_seen FROM ats_boards")
    assert row1["company"] == "Helsing" and row1["company_key"] == "helsing"

    await reg.remember(b, "Ground to Air HMI")
    async with pool.acquire() as conn:
        row2 = await conn.fetchrow("SELECT company, company_key, last_seen FROM ats_boards")
    assert row2["company"] == "Helsing"
    assert row2["last_seen"] >= row1["last_seen"]


async def test_for_company_matches_company_key_and_slug(pool):
    reg = AtsBoards(pool)
    await reg.remember(AtsBoard("greenhouse", "helsing", "helsing", False), "Helsing")
    await reg.remember(AtsBoard("lever", "zoox", "zoox", False), None)

    r1 = await reg.for_company("Helsing")
    assert len(r1) == 1 and r1[0][1] == "Helsing"
    r2 = await reg.for_company("helsing")
    assert len(r2) == 1 and r2[0][1] == "Helsing"
    r3 = await reg.for_company("Zoox")
    assert len(r3) == 1 and r3[0][0].slug == "zoox"
    assert await reg.for_company("Nobody Inc") == []


async def test_mark_fetched_sets_job_count(pool):
    reg = AtsBoards(pool)
    b = AtsBoard("greenhouse", "helsing", "helsing", False)
    await reg.remember(b, "Helsing")
    await reg.mark_fetched(b, 42)
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT last_job_count FROM ats_boards WHERE kind='greenhouse' AND slug='helsing'"
        )
    assert n == 42


async def test_backfill_dry_run_and_apply(pool):
    from scripts.ats_backfill import backfill_ats_boards

    async with pool.acquire() as conn:
        for company, url in [
            ("Helsing", "https://job-boards.greenhouse.io/helsing/jobs/1"),
            ("Zoox", "https://jobs.lever.co/zoox/abc"),
        ]:
            eid = await conn.fetchval(
                "INSERT INTO entities (type, fields, confidence) "
                "VALUES ('job', $1::jsonb, 0.9) RETURNING id",
                json.dumps({"title": "Engineer", "company": company}),
            )
            await conn.execute(
                "INSERT INTO entity_sources (entity_id, url) VALUES ($1, $2)", eid, url
            )

    reg = AtsBoards(pool)
    dry = await backfill_ats_boards(pool, apply=False)
    assert len(dry) == 2
    assert await reg.count() == 0

    applied = await backfill_ats_boards(pool, apply=True)
    assert len(applied) == 2
    assert await reg.count() == 2


async def test_mark_missing_order_and_count_missing(pool):
    reg = AtsBoards(pool)
    lv = AtsBoard("lever", "helsing", "helsing", False)
    gh = AtsBoard("greenhouse", "helsing", "helsing", False)
    await reg.remember(lv, "Helsing")
    await reg.remember(gh, "Helsing")

    await reg.mark_missing(gh)
    async with pool.acquire() as conn:
        r1 = await conn.fetchrow(
            "SELECT missing_since, last_job_count FROM ats_boards "
            "WHERE kind='greenhouse' AND slug='helsing'"
        )
    assert r1["missing_since"] is not None and r1["last_job_count"] == 0

    await reg.mark_missing(gh)
    async with pool.acquire() as conn:
        r2 = await conn.fetchrow(
            "SELECT missing_since FROM ats_boards WHERE kind='greenhouse' AND slug='helsing'"
        )
    assert r2["missing_since"] == r1["missing_since"]

    ordered = await reg.for_company("Helsing", 3)
    assert [(b.kind, b.slug) for b, _ in ordered] == [
        ("lever", "helsing"),
        ("greenhouse", "helsing"),
    ]
    assert await reg.count_missing() == 1

    await reg.mark_fetched(gh, 5)
    async with pool.acquire() as conn:
        r3 = await conn.fetchrow(
            "SELECT missing_since, last_job_count FROM ats_boards "
            "WHERE kind='greenhouse' AND slug='helsing'"
        )
    assert r3["missing_since"] is None and r3["last_job_count"] == 5
    assert await reg.count_missing() == 0

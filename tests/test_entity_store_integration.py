"""Integration tests for EntityStore against real Postgres (skipped without SIFT_TEST_DATABASE_URL)."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest

from sift.entities.store import PARSER_VERSION, EntityStore
from sift.index.db import create_pool, migrate
from sift.pipeline.find.types import TYPES

DSN = os.environ.get("SIFT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="SIFT_TEST_DATABASE_URL not set")


@pytest.fixture
async def pool():
    p = await create_pool(DSN)
    await migrate(p)
    async with p.acquire() as c:
        await c.execute(
            "TRUNCATE entities, entity_keys, entity_sources, entity_changes, entity_suppressions "
            "RESTART IDENTITY CASCADE"
        )
    yield p
    await p.close()


def _person(
    name="Sarah Alvarez",
    title="Recruiter",
    company="Acme",
    profile_url="https://www.linkedin.com/in/sarah-alvarez",
    confidence=0.85,
    url="https://www.linkedin.com/in/sarah-alvarez",
    evidence="Sarah Alvarez - Recruiter at Acme",
):
    return {
        "type": "person",
        "fields": {
            "name": name,
            "title": title,
            "company": company,
            "location": "Berlin",
            "profile_url": profile_url,
            "platform": "linkedin",
        },
        "confidence": confidence,
        "confidence_label": "high",
        "matched": {},
        "evidence": evidence,
        "sources": [url] if url else [],
        "conflicts": {},
        "seen": "2026-12-19",
    }


async def test_save_and_get_new_entities(pool):
    store = EntityStore(pool)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    p1 = _person()
    p2 = _person(
        name="Bo Kim",
        company="Beta",
        profile_url=None,
        url="https://beta.example/team",
    )
    res = await store.save(TYPES["person"], [p1, p2], observed_at=t0)
    assert res["new"] == 2
    got = await store.get(1)
    assert got is not None
    assert len(got["keys"]) == 2
    assert got["sources"][0]["url"] == "https://www.linkedin.com/in/sarah-alvarez"
    assert got["changes"] == []


async def test_resave_unchanged_updates_last_seen_only(pool):
    store = EntityStore(pool)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=2)
    items = [_person(), _person(name="Bo Kim", company="Beta", profile_url=None)]
    await store.save(TYPES["person"], items, observed_at=t0)
    res = await store.save(TYPES["person"], items, observed_at=t1)
    assert res["unchanged"] == 2
    got = await store.get(1)
    assert got["seen_count"] == 2
    assert got["first_seen"] == t0
    assert got["last_seen"] == t1
    assert got["changes"] == []


async def test_field_change_logs_history_and_empty_keeps_old(pool):
    store = EntityStore(pool)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    await store.save(TYPES["person"], [_person(title="Recruiter")], observed_at=t0)
    res1 = await store.save(
        TYPES["person"],
        [_person(title="Senior Recruiter", evidence="Promoted to Senior Recruiter")],
        observed_at=t1,
    )
    assert res1["updated"] == 1
    got = await store.get(1)
    assert len(got["changes"]) == 1
    ch = got["changes"][0]
    assert (ch["field"], ch["old"], ch["new"]) == ("title", "Recruiter", "Senior Recruiter")
    assert ch["source"] == "https://www.linkedin.com/in/sarah-alvarez"
    assert ch["evidence"] == "Promoted to Senior Recruiter"

    res2 = await store.save(TYPES["person"], [_person(title=None)], observed_at=t2)
    assert res2["unchanged"] == 1
    got2 = await store.get(1)
    assert got2["fields"]["title"] == "Senior Recruiter"


async def test_later_profile_url_adds_second_key(pool):
    store = EntityStore(pool)
    await store.save(TYPES["person"], [_person(profile_url=None)])
    await store.save(TYPES["person"], [_person(profile_url="https://linkedin.com/in/sarah-a")])
    assert (await store.counts())["entities"] == 1
    assert len((await store.get(1))["keys"]) == 2


async def test_key_conflict_updates_oldest_without_merging(pool):
    store = EntityStore(pool)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=10)
    await store.save(
        TYPES["person"],
        [_person(name="A", company=None, profile_url="https://linkedin.com/in/x")],
        observed_at=t0,
    )
    await store.save(
        TYPES["person"],
        [_person(name="B", company="Acme", profile_url=None)],
        observed_at=t1,
    )
    res = await store.save(
        TYPES["person"],
        [_person(name="B", company="Acme", profile_url="https://linkedin.com/in/x")],
        observed_at=t1 + timedelta(minutes=5),
    )
    assert res["key_conflicts"] == 1
    assert (await store.counts())["entities"] == 2
    assert (await store.get(1))["seen_count"] == 2
    assert (await store.get(2))["seen_count"] == 1


async def test_low_confidence_and_no_key_skipped(pool):
    store = EntityStore(pool)
    res = await store.save(
        TYPES["person"],
        [
            _person(confidence=0.5),
            _person(company=None, profile_url=None),
        ],
    )
    assert res["skipped_low_confidence"] == 1
    assert res["skipped_no_key"] == 1
    assert (await store.counts())["entities"] == 0


async def test_forget_deletes_and_suppresses_future_saves(pool):
    store = EntityStore(pool)
    await store.save(TYPES["person"], [_person()])
    fg = await store.forget("person", fields={"name": "Sarah Alvarez", "company": "Acme"})
    assert fg["deleted"] == 1 and fg["suppressed_keys"] >= 1
    res = await store.save(TYPES["person"], [_person()])
    assert res["suppressed"] == 1
    assert (await store.counts())["entities"] == 0

    fg2 = await store.forget("person", fields={"name": "Never Seen", "company": "Beta"})
    assert fg2["deleted"] == 0 and fg2["suppressed_keys"] >= 1
    res2 = await store.save(
        TYPES["person"],
        [_person(name="Never Seen", company="Beta", profile_url=None)],
    )
    assert res2["suppressed"] == 1


async def test_purge_deletes_stale_entities(pool):
    store = EntityStore(pool)
    await store.save(
        TYPES["person"], [_person(), _person(name="Bo", company="Beta", profile_url=None)]
    )
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE entities SET last_seen = now() - interval '181 days' WHERE id = 1"
        )
    purged = await store.purge(180)
    assert purged == 1
    assert (await store.counts())["entities"] == 1
    assert await store.get(1) is None


async def test_search_changes_and_all_six_types(pool):
    store = EntityStore(pool)
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    await store.save(TYPES["person"], [_person(title="Recruiter")], observed_at=t0)
    await store.save(
        TYPES["person"], [_person(title="Lead Recruiter")], observed_at=t0 + timedelta(minutes=1)
    )

    hits = await store.search(type="person", q="alv")
    assert len(hits) == 1 and hits[0]["fields"]["name"] == "Sarah Alvarez"
    assert await store.search(type="person", q="100%") == []

    ch = await store.changes(type="person", since=t0)
    assert len(ch) == 1 and ch[0]["field"] == "title"

    await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Backend Engineer",
                    "company": "Shopify",
                    "location": "Toronto",
                    "salary": "$150k",
                    "remote": True,
                    "url": "https://jobs.lever.co/shopify/1",
                    "posted": "2026-12-19",
                },
                "confidence": 0.9,
                "evidence": "Backend Engineer at Shopify",
                "sources": ["https://jobs.lever.co/shopify/1"],
            }
        ],
    )
    await store.save(
        TYPES["product"],
        [
            {
                "type": "product",
                "fields": {
                    "name": "Keychron K2",
                    "brand": "Keychron",
                    "price": 89.0,
                    "currency": "USD",
                    "rating": 4.7,
                    "reviews": 120,
                    "in_stock": True,
                    "url": "https://shop.example/k2",
                },
                "confidence": 0.9,
                "evidence": "Keychron K2",
                "sources": ["https://shop.example/k2"],
            }
        ],
    )
    await store.save(
        TYPES["place"],
        [
            {
                "type": "place",
                "fields": {
                    "name": "Cafe Olimpico",
                    "category": "cafe",
                    "address": "124 Rue Saint-Viateur O",
                    "city": "Montreal",
                    "rating": 4.8,
                    "price_range": "$",
                    "hours": "7am-10pm",
                    "url": "https://cafe.example",
                },
                "confidence": 0.9,
                "evidence": "Cafe Olimpico",
                "sources": ["https://cafe.example"],
            }
        ],
    )
    await store.save(
        TYPES["event"],
        [
            {
                "type": "event",
                "fields": {
                    "name": "PyCon Canada",
                    "start_date": "2027-05-01",
                    "end_date": "2027-05-03",
                    "city": "Toronto",
                    "venue": "MTCC",
                    "price": "$200",
                    "online": False,
                    "url": "https://pycon.ca/2027",
                },
                "confidence": 0.9,
                "evidence": "PyCon Canada",
                "sources": ["https://pycon.ca/2027"],
            }
        ],
    )
    await store.save(
        TYPES["paper"],
        [
            {
                "type": "paper",
                "fields": {
                    "title": "Attention Is All You Need",
                    "authors": ["Vaswani"],
                    "year": 2017,
                    "venue": "NeurIPS",
                    "citations": 90000,
                    "doi": "10.5555/3295222.3295349",
                    "pdf_url": "https://arxiv.org/pdf/1706.03762",
                    "url": "https://arxiv.org/abs/1706.03762",
                },
                "confidence": 0.9,
                "evidence": "Attention Is All You Need",
                "sources": ["https://arxiv.org/abs/1706.03762"],
            }
        ],
    )
    cnt = await store.counts()
    assert cnt["entities"] == 6
    assert set(cnt["by_type"]) == {"person", "job", "product", "place", "event", "paper"}


async def test_concurrent_saves_same_type_deduplicate(pool):
    store = EntityStore(pool)
    p1 = _person(name="Ada Lovelace", profile_url="https://linkedin.com/in/adalovelace")
    p2 = _person(name="Ada Lovelace", profile_url="https://linkedin.com/in/adalovelace")
    r1, r2 = await asyncio.gather(
        store.save(TYPES["person"], [p1]),
        store.save(TYPES["person"], [p2]),
    )
    assert r1["new"] + r2["new"] == 1
    assert r1["unchanged"] + r2["unchanged"] == 1
    cnt = await store.counts()
    assert cnt["entities"] == 1
    async with pool.acquire() as conn:
        nkeys = await conn.fetchval(
            "SELECT count(*) FROM entity_keys WHERE type = 'person' AND key = 'url:https://linkedin.com/in/adalovelace'"
        )
        assert nkeys == 1


async def test_concurrent_saves_different_types_both_store(pool):
    store = EntityStore(pool)
    p = _person(name="Grace Hopper", profile_url="https://linkedin.com/in/gracehopper")
    job = {
        "type": "job",
        "fields": {
            "title": "Compiler Engineer",
            "company": "BBN",
            "location": "Boston",
            "url": "https://jobs.example/compiler-1",
        },
        "confidence": 0.9,
        "sources": ["https://jobs.example/compiler-1"],
    }
    r1, r2 = await asyncio.gather(
        store.save(TYPES["person"], [p]),
        store.save(TYPES["job"], [job]),
    )
    assert r1["new"] == 1
    assert r2["new"] == 1
    cnt = await store.counts()
    assert cnt["entities"] == 2


async def test_flip_flop_from_different_hosts_does_not_change_or_log(pool):
    store = EntityStore(pool)
    ev1 = {
        "type": "event",
        "fields": {
            "name": "AI Engineer Europe 2027",
            "start_date": "2027-06-01",
            "venue": "ExCeL London",
            "url": "https://ai.engineer/europe/2027",
        },
        "confidence": 0.9,
        "sources": ["https://ai.engineer/europe/2027"],
    }
    ev2 = {
        "type": "event",
        "fields": {
            "name": "AI Engineer Europe 2027",
            "start_date": "2027-06-01",
            "venue": "London, United Kingdom",
            "url": "https://ai.engineer/europe/2027",
        },
        "confidence": 0.9,
        "sources": ["https://dev.events/x"],
    }
    await store.save(TYPES["event"], [ev1])
    res2 = await store.save(TYPES["event"], [ev2])
    assert res2["other_source_values"] == 1
    assert res2["updated"] == 0
    res3 = await store.save(TYPES["event"], [ev1])
    assert res3["unchanged"] == 1

    rows = await store.search(type="event", q="AI Engineer")
    assert len(rows) == 1
    assert rows[0]["fields"]["venue"] == "ExCeL London"
    assert await store.changes(type="event", kinds=("change",)) == []


async def test_same_host_change_logs_change_row(pool):
    store = EntityStore(pool)
    await store.save(
        TYPES["person"],
        [
            _person(
                name="Jane Doe", title="Recruiter", profile_url="https://www.linkedin.com/in/jane"
            )
        ],
    )
    res = await store.save(
        TYPES["person"],
        [
            {
                **_person(
                    name="Jane Doe",
                    title="Senior Recruiter",
                    profile_url="https://www.linkedin.com/in/jane",
                ),
                "sources": ["https://linkedin.com/in/jane"],
            }
        ],
    )
    assert res["updated"] == 1
    ch = await store.changes(type="person")
    assert len(ch) == 1
    assert ch[0]["kind"] == "change"
    assert ch[0]["old"] == "Recruiter"
    assert ch[0]["new"] == "Senior Recruiter"


async def test_fill_logged_as_fill_and_hidden_by_default(pool):
    store = EntityStore(pool)
    job1 = {
        "type": "job",
        "fields": {
            "title": "Rust Engineer",
            "company": "Acme",
            "url": "https://jobs.acme.com/1",
        },
        "confidence": 0.9,
        "sources": ["https://jobs.acme.com/1"],
    }
    job2 = {
        "type": "job",
        "fields": {
            "title": "Rust Engineer",
            "company": "Acme",
            "salary": "$180k",
            "url": "https://jobs.acme.com/1",
        },
        "confidence": 0.9,
        "sources": ["https://other-board.example/1"],
    }
    await store.save(TYPES["job"], [job1])
    res2 = await store.save(TYPES["job"], [job2])
    assert res2["updated"] == 1
    assert await store.changes(type="job") == []
    fills = await store.changes(type="job", kinds=("change", "fill"))
    assert len(fills) == 1
    assert fills[0]["kind"] == "fill"
    assert fills[0]["field"] == "salary"
    assert fills[0]["new"] == "$180k"


async def test_url_fields_never_overwritten_or_logged(pool):
    store = EntityStore(pool)
    j1 = {
        "type": "job",
        "fields": {
            "title": "Platform Engineer",
            "company": "SiteA",
            "location": "Berlin",
            "url": "https://sitea.example/jobs/1",
        },
        "confidence": 0.9,
        "sources": ["https://sitea.example/jobs/1"],
    }
    j2 = {
        "type": "job",
        "fields": {
            "title": "Platform Engineer",
            "company": "SiteA",
            "location": "Berlin",
            "url": "https://sitea.example/jobs/1-alt",
        },
        "confidence": 0.9,
        "sources": ["https://sitea.example/jobs/1"],
    }
    await store.save(TYPES["job"], [j1])
    res2 = await store.save(TYPES["job"], [j2])
    assert res2["updated"] == 0
    rows = await store.search(type="job", q="Platform Engineer")
    assert rows[0]["fields"]["url"] == "https://sitea.example/jobs/1"
    assert await store.changes(type="job") == []


async def test_pre_007_row_with_empty_field_sources_updates_and_backfills(pool):
    store = EntityStore(pool)
    async with pool.acquire() as conn:
        eid = await conn.fetchval(
            "INSERT INTO entities (type, fields, field_sources, parser_version, confidence) "
            "VALUES ('person', $1::jsonb, '{}'::jsonb, $2, 0.9) RETURNING id",
            '{"name": "Old Row", "title": "Engineer", "company": "Acme", "profile_url": "https://linkedin.com/in/oldrow"}',
            PARSER_VERSION,
        )
        await conn.execute(
            "INSERT INTO entity_keys (type, key, entity_id) VALUES ('person', $1, $2)",
            "url:https://linkedin.com/in/oldrow",
            eid,
        )
    res = await store.save(
        TYPES["person"],
        [
            {
                "type": "person",
                "fields": {
                    "name": "Old Row",
                    "title": "Staff Engineer",
                    "company": "Acme",
                    "profile_url": "https://linkedin.com/in/oldrow",
                },
                "confidence": 0.9,
                "sources": ["https://other.example/oldrow"],
            }
        ],
    )
    assert res["updated"] == 1
    ch = await store.changes(type="person")
    assert len(ch) == 1 and ch[0]["kind"] == "change" and ch[0]["new"] == "Staff Engineer"
    async with pool.acquire() as conn:
        fs = await conn.fetchval("SELECT field_sources FROM entities WHERE id = $1", eid)
        assert "other.example" in fs


async def test_skipped_no_key_missing_is_reported(pool):
    store = EntityStore(pool)
    res = await store.save(
        TYPES["place"],
        [
            {
                "type": "place",
                "fields": {"name": "Bloc Shop"},
                "confidence": 0.9,
                "sources": ["https://blocshop.ca"],
            },
            {
                "type": "place",
                "fields": {"name": "Allez Up", "address": "1555 Rue Saint-Patrick"},
                "confidence": 0.9,
                "sources": ["https://allezup.com"],
            },
        ],
    )
    assert res["skipped_no_key"] == 1
    assert res["skipped_no_key_missing"] == {"address": 1}
    assert res["new"] == 1


async def test_parser_version_logs_correction_then_change(pool):
    store = EntityStore(pool)
    async with pool.acquire() as conn:
        eid = await conn.fetchval(
            "INSERT INTO entities (type, fields, field_sources, parser_version, confidence) "
            "VALUES ('job', $1::jsonb, $2::jsonb, 1, 0.9) RETURNING id",
            '{"title": "Software Engineer", "company": "Ground to Air HMI", '
            '"url": "https://job-boards.greenhouse.io/helsing/jobs/1"}',
            '{"company": "https://job-boards.greenhouse.io/helsing/jobs/1"}',
        )
        await conn.execute(
            "INSERT INTO entity_keys (type, key, entity_id) VALUES ('job', $1, $2)",
            "url:https://job-boards.greenhouse.io/helsing/jobs/1",
            eid,
        )

    # 1. Re-save with PARSER_VERSION fix -> logged as 'correction', hidden by default
    res1 = await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Software Engineer - Ground to Air HMI",
                    "company": "Helsing",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/1"],
            }
        ],
    )
    assert res1["updated"] == 1
    assert await store.changes(type="job") == []
    corrs = await store.changes(type="job", kinds=("change", "correction"))
    assert len(corrs) == 2
    assert all(c["kind"] == "correction" for c in corrs)
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT parser_version FROM entities WHERE id = $1", eid)
            == PARSER_VERSION
        )

    # 2. Subsequent save from same host (now at PARSER_VERSION) -> logged as 'change'
    res2 = await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Software Engineer - Ground to Air HMI",
                    "company": "Quantum Systems",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/1"],
            }
        ],
    )
    assert res2["updated"] == 1
    ch = await store.changes(type="job")
    assert len(ch) == 1 and ch[0]["kind"] == "change" and ch[0]["new"] == "Quantum Systems"

    # 3. Brand new entity gets PARSER_VERSION
    await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Rust Engineer",
                    "company": "Acme",
                    "url": "https://jobs.acme.com/rust-1",
                },
                "confidence": 0.9,
                "sources": ["https://jobs.acme.com/rust-1"],
            }
        ],
    )
    async with pool.acquire() as conn:
        pvs = await conn.fetch("SELECT parser_version FROM entities")
        assert all(r["parser_version"] == PARSER_VERSION for r in pvs)


async def test_cleanup_board_index_jobs_dry_run_and_apply(pool):
    from scripts.cleanup_board_index_jobs import cleanup_board_index_jobs

    store = EntityStore(pool)
    await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Software Engineer",
                    "company": "Forbes",
                    "url": "https://job-boards.greenhouse.io/forbesbrosgroupofcompanies",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/forbesbrosgroupofcompanies"],
            },
            {
                "type": "job",
                "fields": {
                    "title": "Jobs - Helsing",
                    "company": "Helsing",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/4983527101",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/4983527101"],
            },
            {
                "type": "job",
                "fields": {
                    "title": "Software Engineer - Ground to Air HMI",
                    "company": "Helsing",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/4741242101",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/4741242101"],
            },
        ],
    )

    dry = await cleanup_board_index_jobs(pool, apply=False)
    assert len(dry) == 2
    assert (await store.counts())["entities"] == 3

    applied = await cleanup_board_index_jobs(pool, apply=True)
    assert len(applied) == 2
    assert (await store.counts())["entities"] == 1
    assert await cleanup_board_index_jobs(pool, apply=False) == []
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM entity_suppressions") == 0


async def test_known_companies_queries_and_caches(pool):
    store = EntityStore(pool)
    await store.save(
        TYPES["job"],
        [
            {
                "type": "job",
                "fields": {
                    "title": "Software Engineer",
                    "company": "Helsing",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/1"],
            },
            {
                "type": "job",
                "fields": {
                    "title": "Backend Engineer",
                    "company": "Helsing",
                    "url": "https://job-boards.greenhouse.io/helsing/jobs/2",
                },
                "confidence": 0.9,
                "sources": ["https://job-boards.greenhouse.io/helsing/jobs/2"],
            },
        ],
    )
    await store.save(
        TYPES["person"],
        [_person(name="Ada L", company="Shopify", profile_url="https://linkedin.com/in/adal")],
    )

    first = await store.known_companies()
    assert first["helsing"] == "Helsing"
    assert first["shopify"] == "Shopify"

    async with pool.acquire() as conn:
        await conn.execute(
            "TRUNCATE entities, entity_keys, entity_sources, entity_changes, entity_suppressions "
            "RESTART IDENTITY CASCADE"
        )

    second = await store.known_companies()
    assert second == first


async def test_cleanup_old_wrong_job_rules_and_limit(pool):
    import json

    from scripts.cleanup_board_index_jobs import _run, cleanup_board_index_jobs

    rows = [
        (
            1,
            {
                "title": "Software Engineer",
                "company": "Ground to Air HMI",
                "location": "Helsing",
            },
            "https://job-boards.greenhouse.io/helsing/jobs/1",
        ),
        (
            1,
            {
                "title": "Staff Software Engineer, AI Foundations - Greenhouse",
                "company": "Tide",
            },
            "https://job-boards.greenhouse.io/tide/jobs/1",
        ),
        (
            1,
            {
                "title": "Site Reliability Engineer - Helsing",
                "company": "Helsing",
            },
            "https://job-boards.greenhouse.io/helsing/jobs/3",
        ),
        (
            2,
            {
                "title": "Software Engineer",
                "company": "Ground to Air HMI",
                "location": "Helsing",
            },
            "https://job-boards.greenhouse.io/helsing/jobs/4",
        ),
        (
            1,
            {
                "title": "Software Engineer - Backend",
                "company": "Helsing",
            },
            "https://job-boards.greenhouse.io/helsing/jobs/5",
        ),
    ]
    async with pool.acquire() as conn:
        for pv, fields, url in rows:
            eid = await conn.fetchval(
                "INSERT INTO entities (type, fields, parser_version, confidence) "
                "VALUES ('job', $1::jsonb, $2, 0.9) RETURNING id",
                json.dumps(fields),
                pv,
            )
            await conn.execute(
                "INSERT INTO entity_sources (entity_id, url) VALUES ($1, $2)", eid, url
            )

    dry = await cleanup_board_index_jobs(pool, apply=False)
    assert [(r["id"], r["rule"]) for r in dry] == [(1, "R1"), (2, "R2"), (3, "R3")]

    applied = await cleanup_board_index_jobs(pool, apply=True)
    assert len(applied) == 3
    async with pool.acquire() as conn:
        remaining = [r["id"] for r in await conn.fetch("SELECT id FROM entities ORDER BY id")]
    assert remaining == [4, 5]

    # Limit refusal with 16 matching rows
    async with pool.acquire() as conn:
        for i in range(16):
            eid = await conn.fetchval(
                "INSERT INTO entities (type, fields, parser_version, confidence) "
                "VALUES ('job', $1::jsonb, 1, 0.9) RETURNING id",
                json.dumps({"title": f"Role {i} - Helsing", "company": "Helsing"}),
            )
            await conn.execute(
                "INSERT INTO entity_sources (entity_id, url) VALUES ($1, $2)",
                eid,
                f"https://job-boards.greenhouse.io/helsing/jobs/{100 + i}",
            )
    code = await _run(DSN, apply=True, limit=15)
    assert code == 2
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM entities") == 18

"""Record find's network side once, replay it: same results, no network."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import respx

import eval.find_score as fs
from sift.pipeline.find import run as run_mod
from sift.pipeline.find.replay import (
    RecordIO,
    ReplayIO,
    ReplayUnreadable,
    cand_from_dict,
    cand_to_dict,
    capture_key,
    capture_today,
    load_captures,
    slim_html,
)
from sift.providers.base import Candidate
from tests.test_find_run import TODAY, _c, _engine, _Fetcher, _install

QUERY = "recruiters @acme in berlin"
LI = "https://www.linkedin.com/in/"
TEAM_URL = "https://acme.example/team"
TEAM_PAGE = (
    "<html><body><p>Our people</p>"
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@type": "Person",
            "name": "Sarah Alvarez",
            "jobTitle": "Recruiter",
            "worksFor": {"name": "Acme Inc."},
        }
    )
    + "</script></body></html>"
)


def _scenario(monkeypatch):
    _install(
        monkeypatch,
        {
            ("Recruiter Acme Berlin", "people"): [
                _c(LI + "sarahyalvarez", "Sarah Alvarez - Senior Recruiter at Acme | LinkedIn"),
                _c(LI + "bokim", "Bo Kim - Service Supervisor at Acme | LinkedIn"),
            ],
            ("Acme team Recruiter Berlin", "people-web"): [_c(TEAM_URL, "Our team")],
        },
    )
    return _Fetcher({TEAM_URL: TEAM_PAGE})


async def _record(monkeypatch, tmp_path, type_hint="auto"):
    eng = _engine(_scenario(monkeypatch))
    eng.settings.find_record_dir = str(tmp_path)
    live = await run_mod.run_find(eng, QUERY, type_hint=type_hint, today=TODAY)
    return live


def _no_live_gather(monkeypatch):
    async def boom(*a, **kw):
        raise AssertionError("replay must not search live")

    monkeypatch.setattr(run_mod, "_gather", boom)
    monkeypatch.setattr(run_mod, "_vertical_candidates", boom)


# ------------------------------------------------------------------ pieces


def test_slim_html_keeps_only_schema_org_blocks():
    slim = slim_html(TEAM_PAGE)
    assert slim.startswith('<script type="application/ld+json">') and "Sarah Alvarez" in slim
    assert "Our people" not in slim and "<html>" not in slim
    assert slim_html("") == "" and slim_html(None) == ""
    assert slim_html("<p>no markup here</p>") == ""


def test_candidate_round_trip():
    c = Candidate(
        url="https://x.example/a",
        title="A",
        snippet="s",
        source="sx",
        published=datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        extra={"price": 9.5, "when": datetime(2026, 1, 1)},
    )
    back = cand_from_dict(json.loads(json.dumps(cand_to_dict(c))))
    assert back.url == c.url and back.published == c.published
    assert back.extra == {"price": 9.5, "when": "2026-01-01 00:00:00"}


def test_capture_key_is_stable_and_specific():
    assert capture_key("q", "person", "standard") == capture_key("q", "person", "standard")
    assert capture_key("q", "person", "standard") != capture_key("q", "person", "deep")
    assert len(capture_key("q", "auto", "quick")) == 16


# ------------------------------------------------------- record and replay


async def test_record_writes_one_capture_per_question(monkeypatch, tmp_path):
    await _record(monkeypatch, tmp_path)
    [cap] = load_captures(tmp_path).values()
    assert cap["meta"] == {
        "query": QUERY,
        "type_hint": "auto",
        "depth": "standard",
        "today": TODAY.isoformat(),
    }
    assert capture_today(cap) == TODAY
    assert any(k.startswith("person|2|") for k in cap["gathers"])
    assert "Sarah Alvarez" in cap["pages"][TEAM_URL]["body"]
    assert "Our people" not in cap["pages"][TEAM_URL]["body"]


async def test_no_recording_without_the_setting(monkeypatch, tmp_path):
    eng = _engine(_scenario(monkeypatch))  # settings has no find_record_dir
    await run_mod.run_find(eng, QUERY, today=TODAY)
    assert list(tmp_path.iterdir()) == []


async def test_replay_gives_the_same_answer_without_the_network(monkeypatch, tmp_path):
    live = await _record(monkeypatch, tmp_path)
    [cap] = load_captures(tmp_path).values()
    _no_live_gather(monkeypatch)
    io = ReplayIO(cap)
    with respx.mock(assert_all_called=False) as net:
        again = await run_mod.run_find(_engine(None), QUERY, today=capture_today(cap), io=io)
    assert net.calls.call_count == 0
    assert again.results == live.results and again.interpreted_as == live.interpreted_as
    assert io.misses == 0 and again.stats["replay_misses"] == 0
    drop = ("time_ms", "replay_misses", "sources", "source_error_messages")
    assert {k: v for k, v in again.stats.items() if k not in drop} == {
        k: v for k, v in live.stats.items() if k not in drop
    }


async def test_live_stats_have_no_replay_field(monkeypatch, tmp_path):
    live = await _record(monkeypatch, tmp_path)
    assert "replay_misses" not in live.stats


async def test_a_new_search_is_a_miss_not_a_crash(monkeypatch, tmp_path):
    await _record(monkeypatch, tmp_path)
    [cap] = load_captures(tmp_path).values()
    _no_live_gather(monkeypatch)
    io = ReplayIO(cap)
    # deep searches variants (and page depths) the standard recording never made
    out = await run_mod.run_find(
        _engine(None), QUERY, depth="deep", today=capture_today(cap), io=io
    )
    assert io.misses > 0 and out.stats["replay_misses"] == io.misses


async def test_replay_fetch_rules():
    cap = {
        "pages": {
            "https://ok.example": {
                "url": "https://ok.example",
                "content_type": "text/html",
                "body": "<script></script>",
                "is_html": True,
            },
            "https://cut.example": {"cancelled": True},
            "https://err.example": {"error": True},
        }
    }
    io = ReplayIO(cap)
    res = await io.fetch("https://ok.example")
    assert res.is_html and res.body == "<script></script>"
    for url in ("https://cut.example", "https://err.example"):
        with pytest.raises(ReplayUnreadable):
            await io.fetch(url)
    assert io.misses == 0  # those failed live too: not misses
    with pytest.raises(ReplayUnreadable):
        await io.fetch("https://never.example")
    assert io.misses == 1


async def test_replay_gather_miss():
    io = ReplayIO({"gathers": {}})
    assert await io.gather(SimpleNamespace(name="person"), "x", 2, 20, None) == []
    assert io.misses == 1


async def test_pages_cut_off_live_are_saved_as_cancelled(tmp_path):
    class Slow:
        can_fetch = True

        async def fetch(self, url):
            await asyncio.sleep(10)

    rec = RecordIO(
        Slow(),
        tmp_path,
        {"query": "q", "type_hint": "auto", "depth": "quick", "today": "2026-12-17"},
    )
    task = asyncio.create_task(rec.fetch("https://slow.example"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rec.save()
    [cap] = load_captures(tmp_path).values()
    assert cap["pages"]["https://slow.example"] == {"cancelled": True}


async def test_failed_page_is_saved_and_still_raises(tmp_path):
    class Broken:
        can_fetch = True

        async def fetch(self, url):
            raise RuntimeError("blocked")

    rec = RecordIO(
        Broken(),
        tmp_path,
        {"query": "q", "type_hint": "auto", "depth": "quick", "today": "2026-12-17"},
    )
    with pytest.raises(RuntimeError):
        await rec.fetch("https://b.example")
    assert rec.pages["https://b.example"] == {"error": True, "reason": "blocked"}


def test_load_captures_skips_other_files(tmp_path):
    (tmp_path / "junk.json").write_text("not json")
    (tmp_path / "old.json").write_text(json.dumps({"format": 0}))
    (tmp_path / "live.jsonl").write_text("{}\n")
    assert load_captures(tmp_path) == {}


# ------------------------------------------------------------------ scorer


async def test_scorer_replay_is_identical_run_to_run(monkeypatch, tmp_path):
    rec_dir = tmp_path / "replay" / "2026-12-17"
    await _record(monkeypatch, rec_dir, type_hint="person")
    row = {
        "id": "person-01",
        "type": "person",
        "query": QUERY,
        "key_fields": ["name", "company"],
        "expect": {"company": "Acme"},
    }
    (tmp_path / "find.jsonl").write_text(json.dumps(row) + "\n")
    (rec_dir / "live.jsonl").write_text(json.dumps({"id": "person-01", "baseline_found": 7}) + "\n")
    monkeypatch.setattr(fs, "HERE", tmp_path)
    _no_live_gather(monkeypatch)

    out_dir = await fs.replay(str(rec_dir), "standard")
    first = (out_dir / "find.jsonl").read_text()
    card = (out_dir / "SCORECARD.md").read_text()
    out_dir2 = await fs.replay(str(rec_dir), "standard")
    assert out_dir2 == out_dir and (out_dir / "find.jsonl").read_text() == first
    assert "misses |" in card
    assert "| person | 1.0 | 7.0 | 1.00 | 1.00 | 0 |" in card
    assert card.rstrip().endswith("| 0 |")  # no misses
    assert json.loads(first)["misses"] == 0


async def test_scorer_replay_skips_questions_never_recorded(monkeypatch, tmp_path, capsys):
    rec_dir = tmp_path / "rec"
    await _record(monkeypatch, rec_dir, type_hint="person")
    rows = [
        {"id": "person-01", "type": "person", "query": QUERY, "key_fields": ["name"], "expect": {}},
        {"id": "paper-01", "type": "paper", "query": "x", "key_fields": ["title"], "expect": {}},
    ]
    (tmp_path / "find.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(fs, "HERE", tmp_path)
    await fs.replay(str(rec_dir), "standard")
    assert "not recorded (skipped): paper-01" in capsys.readouterr().out


async def test_scorer_replay_needs_recordings(tmp_path):
    with pytest.raises(SystemExit):
        await fs.replay(str(tmp_path), "standard")


async def test_scorer_flags_recordings_with_no_search_results(monkeypatch, tmp_path, capsys):
    rec_dir = tmp_path / "rec"
    _install(monkeypatch, {})  # every source returns nothing, as when engines fail
    eng = _engine(_Fetcher({}))
    eng.settings.find_record_dir = str(rec_dir)
    await run_mod.run_find(eng, QUERY, type_hint="person", today=TODAY)
    row = {
        "id": "person-01",
        "type": "person",
        "query": QUERY,
        "key_fields": ["name"],
        "expect": {},
    }
    (tmp_path / "find.jsonl").write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(fs, "HERE", tmp_path)
    await fs.replay(str(rec_dir), "standard")
    assert "suspect recordings" in capsys.readouterr().out


async def test_planned_pages_never_started_are_saved_as_cancelled(tmp_path):
    class Slow:
        can_fetch = True

        async def fetch(self, url):
            await asyncio.sleep(10)

    rec = RecordIO(
        Slow(),
        tmp_path,
        {"query": "q", "type_hint": "auto", "depth": "quick", "today": "2026-12-17"},
    )
    rec.planned(["https://a.example", "https://b.example"])
    task = asyncio.create_task(rec.fetch("https://a.example"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rec.save()
    [cap] = load_captures(tmp_path).values()
    assert cap["pages"]["https://a.example"] == {"cancelled": True}
    assert cap["pages"]["https://b.example"] == {"cancelled": True}


async def test_replay_with_read_budget_cutoff_has_zero_misses(monkeypatch, tmp_path):
    urls = [f"https://p{i}.example/item" for i in range(5)]
    _install(
        monkeypatch,
        {
            ("Recruiter Acme Berlin", "people"): [_c(u, f"Result {i}") for i, u in enumerate(urls)],
        },
    )

    class SlowFetcher:
        async def fetch(self, url, **_):
            await asyncio.sleep(0.2)
            return SimpleNamespace(url=url, body=TEAM_PAGE, is_html=True, content_type="text/html")

    new_depth = dict(run_mod.DEPTH)
    new_depth["standard"] = (2, 1, 0.05, 1)
    monkeypatch.setattr(run_mod, "DEPTH", new_depth)

    eng = _engine(SlowFetcher())
    eng.settings.find_record_dir = str(tmp_path)
    live = await run_mod.run_find(eng, QUERY, type_hint="person", depth="standard", today=TODAY)

    [cap] = load_captures(tmp_path).values()
    io = ReplayIO(cap)
    _no_live_gather(monkeypatch)
    rep = await run_mod.run_find(
        _engine(_Fetcher({})),
        QUERY,
        type_hint="person",
        depth="standard",
        today=TODAY,
        io=io,
    )
    assert io.misses == 0
    assert rep.results == live.results


async def test_replay_readable_preserves_old_captures_and_records_skipped(monkeypatch, tmp_path):
    u1, u2 = "https://acme.com/ok", "https://acme.com/blocked"
    _install(
        monkeypatch,
        {("Recruiter Acme Berlin", "people"): [_c(u1, "Ada"), _c(u2, "Bob")]},
    )

    class SkipFetcher:
        async def skip_reason(self, url):
            return "robots.txt" if url == u2 else None

        async def fetch(self, url, **_):
            return SimpleNamespace(url=url, body=TEAM_PAGE, is_html=True, content_type="text/html")

    eng = _engine(SkipFetcher())
    eng.settings.find_record_dir = str(tmp_path)
    live = await run_mod.run_find(eng, QUERY, type_hint="person", depth="quick", today=TODAY)
    assert live.stats["pages_skipped"] == 1
    assert live.stats["pages_skipped_by_reason"] == {"robots.txt": 1}

    [cap] = load_captures(tmp_path).values()
    assert cap["skipped"] == {u2: "robots.txt"}

    _no_live_gather(monkeypatch)
    io = ReplayIO(cap)
    rep = await run_mod.run_find(
        _engine(_Fetcher({})), QUERY, type_hint="person", depth="quick", today=TODAY, io=io
    )
    assert io.misses == 0
    assert rep.stats["pages_skipped"] == 1

    # Old capture without "skipped" keeps every URL unchanged
    old_cap = {k: v for k, v in cap.items() if k != "skipped"}
    old_cap["pages"][u2] = {"error": True, "reason": "disallowed by robots.txt"}
    io_old = ReplayIO(old_cap)
    rep_old = await run_mod.run_find(
        _engine(_Fetcher({})), QUERY, type_hint="person", depth="quick", today=TODAY, io=io_old
    )
    assert io_old.misses == 0
    assert rep_old.stats["pages_skipped"] == 0


async def test_replay_ats_records_and_preserves_old_captures(monkeypatch, tmp_path):
    from sift.pipeline.find.replay import RecordIO
    from sift.providers.ats import to_candidate

    cand = to_candidate(
        {
            "title": "Software Engineer",
            "company": "Helsing",
            "location": "Munich",
            "remote": None,
            "employment_type": "Full-time",
            "posted": "2026-12-20",
            "url": "https://job-boards.greenhouse.io/helsing/jobs/99",
            "department": "Engineering",
            "ats_id": "99",
        },
        "greenhouse",
    )

    seen_from = []

    class InnerIO:
        can_fetch = False

        async def ats(self, company, company_from=None):
            seen_from.append(company_from)
            return [cand], {"boards": 1, "jobs": 1, "errors": []}

        async def gather(self, t, variant, pages, want, stats):
            return []

    meta = {"query": "jobs at Helsing", "type_hint": "job", "depth": "quick", "today": str(TODAY)}
    rec = RecordIO(InnerIO(), tmp_path, meta)
    out = await run_mod.run_find(
        _engine(_Fetcher({})),
        "jobs at Helsing",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=rec,
    )
    assert out.stats["ats"]["jobs"] == 1
    assert seen_from == ["text"]
    [cap] = load_captures(tmp_path).values()
    assert "Helsing" in cap["ats"]

    _no_live_gather(monkeypatch)
    io = ReplayIO(cap)
    rep = await run_mod.run_find(
        _engine(_Fetcher({})), "jobs at Helsing", type_hint="job", depth="quick", today=TODAY, io=io
    )
    assert io.misses == 0
    assert rep.stats["ats"]["jobs"] == 1
    assert rep.results == out.results

    old_cap = {k: v for k, v in cap.items() if k != "ats"}
    io_old = ReplayIO(old_cap)
    rep_old = await run_mod.run_find(
        _engine(_Fetcher({})),
        "jobs at Helsing",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=io_old,
    )
    assert rep_old.stats["ats"] == {}

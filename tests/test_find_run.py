"""run_find with a fake engine: no network."""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from sift.pipeline.find import run as run_mod
from sift.pipeline.find.parse import UnknownType
from sift.providers.base import Candidate

TODAY = date(2026, 12, 17)


class _Fetcher:
    def __init__(self, pages):
        self.pages = pages
        self.fetched = []

    async def fetch(self, url, **kw):
        self.fetched.append(url)
        if url not in self.pages:
            raise RuntimeError("blocked")
        return SimpleNamespace(is_html=True, body=self.pages[url], url=url)


class _Quota:
    async def try_rate(self, *a):
        return True

    async def try_acquire(self, *a):
        return True


def _engine(fetcher=None, providers=()):
    return SimpleNamespace(
        settings=SimpleNamespace(listing_budget=1.0),
        fetcher=fetcher,
        quota=_Quota(),
        providers=list(providers),
        fallbacks=[],
        vertical_providers={},
    )


def _install(monkeypatch, by_variant):
    calls = []

    async def fake_vertical_candidates(engine, query, v, want, time_range, **kw):
        calls.append((query, v.name, kw.get("pages")))
        return {f"src:{v.name}": list(by_variant.get((query, v.name), []))}

    monkeypatch.setattr(run_mod, "_vertical_candidates", fake_vertical_candidates)
    return calls


def _c(url, title, snippet=""):
    return Candidate(url=url, title=title, snippet=snippet, source="sx")


async def test_person_find_end_to_end(monkeypatch):
    li = "https://www.linkedin.com/in/"
    _install(
        monkeypatch,
        {
            ("Recruiter Acme Berlin", "people"): [
                _c(li + "sarahyalvarez", "Sarah Alvarez - Senior Recruiter at Acme | LinkedIn"),
                _c(li + "bokim", "Bo Kim - Service Supervisor at Acme | LinkedIn"),
                _c(li + "cyd", "Cy Dee - Former Recruiter at Acme | LinkedIn"),
            ],
            ("Acme team Recruiter Berlin", "people-web"): [
                _c("https://acme.example/team", "Our team")
            ],
        },
    )
    team = (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@type": "Person",
                "name": "Sarah Alvarez",
                "jobTitle": "Recruiter",
                "worksFor": {"name": "Acme Inc."},
            }
        )
        + "</script>"
    )
    eng = _engine(_Fetcher({"https://acme.example/team": team}))
    out = await run_mod.run_find(eng, "recruiters @acme in berlin", depth="standard", today=TODAY)
    assert out.type == "person" and out.interpreted_as["company"] == "Acme"
    assert [r["fields"]["name"] for r in out.results] == [
        "Sarah Alvarez"
    ]  # supervisor + former out
    sarah = out.results[0]
    assert set(sarah["fields"]) == {
        "name",
        "title",
        "company",
        "location",
        "profile_url",
        "platform",
    }
    assert len(sarah["sources"]) == 2 and sarah["confidence_label"] in ("high", "medium")
    # filtered: the supervisor, the former recruiter, and the bare "Our team" result
    assert out.stats["filtered_out"] == 3 and out.stats["duplicates_merged"] == 1


async def test_quick_is_one_variant_and_exhaustive_digs_until_saturation(monkeypatch):
    calls = _install(monkeypatch, {})
    eng = _engine(_Fetcher({}))
    await run_mod.run_find(eng, "recruiters @acme", depth="quick", today=TODAY)
    assert len({q for q, _, _ in calls}) == 1
    calls.clear()
    out = await run_mod.run_find(eng, "recruiters @acme", depth="exhaustive", today=TODAY)
    assert out.stats["rounds"] == 2  # nothing new twice in a row -> stop
    assert max(p for _, _, p in calls) > run_mod.DEPTH["exhaustive"][0]  # went deeper


async def test_paper_uses_providers_without_fetching(monkeypatch):
    _install(monkeypatch, {})

    class OpenAlex:
        name = "openalex"
        rate_limit = None

        async def search(self, q, limit, time_range=None):
            return [
                Candidate(
                    url="https://openalex.org/W1",
                    title="Sleep and memory in teens",
                    snippet="",
                    source="openalex",
                    extra={"year": 2025, "authors": ["A"], "doi": "10.1/x"},
                )
            ]

    fetcher = _Fetcher({})
    out = await run_mod.run_find(
        _engine(fetcher, [OpenAlex()]),
        "2025 studies on sleep and memory",
        depth="standard",
        today=TODAY,
    )
    assert out.type == "paper" and out.results[0]["fields"]["doi"] == "10.1/x"
    assert fetcher.fetched == []


async def test_unknown_type():
    with pytest.raises(UnknownType):
        await run_mod.run_find(_engine(), "hello there", today=TODAY)


async def test_min_confidence_and_max_results(monkeypatch):
    _install(
        monkeypatch,
        {
            ("used road bikes", "shopping"): [
                _c(f"https://shop{i}.example/p", f"Road bike {i}", f"€{500 + i}") for i in range(10)
            ],
        },
    )
    out = await run_mod.run_find(
        _engine(_Fetcher({})),
        "used road bikes under €800",
        depth="quick",
        max_results=3,
        today=TODAY,
    )
    assert len(out.results) == 3
    strict = await run_mod.run_find(
        _engine(_Fetcher({})),
        "used road bikes under €800",
        depth="quick",
        min_confidence=0.99,
        today=TODAY,
    )
    assert strict.results == []


async def test_stats_include_sources_and_error_messages(monkeypatch):
    _install(
        monkeypatch,
        {
            ("Recruiter Acme Berlin", "people"): [
                _c("https://www.linkedin.com/in/a", "A - Recruiter at Acme"),
            ],
        },
    )
    out = await run_mod.run_find(
        _engine(_Fetcher({})),
        "recruiters @acme in berlin",
        type_hint="person",
        depth="quick",
        today=TODAY,
    )
    assert out.stats["sources"]["src:people"] == 1
    assert out.stats["source_error_messages"] == {}

    async def err_vertical(engine, query, v, want, time_range, **kw):
        kw["errors"]["searxng:sites"] = "boom"
        return {}

    monkeypatch.setattr(run_mod, "_vertical_candidates", err_vertical)
    out2 = await run_mod.run_find(
        _engine(_Fetcher({})),
        "recruiters @acme in berlin",
        type_hint="person",
        depth="quick",
        today=TODAY,
    )
    assert out2.stats["source_error_messages"] == {"searxng:sites": "boom"}


async def test_per_host_concurrency_and_page_cap(monkeypatch):
    big = [_c(f"https://www.big.example/p/{i}", f"Big {i}") for i in range(10)]
    small = [_c(f"https://other.example/p/{i}", f"Small {i}") for i in range(2)]
    _install(monkeypatch, {("Recruiter Acme Berlin", "people"): big + small})

    in_flight: dict[str, int] = {}
    max_in_flight: dict[str, int] = {}
    fetched: list[str] = []

    class TrackingFetcher:
        async def fetch(self, url, **_):
            host = "big" if "big.example" in url else "other"
            in_flight[host] = in_flight.get(host, 0) + 1
            max_in_flight[host] = max(max_in_flight.get(host, 0), in_flight[host])
            try:
                await asyncio.sleep(0.02)
                fetched.append(url)
                return SimpleNamespace(is_html=True, body="<p>ok</p>", url=url)
            finally:
                in_flight[host] -= 1

    out = await run_mod.run_find(
        _engine(TrackingFetcher()),
        "recruiters @acme in berlin",
        type_hint="person",
        depth="quick",
        today=TODAY,
    )
    assert max_in_flight["big"] <= 2
    assert sum(1 for u in fetched if "big.example" in u) == 6
    assert sum(1 for u in fetched if "other.example" in u) == 2
    assert out.stats["pages_capped_per_site"] == 4


async def test_readable_drops_skipped_urls_and_records_reasons(monkeypatch):
    urls = [f"https://site{i}.example/p" for i in range(5)]
    _install(
        monkeypatch,
        {("Recruiter Acme Berlin", "people"): [_c(u, f"N{i}") for i, u in enumerate(urls)]},
    )

    fetched: list[str] = []

    class FakeIO:
        can_fetch = True

        async def gather(self, t, variant, pages, want, stats):
            return [_c(u, f"N{i}") for i, u in enumerate(urls)]

        async def readable(self, us):
            kept = [u for u in us if not u.endswith(("site1.example/p", "site3.example/p"))]
            skipped = {
                u: "robots.txt" for u in us if u.endswith(("site1.example/p", "site3.example/p"))
            }
            return kept, skipped

        async def fetch(self, url):
            fetched.append(url)
            return SimpleNamespace(is_html=True, body="<p>ok</p>", url=url)

    out = await run_mod.run_find(
        _engine(None),
        "recruiters @acme in berlin",
        type_hint="person",
        depth="quick",
        today=TODAY,
        io=FakeIO(),
    )
    assert len(fetched) == 3
    assert out.stats["pages_skipped"] == 2
    assert out.stats["pages_skipped_by_reason"] == {"robots.txt": 2}


async def test_per_site_cap_shares_subdomains_via_site_key(monkeypatch):
    urls = [
        "https://ca.linkedin.com/in/1",
        "https://ca.linkedin.com/in/2",
        "https://uk.linkedin.com/in/3",
        "https://uk.linkedin.com/in/4",
        "https://linkedin.com/in/5",
        "https://linkedin.com/in/6",
        "https://fr.linkedin.com/in/7",
        "https://de.linkedin.com/in/8",
    ]
    _install(
        monkeypatch,
        {("Recruiter Acme Berlin", "people"): [_c(u, f"L{i}") for i, u in enumerate(urls)]},
    )

    fetched: list[str] = []

    class TrackingFetcher:
        async def fetch(self, url, **_):
            fetched.append(url)
            return SimpleNamespace(is_html=True, body="<p>ok</p>", url=url)

    out = await run_mod.run_find(
        _engine(TrackingFetcher()),
        "recruiters @acme in berlin",
        type_hint="person",
        depth="quick",
        today=TODAY,
    )
    assert len(fetched) == run_mod.PER_HOST_PAGES
    assert out.stats["pages_capped_per_site"] == len(urls) - run_mod.PER_HOST_PAGES


async def test_position_guessed_company_ranks_softly():
    cands = [
        _c("https://job-boards.greenhouse.io/helsing/jobs/1", "Software Engineer - Helsing"),
        _c(
            "https://job-boards.greenhouse.io/helsing/jobs/2",
            "Software Engineer - Backend - Helsing",
        ),
        _c("https://job-boards.greenhouse.io/acme/jobs/1", "Software Engineer - Acme"),
        _c("https://job-boards.greenhouse.io/acme/jobs/2", "Software Engineer - Platform - Acme"),
    ]

    class FakeIO:
        can_fetch = False

        async def gather(self, t, variant, pages, want, stats):
            return list(cands)

    out = await run_mod.run_find(
        _engine(None),
        "Helsing software engineer",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=FakeIO(),
    )
    assert out.interpreted_as["company"] == "Helsing"
    assert out.interpreted_as["company_from"] == "position"
    assert "company" in out.stats["relaxed"]
    assert len(out.results) == 4
    assert [r["fields"]["company"] for r in out.results[:2]] == ["Helsing", "Helsing"]
    assert all(r["matched"]["company"] is False for r in out.results[2:])


async def test_text_company_is_hard_filter():
    cands = [
        _c("https://job-boards.greenhouse.io/helsing/jobs/1", "Software Engineer - Helsing"),
        _c(
            "https://job-boards.greenhouse.io/helsing/jobs/2",
            "Software Engineer - Backend - Helsing",
        ),
        _c("https://job-boards.greenhouse.io/acme/jobs/1", "Software Engineer - Acme"),
        _c("https://job-boards.greenhouse.io/acme/jobs/2", "Software Engineer - Platform - Acme"),
    ]

    class FakeIO:
        can_fetch = False

        async def gather(self, t, variant, pages, want, stats):
            return list(cands)

    out = await run_mod.run_find(
        _engine(None),
        "software engineer jobs at Helsing",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=FakeIO(),
    )
    assert out.interpreted_as["company"] == "Helsing"
    assert out.interpreted_as["company_from"] == "text"
    assert "company" not in out.stats["relaxed"]
    assert len(out.results) == 2
    assert all(r["fields"]["company"] == "Helsing" for r in out.results)


async def test_ats_boards_used_for_company_job_query_and_skipped_without_company():
    from sift.pipeline.find.records import from_candidate
    from sift.pipeline.find.types import TYPES
    from sift.providers.ats import to_candidate

    ats_cands = [
        to_candidate(
            {
                "title": f"Software Engineer {i}",
                "company": "Helsing",
                "location": "Munich, Germany",
                "remote": None,
                "employment_type": "Full-time",
                "posted": "2026-12-20",
                "url": f"https://job-boards.greenhouse.io/helsing/jobs/{i}",
                "department": "Engineering",
                "ats_id": str(i),
            },
            "greenhouse",
        )
        for i in range(5)
    ]
    rec = from_candidate(TYPES["job"], ats_cands[0])
    assert rec["location"] == "Munich, Germany"
    assert rec["_structured"] is True

    fetched: list[str] = []
    ats_calls: list[str] = []

    class FakeIO:
        can_fetch = True

        async def ats(self, company, company_from=None):
            ats_calls.append(company)
            return ats_cands, {"boards": 1, "jobs": 5, "errors": []}

        async def gather(self, t, variant, pages, want, stats):
            return [_c(f"https://other.example/j/{i}", f"Dev {i} - Acme") for i in range(3)]

        async def fetch(self, url):
            fetched.append(url)
            return SimpleNamespace(is_html=True, body="<p>ok</p>", url=url)

    out = await run_mod.run_find(
        _engine(None),
        "software engineer jobs at Helsing",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=FakeIO(),
    )
    assert ats_calls == ["Helsing"]
    assert out.stats["ats"]["jobs"] == 5
    assert sum(1 for r in out.results if r["fields"]["company"] == "Helsing") >= 5
    assert not any("greenhouse.io" in u for u in fetched)

    ats_calls.clear()
    out2 = await run_mod.run_find(
        _engine(None),
        "rust engineer jobs in Berlin",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=FakeIO(),
    )
    assert ats_calls == []
    assert out2.stats["ats"] == {}


async def test_live_io_ats_discovery_dead_and_error():
    from sift.config import Settings
    from sift.providers.ats import AtsBoard, AtsFetch

    job = {
        "title": "SWE",
        "company": "Helsing",
        "location": "Munich",
        "remote": None,
        "employment_type": "Full-time",
        "posted": "2026-12-20",
        "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
        "department": "Eng",
        "ats_id": "1",
    }

    def make_env(known_boards, responses, settings=None):
        events = []
        calls = []

        class FakeClient:
            async def fetch_board(self, board, company_hint=None):
                calls.append((board.kind, board.slug))
                return responses.get((board.kind, board.slug), AtsFetch([], missing=True))

        class FakeBoards:
            async def for_company(self, company, limit):
                return list(known_boards)

            async def remember(self, board, company):
                events.append(("remember", board.kind, board.slug, company))

            async def mark_fetched(self, board, count):
                events.append(("mark_fetched", board.kind, board.slug, count))

            async def mark_missing(self, board):
                events.append(("mark_missing", board.kind, board.slug))

        io = run_mod.LiveIO(
            SimpleNamespace(
                ats_client=FakeClient(), ats_boards=FakeBoards(), settings=settings or Settings()
            )
        )
        return io, events, calls

    lv = AtsBoard("lever", "helsing", "helsing", False)
    io1, ev1, _ = make_env(
        [(lv, "Helsing")],
        {
            ("lever", "helsing"): AtsFetch([], missing=True),
            ("greenhouse", "helsing"): AtsFetch([job, job, job], board_name="Helsing"),
        },
    )
    cands1, st1 = await io1.ats("Helsing", "known")
    assert len(cands1) == 3
    assert st1 == {
        "boards": 1,
        "jobs": 3,
        "errors": [],
        "dead": ["lever:helsing"],
        "guessed": 2,
        "discovered": ["greenhouse:helsing"],
        "mirrors": [],
    }
    assert ("mark_missing", "lever", "helsing") in ev1
    assert ("remember", "greenhouse", "helsing", "Helsing") in ev1
    assert ("mark_fetched", "greenhouse", "helsing", 3) in ev1

    io2, _, calls2 = make_env([(lv, "Helsing")], {("lever", "helsing"): AtsFetch([job] * 5)})
    _, st2 = await io2.ats("Helsing", "known")
    assert st2["guessed"] == 0 and len(calls2) == 1

    io3, _, _ = make_env(
        [(lv, "Helsing")], {("lever", "helsing"): AtsFetch([], error="lever:helsing: timeout")}
    )
    _, st3 = await io3.ats("Helsing", "known")
    assert st3["guessed"] == 0 and st3["errors"] == ["lever:helsing: timeout"]

    io4, ev4, _ = make_env([(lv, "Helsing")], {("lever", "helsing"): AtsFetch([])})
    _, st4 = await io4.ats("Helsing", "known")
    assert ("mark_fetched", "lever", "helsing", 0) in ev4 and st4["guessed"] == 2

    io5, _, calls5 = make_env([], {}, settings=Settings(ats_discover=False))
    _, st5 = await io5.ats("Helsing", "known")
    assert st5["guessed"] == 0 and calls5 == []


async def test_live_io_ats_drops_mirror_boards():
    from sift.config import Settings
    from sift.providers.ats import AtsBoard, AtsFetch

    def make_jobs(kind, host, count=3):
        return [
            {
                "title": f"Software Engineer {i}",
                "company": "Helsing",
                "location": "Berlin",
                "remote": None,
                "employment_type": "Full-time",
                "posted": "2026-12-20",
                "url": f"https://{host}/helsing/jobs/{i}",
                "department": "Eng",
                "ats_id": f"{kind}-{i}",
            }
            for i in range(count)
        ]

    gh = AtsBoard("greenhouse", "helsing", "helsing", False)
    ash = AtsBoard("ashby", "helsing", "helsing", False)
    events = []

    class FakeClient:
        async def fetch_board(self, board, company_hint=None):
            if board.kind == "greenhouse":
                return AtsFetch(make_jobs("gh", "job-boards.greenhouse.io", 3))
            return AtsFetch(make_jobs("ash", "jobs.ashbyhq.com", 3))

    class FakeBoards:
        async def for_company(self, company, limit):
            return [(gh, "Helsing"), (ash, "Helsing")]

        async def remember(self, board, company):
            events.append(("remember", board.kind, board.slug, company))

        async def mark_fetched(self, board, count):
            events.append(("mark_fetched", board.kind, board.slug, count))

        async def mark_missing(self, board):
            events.append(("mark_missing", board.kind, board.slug))

    io = run_mod.LiveIO(
        SimpleNamespace(ats_client=FakeClient(), ats_boards=FakeBoards(), settings=Settings())
    )
    cands, st = await io.ats("Helsing", "known")
    assert len(cands) == 3
    assert all(c.source == "greenhouse" for c in cands)
    assert st["mirrors"] == ["ashby:helsing"]
    assert st["jobs"] == 3
    assert ("mark_fetched", "greenhouse", "helsing", 3) in events
    assert ("mark_fetched", "ashby", "helsing", 3) in events


async def test_dead_board_jobs_dropped_only_when_all_links_dead():
    from sift.providers.ats import to_candidate

    dead_url = "https://www.jobs.lever.co/Helsing/27205cbf-d3cd-42ef-a525-3d8f0edf1c68"
    other_url = "https://example.com/jobs/helsing-test-automation"
    ats_cands = [
        to_candidate(
            {
                "title": f"Software Engineer {i}",
                "company": "Helsing",
                "location": "Berlin",
                "remote": None,
                "employment_type": "Full-time",
                "posted": "2026-12-20",
                "url": f"https://job-boards.greenhouse.io/helsing/jobs/{i}",
                "department": "Eng",
                "ats_id": str(i),
            },
            "greenhouse",
        )
        for i in range(3)
    ]

    def make_io(gathered, ats_stats):
        class FakeIO:
            can_fetch = False

            async def ats(self, company, company_from=None):
                return ats_cands, ats_stats

            async def gather(self, t, variant, pages, want, stats):
                return list(gathered)

        return FakeIO()

    # 1. Only link is on dead Lever board -> dropped
    out1 = await run_mod.run_find(
        _engine(None),
        "Helsing software engineer",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=make_io(
            [_c(dead_url, "Software Engineer - Test Automation - Helsing")],
            {"boards": 2, "jobs": 3, "errors": [], "dead": ["lever:helsing"]},
        ),
    )
    assert out1.stats["dead_board_dropped"] == 1
    assert not any(dead_url in r["sources"] for r in out1.results)

    # 2. Same job on dead Lever URL AND another host -> merged, kept
    out2 = await run_mod.run_find(
        _engine(None),
        "Helsing software engineer",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=make_io(
            [
                _c(dead_url, "Software Engineer Test Automation - Helsing - Berlin"),
                _c(other_url, "Software Engineer Test Automation - Helsing - Berlin"),
            ],
            {"boards": 2, "jobs": 3, "errors": [], "dead": ["lever:helsing"]},
        ),
    )
    assert out2.stats["dead_board_dropped"] == 0
    assert any(other_url in r["sources"] for r in out2.results)

    # 3. No "dead" in stats -> nothing dropped
    out3 = await run_mod.run_find(
        _engine(None),
        "Helsing software engineer",
        type_hint="job",
        depth="quick",
        today=TODAY,
        io=make_io(
            [_c(dead_url, "Software Engineer - Test Automation - Helsing")],
            {},
        ),
    )
    assert out3.stats["dead_board_dropped"] == 0
    assert any(dead_url in r["sources"] for r in out3.results)

import json
import re
from pathlib import Path

import pytest

from sift.providers.ats import (
    JOB_KEYS,
    AtsBoard,
    board_from_url,
    normalize_ashby,
    normalize_greenhouse,
    normalize_lever,
    to_candidate,
)

FIX = Path(__file__).parent / "fixtures" / "ats"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://job-boards.greenhouse.io/helsing/jobs/4741242101",
            AtsBoard("greenhouse", "helsing", "helsing", False),
        ),
        (
            "https://job-boards.eu.greenhouse.io/helsing/jobs/4125061101",
            AtsBoard("greenhouse", "helsing", "helsing", True),
        ),
        (
            "https://boards.greenhouse.io/embed/job_board?for=acme",
            AtsBoard("greenhouse", "acme", "acme", False),
        ),
        (
            "https://www.jobs.lever.co/Helsing/27205cbf-d3cd-42ef-a525-3d8f0edf1c68",
            AtsBoard("lever", "helsing", "Helsing", False),
        ),
        (
            "https://jobs.eu.lever.co/acme/123e4567-e89b-12d3-a456-426614174000",
            AtsBoard("lever", "acme", "acme", True),
        ),
        (
            "https://jobs.ashbyhq.com/deepslate",
            AtsBoard("ashby", "deepslate", "deepslate", False),
        ),
        ("https://jobs.ashbyhq.com/", None),
        ("https://example.com/helsing/jobs/1", None),
        ("https://job-boards.greenhouse.io/12345", None),
    ],
)
def test_board_from_url(url, expected):
    assert board_from_url(url) == expected


def test_normalizers_on_fixtures():
    gh = normalize_greenhouse(json.loads((FIX / "greenhouse_jobs.json").read_text()))
    assert len(gh) == 3
    assert gh[0]["title"] == "AI Research Engineer - GPU Simulation"
    for j in gh:
        assert set(j.keys()) == set(JOB_KEYS)
        assert j["title"] and j["url"]
        assert j["posted"] is None or DATE_RE.match(j["posted"])

    lv = normalize_lever(json.loads((FIX / "lever_postings.json").read_text()))
    assert len(lv) == 3
    assert lv[0]["title"] == "Administrative Business Partner, Product"
    for j in lv:
        assert set(j.keys()) == set(JOB_KEYS)
        assert j["title"] and j["url"]
        assert j["posted"] is None or DATE_RE.match(j["posted"])

    ab = normalize_ashby(json.loads((FIX / "ashby_board.json").read_text()))
    assert len(ab) == 3
    assert ab[0]["title"] == "Backend Engineer (m/f/d)"
    for j in ab:
        assert set(j.keys()) == set(JOB_KEYS)
        assert j["title"] and j["url"]
        assert j["posted"] is None or DATE_RE.match(j["posted"])


def test_lever_created_at_ms():
    jobs = normalize_lever(
        [
            {
                "id": "abc",
                "text": "Engineer",
                "hostedUrl": "https://jobs.lever.co/x/abc",
                "createdAt": 1734652800000,
            }
        ]
    )
    assert jobs[0]["posted"] == "2024-12-20"


def test_to_candidate():
    job = {
        "title": "Software Engineer",
        "company": "Helsing",
        "location": "Munich",
        "remote": None,
        "employment_type": "Full-time",
        "posted": "2026-12-20",
        "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
        "department": "Engineering",
        "ats_id": "1",
    }
    c = to_candidate(job, "greenhouse")
    assert c.title.endswith(" at Helsing")
    assert c.source == "greenhouse"
    assert c.extra["ats_job"]["company"] == "Helsing"


async def test_ats_client_greenhouse_cache_and_ttl():
    import fakeredis
    import httpx

    from sift.config import Settings
    from sift.providers.ats import AtsClient

    gh_jobs = json.loads((FIX / "greenhouse_jobs.json").read_text())
    gh_board = json.loads((FIX / "greenhouse_board.json").read_text())
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.path.endswith("/jobs"):
            return httpx.Response(200, json=gh_jobs)
        return httpx.Response(200, json=gh_board)

    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AtsClient(http, r, Settings())
        board = AtsBoard("greenhouse", "helsing", "helsing", False)
        jobs, err = await client.fetch(board)
        assert err is None
        assert len(jobs) == 3
        assert all(j["company"] == "Helsing" for j in jobs)
        assert 21500 < await r.ttl("sift:ats:greenhouse:helsing") <= 21600
        n_calls = len(calls)

        jobs2, err2 = await client.fetch(board)
        assert err2 is None and len(jobs2) == 3
        assert len(calls) == n_calls


async def test_ats_client_404_cached_and_timeout_not_cached():
    import fakeredis
    import httpx

    from sift.config import Settings
    from sift.providers.ats import AtsClient

    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if "missing" in req.url.path:
            return httpx.Response(404)
        raise httpx.ReadTimeout("slow")

    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AtsClient(http, r, Settings())
        jobs, err = await client.fetch(AtsBoard("greenhouse", "missing", "missing", False))
        assert jobs == [] and err is None
        assert await r.get("sift:ats:greenhouse:missing") == "missing"
        n_calls = len(calls)
        jobs2, err2 = await client.fetch(AtsBoard("greenhouse", "missing", "missing", False))
        assert jobs2 == [] and err2 is None and len(calls) == n_calls

        j3, e3 = await client.fetch(AtsBoard("greenhouse", "acme", "acme", False))
        assert j3 == [] and e3 == "greenhouse:acme: timeout"
        assert await r.get("sift:ats:greenhouse:acme") is None


async def test_ats_client_lever_hint_and_max_jobs():
    import fakeredis
    import httpx

    from sift.config import Settings
    from sift.providers.ats import AtsClient

    lv_jobs = json.loads((FIX / "lever_postings.json").read_text())

    def handler(req: httpx.Request) -> httpx.Response:
        if "big" in req.url.path:
            big = [
                {**lv_jobs[0], "id": str(i), "hostedUrl": f"https://jobs.lever.co/big/{i}"}
                for i in range(600)
            ]
            return httpx.Response(200, json=big)
        return httpx.Response(200, json=lv_jobs)

    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AtsClient(http, r, Settings(ats_max_jobs_per_board=500))
        jobs, err = await client.fetch(
            AtsBoard("lever", "zoox", "zoox", False), company_hint="Zoox"
        )
        assert err is None and all(j["company"] == "Zoox" for j in jobs)

        jobs_big, err_big = await client.fetch(AtsBoard("lever", "big", "big", False))
        assert err_big is None and len(jobs_big) == 500


def test_slug_guesses_and_names_match():
    from sift.providers.ats import names_match, slug_guesses

    assert slug_guesses("Helsing") == ["helsing"]
    assert slug_guesses("Foobarqux Industries") == [
        "foobarquxindustries",
        "foobarqux-industries",
    ]
    assert slug_guesses("Tesla, Inc.") == ["tesla"]
    assert slug_guesses("HP") == []
    assert slug_guesses("X") == []

    assert names_match("Helsing", "helsing") is True
    assert names_match("Scale AI", "Scale") is True
    assert names_match("Acme Robotics", "Zoox") is False
    assert names_match(None, "Helsing") is False
    assert names_match("Ab", "Abc") is False


async def test_fetch_board_detail_and_old_cache_format():
    import fakeredis
    import httpx

    from sift.config import Settings
    from sift.providers.ats import AtsClient

    gh_jobs = json.loads((FIX / "greenhouse_jobs.json").read_text())
    gh_board = json.loads((FIX / "greenhouse_board.json").read_text())
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if "missing" in req.url.path:
            return httpx.Response(404)
        if "acme" in req.url.path:
            raise httpx.ReadTimeout("slow")
        if req.url.path.endswith("/jobs"):
            return httpx.Response(200, json=gh_jobs)
        return httpx.Response(200, json=gh_board)

    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AtsClient(http, r, Settings())
        b = AtsBoard("greenhouse", "helsing", "helsing", False)
        f1 = await client.fetch_board(b)
        assert f1.missing is False and f1.error is None and f1.board_name == "Helsing"
        assert len(f1.jobs) == 3
        n = len(calls)
        f2 = await client.fetch_board(b)
        assert f2.board_name == "Helsing" and len(calls) == n

        fm1 = await client.fetch_board(AtsBoard("greenhouse", "missing", "missing", False))
        assert fm1.missing is True
        n2 = len(calls)
        fm2 = await client.fetch_board(AtsBoard("greenhouse", "missing", "missing", False))
        assert fm2.missing is True and len(calls) == n2

        ft = await client.fetch_board(AtsBoard("greenhouse", "acme", "acme", False))
        assert ft.missing is False and ft.error == "greenhouse:acme: timeout"

        old_job = {"title": "SWE", "company": "Zoox", "url": "https://jobs.lever.co/zoox/1"}
        await r.set("sift:ats:lever:zoox", json.dumps([old_job]), ex=3600)
        n3 = len(calls)
        fo = await client.fetch_board(AtsBoard("lever", "zoox", "zoox", False))
        assert len(fo.jobs) == 1 and fo.board_name is None and len(calls) == n3


async def test_discover_boards_rules():
    from sift.providers.ats import AtsFetch, discover_boards

    def make_fake(mapping):
        calls = []

        class FakeClient:
            async def fetch_board(self, board, company_hint=None):
                calls.append((board.kind, board.slug))
                return mapping.get((board.kind, board.slug), AtsFetch([], missing=True))

        return FakeClient(), calls

    job = {"title": "SWE", "company": "Helsing", "url": "https://example.com/1"}
    fc1, _ = make_fake({("greenhouse", "helsing"): AtsFetch([job, job, job], board_name="Helsing")})
    acc, tried = await discover_boards(fc1, "Helsing", "known", set())
    assert len(acc) == 1 and acc[0][2] == "Helsing" and tried == 3

    fc2, _ = make_fake({("greenhouse", "helsing"): AtsFetch([job], board_name="Acme Defense")})
    acc2, _ = await discover_boards(fc2, "Helsing", "known", set())
    assert acc2 == []

    fc3, _ = make_fake({("lever", "zoox"): AtsFetch([job, job])})
    acc3_ok, _ = await discover_boards(fc3, "Zoox", "text", set())
    assert len(acc3_ok) == 1 and acc3_ok[0][2] == "Zoox"
    acc3_pos, _ = await discover_boards(fc3, "Zoox", "position", set())
    assert acc3_pos == []
    acc3_none, _ = await discover_boards(fc3, "Zoox", None, set())
    assert acc3_none == []

    fc4, _ = make_fake({("greenhouse", "helsing"): AtsFetch([], board_name="Helsing")})
    assert (await discover_boards(fc4, "Helsing", "known", set()))[0] == []

    fc5, calls5 = make_fake({})
    _, tried5 = await discover_boards(fc5, "Helsing", "known", {("lever", "helsing")})
    assert ("lever", "helsing") not in calls5 and tried5 == 2

    fc6, calls6 = make_fake({})
    assert await discover_boards(fc6, "HP", "known", set()) == ([], 0) and calls6 == []

    fc7, _ = make_fake({})
    assert await discover_boards(fc7, "Foobarqux Industries", "text", set()) == ([], 6)


def test_drop_mirror_boards():
    from sift.providers.ats import drop_mirror_boards

    gh = AtsBoard("greenhouse", "helsing", "helsing", False)
    ash = AtsBoard("ashby", "helsing", "helsing", False)
    lv = AtsBoard("lever", "helsing", "helsing", False)

    # 1. Greenhouse and Ashby with same 10 titles (case + trailing space diff) -> keep greenhouse
    t10_gh = [{"title": f"Role {i}"} for i in range(10)]
    t10_ash = [{"title": f"role {i} "} for i in range(10)]
    kept1, dropped1 = drop_mirror_boards([(gh, t10_gh), (ash, t10_ash)])
    assert [b.kind for b, _ in kept1] == ["greenhouse"]
    assert dropped1 == ["ashby:helsing"]

    # 2. Ashby 12 jobs, Greenhouse 10 jobs, 9/10 shared -> keep Ashby (more jobs)
    t12_ash = [{"title": f"Role {i}"} for i in range(12)]
    t10_gh2 = [{"title": f"Role {i}"} for i in range(9)] + [{"title": "Unique GH"}]
    kept2, dropped2 = drop_mirror_boards([(gh, t10_gh2), (ash, t12_ash)])
    assert [b.kind for b, _ in kept2] == ["ashby"]
    assert dropped2 == ["greenhouse:helsing"]

    # 3. 5/10 shared (50%) -> both kept
    t10_a = [{"title": f"Shared {i}"} for i in range(5)] + [{"title": f"A{i}"} for i in range(5)]
    t10_b = [{"title": f"Shared {i}"} for i in range(5)] + [{"title": f"B{i}"} for i in range(5)]
    kept3, dropped3 = drop_mirror_boards([(gh, t10_a), (ash, t10_b)])
    assert len(kept3) == 2 and dropped3 == []

    # 4. 2 and 2 identical titles -> both kept (small < 3)
    t2 = [{"title": "Eng 1"}, {"title": "Eng 2"}]
    kept4, dropped4 = drop_mirror_boards([(gh, t2), (ash, t2)])
    assert len(kept4) == 2 and dropped4 == []

    # 5. Kept boards preserve original input order (lever, greenhouse)
    t5_lv = [{"title": f"Lever {i}"} for i in range(5)]
    t5_gh = [{"title": f"GH {i}"} for i in range(5)]
    kept5, dropped5 = drop_mirror_boards([(lv, t5_lv), (gh, t5_gh)])
    assert [b.kind for b, _ in kept5] == ["lever", "greenhouse"] and dropped5 == []

    # 6. Empty input
    assert drop_mirror_boards([]) == ([], [])

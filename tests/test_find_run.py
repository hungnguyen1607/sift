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

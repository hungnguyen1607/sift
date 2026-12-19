from types import SimpleNamespace

import httpx
import respx

from sift.pipeline.listing import _sites_search
from sift.providers import SearXNGProvider
from sift.providers.engine_health import EngineHealth


def _engine(sx, site_search_engines="yahoo,google,duckduckgo"):
    return SimpleNamespace(
        settings=SimpleNamespace(site_search_engines=site_search_engines),
        providers=[sx],
        fallbacks=[],
        quota=None,
    )


@respx.mock
async def test_sites_search_uses_site_engines_and_skips_cooling():
    health = EngineHealth()
    health.report([["google", "CAPTCHA"]])
    route = respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "RN at Acme",
                    "url": "https://jobs.lever.co/acme/1",
                    "engine": "yahoo",
                }
            ]
        }
    )
    async with httpx.AsyncClient() as c:
        sx = SearXNGProvider(c, "http://searxng:8080", health=health)
        found = await _sites_search(
            _engine(sx),
            sx,
            "Registered Nurse",
            ("jobs.lever.co",),
            1,
            None,
            pages=1,
            budget_s=2.0,
            plain_query="Registered Nurse jobs",
            plain_ok=lambda u: "/jobs/" in u,
        )
    assert [r.url for r in found] == ["https://jobs.lever.co/acme/1"]
    assert route.call_count == 1  # plain fallback did NOT run
    engines_sent = route.calls.last.request.url.params["engines"]
    assert engines_sent == "yahoo,duckduckgo"
    assert "bing" not in engines_sent and "brave" not in engines_sent


@respx.mock
async def test_sites_search_falls_back_to_plain_when_all_site_engines_cooling():
    health = EngineHealth()
    health.report(
        [
            ["yahoo", "Too many requests"],
            ["google", "Too many requests"],
            ["duckduckgo", "Too many requests"],
        ]
    )
    route = respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {"title": "Job", "url": "https://ca.indeed.com/jobs/123", "engine": "bing"},
                {"title": "Junk", "url": "https://cookbook.example/pasta", "engine": "bing"},
            ]
        }
    )
    async with httpx.AsyncClient() as c:
        sx = SearXNGProvider(c, "http://searxng:8080", health=health)
        found = await _sites_search(
            _engine(sx),
            sx,
            "Registered Nurse",
            ("jobs.lever.co",),
            1,
            None,
            pages=1,
            budget_s=2.0,
            plain_query="Registered Nurse jobs",
            plain_ok=lambda u: "/jobs/" in u,
        )
    assert route.call_count == 1  # only the plain fallback hit SearXNG
    params = route.calls.last.request.url.params
    assert params["q"] == "Registered Nurse jobs"
    assert "site:" not in params["q"]
    assert "engines" not in params
    assert [r.url for r in found] == ["https://ca.indeed.com/jobs/123"]


@respx.mock
async def test_sites_search_skips_plain_fallback_when_url_ok_is_none():
    health = EngineHealth()
    health.report(
        [
            ["yahoo", "Too many requests"],
            ["google", "Too many requests"],
            ["duckduckgo", "Too many requests"],
        ]
    )
    route = respx.get("http://searxng:8080/search").respond(json={"results": []})
    async with httpx.AsyncClient() as c:
        sx = SearXNGProvider(c, "http://searxng:8080", health=health)
        try:
            await _sites_search(
                _engine(sx),
                sx,
                "Registered Nurse",
                ("jobs.lever.co",),
                10,
                None,
                pages=1,
                budget_s=2.0,
                plain_query="Registered Nurse jobs",
                plain_ok=None,
            )
        except Exception:
            pass
    assert route.call_count == 0

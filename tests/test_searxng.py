import httpx
import pytest
import respx

from sift.providers import SearXNGProvider


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as c:
        yield c


@respx.mock
async def test_searxng_search_maps_results(client):
    route = respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "Postgres JSONB",
                    "url": "https://pg.example/jsonb",
                    "content": "<b>jsonb</b> is a binary format",
                    "engine": "google",
                    "score": 0.9,
                },
                {"title": None, "url": "https://x.example/", "content": ""},
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    results = await p.search("postgres json", 5)
    assert results[0].url == "https://pg.example/jsonb"
    assert results[0].title == "Postgres JSONB"
    assert results[0].snippet == "jsonb is a binary format"  # tags stripped
    assert results[0].source == "searxng"
    assert results[1].title == "https://x.example/"  # falls back to url
    params = route.calls.last.request.url.params
    assert params["format"] == "json" and params["categories"] == "general"


@respx.mock
async def test_searxng_respects_limit(client):
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {"title": str(i), "url": f"https://x.example/{i}", "content": "c"}
                for i in range(10)
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    assert len(await p.search("q", 3)) == 3


@respx.mock
async def test_searxng_drops_hostless_and_non_http_urls(client):
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {"title": "broken", "url": "http:///go/v1/abc", "engine": "brave"},
                {"title": "ftp", "url": "ftp://ok.example/a", "engine": "bing"},
                {"title": "ok", "url": "https://ok.example/a", "engine": "bing"},
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    results = await p.search_category("q", "general", 10)
    assert [r.url for r in results] == ["https://ok.example/a"]


@respx.mock
async def test_searxng_engines_param_skips_cooling_and_raises_when_all_cooling(client):
    from sift.providers.base import ProviderError
    from sift.providers.engine_health import EngineHealth

    health = EngineHealth()
    health.report([["google", "Too many requests"]])
    route = respx.get("http://searxng:8080/search").respond(
        json={"results": [{"title": "ok", "url": "https://ok.example/a", "engine": "yahoo"}]}
    )
    p = SearXNGProvider(client, "http://searxng:8080", health=health)
    await p.search_category("q", "general", 10, engines="yahoo,google,duckduckgo")
    assert route.calls.last.request.url.params["engines"] == "yahoo,duckduckgo"

    health.report([["yahoo", "Too many requests"], ["duckduckgo", "Too many requests"]])
    with pytest.raises(ProviderError, match="all cooling"):
        await p.search_category("q", "general", 10, engines="yahoo,google,duckduckgo")
    assert route.call_count == 1  # no second request sent

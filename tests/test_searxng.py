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


@respx.mock
async def test_searxng_cools_broken_engine_and_sends_disabled_engines(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    results = (
        [{"title": "bad", "url": f"http:///go/v1/{i}", "engine": "brave"} for i in range(25)]
        + [
            {
                "title": f"Python {i}",
                "url": f"https://ok.example/{i}",
                "content": "python guide",
                "engine": "yahoo",
            }
            for i in range(25)
        ]
        + [
            {
                "title": f"Python {i}",
                "url": f"https://m.example/{i}",
                "content": "python guide",
                "engine": "mwmbl",
            }
            for i in range(25)
        ]
    )
    route = respx.get("http://searxng:8080/search").respond(json={"results": results})
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("python guide", "general", 50)
    assert p.health.degraded() == ["brave"]

    await p.search_category("python guide", "general", 10)
    assert "brave__general" in route.calls.last.request.url.params["disabled_engines"]


@respx.mock
async def test_searxng_drops_dictionary_unless_definition_query(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "Recruiter Definition",
                    "url": "https://www.merriam-webster.com/dictionary/recruiter",
                    "content": "meaning of recruiter",
                    "engine": "bing",
                },
                {
                    "title": "Recruiters at Shopify",
                    "url": "https://shopify.example/team",
                    "content": "recruiters",
                    "engine": "yahoo",
                },
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    out1 = await p.search_category("recruiters at Shopify", "general", 10)
    assert [c.url for c in out1] == ["https://shopify.example/team"]

    out2 = await p.search_category("define recruiter", "general", 10)
    assert len(out2) == 2


@respx.mock
async def test_searxng_credits_all_listed_engines(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "Python docs",
                    "url": "https://docs.python.org/",
                    "content": "python",
                    "engine": "bing",
                    "engines": ["bing", "yahoo"],
                }
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("python", "general", 10)
    assert p.health.quality("bing")["ok"] == 1
    assert p.health.quality("yahoo")["ok"] == 1


@respx.mock
async def test_searxng_videos_category_not_judged_unrelated(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "Clip 1",
                    "url": "https://video.example/1",
                    "content": "music",
                    "engine": "youtube",
                }
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("python tutorial", "videos", 10)
    assert p.health.quality("youtube")["window"] == 0
    assert p.health.quality("youtube")["unrelated"] == 0


@respx.mock
async def test_searxng_detects_silent_engine_and_handles_config_500(client):
    respx.get("http://searxng:8080/config").respond(
        json={
            "engines": [
                {"name": "bing", "categories": ["general", "web"], "enabled": True},
                {"name": "yahoo", "categories": ["general"], "enabled": True},
                {"name": "mwmbl", "categories": ["general"], "enabled": True},
                {"name": "currency", "categories": ["general"], "enabled": True},
            ]
        }
    )
    first = [
        {"title": "q", "url": "https://m.example/1", "content": "q", "engine": "mwmbl"},
        {"title": "q", "url": "https://b.example/1", "content": "q", "engine": "bing"},
        {"title": "q", "url": "https://y.example/1", "content": "q", "engine": "yahoo"},
    ]
    rest = [
        {"title": "q", "url": "https://b.example/1", "content": "q", "engine": "bing"},
        {"title": "q", "url": "https://y.example/1", "content": "q", "engine": "yahoo"},
    ]
    respx.get("http://searxng:8080/search").mock(
        side_effect=[httpx.Response(200, json={"results": first})]
        + [httpx.Response(200, json={"results": rest}) for _ in range(15)]
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    for _ in range(16):
        await p.search_category("q", "general", 10)
    assert p.health.degraded() == ["mwmbl"]
    assert "no results" in p.health.snapshot()["mwmbl"]["reason"]
    assert "currency" not in p.health.degraded()

    # /config returning 500 -> no exception, no silent strikes
    respx.get("http://searxng:8080/config").respond(500)
    respx.get("http://searxng:8080/search").respond(json={"results": rest})
    p2 = SearXNGProvider(client, "http://searxng:8080")
    await p2.search_category("q", "general", 10)
    assert p2.health.degraded() == []


@respx.mock
async def test_searxng_silent_respects_engines_param_and_unresponsive(client):
    respx.get("http://searxng:8080/config").respond(
        json={
            "engines": [
                {"name": "yahoo", "categories": ["general"], "enabled": True},
                {"name": "google", "categories": ["general"], "enabled": True},
                {"name": "bing", "categories": ["general"], "enabled": True},
            ]
        }
    )
    respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "q",
                            "url": "https://y.example/1",
                            "content": "q",
                            "engine": "yahoo",
                        },
                        {
                            "title": "q",
                            "url": "https://g.example/1",
                            "content": "q",
                            "engine": "google",
                        },
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "q",
                            "url": "https://y.example/2",
                            "content": "q",
                            "engine": "yahoo",
                        },
                        {
                            "title": "q",
                            "url": "https://b.example/2",
                            "content": "q",
                            "engine": "bing",
                        },
                        {
                            "title": "q",
                            "url": "https://b.example/2b",
                            "content": "q",
                            "engine": "bing",
                        },
                    ],
                    "unresponsive_engines": [["google", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "q",
                            "url": "https://y.example/3",
                            "content": "q",
                            "engine": "yahoo",
                        },
                        {
                            "title": "q",
                            "url": "https://b.example/3",
                            "content": "q",
                            "engine": "bing",
                        },
                    ],
                },
            ),
        ]
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("q", "general", 10, engines="yahoo,google")
    await p.search_category("q", "general", 10, engines="yahoo,google")
    # Unresponsive in call 2 -> silent_streak stayed 0
    assert p.health.quality("google")["silent_streak"] == 0
    await p.search_category("q", "general", 10, engines="yahoo,google")
    # Not unresponsive in call 3 -> silent_streak incremented to 1
    assert p.health.quality("google")["silent_streak"] == 1
    assert p.health.quality("bing")["silent_streak"] == 0


@respx.mock
async def test_searxng_notes_unresponsive_cooling_and_unavailable(client):
    from sift.providers.base import ProviderError
    from sift.providers.degradation import collect, current
    from sift.providers.engine_health import EngineHealth

    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": f"Python {i}",
                    "url": f"https://ok.example/{i}",
                    "content": "python",
                    "engine": "yahoo",
                }
                for i in range(5)
            ],
            "unresponsive_engines": [
                ["google cse", "too many requests"],
                ["mojeek", "access denied"],
            ],
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    with collect():
        await p.search_category("python", "general", 10)
        notes = current()
    assert notes == ["unavailable: google cse (too many requests), mojeek (access denied)"]

    # Cooling degraded engine note
    t = [100.0]
    h = EngineHealth(clock=lambda: t[0])
    h.report_quality(
        {
            "bing": ["unrelated"] * 14 + ["ok"] * 9,
            "yahoo": ["ok"] * 20,
            "mwmbl": ["ok"] * 20,
        }
    )
    assert h.degraded() == ["bing"]
    p2 = SearXNGProvider(client, "http://searxng:8080", health=h)
    with collect():
        await p2.search_category("python", "general", 10)
        assert current() == [
            "unavailable: google cse (too many requests), mojeek (access denied), "
            "bing (cooling down (quality: 61% unrelated results))"
        ]

    # Outside collect() -> no error and nothing collected
    await p2.search_category("python", "general", 10)
    assert current() == []

    # Empty + unresponsive -> ProviderError raised, composite message NOT added as note
    respx.get("http://searxng:8080/search").respond(
        json={"results": [], "unresponsive_engines": [["yahoo", "timeout"]]}
    )
    with collect():
        with pytest.raises(ProviderError) as exc:
            await p2.search_category("python", "general", 10)
        notes = current()
        assert str(exc.value).startswith("searxng: no results")
        assert not any(n.startswith("searxng: no results") for n in notes)

    # Unresponsive + cooling -> one entry; chronic -> no entry
    h3 = EngineHealth(clock=lambda: t[0])
    for _ in range(3):
        h3.report([["duckduckgo", "CAPTCHA"]])
        t[0] += 181.0
    h3.report([["duckduckgo", "CAPTCHA"], ["bing", "too many requests"]])
    assert h3.chronic() == ["duckduckgo"]
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [{"title": "Y", "url": "https://y.example/1", "engine": "yahoo"}] * 5,
            "unresponsive_engines": [["duckduckgo", "CAPTCHA"], ["bing", "too many requests"]],
        }
    )
    p3 = SearXNGProvider(client, "http://searxng:8080", health=h3)
    with collect():
        await p3.search_category("python", "general", 10)
        assert current() == ["unavailable: bing (cooling down (too many requests))"]


@respx.mock
async def test_searxng_retry_timed_out_engines(client):
    from sift.providers.degradation import collect, current

    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    route = respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["mwmbl", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "A", "url": "https://a.example/1", "engine": "mwmbl"},
                        {"title": "B", "url": "https://b.example/2", "engine": "mwmbl"},
                    ]
                },
            ),
        ]
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    with collect():
        out = await p.search_category("q", "general", 10)
        notes = current()
    assert route.call_count == 2
    params2 = route.calls[1].request.url.params
    assert params2["engines"] == "mwmbl"
    assert params2["timeout_limit"] == "4.0"
    assert [c.url for c in out] == ["https://a.example/1", "https://b.example/2"]
    assert "retried timed-out engines: mwmbl" in notes


@respx.mock
async def test_searxng_no_retry_conditions(client):
    from sift.providers.engine_health import EngineHealth

    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    route = respx.get("http://searxng:8080/search")

    # 1. Block -> no retry
    route.respond(
        json={
            "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
            "unresponsive_engines": [["google cse", "too many requests"]],
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("q", "general", 10)
    assert route.call_count == 1

    # 2. Suspended: timeout -> no retry
    before = route.call_count
    route.respond(
        json={
            "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
            "unresponsive_engines": [["mwmbl", "Suspended: timeout"]],
        }
    )
    await p.search_category("q", "general", 10)
    assert route.call_count - before == 1

    # 3. Full answer -> no retry
    before = route.call_count
    route.respond(
        json={
            "results": [
                {"title": f"R{i}", "url": f"https://a.example/{i}", "engine": "yahoo"}
                for i in range(10)
            ],
            "unresponsive_engines": [["mwmbl", "timeout"]],
        }
    )
    await p.search_category("q", "general", 10)
    assert route.call_count - before == 1

    # 4. Thin with no unresponsive -> no retry
    before = route.call_count
    route.respond(
        json={"results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}]}
    )
    await p.search_category("q", "general", 10)
    assert route.call_count - before == 1

    # 5. Cooling engine that timed out -> no retry
    h = EngineHealth()
    h.report([["mwmbl", "CAPTCHA"]])
    p_cool = SearXNGProvider(client, "http://searxng:8080", health=h)
    before = route.call_count
    route.respond(
        json={
            "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
            "unresponsive_engines": [["mwmbl", "timeout"]],
        }
    )
    await p_cool.search_category("q", "general", 10)
    assert route.call_count - before == 1


@respx.mock
async def test_searxng_retry_failure_empty_recovery_single_retry_and_site_scope(client):
    from sift.providers.degradation import collect, current

    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    p = SearXNGProvider(client, "http://searxng:8080")

    # 1. Retry failure keeps first answer + retry failed note
    respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["mwmbl", "timeout"]],
                },
            ),
            httpx.Response(500),
        ]
    )
    with collect():
        out = await p.search_category("q", "general", 10)
        notes = current()
    assert [c.url for c in out] == ["https://a.example/1"]
    assert any(n.startswith("retry failed:") for n in notes)

    # 2. Empty first, retry finds results -> no ProviderError
    respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200, json={"results": [], "unresponsive_engines": [["mwmbl", "timeout"]]}
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "B1", "url": "https://b.example/1", "engine": "mwmbl"},
                        {"title": "B2", "url": "https://b.example/2", "engine": "mwmbl"},
                    ]
                },
            ),
        ]
    )
    out2 = await p.search_category("q", "general", 10)
    assert [c.url for c in out2] == ["https://b.example/1", "https://b.example/2"]

    # 3. Only one retry even if second call is thin with a timeout
    route = respx.get("http://searxng:8080/search")
    before = route.call_count
    route.mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["mwmbl", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [{"title": "B", "url": "https://b.example/1", "engine": "mwmbl"}],
                    "unresponsive_engines": [["mwmbl", "timeout"]],
                },
            ),
        ]
    )
    out3 = await p.search_category("q", "general", 10)
    assert route.call_count - before == 2
    assert len(out3) == 2

    # 4. Site search keeps its engine list
    before = route.call_count
    route.mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["google", "timeout"], ["bing", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [{"title": "G", "url": "https://g.example/1", "engine": "google"}]
                },
            ),
        ]
    )
    await p.search_category("q", "general", 10, engines="yahoo,google")
    assert route.call_count - before == 2
    assert route.calls.last.request.url.params["engines"] == "google"


@respx.mock
async def test_searxng_site_search_judges_on_site_and_skips_unfit(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    route = respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {
                    "title": "Jobs at Cadence Health",
                    "url": "https://job-boards.greenhouse.io/cadence/jobs/1",
                    "content": "Apply",
                    "engine": "yahoo",
                },
                {
                    "title": "Registered Nurse - Vancouver",
                    "url": "https://job-boards.greenhouse.io/vch/jobs/2",
                    "content": "Nursing",
                    "engine": "yahoo",
                },
                {
                    "title": "Offsite",
                    "url": "https://example.com/nurse",
                    "content": "Nurse",
                    "engine": "bing",
                },
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category(
        "Registered Nurse Vancouver (site:greenhouse.io)", "general", 10, engines="yahoo,bing"
    )
    assert p.health.quality("yahoo", kind="site")["ok"] == 2
    assert p.health.quality("yahoo", kind="site")["unrelated"] == 0
    assert p.health.quality("bing", kind="site")["offsite"] == 1
    assert p.health.quality("yahoo")["window"] == 0

    # Site-unfit engine is excluded from engines param
    p.health.report_quality({"bing": ["offsite"] * 20}, kind="site")
    assert p.health.site_unfit() == ["bing"]
    await p.search_category("nurse site:greenhouse.io", "general", 10, engines="yahoo,bing")
    assert route.calls.last.request.url.params["engines"] == "yahoo"


@respx.mock
async def test_searxng_raises_engines_unavailable_and_retry_uses_short(client):
    from sift.providers.base import EnginesUnavailable
    from sift.providers.degradation import collect, current

    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    respx.get("http://searxng:8080/search").respond(
        json={"results": [], "unresponsive_engines": [["bing", "too many requests"]]}
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    with pytest.raises(EnginesUnavailable) as exc:
        await p.search_category("q", "general", 10)
    assert "engines unavailable" in str(exc.value)
    assert "bing" not in exc.value.short

    # Retry raising EnginesUnavailable -> note uses short
    respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "A", "url": "https://a.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["mwmbl", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={"results": [], "unresponsive_engines": [["mwmbl", "too many requests"]]},
            ),
        ]
    )
    with collect():
        await p.search_category("q", "general", 10)
        notes = current()
    assert "retry failed: no results (engines unavailable, see unavailable: note)" in notes


@respx.mock
async def test_searxng_general_retry_ignores_site_unfit_and_site_search_skips_silent(client):
    from sift.providers.degradation import collect, current

    respx.get("http://searxng:8080/config").respond(
        json={
            "engines": [
                {"name": "yahoo", "categories": ["general"], "enabled": True},
                {"name": "google", "categories": ["general"], "enabled": True},
                {"name": "mojeek", "categories": ["general"], "enabled": True},
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    p.health.report_quality({"bing": ["offsite"] * 20}, kind="site")
    assert p.health.site_unfit() == ["bing"]

    # 1. General query whose timed-out engine is site-unfit bing -> retry still sends engines=bing
    route = respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "Q", "url": "https://y.example/1", "engine": "yahoo"}],
                    "unresponsive_engines": [["bing", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={"results": [{"title": "Q", "url": "https://b.example/1", "engine": "bing"}]},
            ),
        ]
    )
    with collect():
        out = await p.search_category("q", "general", 10)
        notes = current()
    assert route.call_count == 2
    assert route.calls[1].request.url.params["engines"] == "bing"
    assert not any("site search" in n for n in notes)
    assert len(out) == 2

    # 2. 15 site searches where mojeek returns nothing while yahoo & google answer -> silent_streak == 0
    p.health.report_quality({"mojeek": ["ok"]})
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {"title": "Y", "url": "https://greenhouse.io/1", "engine": "yahoo"},
                {"title": "G", "url": "https://greenhouse.io/2", "engine": "google"},
            ]
        }
    )
    for _ in range(15):
        await p.search_category(
            "nurse site:greenhouse.io", "general", 10, engines="yahoo,google,mojeek"
        )
    assert "mojeek" not in p.health.cooling()
    assert p.health.quality("mojeek")["silent_streak"] == 0


@respx.mock
async def test_searxng_unavailable_message_scopes_cooling_to_category(client):
    from sift.providers.base import EnginesUnavailable

    respx.get("http://searxng:8080/config").respond(
        json={
            "engines": [
                {"name": "openstreetmap", "categories": ["map"], "enabled": True},
                {"name": "photon", "categories": ["map"], "enabled": True},
                {"name": "bing", "categories": ["general"], "enabled": True},
                {"name": "mojeek", "categories": ["general"], "enabled": True},
            ]
        }
    )
    respx.get("http://searxng:8080/search").respond(json={"results": []})
    p = SearXNGProvider(client, "http://searxng:8080")
    p.health.report([["bing", "too many requests"], ["mojeek", "access denied"]])

    # map category: bing and mojeek are general engines, not map engines
    with pytest.raises(EnginesUnavailable) as exc_map:
        await p.search_category("coffee", "map", 10)
    assert str(exc_map.value) == "searxng: no results from map engines (openstreetmap, photon)"
    assert "bing" not in str(exc_map.value) and "mojeek" not in str(exc_map.value)

    # general category: bing is listed
    with pytest.raises(EnginesUnavailable) as exc_gen:
        await p.search_category("coffee", "general", 10)
    assert "bing (cooling down)" in str(exc_gen.value)


@respx.mock
async def test_searxng_skips_quality_for_map_and_passes_category_peers(client, monkeypatch):
    respx.get("http://searxng:8080/config").respond(
        json={
            "engines": [
                {"name": "bing", "categories": ["general"], "enabled": True},
                {"name": "mwmbl", "categories": ["general"], "enabled": True},
                {"name": "yahoo", "categories": ["general"], "enabled": True},
                {"name": "arxiv", "categories": ["science"], "enabled": True},
                {"name": "photon", "categories": ["map"], "enabled": True},
            ]
        }
    )
    respx.get("http://searxng:8080/search").respond(
        json={
            "results": [
                {"title": f"P{i}", "url": f"https://p.example/{i}", "engine": "photon"}
                for i in range(20)
            ]
        }
    )
    p = SearXNGProvider(client, "http://searxng:8080")
    await p.search_category("coffee", "map", 20)
    assert p.health.quality("photon")["window"] == 0

    seen_peers = []
    orig = p.health.report_quality

    def spy(per_engine, kind="general", peers=None):
        seen_peers.append(peers)
        return orig(per_engine, kind=kind, peers=peers)

    monkeypatch.setattr(p.health, "report_quality", spy)
    respx.get("http://searxng:8080/search").respond(
        json={"results": [{"title": "Python", "url": "https://y.example/1", "engine": "yahoo"}]}
    )
    await p.search_category("python", "general", 10)
    assert seen_peers == [{"bing", "mwmbl", "yahoo"}]


@respx.mock
async def test_searxng_site_retry_uses_only_site_capable_engines(client):
    respx.get("http://searxng:8080/config").respond(json={"engines": []})
    p = SearXNGProvider(client, "http://searxng:8080", protected_engines={"yahoo"})

    # 1. Site query: only yahoo is retried, mwmbl is not
    route = respx.get("http://searxng:8080/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "G", "url": "https://greenhouse.io/1", "engine": "yahoo"}
                    ],
                    "unresponsive_engines": [["mwmbl", "timeout"], ["yahoo", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "G2", "url": "https://greenhouse.io/2", "engine": "yahoo"}
                    ]
                },
            ),
        ]
    )
    await p.search_category("nurse site:greenhouse.io", "general", 10)
    assert route.call_count == 2
    assert route.calls[1].request.url.params["engines"] == "yahoo"

    # 2. General query: both mwmbl and yahoo are retried
    before = route.call_count
    route.mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "results": [{"title": "Q", "url": "https://b.example/1", "engine": "bing"}],
                    "unresponsive_engines": [["mwmbl", "timeout"], ["yahoo", "timeout"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [{"title": "Q2", "url": "https://y.example/2", "engine": "yahoo"}]
                },
            ),
        ]
    )
    await p.search_category("python", "general", 10)
    assert route.call_count - before == 2
    assert route.calls.last.request.url.params["engines"] == "mwmbl,yahoo"

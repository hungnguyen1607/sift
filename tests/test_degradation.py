import asyncio

from sift.providers.degradation import collect, current, format_note, note, note_unavailable


def test_note_outside_collect_is_ignored():
    note("x")
    assert current() == []


def test_collect_deduplicates_strips_and_caps_at_20():
    with collect():
        note("a")
        note("a")
        note(" b ")
        note("   ")
        assert current() == ["a", "b"]

    with collect():
        for i in range(25):
            note(f"msg {i}")
        got = current()
        assert len(got) == 20
        assert got == [f"msg {i}" for i in range(20)]


async def test_collect_shared_across_asyncio_gather():
    async def child(msg: str) -> None:
        await asyncio.sleep(0)
        note(msg)

    with collect():
        await asyncio.gather(child("one"), child("two"))
        assert current() == ["one", "two"]


def test_collect_nesting_restores_outer_list():
    with collect():
        note("outer")
        with collect():
            note("inner")
            assert current() == ["inner"]
        assert current() == ["outer"]


def test_format_note():
    assert format_note([]) is None
    assert format_note(["a", "b"]) == (
        "Note: some sources were unavailable (a, b); "
        "results may be incomplete. Retry later for a fuller answer."
    )
    assert format_note(["a", "b", "c", "d", "e"]) == (
        "Note: some sources were unavailable (a, b, c, and 2 more); "
        "results may be incomplete. Retry later for a fuller answer."
    )


async def test_mcp_search_impl_with_degraded_sources():
    import httpx

    from sift.mcp_server.server import search_impl

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    async with httpx.AsyncClient(
        base_url="http://api.test", transport=httpx.MockTransport(handler)
    ) as client:
        payload = {"results": [], "degraded_sources": ["bing: 500"]}
        out_empty = await search_impl(client, "q")
        assert out_empty == (
            "No results.\n"
            "Note: some sources were unavailable (bing: 500); "
            "results may be incomplete. Retry later for a fuller answer."
        )

        payload = {
            "results": [
                {
                    "title": "Doc",
                    "url": "https://a.example",
                    "content": "hi",
                    "published": None,
                }
            ],
            "vertical": "web",
            "providers_used": ["yahoo"],
            "cache_hit": False,
            "degraded_sources": ["bing: 500"],
        }
        out_full = await search_impl(client, "q")
        assert out_full.splitlines()[-1].startswith(
            "Note: some sources were unavailable (bing: 500)"
        )


def test_unavailable_notes_merge_dedup_sort_and_cap():
    with collect():
        note("unavailable: bing (cooling down (quality: 61% unrelated results))")
        note("unavailable: google (access denied), bing (too many requests)")
        assert current() == ["unavailable: bing (too many requests), google (access denied)"]

    with collect():
        note("unavailable: f (r6), b (r2), d (r4)")
        note("unavailable: e (r5), a (r1), c (r3)")
        assert current() == ["unavailable: a (r1), b (r2), c (r3), d (r4), +2 more"]


def test_note_unavailable_preserves_full_overflow_dedups_and_orders():
    with collect():
        note_unavailable({f"e{i}": f"r{i}" for i in range(6)})
        note_unavailable({"e6": "r6"})
        assert current() == ["unavailable: e0 (r0), e1 (r1), e2 (r2), e3 (r3), +3 more"]

    with collect():
        note_unavailable({"bing": "timeout"})
        note_unavailable({"bing": "too many requests"})
        assert current() == ["unavailable: bing (too many requests)"]

    with collect():
        note_unavailable({"bing": "cooling down (x)", "zeta": "timeout"})
        assert current() == ["unavailable: zeta (timeout), bing (cooling down (x))"]

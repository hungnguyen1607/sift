import fakeredis
import httpx
import pytest
import respx

from sift.pipeline.fetch import Fetcher, FetchError

HTML = {"content-type": "text/html; charset=utf-8"}


@pytest.fixture
async def fetcher():
    async with httpx.AsyncClient() as c:
        yield Fetcher(c, fakeredis.FakeAsyncRedis(decode_responses=True), timeout=2)


@respx.mock
async def test_fetch_ok_and_robots_cached(fetcher):
    robots = respx.get("https://a.com/robots.txt").respond(text="User-agent: *\nDisallow: /private")
    respx.get("https://a.com/page").respond(text="<p>hi</p>", headers=HTML)
    respx.get("https://a.com/other").respond(text="<p>yo</p>", headers=HTML)
    assert (await fetcher.fetch("https://a.com/page")).body == "<p>hi</p>"
    await fetcher.fetch("https://a.com/other")
    assert robots.call_count == 1


@respx.mock
async def test_robots_disallow(fetcher):
    respx.get("https://a.com/robots.txt").respond(text="User-agent: *\nDisallow: /private")
    page = respx.get("https://a.com/private/x").respond(text="secret", headers=HTML)
    with pytest.raises(FetchError, match="robots"):
        await fetcher.fetch("https://a.com/private/x")
    assert not page.called


@respx.mock
async def test_robots_targeting_sift(fetcher):
    respx.get("https://a.com/robots.txt").respond(text="User-agent: Sift\nDisallow: /\n")
    with pytest.raises(FetchError, match="robots"):
        await fetcher.fetch("https://a.com/x")


@respx.mock
async def test_robots_404_allows_and_5xx_disallows(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    respx.get("https://a.com/x").respond(text="ok", headers=HTML)
    respx.get("https://b.com/robots.txt").respond(503)
    b = respx.get("https://b.com/x").respond(text="ok", headers=HTML)
    assert (await fetcher.fetch("https://a.com/x")).body == "ok"
    with pytest.raises(FetchError, match="robots"):
        await fetcher.fetch("https://b.com/x")
    assert not b.called


@respx.mock
async def test_redirect_into_disallowed_site_is_blocked(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    respx.get("https://b.com/robots.txt").respond(text="User-agent: *\nDisallow: /")
    respx.get("https://a.com/go").respond(302, headers={"location": "https://b.com/landing"})
    landing = respx.get("https://b.com/landing").respond(text="x", headers=HTML)
    with pytest.raises(FetchError, match="robots"):
        await fetcher.fetch("https://a.com/go")
    assert not landing.called


@respx.mock
async def test_rejects_binary_and_oversized(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    respx.get("https://a.com/img").respond(
        content=b"\x89PNG", headers={"content-type": "image/png"}
    )
    respx.get("https://a.com/big").respond(text="x" * 4_000_000, headers=HTML)
    with pytest.raises(FetchError, match="content type"):
        await fetcher.fetch("https://a.com/img")
    with pytest.raises(FetchError, match="too large"):
        await fetcher.fetch("https://a.com/big")
    with pytest.raises(FetchError, match="not a text"):
        await fetcher.fetch("https://a.com/paper.pdf")


@respx.mock
async def test_failures_are_cached(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    page = respx.get("https://a.com/x").respond(500)
    for _ in range(3):
        with pytest.raises(FetchError):
            await fetcher.fetch("https://a.com/x")
    assert page.call_count == 1


@respx.mock
async def test_timeout_is_a_fetch_error(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    respx.get("https://a.com/slow").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(FetchError, match="timeout"):
        await fetcher.fetch("https://a.com/slow")


@respx.mock
async def test_429_backs_off_the_whole_site(fetcher):
    respx.get("https://shop.com/robots.txt").respond(404)
    first = respx.get("https://shop.com/products/a").respond(429, headers={"Retry-After": "120"})
    other = respx.get("https://shop.com/products/b").respond(text="<p>b</p>", headers=HTML)
    respx.get("https://elsewhere.com/robots.txt").respond(404)
    respx.get("https://elsewhere.com/x").respond(text="<p>x</p>", headers=HTML)
    with pytest.raises(FetchError, match="429"):
        await fetcher.fetch("https://shop.com/products/a")
    with pytest.raises(FetchError, match="slow down"):
        await fetcher.fetch("https://shop.com/products/b")
    assert first.call_count == 1 and not other.called
    assert 0 < await fetcher.redis.ttl("sift:hostwait:shop.com") <= 120
    await fetcher.fetch("https://elsewhere.com/x")  # other sites are unaffected


def test_retry_after_parsing():
    from sift.pipeline.fetch import _retry_after

    assert _retry_after("120") == 120
    assert _retry_after("5") == 60  # clamped
    assert _retry_after("999999") == 3600
    assert _retry_after(None) == 600
    assert _retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 60  # in the past
    assert _retry_after("soon") == 600


@respx.mock
async def test_fetch_rejects_hostless_url_before_robots(fetcher):
    with respx.mock(assert_all_called=False) as rsps:
        with pytest.raises(FetchError, match="no host in URL"):
            await fetcher.fetch("http:///go/v1/abc")
        assert len(rsps.calls) == 0


@respx.mock
async def test_iri_encodes_path_and_query_and_preserves_pct(fetcher):
    respx.get("https://example.com/robots.txt").respond(404)
    respx.get("https://example.com/caf%C3%A9?q=%C3%A9").respond(text="ok", headers=HTML)
    respx.get("https://example.com/a%20b").respond(text="ok2", headers=HTML)
    await fetcher.fetch("https://example.com/café?q=é")
    assert str(respx.calls.last.request.url) == "https://example.com/caf%C3%A9?q=%C3%A9"
    await fetcher.fetch("https://example.com/a%20b")
    assert str(respx.calls.last.request.url) == "https://example.com/a%20b"


@respx.mock
async def test_iri_encodes_idna_host(fetcher):
    respx.get("https://xn--bcher-kva.example/robots.txt").respond(404)
    respx.get("https://xn--bcher-kva.example/x").respond(text="ok", headers=HTML)
    res = await fetcher.fetch("https://bücher.example/x")
    assert res.body == "ok"
    assert respx.calls.last.request.url.raw_host == b"xn--bcher-kva.example"


@respx.mock
async def test_iri_encodes_redirect_location(fetcher):
    respx.get("https://example.com/robots.txt").respond(404)
    respx.get("https://example.com/start").respond(
        302, headers=[(b"location", "/café".encode("latin-1"))]
    )
    respx.get("https://example.com/caf%C3%A9").respond(text="done", headers=HTML)
    res = await fetcher.fetch("https://example.com/start")
    assert res.body == "done"
    assert str(respx.calls.last.request.url) == "https://example.com/caf%C3%A9"


@respx.mock
async def test_failed_recently_keeps_reason_and_404_has_24h_ttl(fetcher):
    respx.get("https://a.com/robots.txt").respond(404)
    p404 = respx.get("https://a.com/gone").respond(404)
    respx.get("https://a.com/denied").respond(403)

    with pytest.raises(FetchError, match="HTTP 404"):
        await fetcher.fetch("https://a.com/gone")
    with pytest.raises(FetchError, match=r"failed recently: HTTP 404"):
        await fetcher.fetch("https://a.com/gone")
    assert p404.call_count == 1
    assert 86300 < await fetcher.redis.ttl(fetcher._fail_key("https://a.com/gone")) <= 86400

    with pytest.raises(FetchError, match="HTTP 403"):
        await fetcher.fetch("https://a.com/denied")
    assert 3500 < await fetcher.redis.ttl(fetcher._fail_key("https://a.com/denied")) <= 3600


def test_site_key_examples_and_shared_hosts():
    from sift.pipeline.fetch import site_key

    assert site_key("ca.linkedin.com") == "linkedin.com"
    assert site_key("emplois.ca.indeed.com") == "indeed.com"
    assert site_key("www.glassdoor.com") == "glassdoor.com"
    assert site_key("news.bbc.co.uk") == "bbc.co.uk"
    assert site_key("localhost") == "localhost"
    assert site_key("job-boards.greenhouse.io") == "job-boards.greenhouse.io"
    assert site_key("job-boards.eu.greenhouse.io") == "job-boards.eu.greenhouse.io"
    assert site_key("jobs.lever.co") == "jobs.lever.co"


@respx.mock
async def test_site_block_after_3_403s_across_subdomains(fetcher):
    for host in ("ca.glassdoor.com", "www.glassdoor.com", "glassdoor.com"):
        respx.get(f"https://{host}/robots.txt").respond(404)
        respx.get(f"https://{host}/p").respond(403)
        with pytest.raises(FetchError, match="HTTP 403"):
            await fetcher.fetch(f"https://{host}/p")

    uk = respx.get("https://uk.glassdoor.com/p2").respond(200, text="ok", headers=HTML)
    with pytest.raises(FetchError, match="site blocks automated reading: HTTP 403"):
        await fetcher.fetch("https://uk.glassdoor.com/p2")
    assert uk.call_count == 0

    blocked = await fetcher.blocked_sites()
    assert len(blocked) == 1
    assert blocked[0]["site"] == "glassdoor.com"
    assert blocked[0]["reason"] == "HTTP 403"
    assert blocked[0]["retry_in_s"] > 0


@respx.mock
async def test_success_resets_site_fail_counter(fetcher):
    respx.get("https://b.com/robots.txt").respond(404)
    for i in (1, 2):
        respx.get(f"https://b.com/f{i}").respond(403)
        with pytest.raises(FetchError, match="HTTP 403"):
            await fetcher.fetch(f"https://b.com/f{i}")

    respx.get("https://b.com/ok").respond(200, text="<html>ok</html>", headers=HTML)
    await fetcher.fetch("https://b.com/ok")

    for i in (3, 4):
        respx.get(f"https://b.com/f{i}").respond(403)
        with pytest.raises(FetchError, match="HTTP 403"):
            await fetcher.fetch(f"https://b.com/f{i}")

    assert await fetcher.blocked_sites() == []


@respx.mock
async def test_bot_challenge_detection_and_size_limit(fetcher):
    respx.get("https://c.com/robots.txt").respond(404)
    challenge_html = "<html><head><title>Just a moment...</title></head><body>" + ("x" * 2000)
    for i in range(3):
        respx.get(f"https://c.com/ch{i}").respond(200, text=challenge_html, headers=HTML)
        with pytest.raises(FetchError, match="bot challenge"):
            await fetcher.fetch(f"https://c.com/ch{i}")
    assert (await fetcher.blocked_sites())[0]["reason"] == "bot challenge"

    respx.get("https://article.com/robots.txt").respond(404)
    big_article = "<html><body>" + ("captcha " * 30_000) + "</body></html>"
    respx.get("https://article.com/post").respond(200, text=big_article, headers=HTML)
    res = await fetcher.fetch("https://article.com/post")
    assert "captcha" in res.body


@respx.mock
async def test_404_and_timeout_do_not_block_site(fetcher):
    respx.get("https://d.com/robots.txt").respond(404)
    for i in range(3):
        respx.get(f"https://d.com/missing{i}").respond(404)
        with pytest.raises(FetchError, match="HTTP 404"):
            await fetcher.fetch(f"https://d.com/missing{i}")
    for i in range(3):
        respx.get(f"https://d.com/slow{i}").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(FetchError, match="timeout"):
            await fetcher.fetch(f"https://d.com/slow{i}")
    assert await fetcher.blocked_sites() == []


@respx.mock
async def test_site_block_threshold_zero_disables(fetcher):
    fetcher.site_block_threshold = 0
    respx.get("https://e.com/robots.txt").respond(404)
    for i in range(4):
        respx.get(f"https://e.com/f{i}").respond(403)
        with pytest.raises(FetchError, match="HTTP 403"):
            await fetcher.fetch(f"https://e.com/f{i}")
    assert await fetcher.blocked_sites() == []


@respx.mock
async def test_shared_host_blocks_only_exact_subdomain(fetcher):
    respx.get("https://job-boards.greenhouse.io/robots.txt").respond(404)
    for i in range(3):
        respx.get(f"https://job-boards.greenhouse.io/acme/{i}").respond(403)
        with pytest.raises(FetchError, match="HTTP 403"):
            await fetcher.fetch(f"https://job-boards.greenhouse.io/acme/{i}")

    respx.get("https://job-boards.eu.greenhouse.io/robots.txt").respond(404)
    respx.get("https://job-boards.eu.greenhouse.io/eu/1").respond(
        200, text="<html>job</html>", headers=HTML
    )
    res = await fetcher.fetch("https://job-boards.eu.greenhouse.io/eu/1")
    assert "job" in res.body


@respx.mock
async def test_known_allowed_and_skip_reason_make_no_network_calls(fetcher):
    rob = respx.get("https://uncached.com/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /"
    )
    assert await fetcher.robots.known_allowed("https://uncached.com/a") is None
    assert rob.call_count == 0

    # Once cached in Redis, known_allowed reads it without network
    await fetcher.robots._redis_set("https://cached-deny.com", "RUser-agent: *\nDisallow: /", 3600)
    assert await fetcher.robots.known_allowed("https://cached-deny.com/x") is False
    assert await fetcher.skip_reason("https://cached-deny.com/x") == "robots.txt"

    await fetcher.robots._redis_set("https://cached-ok.com", "A", 3600)
    assert await fetcher.robots.known_allowed("https://cached-ok.com/x") is True
    assert await fetcher.skip_reason("https://cached-ok.com/x") is None

    # Other skip reasons
    await fetcher._mark_failed("https://cached-ok.com/fail", "HTTP 404")
    assert await fetcher.skip_reason("https://cached-ok.com/fail") == "failed recently"

    await fetcher._wait_host("cached-ok.com", 60)
    assert await fetcher.skip_reason("https://cached-ok.com/wait") == "site waiting"

    await fetcher.redis.set("sift:siteblock:cached-ok.com", "HTTP 403", ex=60)
    assert await fetcher.skip_reason("https://cached-ok.com/any") == "blocked site"

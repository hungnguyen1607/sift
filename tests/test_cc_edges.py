"""Edge cases for Common Crawl pacing, block handling, resume and S3 (found by
adversarial testing on 2026-12-17; the first six findings were real bugs:
endless 429/503 hang, rate <= 0 busy-spin, failed 403 probe read as "missing",
--max-pages 0, empty patterns file, unpaginated S3 listing)."""

import asyncio

import httpx
import pytest
import respx

from sift.cli import sift as cli
from sift.config import Settings
from sift.seeds import cc_http
from sift.seeds import commoncrawl as cc
from sift.seeds.cc_http import PacedClient, Pacer, make_cc_client
from sift.seeds.commoncrawl import CommonCrawlBlocked, CommonCrawlError

D = "https://data.commoncrawl.org/"
BLOCK = "<HTML><TITLE>ERROR: The request could not be satisfied</TITLE>Request blocked.</HTML>"
S3_MISSING = "<Error><Code>AccessDenied</Code></Error>"


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def clock(self):
        return self.now

    async def sleep(self, s):
        assert s >= 0, f"negative sleep {s}"
        self.slept.append(s)
        self.now += s


def paced(t, rate=1000.0, **kw):
    return PacedClient(pacer=Pacer(rate, clock=t.clock, sleep=t.sleep, **kw))


# ------------------------------------------------------------------ Pacer


def test_cli_rejects_zero_or_negative_rate():
    """--cc-rate 0 / -1 should be refused, not silently replaced or broken."""
    for bad in ("0", "-1"):
        with pytest.raises(SystemExit):
            cli._parser().parse_args(["crawl", "--commoncrawl", "a.dev/*", "--cc-rate", bad])


def test_cli_rejects_negative_max_wait():
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["crawl", "--commoncrawl", "a.dev/*", "--cc-max-wait", "-5"])


async def test_negative_rate_in_library_does_not_hang():
    t = FakeTime()
    with pytest.raises((ValueError, AssertionError)):
        p = Pacer(-1.0, clock=t.clock, sleep=t.sleep)
        for _ in range(10):
            await asyncio.wait_for(p.acquire(), 1)


async def test_endless_503_eventually_stops():
    """A server that answers 503 forever must not hang the import forever."""
    t = FakeTime()
    with respx.mock() as r:
        r.get(f"{D}f").mock(return_value=httpx.Response(503))
        async with paced(t, max_block_s=600) as c:
            with pytest.raises((CommonCrawlBlocked, CommonCrawlError)):
                await asyncio.wait_for(cc._range_get(c, f"{D}f", 0, 3, base_delay=0), 5)


async def test_endless_429_eventually_stops():
    t = FakeTime()
    with respx.mock() as r:
        r.get(f"{D}f").mock(return_value=httpx.Response(429))
        async with paced(t, max_block_s=600) as c:
            with pytest.raises((CommonCrawlBlocked, CommonCrawlError)):
                await asyncio.wait_for(cc._range_get(c, f"{D}f", 0, 3, base_delay=0), 5)


async def test_huge_retry_after_is_capped():
    t = FakeTime()
    p = Pacer(4.0, clock=t.clock, sleep=t.sleep)
    p.slow_down("throttled", retry_after=86400)
    assert p.penalty_s <= cc_http.THROTTLE_PAUSE_S[1]


async def test_cancel_during_pause_releases_the_lock():
    """Ctrl-C while paused must not leave the pacer locked for other tasks."""
    p = Pacer(4.0)  # real clock
    p.slow_down("blocked")  # 60 s pause
    task = asyncio.create_task(p.acquire())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not p._lock.locked()


async def test_many_concurrent_requests_respect_rate():
    t = FakeTime()
    p = Pacer(10.0, burst=1, clock=t.clock, sleep=t.sleep)
    await asyncio.gather(*(p.acquire() for _ in range(51)))
    # 51 requests at 10/s with burst 1: about 5 seconds of pacing
    assert sum(t.slept) == pytest.approx(5.0, abs=0.01)


async def test_short_blocks_separated_by_success_never_stop():
    t = FakeTime()
    p = Pacer(4.0, clock=t.clock, sleep=t.sleep, max_block_s=100)
    for _ in range(5):
        p.slow_down("blocked")
        await p.acquire()  # waits the pause
        p.ok()  # then succeeds
    await p.acquire()  # still fine


# ------------------------------------------------------------ helpers


async def test_block_page_on_503_is_throttle_not_error():
    t = FakeTime()
    with respx.mock() as r:
        r.get(f"{D}f").mock(
            side_effect=[httpx.Response(503, text=BLOCK), httpx.Response(206, content=b"abcd")]
        )
        async with paced(t) as c:
            assert await cc._range_get(c, f"{D}f", 0, 3, base_delay=0) == b"abcd"


async def test_probe_failure_during_403_is_not_missing():
    """HEAD 403, and the 1-byte probe itself fails (connection drop): we don't
    know it's missing, so it shouldn't be reported as 'no such file'."""
    t = FakeTime()
    with respx.mock() as r:
        r.head(f"{D}x").mock(
            side_effect=[httpx.Response(403), httpx.Response(200, headers={"content-length": "5"})]
        )
        r.get(f"{D}x").mock(side_effect=httpx.ConnectError("dropped"))
        async with paced(t) as c:
            assert await cc._size(c, f"{D}x", base_delay=0) == 5


async def test_403_non_block_large_body_is_still_missing():
    t = FakeTime()
    with respx.mock() as r:
        r.head(f"{D}x").mock(return_value=httpx.Response(403))
        r.get(f"{D}x").mock(return_value=httpx.Response(403, text=S3_MISSING + " " * 100_000))
        async with paced(t) as c:
            assert await cc._size(c, f"{D}x", base_delay=0) is None


# --------------------------------------------------- patterns and resume


@pytest.mark.parametrize(
    "pattern,url,expected",
    [
        ("https://WWW.Python.org/doc/*", "https://python.org/doc/x", True),
        ("http://react.dev/*", "https://react.dev/learn", True),
        ("react.dev", "https://react.dev/learn", True),
        ("react.dev:443/*", "https://react.dev/learn", True),
        ("docs.python.org/3/*", "https://docs.python.org/3", False),  # root w/o slash: known gap
        ("*.rust-lang.org", "https://rust-lang.org/x", False),  # bare host excluded by design
        ("a.dev/path_with%/*", "https://a.dev/path_with%/x", True),
    ],
)
def test_pattern_matches_edges(pattern, url, expected):
    assert cc.pattern_matches(pattern, url) is expected


def test_pattern_like_escapes_wildcards():
    like = cc.pattern_like("a.dev/50%_off/*")
    assert like == "https://a.dev/50\\%\\_off/%"


class _Pool:
    def __init__(self, pages=0, jobs=()):
        self.pages = pages
        self.jobs = jobs

    async def fetch(self, sql, *params):
        if "FROM pages" in sql:
            host = params[0].split("/")[2]
            return [{"url_norm": f"https://{host}/{i}"} for i in range(self.pages)]
        return [{"url": u} for u in self.jobs]


async def _enqueue(kind, payload):
    pass


def _run(argv, pool, routes=None):
    args = cli._parser().parse_args(argv)
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        for method, status, text in routes or []:
            getattr(r, method)(url__regex=r"https://data\.commoncrawl\.org/.*").mock(
                return_value=httpx.Response(status, text=text)
            )
        return asyncio.run(cli._crawl_commoncrawl(args, Settings(), _enqueue, 150, pool))


def test_max_pages_zero_is_rejected_or_explained(capsys):
    """--max-pages 0 shouldn't claim every site 'already has 0 pages'."""
    try:
        _run(["crawl", "--commoncrawl", "a.dev/*", "--max-pages", "0"], _Pool(pages=0))
    except SystemExit:
        return  # rejected: fine
    out = capsys.readouterr().out
    assert "already has 0 pages" not in out


def test_empty_patterns_file(tmp_path, capsys):
    f = tmp_path / "p.txt"
    f.write_text("# only comments\n\n")
    try:
        queued = _run(["crawl", "--cc-patterns", str(f)], _Pool())
    except SystemExit as e:
        assert e.code not in (0, None) and "pattern" in str(e.code).lower()
        return
    assert queued == 0
    assert "no patterns" in capsys.readouterr().out.lower()


def test_block_during_crawl_discovery_reports_everything_unfinished(capsys):
    with pytest.raises(SystemExit) as e:
        _run(
            ["crawl", "--commoncrawl", "a.dev/*", "b.dev/*", "--cc-max-wait", "0"],
            _Pool(),
            routes=[("head", 403, ""), ("get", 403, BLOCK)],
        )
    assert e.value.code == 3
    out = capsys.readouterr().out
    assert "not finished (2): a.dev, b.dev" in out


def test_queued_jobs_for_other_sites_dont_count(capsys):
    """Queued jobs for unrelated sites must not shrink this site's budget."""
    pool = _Pool(pages=0, jobs=[f"https://other.dev/{i}" for i in range(500)])
    known = asyncio.run(cli._known_urls(pool, "a.dev/*"))
    assert known == set()


def test_queued_http_and_www_variants_count_once():
    pool = _Pool(pages=0, jobs=["http://www.a.dev/x", "https://a.dev/x/", "https://a.dev/x"])
    assert asyncio.run(cli._known_urls(pool, "a.dev/*")) == {"https://a.dev/x"}


def test_job_without_url_is_ignored():
    pool = _Pool(pages=0, jobs=[None, "", "https://a.dev/1"])
    assert asyncio.run(cli._known_urls(pool, "a.dev/*")) == {"https://a.dev/1"}


# ------------------------------------------------------------------- S3


def test_s3_listing_is_signed_with_query_string():
    pytest.importorskip("botocore")
    from botocore.credentials import Credentials

    from sift.seeds.cc_http import S3_URL, S3SigV4

    auth = S3SigV4(Credentials("AKID", "SECRET"))
    req = httpx.Request(
        "GET",
        S3_URL,
        params={"list-type": "2", "prefix": "cc-index/collections/", "delimiter": "/"},
    )
    signed = next(auth.auth_flow(req))
    assert signed.headers["authorization"].startswith("AWS4-HMAC-SHA256")
    assert "list-type=2" in str(signed.url)


async def test_s3_missing_key_is_none_not_blocked():
    pytest.importorskip("botocore")
    from botocore.credentials import Credentials

    client, url = make_cc_client(
        user_agent="t", source="s3", credentials=Credentials("AKID", "SECRET")
    )
    key = url + "cc-index/collections/CC-MAIN-2099-01/indexes/cluster.idx"
    with respx.mock() as r:
        r.head(key).mock(return_value=httpx.Response(403))
        r.get(key).mock(return_value=httpx.Response(403, text=S3_MISSING))
        async with client:
            assert await cc._size(client, key, base_delay=0) is None


async def test_s3_listing_truncated_warns_or_paginates():
    """More than 1000 crawls can't happen today, but a truncated listing
    shouldn't silently drop the newest crawls."""
    from sift.seeds.cc_http import S3_URL, s3_list_crawls

    page1 = (
        "<ListBucketResult><IsTruncated>true</IsTruncated>"
        "<NextContinuationToken>T</NextContinuationToken>"
        "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2013-20/</Prefix></CommonPrefixes>"
        "</ListBucketResult>"
    )
    page2 = (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2026-51/</Prefix></CommonPrefixes>"
        "</ListBucketResult>"
    )
    with respx.mock() as r:
        r.get(url__startswith=S3_URL).mock(
            side_effect=lambda req: httpx.Response(
                200, text=page2 if "continuation-token" in str(req.url) else page1
            )
        )
        async with httpx.AsyncClient() as c:
            assert (await s3_list_crawls(c, 1)) == ["CC-MAIN-2026-51"]


# ---------------------------------------------------------- pack builder


def test_pack_builder_block_exits_3_without_manifest(tmp_path, monkeypatch):
    import argparse

    import sift.seeds.__main__ as seeds_cli

    class Blocked:
        def __init__(self, *a, **k):
            self.stats = {}

        async def crawl(self, seeds, *, scope=None, follow_links=True):
            raise CommonCrawlBlocked("blocked for 20 minutes")
            yield

    async def fake_recent(client, n, **k):
        return ["CC-MAIN-2026-51"]

    monkeypatch.setattr(cc, "CommonCrawlSource", Blocked)
    monkeypatch.setattr(cc, "recent_crawls", fake_recent)
    p = tmp_path / "p.txt"
    p.write_text("a.dev/*\n")
    out = tmp_path / "pack"
    args = argparse.Namespace(
        pack="commoncrawl",
        out=str(out),
        patterns=str(p),
        workers=1,
        concurrency=2,
        crawls=1,
        per_pattern=5,
        cc_source="https",
        cc_rate=None,
        cc_max_wait=20,
        gpu=False,
        pages_jsonl=None,
        license=None,
        source=None,
    )
    monkeypatch.setattr(
        seeds_cli, "make_embedder", lambda gpu=False: lambda texts: [[0.1] * 384 for _ in texts]
    )
    with pytest.raises(SystemExit) as e:
        asyncio.run(seeds_cli._build(args))
    assert e.value.code == 3
    assert not (out / "manifest.json").exists()

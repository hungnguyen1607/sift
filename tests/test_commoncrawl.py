import asyncio
import gzip
import json
import random
import warnings
from contextlib import aclosing
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from sift.pipeline.clean import clean_html
from sift.pipeline.models import Page
from sift.seeds import commoncrawl as cc
from sift.seeds.commoncrawl import (
    CCRecord,
    ClusterIndex,
    CommonCrawlError,
    CommonCrawlSource,
    candidate_crawls,
    fetch_record,
    keep_record,
    parse_warc_record,
    pattern_source,
    read_patterns,
    recent_crawls,
    surt_prefix,
)
from sift.seeds.ingest import CrawlReport, crawl_into_index
from sift.seeds.quality import quality_ok

from .conftest import RecordingQueue

D = "https://data.commoncrawl.org/"


def _warc(
    url,
    html=None,
    *,
    status="200 OK",
    ctype="text/html; charset=utf-8",
    warc_type="response",
    body=None,
) -> bytes:
    body = body if body is not None else html.encode("utf-8")
    http = f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n\r\n".encode() + body
    warc = (
        (
            f"WARC/1.0\r\nWARC-Type: {warc_type}\r\nWARC-Target-URI: {url}\r\n"
            f"Content-Length: {len(http)}\r\n\r\n"
        ).encode()
        + http
        + b"\r\n\r\n"
    )
    return gzip.compress(warc)


def _article(title: str, paras: int = 10) -> str:
    """HTML that clean_html extracts and quality_ok accepts (>150 varied words)."""
    words = (
        "asyncio tasks coroutines schedule concurrently event loop awaitable future "
        "callback cancel timeout gather queue lock semaphore stream protocol"
    ).split()
    body = "".join(
        "<p>" + " ".join(f"{w}{i}{j}" for j, w in enumerate(words)) + ".</p>" for i in range(paras)
    )
    return (
        f"<html><head><title>{title}</title></head><body><article>"
        f"<h1>{title}</h1>{body}</article></body></html>"
    )


class FakeCC:
    """Serves a fake data.commoncrawl.org: per crawl, a WARC file, a cdx file in
    gzip blocks of `per_block` lines, and a cluster.idx pointing at them; plus
    HEAD for cluster.idx sizes. Range requests are answered from the bytes."""

    def __init__(self, crawls: dict[str, list[tuple[str, str]]], per_block: int = 2, entry=None):
        self.blobs: dict[str, bytes] = {}
        self.range_calls: list[tuple[str, str]] = []
        for crawl, pages in crawls.items():
            warc_name = f"crawl-data/{crawl}/x.warc.gz"
            warc, rows = b"", []
            for url, html in pages:
                rec = _warc(url, html)
                d = {
                    "url": url,
                    "status": "200",
                    "mime": "text/html",
                    "mime-detected": "text/html",
                    "languages": "eng",
                    "filename": warc_name,
                    "offset": str(len(warc)),
                    "length": str(len(rec)),
                    "timestamp": "20261116000000",
                } | ((entry or {}).get(url, {}))
                rows.append((surt_prefix(url), d))
                warc += rec
            rows.sort(key=lambda r: r[0])
            cdx, cluster = b"", b""
            for i in range(0, len(rows), per_block):
                chunk = rows[i : i + per_block]
                block = gzip.compress(
                    b"".join(f"{k} 20261116000000 {json.dumps(d)}\n".encode() for k, d in chunk)
                )
                cluster += (
                    f"{chunk[0][0]} 20261116000000\tcdx-00000.gz\t{len(cdx)}\t"
                    f"{len(block)}\t{i // per_block + 1}\n"
                ).encode()
                cdx += block
            base = f"cc-index/collections/{crawl}/indexes/"
            self.blobs |= {
                warc_name: warc,
                base + "cdx-00000.gz": cdx,
                base + "cluster.idx": cluster,
            }

    def install(self, router):
        router.head(url__regex=rf"{D}.*").mock(side_effect=self._head)
        router.get(url__regex=rf"{D}.*").mock(side_effect=self._get)

    def _head(self, request):
        name = str(request.url).removeprefix(D)
        if name not in self.blobs:
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-length": str(len(self.blobs[name]))})

    def _get(self, request):
        name = str(request.url).removeprefix(D)
        self.range_calls.append((name, request.headers["range"]))
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        return httpx.Response(206, content=self.blobs[name][start : end + 1])


def _source(client, crawls, **kw):
    return CommonCrawlSource(
        client,
        crawls=crawls,
        max_pages=kw.pop("max_pages", 100),
        clean_in_thread=False,
        base_delay=0,
        **kw,
    )


# 0. Fixture sanity check
def test_fixture_article_is_accepted():
    data = clean_html(_article("T"), "https://example.com/t")
    assert data is not None
    page = Page(url="https://example.com/t", title=data["title"], text=data["text"], source="seed")
    assert quality_ok(page) == (True, "ok")


# 1-5. SURT & patterns
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("docs.python.org/3/*", "org,python,docs)/3/"),
        ("https://www.postgresql.org/docs/", "org,postgresql)/docs/"),
        ("react.dev", "dev,react)/"),
        ("developer.mozilla.org/en-US/docs/*", "org,mozilla,developer)/en-us/docs/"),
        ("*.rust-lang.org", "org,rust-lang,"),
        ("Example.COM:8080/A", "com,example)/a"),
    ],
)
def test_surt_prefix(pattern, expected):
    assert surt_prefix(pattern) == expected


def test_surt_matches_real_cc_keys():
    assert "org,python,docs)/3/library/__future__.html".startswith(
        surt_prefix("docs.python.org/3/*")
    )
    assert "org,postgresql)/docs/current/indexes.html".startswith(
        surt_prefix("https://www.postgresql.org/docs/current/*")
    )


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("docs.python.org/3/*", "docs.python.org"),
        ("*.rust-lang.org", "rust-lang.org"),
        ("www.postgresql.org/docs/*", "postgresql.org"),
        ("https://react.dev/*", "react.dev"),
    ],
)
def test_pattern_source(pattern, expected):
    assert pattern_source(pattern) == expected


def test_read_patterns(tmp_path):
    p = tmp_path / "p.txt"
    p.write_text("# comment\n\n  docs.python.org/3/*  python\nreact.dev/* # inline\n")
    assert read_patterns(p) == [("docs.python.org/3/*", "python"), ("react.dev/*", None)]

    bad = tmp_path / "bad.txt"
    bad.write_text("ok.dev/* ok\na b c\n")
    with pytest.raises(ValueError, match="line 2"):
        read_patterns(bad)


def test_devdocs_pattern_file():
    path = Path(__file__).resolve().parent.parent / "sift" / "seeds" / "cc_devdocs.txt"
    entries = read_patterns(path)
    assert len(entries) == 36
    patterns = [p for p, _ in entries]
    assert len(set(patterns)) == 36
    for pat, _ in entries:
        assert "://" not in pat
        if "/" in pat:
            assert pat.endswith("/*")


# 6-9. Crawl discovery
def test_candidate_crawls():
    cands = candidate_crawls(date(2026, 12, 16))
    assert cands[0] == "CC-MAIN-2026-51"
    assert "CC-MAIN-2026-47" in cands
    assert len(cands) == len(set(cands))
    assert any(c.startswith("CC-MAIN-2026-2") for c in cands)


async def test_recent_crawls_probes():
    ok = {"CC-MAIN-2026-47", "CC-MAIN-2026-43", "CC-MAIN-2026-39", "CC-MAIN-2026-35"}
    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{D}.*").mock(
            side_effect=lambda req: (
                httpx.Response(200, headers={"content-length": "100"})
                if any(c in str(req.url) for c in ok)
                else httpx.Response(404)
            )
        )
        async with httpx.AsyncClient() as client:
            got = await recent_crawls(client, 3, today=date(2026, 12, 16), base_delay=0)
    assert got == ["CC-MAIN-2026-47", "CC-MAIN-2026-43", "CC-MAIN-2026-39"]


async def test_recent_crawls_403_is_missing():
    from .test_cc_http import S3_MISSING_XML

    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{D}.*").mock(
            side_effect=lambda req: (
                httpx.Response(200, headers={"content-length": "100"})
                if "CC-MAIN-2026-47" in str(req.url)
                else httpx.Response(403)
            )
        )
        router.get(url__regex=rf"{D}.*").mock(return_value=httpx.Response(403, text=S3_MISSING_XML))
        async with httpx.AsyncClient() as client:
            got = await recent_crawls(client, 1, today=date(2026, 12, 16), base_delay=0)
    assert got == ["CC-MAIN-2026-47"]


async def test_recent_crawls_none():
    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{D}.*").mock(return_value=httpx.Response(404))
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommonCrawlError):
                await recent_crawls(client, 1, today=date(2026, 12, 16), base_delay=0)


# 10-17. Cluster index
async def test_blocks_small_cluster():
    pages = [(f"https://site{i:02d}.example.com/p", "<html></html>") for i in range(10)]
    fake = FakeCC({"C1": pages}, per_block=2)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            blocks = await idx.blocks(surt_prefix("site06.example.com/*"))
    # sorted keys are com,example,site00)/p .. site09)/p; site06 is in block 3 (indices 6,7)
    assert len(blocks) == 2
    assert blocks[0].offset < blocks[1].offset
    all_blocks = []
    for line in fake.blobs["cc-index/collections/C1/indexes/cluster.idx"].splitlines():
        f = line.split(b"\t")
        all_blocks.append((f[1].decode(), int(f[2]), int(f[3])))
    assert [(b.filename, b.offset, b.length) for b in blocks] == [all_blocks[2], all_blocks[3]]


async def test_blocks_prefix_before_everything():
    pages = [(f"https://site{i}.example.com/p", "<html></html>") for i in range(4)]
    fake = FakeCC({"C1": pages}, per_block=2)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            assert await idx.blocks("0") == []
            assert len(await idx.blocks("com,example,site0")) == 1


async def test_blocks_prefix_after_everything():
    pages = [(f"https://site{i}.example.com/p", "<html></html>") for i in range(4)]
    fake = FakeCC({"C1": pages}, per_block=2)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            blocks = await idx.blocks("zzz")
    assert len(blocks) == 1


async def test_blocks_prefix_spans_many_blocks():
    pages = [(f"https://a.dev/p{i:02d}", "<html></html>") for i in range(30)]
    pages.insert(0, ("https://0.dev/p", "<html></html>"))
    fake = FakeCC({"C1": pages}, per_block=3)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            blocks = await idx.blocks(surt_prefix("a.dev/*"))
    # 30 keys in blocks of 3 = 10 blocks + 1 preceding block holding 0.dev
    assert len(blocks) == 11


async def test_blocks_binary_search_matches_bruteforce():
    rng = random.Random(42)
    keys = sorted(
        {f"org,host{i // 10:04d})/p/{i:05d}/{rng.randrange(1000):03d}" for i in range(20_000)}
    )
    cluster_lines = [
        f"{k} 20261116000000\tcdx-00000.gz\t{i * 100}\t100\t{i + 1}\n".encode()
        for i, k in enumerate(keys)
    ]
    cluster_bytes = b"".join(cluster_lines)
    assert len(cluster_bytes) > 1_000_000

    def brute_force(prefix: str):
        out = []
        prev = None
        for i, k in enumerate(keys):
            blk = ("cdx-00000.gz", i * 100, 100)
            if k < prefix:
                prev = blk
                continue
            if prev is not None:
                out.append(prev)
                prev = None
            if k.startswith(prefix):
                out.append(blk)
                continue
            return out
        if prev is not None:
            out.append(prev)
        return out

    range_calls: list[tuple[int, int]] = []
    idx_url = f"{D}cc-index/collections/BIG/indexes/cluster.idx"

    def on_get(req):
        s, e = map(int, req.headers["range"].removeprefix("bytes=").split("-"))
        range_calls.append((s, e))
        return httpx.Response(206, content=cluster_bytes[s : e + 1])

    with respx.mock(assert_all_called=False) as router:
        router.head(idx_url).mock(
            return_value=httpx.Response(200, headers={"content-length": str(len(cluster_bytes))})
        )
        router.get(idx_url).mock(side_effect=on_get)

        prefixes = (
            ["0", "zzz", keys[0], keys[-1]]
            + [keys[rng.randrange(len(keys))][:15] for _ in range(30)]
            + [f"org,host{rng.randrange(2500):04d})/" for _ in range(16)]
        )
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "BIG", base_delay=0)
            for p in prefixes:
                range_calls.clear()
                got = [(b.filename, b.offset, b.length) for b in await idx.blocks(p)]
                assert got == brute_force(p)
                assert len(range_calls) <= 25
                # Every probe before the final scan is PROBE_BYTES (8 KB)
                probes = [e - s + 1 for s, e in range_calls if e - s + 1 == cc.PROBE_BYTES]
                assert len(probes) >= 4


async def test_entries_filters_and_stops():
    pages = [
        ("https://a.dev/p1", "<html>1</html>"),
        ("https://b.dev/x1", "<html>x1</html>"),
        ("https://b.dev/x2", "<html>x2</html>"),
        ("https://c.dev/p2", "<html>2</html>"),
    ]
    fake = FakeCC({"C1": pages}, per_block=4)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            got = [d["url"] async for d in idx.entries(surt_prefix("b.dev/*"))]
    assert got == ["https://b.dev/x1", "https://b.dev/x2"]


async def test_entries_bad_block():
    fake = FakeCC({"C1": [("https://a.dev/p", "<html></html>")]}, per_block=2)
    key = "cc-index/collections/C1/indexes/cdx-00000.gz"
    fake.blobs[key] = b"corrupt-gzip-bytes".ljust(len(fake.blobs[key]), b"x")
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "C1", base_delay=0)
            with pytest.raises(CommonCrawlError, match="bad block"):
                async for _ in idx.entries(surt_prefix("a.dev/*")):
                    pass


async def test_no_cluster_idx():
    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{D}.*").mock(return_value=httpx.Response(404))
        async with httpx.AsyncClient() as client:
            idx = ClusterIndex(client, "MISSING", base_delay=0)
            with pytest.raises(CommonCrawlError, match="no cluster.idx"):
                await idx.blocks("dev,react)/")


# 18-25. Records & filters
def _entry(**kw):
    return {
        "url": "https://a.dev/p",
        "status": "200",
        "mime": "text/html",
        "mime-detected": "text/html",
        "languages": "eng",
        "offset": "10",
        "length": "500",
    } | kw


@pytest.mark.parametrize(
    ("overrides", "lang", "allow_query", "expected"),
    [
        ({"status": "404"}, "eng", False, False),
        ({"mime-detected": "application/pdf", "mime": "application/pdf"}, "eng", False, False),
        ({"mime-detected": "text/html", "mime": "application/octet-stream"}, "eng", False, True),
        ({"mime-detected": "text/x-robots", "mime": "text/x-robots"}, "eng", False, False),
        ({"languages": "eng"}, "eng", False, True),
        ({"languages": "eng,fra"}, "eng", False, True),
        ({"languages": "fra"}, "eng", False, False),
        ({"_drop_lang": True}, "eng", False, True),
        ({"languages": "fra"}, None, False, True),
        ({"url": "https://a.dev/p?ref=x"}, "eng", False, False),
        ({"url": "https://a.dev/p?ref=x"}, "eng", True, True),
        ({"length": "600000"}, "eng", False, False),
        ({"length": "abc"}, "eng", False, False),
        ({"_drop_offset": True}, "eng", False, False),
    ],
)
def test_keep_record(overrides, lang, allow_query, expected):
    d = _entry(**overrides)
    if d.pop("_drop_lang", False):
        d.pop("languages", None)
    if d.pop("_drop_offset", False):
        d.pop("offset", None)
    assert keep_record(d, lang=lang, allow_query=allow_query) is expected


def test_parse_response_record():
    raw = _warc("https://a.dev/p", "<html>hello</html>")
    parsed = parse_warc_record(raw)
    assert parsed is not None
    assert parsed[0] == "https://a.dev/p"
    assert parsed[1].strip() == "<html>hello</html>"


@pytest.mark.parametrize("warc_type", ["revisit", "request"])
def test_parse_skips_non_response(warc_type):
    assert parse_warc_record(_warc("https://a.dev/p", "<html></html>", warc_type=warc_type)) is None


@pytest.mark.parametrize("status", ["404 Not Found", "301 Moved Permanently"])
def test_parse_skips_non_200(status):
    assert parse_warc_record(_warc("https://a.dev/p", "<html></html>", status=status)) is None


def test_parse_corrupt():
    raw = _warc("https://a.dev/p", "<html></html>")
    assert parse_warc_record(b"not gzip") is None
    assert parse_warc_record(raw[:20]) is None
    assert parse_warc_record(gzip.compress(b"WARC/1.0\r\nno-blank-line")) is None


def test_charset_from_header():
    raw = _warc(
        "https://a.dev/p",
        ctype="text/html; charset=iso-8859-1",
        body="<html>café</html>".encode("latin-1"),
    )
    parsed = parse_warc_record(raw)
    assert parsed is not None and "café" in parsed[1]


def test_charset_from_meta():
    html_bytes = (
        b'<html><head><meta charset="windows-1252"></head><body>'
        + "café \u2014 test".encode("cp1252")
        + b"</body></html>"
    )
    raw = _warc("https://a.dev/p", ctype="text/html", body=html_bytes)
    parsed = parse_warc_record(raw)
    assert parsed is not None and "café — test" in parsed[1]


def test_unknown_charset():
    raw = _warc(
        "https://a.dev/p",
        ctype="text/html; charset=x-bogus",
        body=b"<html>hello</html>",
    )
    parsed = parse_warc_record(raw)
    assert parsed is not None
    assert parsed[0] == "https://a.dev/p"
    assert parsed[1].strip() == "<html>hello</html>"


# 26-33. HTTP behaviour
async def test_range_header_exact():
    seen = []
    rec = CCRecord("https://a.dev/p", "crawl-data/x.warc.gz", 10, 100, "20261116", "C1")

    def on_get(req):
        seen.append(req.headers["range"])
        return httpx.Response(206, content=b"x" * 100)

    with respx.mock() as router:
        router.get(f"{D}crawl-data/x.warc.gz").mock(side_effect=on_get)
        async with httpx.AsyncClient() as client:
            got = await fetch_record(client, rec, base_delay=0)
    assert got == b"x" * 100
    assert seen == ["bytes=10-109"]


async def test_range_retries_503_then_206():
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(
            side_effect=[httpx.Response(503), httpx.Response(206, content=b"abcd")]
        )
        async with httpx.AsyncClient() as client:
            got = await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert got == b"abcd"
    assert route.call_count == 2


async def test_range_honours_retry_after(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(cc.asyncio, "sleep", fake_sleep)
    with respx.mock() as router:
        router.get(f"{D}f").mock(
            side_effect=[
                httpx.Response(503, headers={"Retry-After": "3"}),
                httpx.Response(206, content=b"abcd"),
            ]
        )
        async with httpx.AsyncClient() as client:
            await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert sleeps and sleeps[0] >= 3


async def test_range_retries_dropped_connection():
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(
            side_effect=[httpx.RemoteProtocolError("x"), httpx.Response(206, content=b"abcd")]
        )
        async with httpx.AsyncClient() as client:
            got = await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert got == b"abcd"
    assert route.call_count == 2


async def test_range_refuses_200_without_reading():
    class BoomStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("body should not be iterated on 200")
            yield b""

    with respx.mock() as router:
        route = router.get(f"{D}f").mock(return_value=httpx.Response(200, stream=BoomStream()))
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommonCrawlError, match="HTTP 200"):
                await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert route.call_count == 1


async def test_range_short_read_retried():
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(
            side_effect=[
                httpx.Response(206, content=b"ab"),
                httpx.Response(206, content=b"abcd"),
            ]
        )
        async with httpx.AsyncClient() as client:
            got = await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert got == b"abcd"
    assert route.call_count == 2


async def test_range_gives_up():
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(return_value=httpx.Response(503))
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommonCrawlError):
                await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert route.call_count == cc.ATTEMPTS


async def test_range_hard_error():
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(return_value=httpx.Response(403))
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommonCrawlError, match="HTTP 403"):
                await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)
    assert route.call_count == 1


# 34-42. Source
async def test_source_end_to_end():
    fake = FakeCC(
        {
            "C2": [
                ("https://a.dev/1", _article("Page One")),
                ("https://a.dev/2", _article("Page Two")),
            ],
            "C1": [("https://a.dev/3", _article("Page Three"))],
        }
    )
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C2", "C1"], concurrency=2)
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert {p.title for p in pages} == {"Page One", "Page Two", "Page Three"}
    assert all(isinstance(p, Page) and p.text for p in pages)


async def test_newest_copy_wins():
    fake = FakeCC(
        {
            "C2": [("https://a.dev/1", _article("New"))],
            "C1": [("https://a.dev/1", _article("Old"))],
        }
    )
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C2", "C1"], concurrency=2)
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert len(pages) == 1
    assert pages[0].title == "New"


async def test_older_crawl_only_when_needed():
    fake = FakeCC(
        {
            "C2": [(f"https://a.dev/{i}", _article(f"P{i}")) for i in range(5)],
            "C1": [("https://a.dev/old", _article("Old"))],
        }
    )
    q = RecordingQueue()
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C2", "C1"], concurrency=2)
            await crawl_into_index(
                src,
                ["a.dev/*"],
                enqueue=q,
                scope=None,
                source="a",
                max_pages=2,
                min_words=150,
                follow_links=False,
            )
    assert len(q.jobs) == 2
    assert not any("C1" in name for name, _ in fake.range_calls)


async def test_fetch_budget():
    fake = FakeCC({"C1": [(f"https://a.dev/{i}", _article(f"P{i}")) for i in range(10)]})
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C1"], max_pages=3)
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert len(pages) == 3
    warc_calls = [name for name, _ in fake.range_calls if name.endswith(".warc.gz")]
    assert len(warc_calls) <= 3


async def test_early_close_cancels_tasks():
    fake = FakeCC({"C1": [(f"https://a.dev/{i}", _article(f"P{i}")) for i in range(6)]})
    gate = asyncio.Event()
    first = True
    orig_get = fake._get

    async def slow_get(req):
        nonlocal first
        name = str(req.url).removeprefix(D)
        if name.endswith(".warc.gz"):
            if first:
                first = False
            else:
                await gate.wait()
        return orig_get(req)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with respx.mock(assert_all_called=False) as router:
            router.head(url__regex=rf"{D}.*").mock(side_effect=fake._head)
            router.get(url__regex=rf"{D}.*").mock(side_effect=slow_get)
            async with httpx.AsyncClient() as client:
                src = _source(client, ["C1"], concurrency=4)
                async with aclosing(src.crawl(["a.dev/*"])) as gen:
                    async for _ in gen:
                        break
        assert asyncio.all_tasks() == {asyncio.current_task()}
    assert not [w for w in caught if "Task was destroyed" in str(w.message)]


async def test_bad_record_skipped():
    fake = FakeCC(
        {
            "C1": [
                ("https://a.dev/1", _article("Good 1")),
                ("https://a.dev/2", _article("Bad")),
                ("https://a.dev/3", _article("Good 3")),
            ]
        }
    )
    # Corrupt the middle WARC record in place
    warc_name = "crawl-data/C1/x.warc.gz"
    raw_cdx = gzip.decompress(fake.blobs["cc-index/collections/C1/indexes/cdx-00000.gz"])
    for line in raw_cdx.splitlines():
        if b"https://a.dev/2" in line:
            d = json.loads(line.split(b" ", 2)[2])
            off, ln = int(d["offset"]), int(d["length"])
            blob = bytearray(fake.blobs[warc_name])
            blob[off : off + ln] = b"!" * ln
            fake.blobs[warc_name] = bytes(blob)
            break

    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C1"])
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert {p.title for p in pages} == {"Good 1", "Good 3"}
    assert src.stats["unreadable record"] == 1


async def test_index_error_moves_to_older_crawl():
    fake = FakeCC({"C1": [("https://a.dev/1", _article("From C1"))]})
    with respx.mock(assert_all_called=False) as router:
        router.head(f"{D}cc-index/collections/C2/indexes/cluster.idx").mock(
            return_value=httpx.Response(503)
        )
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C2", "C1"], concurrency=2)
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert [p.title for p in pages] == ["From C1"]
    assert src.stats["index errors"] == 1


async def test_query_filters_applied():
    pages = [
        ("https://a.dev/pdf", _article("PDF")),
        ("https://a.dev/q?ref=1", _article("Query")),
        ("https://a.dev/fr", _article("French")),
        ("https://a.dev/404", _article("Not Found")),
        ("https://a.dev/ok", _article("Okay")),
    ]
    entry = {
        "https://a.dev/pdf": {"mime": "application/pdf", "mime-detected": "application/pdf"},
        "https://a.dev/fr": {"languages": "fra"},
        "https://a.dev/404": {"status": "404"},
    }
    fake = FakeCC({"C1": pages}, entry=entry)
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C1"])
            pages_out = [p async for p in src.crawl(["a.dev/*"])]
    assert [p.title for p in pages_out] == ["Okay"]
    warc_calls = [name for name, _ in fake.range_calls if name.endswith(".warc.gz")]
    assert len(warc_calls) == 1


async def test_crawl_into_index_with_source():
    fake = FakeCC(
        {
            "C1": [
                ("https://a.dev/1", _article("One")),
                ("https://a.dev/2", _article("Two")),
                ("https://a.dev/3", _article("Three")),
                ("https://a.dev/short", _article("Short", paras=2)),
            ]
        }
    )
    q = RecordingQueue()
    report = CrawlReport()
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C1"])
            await crawl_into_index(
                src,
                ["a.dev/*"],
                enqueue=q,
                scope=None,
                source="label",
                max_pages=10,
                min_words=150,
                follow_links=False,
                report=report,
            )
    assert len(q.jobs) == 3
    assert all(payload["source"] == "label" for _, payload in q.jobs)
    assert report.line() == "fetched 4  queued 3  rejected 1 (too short 1)"


async def test_source_executor_and_custom_data_url():
    from concurrent.futures import ThreadPoolExecutor

    s3 = "https://cc-mirror.example/"  # any mirror of data.commoncrawl.org
    fake = FakeCC({"C1": [("https://a.dev/1", _article("Via S3"))]})
    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{s3}.*").mock(
            side_effect=lambda req: (
                httpx.Response(
                    200,
                    headers={"content-length": str(len(fake.blobs[str(req.url).removeprefix(s3)]))},
                )
                if str(req.url).removeprefix(s3) in fake.blobs
                else httpx.Response(404)
            )
        )
        router.get(url__regex=rf"{s3}.*").mock(
            side_effect=lambda req: httpx.Response(
                206,
                content=fake.blobs[str(req.url).removeprefix(s3)][
                    int(req.headers["range"].removeprefix("bytes=").split("-")[0]) : int(
                        req.headers["range"].removeprefix("bytes=").split("-")[1]
                    )
                    + 1
                ],
            )
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            async with httpx.AsyncClient() as client:
                src = _source(client, ["C1"], executor=pool, data_url=s3)
                pages = [p async for p in src.crawl(["a.dev/*"])]
    assert [p.title for p in pages] == ["Via S3"]


# ------------------------------------------- pacing and blocks (politeness P1)


def _paced_client(t, **kw):
    from sift.seeds.cc_http import PacedClient, Pacer

    return PacedClient(pacer=Pacer(1000.0, clock=t.clock, sleep=t.sleep, **kw))


async def test_paced_range_waits_out_a_block():
    from .test_cc_http import BLOCK_HTML, FakeTime

    t = FakeTime()
    with respx.mock() as router:
        route = router.get(f"{D}f").mock(
            side_effect=[
                httpx.Response(403, text=BLOCK_HTML),
                httpx.Response(403, text=BLOCK_HTML),
                httpx.Response(206, content=b"abcd"),
            ]
        )
        async with _paced_client(t) as client:
            assert await cc._range_get(client, f"{D}f", 0, 3, base_delay=0) == b"abcd"
            assert client.pacer.stats["blocked"] == 2
    assert route.call_count == 3
    assert sum(t.slept) >= 60  # waited out the block pause


async def test_paced_range_gives_up_with_blocked_error():
    from sift.seeds.commoncrawl import CommonCrawlBlocked

    from .test_cc_http import BLOCK_HTML, FakeTime

    t = FakeTime()
    with respx.mock() as router:
        router.get(f"{D}f").mock(return_value=httpx.Response(403, text=BLOCK_HTML))
        async with _paced_client(t, max_block_s=300) as client:
            with pytest.raises(CommonCrawlBlocked):
                await cc._range_get(client, f"{D}f", 0, 3, base_delay=0)


async def test_size_403_missing_key_is_none():
    from .test_cc_http import S3_MISSING_XML, FakeTime

    t = FakeTime()
    with respx.mock() as router:
        router.head(f"{D}x").mock(return_value=httpx.Response(403))
        router.get(f"{D}x").mock(return_value=httpx.Response(403, text=S3_MISSING_XML))
        async with _paced_client(t) as client:
            assert await cc._size(client, f"{D}x", base_delay=0) is None


async def test_size_403_block_is_waited_out():
    from .test_cc_http import BLOCK_HTML, FakeTime

    t = FakeTime()
    with respx.mock() as router:
        router.head(f"{D}x").mock(
            side_effect=[httpx.Response(403), httpx.Response(200, headers={"content-length": "7"})]
        )
        router.get(f"{D}x").mock(return_value=httpx.Response(403, text=BLOCK_HTML))
        async with _paced_client(t) as client:
            assert await cc._size(client, f"{D}x", base_delay=0) == 7
            assert client.pacer.stats["blocked"] == 1


# --------------------------------------------- resume and clean stop (P3)


def test_pattern_like_and_matches():
    from sift.seeds.commoncrawl import pattern_like, pattern_matches

    assert pattern_like("docs.python.org/3/*") == "https://docs.python.org/3/%"
    assert (
        pattern_like("www.postgresql.org/docs/current/*") == "https://postgresql.org/docs/current/%"
    )
    assert pattern_like("*.rust-lang.org") == "https://%.rust-lang.org/%"
    assert pattern_like("a.dev/__init__/*") == "https://a.dev/\\_\\_init\\_\\_/%"
    assert pattern_matches("docs.python.org/3/*", "https://docs.python.org/3/library/asyncio.html")
    assert not pattern_matches("docs.python.org/3/*", "https://docs.python.org/2/library/x.html")
    assert pattern_matches(
        "developer.mozilla.org/en-US/docs/*", "https://developer.mozilla.org/en-us/docs/Web"
    )
    assert pattern_matches("*.rust-lang.org", "https://doc.rust-lang.org/std")
    assert not pattern_matches("*.rust-lang.org", "https://rust-lang.org.evil.com/x")


async def test_source_skips_known_urls():
    fake = FakeCC({"C1": [(f"https://a.dev/{i}", _article(f"Page {i}")) for i in range(3)]})
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        async with httpx.AsyncClient() as client:
            src = _source(client, ["C1"])
            src.skip_urls = {"https://a.dev/1"}
            pages = [p async for p in src.crawl(["a.dev/*"])]
    assert sorted(p.url for p in pages) == ["https://a.dev/0", "https://a.dev/2"]
    assert src.stats["already indexed"] == 1
    assert sum("crawl-data/" in name for name, _ in fake.range_calls) == 2  # 1 not downloaded


async def test_source_stops_on_block_instead_of_skipping():
    from sift.seeds.cc_http import PacedClient, Pacer
    from sift.seeds.commoncrawl import CommonCrawlBlocked

    from .test_cc_http import BLOCK_HTML, FakeTime

    class BlockedWarcs(FakeCC):
        def _get(self, request):
            if "crawl-data/" in str(request.url):
                return httpx.Response(403, text=BLOCK_HTML)
            return super()._get(request)

    t = FakeTime()
    fake = BlockedWarcs({"C1": [("https://a.dev/1", _article("Page"))]})
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        client = PacedClient(pacer=Pacer(1000, clock=t.clock, sleep=t.sleep, max_block_s=0))
        async with client:
            src = _source(client, ["C1"])
            with pytest.raises(CommonCrawlBlocked):
                [p async for p in src.crawl(["a.dev/*"])]
    assert src.stats["fetch failed"] == 0  # not swallowed as an ordinary failure


async def test_index_lookup_block_stops_instead_of_skipping():
    from sift.seeds.cc_http import PacedClient, Pacer
    from sift.seeds.commoncrawl import CommonCrawlBlocked

    from .test_cc_http import BLOCK_HTML, FakeTime

    t = FakeTime()
    with respx.mock(assert_all_called=False) as router:
        router.head(url__regex=rf"{D}.*").mock(return_value=httpx.Response(403))
        router.get(url__regex=rf"{D}.*").mock(return_value=httpx.Response(403, text=BLOCK_HTML))
        client = PacedClient(pacer=Pacer(1000, clock=t.clock, sleep=t.sleep, max_block_s=0))
        async with client:
            src = _source(client, ["C1"])
            with pytest.raises(CommonCrawlBlocked):
                [p async for p in src.crawl(["a.dev/*"])]
    assert src.stats["index errors"] == 0

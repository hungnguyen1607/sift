"""Import pages from Common Crawl into the local index.

Common Crawl (https://commoncrawl.org) is a nonprofit that crawls the web every
month and publishes it for free. For each crawl it also publishes a sorted URL
index (the "ZipNum" index: cluster.idx plus cdx-NNNNN.gz files) saying which
WARC file holds each captured page and at which byte offset. Sift searches that
index itself with HTTP Range requests (a binary search of cluster.idx, then
only the ~250 KB blocks that match) and fetches each page as one ~30 KB Range
request. Everything goes to data.commoncrawl.org; the public CDX API at
index.commoncrawl.org is slow and drops connections under load, so it's not used.

Nothing here contacts the original sites: CCBot honoured each site's
robots.txt when it crawled. Pages are cleaned with the live pipeline's
``clean_html`` so their text and offsets match what the API returns, and
``CommonCrawlSource`` has the same ``crawl()`` interface as ``Crawler``, so
``crawl_into_index`` applies the quality gate and queues them unchanged.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import random
import re
import zlib
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from sift.pipeline.candidates import domain_of, normalize_url
from sift.pipeline.models import Page
from sift.seeds.crawler import clean_to_page

log = logging.getLogger(__name__)

DATA_URL = "https://data.commoncrawl.org/"
# Common Crawl's S3 bucket needs signed AWS requests (anonymous HTTPS gets 403,
# checked 2026-12-16), so everything goes through data.commoncrawl.org.
INDEX_DIR = DATA_URL + "cc-index/collections/{crawl}/indexes/"


def _index_dir(data_url: str, crawl: str) -> str:
    return data_url.rstrip("/") + f"/cc-index/collections/{crawl}/indexes/"


DEFAULT_CRAWLS = 3  # newest monthly crawls merged; one crawl covers a site only partly
DEFAULT_CONCURRENCY = 6  # record fetches in flight
MAX_RECORD_BYTES = 500_000  # compressed; p95 is 60 KB, this only cuts pathological pages
DISCOVERY_WEEKS = 30  # how far back to look for crawls
ATTEMPTS = 5
BASE_DELAY_S = 2.0  # backoff 2, 4, 8, 16 s (+ jitter)
MAX_DELAY_S = 60.0
PROBE_BYTES = 8_192  # binary-search probe into cluster.idx
SCAN_BYTES = 65_536  # binary search stops at this window, then scans forward

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_HEADER_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.I)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w.:-]+)""", re.I)


class CommonCrawlError(Exception):
    """Common Crawl's data server didn't answer usefully after retries."""


class CommonCrawlBlocked(Exception):
    """Common Crawl has been refusing this machine ("Request blocked") for longer
    than we're willing to wait. Deliberately NOT a CommonCrawlError: per-record
    and per-crawl error handling must not swallow it. Imports stop and can be
    resumed later by running the same command again."""


# CloudFront's rate-limit page. S3 also answers 403 for a *missing* key (with an
# XML AccessDenied body), so the body is what tells "blocked" from "missing".
_BLOCK_MARKERS = ("Request blocked", "The request could not be satisfied")


def is_block_page(body: bytes | str) -> bool:
    text = body.decode("latin-1", "replace") if isinstance(body, bytes) else body
    return any(marker in text[:4096] for marker in _BLOCK_MARKERS)


@dataclass(frozen=True, slots=True)
class CCRecord:
    url: str
    filename: str
    offset: int
    length: int
    timestamp: str  # "20261116041755"
    crawl: str  # "CC-MAIN-2026-47"


@dataclass(frozen=True, slots=True)
class _Block:
    filename: str  # "cdx-00042.gz"
    offset: int
    length: int


# --------------------------------------------------------------------- HTTP


def _retry_after_s(resp: httpx.Response) -> float:
    value = (resp.headers.get("retry-after") or "").strip()
    return min(MAX_DELAY_S, float(value)) if value.isdigit() else 0.0


def _backoff(attempt: int, base: float, retry_after: float = 0.0) -> float:
    delay = base * 2**attempt + random.uniform(0, base / 2)
    return min(MAX_DELAY_S, max(delay, retry_after))


async def _range_get(
    client: httpx.AsyncClient,
    url: str,
    start: int,
    end: int,
    *,
    attempts: int = ATTEMPTS,
    base_delay: float = BASE_DELAY_S,
) -> bytes:
    """Bytes ``start..end`` (inclusive) of ``url``. Streams, so the status is
    checked before any body is read: a 200 would mean the server ignored the
    Range header and is sending a whole multi-GB file. Retries timeouts, dropped
    connections, 5xx and short reads; anything else fails at once.

    With a paced client (``client.pacer``, see cc_http.py) every request first
    waits its turn, and 429/503 or a CloudFront block page become a shared
    pause plus a slower rate instead of an error. Those retries don't use up
    ``attempts``; the pacer raises CommonCrawlBlocked if a block lasts too long."""
    pacer = getattr(client, "pacer", None)
    want = end - start + 1
    reason = ""
    attempt = 0
    while True:
        if pacer is not None:
            await pacer.acquire()
        retry_after = 0.0
        slow: str | None = None
        try:
            async with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as resp:
                if resp.status_code == 206:
                    body = await resp.aread()
                    if len(body) == want:
                        if pacer is not None:
                            pacer.ok()
                        return body
                    reason = f"short read {len(body)}/{want}"
                elif resp.status_code in (429, 503):
                    slow, reason = "throttled", f"HTTP {resp.status_code}"
                    retry_after = _retry_after_s(resp)
                elif resp.status_code == 403 and is_block_page(await resp.aread()):
                    slow, reason = "blocked", "HTTP 403 (request blocked)"
                elif resp.status_code in _RETRY_STATUS:
                    reason = f"HTTP {resp.status_code}"
                else:
                    raise CommonCrawlError(f"{url}: HTTP {resp.status_code}")
        except httpx.TransportError as e:
            reason = type(e).__name__
        if slow is not None and pacer is not None:
            pacer.slow_down(slow, retry_after)
            continue  # paced: wait it out without using up an attempt
        attempt += 1
        if attempt >= attempts:
            raise CommonCrawlError(f"{url} [{start}-{end}]: {reason} after {attempts} attempts")
        await asyncio.sleep(_backoff(attempt - 1, base_delay, retry_after))


async def _blocked(client: httpx.AsyncClient, url: str) -> bool | None:
    """For a 403 on HEAD (no body to look at): fetch one byte to tell a
    CloudFront block page (True) from S3's "missing key" answer (False).
    None if the check itself failed: unknown, so the caller retries rather than
    calling the file missing (that would skip a whole crawl on a flaky line)."""
    pacer = getattr(client, "pacer", None)
    if pacer is not None:
        await pacer.acquire()
    try:
        async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as resp:
            return resp.status_code == 403 and is_block_page(await resp.aread())
    except httpx.TransportError:
        return None


async def _size(
    client: httpx.AsyncClient,
    url: str,
    *,
    attempts: int = ATTEMPTS,
    base_delay: float = BASE_DELAY_S,
) -> int | None:
    """Content length via HEAD, or None if the file doesn't exist (404, or a
    403 that isn't a block page: S3 answers 403 for missing keys when listing
    is off). Paced like ``_range_get``."""
    pacer = getattr(client, "pacer", None)
    reason = ""
    attempt = 0
    while True:
        if pacer is not None:
            await pacer.acquire()
        slow: str | None = None
        try:
            resp = await client.head(url)
        except httpx.TransportError as e:
            reason = type(e).__name__
        else:
            if resp.status_code == 200:
                if pacer is not None:
                    pacer.ok()
                return int(resp.headers["content-length"])
            if resp.status_code == 404:
                return None
            if resp.status_code == 403:
                verdict = await _blocked(client, url)
                if verdict is False:
                    return None  # S3: missing key
                if verdict:
                    slow, reason = "blocked", "HTTP 403 (request blocked)"
                else:
                    reason = "HTTP 403 (couldn't check whether it was a block)"
            elif resp.status_code in (429, 503):
                slow, reason = "throttled", f"HTTP {resp.status_code}"
            elif resp.status_code in _RETRY_STATUS:
                reason = f"HTTP {resp.status_code}"
            else:
                raise CommonCrawlError(f"{url}: HTTP {resp.status_code}")
        if slow is not None and pacer is not None:
            pacer.slow_down(slow)
            continue
        attempt += 1
        if attempt >= attempts:
            raise CommonCrawlError(f"{url}: {reason} after {attempts} attempts")
        await asyncio.sleep(_backoff(attempt - 1, base_delay))


# -------------------------------------------------------------------- crawls


def candidate_crawls(today: date, weeks: int = DISCOVERY_WEEKS) -> list[str]:
    """Crawl IDs that could exist in the last ``weeks`` weeks, newest first.
    IDs are "CC-MAIN-<year>-<week>"; both ISO and %W week numbers are tried."""
    out: list[str] = []
    for i in range(weeks):
        d = today - timedelta(weeks=i)
        iso_year, iso_week, _ = d.isocalendar()
        for cid in (f"CC-MAIN-{iso_year}-{iso_week:02d}", f"CC-MAIN-{d:%Y}-{d:%W}"):
            if cid not in out:
                out.append(cid)
    return out


async def recent_crawls(
    client: httpx.AsyncClient,
    n: int = DEFAULT_CRAWLS,
    *,
    today: date | None = None,
    base_delay: float = BASE_DELAY_S,
    data_url: str = DATA_URL,
) -> list[str]:
    """The newest ``n`` crawls, found by checking which candidate IDs have a
    cluster.idx (one ~50 ms HEAD each), so no dependency on the index server."""
    found: list[str] = []
    for crawl in candidate_crawls(today or date.today()):
        url = _index_dir(data_url, crawl) + "cluster.idx"
        if await _size(client, url, base_delay=base_delay) is not None:
            found.append(crawl)
            if len(found) == n:
                break
    if not found:
        raise CommonCrawlError(f"no Common Crawl index found in the last {DISCOVERY_WEEKS} weeks")
    return found


# --------------------------------------------------------------------- index


def surt_prefix(pattern: str) -> str:
    """The index key prefix for a URL pattern (keys are SURTs: host reversed,
    ``www.`` dropped, lower-cased).

    "docs.python.org/3/*"        → "org,python,docs)/3/"
    "https://www.postgresql.org/docs/" → "org,postgresql)/docs/"
    "react.dev"                  → "dev,react)/"
    "*.rust-lang.org"            → "org,rust-lang,"   (every subdomain, not the bare host)
    """
    rest = pattern.strip().split("://", 1)[-1].removesuffix("*")
    host, _, path = rest.partition("/")
    host = host.lower().split(":", 1)[0].rstrip(".")
    if host.startswith("*."):
        return ",".join(reversed(host[2:].split("."))) + ","
    host = host.removeprefix("www.")
    return ",".join(reversed(host.split("."))) + ")/" + path.lower()


def _cluster_key(line: bytes) -> str:
    return line.split(b"\t", 1)[0].split(b" ", 1)[0].decode("latin-1")


class ClusterIndex:
    """One crawl's ZipNum index on the data server. ``cluster.idx`` is sorted
    and has one line per ~3,000 captures: the first key of a gzip block in a
    cdx-NNNNN.gz file, and where that block is. Latin-1 keeps byte order, so
    Python string comparison matches the file's sort order."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        crawl: str,
        *,
        base_delay: float = BASE_DELAY_S,
        data_url: str = DATA_URL,
    ):
        self.client = client
        self.crawl = crawl
        self.base = _index_dir(data_url, crawl)
        self.base_delay = base_delay
        self._cluster_size: int | None = None

    async def _cluster(self, start: int, end: int) -> bytes:
        end = min(end, self._cluster_size - 1)
        return await _range_get(
            self.client, self.base + "cluster.idx", start, end, base_delay=self.base_delay
        )

    async def blocks(self, prefix: str) -> list[_Block]:
        """The cdx blocks that can hold keys starting with ``prefix``: the last
        block whose first key sorts before it (the prefix may begin inside
        that block) plus every block whose first key starts with it."""
        if self._cluster_size is None:
            size = await _size(self.client, self.base + "cluster.idx", base_delay=self.base_delay)
            if not size:
                raise CommonCrawlError(f"{self.crawl}: no cluster.idx")
            self._cluster_size = size

        # 1. Binary search on byte offsets. Invariant: the first full line
        #    after `lo` sorts before `prefix` (or lo == 0).
        lo, hi = 0, self._cluster_size
        while hi - lo > SCAN_BYTES:
            mid = (lo + hi) // 2
            chunk = await self._cluster(mid, mid + PROBE_BYTES - 1)
            nl = chunk.find(b"\n")
            line = chunk[nl + 1 :].split(b"\n", 1)[0] if nl >= 0 else b""
            if line and _cluster_key(line) < prefix:
                lo = mid
            else:
                hi = mid

        # 2. Scan forward from lo.
        out: list[_Block] = []
        prev: _Block | None = None
        pos, buf, drop_partial = lo, b"", lo > 0
        while pos < self._cluster_size:
            buf += await self._cluster(pos, pos + SCAN_BYTES - 1)
            pos += SCAN_BYTES
            lines = buf.split(b"\n")
            buf = lines.pop() if pos < self._cluster_size else b""
            if drop_partial:  # lo is mid-line; the first piece is a fragment
                lines, drop_partial = lines[1:], False
            for line in lines:
                if not line:
                    continue
                key = _cluster_key(line)
                fields = line.split(b"\t")
                block = _Block(fields[1].decode(), int(fields[2]), int(fields[3]))
                if key < prefix:
                    prev = block
                    continue
                if prev is not None:
                    out.append(prev)
                    prev = None
                if key.startswith(prefix):
                    out.append(block)
                    continue
                return out
        if prev is not None:
            out.append(prev)
        return out

    async def entries(self, prefix: str) -> AsyncIterator[dict]:
        """Index entries (the JSON part of each cdx line) whose key starts with
        ``prefix``, in key order."""
        for block in await self.blocks(prefix):
            raw = await _range_get(
                self.client,
                self.base + block.filename,
                block.offset,
                block.offset + block.length - 1,
                base_delay=self.base_delay,
            )
            try:
                data = gzip.decompress(raw)
            except (OSError, EOFError, zlib.error) as e:
                raise CommonCrawlError(
                    f"{self.crawl} {block.filename}@{block.offset}: bad block"
                ) from e
            for line in data.split(b"\n"):
                key, _, rest = line.partition(b" ")
                k = key.decode("latin-1")
                if k < prefix:
                    continue
                if not k.startswith(prefix):
                    return  # sorted: nothing later can match
                _, _, payload = rest.partition(b" ")  # drop the timestamp
                try:
                    yield json.loads(payload)
                except ValueError:
                    continue


def keep_record(d: dict, *, lang: str | None, allow_query: bool) -> bool:
    """Whether an index entry is worth fetching: a 200 HTML capture in ``lang``
    (an entry without ``languages`` is kept: unknown is not foreign), without a
    query string (``?ref=``, ``?view=`` duplicates), and not huge."""
    if d.get("status") != "200":
        return False
    if (d.get("mime-detected") or d.get("mime")) not in _HTML_TYPES:
        return False
    if lang and "languages" in d and lang not in d["languages"].split(","):
        return False
    if not allow_query and "?" in d.get("url", ""):
        return False
    try:
        return 0 < int(d["length"]) <= MAX_RECORD_BYTES and int(d["offset"]) >= 0
    except (KeyError, ValueError):
        return False


async def query_index(
    index: ClusterIndex, pattern: str, *, lang: str | None = "eng", allow_query: bool = False
) -> AsyncIterator[CCRecord]:
    async for d in index.entries(surt_prefix(pattern)):
        if keep_record(d, lang=lang, allow_query=allow_query) and "filename" in d:
            yield CCRecord(
                url=d["url"],
                filename=d["filename"],
                offset=int(d["offset"]),
                length=int(d["length"]),
                timestamp=d.get("timestamp", ""),
                crawl=index.crawl,
            )


# ------------------------------------------------------------------- records


async def fetch_record(
    client: httpx.AsyncClient,
    rec: CCRecord,
    *,
    base_delay: float = BASE_DELAY_S,
    data_url: str = DATA_URL,
) -> bytes:
    return await _range_get(
        client,
        data_url.rstrip("/") + "/" + rec.filename,
        rec.offset,
        rec.offset + rec.length - 1,
        base_delay=base_delay,
    )


def _headers(block: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in block.decode("latin-1").split("\r\n"):
        name, sep, value = line.partition(":")
        if sep:
            out.setdefault(name.strip().lower(), value.strip())
    return out


def _decode(body: bytes, content_type: str | None) -> str:
    """Charset from Content-Type, else a <meta charset> near the top, else UTF-8.
    Undecodable bytes become U+FFFD rather than failing the page."""
    charset = None
    if content_type and (m := _HEADER_CHARSET.search(content_type)):
        charset = m.group(1)
    elif m := _META_CHARSET.search(body[:2048]):
        charset = m.group(1).decode("ascii", "ignore")
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def parse_warc_record(raw: bytes) -> tuple[str, str] | None:
    """(target URL, HTML) from one gzipped WARC record, or None if it isn't a
    readable 200 response (revisit/request records, redirects, corrupt bytes).
    Records Common Crawl truncated (``WARC-Truncated``) are kept: trafilatura
    copes with a cut-off tail (seen once in 150 samples; it cleaned fine)."""
    try:
        data = gzip.decompress(raw)
    except (OSError, EOFError, zlib.error):
        return None
    warc_head, sep, rest = data.partition(b"\r\n\r\n")
    if not sep:
        return None
    warc = _headers(warc_head)
    url = warc.get("warc-target-uri")
    if warc.get("warc-type") != "response" or not url:
        return None
    http_head, sep, body = rest.partition(b"\r\n\r\n")
    if not sep:
        return None
    status_line, _, header_block = http_head.partition(b"\r\n")
    parts = status_line.split()
    if len(parts) < 2 or parts[1] != b"200":
        return None
    return url, _decode(body, _headers(header_block).get("content-type"))


# -------------------------------------------------------------------- source


def pattern_source(pattern: str) -> str:
    """Default ``source`` label: "docs.python.org/3/*" → "docs.python.org",
    "*.rust-lang.org" → "rust-lang.org", "www.postgresql.org/…" → "postgresql.org"."""
    rest = pattern.strip().split("://", 1)[-1].removeprefix("*.")
    return domain_of("https://" + rest) or pattern


def _pattern_parts(pattern: str) -> tuple[str, str, bool]:
    """(host, path prefix, every-subdomain?) as normalize_url() would see them."""
    rest = pattern.strip().split("://", 1)[-1].removesuffix("*")
    host, _, path = rest.partition("/")
    host = host.lower().split(":", 1)[0].rstrip(".")
    if host.startswith("*."):
        return host[2:], "", True
    return host.removeprefix("www."), path, False


def pattern_like(pattern: str) -> str:
    """An ILIKE pattern matching the ``pages.url_norm`` values under ``pattern``."""

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    host, path, wildcard = _pattern_parts(pattern)
    if wildcard:
        return f"https://%.{esc(host)}/%"
    return f"https://{esc(host)}/{esc(path)}%"


def pattern_matches(pattern: str, url_norm: str) -> bool:
    """Whether a normalize_url() result falls under ``pattern``."""
    host, path, wildcard = _pattern_parts(pattern)
    if wildcard:
        return (urlsplit(url_norm).hostname or "").endswith("." + host)
    return url_norm.lower().startswith(f"https://{host}/{path}".lower())


def read_patterns(path: Path) -> list[tuple[str, str | None]]:
    """``PATTERN [LABEL]`` per line; ``#`` comments and blank lines ignored."""
    out: list[tuple[str, str | None]] = []
    for n, raw in enumerate(Path(path).read_text().splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) > 2:
            raise ValueError(f"line {n}: expected PATTERN [LABEL], got {raw!r}")
        out.append((parts[0], parts[1] if len(parts) == 2 else None))
    return out


class CommonCrawlSource:
    """Pages for URL patterns, from Common Crawl. Duck-types ``Crawler`` so it
    plugs into ``crawl_into_index``. One instance serves many ``crawl()`` calls
    (one per pattern); they share the per-crawl indexes and ``stats``."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        crawls: list[str],
        max_pages: int,
        concurrency: int = DEFAULT_CONCURRENCY,
        lang: str | None = "eng",
        allow_query: bool = False,
        clean_in_thread: bool = True,
        executor=None,
        base_delay: float = BASE_DELAY_S,
        data_url: str = DATA_URL,
    ):
        if not crawls:
            raise ValueError("need at least one crawl id")
        self.client = client
        self.crawls = crawls  # newest first
        self.max_pages = max_pages  # records fetched per crawl() call
        self.concurrency = max(1, concurrency)
        self.lang = lang
        self.allow_query = allow_query
        self.clean_in_thread = clean_in_thread
        self.executor = executor
        self.base_delay = base_delay
        self.data_url = data_url
        self.stats: Counter[str] = Counter()  # why records were skipped
        # Normalized URLs not to download (already indexed or queued). The CLI
        # sets this per pattern, which is what makes re-runs resume cheaply.
        self.skip_urls: set[str] = set()
        self._indexes = {
            c: ClusterIndex(client, c, base_delay=base_delay, data_url=data_url) for c in crawls
        }

    async def _records(self, patterns: list[str]) -> AsyncIterator[CCRecord]:
        seen: set[str] = set()
        produced = 0
        for pattern in patterns:
            for crawl in self.crawls:  # newest first, so the newest copy wins
                try:
                    async with aclosing(
                        query_index(
                            self._indexes[crawl],
                            pattern,
                            lang=self.lang,
                            allow_query=self.allow_query,
                        )
                    ) as records:
                        async for rec in records:
                            key = normalize_url(rec.url)
                            if key in self.skip_urls:
                                self.stats["already indexed"] += 1
                                continue
                            if key in seen:
                                continue
                            seen.add(key)
                            yield rec
                            produced += 1
                            if produced >= self.max_pages:
                                return
                except CommonCrawlError as e:
                    log.warning("common crawl: skipping %s in %s: %s", pattern, crawl, e)
                    self.stats["index errors"] += 1

    async def _page(self, rec: CCRecord) -> Page | None:
        try:
            raw = await fetch_record(
                self.client, rec, base_delay=self.base_delay, data_url=self.data_url
            )
        except CommonCrawlError as e:
            log.info("common crawl skip %s: %s", rec.url, e)
            self.stats["fetch failed"] += 1
            return None
        parsed = parse_warc_record(raw)
        if parsed is None:
            self.stats["unreadable record"] += 1
            return None
        page = await clean_to_page(
            parsed[1], rec.url, in_thread=self.clean_in_thread, executor=self.executor
        )
        if page is None:
            self.stats["no main content"] += 1
        return page

    async def crawl(
        self, seeds: list[str], *, scope: str | None = None, follow_links: bool = True
    ) -> AsyncIterator[Page]:
        """Cleaned pages for the URL patterns in ``seeds``, in completion order.
        ``scope``/``follow_links`` are ignored: Common Crawl already followed the
        links. Closing the generator cancels in-flight fetches."""
        records = self._records(seeds)
        pending: set[asyncio.Task[Page | None]] = set()
        exhausted = False
        try:
            while True:
                while not exhausted and len(pending) < self.concurrency:
                    try:
                        rec = await anext(records)
                    except StopAsyncIteration:
                        exhausted = True
                        break
                    pending.add(asyncio.create_task(self._page(rec)))
                if not pending:
                    return
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if (page := task.result()) is not None:
                        yield page
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await records.aclose()

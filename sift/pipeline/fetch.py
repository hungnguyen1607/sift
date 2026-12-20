"""Polite page fetching: robots.txt on every redirect hop, an honest
User-Agent, a hard timeout and size cap, and caches for robots files and
failed URLs so Sift never hammers a site."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

ROBOTS_TOKEN = "Sift"
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_TEXT_TYPES = ("text/plain", "text/markdown")
_SKIP_EXT = (
    ".pdf",
    ".zip",
    ".gz",
    ".tar",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".mp4",
    ".mp3",
    ".webm",
    ".exe",
    ".dmg",
    ".iso",
    ".woff",
    ".woff2",
)
_ROBOTS_OK_TTL = 24 * 3600
_ROBOTS_ERR_TTL = 3600
_FAIL_TTL = 3600
_DEAD_TTL = 24 * 3600
# Robots files are stored with a status prefix: "A" allow-all, "D" disallow-all,
# "R" followed by the robots.txt body.


class FetchError(Exception):
    def __init__(self, msg: str, *, retry_after: int | None = None):
        super().__init__(msg)
        self.retry_after = retry_after  # set when the site asked us to slow down


# A site that answers 429/503 is left alone for its Retry-After (clamped), not
# just the one URL: other pages on it would get the same answer.
_HOST_WAIT = "sift:hostwait:"
_HOST_WAIT_DEFAULT = 600
_HOST_WAIT_RANGE = (60, 3600)

_SITE_FAIL = "sift:sitefail:"
_SITE_BLOCK = "sift:siteblock:"
SITE_FAIL_WINDOW_S = 86400
SITE_BLOCK_THRESHOLD = 3
SITE_BLOCK_TTL_S = 172800

# Shared multi-tenant platforms: never block the whole domain for one tenant's 403s.
_SHARED_HOSTS = frozenset(
    {
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "github.com",
        "github.io",
        "medium.com",
        "substack.com",
        "wordpress.com",
        "blogspot.com",
        "notion.site",
    }
)
_SLD_SUFFIXES = frozenset({"co", "com", "org", "net", "ac", "gov", "edu", "ne", "or"})
_CHALLENGE_MAX_BYTES = 60_000
_CHALLENGE_MARKERS = (
    "<title>just a moment...</title>",
    "cf-browser-verification",
    "cf_chl_",
    "attention required! | cloudflare",
    "captcha-delivery.com",
    "px-captcha",
    "_incapsula_resource",
)


def site_key(host: str) -> str:
    """Registrable site key for a host (or full host for shared multi-tenant platforms)."""
    h = host.strip().lower().split(":", 1)[0].rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    if not h:
        return ""
    if h in _SHARED_HOSTS or any(h.endswith("." + sh) for sh in _SHARED_HOSTS):
        return h
    labels = h.split(".")
    if len(labels) <= 2:
        return h
    if len(labels[-1]) == 2 and labels[-2] in _SLD_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _is_bot_challenge(body: str, size_bytes: int) -> bool:
    if size_bytes >= _CHALLENGE_MAX_BYTES:
        return False
    low = body.lower()
    if any(m in low for m in _CHALLENGE_MARKERS):
        return True
    return "<title>access denied</title>" in low and "reference #" in low


def _is_site_block_reason(reason: str) -> bool:
    return reason in ("HTTP 401", "HTTP 403", "HTTP 451", "bot challenge")


def _retry_after(value: str | None) -> int:
    lo, hi = _HOST_WAIT_RANGE
    if not value:
        return _HOST_WAIT_DEFAULT
    value = value.strip()
    if value.isdigit():
        return max(lo, min(hi, int(value)))
    try:
        delta = parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError):
        return _HOST_WAIT_DEFAULT
    return max(lo, min(hi, int(delta)))


@dataclass(slots=True)
class FetchResult:
    url: str  # final URL after redirects
    body: str
    content_type: str
    last_modified: object | None = None  # datetime

    @property
    def is_html(self) -> bool:
        return self.content_type in _HTML_TYPES


class RobotsCache:
    """robots.txt per origin, cached in-process and in Redis.

    Follows RFC 9309: a 4xx robots.txt means everything is allowed; a 5xx or an
    unreachable server means nothing is (we'd rather skip a page than be rude).
    """

    def __init__(self, client: httpx.AsyncClient, redis: Redis | None, timeout: float = 2.0):
        self.client = client
        self.redis = redis
        self.timeout = timeout
        self._mem: dict[str, tuple[float, RobotFileParser | bool]] = {}

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        rules = await self._rules(origin)
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(ROBOTS_TOKEN, url)

    async def known_allowed(self, url: str) -> bool | None:
        """Cache-only robots.txt check; returns None if not cached (no network)."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        hit = self._mem.get(origin)
        if hit and hit[0] > time.monotonic():
            rules = hit[1]
        else:
            raw = await self._redis_get(origin)
            if raw is None:
                return None
            rules = self._parse(raw)
            self._mem[origin] = (time.monotonic() + min(_ROBOTS_OK_TTL, 600), rules)
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(ROBOTS_TOKEN, url)

    async def _rules(self, origin: str) -> RobotFileParser | bool:
        hit = self._mem.get(origin)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        raw = await self._redis_get(origin)
        ttl = _ROBOTS_OK_TTL
        if raw is None:
            raw, ttl = await self._download(origin)
            await self._redis_set(origin, raw, ttl)
        rules = self._parse(raw)
        self._mem[origin] = (time.monotonic() + min(ttl, 600), rules)
        if len(self._mem) > 5000:
            self._mem.clear()
        return rules

    async def _download(self, origin: str) -> tuple[str, int]:
        try:
            resp = await self.client.get(
                origin + "/robots.txt", timeout=self.timeout, follow_redirects=True
            )
        except httpx.HTTPError:
            return "D", _ROBOTS_ERR_TTL
        if resp.status_code >= 500:
            return "D", _ROBOTS_ERR_TTL
        if resp.status_code >= 400:
            return "A", _ROBOTS_OK_TTL
        return "R" + resp.text[:500_000], _ROBOTS_OK_TTL

    @staticmethod
    def _parse(raw: str) -> RobotFileParser | bool:
        if raw == "A":
            return True
        if raw == "D":
            return False
        rp = RobotFileParser()
        rp.parse(raw[1:].splitlines())
        return rp

    async def _redis_get(self, origin: str) -> str | None:
        if self.redis is None:
            return None
        try:
            return await self.redis.get(f"sift:robots:{origin}")
        except RedisError:
            return None

    async def _redis_set(self, origin: str, raw: str, ttl: int) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.set(f"sift:robots:{origin}", raw, ex=ttl)
        except RedisError:
            pass


class Fetcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        redis: Redis | None = None,
        *,
        timeout: float = 3.0,
        max_bytes: int = 3_000_000,
        max_redirects: int = 5,
        site_block_threshold: int = SITE_BLOCK_THRESHOLD,
        site_fail_window_s: int = SITE_FAIL_WINDOW_S,
        site_block_ttl_s: int = SITE_BLOCK_TTL_S,
    ):
        self.client = client
        self.redis = redis
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.site_block_threshold = site_block_threshold
        self.site_fail_window_s = site_fail_window_s
        self.site_block_ttl_s = site_block_ttl_s
        self.robots = RobotsCache(client, redis)

    @staticmethod
    def _fail_key(url: str) -> str:
        return "sift:fetchfail:" + hashlib.sha1(url.encode()).hexdigest()

    async def skip_reason(self, url: str) -> str | None:
        """Cache-only check for whether ``url`` is already known to be unreadable."""
        parts = urlsplit(url)
        host = parts.netloc.lower()
        site = site_key(parts.hostname or "")
        if self.site_block_threshold > 0 and site and await self._site_blocked(site):
            return "blocked site"
        if await self.robots.known_allowed(url) is False:
            return "robots.txt"
        if await self._recently_failed(url):
            return "failed recently"
        if await self._host_waiting(host):
            return "site waiting"
        return None

    async def fetch(self, url: str, *, accept: tuple[str, ...] = ()) -> FetchResult:
        """``accept``: extra content types to allow besides HTML and text
        (e.g. a store's JSON product endpoint)."""
        host = urlsplit(url).netloc.lower()
        site = site_key(urlsplit(url).hostname or "")
        if self.site_block_threshold > 0 and site:
            block_reason = await self._site_blocked(site)
            if block_reason:
                raise FetchError(f"site blocks automated reading: {block_reason}")
        why = await self._recently_failed(url)
        if why:
            raise FetchError(f"failed recently: {why}")
        if await self._host_waiting(host):
            raise FetchError("site asked us to slow down; waiting")
        try:
            res = await self._fetch(url, accept)
        except FetchError as e:
            await self._mark_failed(url, str(e))
            if e.retry_after is not None:  # 429/503: back off the whole site
                await self._wait_host(host, e.retry_after)
            elif self.site_block_threshold > 0 and site and _is_site_block_reason(str(e)):
                await self._record_site_fail(site, str(e))
            raise
        if site:
            await self._clear_site_fail(site)
        return res

    async def _fetch(self, url: str, accept: tuple[str, ...] = ()) -> FetchResult:
        deadline = time.monotonic() + self.timeout
        for _ in range(self.max_redirects + 1):
            url = _iri_to_uri(url)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https"):
                raise FetchError(f"unsupported scheme {parts.scheme!r}")
            if not parts.hostname:
                raise FetchError("no host in URL")
            if parts.path.lower().endswith(_SKIP_EXT):
                raise FetchError("not a text document")
            if not await self.robots.allowed(url):
                raise FetchError("disallowed by robots.txt")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FetchError("timeout")
            try:
                async with self.client.stream(
                    "GET",
                    url,
                    timeout=httpx.Timeout(remaining, connect=min(remaining, 1.5)),
                    follow_redirects=False,
                    headers={"Accept": "text/html,application/xhtml+xml,text/plain;q=0.8"},
                ) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise FetchError("redirect without location")
                        url = urljoin(url, location)
                        continue
                    if resp.status_code in (429, 503):
                        raise FetchError(
                            f"HTTP {resp.status_code}",
                            retry_after=_retry_after(resp.headers.get("retry-after")),
                        )
                    if resp.status_code >= 400:
                        raise FetchError(f"HTTP {resp.status_code}")
                    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if ctype not in _HTML_TYPES + _TEXT_TYPES + accept:
                        raise FetchError(f"unsupported content type {ctype or 'unknown'!r}")
                    declared = int(resp.headers.get("content-length") or 0)
                    if declared > self.max_bytes:
                        raise FetchError("page too large")
                    chunks, size = [], 0
                    async for part in resp.aiter_bytes():
                        size += len(part)
                        if size > self.max_bytes:
                            raise FetchError("page too large")
                        chunks.append(part)
                    body = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                    if _is_bot_challenge(body, size):
                        raise FetchError("bot challenge")
                    return FetchResult(url, body, ctype, _http_date(resp.headers))
            except httpx.TimeoutException as e:
                raise FetchError("timeout") from e
            except httpx.HTTPError as e:
                raise FetchError(f"{type(e).__name__}") from e
            except (UnicodeError, ValueError) as e:
                raise FetchError("bad url") from e
        raise FetchError("too many redirects")

    async def _host_waiting(self, host: str) -> bool:
        if self.redis is None or not host:
            return False
        try:
            return bool(await self.redis.exists(_HOST_WAIT + host))
        except RedisError:
            return False

    async def _wait_host(self, host: str, seconds: int) -> None:
        if self.redis is None or not host:
            return
        try:
            await self.redis.set(_HOST_WAIT + host, "1", ex=seconds)
        except RedisError:
            pass

    async def _recently_failed(self, url: str) -> str | None:
        if self.redis is None:
            return None
        try:
            val = await self.redis.get(self._fail_key(url))
        except RedisError:
            return None
        if not val:
            return None
        return val.decode() if isinstance(val, bytes) else str(val)

    async def _mark_failed(self, url: str, reason: str) -> None:
        if self.redis is None:
            return
        ttl = _DEAD_TTL if reason in ("HTTP 404", "HTTP 410") else _FAIL_TTL
        try:
            await self.redis.set(self._fail_key(url), reason, ex=ttl)
        except RedisError:
            pass

    async def _site_blocked(self, site: str) -> str | None:
        if self.redis is None or not site:
            return None
        try:
            val = await self.redis.get(_SITE_BLOCK + site)
        except RedisError:
            return None
        if not val:
            return None
        return val.decode() if isinstance(val, bytes) else str(val)

    async def _record_site_fail(self, site: str, reason: str) -> None:
        if self.redis is None or not site:
            return
        key = _SITE_FAIL + site
        try:
            n = await self.redis.incr(key)
            if n == 1:
                await self.redis.expire(key, self.site_fail_window_s)
            if n >= self.site_block_threshold:
                await self.redis.set(_SITE_BLOCK + site, reason, ex=self.site_block_ttl_s)
        except RedisError:
            pass

    async def _clear_site_fail(self, site: str) -> None:
        if self.redis is None or not site:
            return
        try:
            await self.redis.delete(_SITE_FAIL + site)
        except RedisError:
            pass

    async def blocked_sites(self, limit: int = 50) -> list[dict]:
        if self.redis is None:
            return []
        out: list[dict] = []
        try:
            async for raw_key in self.redis.scan_iter(match=f"{_SITE_BLOCK}*"):
                key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
                site = key.removeprefix(_SITE_BLOCK)
                val = await self.redis.get(raw_key)
                ttl = await self.redis.ttl(raw_key)
                reason = val.decode() if isinstance(val, bytes) else str(val or "")
                out.append({"site": site, "reason": reason, "retry_in_s": max(0, int(ttl))})
        except RedisError:
            return []
        out.sort(key=lambda d: d["site"])
        return out[:limit]


def _iri_to_uri(url: str) -> str:
    """Percent-encode non-ASCII characters (and IDNA-encode the host) so the
    request line is plain ASCII. Already-encoded parts (%XX) are kept."""
    p = urlsplit(url)
    host = p.hostname or ""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass  # leave as is; the request will fail as "bad url" below
    netloc = host + (f":{p.port}" if p.port else "")
    if p.username:
        netloc = p.username + (f":{p.password}" if p.password else "") + "@" + netloc
    path = quote(p.path, safe="/%:@!$&'()*+,;=~-._")
    query = quote(p.query, safe="=&%:@!$'()*+,;/?~-._")
    frag = quote(p.fragment, safe="%:@!$&'()*+,;=/?~-._")
    return urlunsplit((p.scheme, netloc, path, query, frag))


def _http_date(headers: httpx.Headers):
    value = headers.get("last-modified")
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

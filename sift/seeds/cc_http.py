"""HTTP plumbing for Common Crawl imports: polite pacing and block handling.

Common Crawl serves everything through one CloudFront distribution
(data.commoncrawl.org) and rate-limits by IP: past some request rate it answers
every request with ``403 "Request blocked"`` for a while. We tripped it on
2026-12-17 after ~4,000 page fetches; it lifted ~40 minutes later. So every
request goes through one ``Pacer`` per import:

- a token bucket caps requests per second for the whole import (not "N in
  flight", which says nothing about rate);
- 429/503 and a block page halve the rate and pause *all* requests (growing
  pauses, capped), then the rate creeps back up after a run of successes;
- after ``max_block_s`` of continuous blocking, ``CommonCrawlBlocked`` is
  raised so the import stops cleanly and can be resumed later.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from collections import Counter

import httpx

from sift.seeds import commoncrawl
from sift.seeds.commoncrawl import CommonCrawlBlocked, CommonCrawlError

log = logging.getLogger(__name__)

HTTPS_RATE = 4.0  # requests/s to data.commoncrawl.org (adaptive, see Pacer)
MIN_RATE = 0.5
BURST = 4
THROTTLE_PAUSE_S = (5.0, 60.0)  # first and max pause after 429/503
BLOCK_PAUSE_S = (60.0, 600.0)  # first and max pause after a CloudFront block
MAX_BLOCK_S = 20 * 60  # stop after 20 minutes of continuous blocking
RECOVER_EVERY = 50  # successes before the rate goes back up a step


class Pacer:
    """Shared request pacing for one import. ``acquire()`` before every request;
    ``ok()`` after a success; ``slow_down()`` after a throttle or block."""

    def __init__(
        self,
        rate: float,
        *,
        burst: int = BURST,
        max_block_s: float = MAX_BLOCK_S,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ):
        if rate <= 0:
            raise ValueError(f"rate must be > 0 requests/s, got {rate}")
        if burst < 1:
            raise ValueError(f"burst must be >= 1, got {burst}")
        if max_block_s < 0:
            raise ValueError(f"max_block_s must be >= 0, got {max_block_s}")
        self.target = rate  # what we aim for; `rate` drops after trouble
        self.rate = rate
        self.burst = burst
        self.max_block_s = max_block_s
        self._clock = clock
        self._sleep = sleep
        self.tokens = float(burst)
        self.last = clock()
        self.pause_until = 0.0
        self.penalty_s = 0.0
        # Start of the current run of trouble: a block OR throttling (429/503).
        # Both count towards max_block_s, so a server that throttles forever
        # stops the import instead of hanging it.
        self.blocked_since: float | None = None
        self._saw_block = False  # was any of this run a real block page?
        self._streak = 0
        self._lock = asyncio.Lock()
        self.stats: Counter[str] = Counter()

    async def acquire(self) -> None:
        async with self._lock:  # one waiter at a time: the pause applies to everyone
            while True:
                now = self._clock()
                if self.blocked_since is not None and now - self.blocked_since >= self.max_block_s:
                    seconds = now - self.blocked_since
                    if seconds < 60:  # only with a very short --cc-max-wait
                        amount, unit = round(seconds), "seconds"
                    else:
                        amount = round(seconds / 60)
                        unit = "minute" if amount == 1 else "minutes"
                    what = (
                        'blocking this machine (HTTP 403 "Request blocked")'
                        if self._saw_block
                        else "throttling us (HTTP 429/503)"
                    )
                    raise CommonCrawlBlocked(f"Common Crawl has been {what} for {amount} {unit}")
                if now < self.pause_until:
                    await self._sleep(self.pause_until - now)
                    continue
                self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await self._sleep((1 - self.tokens) / self.rate)

    def ok(self) -> None:
        self.stats["ok"] += 1
        if self.blocked_since is not None or self.penalty_s:
            log.warning("common crawl: requests are succeeding again")
        self.blocked_since = None
        self._saw_block = False
        self.penalty_s = 0.0
        self._streak += 1
        if self.rate < self.target and self._streak >= RECOVER_EVERY:
            self.rate = min(self.target, self.rate * 1.25)
            self._streak = 0

    def slow_down(self, kind: str, retry_after: float = 0.0) -> None:
        """``kind``: "throttled" (429/503) or "blocked" (CloudFront block page)."""
        now = self._clock()
        self.stats[kind] += 1
        self._streak = 0
        if self.blocked_since is None:
            self.blocked_since = now
        if kind == "blocked":
            self._saw_block = True
        if now < self.pause_until:
            return  # already pausing for this wave; don't escalate per request
        self.rate = max(MIN_RATE, self.rate / 2)
        first, cap = BLOCK_PAUSE_S if kind == "blocked" else THROTTLE_PAUSE_S
        self.penalty_s = min(cap, max(first, self.penalty_s * 2, retry_after))
        self.pause_until = now + self.penalty_s
        log.warning(
            "common crawl %s: pausing %.0f s, then at most %.1f requests/s",
            kind,
            self.penalty_s,
            self.rate,
        )


class PacedClient(httpx.AsyncClient):
    """An httpx client carrying its import's Pacer as ``client.pacer``; the
    request helpers in commoncrawl.py use it when present."""

    def __init__(self, *args, pacer: Pacer, **kwargs):
        super().__init__(*args, **kwargs)
        self.pacer = pacer


# ----------------------------------------------------------------------- S3

S3_URL = "https://commoncrawl.s3.amazonaws.com/"
S3_REGION = "us-east-1"
S3_RATE = 50.0  # requests/s: S3 takes thousands per second per prefix
_S3_CRAWL = re.compile(r"<Prefix>cc-index/collections/(CC-MAIN-\d{4}-\d{2})/</Prefix>")
_S3_NEXT = re.compile(r"<NextContinuationToken>([^<]+)</NextContinuationToken>")
_S3_MAX_PAGES = 20  # 20,000 prefixes: far beyond the ~110 crawls that exist


class S3SigV4(httpx.Auth):
    """Signs every request for S3 with AWS Signature V4 (via botocore).
    Credentials come from the usual places: AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY,
    ~/.aws/credentials, or an EC2 instance role."""

    def __init__(self, credentials=None, region: str = S3_REGION):
        try:
            from botocore.session import get_session
        except ImportError as e:
            raise CommonCrawlError(
                "S3 mode needs botocore: pip install 'sift[s3]' (or use --cc-source https)"
            ) from e
        self.credentials = credentials or get_session().get_credentials()
        if self.credentials is None:
            raise CommonCrawlError(
                "S3 mode needs AWS credentials (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, "
                "~/.aws/credentials, or an instance role); or use --cc-source https"
            )
        self.region = region

    def auth_flow(self, request: httpx.Request):
        from botocore.auth import S3SigV4Auth
        from botocore.awsrequest import AWSRequest

        aws = AWSRequest(
            method=request.method,
            url=str(request.url),
            headers={k: v for k, v in request.headers.items() if k.lower() == "range"},
        )
        S3SigV4Auth(self.credentials.get_frozen_credentials(), "s3", self.region).add_auth(aws)
        for key, value in aws.headers.items():
            request.headers[key] = value
        yield request


async def s3_list_crawls(client: httpx.AsyncClient, n: int) -> list[str]:
    """The newest ``n`` crawl IDs, from a (signed) S3 listing of the index folder.
    Follows continuation tokens: S3 returns at most 1,000 entries per page, in
    name order, so stopping at page one would drop the newest crawls."""
    pacer = getattr(client, "pacer", None)
    found: set[str] = set()
    token: str | None = None
    for _ in range(_S3_MAX_PAGES):
        params = {"list-type": "2", "prefix": "cc-index/collections/", "delimiter": "/"}
        if token:
            params["continuation-token"] = token
        if pacer is not None:
            await pacer.acquire()
        resp = await client.get(S3_URL, params=params)
        if resp.status_code == 403:
            raise CommonCrawlError(
                "S3 refused the listing (HTTP 403): check the AWS credentials, "
                "or use --cc-source https"
            )
        if resp.status_code != 200:
            raise CommonCrawlError(f"S3 listing failed: HTTP {resp.status_code}")
        found.update(_S3_CRAWL.findall(resp.text))
        more = _S3_NEXT.search(resp.text)
        if "<IsTruncated>true</IsTruncated>" not in resp.text or not more:
            break
        token = html.unescape(more.group(1))
    crawls = sorted(found, reverse=True)
    if not crawls:
        raise CommonCrawlError("the S3 listing had no crawls")
    return crawls[:n]


async def discover_crawls(client: httpx.AsyncClient, n: int, *, data_url: str) -> list[str]:
    """Newest ``n`` crawls: an S3 listing in S3 mode, HEAD probing otherwise."""
    if data_url == S3_URL:
        return await s3_list_crawls(client, n)
    return await commoncrawl.recent_crawls(client, n, data_url=data_url)


def make_cc_client(
    *,
    user_agent: str,
    source: str = "https",
    rate: float | None = None,
    concurrency: int = 6,
    max_block_s: float = MAX_BLOCK_S,
    credentials=None,
) -> tuple[PacedClient, str]:
    """(client, data_url) for one import. ``source``: "https" (data.commoncrawl.org,
    works anywhere, 4 req/s by default) or "s3" (signed requests to the bucket,
    for AWS us-east-1 machines, 50 req/s by default)."""
    if source == "https":
        data_url, auth, default_rate = commoncrawl.DATA_URL, None, HTTPS_RATE
    elif source == "s3":
        data_url, auth, default_rate = S3_URL, S3SigV4(credentials), S3_RATE
    else:
        raise ValueError(f"unknown Common Crawl source {source!r}")
    client = PacedClient(
        pacer=Pacer(rate if rate is not None else default_rate, max_block_s=max_block_s),
        auth=auth,
        headers={"User-Agent": user_agent},
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=httpx.Limits(max_connections=concurrency + 2),
    )
    return client, data_url

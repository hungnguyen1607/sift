"""Pacer: rate limiting, throttle/block pauses, recovery, and giving up."""

import pytest

from sift.seeds import cc_http
from sift.seeds.cc_http import Pacer
from sift.seeds.commoncrawl import CommonCrawlBlocked, is_block_page

BLOCK_HTML = (
    "<HTML><HEAD><TITLE>ERROR: The request could not be satisfied</TITLE></HEAD><BODY>"
    "<H1>403 ERROR</H1>Request blocked. We can't connect to the server for this app "
    "or website at this time. There might be too much traffic.</BODY></HTML>"
)
S3_MISSING_XML = (
    "<?xml version='1.0'?><Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
)


class FakeTime:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _pacer(t, rate=2.0, **kw):
    return Pacer(rate, clock=t.clock, sleep=t.sleep, **kw)


def test_is_block_page():
    assert is_block_page(BLOCK_HTML)
    assert is_block_page(BLOCK_HTML.encode())
    assert not is_block_page(S3_MISSING_XML)
    assert not is_block_page(b"")


async def test_burst_then_steady_rate():
    t = FakeTime()
    p = _pacer(t, rate=2.0, burst=4)
    for _ in range(4):
        await p.acquire()
    assert t.slept == []  # the burst is free
    for _ in range(4):
        await p.acquire()
    assert sum(t.slept) == pytest.approx(2.0)  # then 2 per second: 4 more take 2 s


async def test_throttle_halves_rate_and_pauses():
    t = FakeTime()
    p = _pacer(t, rate=4.0, burst=1)
    p.slow_down("throttled")
    assert p.rate == 2.0
    await p.acquire()
    assert t.slept and t.slept[0] == pytest.approx(cc_http.THROTTLE_PAUSE_S[0])


async def test_block_pause_escalates_once_per_wave():
    t = FakeTime()
    p = _pacer(t, rate=4.0)
    p.slow_down("blocked")
    p.slow_down("blocked")  # same wave (already paused): no extra escalation
    assert p.penalty_s == cc_http.BLOCK_PAUSE_S[0]
    assert p.stats["blocked"] == 2
    await p.acquire()  # waits the pause out
    p.slow_down("blocked")  # a new wave after the pause: doubles
    assert p.penalty_s == 2 * cc_http.BLOCK_PAUSE_S[0]


async def test_long_block_raises():
    t = FakeTime()
    p = _pacer(t, rate=4.0, max_block_s=100)
    p.slow_down("blocked")  # pause 60 s
    await p.acquire()  # 60 s blocked so far: still allowed
    p.slow_down("blocked")  # pause 120 s
    with pytest.raises(CommonCrawlBlocked, match="blocking this machine"):
        await p.acquire()  # after 180 s of blocking: give up


async def test_ok_resets_and_rate_recovers():
    t = FakeTime()
    p = _pacer(t, rate=4.0)
    p.slow_down("blocked")
    assert p.blocked_since is not None and p.rate == 2.0
    p.ok()
    assert p.blocked_since is None and p.penalty_s == 0
    for _ in range(cc_http.RECOVER_EVERY):
        p.ok()
    assert p.rate == pytest.approx(2.5)  # one step back up (x1.25)


async def test_rate_never_drops_below_minimum():
    t = FakeTime()
    p = _pacer(t, rate=1.0)
    for _ in range(10):
        t.now = p.pause_until + 1  # each call is a new wave
        p.slow_down("throttled")
    assert p.rate == cc_http.MIN_RATE


async def test_block_message_says_minute_or_minutes():
    t = FakeTime()
    p = _pacer(t, rate=4.0, max_block_s=60)
    p.slow_down("blocked")  # pause 60 s
    with pytest.raises(CommonCrawlBlocked, match="for 1 minute$"):
        await p.acquire()  # exactly 1 minute of blocking
    t2 = FakeTime()
    p2 = _pacer(t2, rate=4.0, max_block_s=100)
    p2.slow_down("blocked")
    await p2.acquire()
    p2.slow_down("blocked")
    with pytest.raises(CommonCrawlBlocked, match="for 3 minutes$"):
        await p2.acquire()  # 60 s + 120 s


async def test_short_wait_reports_seconds_not_zero_minutes():
    t = FakeTime()
    p = _pacer(t, rate=4.0, max_block_s=3)
    p.slow_down("throttled")  # 5 s pause, longer than the 3 s limit
    with pytest.raises(CommonCrawlBlocked, match=r"throttling us \(HTTP 429/503\) for 5 seconds$"):
        await p.acquire()

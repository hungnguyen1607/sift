"""Cooldowns for the engines behind SearXNG.

Every SearXNG response lists its ``unresponsive_engines`` with a reason. An
engine that answered "too many requests" or showed a CAPTCHA keeps failing
for minutes, and each new request to it only extends the block (DuckDuckGo
CAPTCHAs never lift while requests keep coming). So Sift remembers those
engines and asks SearXNG to skip them (its per-request ``disabled_engines``
preference) until the cooldown ends. Repeat offenders cool down longer, up to
``max_cooldown_s``. Timeouts and parsing errors are per-query noise, not
blocks, and are ignored.

The state is per process, which matches the API's single uvicorn process.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

# Reasons (lowercased substrings) that mean "hard-blocked from this machine".
_PERMANENT_BLOCK_REASONS = ("captcha", "access denied", "forbidden")
_RATE_LIMIT_REASONS = ("too many requests",)
_HARD_BLOCK_REASONS = _RATE_LIMIT_REASONS + _PERMANENT_BLOCK_REASONS
SOFT_SUSPEND_S = 60  # fixed short cooldown for SearXNG soft suspensions (timeout, HTTP error, etc.)

QUALITY_WINDOW = 40  # results remembered per engine
QUALITY_MIN_RESULTS = 20  # no verdict until an engine has this many results
QUALITY_BAD_SHARE = 0.6  # at or above this share of useless results, an engine is failing
QUALITY_PEER_OK_SHARE = 0.3  # a peer counts as "answering well" at or below this share
QUALITY_PEER_MIN_RESULTS = 10  # minimum results for a peer to count
QUALITY_MIN_HEALTHY_PEERS = 2  # minimum healthy peers required before quality-cooling an engine
SILENT_QUERIES = 15  # consecutive empty searches while peers answer before flagging
CHRONIC_STRIKES = 3  # block strikes within CHRONIC_WINDOW_S before an engine is marked chronic
CHRONIC_WINDOW_S = 3600  # window in seconds for counting recent block strikes
PROTECTED_RECENT_S = 1800  # a protected engine that never answered (or >30m ago) is no backup
# Enabled engines that only answer specific query types; silence from them is normal.
SPECIAL_PURPOSE_ENGINES = frozenset(
    {
        "currency",
        "lingva",
        "dictzone",
        "mymemory translated",
        "wikidata",
        "wolframalpha",
        "duckduckgo definitions",
        "openmeteo",
    }
)

_QUALITY_LABELS = {
    "broken": "broken links",
    "dictionary": "dictionary pages",
    "unrelated": "unrelated results",
}
_TIE_PRIORITY = {"broken": 3, "unrelated": 2, "dictionary": 1}


@dataclass(slots=True)
class _State:
    until: float = 0.0
    strikes: int = 0
    reason: str = ""
    last_seen: float = 0.0
    window: deque[str] = field(default_factory=lambda: deque(maxlen=QUALITY_WINDOW))
    site_window: deque[str] = field(default_factory=lambda: deque(maxlen=QUALITY_WINDOW))
    site_until: float = 0.0
    site_reason: str = ""
    silent_streak: int = 0
    last_answered: float | None = None
    quality_skipped_last_resort: int = 0
    block_times: deque[float] = field(default_factory=lambda: deque(maxlen=10))


class EngineHealth:
    def __init__(
        self,
        cooldown_s: float = 180.0,
        max_cooldown_s: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
        *,
        protected: Iterable[str] = (),
        quality_cooldown_s: float = 120.0,
        quality_max_cooldown_s: float = 600.0,
    ):
        self.cooldown_s = cooldown_s
        self.max_cooldown_s = max_cooldown_s
        self.clock = clock
        self.protected = frozenset(protected)
        self.quality_cooldown_s = quality_cooldown_s
        self.quality_max_cooldown_s = quality_max_cooldown_s
        self._engines: dict[str, _State] = {}

    @staticmethod
    def is_hard_block(reason: str) -> bool:
        r = reason.lower()
        return any(b in r for b in _HARD_BLOCK_REASONS)

    @staticmethod
    def is_permanent_block(reason: str) -> bool:
        r = reason.lower()
        return any(b in r for b in _PERMANENT_BLOCK_REASONS)

    @staticmethod
    def is_soft_suspension(reason: str) -> bool:
        r = reason.lower().strip()
        return r.startswith("suspended:") and not EngineHealth.is_hard_block(reason)

    @staticmethod
    def is_block(reason: str) -> bool:
        return (
            EngineHealth.is_hard_block(reason)
            or EngineHealth.is_soft_suspension(reason)
            or "suspended" in reason.lower()
        )

    def _strike(
        self,
        name: str,
        reason: str,
        now: float,
        *,
        base: float | None = None,
        cap: float | None = None,
        count_block: bool = False,
    ) -> None:
        st = self._engines.setdefault(name, _State())
        if st.until > now:
            return  # already cooling (SearXNG still lists it as suspended)
        b = self.cooldown_s if base is None else base
        c = self.max_cooldown_s if cap is None else cap
        if base is not None and cap is not None and base == cap and not count_block:
            # Soft suspension: fixed short cooldown without raising hard-block strikes.
            span = base
        else:
            # Blocked again soon after the last cooldown ended: the block didn't lift.
            again = st.strikes > 0 and now - st.until < b
            st.strikes = st.strikes + 1 if again else 1
            span = min(b * 2 ** (st.strikes - 1), c)
        st.until = now + span
        st.reason = reason
        st.last_seen = now
        if count_block:
            st.block_times.append(now)

    def report(self, unresponsive: Iterable) -> None:
        """Record a response's ``unresponsive_engines`` ([name, reason] pairs)."""
        now = self.clock()
        for item in unresponsive or ():
            try:
                name, reason = str(item[0]), str(item[1])
            except (IndexError, TypeError):
                continue
            if self.is_hard_block(reason):
                self._strike(name, reason, now, count_block=True)
            elif self.is_soft_suspension(reason):
                self._strike(
                    name,
                    reason,
                    now,
                    base=SOFT_SUSPEND_S,
                    cap=SOFT_SUSPEND_S,
                    count_block=False,
                )

    def _healthy_peers(self, exclude: str, now: float, pool: set[str] | None = None) -> int:
        healthy = 0
        for peer, pst in self._engines.items():
            if peer == exclude or pst.until > now:
                continue
            if pool is not None and peer not in pool:
                continue
            n = len(pst.window)
            if n < QUALITY_PEER_MIN_RESULTS:
                continue
            bad = sum(1 for x in pst.window if x != "ok")
            if bad / n <= QUALITY_PEER_OK_SHARE:
                healthy += 1
        return healthy

    def _is_available(self, name: str, now: float, *, for_site: bool = False) -> bool:
        st = self._engines.get(name)
        if st is None:
            return True
        if st.until > now:
            return False
        if for_site and st.site_until > now:
            return False
        return True

    def _is_backup(self, name: str, now: float, for_site: bool) -> bool:
        st = self._engines.get(name)
        if st is None or st.last_answered is None or now - st.last_answered > PROTECTED_RECENT_S:
            return False
        return self._is_available(name, now, for_site=for_site)

    def _is_last_protected(self, name: str, now: float, *, for_site: bool = False) -> bool:
        if name not in self.protected:
            return False
        return not any(p != name and self._is_backup(p, now, for_site) for p in self.protected)

    def report_quality(
        self,
        per_engine: dict[str, list[str]],
        kind: str = "general",
        peers: Iterable[str] | None = None,
    ) -> None:
        """Record per-result quality labels for each engine in one response."""
        now = self.clock()
        peer_pool = set(peers) if peers is not None else None
        updated: list[str] = []
        for name, labels in per_engine.items():
            if not labels:
                continue
            st = self._engines.setdefault(name, _State())
            if st.until > now or (kind == "site" and st.site_until > now):
                continue
            target = st.site_window if kind == "site" else st.window
            target.extend(labels)
            st.silent_streak = 0
            st.last_answered = now
            updated.append(name)

        if kind == "site":
            for name in updated:
                st = self._engines[name]
                n = len(st.site_window)
                if n < QUALITY_MIN_RESULTS:
                    continue
                offsite = sum(1 for x in st.site_window if x == "offsite")
                if offsite / n < QUALITY_BAD_SHARE:
                    continue
                if self._is_last_protected(name, now, for_site=True):
                    st.quality_skipped_last_resort += 1
                    continue
                pct = round(offsite * 100 / n)
                st.site_until = now + self.quality_cooldown_s
                st.site_reason = f"quality: {pct}% off-site results for site: searches"
                st.site_window.clear()
            return

        for name in updated:
            st = self._engines[name]
            n = len(st.window)
            if n < QUALITY_MIN_RESULTS:
                continue
            counts = Counter(st.window)
            bad = n - counts["ok"]
            if (
                bad / n < QUALITY_BAD_SHARE
                or self._healthy_peers(name, now, peer_pool) < QUALITY_MIN_HEALTHY_PEERS
            ):
                continue
            if self._is_last_protected(name, now, for_site=False):
                st.quality_skipped_last_resort += 1
                continue
            dom = max(
                ("broken", "unrelated", "dictionary"),
                key=lambda k: (counts[k], _TIE_PRIORITY[k]),
            )
            pct = round(counts[dom] * 100 / n)
            self._strike(
                name,
                f"quality: {pct}% {_QUALITY_LABELS[dom]}",
                now,
                base=self.quality_cooldown_s,
                cap=self.quality_max_cooldown_s,
            )
            st.window.clear()
            st.silent_streak = 0

    def report_silent(
        self,
        expected: Iterable[str],
        answered: Iterable[str],
        unresponsive: Iterable[str] = (),
    ) -> None:
        """Track engines that returned no results while at least 2 peers answered."""
        answered_set = set(answered)
        if len(answered_set) < 2:
            return
        now = self.clock()
        unresp_set = set(unresponsive)
        for name in set(expected) - answered_set:
            if name in unresp_set or name in SPECIAL_PURPOSE_ENGINES:
                continue
            st = self._engines.get(name)
            if st is None or st.until > now:
                continue
            if st.last_answered is None or now - st.last_answered > 24 * 3600:
                continue
            st.silent_streak += 1
            if st.silent_streak >= SILENT_QUERIES:
                if self._is_last_protected(name, now, for_site=False):
                    st.quality_skipped_last_resort += 1
                    continue
                self._strike(
                    name,
                    f"quality: no results in {SILENT_QUERIES} searches while others answered",
                    now,
                    base=self.quality_cooldown_s,
                    cap=self.quality_max_cooldown_s,
                )
                st.silent_streak = 0
                st.window.clear()

    def quality(self, name: str, kind: str = "general") -> dict:
        st = self._engines.get(name)
        if st is None:
            base = {
                "window": 0,
                "ok": 0,
                "broken": 0,
                "dictionary": 0,
                "unrelated": 0,
                "bad_share": None,
                "silent_streak": 0,
                "quality_skipped_last_resort": 0,
            }
            if kind == "site":
                base["offsite"] = 0
            return base
        win = st.site_window if kind == "site" else st.window
        counts = Counter(win)
        n = len(win)
        bad = n - counts["ok"]
        out = {
            "window": n,
            "ok": counts["ok"],
            "broken": counts["broken"],
            "dictionary": counts["dictionary"],
            "unrelated": counts["unrelated"],
            "bad_share": round(bad / n, 2) if n else None,
            "silent_streak": st.silent_streak,
            "quality_skipped_last_resort": st.quality_skipped_last_resort,
        }
        if kind == "site":
            out["offsite"] = counts["offsite"]
        return out

    def site_unfit(self) -> list[str]:
        now = self.clock()
        return sorted(n for n, st in self._engines.items() if st.site_until > now)

    def degraded(self) -> list[str]:
        now = self.clock()
        return sorted(
            n
            for n, st in self._engines.items()
            if st.until > now and st.reason.startswith("quality:")
        )

    def cooling(self) -> list[str]:
        now = self.clock()
        return sorted(n for n, st in self._engines.items() if st.until > now)

    @staticmethod
    def _block_strikes_1h(st: _State, now: float) -> int:
        return sum(1 for t in st.block_times if now - t <= CHRONIC_WINDOW_S)

    def _chronic_reason(self, st: _State, now: float) -> str | None:
        if st.until <= now or not self.is_hard_block(st.reason):
            return None
        if self.is_permanent_block(st.reason):
            return "permanent block"
        if self._block_strikes_1h(st, now) >= CHRONIC_STRIKES:
            return "repeated blocks"
        return None

    def _is_chronic(self, st: _State, now: float) -> bool:
        return self._chronic_reason(st, now) is not None

    def chronic(self) -> list[str]:
        now = self.clock()
        return sorted(n for n, st in self._engines.items() if self._is_chronic(st, now))

    def disabled_param(self, categories: str) -> str | None:
        """The ``disabled_engines`` value for a request in ``categories``
        (SearXNG keys engines as ``name__category``)."""
        names = self.cooling()
        if not names:
            return None
        cats = [c.strip() for c in categories.split(",") if c.strip()] or ["general"]
        return ",".join(f"{n}__{c}" for n in names for c in cats)

    def snapshot(self) -> dict[str, dict]:
        now = self.clock()
        return {
            n: {
                "cooling": st.until > now,
                "chronic": self._is_chronic(st, now),
                "chronic_reason": self._chronic_reason(st, now),
                "retry_in_s": max(0, round(st.until - now)),
                "strikes": st.strikes,
                "block_strikes_1h": self._block_strikes_1h(st, now),
                "reason": st.reason,
                "quality": self.quality(n),
                "site_quality": self.quality(n, "site"),
                "site_unfit": st.site_until > now,
                "site_retry_in_s": max(0, round(st.site_until - now)),
            }
            for n, st in sorted(self._engines.items())
        }

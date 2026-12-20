import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Iterable

import httpx

from . import relevance
from .base import Candidate, EnginesUnavailable, Provider, parse_ts, strip_html
from .degradation import note, note_unavailable
from .engine_health import SPECIAL_PURPOSE_ENGINES, EngineHealth

log = logging.getLogger(__name__)

# Sift's time_range values → SearXNG's.
_TIME_RANGE = {
    "d": "day",
    "day": "day",
    "w": "week",
    "week": "week",
    "m": "month",
    "month": "month",
    "y": "year",
    "year": "year",
}
# Result keys copied into Candidate.extra for the vertical parsers (videos carry
# `length`/`author`, news `metadata`/`pubdate`, map results `address`/`latitude`/…).
_EXTRA_KEYS = (
    "engine",
    "score",
    "category",
    "length",
    "author",
    "metadata",
    "pubdate",
    "thumbnail",
    "iframe_src",
    "address",
    "latitude",
    "longitude",
    "type",
    "data",
    "links",
    "views",
)


class SearXNGProvider(Provider):
    """Self-hosted SearXNG meta-search (federates Google, Bing, DuckDuckGo, …).

    Sift queries SearXNG's stable JSON API and turns its raw links into
    candidates that the pipeline then fetches, cleans and ranks. The HTML
    parsing lives in SearXNG, not Sift, so keeping the SearXNG container up to
    date is all the "engine changed" maintenance this needs. Self-hosted, so
    uncapped (Sift relies on SearXNG's own rate limiter).

    Besides general web search, ``search_category`` reaches SearXNG's vertical
    categories (videos, news, map, social media, science, it) and
    ``search_pages`` pages through results for listing searches.

    Engines that report a rate limit or CAPTCHA are skipped until their
    cooldown ends (``EngineHealth``), and requests are paced (at most
    ``max_in_flight`` at once, ``min_gap_s`` apart) so a burst of searches
    doesn't trip the engines' limits in the first place.
    """

    name = "searxng"
    category_timeout = 5.0
    # Categories whose engines are slow by nature (OSM/Photon geocoding) and
    # would come back empty under the normal engine cutoff.
    slow_categories = {"map": 3.0}
    _SNIPPET_MAX = 400  # chars of result content kept as the candidate snippet
    _GRACE_S = 1.0  # extra HTTP time for SearXNG to answer after its engine cutoff
    _MAX_REPORTED_DOWN = 4  # unresponsive engines named in an error message
    _JUDGED_CATEGORIES = frozenset({"general", "news", "it", "science"})
    _CONFIG_TTL = 3600.0
    _CONFIG_ERR_TTL = 300.0

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str,
        categories: str = "general",
        *,
        health: EngineHealth | None = None,
        max_in_flight: int = 4,
        min_gap_s: float = 0.15,
        engine_timeout: float | None = 2.0,
        category_engine_timeout: float | None = 1.5,
        protected_engines: Iterable[str] = (),
    ):
        self.client = client
        self.url = url.rstrip("/")
        self.categories = categories
        self.health = health or EngineHealth(protected=protected_engines)
        self.site_engines = frozenset(protected_engines)
        # SearXNG's `timeout_limit`: answer with whatever engines replied by
        # then, instead of waiting ~3 s for one slow engine (Vimeo, Wikidata).
        self.engine_timeout = engine_timeout
        self.category_engine_timeout = category_engine_timeout
        self.min_gap_s = min_gap_s
        self._slots = asyncio.Semaphore(max_in_flight)
        self._gap_lock = asyncio.Lock()
        self._last_start = 0.0
        self._now = time.monotonic
        self._config_cache: tuple[float, dict[str, set[str]]] | None = None

    async def _paced(self, coro_fn):
        async with self._slots:
            async with self._gap_lock:
                wait = self._last_start + self.min_gap_s - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last_start = time.monotonic()
            return await coro_fn()

    async def search(
        self, query: str, limit: int, time_range: str | None = None
    ) -> list[Candidate]:
        return await self.search_category(query, self.categories, limit, time_range=time_range)

    async def search_category(
        self,
        query: str,
        categories: str,
        limit: int,
        *,
        page: int = 1,
        time_range: str | None = None,
        http_timeout: float | None = None,
        engine_timeout: float | None = None,
        engines: str | None = None,
        site: bool | None = None,
        _retry: bool = False,
    ) -> list[Candidate]:
        params = {"q": query, "format": "json", "categories": categories}
        if page > 1:
            params["pageno"] = page
        if time_range and time_range in _TIME_RANGE:
            params["time_range"] = _TIME_RANGE[time_range]
        engine_cutoff_s = self._engine_cutoff(categories, engine_timeout)
        if engine_cutoff_s:
            params["timeout_limit"] = engine_cutoff_s
        targets = relevance.site_targets(query)
        is_site = bool(targets) if site is None else site
        if engines is not None:
            skip_site = set(self.health.cooling())
            if is_site:
                skip_site |= set(self.health.site_unfit())
            usable = [
                e for e in (s.strip() for s in engines.split(",")) if e and e not in skip_site
            ]
            if not usable:
                if is_site:
                    raise EnginesUnavailable(
                        "no site-capable engine available (all cooling or unfit)",
                        short="no site-capable engine available",
                    )
                raise EnginesUnavailable(
                    "no engine available for retry (all cooling)",
                    short="no engine available for retry",
                )
            params["engines"] = ",".join(usable)
        cooling_before = set(self.health.cooling())
        chronic = set(self.health.chronic())
        unavail: dict[str, str] = {}
        if cooling_before:
            snap = self.health.snapshot()
            for name in sorted(cooling_before):
                if name in chronic:
                    continue
                reason = (snap.get(name) or {}).get("reason") or "recent failures"
                unavail[name] = f"cooling down ({reason})"
        skip = self.health.disabled_param(categories)
        if skip:
            params["disabled_engines"] = skip
        # Vertical categories fan out to slower engines (video sites, news), so
        # they get longer than the shared client's provider timeout.
        timeout = http_timeout
        if timeout is None and categories != "general":
            timeout = self.category_timeout
        if engine_cutoff_s:  # leave SearXNG time to answer after its engines' cutoff
            timeout = max(timeout or 0.0, engine_cutoff_s + self._GRACE_S)
        kwargs = {"timeout": timeout} if timeout else {}
        data = await self._paced(
            lambda: self._get_json(self.client, f"{self.url}/search", params=params, **kwargs)
        )
        unresponsive = data.get("unresponsive_engines") or []
        self.health.report(unresponsive)
        for item in unresponsive:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                name, reason = str(item[0]), str(item[1])
                if name in chronic or name in unavail:
                    continue
                unavail[name] = reason
        note_unavailable(unavail)

        cats = [c.strip() for c in categories.split(",") if c.strip()] or ["general"]
        judge = not targets and all(c in self._JUDGED_CATEGORIES for c in cats)
        words = relevance.query_words(query) if judge else []
        definition = relevance.wants_definition(query)
        raw_results = data.get("results") or []
        per_engine: dict[str, list[str]] = defaultdict(list)
        labels: list[str] = []
        for r in raw_results:
            url = r.get("url") or ""
            if relevance.is_broken(url):
                label = "broken"
            elif relevance.is_dictionary(url) and not definition:
                label = "dictionary"
            elif targets:
                label = "ok" if any(relevance.on_site(url, t) for t in targets) else "offsite"
            elif judge and not relevance.is_related(
                words,
                strip_html(r.get("title")) or "",
                strip_html(r.get("content")) or "",
            ):
                label = "unrelated"
            else:
                label = "ok"
            labels.append(label)
            engs = r.get("engines")
            if isinstance(engs, list) and engs:
                for eng in engs:
                    if eng:
                        per_engine[eng].append(label)
            elif r.get("engine"):
                per_engine[r["engine"]].append(label)

        by_cat = await self._engines_by_category()
        peer_pool: set[str] = set()
        for c in cats:
            peer_pool.update(by_cat.get(c, ()))

        if targets or judge:
            self.health.report_quality(
                per_engine,
                kind="site" if targets else "general",
                peers=peer_pool or None,
            )
        if by_cat and not is_site:
            expected = set(peer_pool) - cooling_before
            if engines is not None:
                expected &= {e.strip() for e in engines.split(",") if e.strip()}
            unresp_names = [e[0] for e in unresponsive if e]
            self.health.report_silent(expected, per_engine.keys(), unresponsive=unresp_names)

        out: list[Candidate] = []
        for r, label in zip(raw_results, labels, strict=True):
            if label == "dictionary":
                continue
            c = self._to_candidate(r)
            if c is not None:
                out.append(c)
            if len(out) >= limit:
                break

        if not _retry and len(out) < max(3, limit // 5):
            timed_out = self._timed_out_engines(unresponsive, engines, site=is_site)
            if timed_out:
                retried = ", ".join(sorted(timed_out))
                note(f"retried timed-out engines: {retried}")
                log.info("retried timed-out engines: %s", retried)
                try:
                    extra = await self.search_category(
                        query,
                        categories,
                        limit,
                        page=page,
                        time_range=time_range,
                        http_timeout=None,
                        engine_timeout=min(2 * (engine_cutoff_s or 2.0), 4.0),
                        engines=",".join(sorted(timed_out)),
                        site=is_site,
                        _retry=True,
                    )
                    seen_urls = {c.url for c in out}
                    for c in extra:
                        if c.url not in seen_urls:
                            seen_urls.add(c.url)
                            out.append(c)
                            if len(out) >= limit:
                                break
                except Exception as e:
                    short = getattr(e, "short", None) or str(e)
                    note(f"retry failed: {short}")

        if not out and (unresponsive or skip):
            msg = await self._unavailable_message(data, categories)
            short = (
                msg.removeprefix("searxng: ")
                if msg.startswith("searxng: no results from ")
                else "no results (engines unavailable, see unavailable: note)"
            )
            raise EnginesUnavailable(msg, short=short)
        return out

    def _timed_out_engines(
        self, unresponsive: list, engines: str | None, *, site: bool = False
    ) -> set[str]:
        cooling_now = set(self.health.cooling())
        unfit_now = set(self.health.site_unfit()) if site else set()
        allowed = (
            {e.strip() for e in engines.split(",") if e.strip()} if engines is not None else None
        )
        out: set[str] = set()
        for item in unresponsive:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            name, reason = str(item[0]), str(item[1])
            if (
                "timeout" in reason.lower()
                and not EngineHealth.is_block(reason)
                and name not in cooling_now
                and name not in SPECIAL_PURPOSE_ENGINES
                and (allowed is None or name in allowed)
                and (not site or not self.site_engines or name in self.site_engines)
                and name not in unfit_now
            ):
                out.add(name)
        return out

    async def _engines_by_category(self) -> dict[str, set[str]]:
        now = self._now()
        if self._config_cache is not None and now < self._config_cache[0]:
            return self._config_cache[1]
        try:
            data = await self._get_json(self.client, f"{self.url}/config", timeout=3.0)
        except Exception:
            self._config_cache = (now + self._CONFIG_ERR_TTL, {})
            return {}
        by_cat: dict[str, set[str]] = defaultdict(set)
        for item in data.get("engines") or []:
            if item.get("enabled") and item.get("name"):
                for cat in item.get("categories") or []:
                    by_cat[cat].add(item["name"])
        result = dict(by_cat)
        self._config_cache = (now + self._CONFIG_TTL, result)
        return result

    def _engine_cutoff(self, categories: str, engine_timeout: float | None) -> float | None:
        """SearXNG's ``timeout_limit``: answer with whatever engines replied by
        then. A caller's ``engine_timeout`` wins (a secondary query that mustn't
        hold the rest up); else it's the per-category default, floored for slow
        categories (geocoders) that would otherwise come back empty."""
        if engine_timeout is not None:
            return engine_timeout
        cutoff = self.engine_timeout if categories == "general" else self.category_engine_timeout
        if cutoff and categories in self.slow_categories:
            cutoff = max(cutoff, self.slow_categories[categories])
        return cutoff

    def _to_candidate(self, r: dict) -> Candidate | None:
        url = r.get("url")
        if not url or relevance.is_broken(url):
            return None
        return Candidate(
            url=url,
            title=strip_html(r.get("title")) or url,
            snippet=strip_html(r.get("content"), max_len=self._SNIPPET_MAX),
            source=self.name,
            published=parse_ts(r.get("publishedDate")),
            extra={k: r[k] for k in _EXTRA_KEYS if r.get(k) not in (None, "", [])},
        )

    async def _unavailable_message(self, data: dict, categories: str = "general") -> str:
        unresponsive = (data.get("unresponsive_engines") or [])[: self._MAX_REPORTED_DOWN]
        down = [f"{e} ({why})" for e, why in unresponsive]
        by_cat = await self._engines_by_category()
        cats = [c.strip() for c in categories.split(",") if c.strip()] or ["general"]
        cat_engines: set[str] = set()
        for c in cats:
            cat_engines.update(by_cat.get(c, ()))
        if cat_engines:
            down += [
                f"{e} (cooling down)"
                for e in self.health.cooling()
                if e in cat_engines and e not in str(down)
            ]
            if not down:
                listed = ", ".join(sorted(cat_engines)[: self._MAX_REPORTED_DOWN])
                return f"searxng: no results from {categories} engines ({listed})"
        else:
            # `e not in str(down)`: a cheap substring check so an engine that is both
            # unresponsive now and already cooling down isn't listed twice.
            down += [f"{e} (cooling down)" for e in self.health.cooling() if e not in str(down)]
        return f"searxng: no results, engines unavailable: {', '.join(down)}"

    async def search_pages(
        self,
        query: str,
        categories: str,
        want: int,
        *,
        max_pages: int = 5,
        time_range: str | None = None,
        budget_s: float | None = None,
        keep=None,
        engines: str | None = None,
    ) -> list[Candidate]:
        """Page through results until ``want`` distinct URLs (that pass
        ``keep``, if given), an empty or all-repeat page, or ``max_pages``.
        Pages are fetched one at a time so SearXNG's limiter (and the engines
        behind it) aren't hammered."""
        seen: set[str] = set()
        out: list[Candidate] = []
        t0 = time.monotonic()
        for page in range(1, max_pages + 1):
            # Don't start a page that likely can't finish within the budget.
            if page > 1 and budget_s is not None and time.monotonic() - t0 > budget_s / 2:
                break
            try:
                batch = await self.search_category(
                    query,
                    categories,
                    100,
                    page=page,
                    time_range=time_range,
                    http_timeout=self.category_timeout,
                    engines=engines,
                )
            except Exception:
                if out:  # keep what earlier pages found
                    break
                raise
            new = [c for c in batch if c.url not in seen]
            for c in new:
                seen.add(c.url)
            out.extend(new)
            kept = sum(1 for c in out if keep(c.url)) if keep else len(out)
            if not new or kept >= want:
                break
        return out

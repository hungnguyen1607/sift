"""run_find: question in, strict cited table out.

parse -> rounds of: variants -> gather candidates (every source of the type,
paced through the existing providers/SearXNG) -> records -> read schema.org
from result pages -> normalize -> check -> merge -> trust -> strict output.

Depth sets how far it digs. quick/standard: one round. deep: up to 3 rounds.
exhaustive: rounds continue (more variants, deeper result pages, locations
harvested from results) until two rounds in a row add < 2 new entities.

The network is reached through one seam, an `io` object with `gather` (search
results for one variant) and `fetch` (one result page). LiveIO is the real
thing; replay.RecordIO saves what LiveIO returned and replay.ReplayIO serves
it back, so eval/find_score.py --replay scores code changes on frozen data."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urlsplit

from sift.pipeline.candidates import normalize_url, try_provider
from sift.pipeline.fetch import site_key
from sift.pipeline.find.check import RELAXABLE, check
from sift.pipeline.find.expand import variants
from sift.pipeline.find.merge import merge
from sift.pipeline.find.parse import FindQuery, parse_query
from sift.pipeline.find.records import from_candidate, from_jsonld, normalize_record
from sift.pipeline.find.trust import confidence, label
from sift.pipeline.find.types import TYPES, EntityType
from sift.pipeline.listing import _vertical_candidates
from sift.providers.ats import board_from_url
from sift.providers.degradation import note

log = logging.getLogger(__name__)

# depth -> (result pages per source, max rounds (None = until saturation),
#           seconds to read schema.org from pages per round, pages read concurrently)
DEPTH = {
    "quick": (1, 1, 3.0, 8),
    "standard": (2, 1, 8.0, 8),
    "deep": (4, 3, 20.0, 12),
    "exhaustive": (6, None, 45.0, 16),
}
SATURATION_NEW = 2  # a round adding fewer new entities than this counts as "nothing new"
VARIANT_CONCURRENCY = 2  # variants searched at once (engines behind SearXNG rate-limit)
PER_HOST_CONCURRENCY = 2
PER_HOST_PAGES = 6
SAFETY_ROUNDS = 25  # exhaustive still ends eventually


@dataclass
class FindOutcome:
    type: str
    interpreted_as: dict
    results: list[dict]
    stats: dict = field(default_factory=dict)


def _all_providers(engine) -> dict:
    out = {}
    for p in [
        *(engine.providers or []),
        *(engine.fallbacks or []),
        *(engine.vertical_providers or {}).values(),
    ]:
        out.setdefault(p.name, p)
    return out


async def _gather(
    engine, t: EntityType, variant: str, pages: int, want: int, stats: Counter
) -> list:
    """Candidates for one variant from every source of the type."""
    cfg = engine.settings
    errs: dict[str, str] = {}
    jobs: list[tuple[str, object]] = []
    for v in t.verticals:
        jobs.append(
            (
                f"vertical:{v.name}",
                _vertical_candidates(
                    engine,
                    variant,
                    v,
                    want,
                    None,
                    pages=pages,
                    budget_s=cfg.listing_budget,
                    errors=errs,
                    raw_query=variant,
                ),
            )
        )
    named = _all_providers(engine)
    for name in t.providers:
        p = named.get(name)
        if p is not None and await try_provider(engine.quota, p) is None:
            jobs.append((name, asyncio.wait_for(p.search(variant, want), cfg.listing_budget)))
    found = []
    results = await asyncio.gather(*(coro for _, coro in jobs), return_exceptions=True)
    for (name, _), r in zip(jobs, results, strict=True):
        if isinstance(r, BaseException):
            msg = str(r) or type(r).__name__
            stats["source_errors"] += 1
            stats[f"err:{name}"] = msg
            short = (getattr(r, "short", None) or msg).strip().rstrip(":").strip() or type(
                r
            ).__name__
            note(short if short.startswith(f"{name}:") else f"{name}: {short}")
            continue
        if isinstance(r, dict):
            for src, cands in r.items():
                stats[f"from:{src}"] += len(cands)
                found.extend(cands)
        else:
            stats[f"from:{name}"] += len(r)
            found.extend(r)
    for name, msg in errs.items():
        stats[f"err:{name}"] = msg
    return found


def _page_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


async def _read_pages(
    io,
    t: EntityType,
    urls: list[str],
    budget_s: float,
    concurrency: int,
    stats: Counter,
) -> list[dict]:
    """schema.org records from as many result pages as the budget allows. The
    fetcher applies robots.txt, size caps and per-host cooldowns."""
    if not io.can_fetch or not urls or not t.fetch_pages:
        return []
    if hasattr(io, "readable"):
        urls, skipped = await io.readable(urls)
        stats["pages_skipped"] += len(skipped)
        for reason in skipped.values():
            stats[f"skip:{reason}"] += 1
        if not urls:
            return []
    counts: Counter[str] = Counter()
    kept: list[str] = []
    for u in urls:
        h = site_key(urlsplit(u).hostname or "") or _page_host(u)
        if counts[h] < PER_HOST_PAGES:
            counts[h] += 1
            kept.append(u)
        else:
            stats["pages_capped_per_site"] += 1
    urls = kept

    sem = asyncio.Semaphore(concurrency)
    host_sems: dict[str, asyncio.Semaphore] = defaultdict(
        lambda: asyncio.Semaphore(PER_HOST_CONCURRENCY)
    )
    out: list[dict] = []

    async def one(url: str) -> None:
        h = site_key(urlsplit(url).hostname or "") or _page_host(url)
        async with sem, host_sems[h]:
            try:
                res = await io.fetch(url)
            except Exception:
                stats["pages_unreadable"] += 1
                return
            if res.is_html:
                recs = from_jsonld(t, res.body, res.url)
                stats["pages_with_markup"] += bool(recs)
                out.extend(recs)

    if hasattr(io, "planned"):
        io.planned(urls)  # recorder: pages the budget may cut off before they start
    tasks = [asyncio.create_task(one(u)) for u in urls]
    done, pending = await asyncio.wait(tasks, timeout=budget_s)
    for task in pending:
        task.cancel()
    stats["pages_read"] += len(done)
    return out


class LiveIO:
    """The real network: search results through the engine's sources, pages
    through its fetcher (robots.txt, size caps, per-host cooldowns)."""

    def __init__(self, engine):
        self.engine = engine

    @property
    def can_fetch(self) -> bool:
        return self.engine.fetcher is not None

    async def gather(
        self, t: EntityType, variant: str, pages: int, want: int, stats: Counter
    ) -> list:
        return await _gather(self.engine, t, variant, pages, want, stats)

    async def readable(self, urls: list[str]) -> tuple[list[str], dict[str, str]]:
        fetcher = self.engine.fetcher
        if fetcher is None or not urls or not hasattr(fetcher, "skip_reason"):
            return list(urls), {}
        reasons = await asyncio.gather(*(fetcher.skip_reason(u) for u in urls))
        kept: list[str] = []
        skipped: dict[str, str] = {}
        for u, reason in zip(urls, reasons, strict=True):
            if reason is None:
                kept.append(u)
            else:
                skipped[u] = reason
        return kept, skipped

    async def ats(self, company: str, company_from: str | None = None) -> tuple[list, dict]:
        client = getattr(self.engine, "ats_client", None)
        boards_reg = getattr(self.engine, "ats_boards", None)
        if client is None or boards_reg is None:
            return [], {}
        from sift.providers.ats import discover_boards, drop_mirror_boards, to_candidate

        s = self.engine.settings
        limit = int(getattr(s, "ats_max_boards_per_query", 3))
        boards = await boards_reg.for_company(company, limit)
        results = await asyncio.gather(
            *(client.fetch_board(b, company_hint=stored or company) for b, stored in boards)
        )
        got, errors, dead = [], [], []
        for (board, _stored), r in zip(boards, results, strict=True):
            if r.missing:
                await boards_reg.mark_missing(board)
                dead.append(f"{board.kind}:{board.slug}")
            elif r.error:
                errors.append(r.error)
            else:
                await boards_reg.mark_fetched(board, len(r.jobs))  # also when 0 jobs
                got.append((board, r.jobs))

        discovered, tried = [], 0
        if not any(jobs for _, jobs in got) and not errors and getattr(s, "ats_discover", True):
            skip = {(b.kind, b.slug) for b, _ in boards}
            accepted, tried = await discover_boards(client, company, company_from, skip)
            for board, r, display in accepted:
                await boards_reg.remember(board, display)
                await boards_reg.mark_fetched(board, len(r.jobs))
                got.append((board, r.jobs))
                discovered.append(f"{board.kind}:{board.slug}")

        got, mirrors = drop_mirror_boards(got)
        cands = [to_candidate(j, board.kind) for board, jobs in got for j in jobs]

        return cands, {
            "boards": len(boards),
            "jobs": len(cands),
            "errors": errors,
            "dead": dead,
            "guessed": tried,
            "discovered": discovered,
            "mirrors": mirrors,
        }

    async def fetch(self, url: str):
        return await self.engine.fetcher.fetch(url)


def _default_io(engine, meta: dict):
    """LiveIO, or LiveIO wrapped in a recorder when SIFT_FIND_RECORD_DIR is set
    (eval only: see eval/find_score.py --save-live and --replay)."""
    record_dir = getattr(engine.settings, "find_record_dir", "") or ""
    if record_dir:
        from sift.pipeline.find.replay import RecordIO

        return RecordIO(LiveIO(engine), record_dir, meta)
    return LiveIO(engine)


def _harvest_locations(records: list[dict], q: FindQuery, limit: int = 5) -> list[str]:
    seen = {loc.lower() for loc in q.locations}
    counts = Counter(
        r["location"] for r in records if r.get("location") and r["location"].lower() not in seen
    )
    return [loc for loc, _ in counts.most_common(limit)]


RELAX_MIN_CHECKED = 5


def relax_keys(q: FindQuery, records: list[dict]) -> frozenset[str]:
    """Parser-guessed hard keys (company, role) that reject every record they
    could check. Such a key is more likely a misread question than a truly
    empty answer, so it becomes soft: results come back, ranked lower, with
    matched[key] = false showing why."""
    out = set()
    for key in RELAXABLE:
        verdicts = [check(q, r)[1].get(key) for r in records]
        checked = [v for v in verdicts if v is not None]
        if len(checked) >= RELAX_MIN_CHECKED and not any(checked):
            out.add(key)
    return frozenset(out)


async def run_find(
    engine,
    query: str,
    *,
    type_hint: str = "auto",
    filters: dict | None = None,
    depth: str = "standard",
    max_results: int | None = 25,
    min_confidence: float = 0.0,
    today: date | None = None,
    io=None,
    known_companies: dict[str, str] | None = None,
) -> FindOutcome:
    """`io` defaults to the live network (see LiveIO); tests and the replay
    eval pass their own."""
    meta = {
        "query": query,
        "type_hint": type_hint,
        "depth": depth,
        "today": (today or date.today()).isoformat(),
    }
    io = io or _default_io(engine, meta)
    try:
        return await _run(
            engine,
            io,
            query,
            type_hint,
            filters,
            depth,
            max_results,
            min_confidence,
            today,
            known_companies,
        )
    finally:
        if hasattr(io, "save"):
            io.save()  # a recording is kept even when the run fails


async def _run(
    engine,
    io,
    query: str,
    type_hint: str,
    filters: dict | None,
    depth: str,
    max_results: int | None,
    min_confidence: float,
    today: date | None,
    known_companies: dict[str, str] | None = None,
) -> FindOutcome:
    t0 = time.perf_counter()
    q = parse_query(
        query,
        type_hint=type_hint,
        filters=filters,
        today=today,
        known_companies=known_companies,
    )
    t = TYPES[q.type]
    ats_stats: dict = {}
    pages, max_rounds, read_budget, read_conc = DEPTH[depth]
    want = max(q.count or 0, max_results or 0, 20)
    stats: Counter = Counter()
    seen_urls: set[str] = set()
    raw: list[dict] = []
    if t.name == "job" and q.company and hasattr(io, "ats"):
        from sift.providers.degradation import note

        ats_cands, ats_stats = await io.ats(q.company, company_from=q.company_from)
        for c in ats_cands:
            raw.append(from_candidate(t, c))
            seen_urls.add(normalize_url(c.url))
        for err in ats_stats.get("errors") or []:
            note(err)
    done_variants: set[str] = set()
    quiet_rounds, rounds, known = 0, 0, 0
    sem = asyncio.Semaphore(VARIANT_CONCURRENCY)

    while True:
        rounds += 1
        todo = [v for v in variants(q, depth) if v not in done_variants]
        if rounds > 1 and not todo:  # nothing new to search: go deeper on the same ones
            pages += 2
            todo = list(done_variants)
        done_variants.update(todo)

        async def run_variant(v: str, pages: int = pages) -> list:  # bind this round's depth
            async with sem:
                return await io.gather(t, v, pages, want, stats)

        batches = await asyncio.gather(*(run_variant(v) for v in todo))
        new_urls = []
        for cands in batches:
            for c in cands:
                key = normalize_url(c.url)
                if not c.url or key in seen_urls:
                    continue
                seen_urls.add(key)
                raw.append(from_candidate(t, c))
                new_urls.append(c.url)
        raw.extend(await _read_pages(io, t, new_urls, read_budget, read_conc, stats))
        stats["variants"] += len(todo)

        normalized = [normalize_record(t, r) for r in raw]
        merged, _ = merge(t, normalized)
        added = len(merged) - known
        known = len(merged)
        quiet_rounds = quiet_rounds + 1 if added < SATURATION_NEW else 0
        if max_rounds is not None and rounds >= max_rounds:
            break
        if max_rounds is None and (quiet_rounds >= 2 or rounds >= SAFETY_ROUNDS):
            break
        if q.type in ("person", "job", "place", "event") and depth in ("deep", "exhaustive"):
            extra = _harvest_locations(merged, q)
            q.locations.extend(loc for loc in extra if loc not in q.locations)

    normalized = [normalize_record(t, r) for r in raw]
    merged, folded = merge(t, normalized)
    relaxed = relax_keys(q, merged)
    if q.company_from == "position":
        relaxed = relaxed | {"company"}
    results, filtered = [], 0
    dead_boards = set(ats_stats.get("dead") or [])
    dead_dropped = 0
    names = t.field_names()
    for rec in merged:
        if dead_boards:
            srcs = rec.get("_sources") or []
            keys = [board_from_url(u) for u in srcs]
            if srcs and all(b is not None and f"{b.kind}:{b.slug}" in dead_boards for b in keys):
                filtered += 1
                dead_dropped += 1
                continue
        ok, matched, evidence = check(q, rec, soft=relaxed)
        if not ok:
            filtered += 1
            continue
        fill = sum(rec.get(f) not in (None, "", []) for f in names) / len(names)
        score = confidence(rec, matched, fill, relaxed)
        if score < min_confidence:
            filtered += 1
            continue
        results.append(
            {
                "type": t.name,
                "fields": {f: rec.get(f) for f in names},  # every field, always
                "confidence": score,
                "confidence_label": label(score),
                "matched": matched,
                "evidence": evidence,
                "sources": rec.get("_sources", []),
                "conflicts": rec.get("_conflicts") or {},
                "seen": (today or date.today()).isoformat(),
            }
        )
    results.sort(key=lambda r: (-r["confidence"], -sum(1 for v in r["fields"].values() if v)))
    if max_results:
        results = results[:max_results]
    replay_stats = {"replay_misses": io.misses} if hasattr(io, "misses") else {}
    return FindOutcome(
        type=t.name,
        interpreted_as=q.interpreted(),
        results=results,
        stats=replay_stats
        | {
            "depth": depth,
            "rounds": rounds,
            "variants": stats["variants"],
            "candidates": len(seen_urls),
            "pages_read": stats["pages_read"],
            "pages_skipped": stats["pages_skipped"],
            "pages_skipped_by_reason": {
                k[5:]: v for k, v in sorted(stats.items()) if k.startswith("skip:")
            },
            "pages_with_markup": stats["pages_with_markup"],
            "pages_capped_per_site": stats["pages_capped_per_site"],
            "entities": len(merged),
            "duplicates_merged": folded,
            "filtered_out": filtered,
            "relaxed": sorted(relaxed),
            "ats": ats_stats,
            "dead_board_dropped": dead_dropped,
            "source_errors": stats["source_errors"],
            "sources": {k[5:]: v for k, v in sorted(stats.items()) if k.startswith("from:")},
            "source_error_messages": {
                k[4:]: v for k, v in sorted(stats.items()) if k.startswith("err:")
            },
            "time_ms": int((time.perf_counter() - t0) * 1000),
        },
    )

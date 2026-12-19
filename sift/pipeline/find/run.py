"""run_find: question in, strict cited table out.

parse -> rounds of: variants -> gather candidates (every source of the type,
paced through the existing providers/SearXNG) -> records -> read schema.org
from result pages -> normalize -> check -> merge -> trust -> strict output.

Depth sets how far it digs. quick/standard: one round. deep: up to 3 rounds.
exhaustive: rounds continue (more variants, deeper result pages, locations
harvested from results) until two rounds in a row add < 2 new entities."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from sift.pipeline.candidates import normalize_url, try_provider
from sift.pipeline.find.check import RELAXABLE, check
from sift.pipeline.find.expand import variants
from sift.pipeline.find.merge import merge
from sift.pipeline.find.parse import FindQuery, parse_query
from sift.pipeline.find.records import from_candidate, from_jsonld, normalize_record
from sift.pipeline.find.trust import confidence, label
from sift.pipeline.find.types import TYPES, EntityType
from sift.pipeline.listing import _vertical_candidates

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
    jobs = []
    for v in t.verticals:
        jobs.append(
            _vertical_candidates(
                engine,
                variant,
                v,
                want,
                None,
                pages=pages,
                budget_s=cfg.listing_budget,
                raw_query=variant,
            )
        )
    named = _all_providers(engine)
    for name in t.providers:
        p = named.get(name)
        if p is not None and await try_provider(engine.quota, p) is None:
            jobs.append(asyncio.wait_for(p.search(variant, want), cfg.listing_budget))
    found = []
    for r in await asyncio.gather(*jobs, return_exceptions=True):
        if isinstance(r, BaseException):
            stats["source_errors"] += 1
            continue
        if isinstance(r, dict):
            for src, cands in r.items():
                stats[f"from:{src}"] += len(cands)
                found.extend(cands)
        else:
            found.extend(r)
    return found


async def _read_pages(
    engine,
    t: EntityType,
    urls: list[str],
    budget_s: float,
    concurrency: int,
    stats: Counter,
) -> list[dict]:
    """schema.org records from as many result pages as the budget allows. The
    fetcher applies robots.txt, size caps and per-host cooldowns."""
    if engine.fetcher is None or not urls or not t.fetch_pages:
        return []
    sem = asyncio.Semaphore(concurrency)
    out: list[dict] = []

    async def one(url: str) -> None:
        async with sem:
            try:
                res = await engine.fetcher.fetch(url)
            except Exception:
                stats["pages_unreadable"] += 1
                return
            if res.is_html:
                recs = from_jsonld(t, res.body, res.url)
                stats["pages_with_markup"] += bool(recs)
                out.extend(recs)

    tasks = [asyncio.create_task(one(u)) for u in urls]
    done, pending = await asyncio.wait(tasks, timeout=budget_s)
    for task in pending:
        task.cancel()
    stats["pages_read"] += len(done)
    return out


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
) -> FindOutcome:
    t0 = time.perf_counter()
    q = parse_query(query, type_hint=type_hint, filters=filters, today=today)
    t = TYPES[q.type]
    pages, max_rounds, read_budget, read_conc = DEPTH[depth]
    want = max(q.count or 0, max_results or 0, 20)
    stats: Counter = Counter()
    seen_urls: set[str] = set()
    raw: list[dict] = []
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
                return await _gather(engine, t, v, pages, want, stats)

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
        raw.extend(await _read_pages(engine, t, new_urls, read_budget, read_conc, stats))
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
    results, filtered = [], 0
    names = t.field_names()
    for rec in merged:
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
    return FindOutcome(
        type=t.name,
        interpreted_as=q.interpreted(),
        results=results,
        stats={
            "depth": depth,
            "rounds": rounds,
            "variants": stats["variants"],
            "candidates": len(seen_urls),
            "pages_read": stats["pages_read"],
            "pages_with_markup": stats["pages_with_markup"],
            "entities": len(merged),
            "duplicates_merged": folded,
            "filtered_out": filtered,
            "relaxed": sorted(relaxed),
            "source_errors": stats["source_errors"],
            "time_ms": int((time.perf_counter() - t0) * 1000),
        },
    )

"""Record find's network side once, replay it for every code change.

find reaches the network in exactly two places (see run.LiveIO): `gather`
(search results for one search variant) and `fetch` (one result page, of which
only the schema.org <script type="application/ld+json"> blocks are used).

RecordIO wraps LiveIO and saves both, one JSON file per question
(<capture_key>.json); failed pages keep the fetcher's reason, for
eval/source_health.py. ReplayIO serves a saved file back with no network at
all, so eval/find_score.py --replay scores normalize/check/merge/trust changes
on exactly the same input every run.

What replay can't do: a code change that searches something new (a new
variant, a new source) asks for data that was never recorded. Those are
counted as misses (stats["replay_misses"]); when they show up, record again.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from datetime import date, datetime
from pathlib import Path

from sift.pipeline.fetch import FetchResult
from sift.pipeline.structured import _LD_RE
from sift.providers.base import Candidate

FORMAT = 1
MAX_SLIM_CHARS = 500_000  # schema.org blocks kept per page


class ReplayUnreadable(Exception):
    """A page that can't be served: it failed or was cut off live, or was never recorded."""


def capture_key(query: str, type_hint: str, depth: str) -> str:
    """One file per question: the same question, type and depth replay the same capture."""
    raw = json.dumps([query, type_hint, depth], ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def gather_key(t_name: str, variant: str, pages: int) -> str:
    # `want` is left out on purpose: it only says how many results to ask for.
    return f"{t_name}|{pages}|{variant}"


def slim_html(body: str | None) -> str:
    """Only the page's ld+json blocks: all find reads, and none of the page's text."""
    if not body:
        return ""
    return "".join(m.group(0) for m in _LD_RE.finditer(body))[:MAX_SLIM_CHARS]


def _jsonable(v):
    return json.loads(json.dumps(v, default=str))


def cand_to_dict(c: Candidate) -> dict:
    d = dataclasses.asdict(c)
    for k in ("published", "updated"):
        if isinstance(d.get(k), datetime):
            d[k] = d[k].isoformat()
    d["extra"] = _jsonable(d.get("extra") or {})
    return d


def cand_from_dict(d: dict) -> Candidate:
    d = dict(d)
    for k in ("published", "updated"):
        if isinstance(d.get(k), str):
            d[k] = datetime.fromisoformat(d[k])
    return Candidate(**d)


class RecordIO:
    """Passes everything to `inner` (LiveIO) and keeps a copy; save() writes it."""

    def __init__(self, inner, out_dir: str | Path, meta: dict):
        self.inner = inner
        self.out_dir = Path(out_dir)
        self.meta = dict(meta)
        self.gathers: dict[str, list[dict]] = {}
        self.pages: dict[str, dict] = {}
        self.skipped: dict[str, str] = {}
        self.ats_data: dict[str, dict] = {}
        self._requested: list[str] = []

    @property
    def can_fetch(self) -> bool:
        return self.inner.can_fetch

    async def gather(self, t, variant: str, pages: int, want: int, stats) -> list:
        cands = await self.inner.gather(t, variant, pages, want, stats)
        self.gathers[gather_key(t.name, variant, pages)] = [cand_to_dict(c) for c in cands]
        return cands

    async def ats(self, company: str, company_from: str | None = None) -> tuple[list, dict]:
        if hasattr(self.inner, "ats"):
            cands, st = await self.inner.ats(company, company_from=company_from)
            self.ats_data[company] = {
                "candidates": [cand_to_dict(c) for c in cands],
                "stats": st,
            }
            return cands, st
        return [], {}

    async def readable(self, urls: list[str]) -> tuple[list[str], dict[str, str]]:
        if hasattr(self.inner, "readable"):
            kept, skipped = await self.inner.readable(urls)
            self.skipped.update(skipped)
            return kept, skipped
        return list(urls), {}

    def planned(self, urls: list[str]) -> None:
        seen = set(self._requested)
        for u in urls:
            if u not in seen:
                seen.add(u)
                self._requested.append(u)

    async def fetch(self, url: str):
        if url not in self._requested:
            self._requested.append(url)
        try:
            res = await self.inner.fetch(url)
        except Exception as e:
            self.pages[url] = {"error": True, "reason": str(e) or type(e).__name__}
            raise
        self.pages[url] = {
            "url": res.url,
            "content_type": getattr(res, "content_type", "text/html"),
            "body": slim_html(res.body) if res.is_html else "",
            "is_html": bool(res.is_html),
        }
        return res

    def save(self) -> Path:
        for url in self._requested:  # cut off by the read budget: never finished live
            self.pages.setdefault(url, {"cancelled": True})
        doc = {
            "format": FORMAT,
            "meta": self.meta,
            "gathers": self.gathers,
            "pages": self.pages,
            "skipped": self.skipped,
            "ats": self.ats_data,
        }
        self.out_dir.mkdir(parents=True, exist_ok=True)
        key = capture_key(self.meta["query"], self.meta["type_hint"], self.meta["depth"])
        path = self.out_dir / f"{key}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False))
        os.replace(tmp, path)
        return path


class ReplayIO:
    """Serves one capture. Never touches the network."""

    can_fetch = True

    def __init__(self, capture: dict):
        self.capture = capture
        self.misses = 0

    async def gather(self, t, variant: str, pages: int, want: int, stats) -> list:
        found = self.capture.get("gathers", {}).get(gather_key(t.name, variant, pages))
        if found is None:
            self.misses += 1
            return []
        return [cand_from_dict(d) for d in found]

    async def readable(self, urls: list[str]) -> tuple[list[str], dict[str, str]]:
        skip_map = self.capture.get("skipped") or {}
        if not skip_map:
            return list(urls), {}
        kept = [u for u in urls if u not in skip_map]
        skipped = {u: skip_map[u] for u in urls if u in skip_map}
        return kept, skipped

    async def ats(self, company: str, company_from: str | None = None) -> tuple[list, dict]:
        entry = (self.capture.get("ats") or {}).get(company)
        if not entry:
            return [], {}
        return [cand_from_dict(d) for d in entry.get("candidates") or []], dict(
            entry.get("stats") or {}
        )

    async def fetch(self, url: str):
        page = self.capture.get("pages", {}).get(url)
        if page is None:
            self.misses += 1
            raise ReplayUnreadable(f"never recorded: {url}")
        if page.get("error") or page.get("cancelled"):
            raise ReplayUnreadable(f"unreadable when recorded: {url}")  # not a miss
        content_type = page["content_type"] if page.get("is_html") else "application/octet-stream"
        return FetchResult(url=page["url"], body=page["body"], content_type=content_type)


def load_captures(folder: str | Path) -> dict[str, dict]:
    """capture_key -> capture, for every recording in `folder` of this FORMAT."""
    out = {}
    for path in sorted(Path(folder).glob("*.json")):
        try:
            doc = json.loads(path.read_text())
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("format") == FORMAT:
            out[path.stem] = doc
    return out


def capture_today(capture: dict) -> date:
    """The day it was recorded: "next month" must mean the same month on every replay."""
    return date.fromisoformat(capture["meta"]["today"])

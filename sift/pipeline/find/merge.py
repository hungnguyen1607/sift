"""One record per real-world entity: fuzzy-match the type's key fields
(rapidfuzz), keep the best-sourced value per field, union the sources, and
record conflicting values instead of hiding them."""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from sift.pipeline.find import normalize as n
from sift.pipeline.find.trust import source_trust
from sift.pipeline.find.types import EntityType

NAME_SIMILARITY = 90  # token_sort_ratio bar for names/titles on their own
LOOSE_SIMILARITY = 85  # ... when another key field (e.g. company) also agrees
_DIGITS = re.compile(r"\d+")


def _same_value(kind: str, a, b, threshold: int = NAME_SIMILARITY) -> bool | None:
    """True/False when both present; None when either is missing."""
    if a in (None, "", []) or b in (None, "", []):
        return None
    if kind == "company":
        return n.company_key(a) == n.company_key(b)
    if kind in ("text", "role", "location"):
        da, db = set(_DIGITS.findall(str(a))), set(_DIGITS.findall(str(b)))
        if da and db and da != db:
            return False  # "iPhone 14" is not "iPhone 15", "Road bike 0" is not "Road bike 9"
        return fuzz.token_sort_ratio(n.fold(str(a)), n.fold(str(b))) >= threshold
    return a == b


def same_entity(t: EntityType, a: dict, b: dict) -> bool:
    if t.name == "paper" and a.get("doi") and a.get("doi") == b.get("doi"):
        return True
    url_field = "profile_url" if t.name == "person" else "url"
    if a.get(url_field) and a.get(url_field) == b.get(url_field):
        return True
    first, *rest = t.key
    others = [_same_value(t.kind(k), a.get(k), b.get(k)) for k in rest]
    if any(v is False for v in others):
        return False
    bar = LOOSE_SIMILARITY if any(v is True for v in others) else NAME_SIMILARITY
    return _same_value(t.kind(first), a.get(first), b.get(first), bar) is True


def _trust(rec: dict) -> float:
    return max(
        (source_trust(u, rec.get("_structured", False)) for u in rec.get("_sources", [])),
        default=0.0,
    )


def merge(t: EntityType, records: list[dict]) -> tuple[list[dict], int]:
    """Merged records, and how many duplicates were folded in."""
    groups: list[list[dict]] = []
    for rec in records:
        for g in groups:
            if same_entity(t, g[0], rec):
                g.append(rec)
                break
        else:
            groups.append([rec])
    out = []
    for g in groups:
        g.sort(key=_trust, reverse=True)
        merged = dict(g[0])
        merged["_sources"] = list(dict.fromkeys(u for r in g for u in r.get("_sources", [])))
        merged["_structured"] = any(r.get("_structured") for r in g)
        merged["_text"] = " · ".join(dict.fromkeys(r.get("_text", "") for r in g if r.get("_text")))
        conflicts = {}
        for f in t.fields:
            values = [r.get(f.name) for r in g if r.get(f.name) not in (None, "", [])]
            if merged.get(f.name) in (None, "", []) and values:
                merged[f.name] = values[0]
            distinct = []
            for v in values:
                if not any(_same_value(f.kind, v, d) for d in distinct):
                    distinct.append(v)
            if len(distinct) > 1 and f.kind not in ("url", "list"):
                conflicts[f.name] = distinct[:3]
        if conflicts:
            merged["_conflicts"] = conflicts
        out.append(merged)
    return out, len(records) - len(out)

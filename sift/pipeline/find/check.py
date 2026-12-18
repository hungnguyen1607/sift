"""Does a record match the question? Hard constraints (company, role, price,
dates, current, exclusions) decide; soft ones (location, seniority, remote)
only affect confidence. Each result keeps the evidence it was matched on."""

from __future__ import annotations

import re

from sift.pipeline.find import normalize as n
from sift.pipeline.find.parse import FindQuery

HARD = ("company", "role", "price", "date", "current", "not_excluded")
_FORMER = re.compile(r"\b(former|formerly|ex-|previously|past|retired)\b", re.I)


def _contains(hay: str, needle: str) -> bool:
    """Whole-word, accent- and case-insensitive containment."""
    pattern = rf"(?<![a-z0-9]){re.escape(n.fold(needle))}(?![a-z0-9])"
    return re.search(pattern, n.fold(hay)) is not None


def check(q: FindQuery, rec: dict) -> tuple[bool, dict[str, bool | None], str | None]:
    hay = " · ".join(str(v) for k, v in rec.items() if isinstance(v, str) and k != "_url")
    matched: dict[str, bool | None] = {}
    hits: list[str] = []

    if q.company:
        key = n.company_key(q.company)
        own = n.company_key(rec.get("company") or rec.get("brand") or "")
        ok = bool(own) and (key == own or key in own) or _contains(hay, q.company)
        matched["company"] = ok
        if ok:
            hits.append(q.company)
    if q.roles:
        syns = [s for r in q.roles for s in n.synonyms(r)]
        found = next((s for s in syns if _contains(hay, s)), None)
        matched["role"] = found is not None
        if found:
            hits.append(found)
    if q.seniority:
        matched["seniority"] = n.seniority(hay) == q.seniority
    if q.locations:
        matched["location"] = any(_contains(hay, loc.split(",")[0]) for loc in q.locations)
    if q.remote:
        matched["remote"] = bool(rec.get("remote")) or _contains(hay, "remote")
    if q.price_min is not None or q.price_max is not None:
        price = rec.get("price")
        matched["price"] = (
            None
            if price is None
            else (
                (q.price_min is None or price >= q.price_min)
                and (q.price_max is None or price <= q.price_max)
            )
        )
    if q.date_from and q.date_to:
        when = rec.get("start_date") or rec.get("posted")
        year = rec.get("year")
        if when:
            matched["date"] = q.date_from.isoformat() <= when <= q.date_to.isoformat()
        elif year:
            matched["date"] = q.date_from.year <= year <= q.date_to.year
        else:
            matched["date"] = None
    if q.type in ("person", "job") and not q.include_former and _FORMER.search(hay):
        matched["current"] = False
    if q.exclude:
        matched["not_excluded"] = not any(_contains(hay, x) for x in q.exclude)

    ok = all(matched[k] is not False for k in HARD if k in matched)
    evidence = None
    for piece in re.split(r"\s+·\s+|(?<=[.!?])\s+", hay):
        if hits and all(_contains(piece, h) for h in hits):
            evidence = piece[:240]
            break
    return ok, matched, evidence or (hay.split(" · ")[0][:240] if hay else None)

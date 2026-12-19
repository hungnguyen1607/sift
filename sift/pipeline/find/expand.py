"""FindQuery -> the search variants to run. More depth = more variants:
quick runs the question as typed; exhaustive runs every synonym x location."""

from __future__ import annotations

from sift.pipeline.find import normalize as n
from sift.pipeline.find.parse import FindQuery

DEPTH_VARIANTS = {"quick": 1, "standard": 4, "deep": 16, "exhaustive": None}


def variants(q: FindQuery, depth: str = "standard") -> list[str]:
    out: list[str] = []

    def add(*parts: str | None) -> None:
        s = " ".join(p for p in parts if p)
        if s and s.lower() not in (o.lower() for o in out):
            out.append(s)

    locs = q.locations or [None]
    if q.type in ("person", "job"):
        roles = q.roles or ([q.terms] if q.terms else [])
        sen = q.seniority if q.seniority not in (None, "Mid") else None
        tail = "remote" if q.remote else None
        add(sen, roles[0] if roles else q.terms, q.topic, q.company, locs[0], tail)  # as typed
        for c in q.companies[1:]:  # "at Stripe or Plaid": each company once
            add(sen, roles[0] if roles else q.terms, c, locs[0], tail)
        if q.type == "person" and q.company:
            # The company's own team/people pages: high value (often schema.org Person).
            add(q.company, "team", (roles[0] if roles else None), locs[0])
        for r in roles:
            for syn in n.synonyms(r):
                for loc in locs:
                    add(sen, syn, q.company, loc, tail)
        if q.type == "person" and q.company:
            for loc in locs[1:]:
                add(q.company, "team", (roles[0] if roles else None), loc)
    elif q.type == "product":
        add(q.terms)
        add(q.terms, "price")
        add("buy", q.terms)
        add(q.terms, "review")
    elif q.type == "place":
        for loc in locs:
            add(q.terms, loc)
            add("best", q.terms, loc)
    elif q.type == "event":
        year = str(q.date_from.year) if q.date_from else None
        for loc in locs:
            add(q.terms, loc, year)
            add(q.terms, loc, year, "tickets")
            add(q.terms, loc, "calendar")
    else:  # paper
        add(q.terms)
        if q.date_from:
            add(q.terms, str(q.date_from.year))
    cap = DEPTH_VARIANTS.get(depth)
    return out if cap is None else out[:cap]

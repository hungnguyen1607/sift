"""Loose question -> FindQuery: the entity type plus constraints (company,
roles, seniority, locations, price, dates, remote, exclusions, count).
Rule-based; step 3 adds an LLM fallback for questions the rules can't read."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date

from sift.pipeline.find import normalize as n
from sift.pipeline.find.types import TYPES
from sift.pipeline.verticals import detect_vertical, requested_count, strip_count


class UnknownType(ValueError):
    """The question doesn't say what kind of thing to find."""


@dataclass
class FindQuery:
    raw: str
    type: str
    terms: str = ""  # the subject words left after parsing (search + match on these)
    company: str | None = None
    roles: list[str] = field(default_factory=list)
    seniority: str | None = None
    locations: list[str] = field(default_factory=list)
    price_min: float | None = None
    price_max: float | None = None
    currency: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    remote: bool = False
    exclude: list[str] = field(default_factory=list)
    include_former: bool = False
    count: int | None = None

    def interpreted(self) -> dict:
        """What the user is shown as "interpreted_as" (non-empty values only)."""
        empty = (None, "", [], False)
        out = {k: v for k, v in asdict(self).items() if k != "raw" and v not in empty}
        for k in ("date_from", "date_to"):
            if k in out:
                out[k] = out[k].isoformat()
        return out


_TYPE_CUES: list[tuple[str, re.Pattern]] = [
    (
        "paper",
        re.compile(
            r"\b(papers?|stud(y|ies)|preprints?|articles? on|research on|"
            r"literature|journal|arxiv|doi|citations?)\b",
            re.I,
        ),
    ),
    (
        "event",
        re.compile(
            r"\b(events?|conferences?|meetups?|summits?|festivals?|"
            r"tournaments?|workshops?|hackathons?|webinars?|concerts?|"
            r"expos?)\b",
            re.I,
        ),
    ),
    (
        "job",
        re.compile(
            r"\b(jobs?|openings?|vacanc(y|ies)|positions?|hiring|internships?|"
            r"apprenticeships?|roles? (?:at|in)|careers?)\b",
            re.I,
        ),
    ),
    (
        "product",
        re.compile(
            r"(\b(buy|cheap(est)?|price[sd]?|deals?|under|below)\b.*"
            r"(\$|€|£|¥|\d))|\b(products?|for sale|used|refurbished)\b",
            re.I,
        ),
    ),
    (
        "place",
        re.compile(
            r"\b(caf[eé]s?|coffee shops?|bakeries|bakery|restaurants?|bars?|"
            r"gyms?|hotels?|hostels?|museums?|libraries|parks?|co-?working|"
            r"stores?|shops?|clinics?|near me|open late|open 24)\b",
            re.I,
        ),
    ),
]
_VERTICAL_TO_TYPE = {
    "people": "person",
    "jobs": "job",
    "shopping": "product",
    "places": "place",
    "academic": "paper",
}
_FILLER = re.compile(
    r"\b(find|list|show|search|get|give|me|all|the|a|an|some|of|who|are|is|that|which|"
    r"people|persons?|profiles?|anyone|working|works|employees?|staff at|"
    r"jobs?|roles?|openings?|positions?|hiring|vacanc(?:y|ies)|careers?)\b",
    re.I,
)
_AT_STOP = {"home", "night", "least", "most", "all", "once", "scale", "large", "work"}
_LOC_TYPES = {"person", "job", "place", "event"}


def detect_type(text: str) -> str | None:
    for name, rx in _TYPE_CUES:
        if rx.search(text):
            return name
    # Role words before Sift's older vertical detector, which reads
    # "nurse managers at hospitals in Lyon" as a places search.
    low = n.fold(text)
    if "@" in text or n.seniority(text) or any(m in low for fam in n.ROLE_FAMILIES for m in fam):
        return "person"
    return _VERTICAL_TO_TYPE.get(detect_vertical(text))


def _cut(s: str, span: tuple[int, int]) -> str:
    return (s[: span[0]] + " " + s[span[1] :]).strip()


def parse_query(
    text: str,
    *,
    type_hint: str = "auto",
    filters: dict | None = None,
    today: date | None = None,
) -> FindQuery:
    raw = " ".join(text.split())
    t = type_hint if type_hint != "auto" else detect_type(raw)
    if t not in TYPES:
        raise UnknownType(
            "couldn't tell what kind of thing to find; set type to one of: " + ", ".join(TYPES)
        )
    q = FindQuery(raw=raw, type=t, count=requested_count(raw))
    s = strip_count(raw)

    # Exclusions: "not interns", "excluding agencies", "except X".
    for m in list(
        re.finditer(
            r"\b(?:not|excluding|except|without)\s+([\w\s&-]+?)"
            r"(?=\s*(?:,|$|\bin\b|\bat\b|@))",
            s,
            re.I,
        )
    ):
        q.exclude.append(m.group(1).strip().lower())
    s = re.sub(
        r"\b(?:not|excluding|except|without)\s+[\w\s&-]+?(?=\s*(?:,|$|\bin\b|\bat\b|@))",
        " ",
        s,
        flags=re.I,
    )

    if re.search(r"\b(former|ex-|alumni|previously)\b", s, re.I):
        q.include_former = True

    # Price: "under $300", "over 50 €", "between 100 and 200 USD".
    between = re.search(
        r"\bbetween\s+(\S+(?:\s?(?:usd|eur|cad|gbp))?)\s+and\s+(\S+"
        r"(?:\s?(?:usd|eur|cad|gbp))?)",
        s,
        re.I,
    )
    if between:
        lo, hi = n.money(between.group(1)), n.money(between.group(2))
        if lo and hi:
            q.price_min, q.price_max = lo[0], hi[0]
            q.currency = hi[1] or lo[1]
            s = _cut(s, between.span())
    for rx, attr in (
        (
            r"\b(?:under|below|less than|max(?:imum)?|cheaper than|up to)\s+"
            r"([^\s,]+(?:\s?(?:usd|eur|cad|gbp|k))?)",
            "price_max",
        ),
        (
            r"\b(?:over|above|more than|min(?:imum)?|at least)\s+"
            r"([^\s,]+(?:\s?(?:usd|eur|cad|gbp|k))?)",
            "price_min",
        ),
    ):
        m = re.search(rx, s, re.I)
        if m and n.money(m.group(1)):
            amount, cur = n.money(m.group(1))
            setattr(q, attr, amount)
            q.currency = q.currency or cur
            s = _cut(s, m.span())

    # Dates (events, papers, jobs).
    found = n.date_range(s, today)
    if found and t in ("event", "paper", "job"):
        q.date_from, q.date_to, words = found
        s = re.sub(re.escape(words), " ", s, count=1, flags=re.I)

    if re.search(r"\bremote\b", s, re.I):
        q.remote = True
        s = re.sub(r"\bremote\b", " ", s, flags=re.I)

    # Company: "@x" anywhere; "at X" / "for X" when X isn't a common word.
    m = re.search(r"@\s*([\w&.'-]+(?:\s+[A-Z][\w&.'-]*){0,2})", s)
    if not m and t in ("person", "job"):
        at_for = r"\b(?:at|for)\s+([A-Za-z0-9][\w&.'-]*(?:\s+[A-Z0-9][\w&.'-]*){0,2})"
        for cand in re.finditer(at_for, s):
            if cand.group(1).split()[0].lower() not in _AT_STOP:
                m = cand
                break
    if m:
        q.company = n.company(m.group(1), from_query=True)
        s = _cut(s, m.span())

    # Locations: "in X", "near X", "based in X", "around X" (not for papers/products).
    if t in _LOC_TYPES:
        m = re.search(
            r"\b(?:in|near|around|based in)\s+(.+?)(?=\s+(?:at|for|under|over|with|"
            r"who|that|open|not)\b|$)",
            s,
            re.I,
        )
        if m:
            parts = re.split(r"\s*(?:,|/|\bor\b|\band\b)\s*", m.group(1))
            q.locations = [n.location(p) for p in parts if p.strip()]
            s = _cut(s, m.span())

    if t in ("person", "job"):
        q.seniority = n.seniority(s)
        rest = re.sub(
            r"\b(senior|sr\.?|snr|junior|jr\.?|entry[- ]level|staff|principal|lead|"
            r"head of|intern|internship)\b",
            " ",
            s,
            flags=re.I,
        )
        rest = _FILLER.sub(" ", rest)
        rest = " ".join(rest.replace("?", " ").split())
        q.roles = [r for r in (n.role(p) for p in re.split(r"\s*(?:,|\bor\b)\s*", rest)) if r]
        q.terms = rest
    else:
        q.terms = " ".join(
            re.sub(r"\b(find|list|show|me|some|the|a)\b", " ", s, flags=re.I)
            .replace("?", " ")
            .split()
        )

    for key, val in (filters or {}).items():  # explicit filters always win
        if hasattr(q, key) and val not in (None, "", []):
            if key == "company":
                val = n.company(val, from_query=True)
            elif key == "roles":
                val = [n.role(r) for r in (val if isinstance(val, list) else [val])]
            elif key == "locations":
                val = [n.location(x) for x in (val if isinstance(val, list) else [val])]
            elif key in ("date_from", "date_to") and isinstance(val, str):
                val = date.fromisoformat(val)
            setattr(q, key, val)
    return q

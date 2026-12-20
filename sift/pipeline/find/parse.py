"""Loose question -> FindQuery: the entity type plus constraints (company,
roles, seniority, locations, price, dates, remote, exclusions, count).
Rule-based; step 3 adds an LLM fallback for questions the rules can't read.

Rule of thumb: only what is read with confidence becomes a hard constraint
(a known-shaped role, a company name, a price, a date). Everything else goes
to `topic`, which steers the searches and the confidence score but never
drops a result."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date

from sift.pipeline.find import normalize as n
from sift.pipeline.find.types import TYPES
from sift.pipeline.verticals import detect_vertical, requested_count, strip_count


class BadQuery(ValueError):
    """The request can't be read: the API answers 422 with this message."""


class UnknownType(BadQuery):
    """The question doesn't say what kind of thing to find."""


class BadFilter(BadQuery):
    """A filter has an unknown name or a value of the wrong kind."""


# Filters a caller may set, and the kind of value each takes.
_FILTER_KINDS = {
    "company": "str",
    "companies": "list",
    "roles": "list",
    "seniority": "str",
    "locations": "list",
    "exclude_locations": "list",
    "topic": "str",
    "price_min": "num",
    "price_max": "num",
    "currency": "str",
    "date_from": "date",
    "date_to": "date",
    "remote": "bool",
    "exclude": "list",
    "include_former": "bool",
}


def _filter_value(key: str, val):
    kind = _FILTER_KINDS.get(key)
    if kind is None:
        raise BadFilter(f"unknown filter {key!r}; allowed: {', '.join(_FILTER_KINDS)}")
    bad = BadFilter(f"filter {key!r} must be a {kind}, got {val!r}")
    if kind == "str":
        if not isinstance(val, str):
            raise bad
        return val
    if kind == "list":
        items = [val] if isinstance(val, str) else val
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise bad
        return items
    if kind == "num":
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise bad
        return float(val)
    if kind == "bool":
        if not isinstance(val, bool):
            raise bad
        return val
    try:  # date
        return val if isinstance(val, date) else date.fromisoformat(val)
    except (TypeError, ValueError):
        raise BadFilter(f"filter {key!r} must be an ISO date (YYYY-MM-DD), got {val!r}") from None


def _clean(text: str) -> str:
    """Markup and code punctuation out, so "<script>" or "'; DROP" can't become
    a role or a company. Apostrophes inside words stay (O'Brien, d'occasion)."""
    s = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text)
    s = re.sub(r"<[^>]{0,200}>", " ", s)
    s = re.sub(r"\s*(?:;|--+)\s*", ", ", s)  # a clause break, like a comma
    s = re.sub(r"[\"`<>{}\[\]=|\\]+", " ", s)
    s = re.sub(r"(?<![A-Za-zÀ-ÿ])'|'(?![A-Za-zÀ-ÿ])", " ", s)
    return " ".join(s.split())


_COUNT = re.compile(
    r"^(?:(?:find|list|show|get|give)\s+(?:me\s+)?)?(?:the\s+)?(?:top|first)?\s*"
    r"(\d{1,5})\s+(?=[^\d\s])",
    re.I,
)


def _take_count(s: str) -> tuple[int | None, str]:
    """ "top 20 recruiters" -> (20, "recruiters"); "top 0 x" -> (None, "x").
    A year isn't a count: "2025 studies on sleep" stays as it is."""
    m = _COUNT.match(s)
    if not m:
        return None, s
    num = int(m.group(1))
    if 1900 <= num <= 2099 and not re.match(r"(?i)\s*(find|list|show|get|give|the|top|first)", s):
        return None, s
    return (num if num > 0 else None), s[m.end() :]


@dataclass
class FindQuery:
    raw: str
    type: str
    terms: str = ""  # the subject words left after parsing (search + match on these)
    topic: str = ""  # soft context: "climate startups" in "founders of climate startups"
    company: str | None = None
    company_from: str | None = None  # "text" | "position" | "known" | "filter"
    companies: list[str] = field(default_factory=list)  # "at Stripe or Plaid": all of them
    roles: list[str] = field(default_factory=list)
    seniority: str | None = None
    locations: list[str] = field(default_factory=list)
    exclude_locations: list[str] = field(default_factory=list)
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


_PRICE_CUE = re.compile(
    r"\b(buy|cheap(est)?|price[sd]?|deals?|under|below|between|over|above|less than)\b.*"
    r"(\$|€|£|¥|\d)",
    re.I,
)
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
]
_LATE_CUES: list[tuple[str, re.Pattern]] = [
    (
        "product",
        re.compile(
            _PRICE_CUE.pattern + r"|\b(products?|for sale|used|refurbished)\b",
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
    r"\b(find|list|show|search|get|give|me|all|the|a|an|some|who|are|is|that|which|"
    r"people|persons?|profiles?|anyone|working|works|work|employees?|staff at|"
    r"jobs?|roles?|openings?|positions?|hiring|vacanc(?:y|ies)|careers?)\b",
    re.I,
)
# Words that end the job title and start its context: "founders | of climate startups".
_ROLE_END = re.compile(
    r"\b(of|at|with|who|whose|paying|for|from|on|that|having|specializ\w*|"
    r"experienced|working)\b",
    re.I,
)
_SENIORITY_STRIP = re.compile(
    r"(?<![\w])(senior|sr\.?|snr|junior|jr\.?|entry[- ]level|staff|principal|lead|"
    r"intern|internship)(?![\w])",
    re.I,
)
# "at X" that is a kind of employer, not a company name.
ROLE_MODIFIERS: frozenset[str] = frozenset(
    """
python java javascript typescript rust go golang ruby rails php kotlin swift scala
elixir haskell perl c c++ c# .net dotnet node nodejs react angular vue svelte
django flask spring sql nosql graphql html css sass ios android flutter unity
unreal linux unix windows aws azure gcp cloud devops devsecops sre mlops dataops
data ml ai llm nlp computer vision machine learning deep analytics bi etl
frontend front-end backend back-end fullstack full-stack full stack web mobile
embedded firmware hardware software systems network networking security cyber
cybersecurity infrastructure platform site reliability qa test testing quality
automation ux ui product project program account sales marketing growth content
social media brand creative graphic visual motion design customer support success
service field solutions technical research clinical medical dental nursing
registered licensed certified practical general family pediatric legal financial
finance accounting tax audit hr people talent recruiting payroll operations
supply chain logistics procurement business strategy partnerships community
communications public relations investor university campus graduate entry
associate assistant deputy chief head staff principal senior junior lead
intern apprentice freelance contract remote hybrid part-time full-time
salesforce sap oracle workday hubspot shopify-plus wordpress
""".split()
)

_GENERIC_ORG = {
    "home",
    "night",
    "least",
    "most",
    "all",
    "once",
    "scale",
    "large",
    "work",
    "big",
    "top",
    "small",
    "local",
    "public",
    "private",
    "government",
    "hospitals",
    "hospital",
    "schools",
    "school",
    "universities",
    "university",
    "colleges",
    "startups",
    "startup",
    "companies",
    "company",
    "firms",
    "agencies",
    "banks",
    "nonprofits",
    "students",
    "the",
    "fortune",
    "tech",
    "faang",
    "various",
    "different",
    "any",
}
_LOC_TYPES = {"person", "job", "place", "event"}
_CURRENCY_WORDS = {
    "dollars": "USD",
    "dollar": "USD",
    "bucks": "USD",
    "euros": "EUR",
    "euro": "EUR",
    "pounds": "GBP",
    "quid": "GBP",
    "yen": "JPY",
}
_AMOUNT = (
    r"((?:us\$|ca\$|c\$|\$|€|£|¥)?\s?\d[\d.,]*"
    r"(?:\s?(?:k|usd|eur|cad|gbp|jpy|dollars?|bucks|euros?|pounds|quid|yen)\b)?)"
)


def detect_type(text: str) -> str | None:
    for name, rx in _TYPE_CUES:
        if rx.search(text):
            return name
    # People before products and places: "product managers at Stripe" is people,
    # "nurse managers at hospitals in Lyon" too. A price still means a product.
    low = n.fold(text)
    if not _PRICE_CUE.search(text) and (
        "@" in text
        or n.seniority(text)
        or n.has_role_noun(text)
        or any(m in low for fam in n.ROLE_FAMILIES for m in fam)
    ):
        return "person"
    for name, rx in _LATE_CUES:
        if rx.search(text):
            return name
    return _VERTICAL_TO_TYPE.get(detect_vertical(text))


def _cut(s: str, span: tuple[int, int]) -> str:
    return (s[: span[0]] + " " + s[span[1] :]).strip()


def _tidy(s: str) -> str:
    """Collapse spaces and drop connector words left dangling by the cuts."""
    s = " ".join(s.replace("?", " ").split())
    dangling = r"(?:and|or|for|with|at|in|of|to|on|,)"
    s = re.sub(rf"^(?:{dangling}\s+)+|(?:\s+{dangling})+$", "", s, flags=re.I)
    s = re.sub(rf"\b({dangling})\s+(?:{dangling})\b", r"\1", s, flags=re.I)
    return s.strip(" ,")


def _money(raw: str) -> tuple[float, str | None] | None:
    low = raw.lower()
    word = next((c for w, c in _CURRENCY_WORDS.items() if re.search(rf"\b{w}\b", low)), None)
    got = n.money(raw)
    if not got:
        return None
    return got[0], got[1] or word


def _roles_and_topic(rest: str) -> tuple[list[str], str]:
    """ "founders of climate startups" -> (["Founder"], "climate startups");
    "python developers with 5 years experience" -> (["Python Developer"], "5 years experience")."""
    m = _ROLE_END.search(rest)
    head, tail = (rest[: m.start()], rest[m.end() :]) if m else (rest, "")
    head = re.sub(r"\b(?:internships?|apprenticeships?)\b", " ", head, flags=re.I)
    roles = []
    for part in re.split(r"\s*(?:,|\bor\b|\band\b|/)\s*", head):
        words = [w for w in part.split() if re.fullmatch(r"[A-Za-zÀ-ÿ][\w&+#.'-]*", w)]
        words = words[-3:]  # a title is at most ~3 words
        r = n.role(" ".join(words)) if words else None
        if r and re.search(r"[a-z]", r, re.I):
            roles.append(r)
    # Several parts and some look like job titles: keep only those
    # ("recruiters, DROP TABLE pages" -> Recruiter).
    titled = [
        r
        for r in roles
        if n.has_role_noun(r) or any(f in n.fold(r) for fam in n.ROLE_FAMILIES for f in fam)
    ]
    return (titled if len(roles) > 1 and titled else roles), _tidy(tail)


def parse_query(
    text: str,
    *,
    type_hint: str = "auto",
    filters: dict | None = None,
    today: date | None = None,
    known_companies: dict[str, str] | None = None,
) -> FindQuery:
    raw = " ".join(text.split())
    cleaned = _clean(raw)
    t = type_hint if type_hint != "auto" else detect_type(cleaned)
    if t not in TYPES:
        raise UnknownType(
            "couldn't tell what kind of thing to find; set type to one of: " + ", ".join(TYPES)
        )
    q = FindQuery(raw=raw, type=t, count=requested_count(cleaned))
    count, s = _take_count(strip_count(cleaned))
    q.count = q.count or count

    # "not in the US", "not based in Europe": places to leave out.
    for m in list(
        re.finditer(r"\bnot\s+(?:based\s+)?(?:in|from)\s+([^,]+?)(?=\s*(?:,|$))", s, re.I)
    ):
        q.exclude_locations.extend(
            n.split_locations(re.sub(r"^the\s+", "", m.group(1), flags=re.I))
        )
        s = _cut(s, m.span())

    # Exclusions: "not interns", "excluding agencies", "except X".
    excl = r"\b(?:not|excluding|except|without)\s+([\w\s&-]+?)(?=\s*(?:,|$|\bin\b|\bat\b|@))"
    for m in list(re.finditer(excl, s, re.I)):
        q.exclude.append(m.group(1).strip().lower())
    s = re.sub(excl, " ", s, flags=re.I)

    if re.search(r"\b(former|ex-|alumni|previously)\b", s, re.I):
        q.include_former = True

    # Price: "under $300", "over 50 €", "between 100 and 200 USD", "under $1,500".
    between = re.search(rf"\bbetween\s+{_AMOUNT}\s+and\s+{_AMOUNT}", s, re.I)
    if between:
        lo, hi = _money(between.group(1)), _money(between.group(2))
        if lo and hi:
            q.price_min, q.price_max = lo[0], hi[0]
            q.currency = hi[1] or lo[1]
            s = _cut(s, between.span())
    for rx, attr in (
        (r"\b(?:under|below|less than|max(?:imum)?|cheaper than|up to)\s+" + _AMOUNT, "price_max"),
        (r"\b(?:over|above|more than|min(?:imum)?|at least)\s+" + _AMOUNT, "price_min"),
    ):
        m = re.search(rx, s, re.I)
        if m and _money(m.group(1).rstrip(".,")):
            amount, cur = _money(m.group(1).rstrip(".,"))
            setattr(q, attr, amount)
            q.currency = q.currency or cur
            s = _cut(s, m.span())

    # Dates (events, papers, jobs).
    found = n.date_range(s, today)
    if found and t in ("event", "paper", "job"):
        q.date_from, q.date_to, words = found
        s = re.sub(re.escape(words), " ", s, count=1, flags=re.I)

    # "remote" is a filter for jobs and people only; for papers it's the subject.
    if t in ("person", "job") and re.search(r"\bremote\b", s, re.I):
        q.remote = True
        s = re.sub(r"\b(?:or\s+)?remote\b", " ", s, flags=re.I)

    # Company: "@x" anywhere; "at X" / "for X" when X looks like a name, not a
    # kind of employer ("at hospitals", "at big tech companies" -> topic).
    m = re.search(r"@\s*([\w&.'-]+(?:\s+[A-Z][\w&.'-]*){0,2})", s)
    if not m and t in ("person", "job"):
        at_for = (
            r"\b(?:at|for)\s+(?:the\s+)?"
            r"([A-Za-z0-9][\w.'-]*(?:\s+(?:&\s+)?[A-Z0-9][\w&.'-]*){0,2})"
        )
        for cand in re.finditer(at_for, s):
            first = cand.group(1).split()[0].lower()
            if first not in _GENERIC_ORG and not (t == "job" and "for" in cand.group(0)[:4]):
                m = cand
                break
    if m:
        names, end = [m.group(1)], m.end()
        more = re.compile(r"\s*(?:\bor\b|,)\s*@?\s*([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,2})")
        chain: list[tuple[str, int, bool]] = []  # (name, end, joined by "or")
        while (alt := more.match(s, end)) is not None:
            end = alt.end()
            chain.append((alt.group(1), end, " or " in f" {alt.group(0).lower()} "))
        # "Stripe, Plaid or Brex" is a list; "Google, DROP TABLE pages" isn't.
        last_or = max((i for i, c in enumerate(chain) if c[2]), default=-1)
        names += [c[0] for c in chain[: last_or + 1]]
        end = chain[last_or][1] if last_or >= 0 else m.end()
        q.companies = [c for c in (n.company(x, from_query=True) for x in names) if c]
        q.company = q.companies[0] if q.companies else None
        if q.company:
            q.company_from = "text"
        if len(q.companies) < 2:
            q.companies = []  # one company: `company` says it all
        s = _cut(s, (m.start(), end))
    # Events and places: "at MIT" is where.
    if t in ("event", "place") and not q.locations:
        venue = re.search(r"\bat\s+([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,3})", s)
        if venue:
            q.locations = n.split_locations(venue.group(1))
            s = _cut(s, venue.span())

    # Locations: "in X", "near X", "based in X", "around X" (not for papers/products).
    if t in _LOC_TYPES:
        m = re.search(
            r"\b(?:based in|in|near|around)\s+(?!me\b)(.+?)(?=\s+(?:at|for|under|over|with|"
            r"who|that|open|not|near|this|next)\b|$)",
            s,
            re.I,
        )
        if m:
            q.locations += [x for x in n.split_locations(m.group(1)) if x not in q.locations]
            s = _cut(s, m.span())

    if t in ("person", "job"):
        q.seniority = n.seniority(s)
        head_of = re.search(r"\b(head|vp|director|chief)\s+of\s+([\w&-]+(?:\s+[\w&-]+)?)", s, re.I)
        if head_of:
            q.roles = [n.role(head_of.group(0))]
            s = _cut(s, head_of.span())
        rest = _SENIORITY_STRIP.sub(" ", s)
        rest = _FILLER.sub(" ", rest)
        rest = " ".join(rest.replace("?", " ").split())
        if q.company is None and rest and known_companies:
            m_end = _ROLE_END.search(rest)
            role_part = rest[: m_end.start()].strip() if m_end else rest
            words = role_part.split()
            for size in (3, 2, 1):
                if size >= len(words):
                    continue
                group = " ".join(words[:size])
                key = n.company_key(group)
                remaining = " ".join(words[size:])
                if key in known_companies and n.has_role_noun(remaining):
                    q.company = known_companies[key]
                    q.company_from = "known"
                    rest = " ".join(rest.split()[size:])
                    break
        if q.company is None and rest:
            m_end = _ROLE_END.search(rest)
            role_part = rest[: m_end.start()].strip() if m_end else rest
            words = role_part.split()
            collected: list[str] = []
            for w in words[:3]:
                wl = w.lower()
                starts_upper = bool(w) and w[0].isupper()
                is_acronym = w.isupper() and 2 <= len(w) <= 5
                if (
                    (starts_upper or is_acronym)
                    and wl not in ROLE_MODIFIERS
                    and wl not in _GENERIC_ORG
                    and not n.has_role_noun(w)
                ):
                    collected.append(w)
                else:
                    break
            remaining = " ".join(words[len(collected) :])
            if collected and n.has_role_noun(remaining):
                q.company = n.company(" ".join(collected), from_query=True)
                if q.company:
                    q.company_from = "position"
                    rest = " ".join(rest.split()[len(collected) :])
        roles, q.topic = _roles_and_topic(rest)
        q.roles = q.roles or roles
        q.terms = _tidy(rest)
    else:
        q.terms = _tidy(re.sub(r"\b(find|list|show|me|some|the|a)\b", " ", s, flags=re.I))

    for key, val in (filters or {}).items():  # explicit filters always win
        if val in (None, "", []):
            continue
        val = _filter_value(key, val)  # unknown name or wrong kind -> BadFilter (422)
        if key == "company":
            val = n.company(val, from_query=True)
            q.company_from = "filter"
        elif key == "companies":
            val = [c for c in (n.company(x, from_query=True) for x in val) if c]
        elif key == "roles":
            val = [r for r in (n.role(x) for x in val) if r]
        elif key in ("locations", "exclude_locations"):
            val = [loc for loc in (n.location(x) for x in val) if loc]
        setattr(q, key, val)
    return q

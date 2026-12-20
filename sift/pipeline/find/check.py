"""Does a record match the question? Hard constraints (company, role, price,
dates, current, exclusions) decide; soft ones (location, seniority, remote,
topic, role_detail) only affect confidence. Each result keeps the evidence it
was matched on. `soft` turns hard keys soft (run.py does this for a key that
rejects every record, so one bad parse can't empty the table)."""

from __future__ import annotations

import re

from sift.pipeline.find import normalize as n
from sift.pipeline.find.parse import FindQuery
from sift.pipeline.find.records import looks_like_name
from sift.pipeline.verticals.urls import article_like, store_like

HARD = ("kind", "subject", "company", "role", "price", "date", "current", "not_excluded")
SOFT = ("location", "seniority", "remote", "topic", "role_detail", "role_in_title")
RELAXABLE = ("company", "role", "subject")  # guesses; price/dates/exclusions are explicit
# Words that describe a product without saying what it is.
_PRODUCT_FILLER = {
    "used",
    "new",
    "refurbished",
    "cheap",
    "cheapest",
    "best",
    "buy",
    "sale",
    "deal",
    "deals",
    "second",
    "hand",
    "secondhand",
    "like",
    "good",
    "top",
    "affordable",
    "budget",
    "price",
}
# Profile pages: a one-word handle is fine as a name there ("swatinem" on GitHub).
_PROFILE_URL = re.compile(
    r"linkedin\.com/in/|crunchbase\.com/person/|orcid\.org/\d|"
    r"(?:github|gitlab|x|twitter|mastodon\.social)\.com/@?[\w-]+/?$",
    re.I,
)
_JOB_BOARD = re.compile(
    r"^\s*(?:jobs|careers|vacancies|openings|job openings)\s+(?:at|in|with)\b|"
    r"^\s*\d[\d,]*\+?\s+\w.*\bjobs?\b|\bjobs? in [A-Z][\w ]+$|^\s*\w+ jobs$",
    re.I,
)
_FORMER = r"(?:\bformer(?:ly)?\b|\bex-|\bpreviously\b|\bpast\b|\bretired\b)"


def _contains(hay: str, needle: str) -> bool:
    """Whole-word, accent- and case-insensitive containment."""
    pattern = rf"(?<![a-z0-9]){re.escape(n.fold(needle))}(?![a-z0-9])"
    return re.search(pattern, n.fold(hay)) is not None


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", n.fold(s))


def company_matches(asked: str, rec: dict, hay: str) -> bool:
    """Whole words only: "Meta" matches "Meta" and "Meta Platforms", never
    "MetaMask"; "Apple" never "Applebee's"."""
    want = _words(n.company(asked) or asked)
    own = _words(n.company(rec.get("company") or rec.get("brand") or "") or "")
    if want and own[: len(want)] == want:
        return True
    return _contains(hay, asked)


def is_former(q: FindQuery, rec: dict, hay: str) -> bool:
    """Former only when the title says so, or "former"/"ex-" sits right before
    the asked company. "Previously at Google" doesn't make a Shopify engineer former."""
    if re.match(rf"\s*{_FORMER}", n.fold(rec.get("title") or "")):
        return True
    for c in q.companies or ([q.company] if q.company else []):
        pattern = rf"{_FORMER}\W*(?:\w+\W+){{0,3}}?{re.escape(n.fold(c))}(?![a-z0-9])"
        if re.search(pattern, n.fold(hay)):
            return True
    return False


def is_person(rec: dict) -> bool:
    """A person record names a person: "Ryan Zizzo", or any name on a profile
    page. Not "Most popular Rust libraries" or "Founder Groups Toronto | Meetup"."""
    name = (rec.get("name") or "").strip()
    if not name:
        return False
    if looks_like_name(re.sub(r"[,(].*$", "", name).strip()):  # "Jane Doe, PhD"
        return True
    url = rec.get("profile_url") or rec.get("_url") or ""
    return bool(_PROFILE_URL.search(url)) and len(name.split()) <= 4 and "|" not in name


# Titles of articles about products, not products: "List of mechanical keyboards",
# "The 4 Best Budget Mechanical Keyboards", "Focus bikes review", "X vs Y".
_ARTICLE_TITLE = re.compile(
    r"^(?:the\s+)?(?:\d+\s+)?(?:best|top)\b|^(?:list|history|types|comparison) of\b|"
    r"\breviews?\b|\bvs\.?\b|\bbuying guide\b|\bfor sale in\b|^home ?page$",
    re.I,
)


_STORE_TAIL = re.compile(r"\s+[-|–:]\s+.*$|^[\w.-]+\.(?:com|ca|co\.uk|de|fr)\s*:\s*", re.I)


def is_category(name: str, terms: str) -> bool:
    """A store's category page: "Laptops - Costco", "Amazon.com: Headphones",
    "Laptops & Notebook Computers". Its name is only the asked words (plus filler),
    in the plural or with a store name; "Bike" alone may be a real product."""
    core = _STORE_TAIL.sub("", _STORE_TAIL.sub("", name)).strip()
    words = [w for w in _words(core) if w not in n._STOP and w not in _PRODUCT_FILLER]
    asked = {n.stem(w) for w in _words(terms) + ["computer", "notebook", "all", "shop"]}
    if not words or not all(n.stem(w) in asked for w in words):
        return False
    plural = n.singular(words[-1]) != words[-1]
    return plural or core != name.strip()


def is_product(rec: dict) -> bool:
    """A product, not an article about products: it has a price, or came from
    the page's product markup, or sits on a store page; and isn't titled like an article."""
    name = rec.get("name") or ""
    if not name or _ARTICLE_TITLE.search(name):
        return False
    url = rec.get("url") or rec.get("_url") or ""
    if rec.get("price") is not None or rec.get("_structured"):
        return True
    return store_like(url) and not article_like(url)


def product_noun(terms: str) -> str | None:
    """What the product is: the last real word before "with/for/...":
    "used road bikes" -> "bikes"; "e-readers with physical buttons" -> "e-readers"."""
    head = re.split(r"\b(?:with|for|that|under|from|in|without)\b", terms, maxsplit=1)[0]
    words = [w for w in re.findall(r"[\w-]+", head.lower()) if w not in _PRODUCT_FILLER]
    words = [w for w in words if not w.isdigit()]
    return words[-1] if words else None


def check(
    q: FindQuery, rec: dict, soft: frozenset[str] = frozenset()
) -> tuple[bool, dict[str, bool | None], str | None]:
    hay = " · ".join(str(v) for k, v in rec.items() if isinstance(v, str) and k != "_url")
    matched: dict[str, bool | None] = {}
    hits: list[str] = []

    if q.type == "person" and not is_person(rec):
        matched["kind"] = False
    if q.type == "product" and (not is_product(rec) or is_category(rec.get("name") or "", q.terms)):
        matched["kind"] = False
    if q.type == "job" and _JOB_BOARD.search(rec.get("title") or ""):
        matched["kind"] = False  # "Jobs at Sony Music": a board, not a job
    if q.type == "event" and (noun := product_noun(q.terms)):
        matched["subject"] = n.has_words(hay, noun)  # soft for events (see SOFT)
    if q.type == "product" and (noun := product_noun(q.terms)):
        # "used road bikes" never returns a toddler jacket from the same listing page.
        matched["subject"] = n.has_words(hay, noun)

    companies = q.companies or ([q.company] if q.company else [])
    if companies:
        found = next((c for c in companies if company_matches(c, rec, hay)), None)
        matched["company"] = found is not None
        if found:
            hits.append(found)
    if q.roles:
        exact = next((r for r in q.roles if n.has_role_words(hay, n.synonyms(r)[0])), None)
        loose = exact or next(
            (s for r in q.roles for s in n.synonyms(r)[1:] if n.has_role_words(hay, s)), None
        )
        matched["role"] = loose is not None
        if q.type == "job" and loose and rec.get("title"):
            title = str(rec["title"])
            matched["role_in_title"] = any(
                n.has_role_words(title, s) for r in q.roles for s in n.synonyms(r)
            )
        in_family = any(n.synonyms(r)[0] in fam for r in q.roles for fam in n.ROLE_FAMILIES)
        if loose and not exact and not in_family:
            # Matched only through the head noun's family ("python developer" ->
            # "software engineer"): keep it, but the detail wasn't confirmed.
            matched["role_detail"] = False
        if loose:
            hits.append(loose if not exact else n.synonyms(exact)[0])
    if q.seniority:
        matched["seniority"] = n.seniority(hay) == q.seniority
    if q.locations:
        # Not the name: "Linda Lyon" isn't in Lyon.
        where = " · ".join(
            str(v) for k, v in rec.items() if isinstance(v, str) and k not in ("_url", "name")
        )
        matched["location"] = any(_contains(where, loc.split(",")[0]) for loc in q.locations)
    if q.remote:
        matched["remote"] = bool(rec.get("remote")) or _contains(hay, "remote")
    if q.topic:
        words = [w for w in _words(q.topic) if len(w) > 2]
        got = sum(n.has_words(hay, w) for w in words)
        matched["topic"] = got * 2 >= len(words) if words else None
    if q.price_min is not None or q.price_max is not None:
        price = rec.get("salary") if q.type == "job" else rec.get("price")
        cur = rec.get("currency")
        if price is not None and q.currency and cur and cur.upper() != q.currency:
            price = n.convert(price, cur, q.currency)  # $ price vs "under €800"
        if price is None:
            matched["price"] = None  # unknown, or a currency without a rate
        else:
            matched["price"] = (q.price_min is None or price >= q.price_min) and (
                q.price_max is None or price <= q.price_max
            )
    if q.date_from and q.date_to:
        when = rec.get("start_date") or rec.get("posted")
        year = rec.get("year")
        if when:
            day = str(when)[:10]  # "2027-01-31T18:00" is still Jan 31
            matched["date"] = q.date_from.isoformat() <= day <= q.date_to.isoformat()
        elif year:
            matched["date"] = q.date_from.year <= year <= q.date_to.year
        else:
            matched["date"] = None
    if q.type in ("person", "job") and not q.include_former and is_former(q, rec, hay):
        matched["current"] = False
    if q.exclude or q.exclude_locations:
        matched["not_excluded"] = not any(
            _contains(hay, x.split(",")[0]) for x in q.exclude + q.exclude_locations
        )

    soft = soft | ({"subject"} if q.type == "event" else set())
    ok = all(matched[k] is not False for k in HARD if k in matched and k not in soft)
    evidence = None
    for piece in re.split(r"\s+·\s+|(?<=[.!?])\s+", hay):
        if hits and all(n.has_words(piece, h) for h in hits):
            evidence = piece[:240]
            break
    return ok, matched, evidence or (hay.split(" · ")[0][:240] if hay else None)

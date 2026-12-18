"""Normalizers: many spellings in, one standard value out. Used on both sides:
the user's question ("@tesla", "sr", "SF") and the fields read from pages
("Tesla, Inc.", "Sr.", "San Francisco Bay Area"). Alias tables are plain dicts
so they're easy to extend."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta

# --------------------------------------------------------------------- text


def fold(s: str) -> str:
    """Lowercase ASCII without accents: for comparing, never for display."""
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def text(v) -> str | None:
    if v is None:
        return None
    s = " ".join(str(v).split())
    return s or None


# ------------------------------------------------------------------ company

COMPANY_ALIASES = {  # folded key -> display name (extend freely)
    "tesla motors": "Tesla",
    "tsla": "Tesla",
    "alphabet": "Google",
    "meta platforms": "Meta",
    "amazon web services": "AWS",
}
_COMPANY_SUFFIX = re.compile(
    r"[,\s]+(inc\.?|incorporated|llc|l\.l\.c\.|ltd\.?|limited|corp\.?|corporation|co\.?|"
    r"gmbh|ag|s\.a\.s?\.?|sa|plc|b\.?v\.?|oy|ab|pty\.?\s*ltd\.?|k\.k\.)$",
    re.I,
)


def company(v, *, from_query: bool = False) -> str | None:
    """ "@tesla", "at Tesla", "Tesla, Inc.", "TESLA | Careers" -> "Tesla"."""
    s = text(v)
    if not s:
        return None
    s = re.sub(r"^(@|at\s+|for\s+)", "", s, flags=re.I).strip()
    s = re.split(r"\s+[|•·]\s+|\s+\(", s)[0].strip()
    for _ in range(2):
        s = _COMPANY_SUFFIX.sub("", s).strip(" ,.")
    if not s:
        return None
    alias = COMPANY_ALIASES.get(fold(s))
    if alias:
        return alias
    if s.islower():
        return s.title()  # "@shopify" (or a lowercase page value): show "Shopify"
    return s


def company_key(v) -> str:
    """For matching only: "Tesla, Inc." and "tesla" give the same key."""
    c = company(v) or ""
    return re.sub(r"[^a-z0-9]", "", fold(c))


# --------------------------------------------------------------------- role

ROLE_ABBREV = {
    "sr": "Senior",
    "sr.": "Senior",
    "snr": "Senior",
    "jr": "Junior",
    "jr.": "Junior",
    "swe": "Software Engineer",
    "sde": "Software Engineer",
    "dev": "Developer",
    "eng": "Engineer",
    "mgr": "Manager",
    "dir": "Director",
    "vp": "VP",
    "pm": "Product Manager",
    "ta": "Talent Acquisition",
    "hr": "HR",
    "ml": "Machine Learning",
    "ai": "AI",
    "ux": "UX",
    "ui": "UI",
    "qa": "QA",
    "sre": "Site Reliability Engineer",
    "devops": "DevOps",
    "rn": "Registered Nurse",
    "cto": "CTO",
    "ceo": "CEO",
    "cfo": "CFO",
    "coo": "COO",
}
# Families: searching one member searches all (extend freely).
ROLE_FAMILIES: list[list[str]] = [
    ["recruiter", "talent acquisition", "sourcer", "technical recruiter", "talent partner"],
    ["software engineer", "software developer", "developer", "programmer"],
    ["backend engineer", "backend developer", "back-end engineer"],
    ["frontend engineer", "frontend developer", "front-end engineer"],
    ["data scientist", "machine learning engineer", "ml engineer"],
    ["data analyst", "business analyst", "analytics analyst"],
    ["product manager", "product owner"],
    ["designer", "product designer", "ux designer", "ui designer"],
    ["nurse", "registered nurse", "nurse practitioner"],
    ["nurse manager", "nursing manager", "head nurse"],
    ["teacher", "instructor", "lecturer"],
    ["researcher", "research scientist", "postdoc", "postdoctoral researcher"],
    ["journalist", "reporter", "correspondent"],
    ["data journalist", "data reporter"],
    ["founder", "co-founder", "cofounder"],
    ["maintainer", "core developer", "core contributor"],
    ["electrician", "apprentice electrician", "electrical apprentice"],
    ["account executive", "sales representative", "business development"],
    ["marketing manager", "growth manager", "brand manager"],
]
SENIORITY_WORDS = {
    "intern": "Intern",
    "internship": "Intern",
    "junior": "Junior",
    "entry level": "Junior",
    "entry-level": "Junior",
    "mid": "Mid",
    "senior": "Senior",
    "staff": "Staff",
    "principal": "Principal",
    "lead": "Lead",
    "head": "Head",
    "director": "Director",
    "vp": "VP",
    "chief": "C-level",
}
_SENIORITY_RE = re.compile(
    r"\b(intern(?:ship)?|junior|jr\.?|entry[- ]level|mid|senior|sr\.?|snr|staff|"
    r"principal|lead|head|director|vp|chief)\b",
    re.I,
)
_IRREGULAR_PLURALS = {"people": "person", "women": "woman", "men": "man", "staff": "staff"}


def singular(word: str) -> str:
    w = word.lower()
    if w in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[w]
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ses", "xes", "ches", "shes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def role(v) -> str | None:
    """ "sr recruiters" -> "Senior Recruiter"; "SWE" -> "Software Engineer"."""
    s = text(v)
    if not s:
        return None
    words = []
    for w in s.split():
        key = w.lower().strip(",")
        words.append(ROLE_ABBREV.get(key, w))
    words = " ".join(words).split()  # "SWE" -> "Software Engineer" is two words
    if words:
        last = words[-1]
        if last.islower() or last.istitle():
            words[-1] = singular(last)
    small = {"of", "and", "for", "the", "in", "at", "to"}
    return " ".join(
        w if not w.islower() or (i and w in small) else w.capitalize() for i, w in enumerate(words)
    )


def seniority(v) -> str | None:
    m = _SENIORITY_RE.search(text(v) or "")
    if not m:
        return None
    word = m.group(1).lower().rstrip(".")
    word = {"jr": "junior", "sr": "senior", "snr": "senior"}.get(word, word)
    return SENIORITY_WORDS.get(word.replace("-", " "), word.title())


def synonyms(r: str) -> list[str]:
    """All lowercase search wordings for a role (its family, or itself)."""
    base = fold(role(r) or r)
    base = _SENIORITY_RE.sub("", base).strip()
    for family in ROLE_FAMILIES:
        if base in family or singular(base) in family:
            return [base] + [m for m in family if m != base]
    return [base]


# ----------------------------------------------------------------- location

LOCATION_ALIASES = {
    "sf": "San Francisco",
    "san fran": "San Francisco",
    "bay area": "San Francisco Bay Area",
    "nyc": "New York City",
    "ny": "New York",
    "la": "Los Angeles",
    "dc": "Washington, DC",
    "uk": "United Kingdom",
    "us": "United States",
    "usa": "United States",
    "mtl": "Montreal",
    "montréal": "Montreal",
    "remote": "Remote",
}


def location(v) -> str | None:
    s = text(v)
    if not s:
        return None
    s = s.strip(" ,.")
    alias = LOCATION_ALIASES.get(s.lower())
    if alias:
        return alias
    return s.title() if s.islower() else s


# -------------------------------------------------------------------- money

_SYMBOLS = {
    "$": "USD",
    "us$": "USD",
    "ca$": "CAD",
    "c$": "CAD",
    "au$": "AUD",
    "a$": "AUD",
    "£": "GBP",
    "€": "EUR",
    "¥": "JPY",
}
_MONEY_RE = re.compile(
    r"(?P<cur>US\$|CA\$|C\$|AU\$|A\$|\$|£|€|¥)?\s*"
    r"(?P<num>\d{1,3}(?:[,\s]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<mult>[kKmM])?\b\s*(?P<code>USD|CAD|EUR|GBP|AUD|JPY|CHF)?",
)


def money(v) -> tuple[float, str | None] | None:
    """ "$1.2k" -> (1200.0, "USD"); "800 €" -> (800.0, "EUR"); 49.5 -> (49.5, None)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v), None
    s = text(v)
    if not s:
        return None
    m = _MONEY_RE.search(s.replace("\u202f", " "))
    if not m:
        return None
    amount = float(re.sub(r"[,\s]", "", m.group("num")))
    mult = (m.group("mult") or "").lower()
    amount *= 1000 if mult == "k" else 1_000_000 if mult == "m" else 1
    cur = m.group("code") or _SYMBOLS.get((m.group("cur") or "").lower())
    if cur is None and "€" in s:
        cur = "EUR"
    return amount, cur


def currency(v) -> str | None:
    s = text(v)
    if not s:
        return None
    return _SYMBOLS.get(s.lower(), s.upper() if len(s) == 3 else None)


# -------------------------------------------------------------------- dates

_MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        start=1,
    )
}
_MONTH_RE = re.compile(r"\b(" + "|".join(_MONTHS) + r")\b(?:\s+(\d{4}))?", re.I)


def _month_end(y: int, m: int) -> date:
    return date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def date_range(s: str, today: date | None = None) -> tuple[date, date, str] | None:
    """A date range named in text, plus the exact words matched:
    "next month", "this week", "in 2027", "march 2027", "this year"."""
    today = today or date.today()
    low = s.lower()
    rel = re.search(r"\b(this|next|last)\s+(week|month|year)\b", low)
    if rel:
        which, unit = rel.groups()
        shift = {"this": 0, "next": 1, "last": -1}[which]
        if unit == "week":
            start = today - timedelta(days=today.weekday()) + timedelta(weeks=shift)
            return start, start + timedelta(days=6), rel.group(0)
        if unit == "month":
            y, m = divmod(today.year * 12 + today.month - 1 + shift, 12)
            return date(y, m + 1, 1), _month_end(y, m + 1), rel.group(0)
        y = today.year + shift
        return date(y, 1, 1), date(y, 12, 31), rel.group(0)
    mon = _MONTH_RE.search(low)
    if mon:
        m = _MONTHS[mon.group(1).lower()]
        y = int(mon.group(2)) if mon.group(2) else today.year + (m < today.month)
        return date(y, m, 1), _month_end(y, m), mon.group(0)
    yr = re.search(r"\b(?:in\s+)?((?:19|20)\d{2})\b", low)
    if yr:
        y = int(yr.group(1))
        return date(y, 1, 1), date(y, 12, 31), yr.group(0)
    return None


def iso_date(v) -> str | None:
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = text(v)
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return m.group(0)
    m = re.match(r"(\d{4})-(\d{2})$", s)
    return f"{m.group(0)}-01" if m else None


def year_of(v) -> int | None:
    if isinstance(v, (date, datetime)):
        return v.year
    m = re.search(r"\b(1[89]\d{2}|20\d{2})\b", str(v or ""))
    return int(m.group(1)) if m else None


# ----------------------------------------------------------- whole records


def value(kind: str, v):
    """Normalize one field value by its kind; None if empty or unreadable."""
    if v is None or v == "" or v == []:
        return None
    if kind == "company":
        return company(v)
    if kind == "role":
        return role(v)
    if kind == "location":
        return location(v)
    if kind == "money":
        found = money(v)
        return found[0] if found else None
    if kind == "currency":
        return currency(v)
    if kind == "date":
        return iso_date(v)
    if kind == "year":
        return year_of(v)
    if kind == "int":
        try:
            return int(float(str(v).replace(",", "")))
        except ValueError:
            return None
    if kind == "float":
        try:
            return round(float(str(v).replace(",", "")), 4)
        except ValueError:
            return None
    if kind == "bool":
        return bool(v) if not isinstance(v, str) else v.lower() in ("true", "yes", "1")
    if kind == "list":
        items = v if isinstance(v, list) else re.split(r"\s*[,;]\s*", str(v))
        out = [text(i) for i in items if text(i)]
        return out or None
    return text(v)

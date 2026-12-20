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
    [
        "recruiter",
        "talent acquisition",
        "sourcer",
        "technical recruiter",
        "talent partner",
        "recruiting",
    ],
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
    "apprentice": "Apprentice",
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
    r"\b(intern(?:ship)?s?|apprentice(?:ship)?s?|junior|jr\.?|entry[- ]level|mid|"
    r"senior|sr\.?|snr|staff|principal|lead|head|director|vp|chief)\b",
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


def role(v, *, singular_last: bool = True) -> str | None:
    """ "sr recruiters" -> "Senior Recruiter"; "SWE" -> "Software Engineer"."""
    s = text(v)
    if not s:
        return None
    words = []
    for w in s.split():
        key = w.lower().strip(",")
        words.append(ROLE_ABBREV.get(key, w))
    words = " ".join(words).split()  # "SWE" -> "Software Engineer" is two words
    if words and singular_last:
        last = words[-1]
        if re.fullmatch(r"[A-Za-z]+", last) and (last.islower() or last.istitle()):
            words[-1] = singular(last)
        elif re.fullmatch(r"[A-Z]{2,}s", last):  # "CTOs" -> "CTO"
            words[-1] = last[:-1]
    small = {"of", "and", "for", "the", "in", "at", "to"}
    return " ".join(
        w if not w.islower() or (i and w in small) else w.capitalize() for i, w in enumerate(words)
    )


def seniority(v) -> str | None:
    m = _SENIORITY_RE.search(text(v) or "")
    if not m:
        return None
    word = m.group(1).lower().rstrip(".")
    for base in ("intern", "apprentice"):  # internships -> intern
        if word.startswith(base):
            word = base
    word = {"jr": "junior", "sr": "senior", "snr": "senior"}.get(word, word)
    return SENIORITY_WORDS.get(word.replace("-", " "), word.title())


def synonyms(r: str) -> list[str]:
    """All lowercase search wordings for a role (its family, or itself)."""
    base = fold(role(r) or r)
    base = _SENIORITY_RE.sub("", base).strip()
    for family in ROLE_FAMILIES:
        if base in family or singular(base) in family:
            return [base] + [m for m in family if m != base]
    # "python developer" isn't a family member, but its head noun is: the
    # family is a looser fallback (check.py marks such a match role_detail=False).
    words = base.split()
    for i in range(1, len(words)):
        head = " ".join(words[i:])
        for family in ROLE_FAMILIES:
            if head in family:
                return [base] + [m for m in family if m != base]
    return [base]


# Job nouns that mark a question as a people search even when no role family
# lists them ("engineers at Apple", "CTOs of fintech startups", "doctors").
ROLE_NOUNS = (
    "engineer",
    "developer",
    "programmer",
    "designer",
    "manager",
    "director",
    "founder",
    "cofounder",
    "co-founder",
    "ceo",
    "cto",
    "cfo",
    "coo",
    "cmo",
    "vp",
    "president",
    "executive",
    "officer",
    "lawyer",
    "attorney",
    "doctor",
    "physician",
    "surgeon",
    "nurse",
    "pharmacist",
    "dentist",
    "therapist",
    "teacher",
    "professor",
    "lecturer",
    "researcher",
    "scientist",
    "analyst",
    "recruiter",
    "sourcer",
    "journalist",
    "reporter",
    "editor",
    "writer",
    "consultant",
    "accountant",
    "architect",
    "electrician",
    "plumber",
    "maintainer",
    "contributor",
    "investor",
    "specialist",
    "coordinator",
    "administrator",
    "technician",
    "economist",
    "photographer",
    "marketer",
    "salesperson",
    "advisor",
    "adviser",
    "partner",
)
_ROLE_NOUN_RE = re.compile(r"\b(?:" + "|".join(map(re.escape, ROLE_NOUNS)) + r")s?\b", re.I)


def has_role_noun(s: str) -> bool:
    return _ROLE_NOUN_RE.search(s) is not None


# ------------------------------------------------------------ word matching

_STOP = {"of", "and", "the", "&", "a", "an", "for", "in", "at", "to"}
_SUFFIXES = ("ings", "ing", "ers", "er", "ists", "ist", "isms", "ism", "es", "s")


def stem(word: str) -> str:
    """Crude stem for matching only: recruiters/recruiting/recruiter -> recruit."""
    w = fold(word)
    for suf in _SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def has_words(hay: str, phrase: str) -> bool:
    """Every content word of `phrase` appears in `hay`, in any order, in any
    common form: "university recruiter" matches "Recruiters, University Programs"."""
    words = [w for w in re.findall(r"[a-z0-9+#]+", fold(phrase)) if w not in _STOP]
    if not words:
        return False
    low = fold(hay)
    return all(
        re.search(rf"(?<![a-z0-9]){re.escape(stem(w))}[a-z]{{0,5}}(?![a-z0-9])", low) for w in words
    )


def has_role_words(hay: str, phrase: str) -> bool:
    """Like has_words, but strict: each content word of `phrase` must appear as
    itself, its plural or its possessive. No stemming: "programmer" doesn't
    match "Programme", "developer" doesn't match "Development"."""
    words = [w for w in re.findall(r"[a-z0-9+#]+", fold(phrase)) if w not in _STOP]
    if not words:
        return False
    low = fold(hay)
    for w in words:
        base = singular(w)  # "engineers" in the question -> "engineer"
        forms = [re.escape(base) + r"(?:s|es|'s|s')?"]
        if base.endswith("y") and len(base) > 2:
            forms.append(re.escape(base[:-1]) + "ies")  # "company" -> "companies"
        if not re.search(rf"(?<![a-z0-9])(?:{'|'.join(forms)})(?![a-z0-9])", low):
            return False
    return True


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


# The second half of "City, Region": kept with the city, not a second place.
REGIONS = {
    "france",
    "germany",
    "spain",
    "italy",
    "portugal",
    "netherlands",
    "belgium",
    "switzerland",
    "austria",
    "ireland",
    "uk",
    "united kingdom",
    "england",
    "scotland",
    "usa",
    "us",
    "united states",
    "canada",
    "mexico",
    "brazil",
    "argentina",
    "japan",
    "china",
    "india",
    "korea",
    "south korea",
    "australia",
    "new zealand",
    "kenya",
    "nigeria",
    "south africa",
    "egypt",
    "poland",
    "sweden",
    "norway",
    "denmark",
    "finland",
    "singapore",
    "vietnam",
    "thailand",
    "indonesia",
    "philippines",
    "ontario",
    "quebec",
    "british columbia",
    "alberta",
    "california",
    "texas",
    "new york",
    "florida",
    "washington",
    "massachusetts",
    "illinois",
    "bavaria",
}


def split_locations(s: str) -> list[str]:
    """ "montreal or toronto" -> 2; "Paris, France" -> 1; "New York, NY" -> 1."""
    out: list[str] = []
    for chunk in re.split(r"\s*(?:/|\bor\b|\band\b)\s*", s):
        for part in chunk.split(","):
            part = re.sub(r"^(?:in|near|around)\s+", "", part.strip(), flags=re.I)
            if not part:
                continue
            is_region = part.lower() in REGIONS or re.fullmatch(r"[A-Z]{2}", part)
            if out and is_region and "," not in out[-1]:
                out[-1] = f"{out[-1]}, {part}"
            else:
                out.append(part)
    seen: list[str] = []
    for loc in (location(p) for p in out):
        if loc and loc not in seen:
            seen.append(loc)
    return seen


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
    r"(?P<mult>[kKmM])?\b\s*(?:(?P<code>(?i:USD|CAD|EUR|GBP|AUD|JPY|CHF))\b)?",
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
    cur = (m.group("code") or "").upper() or _SYMBOLS.get((m.group("cur") or "").lower())
    if cur is None and "€" in s:
        cur = "EUR"
    return amount, cur


# Rough rates to USD, for "under €800" vs a price in dollars. Approximate on
# purpose: good enough to drop a $2,000 bike, not for accounting.
FX_TO_USD = {
    "USD": 1.0,
    "EUR": 1.08,
    "GBP": 1.27,
    "CAD": 0.73,
    "AUD": 0.66,
    "JPY": 0.0067,
    "CHF": 1.13,
    "SEK": 0.095,
    "NOK": 0.094,
    "DKK": 0.145,
    "INR": 0.012,
    "CNY": 0.14,
    "KRW": 0.00073,
    "MXN": 0.055,
    "BRL": 0.19,
}


def convert(amount: float, src: str | None, dst: str | None) -> float | None:
    """amount in `src` expressed in `dst`, or None when either rate is unknown."""
    if not src or not dst:
        return None
    a, b = FX_TO_USD.get(src.upper()), FX_TO_USD.get(dst.upper())
    return None if a is None or b is None else amount * a / b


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
    wk = re.search(r"\b(this|next)\s+weekend\b", low)
    if wk:
        sat = today + timedelta(days=(5 - today.weekday()) % 7)
        if wk.group(1) == "next":
            sat += timedelta(weeks=1)
        return sat, sat + timedelta(days=1), wk.group(0)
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
        return role(v, singular_last=False)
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

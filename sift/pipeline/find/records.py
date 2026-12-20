"""Search results and schema.org JSON-LD -> records (plain dicts with the
type's field names). Private keys start with "_": _url, _text (title+snippet,
for matching and evidence), _sources, _structured (fields came from the page's
own markup, the most trustworthy kind)."""

from __future__ import annotations

import re

from sift.pipeline.find import normalize as n
from sift.pipeline.find.types import EntityType
from sift.pipeline.structured import _first, _name, _objects, _product, _types
from sift.pipeline.verticals import (
    job_fields_from_title,
    people_fields,
    place_fields,
    shop_fields,
)
from sift.providers.base import Candidate

_SITE_SUFFIX = re.compile(
    r"\s+[|•·–—-]\s+(LinkedIn|GitHub|X|Twitter|Instagram.*|Crunchbase|YouTube|Indeed.*|"
    r"Glassdoor|Facebook|Medium|Eventbrite|Meetup)\s*$",
    re.I,
)
_NAME_TITLE = re.compile(r"^(?P<name>[^|–—\-:]{3,60}?)\s+[-–—|:]\s+(?P<rest>.+)$")
_ROLE_WORDS = re.compile(
    r"\b(recruiter|engineer|developer|manager|director|founder|designer|analyst|scientist|"
    r"nurse|teacher|journalist|reporter|officer|lead|head|intern|consultant|specialist|"
    r"inc|llc|ltd|team|careers|jobs|profile|maintainers?|contributors?|projects?|groups?|"
    r"community|foundation|librar(?:y|ies)|registry|official|blog|news|meetups?|list|top|"
    r"best|popular|startups?|companies|association|club|network)\b",
    re.I,
)
_NAME_PARTICLES = {"de", "da", "del", "der", "van", "von", "le", "la", "bin", "al", "di", "du"}
_AT_COMPANY = re.compile(r"(?:\bat\b|@)\s*([^|·,•()]+?)(?:\s*[|·,•(]|\s+-\s+|$)", re.I)


def clean_title(title: str) -> str:
    return _SITE_SUFFIX.sub("", title or "").strip()


def looks_like_name(s: str) -> bool:
    """ "Sarah Alvarez", "Jean-Luc de Vries"; not "Recruiter at Tesla"."""
    words = s.split()
    if not 2 <= len(words) <= 4 or any(ch.isdigit() for ch in s) or _ROLE_WORDS.search(s):
        return False
    return all(w[0].isupper() or w.lower() in _NAME_PARTICLES for w in words)


def company_in(text: str | None) -> str | None:
    """ "Senior Recruiter at Tesla", "Engineer @Shopify | ex-Amazon" -> the company."""
    m = _AT_COMPANY.search(text or "")
    return n.company(m.group(1)) if m else None


def from_candidate(t: EntityType, c: Candidate) -> dict:
    """One record from one search result (title, snippet, provider extras)."""
    title = clean_title(c.title)
    rec: dict = {"_url": c.url, "_text": f"{title} · {c.snippet or ''}", "_sources": [c.url]}
    if t.name == "person":
        f = people_fields(c)
        name, headline = f.get("name"), f.get("headline")
        m = _NAME_TITLE.match(title)
        if m and looks_like_name(m.group("name").strip()):
            name, headline = m.group("name").strip(), m.group("rest").strip()  # beats URL slugs
        rec.update(
            name=name,
            title=headline,
            company=f.get("company") or company_in(headline),
            location=f.get("location"),
            profile_url=c.url,
            platform=f.get("platform"),
        )
    elif t.name == "job":
        ats_job = (c.extra or {}).get("ats_job")
        if isinstance(ats_job, dict):
            rec.update(
                title=ats_job.get("title") or title,
                company=ats_job.get("company"),
                location=ats_job.get("location"),
                remote=ats_job.get("remote"),
                employment_type=ats_job.get("employment_type"),
                url=ats_job.get("url") or c.url,
                posted=ats_job.get("posted") or c.published,
            )
            rec["_text"] = " · ".join(
                str(x) for x in (ats_job.get("title") or title, ats_job.get("location")) if x
            )
            rec["_structured"] = True
        else:
            f = job_fields_from_title(c)
            rec.update(
                title=f.get("title") or title,
                company=f.get("company"),
                location=f.get("location"),
                remote=f.get("remote"),
                url=c.url,
                posted=c.published,
            )
    elif t.name == "product":
        f = shop_fields(c)
        rec.update(name=title, price=f.get("price"), currency=f.get("currency"), url=c.url)
    elif t.name == "place":
        f = place_fields(c)
        rec.update(
            name=title,
            address=f.get("address"),
            lat=f.get("lat"),
            lon=f.get("lon"),
            website=f.get("website"),
            phone=f.get("phone"),
            opening_hours=f.get("opening_hours"),
            url=c.url,
        )
    elif t.name == "event":
        rec.update(name=title, url=c.url)
        found = n.date_range(c.snippet or "")
        if found:
            rec["start_date"] = found[0]
    else:  # paper
        e = c.extra or {}
        rec.update(
            title=title,
            authors=e.get("authors"),
            venue=e.get("venue"),
            doi=e.get("doi"),
            cited_by=e.get("cited_by"),
            year=e.get("year") or (c.published.year if c.published else None),
            url=c.url,
        )
    return rec


def _address(v) -> str | None:
    v = _first(v)
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        parts = [
            v.get(k) for k in ("streetAddress", "addressLocality", "postalCode", "addressCountry")
        ]
        parts = [_name(p) if isinstance(p, dict) else p for p in parts]
        return ", ".join(str(p) for p in parts if p) or None
    return None


def _locality(v) -> str | None:
    v = _first(v)
    if isinstance(v, dict):
        addr = v.get("address") if "address" in v else v
        if isinstance(addr, dict):
            return addr.get("addressLocality") or _name(addr.get("addressRegion"))
        return v.get("name") if isinstance(v.get("name"), str) else _address(addr)
    return v if isinstance(v, str) else None


def _map(t: EntityType, node: dict) -> dict:
    """One schema.org node -> the type's fields."""
    if t.name == "person":
        return {
            "name": node.get("name"),
            "title": node.get("jobTitle"),
            "company": _name(node.get("worksFor")),
            "location": _locality(node.get("address") or node.get("homeLocation")),
            "profile_url": node.get("url"),
        }
    if t.name == "job":
        loc = _first(node.get("jobLocation")) or {}
        salary = node.get("baseSalary") or {}
        val = salary.get("value") if isinstance(salary, dict) else None
        amount = val.get("minValue") or val.get("value") if isinstance(val, dict) else val
        return {
            "title": node.get("title"),
            "company": _name(node.get("hiringOrganization")),
            "location": _locality(loc),
            "employment_type": _first(node.get("employmentType")),
            "remote": node.get("jobLocationType") == "TELECOMMUTE" or None,
            "salary": amount,
            "currency": salary.get("currency") if isinstance(salary, dict) else None,
            "posted": node.get("datePosted"),
            "url": node.get("url"),
        }
    if t.name == "product":
        return {**_product(node), "url": node.get("url")}
    if t.name == "place":
        geo = node.get("geo") or {}
        rating = node.get("aggregateRating") or {}
        hours = node.get("openingHours")
        geo = geo if isinstance(geo, dict) else {}
        return {
            "name": node.get("name"),
            "address": _address(node.get("address")),
            "phone": node.get("telephone"),
            "opening_hours": ", ".join(hours) if isinstance(hours, list) else hours,
            "rating": rating.get("ratingValue") if isinstance(rating, dict) else None,
            "website": node.get("url"),
            "lat": geo.get("latitude"),
            "lon": geo.get("longitude"),
        }
    if t.name == "event":
        loc = _first(node.get("location")) or {}
        return {
            "name": node.get("name"),
            "start_date": node.get("startDate"),
            "end_date": node.get("endDate"),
            "location": _locality(loc),
            "venue": loc.get("name") if isinstance(loc, dict) else None,
            "organizer": _name(node.get("organizer")),
            "url": node.get("url"),
        }
    authors = node.get("author") or []
    authors = authors if isinstance(authors, list) else [authors]
    return {
        "title": node.get("headline") or node.get("name"),
        "authors": [_name(a) for a in authors if _name(a)],
        "year": node.get("datePublished"),
        "venue": _name(node.get("isPartOf")),
        "url": node.get("url"),
    }


def from_jsonld(t: EntityType, html: str, page_url: str) -> list[dict]:
    """Every schema.org node on a page that describes this type, as records.
    One node: details of the page's own entity. Several: a listing page (each
    with its own url when the markup gives one)."""
    out = []
    for node in _objects(html):
        if not any(t.describes(s) for s in _types(node)):
            continue
        rec = {k: v for k, v in _map(t, node).items() if v not in (None, "", [])}
        if not rec:
            continue
        url_field = "profile_url" if t.name == "person" else "url"
        defaulted = url_field not in rec
        rec.setdefault(url_field, page_url)
        rec["_url"] = rec[url_field]
        if defaulted:
            rec["_url_from_page"] = True
        context = [node.get("category"), node.get("description")]  # "Road Bikes", ...
        rec["_text"] = " · ".join(
            [str(v) for v in rec.values() if isinstance(v, str)]
            + [c[:300] for c in context if isinstance(c, str)]
        )
        rec["_sources"] = [page_url]
        rec["_structured"] = True
        out.append(rec)
    if len(out) >= 2:
        # Several people / jobs / products on one page: the page URL isn't any
        # one record's own URL. Keep it as _url and in _sources, not as the field.
        url_field = "profile_url" if t.name == "person" else "url"
        for r in out:
            if r.pop("_url_from_page", False):
                r.pop(url_field, None)
    else:
        for r in out:
            r.pop("_url_from_page", None)
    return out


def normalize_record(t: EntityType, rec: dict) -> dict:
    """Normalize every field by its kind; keep private keys as they are."""
    out = {k: v for k, v in rec.items() if k.startswith("_")}
    for f in t.fields:
        out[f.name] = n.value(f.kind, rec.get(f.name))
    if t.name == "product" and out.get("currency") is None and isinstance(rec.get("price"), str):
        found = n.money(rec["price"])
        out["currency"] = found[1] if found else None
    return out

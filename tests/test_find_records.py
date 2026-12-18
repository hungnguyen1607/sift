import json
from datetime import UTC, datetime

from sift.pipeline.find.records import (
    company_in,
    from_candidate,
    from_jsonld,
    looks_like_name,
    normalize_record,
)
from sift.pipeline.find.types import TYPES
from sift.providers.base import Candidate


def _c(url, title, snippet="", **extra):
    return Candidate(url=url, title=title, snippet=snippet, source="x", extra=extra)


def test_person_name_from_title_beats_url_slug():
    c = _c(
        "https://www.linkedin.com/in/sarahyalvarez",
        "Sarah Alvarez - Senior Recruiter at Acme | LinkedIn",
    )
    rec = normalize_record(TYPES["person"], from_candidate(TYPES["person"], c))
    assert rec["name"] == "Sarah Alvarez"
    assert rec["title"] == "Senior Recruiter at Acme"
    assert rec["company"] == "Acme"


def test_looks_like_name():
    assert looks_like_name("Jean-Luc de Vries")
    assert not looks_like_name("Recruiter at Acme")
    assert not looks_like_name("Sarah")
    assert not looks_like_name("Team 2024 Update")


def test_company_in():
    assert company_in("Sr. Technical Recruiter @Acme | ex-Globex") == "Acme"
    assert company_in("Staff Engineer at Initech, Inc.") == "Initech"
    assert company_in("Independent consultant") is None


def test_paper_from_openalex_extras():
    c = Candidate(
        url="https://openalex.org/W1",
        title="Sleep and memory",
        snippet="",
        source="openalex",
        published=datetime(2025, 3, 1, tzinfo=UTC),
        extra={
            "authors": ["A. B", "C. D"],
            "doi": "10.1/x",
            "venue": "Nature",
            "cited_by": 12,
            "year": 2025,
        },
    )
    rec = normalize_record(TYPES["paper"], from_candidate(TYPES["paper"], c))
    assert (rec["year"], rec["doi"], rec["venue"], rec["cited_by"]) == (
        2025,
        "10.1/x",
        "Nature",
        12,
    )
    assert rec["authors"] == ["A. B", "C. D"]


def _ld(*nodes):
    return "".join(f'<script type="application/ld+json">{json.dumps(n)}</script>' for n in nodes)


def test_jsonld_event_any_site():
    html = _ld(
        {
            "@type": "MusicEvent",
            "name": "Jazz Night",
            "startDate": "2027-03-14T20:00",
            "location": {
                "@type": "Place",
                "name": "Blue Room",
                "address": {"addressLocality": "Berlin"},
            },
            "organizer": {"name": "Jazz Club"},
        }
    )
    [rec] = from_jsonld(TYPES["event"], html, "https://any-site.example/e/1")
    rec = normalize_record(TYPES["event"], rec)
    assert rec["name"] == "Jazz Night" and rec["start_date"] == "2027-03-14"
    assert rec["location"] == "Berlin" and rec["venue"] == "Blue Room"
    assert rec["url"] == "https://any-site.example/e/1" and rec["_structured"] is True


def test_jsonld_person_and_place_and_job():
    person = _ld(
        {
            "@type": "Person",
            "name": "Ada L",
            "jobTitle": "Sr. Engineer",
            "worksFor": {"name": "Initech Inc."},
        }
    )
    [p] = from_jsonld(TYPES["person"], person, "https://initech.example/team")
    p = normalize_record(TYPES["person"], p)
    assert (p["name"], p["title"], p["company"]) == ("Ada L", "Senior Engineer", "Initech")

    place = _ld(
        {
            "@type": "Bakery",
            "name": "Pan",
            "telephone": "+81 1",
            "address": {"streetAddress": "1-2", "addressLocality": "Osaka"},
            "aggregateRating": {"ratingValue": "4.6"},
        }
    )
    [pl] = from_jsonld(TYPES["place"], place, "https://pan.example")
    pl = normalize_record(TYPES["place"], pl)
    assert pl["address"] == "1-2, Osaka" and pl["rating"] == 4.6 and pl["phone"] == "+81 1"

    job = _ld(
        {
            "@type": "JobPosting",
            "title": "Data Analyst",
            "hiringOrganization": {"name": "Acme"},
            "jobLocationType": "TELECOMMUTE",
            "datePosted": "2026-12-01",
            "baseSalary": {"currency": "USD", "value": {"minValue": 70000}},
        }
    )
    [j] = from_jsonld(TYPES["job"], job, "https://jobs.example/1")
    j = normalize_record(TYPES["job"], j)
    assert (j["remote"], j["salary"], j["currency"], j["posted"]) == (
        True,
        70000.0,
        "USD",
        "2026-12-01",
    )


def test_jsonld_listing_page_gives_many():
    html = _ld(
        {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "item": {"@type": "Event", "name": "A", "url": "https://x.example/a"},
                },
                {
                    "@type": "ListItem",
                    "item": {"@type": "Event", "name": "B", "url": "https://x.example/b"},
                },
            ],
        }
    )
    recs = from_jsonld(TYPES["event"], html, "https://x.example/list")
    assert sorted(r["url"] for r in recs) == ["https://x.example/a", "https://x.example/b"]


def test_normalized_record_has_every_field():
    rec = normalize_record(TYPES["product"], {"name": "Bike", "price": "€750"})
    assert set(TYPES["product"].field_names()) <= set(rec)
    assert rec["price"] == 750.0 and rec["currency"] == "EUR" and rec["brand"] is None

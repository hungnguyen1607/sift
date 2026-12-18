from datetime import date

from sift.pipeline.find.check import check
from sift.pipeline.find.merge import merge
from sift.pipeline.find.parse import parse_query
from sift.pipeline.find.trust import confidence, label, source_trust
from sift.pipeline.find.types import TYPES

TODAY = date(2026, 12, 17)


def _person(name, title, company=None, url="https://site.example/p", **kw):
    return {
        "name": name,
        "title": title,
        "company": company,
        "location": kw.get("location"),
        "profile_url": url,
        "platform": None,
        "_url": url,
        "_text": f"{name} · {title}",
        "_sources": [url],
        **{k: v for k, v in kw.items() if k.startswith("_")},
    }


def test_check_person_company_and_role():
    q = parse_query("recruiters @acme in berlin", today=TODAY)
    ok, m, ev = check(q, _person("Ada L", "Senior Talent Acquisition Partner at Acme", "Acme"))
    assert ok and m["company"] and m["role"] and m["location"] is False
    assert "Acme" in ev


def test_check_rejects_wrong_role_and_former():
    q = parse_query("recruiters @acme", today=TODAY)
    assert not check(q, _person("Bo K", "Service Supervisor at Acme", "Acme"))[0]
    assert not check(q, _person("Cy D", "Former Recruiter at Acme", "Acme"))[0]
    q2 = parse_query("former recruiters @acme", today=TODAY)
    assert check(q2, _person("Cy D", "Former Recruiter at Acme", "Acme"))[0]


def test_check_price_and_dates():
    q = parse_query("used road bikes under €800", today=TODAY)
    assert check(q, {"name": "Bike", "price": 700.0, "_text": "Bike"})[0]
    assert not check(q, {"name": "Bike", "price": 900.0, "_text": "Bike"})[0]
    ok, m, _ = check(q, {"name": "Bike", "price": None, "_text": "Bike"})
    assert ok and m["price"] is None  # unknown price: kept, with lower confidence
    ev = parse_query("chess tournaments in 2027", today=TODAY)
    assert check(ev, {"name": "Open", "start_date": "2027-05-01", "_text": "Open"})[0]
    assert not check(ev, {"name": "Open", "start_date": "2026-05-01", "_text": "Open"})[0]


def test_merge_folds_duplicates_and_records_conflicts():
    t = TYPES["person"]
    a = _person("Sarah Alvarez", "Senior Recruiter", "Acme", url="https://linkedin.com/in/sa")
    b = _person(
        "Sarah Alvarez",
        "Recruiter",
        "Acme Inc.",
        url="https://acme.example/team",
        _structured=True,
    )
    c = _person("Sara Alvares", "Recruiter", "Acme", url="https://github.com/sa")  # fuzzy same
    d = _person("Tom Hill", "Recruiter", "Acme", url="https://x.example/t")
    out, folded = merge(t, [a, b, c, d])
    assert folded == 2 and len(out) == 2
    sarah = next(r for r in out if r["name"].startswith("Sara"))
    assert len(sarah["_sources"]) == 3 and sarah["_structured"] is True
    assert "title" in sarah["_conflicts"]


def test_merge_keeps_different_companies_apart():
    t = TYPES["person"]
    out, folded = merge(
        t,
        [
            _person("Alex Kim", "Engineer", "Acme", url="u1"),
            _person("Alex Kim", "Engineer", "Globex", url="u2"),
        ],
    )
    assert folded == 0 and len(out) == 2


def test_trust_and_confidence():
    assert source_trust("https://www.linkedin.com/in/x") == 0.75
    assert source_trust("https://www.reddit.com/r/x") == 0.4
    assert source_trust("https://anything.example", structured=True) == 0.9
    rec = {
        "_sources": ["https://linkedin.com/in/a", "https://acme.example/team"],
        "_structured": True,
    }
    high = confidence(rec, {"company": True, "role": True}, fill=1.0)
    low = confidence({"_sources": ["https://reddit.com/x"]}, {"location": False}, fill=0.2)
    assert high > 0.9 and label(high) == "high"
    assert low < 0.6 and label(low) == "low"

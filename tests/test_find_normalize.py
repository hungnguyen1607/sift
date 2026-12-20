from datetime import date

import pytest

from sift.pipeline.find import normalize as n
from sift.pipeline.find.types import TYPES


@pytest.mark.parametrize(
    "raw,want",
    [
        ("@tesla", "Tesla"),
        ("at Shopify", "Shopify"),
        ("Shopify Inc.", "Shopify"),
        ("Stripe, Inc", "Stripe"),
        ("Tesla Motors", "Tesla"),
        ("ACME GmbH", "ACME"),
        ("Klarna | Careers", "Klarna"),
        ("", None),
    ],
)
def test_company(raw, want):
    assert n.company(raw) == want


def test_company_from_query_title_cases_lowercase():
    assert n.company("@shopify", from_query=True) == "Shopify"
    assert n.company("@openAI", from_query=True) == "openAI"  # mixed case kept


def test_company_key_matches_spellings():
    assert n.company_key("Tesla, Inc.") == n.company_key("tesla") == n.company_key("@Tesla")


@pytest.mark.parametrize(
    "raw,want",
    [
        ("sr recruiters", "Senior Recruiter"),
        ("SWE", "Software Engineer"),
        ("nurse managers", "Nurse Manager"),
        ("data journalists", "Data Journalist"),
        ("Staff ML eng", "Staff Machine Learning Engineer"),
    ],
)
def test_role(raw, want):
    assert n.role(raw) == want


def test_seniority():
    assert n.seniority("Sr. Technical Recruiter") == "Senior"
    assert n.seniority("entry-level analyst") == "Junior"
    assert n.seniority("Software Engineer") is None


def test_synonyms_cover_the_family():
    syn = n.synonyms("recruiters")
    assert syn[0] == "recruiter" and "talent acquisition" in syn and "sourcer" in syn
    assert n.synonyms("Senior Recruiter")[0] == "recruiter"
    assert n.synonyms("ornithologist") == ["ornithologist"]


def test_location():
    assert n.location("sf") == "San Francisco"
    assert n.location("osaka") == "Osaka"
    assert n.location("Lisbon, Portugal") == "Lisbon, Portugal"


@pytest.mark.parametrize(
    "raw,want",
    [
        ("$1.2k", (1200.0, "USD")),
        ("800 €", (800.0, "EUR")),
        ("€800", (800.0, "EUR")),
        ("CA$129.99", (129.99, "CAD")),
        ("1,299 USD", (1299.0, "USD")),
        (49.5, (49.5, None)),
        ("no price", None),
    ],
)
def test_money(raw, want):
    assert n.money(raw) == want


def test_date_ranges():
    today = date(2026, 12, 17)
    assert n.date_range("meetups next month", today)[:2] == (date(2027, 1, 1), date(2027, 1, 31))
    assert n.date_range("events this week", today)[:2] == (date(2026, 12, 14), date(2026, 12, 20))
    assert n.date_range("chess tournaments in 2027", today)[:2] == (
        date(2027, 1, 1),
        date(2027, 12, 31),
    )
    assert n.date_range("conferences march 2027", today)[:2] == (
        date(2027, 3, 1),
        date(2027, 3, 31),
    )
    assert n.date_range("conferences in march", today)[:2] == (date(2027, 3, 1), date(2027, 3, 31))
    assert n.date_range("no date here", today) is None


def test_value_by_kind():
    assert n.value("money", "$1.2k") == 1200.0
    assert n.value("date", "2027-03-14T09:00:00+01:00") == "2027-03-14"
    assert n.value("year", "Published 2025") == 2025
    assert n.value("list", "Ada Lovelace, Alan Turing") == ["Ada Lovelace", "Alan Turing"]
    assert n.value("int", "1,234") == 1234
    assert n.value("text", "  a   b ") == "a b"
    assert n.value("text", "") is None


def test_role_value_keeps_last_word_and_question_path_is_safe():
    assert n.value("role", "Head of Sales") == "Head of Sales"
    assert n.value("role", "Director of Operations") == "Director of Operations"
    assert (
        n.value("role", "Software Engineer - Airborne Mission Systems")
        == "Software Engineer - Airborne Mission Systems"
    )
    assert (
        n.value("role", "Software Engineer - Autonomous Air System V&V")
        == "Software Engineer - Autonomous Air System V&V"
    )
    assert n.value("role", "Recruiter, G&A") == "Recruiter, G&A"
    assert n.value("role", "sr recruiters") == "Senior Recruiters"
    assert n.role("sr recruiters") == "Senior Recruiter"
    assert n.role("CTOs") == "CTO"
    assert n.role("Recruiter, G&A") == "Recruiter, G&A"
    assert n.role("V&V engineers") == "V&V Engineer"


def test_every_type_is_well_formed():
    for name, t in TYPES.items():
        assert t.name == name
        assert len(set(t.field_names())) == len(t.field_names())
        assert all(k in t.field_names() for k in t.key)
        assert t.verticals

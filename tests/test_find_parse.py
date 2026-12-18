from datetime import date

import pytest

from sift.pipeline.find.expand import variants
from sift.pipeline.find.parse import UnknownType, detect_type, parse_query

TODAY = date(2026, 12, 17)


@pytest.mark.parametrize(
    "text,kind",
    [
        ("senior backend engineers @shopify in montreal", "person"),
        ("nurse managers at hospitals in Lyon", "person"),
        ("maintainers of popular rust crates", "person"),
        ("remote junior data analyst jobs", "job"),
        ("electrician apprenticeships in Ontario", "job"),
        ("used road bikes under €800", "product"),
        ("e-readers with physical buttons under $200", "product"),
        ("vegan bakeries in Osaka", "place"),
        ("co-working spaces in Lisbon open 24/7", "place"),
        ("climate tech meetups in Berlin next month", "event"),
        ("chess tournaments in 2027", "event"),
        ("2025 studies on sleep and memory", "paper"),
        ("papers on retrieval-augmented generation benchmarks", "paper"),
    ],
)
def test_detect_type(text, kind):
    assert detect_type(text) == kind


def test_person_query():
    q = parse_query("sr backend engineers @shopify in montreal or toronto", today=TODAY)
    assert q.type == "person"
    assert q.company == "Shopify"
    assert q.seniority == "Senior"
    assert q.roles == ["Backend Engineer"]
    assert q.locations == ["Montreal", "Toronto"]
    assert q.interpreted()["company"] == "Shopify"


def test_at_company_and_ignores_common_words():
    assert parse_query("recruiters at Stripe", today=TODAY).company == "Stripe"
    assert parse_query("nurses who work at night", type_hint="person", today=TODAY).company is None


def test_product_price():
    q = parse_query("used road bikes under €800", today=TODAY)
    assert (q.type, q.price_max, q.currency) == ("product", 800.0, "EUR")
    assert "road bikes" in q.terms and "800" not in q.terms


def test_event_dates_and_location():
    q = parse_query("climate tech meetups in Berlin next month", today=TODAY)
    assert q.type == "event" and q.locations == ["Berlin"]
    assert (q.date_from, q.date_to) == (date(2027, 1, 1), date(2027, 1, 31))


def test_job_remote_and_exclusions():
    q = parse_query("remote data analyst jobs not internships", today=TODAY)
    assert q.type == "job" and q.remote is True
    assert q.exclude == ["internships"]


def test_paper_has_no_location_parsing():
    q = parse_query("studies on sleep and memory in adolescents 2025", today=TODAY)
    assert q.type == "paper" and q.locations == [] and q.date_from == date(2025, 1, 1)


def test_filters_override_parsing():
    q = parse_query("engineers @foo", filters={"company": "bar", "locations": ["sf"]}, today=TODAY)
    assert q.company == "Bar" and q.locations == ["San Francisco"]


def test_unknown_type_raises():
    with pytest.raises(UnknownType):
        parse_query("hello there", today=TODAY)


def test_variants_grow_with_depth():
    q = parse_query("recruiters @stripe in dublin or london", today=TODAY)
    quick, standard, exhaustive = (variants(q, d) for d in ("quick", "standard", "exhaustive"))
    assert len(quick) == 1 and len(standard) == 4
    assert len(exhaustive) > len(standard)
    assert any("talent acquisition" in v for v in exhaustive)
    assert any("London" in v for v in exhaustive)
    assert len({v.lower() for v in exhaustive}) == len(exhaustive)  # no duplicates


def test_variants_for_other_types():
    assert variants(parse_query("used road bikes under €800", today=TODAY), "standard")[1].endswith(
        "price"
    )
    ev = variants(parse_query("chess tournaments in Paris in 2027", today=TODAY), "deep")
    assert ev and all("Paris" in v for v in ev)

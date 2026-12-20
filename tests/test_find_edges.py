"""Edge cases found on 2026-12-17 by running odd phrasings through `find`:
the parser must not turn context words into hard filters, and the matcher
must accept the many ways pages write the same role or company."""

from datetime import date

import pytest

from sift.pipeline.find import normalize as n
from sift.pipeline.find.check import check
from sift.pipeline.find.parse import parse_query
from sift.pipeline.find.run import relax_keys

T = date(2026, 12, 17)  # a Thursday


def p(text, **kw):
    return parse_query(text, today=T, **kw)


# ------------------------------------------------------------------ parsing


@pytest.mark.parametrize(
    "text, roles, topic",
    [
        ("maintainers of popular rust crates", ["Maintainer"], "popular rust crates"),
        ("founders of climate startups in Toronto", ["Founder"], "climate startups"),
        ("nurse managers at hospitals in Lyon", ["Nurse Manager"], "hospitals"),
        ("software engineers at big tech companies", ["Software Engineer"], "big tech companies"),
        ("teachers at public schools in Ohio", ["Teacher"], "public schools"),
        ("python developers with 5 years experience", ["Python Developer"], "5 years experience"),
        ("CTOs of fintech startups in London", ["CTO"], "fintech startups"),
        ("nurse jobs paying over 80k", ["Nurse"], ""),
        ("electrician apprenticeships in Ontario", ["Electrician"], ""),
        ("head of marketing at Notion", ["Head of Marketing"], ""),
        ("sr. staff engineers at Apple", ["Engineer"], ""),
    ],
)
def test_role_is_the_title_and_the_rest_is_soft_topic(text, roles, topic):
    q = p(text)
    assert q.roles == roles
    assert q.topic == topic


@pytest.mark.parametrize(
    "text",
    ["nurse managers at hospitals", "teachers at public schools", "internships for students"],
)
def test_kind_of_employer_is_not_a_company(text):
    assert p(text).company is None


@pytest.mark.parametrize(
    "text, company",
    [
        ("data scientists for the NHS", "NHS"),
        ("engineers at Johnson & Johnson", "Johnson & Johnson"),
        ("recruiters at google", "Google"),
        ("lawyers in Toronto at Torys", "Torys"),
    ],
)
def test_company_names(text, company):
    assert p(text).company == company


def test_several_companies():
    q = p("product managers at Stripe or Plaid")
    assert q.type == "person"
    assert q.companies == ["Stripe", "Plaid"] and q.roles == ["Product Manager"]


def test_people_who_work_at_has_no_role():
    q = p("people who work at OpenAI")
    assert q.company == "OpenAI" and q.roles == []


@pytest.mark.parametrize(
    "text, kind",
    [
        ("engineers at Apple", "person"),
        ("CTOs of fintech startups in London", "person"),
        ("doctors", "person"),
        ("product managers at Stripe", "person"),
        ("standing desks between 300 and 600 usd", "product"),
        ("chef knives under $50", "product"),
        ("used road bikes under €800", "product"),
        ("vegan bakeries in Osaka", "place"),
    ],
)
def test_type_detection(text, kind):
    assert p(text).type == kind


@pytest.mark.parametrize(
    "text, lo, hi, cur, terms",
    [
        ("laptops under $1,500", None, 1500.0, "USD", "laptops"),
        ("iphone 15 cases for under 20 dollars", None, 20.0, "USD", "iphone 15 cases"),
        ("headphones over £100 and under £300", 100.0, 300.0, "GBP", "headphones"),
        ("standing desks between 300 and 600 usd", 300.0, 600.0, "USD", "standing desks"),
        ("laptops under 1.5k", None, 1500.0, None, "laptops"),
    ],
)
def test_prices(text, lo, hi, cur, terms):
    q = p(text)
    assert (q.price_min, q.price_max, q.currency, q.terms) == (lo, hi, cur, terms)


@pytest.mark.parametrize(
    "text, locations",
    [
        ("hotels in Paris, France near the Louvre", ["Paris, France"]),
        ("conferences in March 2027 in Lisbon", ["Lisbon"]),
        ("ML researchers at Meta in New York, NY", ["New York, NY"]),
        ("sr backend engineers @shopify in montreal or toronto", ["Montreal", "Toronto"]),
        ("events at MIT next week", ["MIT"]),
    ],
)
def test_locations(text, locations):
    assert p(text).locations == locations


def test_not_in_a_place_is_a_location_exclusion():
    q = p("remote backend developer jobs not in the US")
    assert q.exclude_locations == ["United States"] and q.exclude == [] and q.remote


def test_remote_is_a_subject_for_papers():
    q = p("studies on remote work productivity")
    assert not q.remote and "remote" in q.terms


def test_this_weekend():
    q = p("hackathons this weekend in Austin")
    assert (q.date_from, q.date_to) == (date(2026, 12, 19), date(2026, 12, 20))
    assert q.terms == "hackathons"


def test_internships_keep_their_meaning():
    q = p("internships for students in Montreal")
    assert q.seniority == "Intern" and "internships" in q.terms


# ----------------------------------------------------------------- matching


def keep(text, rec):
    return check(p(text), rec)[0]


@pytest.mark.parametrize(
    "title",
    ["Recruiters team lead", "Technical Recruiting Manager", "Talent Acquisition Partner"],
)
def test_role_matches_word_forms(title):
    assert keep("recruiters at Google", {"name": "Ana Lima", "title": title, "company": "Google"})


def test_role_matches_in_any_order():
    rec = {"name": "Ana Lima", "title": "Recruiter, University Programs", "company": "Google"}
    assert keep("university recruiters at Google", rec)
    rec = {"title": "Senior Software Engineer (Rust)", "company": "X", "location": "Berlin"}
    assert keep("rust engineer jobs in Berlin", rec)


def test_head_noun_family_match_is_kept_but_marked():
    ok, matched, _ = check(
        p("python developers"), {"name": "Quinn Park", "title": "Software Developer"}
    )
    assert ok and matched["role_detail"] is False


@pytest.mark.parametrize(
    "asked, own, want",
    [
        ("Meta", "MetaMask", False),
        ("Meta", "Meta Platforms", True),
        ("Apple", "Applebee's", False),
        ("Google", "Google LLC", True),
    ],
)
def test_company_matches_whole_words(asked, own, want):
    rec = {"name": "Bo Chen", "title": "Engineer", "company": own}
    assert keep(f"engineers at {asked}", rec) is want


@pytest.mark.parametrize(
    "rec, want",
    [
        (
            {"name": "Dana Ruiz", "title": "Software Engineer at Shopify. Previously at Google"},
            True,
        ),
        (
            {
                "name": "Dana Ruiz",
                "title": "Software Engineer",
                "company": "Shopify",
                "snippet": "Past projects",
            },
            True,
        ),
        (
            {
                "name": "Dana Ruiz",
                "title": "Software Engineer",
                "snippet": "Ex-Shopify, now at Stripe",
            },
            False,
        ),
        ({"name": "Dana Ruiz", "title": "Former Software Engineer at Shopify"}, False),
    ],
)
def test_former_only_about_the_asked_company(rec, want):
    assert keep("software engineers at Shopify", rec) is want


def test_wrong_guess_of_company_no_longer_drops():
    rec = {
        "name": "Eve Martin",
        "title": "Nurse Manager",
        "company": "Hôpital Édouard Herriot",
        "location": "Lyon",
    }
    ok, matched, _ = check(p("nurse managers at hospitals in Lyon"), rec)
    assert ok and matched["topic"] is False  # soft: lowers confidence only


def test_last_day_of_a_range_counts_with_a_time():
    rec = {"name": "M", "start_date": "2027-01-31T18:00:00"}
    assert keep("climate tech meetups next month", rec)


def test_other_currency_is_converted():
    q = "used road bikes under €800"
    assert keep(q, {"name": "Trek road bike", "price": 90000.0, "currency": "JPY"})  # ~ €560
    assert not keep(q, {"name": "Trek road bike", "price": 2000.0, "currency": "USD"})  # ~ €1850
    assert not keep(q, {"name": "Trek road bike", "price": 900.0, "currency": "EUR"})
    ok, matched, _ = check(p(q), {"name": "Trek road bike", "price": 500.0, "currency": "XYZ"})
    assert ok and matched["price"] is None  # no rate: unknown, not a fail


def test_product_must_be_the_asked_thing():
    from sift.pipeline.find.check import product_noun

    assert product_noun("used road bikes") == "bikes"
    assert product_noun("e-readers with physical buttons") == "e-readers"
    assert product_noun("iphone 15 cases") == "cases"
    q = "used road bikes under €800"
    assert not keep(q, {"name": "Baby Gap toddler puffer", "price": 34.0, "currency": "CAD"})
    assert keep(q, {"name": "Specialized Allez", "price": 700.0, "_text": "Road Bikes"})


@pytest.mark.parametrize(
    "rec, want",
    [
        ({"name": "List of mechanical keyboards", "url": "https://en.wikipedia.org/wiki/x"}, False),
        (
            {"name": "History of keyboard instruments", "url": "https://en.wikipedia.org/wiki/y"},
            False,
        ),
        (
            {"name": "The 4 Best Budget Mechanical Keyboards", "url": "https://shop.example/k"},
            False,
        ),
        ({"name": "Keychron K2 keyboard", "price": 79.0, "currency": "USD"}, True),
        ({"name": "AZiO MGK L80 keyboard", "url": "https://shop.example/products/mgk-l80"}, True),
        ({"name": "Keychron K2 keyboard", "url": "https://blog.example/reviews/k2"}, False),
    ],
)
def test_product_records_must_be_products(rec, want):
    assert keep("mechanical keyboards under $100", rec) is want


def test_person_records_must_name_a_person():
    q = p("maintainers of popular rust crates")
    pages = [
        {"name": "Most popular Rust libraries", "_url": "https://lib.rs/std"},
        {"name": "crates.io: Rust Package Registry", "_url": "https://crates.io/dashboard"},
        {"name": "Founder Groups Toronto | Meetup", "_url": "https://www.meetup.com/lp/x"},
    ]
    for rec in pages:
        ok, matched, _ = check(q, {**rec, "title": "maintainer of rust crates"})
        assert not ok and matched["kind"] is False
    for rec in [
        {"name": "Marin Veršić", "_url": "https://hr.linkedin.com/in/marin"},
        {"name": "JASON JENKINS", "_url": "https://example.com/team"},
        {"name": "Jane Doe, PhD", "_url": "https://example.com/team"},
        {"name": "swatinem", "profile_url": "https://github.com/swatinem"},
    ]:
        assert check(q, {**rec, "title": "Maintainer of popular Rust crates"})[0], rec


def test_missing_topic_costs_more_than_a_soft_miss():
    from sift.pipeline.find.trust import confidence

    rec = {"_sources": ["https://ca.linkedin.com/in/x"]}
    base = confidence(rec, {"role": True}, 0.5)
    assert confidence(rec, {"role": True, "topic": False}, 0.5) == round(base - 0.3, 2)
    assert confidence(rec, {"role": True, "location": False}, 0.5) == round(base - 0.15, 2)


def test_job_price_is_the_salary():
    assert keep("nurse jobs paying over 80k", {"title": "Registered Nurse", "salary": 95000.0})
    assert not keep("nurse jobs paying over 80k", {"title": "Registered Nurse", "salary": 50000.0})


def test_any_of_several_companies():
    rec = {"name": "Priya Shah", "title": "Product Manager", "company": "Plaid"}
    assert keep("product managers at Stripe or Plaid", rec)


def test_excluded_location():
    rec = {"title": "Backend Developer", "location": "Austin, United States"}
    assert not keep("remote backend developer jobs not in the US", rec)


# ---------------------------------------------------------- safety net


def test_a_key_that_rejects_everything_is_relaxed():
    q = p("engineers at Zorblax")  # say the parser misread the company
    recs = [
        {
            "name": f"Noor Haddad{'' if i == 0 else ' ' + 'ABCDEF'[i]}",
            "title": "Engineer",
            "company": "Acme",
        }
        for i in range(6)
    ]
    assert relax_keys(q, recs) == {"company"}
    ok, matched, _ = check(q, recs[0], soft=frozenset({"company"}))
    assert ok and matched["company"] is False


def test_a_key_that_keeps_some_is_not_relaxed():
    q = p("engineers at Acme")
    recs = [
        {
            "name": f"Noor Haddad{'' if i == 0 else ' ' + 'ABCDEF'[i]}",
            "title": "Engineer",
            "company": "Acme" if i == 0 else "Other",
        }
        for i in range(6)
    ]
    assert relax_keys(q, recs) == frozenset()


def test_too_few_records_to_relax():
    q = p("engineers at Zorblax")
    recs = [{"name": "Noor Haddad", "title": "Engineer", "company": "Acme"}]
    assert relax_keys(q, recs) == frozenset()


def test_stem_and_has_words():
    assert n.stem("recruiters") == n.stem("recruiting") == "recruit"
    assert n.has_words("Recruiter, University Programs", "university recruiter")
    assert not n.has_words("Backend Engineer", "frontend engineer")


# ------------------------------------------------------- hostile / odd input


@pytest.mark.parametrize(
    "filters",
    [
        {"__class__": "x"},
        {"raw": "y"},
        {"type": "job"},
        {"date_from": "not-a-date"},
        {"company": 123},
        {"price_max": "cheap"},
        {"price_max": -5},
        {"remote": "yes"},
        {"roles": [1, 2]},
    ],
)
def test_bad_filters_are_rejected_cleanly(filters):
    from sift.pipeline.find.parse import BadFilter, BadQuery

    with pytest.raises(BadFilter) as err:
        p("engineers", type_hint="person", filters=filters)
    assert isinstance(err.value, BadQuery)


def test_good_filters_still_apply():
    q = p(
        "engineers",
        type_hint="person",
        filters={
            "company": "@shopify",
            "roles": "sr backend engineers",
            "date_from": "2027-01-01",
            "price_max": 800,
            "remote": True,
            "locations": ["mtl"],
        },
    )
    assert q.company == "Shopify" and q.roles == ["Senior Backend Engineer"]
    assert q.date_from == date(2027, 1, 1) and q.price_max == 800.0 and q.remote
    assert q.locations == ["Montreal"]


@pytest.mark.parametrize(
    "text",
    [
        "<script>alert(1)</script> recruiters at Google",
        "recruiters at Google'; DROP TABLE pages;--",
    ],
)
def test_markup_and_code_never_become_fields(text):
    q = p(text)
    assert q.roles == ["Recruiter"] and q.company == "Google"


def test_apostrophes_inside_words_stay():
    assert p("engineers at O'Reilly").company == "O'Reilly"


@pytest.mark.parametrize(
    "text, count, roles",
    [
        ("top 20 recruiters at Google", 20, ["Recruiter"]),
        ("top 0 recruiters at Google", None, ["Recruiter"]),
        ("10000 recruiters at Google", 10000, ["Recruiter"]),
        ("find 30 data journalists in Nairobi", 30, ["Data Journalist"]),
    ],
)
def test_counts_are_not_roles(text, count, roles):
    q = p(text)
    assert (q.count, q.roles) == (count, roles)


def test_a_leading_year_is_not_a_count():
    q = p("2025 studies on sleep and memory")
    assert q.count is None and q.date_from == date(2025, 1, 1)


def test_company_lists_need_an_or():
    assert p("product managers at Stripe, Plaid or Brex").companies == ["Stripe", "Plaid", "Brex"]
    q = p("recruiters at Google, Mountain View")
    assert q.company == "Google" and q.companies == []


def test_location_is_not_read_from_the_name():
    ok, matched, _ = check(
        p("nurse managers in Lyon"),
        {"name": "Linda Lyon", "title": "Nurse Manager", "location": "Ohio"},
    )
    assert ok and matched["location"] is False


@pytest.mark.parametrize(
    "name, want",
    [
        ("Laptops - Costco", False),
        ("Amazon.com: Laptops", False),
        ("Laptops & Notebook Computers", False),
        ("Lenovo ThinkPad E14 laptop", True),
    ],
)
def test_category_pages_are_not_products(name, want):
    rec = {"name": name, "price": 999.0, "currency": "USD", "url": "https://shop.example/x"}
    assert keep("laptops under $1,500", rec) is want


@pytest.mark.parametrize(
    "title, want",
    [
        ("Jobs at Sony Music Entertainment", False),
        ("Careers at Figma", False),
        ("1,234 Backend Developer jobs", False),
        ("Backend Developer - Remote", True),
    ],
)
def test_job_boards_are_not_jobs(title, want):
    assert keep("backend developer jobs", {"title": title, "url": "https://x.example/j"}) is want


def test_off_topic_events_rank_low_not_dropped():
    from sift.pipeline.find.trust import confidence

    q = p("conferences in Lisbon")
    ok, matched, _ = check(q, {"name": "Grand Theft Auto tips", "location": "Lisbon"})
    assert ok and matched["subject"] is False
    assert confidence({"_sources": ["https://x.example"]}, matched, 0.5) < 0.6


@pytest.mark.parametrize(
    ("hay", "phrase", "want"),
    [
        ("Software Engineer, Rust", "software engineer", True),
        ("Senior Software Engineers", "software engineer", True),
        ("Programme Manager - Air", "programmer", False),
        ("Senior Programmer", "programmer", True),
        ("Business Development Manager", "developer", False),
        ("Backend Developer", "developer", True),
        ("Design Lead", "designer", False),
        ("Recruiters, University Programs", "university recruiter", True),
        ("Engine Mechanic", "engineer", False),
        ("Field Engineer · London, Software", "software engineer", True),
        ("C++ Developer", "c++ developer", True),
        ("", "engineer", False),
        ("Engineer", "", False),
    ],
)
def test_has_role_words(hay, phrase, want):
    from sift.pipeline.find.normalize import has_role_words

    assert has_role_words(hay, phrase) is want


def test_check_rejects_programme_manager_for_software_engineer():
    from sift.pipeline.find.parse import parse_query
    from sift.pipeline.find.records import from_candidate, normalize_record
    from sift.pipeline.find.types import TYPES
    from sift.providers.ats import to_candidate

    q = parse_query(
        "Helsing software engineer", type_hint="job", known_companies={"helsing": "Helsing"}
    )
    t = TYPES["job"]

    pm_job = {
        "title": "Programme Manager - Air",
        "company": "Helsing",
        "location": "London",
        "remote": None,
        "employment_type": None,
        "posted": "2026-12-20",
        "url": "https://job-boards.greenhouse.io/helsing/jobs/1",
        "department": None,
        "ats_id": "1",
    }
    pm_rec = normalize_record(t, from_candidate(t, to_candidate(pm_job, "greenhouse")))
    ok, matched, _ = check(q, pm_rec)
    assert ok is False and matched["role"] is False

    swe_job = {**pm_job, "title": "Software Engineer, Rust"}
    swe_rec = normalize_record(t, from_candidate(t, to_candidate(swe_job, "greenhouse")))
    ok2, matched2, _ = check(q, swe_rec)
    assert ok2 is True and matched2["role"] is True


def test_role_in_title_soft_check_and_confidence():
    from sift.pipeline.find.parse import parse_query
    from sift.pipeline.find.trust import confidence

    q = parse_query(
        "Helsing software engineer", type_hint="job", known_companies={"helsing": "Helsing"}
    )
    rec_a = {
        "title": "Software Engineer, Rust",
        "company": "Helsing",
        "_text": "Software Engineer, Rust · Munich",
        "_sources": ["https://jobs.lever.co/helsing/1"],
    }
    ok_a, m_a, _ = check(q, rec_a)
    assert ok_a is True and m_a["role"] is True and m_a["role_in_title"] is True

    rec_b = {
        "title": "Field Engineer",
        "company": "Helsing",
        "_text": "Field Engineer · We build software. Software engineer experience a plus",
        "_sources": ["https://jobs.lever.co/helsing/2"],
    }
    ok_b, m_b, _ = check(q, rec_b)
    assert ok_b is True and m_b["role"] is True and m_b["role_in_title"] is False

    c_true = confidence(rec_a, {"company": True, "role": True, "role_in_title": True}, fill=0.5)
    c_false = confidence(rec_a, {"company": True, "role": True, "role_in_title": False}, fill=0.5)
    assert round(c_true - c_false, 2) == 0.15

    q_norole = parse_query("jobs at Zoox", type_hint="job")
    _, m_norole, _ = check(
        q_norole, {"title": "SWE", "company": "Zoox", "_text": "SWE", "_sources": []}
    )
    assert "role_in_title" not in m_norole

    q_person = parse_query("software engineers at Helsing", type_hint="person")
    _, m_person, _ = check(
        q_person,
        {
            "name": "Ada L",
            "title": "Software Engineer",
            "company": "Helsing",
            "_text": "Software Engineer at Helsing",
            "_sources": [],
        },
    )
    assert "role_in_title" not in m_person

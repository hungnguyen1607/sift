from sift.providers.relevance import (
    is_broken,
    is_dictionary,
    is_related,
    on_site,
    query_words,
    site_targets,
    wants_definition,
)


def test_query_words():
    assert query_words("Registered Nurse Vancouver (site:jobs.lever.co OR site:greenhouse.io)") == [
        "registered",
        "nurse",
        "vancouver",
    ]
    assert query_words("-intern recruiters at Shopify") == ["recruiters", "shopify"]
    assert query_words("site:github.com") == []
    assert query_words("top 10 best laptops") == ["laptops"]


def test_is_related():
    assert is_related(["recruiters", "shopify"], "Senior Recruiting Lead", "")
    assert not is_related(["recruiters", "shopify"], "Google Docs", "Create and edit documents")
    assert is_related([], "Anything", "Here")
    assert is_related(["nurse"], "Nurses wanted", "")


def test_is_dictionary():
    assert is_dictionary("https://www.merriam-webster.com/dictionary/recruiter")
    assert is_dictionary("https://en.wiktionary.org/wiki/nurse")
    assert is_dictionary("https://www.britannica.com/dictionary/nurse")
    assert not is_dictionary("https://www.britannica.com/topic/nursing")
    assert not is_dictionary("https://dictionary-tools.example.com")


def test_wants_definition():
    assert wants_definition("define recruiter")
    assert wants_definition("meaning of ephemeral")
    assert wants_definition("recruiter synonym")
    assert not wants_definition("recruiters at Shopify")


def test_is_broken():
    assert is_broken("http:///go/v1/abc")
    assert is_broken("ftp://x.example/a")
    assert not is_broken("https://x.example/a")


def test_site_targets():
    assert site_targets(
        "Registered Nurse Vancouver (site:jobs.lever.co OR site:greenhouse.io)"
    ) == [
        "jobs.lever.co",
        "greenhouse.io",
    ]
    assert site_targets("Data Journalist Nairobi site:linkedin.com/in") == ["linkedin.com/in"]
    assert site_targets("site:www.Example.com/") == ["example.com"]
    assert site_targets("no operators here") == []


def test_on_site():
    assert on_site("https://job-boards.greenhouse.io/x/jobs/1", "greenhouse.io")
    assert on_site("https://www.linkedin.com/in/jane", "linkedin.com/in")
    assert not on_site("https://www.linkedin.com/company/acme", "linkedin.com/in")
    assert not on_site("https://notgreenhouse.io/a", "greenhouse.io")

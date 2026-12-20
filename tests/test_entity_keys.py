from sift.entities.keys import entity_keys, missing_key_fields, primary_key
from sift.pipeline.find.types import TYPES


def test_person_keys_and_company_folding():
    p = TYPES["person"]
    keys = entity_keys(
        p,
        {
            "name": "Sarah Alvarez",
            "company": "Tesla, Inc.",
            "profile_url": "https://www.linkedin.com/in/sarah-alvarez/",
        },
    )
    assert len(keys) == 2
    assert keys[0].startswith("url:")
    assert keys[1] == "fields:sarah alvarez|tesla"
    assert primary_key(keys) == keys[0]

    keys2 = entity_keys(p, {"name": "Sarah Alvarez", "company": "tesla"})
    assert keys2 == ["fields:sarah alvarez|tesla"]


def test_person_without_company_or_url_has_no_keys():
    assert entity_keys(TYPES["person"], {"name": "Sarah Alvarez", "company": None}) == []
    assert primary_key([]) is None


def test_job_key_folding():
    keys = entity_keys(
        TYPES["job"],
        {
            "title": "Sr. Backend Engineer",
            "company": "Shopify",
            "location": "Toronto, ON",
            "url": None,
        },
    )
    assert keys == ["fields:sr backend engineer|shopify|toronto on"]


def test_paper_doi_and_title_word_threshold():
    p = TYPES["paper"]
    assert entity_keys(
        p,
        {"title": "Attention Is All You Need", "doi": "https://doi.org/10.1145/ABC"},
    ) == ["doi:10.1145/abc", "fields:attention is all you need"]
    assert entity_keys(p, {"title": "Transformers", "doi": None}) == []


def test_product_has_no_url_key():
    keys = entity_keys(
        TYPES["product"],
        {"name": "Keychron K2", "brand": "Keychron", "url": "https://shop.example/k2"},
    )
    assert keys == ["fields:keychron k2|keychron"]


def test_accents_fold_identically():
    p = TYPES["person"]
    k1 = entity_keys(p, {"name": "José", "company": "Acme"})
    k2 = entity_keys(p, {"name": "Jose", "company": "Acme"})
    assert k1 == k2 == ["fields:jose|acme"]


def test_missing_key_fields():
    assert missing_key_fields(TYPES["place"], {"name": "Cafe Olimpico"}) == ["address"]
    assert missing_key_fields(TYPES["product"], {"name": "Keychron K2"}) == ["brand"]
    assert missing_key_fields(TYPES["person"], {"name": "Sarah Alvarez"}) == ["company"]
    assert missing_key_fields(TYPES["person"], {}) == ["name", "company"]
    assert missing_key_fields(TYPES["paper"], {"title": "Short Title"}) == ["title (too short)"]
    assert (
        missing_key_fields(
            TYPES["person"], {"name": "Sarah Alvarez", "profile_url": "https://linkedin.com/in/s"}
        )
        == []
    )

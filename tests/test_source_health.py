import json

from eval.source_health import (
    engine_of,
    engine_table,
    failure_table,
    is_unrelated,
    main,
    page_table,
    reason_group,
    render,
)


def _write_cap(folder, key, doc):
    (folder / f"{key}.json").write_text(json.dumps(doc))


def test_engines_and_unrelated(tmp_path):
    _write_cap(
        tmp_path,
        "1111111111111111",
        {
            "format": 1,
            "meta": {"type_hint": "person"},
            "gathers": {
                "person|2|Recruiter Acme": [
                    {
                        "url": "http:///go/v1/abc",
                        "title": "x",
                        "snippet": "",
                        "source": "searxng",
                        "extra": {"engine": "brave"},
                    },
                    {
                        "url": "https://www.merriam-webster.com/dictionary/recruiter",
                        "title": "Recruiter Definition",
                        "snippet": "Meaning of recruiter",
                        "source": "searxng",
                        "extra": {"engine": "bing"},
                    },
                    {
                        "url": "https://docs.google.com/1",
                        "title": "Google Docs",
                        "snippet": "Create documents",
                        "source": "searxng",
                        "extra": {"engine": "bing"},
                    },
                    {
                        "url": "https://acme.example/lead",
                        "title": "Senior Recruiting Lead at Acme",
                        "snippet": "",
                        "source": "searxng",
                        "extra": {"engine": "bing"},
                    },
                    {
                        "url": "https://mwmbl.example/1",
                        "title": "Acme recruiters",
                        "snippet": "",
                        "source": "searxng",
                        "extra": {"engine": "mwmbl"},
                    },
                ]
            },
            "pages": {},
        },
    )
    from sift.pipeline.find.replay import load_captures

    tbl = engine_table(load_captures(tmp_path))
    assert tbl["brave"] == {"results": 1, "broken": 1, "dictionary": 0, "unrelated": 0}
    assert tbl["bing"] == {"results": 3, "broken": 0, "dictionary": 1, "unrelated": 1}
    assert tbl["mwmbl"] == {"results": 1, "broken": 0, "dictionary": 0, "unrelated": 0}


def test_engine_of_fallback():
    assert engine_of({"source": "openalex", "extra": {}}) == "openalex"
    assert engine_of({"source": "searxng", "extra": {"engine": "bing"}}) == "bing"


def test_is_unrelated_prefix_and_stop_words():
    assert not is_unrelated("recruiters", {"title": "Technical Recruiting", "snippet": ""})
    assert not is_unrelated("nurse", {"title": "Nurses wanted", "snippet": ""})
    assert not is_unrelated("the and for in", {"title": "Unrelated", "snippet": ""})


def test_pages_and_failures(tmp_path):
    _write_cap(
        tmp_path,
        "2222222222222222",
        {
            "format": 1,
            "meta": {"type_hint": "person"},
            "gathers": {},
            "pages": {
                "https://a.example/1": {
                    "url": "https://a.example/1",
                    "is_html": True,
                    "body": "<ld>",
                },
                "https://a.example/2": {"url": "https://a.example/2", "is_html": True, "body": ""},
                "https://a.example/3": {"url": "https://a.example/3", "is_html": False, "body": ""},
                "https://a.example/4": {"cancelled": True},
                "https://www.linkedin.com/in/x": {"error": True, "reason": "HTTP 403"},
                "https://reddit.com/r/x": {"error": True},
            },
        },
    )
    from sift.pipeline.find.replay import load_captures

    caps = load_captures(tmp_path)
    pt = page_table(caps)["person"]
    assert (pt["schema"], pt["no_schema"], pt["not_html"], pt["cancelled"], pt["failed"]) == (
        1,
        1,
        1,
        1,
        2,
    )
    assert pt["pages"] == 6

    ft = failure_table(caps)
    assert ft["HTTP 403"]["hosts"] == [("linkedin.com", 1)]
    assert ft["unknown (recorded before reasons)"]["hosts"] == [("reddit.com", 1)]


def test_reason_group():
    assert (
        reason_group("unsupported content type 'application/json'")
        == "unsupported content type 'X'"
    )
    assert reason_group("'ascii' codec can't encode character '\\xe9'") == "bad characters in URL"
    assert reason_group(None) == "unknown (recorded before reasons)"
    assert reason_group("HTTP 403") == "HTTP 403"
    assert reason_group("failed recently: HTTP 403") == "failed recently: HTTP 403"


def test_render_and_cli(tmp_path):
    cap_dir = tmp_path / "rec"
    cap_dir.mkdir()
    _write_cap(
        cap_dir,
        "3333333333333333",
        {
            "format": 1,
            "meta": {"type_hint": "person"},
            "gathers": {
                "person|1|q": [
                    {
                        "url": "http:///go/v1/abc",
                        "title": "x",
                        "snippet": "",
                        "source": "searxng",
                        "extra": {"engine": "brave"},
                    }
                ]
            },
            "pages": {},
        },
    )
    from sift.pipeline.find.replay import load_captures

    md_text = render(load_captures(cap_dir), "rec")
    for heading in (
        "## Engines",
        "## Pages by type",
        "## Failures by reason",
        "## Readable but no schema.org (top hosts)",
    ):
        assert heading in md_text
    assert "| brave | 1 | 1 | 0 | 0 | 100.0 |" in md_text
    assert "Totals:" in md_text

    out_md = tmp_path / "out.md"
    out_js = tmp_path / "out.json"
    assert main([str(cap_dir), "--out", str(out_md), "--json", str(out_js)]) == 0
    assert out_md.exists()
    data = json.loads(out_js.read_text())
    assert set(data) == {"engines", "pages", "failures", "no_schema_hosts"}

    empty = tmp_path / "empty"
    empty.mkdir()
    assert main([str(empty)]) == 2

"""eval/find_score.py against a fake API: scoring rules and the scorecard file."""

import json

import httpx
import respx

import eval.find_score as fs


def test_passes_rules():
    assert fs._passes({"company": "Acme", "title": "Recruiter"}, {"company": "acme"})
    assert not fs._passes({"company": "Globex"}, {"company": "Acme"})
    assert fs._passes({"title": "Senior Nurse"}, {"role_any": ["nurse"]})
    assert not fs._passes({"price": 900.0}, {"price_max": 800})
    assert fs._passes({"price": None}, {"price_max": 800})  # unknown price isn't a fail
    assert fs._passes({"start_date": "2027-05-01"}, {"year": 2027})
    assert not fs._passes({"year": 2024}, {"year": 2025})


def test_dupes():
    r = [
        {"fields": {"name": "A", "title": "x"}},
        {"fields": {"name": "a", "title": "X"}},
        {"fields": {"name": "B", "title": "y"}},
    ]
    assert fs._dupes(r) == 1


async def test_main_writes_a_scorecard(tmp_path, monkeypatch):
    rows = [
        {
            "id": "person-01",
            "type": "person",
            "query": "q1",
            "key_fields": ["name", "company"],
            "expect": {"company": "Acme"},
        },
        {
            "id": "paper-01",
            "type": "paper",
            "query": "q2",
            "key_fields": ["title"],
            "expect": {},
        },
    ]
    (tmp_path / "find.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(fs, "HERE", tmp_path)
    monkeypatch.setenv("SIFT_URL", "http://sift.test")

    def find_reply(request):
        body = json.loads(request.content)
        if body["type"] == "person":
            results = [
                {"fields": {"name": "Ada", "company": "Acme"}},
                {"fields": {"name": "Bo", "company": None}},
            ]
        else:
            results = []
        return httpx.Response(200, json={"results": results, "interpreted_as": {}, "stats": {}})

    with respx.mock(assert_all_called=False) as r:
        r.post("http://sift.test/v1/find").mock(side_effect=find_reply)
        r.post("http://sift.test/v1/search").mock(
            return_value=httpx.Response(200, json={"results": [{}]})
        )
        await fs.main("standard", pause=0)

    [card] = list(tmp_path.glob("runs/*-find-standard/SCORECARD.md"))
    text = card.read_text()
    # 2 found, old /v1/search found 1, key-field fill 0.75, pass rate 0.50 (Bo has no company)
    assert "| person | 2.0 | 1.0 | 0.75 | 0.50 |" in text
    assert "| paper | 0.0 | n/a |" in text

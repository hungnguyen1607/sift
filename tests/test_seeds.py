import json

import pyarrow.parquet as pq

from sift.pipeline.embed import DIM
from sift.pipeline.models import Page
from sift.seeds.packs import (
    MANIFEST_FILE,
    PAGES_FILE,
    PASSAGES_FILE,
    build_pack,
    read_manifest,
    verify_pack,
)

DOC = (
    "# PostgreSQL JSONB\n\nPostgreSQL stores JSON as jsonb, a binary format. " * 30
    + "\n\n## Indexing\n\njsonb supports GIN indexes. " * 30
)


def fake_embed(texts):
    return [[0.25] * DIM for _ in texts]


def make_pages():
    return [
        Page("https://pg.example/jsonb", "JSONB", DOC, "devdocs"),
        Page("https://pg.example/indexes", "Indexes", "GIN indexes are fast. " * 60, "devdocs"),
    ]


def test_build_and_verify_roundtrip(tmp_path):
    manifest = build_pack(
        make_pages(), tmp_path, name="devdocs", license="x", source="docs", embed=fake_embed
    )
    assert manifest.passage_count > 0
    assert verify_pack(tmp_path) is not None

    pages = pq.read_table(tmp_path / PAGES_FILE).to_pylist()
    assert {p["url"] for p in pages} == {"https://pg.example/jsonb", "https://pg.example/indexes"}

    passages = pq.read_table(tmp_path / PASSAGES_FILE).to_pylist()
    assert len(passages) == manifest.passage_count
    # per-page ord restarts at 0
    first_ords = {}
    for p in passages:
        first_ords.setdefault(p["page_url"], p["ord"])
    assert all(v == 0 for v in first_ords.values())
    # embeddings are dim*2 bytes (float16)
    assert len(passages[0]["embedding"]) == DIM * 2


def test_offsets_match_page_text(tmp_path):
    build_pack(make_pages(), tmp_path, name="d", license="x", source="s", embed=fake_embed)
    pages = {p["url"]: p["text"] for p in pq.read_table(tmp_path / PAGES_FILE).to_pylist()}
    for p in pq.read_table(tmp_path / PASSAGES_FILE).to_pylist():
        text = pages[p["page_url"]]
        assert text[p["char_start"] : p["char_end"]].strip()


def test_verify_detects_tampering(tmp_path):
    build_pack(make_pages(), tmp_path, name="d", license="x", source="s", embed=fake_embed)
    (tmp_path / PASSAGES_FILE).write_bytes(b"tampered")
    import pytest

    with pytest.raises(ValueError, match="sha256"):
        verify_pack(tmp_path)


def test_manifest_roundtrip(tmp_path):
    build_pack(make_pages(), tmp_path, name="d", license="MIT", source="s", embed=fake_embed)
    m = read_manifest(tmp_path)
    assert m.name == "d" and m.license == "MIT" and m.dim == DIM
    raw = json.loads((tmp_path / MANIFEST_FILE).read_text())
    assert set(raw["files"]) == {PAGES_FILE, PASSAGES_FILE}


def test_build_pack_streaming_bounded_memory(tmp_path):
    import tracemalloc

    def gen_pages():
        for i in range(5_000):
            yield Page(
                f"https://ex.dev/p/{i}",
                f"Title {i}",
                f"Paragraph {i} with enough words to make a single passage. " * 4,
                "devdocs",
            )

    tracemalloc.start()
    try:
        manifest = build_pack(
            gen_pages(),
            tmp_path,
            name="stream-test",
            license="MIT",
            source="s",
            embed=fake_embed,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert manifest.passage_count == 5_000
    assert verify_pack(tmp_path).passage_count == 5_000
    assert peak < 50 * 1024 * 1024


async def test_load_pack_rejects_mismatched_model_or_dim(tmp_path):
    import pytest

    from sift.seeds.load import load_pack

    build_pack(
        make_pages(),
        tmp_path,
        name="bad-model",
        license="MIT",
        source="s",
        embed=fake_embed,
        model="other/wrong-model",
    )
    with pytest.raises(ValueError, match="expected"):
        await load_pack(None, tmp_path)

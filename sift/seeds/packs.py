"""Seed packs: pre-embedded passages, built once (on a GPU) and shipped as
Parquet + a manifest.

The format mirrors the live pipeline so offsets and embeddings are consistent:
  - ``pages.parquet``      url, title, text, source, published, updated
  - ``passages.parquet``   page_url, ord, char_start, char_end, heading, embedding
  - ``manifest.json``      name, version, license, source, built_at, model, dim,
                           passage_count, sha256 per file

Embeddings are stored as ``float16`` bytes (``dim * 2`` bytes each), matching
the ``halfvec`` column in Postgres.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from sift.pipeline.chunk import chunk
from sift.pipeline.embed import DIM, MODEL_NAME, embedding_input
from sift.pipeline.models import Page

PAGES_FILE = "pages.parquet"
PASSAGES_FILE = "passages.parquet"
MANIFEST_FILE = "manifest.json"

DEFAULT_MAX_PASSAGES_PER_PAGE = 80
EMBED_BATCH = 256
_ROW_GROUP = 10_000


@dataclass(slots=True)
class Manifest:
    name: str
    version: int
    license: str
    source: str
    built_at: str
    model: str
    dim: int
    passage_count: int
    files: dict[str, str] = field(default_factory=dict)  # filename → sha256
    licenses: dict[str, str] = field(default_factory=dict)  # per-source license table

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "license": self.license,
            "source": self.source,
            "built_at": self.built_at,
            "model": self.model,
            "dim": self.dim,
            "passage_count": self.passage_count,
            "files": self.files,
            "licenses": self.licenses,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Manifest:
        return cls(
            name=d["name"],
            version=d["version"],
            license=d.get("license", ""),
            source=d.get("source", ""),
            built_at=d.get("built_at", ""),
            model=d.get("model", MODEL_NAME),
            dim=d.get("dim", DIM),
            passage_count=d.get("passage_count", 0),
            files=d.get("files", {}),
            licenses=d.get("licenses", {}),
        )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _embedding_bytes(vec: list[float]) -> bytes:
    import numpy as np

    return np.asarray(vec, dtype=np.float16).tobytes()


def _pages_schema() -> pa.Schema:
    return pa.schema(
        [
            ("url", pa.string()),
            ("title", pa.string()),
            ("text", pa.string()),
            ("source", pa.string()),
            ("published", pa.timestamp("us", tz="UTC")),
            ("updated", pa.timestamp("us", tz="UTC")),
        ]
    )


def _passages_schema(dim: int) -> pa.Schema:
    return pa.schema(
        [
            ("page_url", pa.string()),
            ("ord", pa.int64()),
            ("content", pa.string()),
            ("char_start", pa.int64()),
            ("char_end", pa.int64()),
            ("heading", pa.string()),
            ("embedding", pa.binary(dim * 2)),
        ]
    )


def _flush_pages(writer: pq.ParquetWriter, buf: list[Page], schema: pa.Schema) -> None:
    if not buf:
        return
    table = pa.table(
        {
            "url": [p.url for p in buf],
            "title": [p.title for p in buf],
            "text": [p.text for p in buf],
            "source": [p.source for p in buf],
            "published": [p.published for p in buf],
            "updated": [p.updated for p in buf],
        },
        schema=schema,
    )
    writer.write_table(table)
    buf.clear()


def _flush_passages(
    writer: pq.ParquetWriter,
    buf: list[tuple[str, int, str, int, int, str | None, bytes]],
    schema: pa.Schema,
) -> None:
    if not buf:
        return
    table = pa.table(
        {
            "page_url": [r[0] for r in buf],
            "ord": [r[1] for r in buf],
            "content": [r[2] for r in buf],
            "char_start": [r[3] for r in buf],
            "char_end": [r[4] for r in buf],
            "heading": [r[5] for r in buf],
            "embedding": pa.array([r[6] for r in buf], type=schema.field("embedding").type),
        },
        schema=schema,
    )
    writer.write_table(table)
    buf.clear()


def build_pack(
    pages: Iterable[Page],
    out_dir: Path,
    *,
    name: str,
    license: str,
    source: str,
    embed: Callable[[list[str]], list[list[float]]],
    model: str = MODEL_NAME,
    dim: int = DIM,
    max_passages_per_page: int = DEFAULT_MAX_PASSAGES_PER_PAGE,
    batch_size: int = EMBED_BATCH,
    licenses: dict[str, str] | None = None,
) -> Manifest:
    """Chunk + embed pages lazily with the live pipeline's code, streaming to Parquet."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pages_path = out_dir / PAGES_FILE
    passages_path = out_dir / PASSAGES_FILE

    pages_schema = _pages_schema()
    passages_schema = _passages_schema(dim)

    page_buf: list[Page] = []
    embed_buf: list[tuple[str, int, str, int, int, str | None, str]] = []
    passage_buf: list[tuple[str, int, str, int, int, str | None, bytes]] = []
    passage_count = 0

    def drain_embed_buf(all_remaining: bool = False) -> None:
        nonlocal passage_count
        limit = 1 if all_remaining else batch_size
        while len(embed_buf) >= limit:
            chunk_items = embed_buf[:batch_size]
            del embed_buf[:batch_size]
            vecs = embed([item[6] for item in chunk_items])
            for item, vec in zip(chunk_items, vecs, strict=True):
                passage_buf.append((*item[:6], _embedding_bytes(vec)))
                passage_count += 1
            if len(passage_buf) >= _ROW_GROUP:
                _flush_passages(passages_writer, passage_buf, passages_schema)

    with (
        pq.ParquetWriter(pages_path, pages_schema) as pages_writer,
        pq.ParquetWriter(passages_path, passages_schema) as passages_writer,
    ):
        for page in pages:
            page_buf.append(page)
            if len(page_buf) >= _ROW_GROUP:
                _flush_pages(pages_writer, page_buf, pages_schema)
            spans = chunk(page.text)[:max_passages_per_page]
            for ord_i, s in enumerate(spans):
                content = page.text[s.start : s.end]
                embed_buf.append(
                    (
                        page.url,
                        ord_i,
                        content,
                        s.start,
                        s.end,
                        s.heading,
                        embedding_input(page.title, s.heading, content),
                    )
                )
            if len(embed_buf) >= batch_size:
                drain_embed_buf()

        drain_embed_buf(all_remaining=True)
        _flush_pages(pages_writer, page_buf, pages_schema)
        _flush_passages(passages_writer, passage_buf, passages_schema)

    manifest = Manifest(
        name=name,
        version=1,
        license=license,
        source=source,
        built_at=datetime.now(UTC).isoformat(),
        model=model,
        dim=dim,
        passage_count=passage_count,
        files={
            PAGES_FILE: sha256_file(pages_path),
            PASSAGES_FILE: sha256_file(passages_path),
        },
        licenses=licenses or {},
    )
    (out_dir / MANIFEST_FILE).write_text(json.dumps(manifest.to_dict(), indent=2))
    return manifest


def read_manifest(directory: Path) -> Manifest:
    path = Path(directory) / MANIFEST_FILE
    if not path.exists():
        raise FileNotFoundError(f"no {MANIFEST_FILE} in {directory}")
    return Manifest.from_dict(json.loads(path.read_text()))


def verify_pack(directory: Path) -> Manifest:
    """Check that every file named in the manifest exists and hashes correctly."""
    directory = Path(directory)
    manifest = read_manifest(directory)
    for filename, expected in manifest.files.items():
        path = directory / filename
        if not path.exists():
            raise FileNotFoundError(f"missing {filename} in pack")
        if sha256_file(path) != expected:
            raise ValueError(f"sha256 mismatch for {filename}")
    return manifest


# The packs Sift ships. They are built once (see `python -m sift.seeds build`) and
# hosted on GitHub Releases / Hugging Face; `url` is filled in when published.
PACKS: dict[str, dict] = {
    "devdocs": {
        "title": "Developer documentation",
        "license": "varies per site (see manifest)",
        "source": "Python, MDN, React, Node, Rails, Postgres, Redis, Docker, FastAPI, AWS",
        "size": "~100–300K passages",
        "url": None,
    },
    "wikipedia-200k": {
        "title": "Wikipedia top 200K articles",
        "license": "CC BY-SA",
        "source": "Wikimedia (top articles by pageviews)",
        "size": "~1.2–1.6M passages",
        "url": None,
    },
    "commoncrawl-devdocs": {
        "title": "Developer documentation (Common Crawl)",
        "license": "per-site; private index use only (from Common Crawl)",
        "source": "36 developer documentation sites (Common Crawl)",
        "size": "~1–4.5M passages",
        "url": None,
    },
}

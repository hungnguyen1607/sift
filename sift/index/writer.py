"""Write side of the local index. Only the background worker calls this."""

from __future__ import annotations

import hashlib

import asyncpg

from sift.index.qdrant import PgVectorStore, VectorStore, vector_payload
from sift.index.vectors import to_pg
from sift.pipeline.candidates import normalize_url
from sift.pipeline.chunk import Span
from sift.pipeline.models import Page


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


async def unchanged(conn: asyncpg.Connection, page: Page) -> bool:
    """True if the page is indexed with the same text (just bump fetched_at)."""
    row = await conn.fetchrow(
        "UPDATE pages SET fetched_at = now() "
        "WHERE url_norm = $1 AND content_hash = $2 RETURNING id",
        normalize_url(page.url),
        content_hash(page.text),
    )
    return row is not None


async def write_page(
    conn: asyncpg.Connection,
    page: Page,
    spans: list[Span],
    embeddings: list[list[float]],
    *,
    vector_store: VectorStore | None = None,
) -> int:
    """Upsert a page and replace its passages in Postgres, then sync the vector store."""
    assert len(spans) == len(embeddings)
    async with conn.transaction():
        page_id = await conn.fetchval(
            """
            INSERT INTO pages (url, url_norm, title, content, source, published, updated,
                               content_hash, fetched_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, now())
            ON CONFLICT (url_norm) DO UPDATE SET
                url = EXCLUDED.url, title = EXCLUDED.title, content = EXCLUDED.content,
                source = EXCLUDED.source,
                published = COALESCE(EXCLUDED.published, pages.published),
                updated = COALESCE(EXCLUDED.updated, pages.updated),
                content_hash = EXCLUDED.content_hash, fetched_at = now()
            RETURNING id
            """,
            page.url,
            normalize_url(page.url),
            page.title,
            page.text,
            page.source,
            page.published,
            page.updated,
            content_hash(page.text),
        )
        await conn.execute("DELETE FROM passages WHERE page_id = $1", page_id)
        ords = list(range(len(spans)))
        contents = [page.text[s.start : s.end] for s in spans]
        starts = [s.start for s in spans]
        ends = [s.end for s in spans]
        headings = [s.heading for s in spans]
        embs = [to_pg(e) for e in embeddings]
        rows = await conn.fetch(
            """
            INSERT INTO passages (page_id, ord, content, char_start, char_end, heading, embedding)
            SELECT $1, t.ord, t.content, t.char_start, t.char_end, t.heading, t.emb::halfvec
            FROM unnest(
                $2::int[], $3::text[], $4::int[], $5::int[], $6::text[], $7::text[]
            ) AS t(ord, content, char_start, char_end, heading, emb)
            RETURNING id
            """,
            page_id,
            ords,
            contents,
            starts,
            ends,
            headings,
            embs,
        )

        # Inside the transaction on purpose: if the vector store fails, Postgres
        # rolls back too, so the job's retry rewrites the page. Syncing after the
        # commit would let `unchanged()` skip the retry and leave the page
        # missing from vector search for good. (If the commit itself fails after
        # this, the store keeps a few points whose ids Postgres never reuses;
        # search hydration skips ids it can't find.)
        if vector_store is not None and not isinstance(vector_store, PgVectorStore):
            passage_ids = [int(r["id"]) for r in rows]
            payloads = [vector_payload(page_id, page.source, page.published) for _ in rows]
            await vector_store.delete_by_page_ids([page_id])
            await vector_store.upsert(passage_ids, embeddings, payloads=payloads)

    return page_id

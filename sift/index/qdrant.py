"""Vector store abstraction: pgvector (default) and Qdrant (optional).

Postgres is always the source of truth for pages, passages and embeddings.
Qdrant is an optional accelerator for vector search, so an unreachable Qdrant
must never take Sift down: every outage surfaces as ``VectorStoreUnavailable``,
which callers turn into a degraded answer (keyword-only search) or a deferred
job, never a crash."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

import httpx
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from sift.pipeline.embed import DIM

if TYPE_CHECKING:
    from sift.config import Settings

log = logging.getLogger(__name__)

COLLECTION = "passages"
_HNSW_DEFAULT_EF = 40
_HNSW_MAX_EF = 1000
_UPSERT_BATCH = 500
_SCROLL_BATCH = 10_000
# Connection refused, DNS failure, timeouts (TimeoutError is an OSError).
_DOWN_ERRORS = (ResponseHandlingException, httpx.TransportError, OSError)


class VectorStoreUnavailable(Exception):
    """The vector store can't be reached right now (down, timing out, 5xx/429).
    Callers degrade (keyword-only search, defer the job) instead of failing."""


@dataclass(frozen=True, slots=True)
class VectorHit:
    id: int
    score: float


def vector_payload(page_id: int, source: str | None, published: datetime | str | None) -> dict:
    """The payload stored with every passage vector: one shape everywhere."""
    if isinstance(published, datetime):
        published = published.isoformat()
    return {"page_id": int(page_id), "source": source, "published": published}


class VectorStore(Protocol):
    healthy: bool
    last_error: str | None

    async def ensure_ready(self) -> None: ...

    async def check(self, timeout: float = 2.0) -> bool: ...  # noqa: ASYNC109

    async def upsert(
        self,
        ids: list[int],
        vectors: list[list[float]],
        payloads: list[dict] | None = None,
    ) -> None: ...

    async def delete_by_page_ids(self, page_ids: list[int]) -> None: ...

    async def search(self, query_vec: list[float], limit: int) -> list[VectorHit]: ...

    async def close(self) -> None: ...


class PgVectorStore:
    """No-op write/delete store: Postgres holds and queries ``passages.embedding`` directly."""

    healthy = True
    last_error: str | None = None

    async def ensure_ready(self) -> None:
        return None

    async def check(self, timeout: float = 2.0) -> bool:  # noqa: ASYNC109
        return True

    async def upsert(
        self,
        ids: list[int],
        vectors: list[list[float]],
        payloads: list[dict] | None = None,
    ) -> None:
        return None

    async def delete_by_page_ids(self, page_ids: list[int]) -> None:
        return None

    async def search(self, query_vec: list[float], limit: int) -> list[VectorHit]:
        raise NotImplementedError("PgVectorStore queries are handled by LocalIndex SQL")

    async def close(self) -> None:
        return None


class QdrantStore:
    """Qdrant vector store for ``passages``: 384-d cosine, original vectors on disk,
    scalar int8 quantization in RAM, HNSW m=16 ef_construct=128.

    Every client call goes through ``_guard``: outages raise
    ``VectorStoreUnavailable`` and flip ``healthy`` to False; the next successful
    call flips it back. Client errors (4xx: our bugs) are re-raised unchanged."""

    def __init__(
        self,
        client: AsyncQdrantClient,
        *,
        collection: str = COLLECTION,
        dim: int = DIM,
        owns_client: bool = False,
    ):
        self.client = client
        self.collection = collection
        self.dim = dim
        self._owns_client = owns_client
        self._ready = False
        self.healthy = True  # optimistic until a call fails
        self.last_error: str | None = None

    def _mark(self, ok: bool, err: BaseException | None = None) -> None:
        if ok and not self.healthy:
            log.warning("vector store reachable again")
        elif not ok and self.healthy:
            log.error("vector store unreachable: %s: %s", type(err).__name__, err)
        self.healthy = ok
        self.last_error = None if ok else f"{type(err).__name__}: {err}"

    async def _guard(self, op: str, awaitable):
        try:
            result = await awaitable
        except UnexpectedResponse as e:
            if e.status_code is not None and e.status_code < 500 and e.status_code != 429:
                raise
            self._mark(False, e)
            raise VectorStoreUnavailable(f"qdrant {op}: {e}") from e
        except _DOWN_ERRORS as e:
            self._mark(False, e)
            raise VectorStoreUnavailable(f"qdrant {op}: {type(e).__name__}: {e}") from e
        self._mark(True)
        return result

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        exists = await self._guard(
            "collection_exists", self.client.collection_exists(self.collection)
        )
        if not exists:
            await self._guard(
                "create_collection",
                self.client.create_collection(
                    collection_name=self.collection,
                    vectors_config=models.VectorParams(
                        size=self.dim,
                        distance=models.Distance.COSINE,
                        on_disk=True,
                    ),
                    quantization_config=models.ScalarQuantization(
                        scalar=models.ScalarQuantizationConfig(
                            type=models.ScalarType.INT8,
                            always_ram=True,
                        )
                    ),
                    hnsw_config=models.HnswConfigDiff(m=16, ef_construct=128),
                ),
            )
            await self._guard(
                "create_payload_index",
                self.client.create_payload_index(
                    collection_name=self.collection,
                    field_name="page_id",
                    field_schema=models.PayloadSchemaType.INTEGER,
                ),
            )
        self._ready = True

    async def check(self, timeout: float = 2.0) -> bool:  # noqa: ASYNC109
        """Cheap live probe; True if the store answers (and is ready)."""
        try:
            await self._guard(
                "check",
                asyncio.wait_for(self.client.collection_exists(self.collection), timeout),
            )
            await self.ensure_ready()
            return True
        except VectorStoreUnavailable:
            return False

    async def upsert(
        self,
        ids: list[int],
        vectors: list[list[float]],
        payloads: list[dict] | None = None,
    ) -> None:
        if not ids:
            return
        await self.ensure_ready()
        pls = payloads if payloads is not None else [{} for _ in ids]
        points = [
            models.PointStruct(id=pid, vector=vec, payload=pl)
            for pid, vec, pl in zip(ids, vectors, pls, strict=True)
        ]
        for i in range(0, len(points), _UPSERT_BATCH):
            await self._guard(
                "upsert",
                self.client.upsert(
                    collection_name=self.collection,
                    points=points[i : i + _UPSERT_BATCH],
                ),
            )

    async def delete_by_page_ids(self, page_ids: list[int]) -> None:
        if not page_ids:
            return
        await self.ensure_ready()
        await self._guard(
            "delete",
            self.client.delete(
                collection_name=self.collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="page_id",
                                match=models.MatchAny(any=list(page_ids)),
                            )
                        ]
                    )
                ),
            ),
        )

    async def delete_ids(self, ids: list[int]) -> None:
        """Delete points by their own IDs (passage IDs)."""
        if not ids:
            return
        await self.ensure_ready()
        for i in range(0, len(ids), _UPSERT_BATCH):
            await self._guard(
                "delete_ids",
                self.client.delete(
                    collection_name=self.collection,
                    points_selector=models.PointIdsList(points=list(ids[i : i + _UPSERT_BATCH])),
                ),
            )

    async def iter_ids(self, batch: int = _SCROLL_BATCH) -> AsyncIterator[int]:
        """Every point ID in the collection (order not guaranteed)."""
        await self.ensure_ready()
        offset = None
        while True:
            points, offset = await self._guard(
                "scroll",
                self.client.scroll(
                    collection_name=self.collection,
                    limit=batch,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                ),
            )
            for p in points:
                yield int(p.id)
            if offset is None:
                return

    async def search(self, query_vec: list[float], limit: int) -> list[VectorHit]:
        await self.ensure_ready()
        ef = int(min(max(limit, _HNSW_DEFAULT_EF), _HNSW_MAX_EF))
        res = await self._guard(
            "search",
            self.client.query_points(
                collection_name=self.collection,
                query=query_vec,
                limit=limit,
                search_params=models.SearchParams(hnsw_ef=ef),
                with_payload=False,
            ),
        )
        return [VectorHit(id=int(pt.id), score=float(pt.score)) for pt in res.points]

    async def close(self) -> None:
        if self._owns_client:
            await self.client.close()


async def start_vector_store(store: VectorStore) -> bool:
    """Prepare the store at startup without making it a hard dependency.
    Returns False (and logs) if it can't be reached; callers carry on."""
    try:
        await store.ensure_ready()
        return True
    except VectorStoreUnavailable as e:
        log.error(
            "vector store unreachable at startup (%s); continuing: local search "
            "uses keywords only and indexing jobs wait until it is back",
            e,
        )
        return False


def qdrant_store(settings: Settings) -> QdrantStore:
    """A QdrantStore for ``settings.qdrant_url``. Makes no network call here:
    reachability is checked by ``start_vector_store`` / ``check()``."""
    return QdrantStore(
        AsyncQdrantClient(
            url=settings.qdrant_url,
            timeout=settings.qdrant_timeout,
            check_compatibility=False,
        ),
        owns_client=True,
    )


def make_vector_store(settings: Settings) -> VectorStore:
    if settings.vector_store == "qdrant":
        return qdrant_store(settings)
    if settings.vector_store == "pgvector":
        return PgVectorStore()
    raise ValueError(f"unknown vector_store {settings.vector_store!r}")

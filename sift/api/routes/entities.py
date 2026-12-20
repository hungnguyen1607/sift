from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from sift.api.deps import EngineDep
from sift.api.ratelimit import enforce_rate_limit
from sift.api.schemas import (
    EntityChangesResponse,
    EntityDetail,
    EntityForgetRequest,
    EntityForgetResponse,
    EntityListResponse,
)

router = APIRouter(dependencies=[Depends(enforce_rate_limit)])


def _require_store(engine: EngineDep):
    store = getattr(engine, "entity_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Entity store is disabled")
    return store


@router.get("/v1/entities", response_model=EntityListResponse)
async def list_entities(
    engine: EngineDep,
    type: str | None = None,
    q: str | None = None,
    seen_since: datetime | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> EntityListResponse:
    """List or search stored entities."""
    store = _require_store(engine)
    rows = await store.search(type=type, q=q, seen_since=seen_since, limit=limit, offset=offset)
    return EntityListResponse(results=rows, count=len(rows))


@router.get("/v1/entities/changes", response_model=EntityChangesResponse)
async def list_entity_changes(
    engine: EngineDep,
    type: str | None = None,
    since: datetime | None = None,
    include_fills: bool = False,
    include_corrections: bool = False,
    limit: int = Query(100, ge=1, le=500),
) -> EntityChangesResponse:
    """List recent field changes across stored entities."""
    store = _require_store(engine)
    kinds = ["change"]
    if include_fills:
        kinds.append("fill")
    if include_corrections:
        kinds.append("correction")
    rows = await store.changes(type=type, since=since, kinds=tuple(kinds), limit=limit)
    return EntityChangesResponse(changes=rows, count=len(rows))


@router.get("/v1/entities/{entity_id}", response_model=EntityDetail)
async def get_entity(entity_id: int, engine: EngineDep) -> EntityDetail:
    """Fetch a single entity with its keys, sources, and change history."""
    store = _require_store(engine)
    row = await store.get(entity_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Entity not found")
    return EntityDetail(**row)


@router.post("/v1/entities/forget", response_model=EntityForgetResponse)
async def forget_entity(req: EntityForgetRequest, engine: EngineDep) -> EntityForgetResponse:
    """Delete an entity and suppress its keys from being re-stored."""
    if req.id is None and not req.fields:
        raise HTTPException(status_code=422, detail="Provide either id or fields")
    store = _require_store(engine)
    res = await store.forget(req.type, entity_id=req.id, fields=req.fields)
    return EntityForgetResponse(**res)

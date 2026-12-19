import time

from fastapi import APIRouter, Depends, HTTPException

from sift.api.deps import EngineDep
from sift.api.ratelimit import enforce_rate_limit
from sift.api.schemas import FindRequest, FindResponse, FindResult
from sift.pipeline.find.parse import BadQuery
from sift.pipeline.find.run import run_find
from sift.providers.degradation import collect

router = APIRouter(dependencies=[Depends(enforce_rate_limit)])


@router.post("/v1/find", response_model=FindResponse)
async def find(req: FindRequest, engine: EngineDep) -> FindResponse:
    """Find any kind of thing, phrased however you like; get a strict, cited
    table back (every field present, normalized, with confidence and sources)."""
    t0 = time.perf_counter()
    try:
        with collect() as notes:
            out = await run_find(
                engine,
                req.query,
                type_hint=req.type,
                filters=req.filters,
                depth=req.depth,
                max_results=req.max_results,
                min_confidence=req.min_confidence,
            )
    except BadQuery as e:  # unknown type, bad filter
        raise HTTPException(status_code=422, detail=str(e)) from e
    notes_list = list(notes)
    full = len(out.results) >= 10 or (
        req.max_results is not None and len(out.results) >= req.max_results
    )
    has_retry = any(n.startswith(("retried", "retry failed")) for n in notes_list)
    has_err = any(not n.startswith("unavailable: ") for n in notes_list)
    if full and not has_retry and not has_err:
        notes_list = []
    out.stats["degraded_sources"] = notes_list
    return FindResponse(
        query=req.query,
        type=out.type,
        interpreted_as=out.interpreted_as,
        results=[FindResult(**r) for r in out.results],
        stats=out.stats,
        response_time=round(time.perf_counter() - t0, 3),
    )

import asyncio
import logging
import time

from fastapi import APIRouter, Depends, HTTPException

from sift.api.deps import EngineDep
from sift.api.ratelimit import enforce_rate_limit
from sift.api.schemas import FindRequest, FindResponse, FindResult
from sift.pipeline.find.parse import BadQuery
from sift.pipeline.find.run import run_find
from sift.pipeline.find.types import TYPES
from sift.providers.ats import board_from_url
from sift.providers.degradation import collect

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(enforce_rate_limit)])


@router.post("/v1/find", response_model=FindResponse)
async def find(req: FindRequest, engine: EngineDep) -> FindResponse:
    """Find any kind of thing, phrased however you like; get a strict, cited
    table back (every field present, normalized, with confidence and sources)."""
    t0 = time.perf_counter()
    known = None
    if engine.entity_store is not None and hasattr(engine.entity_store, "known_companies"):
        try:
            known = await engine.entity_store.known_companies()
        except Exception:
            known = None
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
                known_companies=known,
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
    if engine.entity_store is not None and not engine.settings.find_record_dir:
        t_store = time.perf_counter()
        try:
            stored = await engine.entity_store.save(TYPES[out.type], out.results)
        except Exception as exc:
            stored = {"error": str(exc)}
        stored["ms"] = int((time.perf_counter() - t_store) * 1000)
        out.stats["stored"] = stored
    else:
        out.stats["stored"] = {"off": True}
    if engine.ats_boards is not None and out.type == "job":

        async def _remember_all() -> None:
            seen: dict[tuple[str, str], tuple[object, str | None]] = {}
            for r in out.results:
                co = (r.get("fields") or {}).get("company") or None
                for u in r.get("sources") or []:
                    b = board_from_url(u)
                    if b is None:
                        continue
                    key = (b.kind, b.slug)
                    if key not in seen:
                        seen[key] = (b, co)
                    elif seen[key][1] is None and co is not None:
                        seen[key] = (seen[key][0], co)
            for b, co in seen.values():
                await engine.ats_boards.remember(b, co)

        try:
            await asyncio.wait_for(_remember_all(), timeout=1.0)
        except Exception as exc:
            log.info("ats board remember skipped: %r", exc)
    return FindResponse(
        query=req.query,
        type=out.type,
        interpreted_as=out.interpreted_as,
        results=[FindResult(**r) for r in out.results],
        stats=out.stats,
        response_time=round(time.perf_counter() - t0, 3),
    )

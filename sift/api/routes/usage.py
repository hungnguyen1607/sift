from fastapi import APIRouter

from sift.api.deps import EngineDep
from sift.providers.searxng import SearXNGProvider

router = APIRouter()


@router.get("/v1/usage")
async def usage(engine: EngineDep) -> dict:
    """Free-tier budget per provider for the current day/month."""
    return {"providers": await engine.quota.usage()}


@router.get("/v1/health")
async def health(engine: EngineDep) -> dict:
    """Which search engines are usable right now. Engines that rate-limited
    Sift or showed a CAPTCHA are skipped until ``retry_in_s``; engines that
    answer with mostly broken, dictionary or unrelated results are cooled too
    and are listed in ``engines_degraded``. Engines blocked from this machine
    for a long time are listed in ``engines_unavailable`` and left out of
    per-answer ``degraded_sources``. When most are cooling, list searches come
    back thin (or stale) until they recover.
    ``vector_store`` says whether local vector search is available (Qdrant can
    be down while everything else works; local search then uses keywords)."""
    sx = next((p for p in engine.fallbacks if isinstance(p, SearXNGProvider)), None)
    engines = sx.health.snapshot() if sx else {}
    cooling = [n for n, e in engines.items() if e["cooling"]]
    degraded = sx.health.degraded() if sx else []
    unavailable = sx.health.chronic() if sx else []
    store = getattr(engine.index, "vector_store", None)
    vector_store = None
    if store is not None:
        ok = await store.check(timeout=1.0)
        vector_store = {
            "backend": engine.settings.vector_store,
            "status": "ok" if ok else "unreachable",
            "error": None if ok else store.last_error,
        }
    ent = getattr(engine, "entity_store", None)
    if ent is None:
        entity_store: dict = {"enabled": False}
    else:
        try:
            counts = await ent.counts()
            entity_store = {"enabled": True, **counts}
        except Exception as exc:
            entity_store = {"enabled": True, "error": str(exc)}
    fetcher = getattr(engine, "fetcher", None)
    try:
        sites_blocked = await fetcher.blocked_sites() if fetcher is not None else []
    except Exception:
        sites_blocked = []
    boards_reg = getattr(engine, "ats_boards", None)
    if boards_reg is None:
        ats: dict = {"off": True}
    else:
        try:
            ats = {"boards": await boards_reg.count()}
            if hasattr(boards_reg, "count_missing"):
                ats["missing"] = await boards_reg.count_missing()
        except Exception as exc:
            ats = {"error": str(exc)}
    return {
        "searxng": sx is not None,
        "engines_cooling": cooling,
        "engines_degraded": degraded,
        "engines_unavailable": unavailable,
        "engines": engines,
        "providers": [p.name for p in engine.providers],
        "fallbacks": [p.name for p in engine.fallbacks],
        "vertical_providers": sorted(engine.vertical_providers),
        "vector_store": vector_store,
        "entity_store": entity_store,
        "sites_blocked": sites_blocked,
        "ats": ats,
    }

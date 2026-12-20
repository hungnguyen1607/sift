"""Postgres-backed entity store with field-level change history and suppressions."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import asyncpg

from sift.entities.keys import entity_keys, missing_key_fields, normalize_for_compare
from sift.pipeline.find import normalize as n
from sift.pipeline.find.parse import ROLE_MODIFIERS
from sift.pipeline.find.types import TYPES, EntityType

log = logging.getLogger(__name__)

# Bump whenever a change to find's parsers/normalizers can alter stored values.
# 3: stored titles keep their plural / "V&V" (role(..., singular_last=False))
PARSER_VERSION = 3


def _jload(val: Any) -> Any:
    if isinstance(val, str):
        return json.loads(val)
    return val


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _host(url: str | None) -> str:
    if not url:
        return ""
    h = (urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


KNOWN_COMPANIES_TTL_S = 600.0


def filter_known_companies(rows: list[tuple[str, int]]) -> dict[str, str]:
    """Filter raw (company, seen_count) rows into {company_key: display_name}."""
    out: dict[str, str] = {}
    for company, _seen in rows:
        if not company:
            continue
        key = n.company_key(company)
        if (
            not key
            or len(key) < 2
            or company.strip().lower() in ROLE_MODIFIERS
            or n.has_role_noun(company)
        ):
            continue
        out.setdefault(key, company)
    return out


class EntityStore:
    """Stores structured ``/v1/find`` entities, sources, and field changes."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        min_confidence: float = 0.6,
        timeout_s: float = 2.0,
    ):
        self.pool = pool
        self.min_confidence = min_confidence
        self.timeout_s = timeout_s
        self._known_companies_cache: tuple[float, dict[str, str]] | None = None

    async def save(
        self,
        t: EntityType,
        results: list[dict],
        observed_at: datetime | None = None,
    ) -> dict:
        try:
            return await asyncio.wait_for(
                self._save(t, results, observed_at or datetime.now(UTC)),
                timeout=self.timeout_s,
            )
        except Exception as e:
            log.warning("entity store save failed: %r", e)
            return {"error": f"{type(e).__name__}: {e}"}

    async def _save(
        self,
        t: EntityType,
        results: list[dict],
        now: datetime,
    ) -> dict:
        counts = {
            "new": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped_low_confidence": 0,
            "skipped_no_key": 0,
            "skipped_no_key_missing": {},
            "suppressed": 0,
            "key_conflicts": 0,
            "other_source_values": 0,
        }
        if not results:
            return counts

        candidates: list[tuple[dict, list[str]]] = []
        all_keys: set[str] = set()
        for res in results:
            if float(res.get("confidence") or 0.0) < self.min_confidence:
                counts["skipped_low_confidence"] += 1
                continue
            fields = res.get("fields") or {}
            keys = entity_keys(t, fields)
            if not keys:
                counts["skipped_no_key"] += 1
                missing = counts["skipped_no_key_missing"]
                for mf in missing_key_fields(t, fields):
                    missing[mf] = missing.get(mf, 0) + 1
                continue
            candidates.append((res, keys))
            all_keys.update(keys)

        if not candidates:
            return counts

        key_list = sorted(all_keys)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('sift.entities:' || $1))",
                t.name,
            )
            sup_rows = await conn.fetch(
                "SELECT key FROM entity_suppressions WHERE type = $1 AND key = ANY($2::text[])",
                t.name,
                key_list,
            )
            suppressed_keys = {r["key"] for r in sup_rows}

            key_rows = await conn.fetch(
                "SELECT key, entity_id FROM entity_keys WHERE type = $1 AND key = ANY($2::text[])",
                t.name,
                key_list,
            )
            key_to_eid: dict[str, int] = {r["key"]: r["entity_id"] for r in key_rows}

            entities_by_id: dict[int, dict[str, Any]] = {}
            if key_to_eid:
                e_rows = await conn.fetch(
                    "SELECT id, fields, field_sources, parser_version, confidence, first_seen, "
                    "last_seen, seen_count FROM entities WHERE id = ANY($1::bigint[])",
                    sorted(set(key_to_eid.values())),
                )
                for r in e_rows:
                    entities_by_id[r["id"]] = {
                        "id": r["id"],
                        "fields": dict(_jload(r["fields"])),
                        "field_sources": dict(_jload(r["field_sources"]) or {}),
                        "parser_version": r["parser_version"],
                        "confidence": r["confidence"],
                        "first_seen": r["first_seen"],
                    }

            field_names = t.field_names()
            for res, keys in candidates:
                if any(k in suppressed_keys for k in keys):
                    counts["suppressed"] += 1
                    continue

                matched_ids = {key_to_eid[k] for k in keys if k in key_to_eid}
                fields = res.get("fields") or {}
                conf = float(res.get("confidence") or 0.0)
                sources = [str(u) for u in (res.get("sources") or []) if u]
                src = sources[0] if sources else ""

                if not matched_ids:
                    field_sources = (
                        {fname: src for fname, val in fields.items() if val not in (None, "", [])}
                        if src
                        else {}
                    )
                    eid = await conn.fetchval(
                        "INSERT INTO entities "
                        "(type, fields, field_sources, parser_version, confidence, "
                        "first_seen, last_seen, seen_count, updated_at) "
                        "VALUES ($1, $2::jsonb, $3::jsonb, $4, $5, $6, $6, 1, $6) RETURNING id",
                        t.name,
                        json.dumps(fields),
                        json.dumps(field_sources),
                        PARSER_VERSION,
                        conf,
                        now,
                    )
                    entities_by_id[eid] = {
                        "id": eid,
                        "fields": dict(fields),
                        "field_sources": dict(field_sources),
                        "parser_version": PARSER_VERSION,
                        "confidence": conf,
                        "first_seen": now,
                    }
                    for k in keys:
                        await conn.execute(
                            "INSERT INTO entity_keys (type, key, entity_id) "
                            "VALUES ($1, $2, $3) ON CONFLICT (type, key) DO NOTHING",
                            t.name,
                            k,
                            eid,
                        )
                        key_to_eid[k] = eid
                    for url in sources:
                        await conn.execute(
                            "INSERT INTO entity_sources (entity_id, url, first_seen, last_seen) "
                            "VALUES ($1, $2, $3, $3) ON CONFLICT (entity_id, url) DO NOTHING",
                            eid,
                            url,
                            now,
                        )
                    counts["new"] += 1
                    continue

                if len(matched_ids) > 1:
                    counts["key_conflicts"] += 1
                    eid = min(matched_ids, key=lambda i: entities_by_id[i]["first_seen"])
                else:
                    eid = next(iter(matched_ids))

                stored = entities_by_id[eid]
                stored_fields = stored["fields"]
                stored_field_sources = stored["field_sources"]
                diff_kind = (
                    "correction"
                    if stored.get("parser_version", PARSER_VERSION) < PARSER_VERSION
                    else "change"
                )
                changes_to_log: list[tuple[str, Any, Any, str]] = []
                src_host = _host(src)
                for fname in field_names:
                    new_val = fields.get(fname)
                    if new_val in (None, "", []):
                        continue
                    old_val = stored_fields.get(fname)
                    old_src = stored_field_sources.get(fname)
                    if old_val in (None, "", []):
                        stored_fields[fname] = new_val
                        if src:
                            stored_field_sources[fname] = src
                        changes_to_log.append((fname, None, new_val, "fill"))
                        continue
                    kind = t.kind(fname)
                    if normalize_for_compare(kind, old_val) == normalize_for_compare(kind, new_val):
                        if not old_src and src:
                            stored_field_sources[fname] = src
                        continue
                    if kind == "url":
                        continue
                    if not old_src or (src_host and src_host == _host(old_src)):
                        stored_fields[fname] = new_val
                        if src:
                            stored_field_sources[fname] = src
                        changes_to_log.append((fname, old_val, new_val, diff_kind))
                    else:
                        counts["other_source_values"] += 1

                changed = bool(changes_to_log)
                await conn.execute(
                    "UPDATE entities SET fields = $2::jsonb, field_sources = $3::jsonb, "
                    "parser_version = $4, confidence = $5, last_seen = $6, "
                    "seen_count = seen_count + 1, "
                    "updated_at = CASE WHEN $7 THEN $6 ELSE updated_at END "
                    "WHERE id = $1",
                    eid,
                    json.dumps(stored_fields),
                    json.dumps(stored_field_sources),
                    PARSER_VERSION,
                    conf,
                    now,
                    changed,
                )
                stored["parser_version"] = PARSER_VERSION
                first_src = sources[0] if sources else None
                evidence = (res.get("evidence") or "")[:500] or None
                for fname, old_val, new_val, ch_kind in changes_to_log:
                    await conn.execute(
                        "INSERT INTO entity_changes "
                        "(entity_id, field, old, new, kind, source, evidence, observed_at) "
                        "VALUES ($1, $2, $3::jsonb, $4::jsonb, $5, $6, $7, $8)",
                        eid,
                        fname,
                        json.dumps(old_val) if old_val is not None else None,
                        json.dumps(new_val),
                        ch_kind,
                        first_src,
                        evidence,
                        now,
                    )
                for url in sources:
                    await conn.execute(
                        "INSERT INTO entity_sources (entity_id, url, first_seen, last_seen) "
                        "VALUES ($1, $2, $3, $3) "
                        "ON CONFLICT (entity_id, url) DO UPDATE SET last_seen = EXCLUDED.last_seen",
                        eid,
                        url,
                        now,
                    )
                for k in keys:
                    if k not in key_to_eid:
                        await conn.execute(
                            "INSERT INTO entity_keys (type, key, entity_id) "
                            "VALUES ($1, $2, $3) ON CONFLICT (type, key) DO NOTHING",
                            t.name,
                            k,
                            eid,
                        )
                        key_to_eid[k] = eid
                counts["updated" if changed else "unchanged"] += 1

        return counts

    async def get(self, entity_id: int) -> dict | None:
        return await asyncio.wait_for(self._get(entity_id), timeout=self.timeout_s)

    async def _get(self, entity_id: int) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, type, fields, confidence, first_seen, last_seen, "
                "seen_count, updated_at FROM entities WHERE id = $1",
                entity_id,
            )
            if row is None:
                return None
            keys = [
                r["key"]
                for r in await conn.fetch(
                    "SELECT key FROM entity_keys WHERE entity_id = $1 ORDER BY key",
                    entity_id,
                )
            ]
            sources = [
                {
                    "url": r["url"],
                    "first_seen": r["first_seen"],
                    "last_seen": r["last_seen"],
                }
                for r in await conn.fetch(
                    "SELECT url, first_seen, last_seen FROM entity_sources "
                    "WHERE entity_id = $1 ORDER BY last_seen DESC",
                    entity_id,
                )
            ]
            changes = [
                {
                    "id": r["id"],
                    "field": r["field"],
                    "old": _jload(r["old"]) if r["old"] is not None else None,
                    "new": _jload(r["new"]),
                    "kind": r["kind"],
                    "source": r["source"],
                    "evidence": r["evidence"],
                    "observed_at": r["observed_at"],
                }
                for r in await conn.fetch(
                    "SELECT id, field, old, new, kind, source, evidence, observed_at "
                    "FROM entity_changes WHERE entity_id = $1 "
                    "ORDER BY observed_at DESC, id DESC LIMIT 100",
                    entity_id,
                )
            ]
        return {
            "id": row["id"],
            "type": row["type"],
            "fields": _jload(row["fields"]),
            "confidence": row["confidence"],
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "seen_count": row["seen_count"],
            "updated_at": row["updated_at"],
            "keys": keys,
            "sources": sources,
            "changes": changes,
        }

    async def search(
        self,
        type: str | None = None,
        q: str | None = None,
        seen_since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        return await asyncio.wait_for(
            self._search(type, q, seen_since, limit, offset), timeout=self.timeout_s
        )

    async def _search(
        self,
        type: str | None,
        q: str | None,
        seen_since: datetime | None,
        limit: int,
        offset: int,
    ) -> list[dict]:
        conds: list[str] = []
        args: list[Any] = []
        if type:
            args.append(type)
            conds.append(f"type = ${len(args)}")
        if q:
            args.append(f"%{_escape_like(q.lower())}%")
            idx = len(args)
            conds.append(
                f"(lower(fields->>'name') LIKE ${idx} ESCAPE '\\' "
                f"OR lower(fields->>'title') LIKE ${idx} ESCAPE '\\')"
            )
        if seen_since is not None:
            args.append(seen_since)
            conds.append(f"last_seen >= ${len(args)}")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        args.extend([limit, offset])
        sql = (
            "SELECT id, type, fields, confidence, first_seen, last_seen, seen_count, updated_at "
            f"FROM entities {where} "
            f"ORDER BY last_seen DESC, id DESC LIMIT ${len(args) - 1} OFFSET ${len(args)}"
        )
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [
            {
                "id": r["id"],
                "type": r["type"],
                "fields": _jload(r["fields"]),
                "confidence": r["confidence"],
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "seen_count": r["seen_count"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    async def changes(
        self,
        type: str | None = None,
        since: datetime | None = None,
        kinds: tuple[str, ...] = ("change",),
        limit: int = 100,
    ) -> list[dict]:
        return await asyncio.wait_for(
            self._changes(type, since, kinds, limit), timeout=self.timeout_s
        )

    async def _changes(
        self,
        type: str | None,
        since: datetime | None,
        kinds: tuple[str, ...],
        limit: int,
    ) -> list[dict]:
        conds: list[str] = []
        args: list[Any] = []
        if type:
            args.append(type)
            conds.append(f"e.type = ${len(args)}")
        if since is not None:
            args.append(since)
            conds.append(f"c.observed_at >= ${len(args)}")
        if kinds:
            args.append(list(kinds))
            conds.append(f"c.kind = ANY(${len(args)}::text[])")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        args.append(limit)
        sql = (
            "SELECT c.id, c.entity_id, e.type, "
            "coalesce(e.fields->>'name', e.fields->>'title') AS entity_name, "
            "c.field, c.old, c.new, c.kind, c.source, c.evidence, c.observed_at "
            "FROM entity_changes c JOIN entities e ON e.id = c.entity_id "
            f"{where} ORDER BY c.observed_at DESC, c.id DESC LIMIT ${len(args)}"
        )
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [
            {
                "id": r["id"],
                "entity_id": r["entity_id"],
                "type": r["type"],
                "entity_name": r["entity_name"],
                "field": r["field"],
                "old": _jload(r["old"]) if r["old"] is not None else None,
                "new": _jload(r["new"]),
                "kind": r["kind"],
                "source": r["source"],
                "evidence": r["evidence"],
                "observed_at": r["observed_at"],
            }
            for r in rows
        ]

    async def forget(
        self,
        type: str,
        *,
        entity_id: int | None = None,
        fields: dict | None = None,
    ) -> dict:
        return await asyncio.wait_for(
            self._forget(type, entity_id=entity_id, fields=fields),
            timeout=self.timeout_s,
        )

    async def _forget(
        self,
        type: str,
        *,
        entity_id: int | None = None,
        fields: dict | None = None,
    ) -> dict:
        t = TYPES[type]
        given_keys = entity_keys(t, fields) if fields else []
        async with self.pool.acquire() as conn, conn.transaction():
            eid = entity_id
            if eid is not None:
                found = await conn.fetchval(
                    "SELECT id FROM entities WHERE id = $1 AND type = $2",
                    eid,
                    type,
                )
                eid = found
            elif given_keys:
                eid = await conn.fetchval(
                    "SELECT entity_id FROM entity_keys "
                    "WHERE type = $1 AND key = ANY($2::text[]) LIMIT 1",
                    type,
                    given_keys,
                )

            keys_to_suppress = list(dict.fromkeys(given_keys))
            if eid is not None:
                db_keys = [
                    r["key"]
                    for r in await conn.fetch(
                        "SELECT key FROM entity_keys WHERE entity_id = $1",
                        eid,
                    )
                ]
                for k in db_keys:
                    if k not in keys_to_suppress:
                        keys_to_suppress.append(k)

            for k in keys_to_suppress:
                await conn.execute(
                    "INSERT INTO entity_suppressions (type, key) "
                    "VALUES ($1, $2) ON CONFLICT (type, key) DO NOTHING",
                    type,
                    k,
                )

            deleted = 0
            if eid is not None:
                await conn.execute("DELETE FROM entities WHERE id = $1", eid)
                deleted = 1

        return {"deleted": deleted, "suppressed_keys": len(keys_to_suppress)}

    async def purge(self, retention_days: int) -> int:
        if retention_days <= 0:
            return 0
        return await asyncio.wait_for(self._purge(retention_days), timeout=self.timeout_s)

    async def _purge(self, retention_days: int) -> int:
        async with self.pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM entities WHERE last_seen < now() - make_interval(days => $1)",
                retention_days,
            )
        return int(res.split()[-1])

    async def counts(self) -> dict:
        return await asyncio.wait_for(self._counts(), timeout=self.timeout_s)

    async def _counts(self) -> dict:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT type, count(*) AS n FROM entities GROUP BY type")
        by_type = {r["type"]: r["n"] for r in rows}
        return {"entities": sum(by_type.values()), "by_type": by_type}

    async def known_companies(self) -> dict[str, str]:
        now = time.monotonic()
        if self._known_companies_cache is not None:
            loaded_at, cached = self._known_companies_cache
            if now - loaded_at < KNOWN_COMPANIES_TTL_S:
                return cached
        try:
            data = await asyncio.wait_for(self._known_companies(), timeout=self.timeout_s)
        except Exception as e:
            log.warning("entity store known_companies failed: %r", e)
            return {}
        self._known_companies_cache = (now, data)
        return data

    async def _known_companies(self) -> dict[str, str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT fields->>'company' AS company, sum(seen_count) AS seen "
                "FROM entities "
                "WHERE type IN ('job', 'person') AND coalesce(fields->>'company', '') <> '' "
                "GROUP BY 1 "
                "ORDER BY seen DESC "
                "LIMIT 20000"
            )
        return filter_known_companies([(r["company"], r["seen"]) for r in rows])

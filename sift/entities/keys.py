"""Identity keys and field normalization for stored entities."""

from __future__ import annotations

import re
from typing import Any

from sift.pipeline.candidates import normalize_url
from sift.pipeline.find.normalize import company_key, fold
from sift.pipeline.find.types import EntityType

_PUNCT_SPACE_RE = re.compile(r"[^a-z0-9]+")
_DOI_PREFIX_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.I)


def normalize_key_part(kind: str, value: Any) -> str:
    """Normalize a single field value to a stable string for key building."""
    if value in (None, "", []):
        return ""
    if kind == "company":
        return company_key(str(value))
    if kind in ("text", "role", "location"):
        return _PUNCT_SPACE_RE.sub(" ", fold(str(value))).strip()
    if kind == "date":
        return str(value).strip()
    return str(value).strip().lower()


def normalize_for_compare(kind: str, value: Any) -> Any:
    """Normalize a field value for change-detection comparison."""
    if value in (None, "", []):
        return None
    if kind == "url":
        return normalize_url(str(value).strip())
    if kind == "list":
        if isinstance(value, (list, tuple, set)):
            items = [_PUNCT_SPACE_RE.sub(" ", fold(str(x))).strip() for x in value]
            return sorted(x for x in items if x)
        return [_PUNCT_SPACE_RE.sub(" ", fold(str(value))).strip()]
    if kind in ("int", "float", "year", "money"):
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value).strip().lower()
    if kind == "bool":
        return bool(value)
    return normalize_key_part(kind, value)


def entity_keys(t: EntityType, fields: dict) -> list[str]:
    """Return all identity keys for one record, strongest first, deduplicated."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(k: str) -> None:
        if k and k not in seen:
            seen.add(k)
            out.append(k)

    if t.name == "paper" and fields.get("doi"):
        doi = _DOI_PREFIX_RE.sub("", str(fields["doi"]).strip()).lower()
        if doi:
            _add(f"doi:{doi}")
    elif t.name == "person" and fields.get("profile_url"):
        u = normalize_url(str(fields["profile_url"]).strip())
        if u:
            _add(f"url:{u}")
    elif t.name in ("job", "event") and fields.get("url"):
        u = normalize_url(str(fields["url"]).strip())
        if u:
            _add(f"url:{u}")

    parts: list[str] = []
    for k in t.key:
        raw = fields.get(k)
        if raw in (None, "", []):
            parts = []
            break
        norm = normalize_key_part(t.kind(k), raw)
        if not norm:
            parts = []
            break
        if t.name == "paper" and k == "title" and len(norm.split()) < 4:
            parts = []
            break
        parts.append(norm)
    if parts:
        _add("fields:" + "|".join(parts))

    return out


def primary_key(keys: list[str]) -> str | None:
    """Return the strongest identity key, or ``None``."""
    return keys[0] if keys else None


def missing_key_fields(t: EntityType, fields: dict) -> list[str]:
    """Return which key fields are missing (or too short) when no key could be built."""
    if entity_keys(t, fields):
        return []
    missing: list[str] = []
    for k in t.key:
        raw = fields.get(k)
        norm = normalize_key_part(t.kind(k), raw) if raw not in (None, "", []) else ""
        if not norm:
            missing.append(k)
        elif t.name == "paper" and k == "title" and len(norm.split()) < 4:
            missing.append("title (too short)")
    return missing

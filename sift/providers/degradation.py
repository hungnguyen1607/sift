"""Per-request collector for short, human-readable degradation notes.

Notes describe sources that failed, were skipped (cooling), or were retried
during one request. Routes wrap a request in ``collect()``; anything below can
call ``note()`` without knowing whether anyone is listening. Child asyncio
tasks share the list because tasks copy the context, and the list is the same
object.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_NOTES: ContextVar[list[str] | None] = ContextVar("_NOTES", default=None)
_UNAVAIL: ContextVar[dict[str, str] | None] = ContextVar("_UNAVAIL", default=None)
MAX_NOTES = 20
_UNAVAIL_PREFIX = "unavailable: "
_UNAVAIL_CAP = 4


@contextmanager
def collect() -> Iterator[list[str]]:
    """Collect degradation notes for the duration of one request."""
    notes: list[str] = []
    unavail: dict[str, str] = {}
    t_notes = _NOTES.set(notes)
    t_unavail = _UNAVAIL.set(unavail)
    try:
        yield notes
    finally:
        _UNAVAIL.reset(t_unavail)
        _NOTES.reset(t_notes)


def _parse_unavailable(message: str) -> dict[str, str]:
    """Parse ``'unavailable: name (reason), ...'`` into ``{name: reason}``."""
    body = message.removeprefix(_UNAVAIL_PREFIX).strip()
    body = re.sub(r",?\s*\+\d+\s+more$", "", body).strip()
    if not body:
        return {}
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(body):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0 and body[i : i + 2] == ", ":
            parts.append(body[start:i].strip())
            start = i + 2
    parts.append(body[start:].strip())

    out: dict[str, str] = {}
    for part in parts:
        if " (" in part and part.endswith(")"):
            name, reason = part.split(" (", 1)
            name = name.strip()
            reason = reason[:-1].strip()
            if name:
                out[name] = reason
    return out


def format_unavailable(entries: dict[str, str]) -> str | None:
    """Build a sorted, capped ``'unavailable: ...'`` summary note."""
    if not entries:
        return None
    items = sorted(
        entries.items(),
        key=lambda kv: (1 if kv[1].startswith("cooling down") else 0, kv[0]),
    )
    shown = ", ".join(f"{n} ({r})" for n, r in items[:_UNAVAIL_CAP])
    extra = f", +{len(items) - _UNAVAIL_CAP} more" if len(items) > _UNAVAIL_CAP else ""
    return f"{_UNAVAIL_PREFIX}{shown}{extra}"


def note_unavailable(entries: dict[str, str]) -> None:
    """Merge unavailable engines into the current request and rebuild the summary note."""
    notes = _NOTES.get()
    unavail = _UNAVAIL.get()
    if notes is None or unavail is None or not entries:
        return
    for name, reason in entries.items():
        if name and reason:
            unavail[name] = reason
    formatted = format_unavailable(unavail)
    if not formatted:
        return
    for i, existing in enumerate(notes):
        if existing.startswith(_UNAVAIL_PREFIX):
            notes[i] = formatted
            return
    if len(notes) < MAX_NOTES:
        notes.append(formatted)


def note(message: str) -> None:
    """Record one degradation note in the current request, if collecting."""
    notes = _NOTES.get()
    if notes is None:
        return
    msg = message.strip()
    if not msg:
        return
    if msg.startswith(_UNAVAIL_PREFIX):
        note_unavailable(_parse_unavailable(msg))
        return
    if msg in notes or len(notes) >= MAX_NOTES:
        return
    notes.append(msg)


def current() -> list[str]:
    """Return a copy of the current request's notes, or ``[]``."""
    notes = _NOTES.get()
    return list(notes) if notes is not None else []


def format_note(sources: list[str]) -> str | None:
    """Format degraded sources for MCP/CLI output, or ``None`` when empty."""
    if not sources:
        return None
    shown = ", ".join(sources[:3])
    extra = f", and {len(sources) - 3} more" if len(sources) > 3 else ""
    return (
        f"Note: some sources were unavailable ({shown}{extra}); "
        "results may be incomplete. Retry later for a fuller answer."
    )

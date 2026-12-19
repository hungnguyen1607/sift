"""Pure relevance, dictionary, and URL sanity checks for SearXNG results.

Kept in ``sift.providers`` (no imports from ``sift.pipeline``). Keep
``DICTIONARY_HOSTS`` in sync with ``eval/source_health.py``'s list, which may
stay shorter.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

# Host suffixes (or host/path_prefix) for dictionary sites. Keep in sync with
# eval/source_health.py's DICTIONARY_HOSTS, which may stay shorter.
DICTIONARY_HOSTS: tuple[str, ...] = (
    "merriam-webster.com",
    "dictionary.cambridge.org",
    "thefreedictionary.com",
    "collinsdictionary.com",
    "wiktionary.org",
    "vocabulary.com",
    "dictionary.com",
    "oxfordlearnersdictionaries.com",
    "britannica.com/dictionary",
    "wordreference.com",
    "yourdictionary.com",
)

STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "near",
        "best",
        "top",
        "find",
        "list",
        "site",
        "or",
        "in",
        "at",
        "of",
        "to",
        "a",
        "an",
        "on",
        "by",
        "who",
        "are",
        "is",
    }
)

_DEFINITION_CUES: tuple[str, ...] = (
    "define ",
    "definition",
    "meaning of",
    "meaning",
    "what does",
    "what is a ",
    "what is an ",
    "synonym",
    "antonym",
    "pronounce",
    "pronunciation",
    "etymology",
    "dictionary",
)

_OPERATOR_RE = re.compile(r"^(?:site|inurl|intitle|filetype):", re.I)


def query_words(query: str) -> list[str]:
    """Extract the content words that decide result relevance."""
    cleaned = re.sub(r'[()"]', " ", query or "")
    kept: list[str] = []
    for tok in cleaned.split():
        if tok == "OR" or tok.startswith("-") or _OPERATOR_RE.match(tok):
            continue
        kept.append(tok)
    out: list[str] = []
    seen: set[str] = set()
    for w in re.findall(r"[a-z0-9]+", " ".join(kept).lower()):
        if len(w) >= 3 and w not in STOP_WORDS and w not in seen:
            seen.add(w)
            out.append(w)
    return out


def is_related(words: list[str], title: str, snippet: str) -> bool:
    """True when ``words`` is empty or at least one word prefix-matches the text."""
    if not words:
        return True
    tokens = re.findall(r"[a-z0-9]+", f"{title} {snippet}".lower())
    return any(tok.startswith(w[:5]) for w in words for tok in tokens)


def is_dictionary(url: str) -> bool:
    """True when ``url`` points to a known dictionary host (or path prefix)."""
    u = urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    for entry in DICTIONARY_HOSTS:
        if "/" in entry:
            d_host, d_path = entry.split("/", 1)
            if (host == d_host or host.endswith("." + d_host)) and u.path.startswith("/" + d_path):
                return True
        elif host == entry or host.endswith("." + entry):
            return True
    return False


def wants_definition(query: str) -> bool:
    """True when the query looks like a definition or word-meaning request."""
    q = (query or "").lower()
    return any(cue in q for cue in _DEFINITION_CUES)


def is_broken(url: str) -> bool:
    """True when ``url`` has no hostname or a non-HTTP(S) scheme."""
    u = urlsplit(url)
    return u.scheme not in ("http", "https") or not u.hostname


_SITE_OP_RE = re.compile(r"(?:^|[\s(])site:([^\s)\"]+)", re.I)


def site_targets(query: str) -> list[str]:
    """Extract normalized ``site:`` targets from ``query``."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _SITE_OP_RE.findall(query or ""):
        t = raw.lower().removeprefix("www.").rstrip("/")
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def on_site(url: str, target: str) -> bool:
    """True when ``url`` matches ``target`` (host suffix + optional path prefix).

    Mirrors ``sift.pipeline.verticals.urls.on_site`` while keeping
    ``sift.providers`` independent of ``sift.pipeline``.
    """
    u = urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    t = target.lower().removeprefix("www.").rstrip("/")
    t_host, _, t_path = t.partition("/")
    if host != t_host and not host.endswith("." + t_host):
        return False
    if t_path and not u.path.lower().startswith("/" + t_path):
        return False
    return True

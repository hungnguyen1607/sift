"""Credibility: how much to believe a record, from where it came from, how
many independent sources agree, whether they conflict, and how complete it is."""

from __future__ import annotations

from urllib.parse import urlsplit

STRUCTURED = 0.9  # the page's own schema.org markup
PLATFORM = 0.75  # an established profile, job, store, events or research platform
WEB = 0.6  # a general web result
WEAK = 0.4  # forums, social posts, content farms

PLATFORMS = (
    "linkedin.com",
    "github.com",
    "crunchbase.com",
    "orcid.org",
    "lever.co",
    "greenhouse.io",
    "ashbyhq.com",
    "indeed.com",
    "workday.com",
    "openalex.org",
    "arxiv.org",
    "doi.org",
    "semanticscholar.org",
    "eventbrite.com",
    "meetup.com",
    "lu.ma",
    "openstreetmap.org",
    "tripadvisor.com",
    "yelp.com",
    "wikipedia.org",
    "gov",
    "edu",
)
WEAK_HOSTS = (
    "reddit.com",
    "quora.com",
    "pinterest.com",
    "facebook.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
)


def host(url: str) -> str:
    h = (urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def source_trust(url: str, structured: bool = False) -> float:
    h = host(url)
    if structured:
        return STRUCTURED
    if any(h == p or h.endswith("." + p) for p in WEAK_HOSTS):
        return WEAK
    if any(h == p or h.endswith("." + p) for p in PLATFORMS):
        return PLATFORM
    return WEB


def confidence(
    rec: dict, matched: dict, fill: float, relaxed: frozenset[str] = frozenset()
) -> float:
    """0..1 from: best source, +0.08 per extra independent host (max +0.24),
    -0.15 per failed soft check, -0.2 if sources conflict, +0.1 x completeness."""
    sources = rec.get("_sources") or []
    best = max((source_trust(u, rec.get("_structured", False)) for u in sources), default=WEB)
    hosts = {host(u) for u in sources}
    score = best + min(0.24, 0.08 * max(0, len(hosts) - 1))
    soft = ("location", "seniority", "remote", "role_detail", "role_in_title", *relaxed)
    score -= 0.15 * sum(1 for k in soft if matched.get(k) is False)
    # The topic is what the question is about ("rust crates" for maintainers):
    # missing it usually means the wrong sense of the role, so it costs more.
    if matched.get("topic") is False:
        score -= 0.3
    if matched.get("subject") is False:  # events: not about the asked thing
        score -= 0.3
    score -= 0.1 * sum(1 for v in matched.values() if v is None)  # couldn't check
    if rec.get("_conflicts"):
        score -= 0.2
    score += 0.1 * fill
    return round(max(0.0, min(1.0, score)), 2)


def label(score: float) -> str:
    return "high" if score >= 0.8 else "medium" if score >= 0.6 else "low"

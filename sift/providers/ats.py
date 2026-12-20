"""Public JSON API adapters for Greenhouse, Lever, and Ashby job boards."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from redis.exceptions import RedisError

from sift.providers.base import Candidate

log = logging.getLogger(__name__)
_CACHE_PREFIX = "sift:ats:"

_GREENHOUSE_HOSTS = frozenset(
    {"job-boards.greenhouse.io", "boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
)
_LEVER_HOSTS = frozenset({"jobs.lever.co", "jobs.eu.lever.co"})
_ASHBY_HOSTS = frozenset({"jobs.ashbyhq.com"})
_NON_COMPANY_SLUGS = frozenset({"embed", "v1", "api", "jobs"})

JOB_KEYS = (
    "title",
    "company",
    "location",
    "remote",
    "employment_type",
    "posted",
    "url",
    "department",
    "ats_id",
)


@dataclass(frozen=True)
class AtsBoard:
    kind: str  # "greenhouse" | "lever" | "ashby"
    slug: str  # lowercased
    slug_original: str  # as first seen in URL
    eu: bool = False


def board_from_url(url: str) -> AtsBoard | None:
    """Parse a Greenhouse, Lever, or Ashby board/job URL into an ``AtsBoard``."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    segs = [s for s in parts.path.split("/") if s]

    if host == "boards.greenhouse.io" and segs[:2] == ["embed", "job_board"]:
        raw_slug = (parse_qs(parts.query).get("for") or [""])[0].strip()
        if not raw_slug or raw_slug.isdigit() or raw_slug.lower() in _NON_COMPANY_SLUGS:
            return None
        return AtsBoard(kind="greenhouse", slug=raw_slug.lower(), slug_original=raw_slug, eu=False)

    if host in _GREENHOUSE_HOSTS:
        kind = "greenhouse"
        eu = host == "job-boards.eu.greenhouse.io"
    elif host in _LEVER_HOSTS:
        kind = "lever"
        eu = host == "jobs.eu.lever.co"
    elif host in _ASHBY_HOSTS:
        kind = "ashby"
        eu = False
    else:
        return None

    if not segs:
        return None
    raw_slug = segs[0].strip()
    if not raw_slug or raw_slug.isdigit() or raw_slug.lower() in _NON_COMPANY_SLUGS:
        return None
    return AtsBoard(kind=kind, slug=raw_slug.lower(), slug_original=raw_slug, eu=eu)


def _iso_date(val: Any) -> str | None:
    if not val:
        return None
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(val / 1000.0, tz=UTC).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    s = str(val).strip()
    if len(s) >= 10:
        cand = s[:10]
        try:
            return date.fromisoformat(cand).isoformat()
        except ValueError:
            return None
    return None


def _blank_job(**kwargs: Any) -> dict[str, Any]:
    out = dict.fromkeys(JOB_KEYS)
    out.update(kwargs)
    return out


def normalize_greenhouse(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    out: list[dict[str, Any]] = []
    for j in data.get("jobs") or []:
        if not isinstance(j, dict):
            continue
        title = (j.get("title") or "").strip()
        url = (j.get("absolute_url") or "").strip()
        if not title or not url:
            continue
        loc_obj = j.get("location")
        loc = (loc_obj.get("name") if isinstance(loc_obj, dict) else None) or None
        remote = True if (loc and "remote" in loc.lower()) else None
        depts = j.get("departments") or []
        dept = None
        if isinstance(depts, list) and depts and isinstance(depts[0], dict):
            dept = depts[0].get("name") or None
        posted = _iso_date(j.get("first_published") or j.get("updated_at"))
        ats_id = str(j["id"]) if j.get("id") is not None else None
        out.append(
            _blank_job(
                title=title,
                location=loc,
                remote=remote,
                posted=posted,
                url=url,
                department=dept,
                ats_id=ats_id,
            )
        )
    return out


def normalize_lever(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for j in data:
        if not isinstance(j, dict):
            continue
        title = (j.get("text") or "").strip()
        url = (j.get("hostedUrl") or "").strip()
        if not title or not url:
            continue
        cats = j.get("categories") if isinstance(j.get("categories"), dict) else {}
        loc = cats.get("location") or None
        wp = str(j.get("workplaceType") or "").lower()
        remote = True if (wp == "remote" or (loc and "remote" in loc.lower())) else None
        out.append(
            _blank_job(
                title=title,
                location=loc,
                remote=remote,
                employment_type=cats.get("commitment") or None,
                posted=_iso_date(j.get("createdAt")),
                url=url,
                department=cats.get("team") or None,
                ats_id=str(j["id"]) if j.get("id") is not None else None,
            )
        )
    return out


def normalize_ashby(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    out: list[dict[str, Any]] = []
    for j in data.get("jobs") or []:
        if not isinstance(j, dict):
            continue
        title = (j.get("title") or "").strip()
        url = (j.get("jobUrl") or "").strip()
        if not title or not url:
            continue
        is_remote = j.get("isRemote")
        wp = str(j.get("workplaceType") or "").lower()
        if isinstance(is_remote, bool):
            remote: bool | None = True if is_remote else (True if wp == "remote" else is_remote)
        elif wp == "remote":
            remote = True
        else:
            remote = None
        out.append(
            _blank_job(
                title=title,
                location=j.get("location") or None,
                remote=remote,
                employment_type=j.get("employmentType") or None,
                posted=_iso_date(j.get("publishedAt")),
                url=url,
                department=j.get("department") or None,
                ats_id=str(j["id"]) if j.get("id") is not None else None,
            )
        )
    return out


def to_candidate(job: dict[str, Any], kind: str) -> Candidate:
    company = job.get("company")
    title = f"{job['title']} at {company}" if company else job["title"]
    parts = (job.get("location"), job.get("department"), job.get("employment_type"))
    snippet = ", ".join(str(x) for x in parts if x)
    published = None
    if job.get("posted"):
        try:
            d = date.fromisoformat(str(job["posted"])[:10])
            published = datetime(d.year, d.month, d.day, tzinfo=UTC)
        except ValueError:
            published = None
    return Candidate(
        url=job["url"],
        title=title,
        snippet=snippet,
        source=kind,
        published=published,
        extra={"ats_job": job},
    )


@dataclass
class AtsFetch:
    jobs: list[dict[str, Any]]
    error: str | None = None  # e.g. "greenhouse:acme: timeout"
    missing: bool = False  # True when the API said 404 (now or cached)
    board_name: str | None = None  # Greenhouse board name, else None


def slug_guesses(company_name: str) -> list[str]:
    """Generate at most 2 safe ATS slug guesses for a company name."""
    from sift.pipeline.find.normalize import company, company_key, fold

    key = company_key(company_name or "")
    if len(key) < 4:
        return []
    words = re.findall(r"[a-z0-9]+", fold(company(company_name) or ""))
    out = [key]
    if len(words) > 1:
        hyphen = "-".join(words)
        if hyphen not in out:
            out.append(hyphen)
    return out[:2]


def names_match(a: str | None, b: str | None) -> bool:
    """True if two company names match by normalized company key."""
    from sift.pipeline.find.normalize import company_key

    ka, kb = company_key(a or ""), company_key(b or "")
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    return len(short) >= 4 and long.startswith(short)


_KIND_ORDER = {"greenhouse": 0, "ashby": 1, "lever": 2}  # tie-break: keep the earlier one


def _title_key(title: str) -> str:
    from sift.pipeline.find.normalize import fold

    return re.sub(r"\s+", " ", fold(title or "")).strip()


def drop_mirror_boards(
    got: list[tuple[AtsBoard, list[dict]]],
) -> tuple[list[tuple[AtsBoard, list[dict]]], list[str]]:
    """Two boards of one company that list mostly the same jobs (a company
    moving between systems keeps both live for a while): keep one.
    Returns (kept boards in their original order, ["kind:slug", ...] dropped)."""
    titles = [{_title_key(j.get("title") or "") for j in jobs} - {""} for _, jobs in got]
    order = sorted(
        range(len(got)),
        key=lambda i: (-len(got[i][1]), _KIND_ORDER.get(got[i][0].kind, 9)),
    )
    kept_idx: list[int] = []
    dropped: list[str] = []
    for i in order:
        a = titles[i]
        mirror = False
        for k in kept_idx:
            b = titles[k]
            small = min(len(a), len(b))
            if small >= 3 and len(a & b) / small >= 0.8:
                mirror = True
                break
        if mirror:
            dropped.append(f"{got[i][0].kind}:{got[i][0].slug}")
        else:
            kept_idx.append(i)
    keep = set(kept_idx)
    return [g for i, g in enumerate(got) if i in keep], dropped


async def discover_boards(
    client: AtsClient,
    company_name: str,
    company_from: str | None,
    skip: set[tuple[str, str]],
) -> tuple[list[tuple[AtsBoard, AtsFetch, str]], int]:
    """Guess and probe ATS boards for ``company_name``.

    Returns ``(accepted, n_tried)`` where each accepted item is
    ``(board, fetch_result, display_company_name)``.
    """
    guesses = slug_guesses(company_name)
    pairs = [
        (kind, slug)
        for kind in ("greenhouse", "lever", "ashby")
        for slug in guesses
        if (kind, slug) not in skip
    ]
    if not pairs:
        return [], 0
    boards = [AtsBoard(kind=k, slug=s, slug_original=s, eu=False) for k, s in pairs]
    results = await asyncio.gather(
        *(client.fetch_board(b, company_hint=company_name) for b in boards)
    )
    accepted: list[tuple[AtsBoard, AtsFetch, str]] = []
    for board, res in zip(boards, results, strict=True):
        if res.error or res.missing or not res.jobs:
            continue
        if board.kind == "greenhouse":
            if res.board_name and names_match(res.board_name, company_name):
                accepted.append((board, res, res.board_name))
        elif company_from in ("text", "known", "filter"):
            accepted.append((board, res, company_name))
    return accepted, len(pairs)


class AtsClient:
    """Fetches and caches public ATS board listings."""

    def __init__(self, http: httpx.AsyncClient, redis: Any, settings: Any):
        self.http = http
        self.redis = redis
        self.settings = settings

    @staticmethod
    def _cache_key(board: AtsBoard) -> str:
        return f"{_CACHE_PREFIX}{board.kind}:{board.slug}"

    async def _cache_get(self, key: str) -> str | None:
        if self.redis is None:
            return None
        try:
            val = await self.redis.get(key)
        except RedisError:
            return None
        if val is None:
            return None
        return val.decode() if isinstance(val, bytes) else str(val)

    async def _cache_set(self, key: str, value: str, ttl: int) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.set(key, value, ex=ttl)
        except RedisError:
            pass

    async def fetch(
        self, board: AtsBoard, company_hint: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        r = await self.fetch_board(board, company_hint)
        return r.jobs, r.error

    async def fetch_board(self, board: AtsBoard, company_hint: str | None = None) -> AtsFetch:
        key = self._cache_key(board)
        cached = await self._cache_get(key)
        if cached is not None:
            if cached == "missing":
                return AtsFetch([], None, missing=True)
            try:
                data = json.loads(cached)
                if isinstance(data, dict) and isinstance(data.get("jobs"), list):
                    return AtsFetch(data["jobs"], None, False, data.get("name"))
                if isinstance(data, list):
                    return AtsFetch(data, None, False, None)
            except ValueError:
                pass

        ua = getattr(
            self.settings, "user_agent", "Sift/0.1 (+https://github.com/hungnguyen1607/sift)"
        )
        timeout = float(getattr(self.settings, "ats_timeout_s", 4.0))
        headers = {"User-Agent": ua}
        slug = board.slug_original or board.slug
        fallback_company = company_hint or slug.replace("-", " ").title()
        board_name: str | None = None

        try:
            if board.kind == "greenhouse":
                jobs_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"
                board_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}"
                r_jobs, r_board = await asyncio.gather(
                    self.http.get(jobs_url, headers=headers, timeout=timeout),
                    self.http.get(board_url, headers=headers, timeout=timeout),
                )
                if r_jobs.status_code == 404 and board.eu:
                    eu_url = (
                        f"https://boards-api.eu.greenhouse.io/v1/boards/{slug}/jobs?content=false"
                    )
                    r_jobs = await self.http.get(eu_url, headers=headers, timeout=timeout)
                if r_jobs.status_code == 404:
                    await self._cache_set(key, "missing", int(self.settings.ats_missing_ttl_s))
                    return AtsFetch([], None, missing=True)
                if r_jobs.status_code != 200:
                    return AtsFetch([], f"{board.kind}:{board.slug}: HTTP {r_jobs.status_code}")
                raw_jobs = normalize_greenhouse(r_jobs.json())
                if r_board.status_code == 200:
                    try:
                        bdata = r_board.json()
                        if isinstance(bdata, dict) and bdata.get("name"):
                            board_name = str(bdata["name"]).strip()
                    except ValueError:
                        board_name = None
                company = board_name or fallback_company
            elif board.kind == "lever":
                host = "api.eu.lever.co" if board.eu else "api.lever.co"
                url = f"https://{host}/v0/postings/{slug}?mode=json"
                resp = await self.http.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 404:
                    await self._cache_set(key, "missing", int(self.settings.ats_missing_ttl_s))
                    return AtsFetch([], None, missing=True)
                if resp.status_code != 200:
                    return AtsFetch([], f"{board.kind}:{board.slug}: HTTP {resp.status_code}")
                raw_jobs = normalize_lever(resp.json())
                company = fallback_company
            elif board.kind == "ashby":
                url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false"
                resp = await self.http.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 404:
                    await self._cache_set(key, "missing", int(self.settings.ats_missing_ttl_s))
                    return AtsFetch([], None, missing=True)
                if resp.status_code != 200:
                    return AtsFetch([], f"{board.kind}:{board.slug}: HTTP {resp.status_code}")
                raw_jobs = normalize_ashby(resp.json())
                company = fallback_company
            else:
                return AtsFetch([], f"{board.kind}:{board.slug}: unsupported")
        except httpx.TimeoutException:
            return AtsFetch([], f"{board.kind}:{board.slug}: timeout")
        except (httpx.HTTPError, ValueError) as exc:
            return AtsFetch([], f"{board.kind}:{board.slug}: {type(exc).__name__}")

        max_jobs = int(getattr(self.settings, "ats_max_jobs_per_board", 500))
        jobs = [{**j, "company": company} for j in raw_jobs[:max_jobs]]
        await self._cache_set(
            key,
            json.dumps({"jobs": jobs, "name": board_name}),
            int(self.settings.ats_cache_ttl_s),
        )
        return AtsFetch(jobs, None, False, board_name)


class AtsBoards:
    """Postgres registry of discovered Greenhouse / Lever / Ashby job boards."""

    def __init__(self, pool: Any, *, timeout_s: float = 2.0):
        self.pool = pool
        self.timeout_s = timeout_s

    async def remember(self, board: AtsBoard, company: str | None) -> None:
        try:
            await asyncio.wait_for(self._remember(board, company), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards remember failed: %r", exc)

    async def _remember(self, board: AtsBoard, company: str | None) -> None:
        from sift.pipeline.find.normalize import company_key

        clean_co = (company or "").strip() or None
        ck = company_key(clean_co) if clean_co else None
        if ck == "":
            ck = None
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ats_boards "
                "(kind, slug, slug_original, eu, company, company_key, first_seen, last_seen) "
                "VALUES ($1, $2, $3, $4, $5, $6, now(), now()) "
                "ON CONFLICT (kind, slug) DO UPDATE SET "
                "last_seen = now(), "
                "company = COALESCE(ats_boards.company, EXCLUDED.company), "
                "company_key = COALESCE(ats_boards.company_key, EXCLUDED.company_key)",
                board.kind,
                board.slug,
                board.slug_original,
                board.eu,
                clean_co,
                ck,
            )

    async def for_company(self, company: str, limit: int = 3) -> list[tuple[AtsBoard, str | None]]:
        try:
            return await asyncio.wait_for(self._for_company(company, limit), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards for_company failed: %r", exc)
            return []

    async def _for_company(self, company: str, limit: int) -> list[tuple[AtsBoard, str | None]]:
        from sift.pipeline.find.normalize import company_key

        ck = company_key(company)
        if not ck:
            return []
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT kind, slug, slug_original, eu, company FROM ats_boards "
                "WHERE company_key = $1 OR slug = $1 "
                "ORDER BY (missing_since IS NOT NULL), last_seen DESC LIMIT $2",
                ck,
                limit,
            )
        return [
            (AtsBoard(r["kind"], r["slug"], r["slug_original"], r["eu"]), r["company"])
            for r in rows
        ]

    async def mark_fetched(self, board: AtsBoard, job_count: int) -> None:
        try:
            await asyncio.wait_for(self._mark_fetched(board, job_count), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards mark_fetched failed: %r", exc)

    async def _mark_fetched(self, board: AtsBoard, job_count: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ats_boards SET last_fetched = now(), last_job_count = $3, "
                "missing_since = NULL WHERE kind = $1 AND slug = $2",
                board.kind,
                board.slug,
                job_count,
            )

    async def mark_missing(self, board: AtsBoard) -> None:
        try:
            await asyncio.wait_for(self._mark_missing(board), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards mark_missing failed: %r", exc)

    async def _mark_missing(self, board: AtsBoard) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ats_boards SET last_fetched = now(), last_job_count = 0, "
                "missing_since = COALESCE(missing_since, now()) "
                "WHERE kind = $1 AND slug = $2",
                board.kind,
                board.slug,
            )

    async def count(self) -> int:
        try:
            return await asyncio.wait_for(self._count(), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards count failed: %r", exc)
            return 0

    async def _count(self) -> int:
        async with self.pool.acquire() as conn:
            return int(await conn.fetchval("SELECT count(*) FROM ats_boards") or 0)

    async def count_missing(self) -> int:
        try:
            return await asyncio.wait_for(self._count_missing(), timeout=self.timeout_s)
        except Exception as exc:
            log.warning("ats_boards count_missing failed: %r", exc)
            return 0

    async def _count_missing(self) -> int:
        async with self.pool.acquire() as conn:
            return int(
                await conn.fetchval(
                    "SELECT count(*) FROM ats_boards WHERE missing_since IS NOT NULL"
                )
                or 0
            )

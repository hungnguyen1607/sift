"""Measure Sift's data layer from a find replay recording:
1. Per-engine result quality (broken links, dictionary pages, unrelated results).
2. Per-type page fetch breakdown (schema, no schema, not HTML, cut off, failed).
3. Failure reasons and top failing hosts.

Run:
    .venv/bin/python eval/source_health.py eval/replay/2026-12-18
    .venv/bin/python eval/source_health.py eval/replay/2026-12-18 \
        --out eval/runs/2026-12-18-source-health.md
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from sift.pipeline.find.replay import load_captures

DICTIONARY_HOSTS = (
    "merriam-webster.com",
    "dictionary.cambridge.org",
    "thefreedictionary.com",
    "collinsdictionary.com",
    "wiktionary.org",
    "vocabulary.com",
    "dictionary.com",
)
STOP = {"the", "and", "for", "with", "from", "near", "best", "top", "find", "list"}
_TYPE_ORDER = ("person", "job", "product", "place", "event", "paper")


def engine_of(cand: dict) -> str:
    eng = (cand.get("extra") or {}).get("engine")
    if isinstance(eng, str) and eng:
        return eng
    return cand.get("source") or "unknown"


def is_broken(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme not in ("http", "https") or not u.hostname


def host_of(url: str) -> str:
    h = (urlsplit(url).hostname or "").lower()
    if not h:
        return "(no host)"
    return h[4:] if h.startswith("www.") else h


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3 and w not in STOP}


def is_unrelated(search_text: str, cand: dict) -> bool:
    sw = words(search_text)
    if not sw:
        return False
    hay = f"{cand.get('title') or ''} {cand.get('snippet') or ''}".lower()
    tokens = re.findall(r"[a-z0-9]+", hay)
    return not any(tok.startswith(w[:5]) for w in sw for tok in tokens)


def reason_group(reason: str | None) -> str:
    if not reason:
        return "unknown (recorded before reasons)"
    if reason.startswith("HTTP "):
        return reason
    if "codec can't" in reason:
        return "bad characters in URL"
    return re.sub(r"'[^']*'", "'X'", reason)


def engine_table(captures: dict) -> dict[str, dict]:
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"results": 0, "broken": 0, "dictionary": 0, "unrelated": 0}
    )
    for cap in captures.values():
        for key, cands in (cap.get("gathers") or {}).items():
            search_text = key.split("|", 2)[2] if key.count("|") >= 2 else key
            for c in cands:
                row = counts[engine_of(c)]
                row["results"] += 1
                url = c.get("url") or ""
                if is_broken(url):
                    row["broken"] += 1
                    continue
                h = host_of(url)
                if any(h == d or h.endswith("." + d) for d in DICTIONARY_HOSTS):
                    row["dictionary"] += 1
                elif is_unrelated(search_text, c):
                    row["unrelated"] += 1
    return dict(counts)


def page_table(captures: dict) -> dict[str, dict]:
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "questions": 0,
            "searches": 0,
            "empty_searches": 0,
            "results": 0,
            "pages": 0,
            "schema": 0,
            "no_schema": 0,
            "not_html": 0,
            "cancelled": 0,
            "failed": 0,
        }
    )
    for cap in captures.values():
        t = (cap.get("meta") or {}).get("type_hint") or "unknown"
        row = counts[t]
        row["questions"] += 1
        gathers = cap.get("gathers") or {}
        row["searches"] += len(gathers)
        for cands in gathers.values():
            if not cands:
                row["empty_searches"] += 1
            row["results"] += len(cands)
        pages = cap.get("pages") or {}
        row["pages"] += len(pages)
        for p in pages.values():
            if p.get("error"):
                row["failed"] += 1
            elif p.get("cancelled"):
                row["cancelled"] += 1
            elif not p.get("is_html"):
                row["not_html"] += 1
            elif p.get("body"):
                row["schema"] += 1
            else:
                row["no_schema"] += 1
    return dict(counts)


def failure_table(captures: dict) -> dict[str, dict]:
    by_reason: dict[str, Counter[str]] = defaultdict(Counter)
    totals: Counter[str] = Counter()
    for cap in captures.values():
        for url, p in (cap.get("pages") or {}).items():
            if p.get("error"):
                grp = reason_group(p.get("reason"))
                totals[grp] += 1
                by_reason[grp][host_of(url)] += 1
    out: dict[str, dict] = {}
    for grp, total in totals.most_common():
        hosts = sorted(by_reason[grp].items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        out[grp] = {"count": total, "hosts": hosts}
    return out


def no_schema_hosts(captures: dict, n: int = 10) -> list[tuple[str, int]]:
    counts: Counter[str] = Counter()
    for cap in captures.values():
        for url, p in (cap.get("pages") or {}).items():
            if (
                not p.get("error")
                and not p.get("cancelled")
                and p.get("is_html")
                and not p.get("body")
            ):
                counts[host_of(url)] += 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def render(captures: dict, title: str) -> str:
    eng = engine_table(captures)
    pg = page_table(captures)
    fail = failure_table(captures)
    no_sc = no_schema_hosts(captures)

    lines = [f"# Source health: {title}", ""]

    lines.append("## Engines")
    lines.append("| engine | results | broken | dictionary | unrelated | unusable % |")
    lines.append("|---|---|---|---|---|---|")
    total_res = 0
    total_broken = 0
    for name, r in sorted(eng.items(), key=lambda kv: (-kv[1]["results"], kv[0])):
        res = r["results"]
        unusable = r["broken"] + r["dictionary"] + r["unrelated"]
        pct = (100.0 * unusable / res) if res else 0.0
        total_res += res
        total_broken += r["broken"]
        lines.append(
            f"| {name} | {res} | {r['broken']} | {r['dictionary']} | {r['unrelated']} | {pct:.1f} |"
        )
    lines.append("")

    lines.append("## Pages by type")
    lines.append(
        "| type | searches | empty searches | results | pages | schema | no schema | "
        "not html | cut off | failed | failed % |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    ordered_types = [t for t in _TYPE_ORDER if t in pg] + sorted(
        t for t in pg if t not in _TYPE_ORDER
    )
    total_pages = 0
    total_failed = 0
    for t in ordered_types:
        r = pg[t]
        p_cnt = r["pages"]
        pct = (100.0 * r["failed"] / p_cnt) if p_cnt else 0.0
        total_pages += p_cnt
        total_failed += r["failed"]
        lines.append(
            f"| {t} | {r['searches']} | {r['empty_searches']} | {r['results']} | {p_cnt} | "
            f"{r['schema']} | {r['no_schema']} | {r['not_html']} | {r['cancelled']} | "
            f"{r['failed']} | {pct:.1f} |"
        )
    lines.append("")

    lines.append("## Failures by reason")
    lines.append("| reason | pages | top hosts |")
    lines.append("|---|---|---|")
    for grp, info in fail.items():
        hosts_str = ", ".join(f"{h} ({c})" for h, c in info["hosts"])
        lines.append(f"| {grp} | {info['count']} | {hosts_str} |")
    lines.append("")

    lines.append("## Readable but no schema.org (top hosts)")
    for h, c in no_sc:
        lines.append(f"- {h}: {c}")
    lines.append("")

    b_pct = (100.0 * total_broken / total_res) if total_res else 0.0
    f_pct = (100.0 * total_failed / total_pages) if total_pages else 0.0
    lines.append(
        f"Totals: {total_res} results from {len(eng)} engines; "
        f"{total_broken} broken links ({b_pct:.1f}%); "
        f"{total_pages} pages, {total_failed} failed ({f_pct:.1f}%)."
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure search engine and page fetch health")
    ap.add_argument("folder", help="replay recording folder")
    ap.add_argument("--out", metavar="FILE", help="write Markdown report to FILE")
    ap.add_argument("--json", metavar="FILE", help="write JSON summary to FILE")
    args = ap.parse_args(argv)

    folder = Path(args.folder)
    captures = load_captures(folder)
    if not captures:
        print(f"no recordings in {folder}", file=sys.stderr)
        return 2

    md = render(captures, folder.name)
    print(md, end="")
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md)
    if args.json:
        js_path = Path(args.json)
        js_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "engines": engine_table(captures),
            "pages": page_table(captures),
            "failures": failure_table(captures),
            "no_schema_hosts": no_schema_hosts(captures),
        }
        js_path.write_text(json.dumps(data, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

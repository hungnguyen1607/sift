"""Score /v1/find on eval/find.jsonl, per type: results found, key-field fill
rate, how many results pass the expectations, duplicates left, latency. For
types with an old list vertical, also runs /v1/search (the baseline) to compare.

Live (asks the running API; results vary run to run with the search engines):

    SIFT_URL=http://localhost:8077 python eval/find_score.py --depth standard

Record once, then replay (same input every run, no network, seconds):

    # API started with SIFT_FIND_RECORD_DIR=/tmp/sift-replay (see plan / README)
    SIFT_URL=http://localhost:8077 python eval/find_score.py --save-live eval/replay/<date>
    docker compose cp api:/tmp/sift-replay/. eval/replay/<date>/
    python eval/find_score.py --replay eval/replay/<date>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import httpx

HERE = Path(__file__).parent
BASELINE_VERTICAL = {"person": "people", "job": "jobs", "product": "shopping", "place": "places"}


def _passes(fields: dict, expect: dict) -> bool:
    text = json.dumps(fields).lower()
    if "company" in expect and (fields.get("company") or "").lower() != expect["company"].lower():
        return False
    if "role_any" in expect and not any(r in text for r in expect["role_any"]):
        return False
    if (
        "price_max" in expect
        and fields.get("price") is not None
        and fields["price"] > expect["price_max"]
    ):
        return False
    if "year" in expect:
        y = fields.get("year") or (fields.get("start_date") or "")[:4]
        if y and int(y) != expect["year"]:
            return False
    return True


def _dupes(results: list[dict]) -> int:
    keys = [
        json.dumps([r["fields"].get(k) for k in list(r["fields"])[:2]]).lower() for r in results
    ]
    return len(keys) - len(set(keys))


def _rows() -> list[dict]:
    return [
        json.loads(line) for line in (HERE / "find.jsonl").read_text().splitlines() if line.strip()
    ]


def score_row(row: dict, res: list[dict], secs: float) -> dict:
    """One question's numbers from its results (each with a "fields" dict)."""
    fill = (
        statistics.mean(
            [
                sum(1 for k in row["key_fields"] if x["fields"].get(k) not in (None, "", []))
                / len(row["key_fields"])
                for x in res
            ]
        )
        if res
        else 0.0
    )
    passing = sum(_passes(x["fields"], row["expect"]) for x in res)
    return {
        "id": row["id"],
        "type": row["type"],
        "found": len(res),
        "fill": fill,
        "passing": passing,
        "pass_rate": passing / len(res) if res else 0.0,
        "dupes": _dupes(res),
        "secs": secs,
    }


def write_scorecard(out_dir: Path, title: str, scored: list[dict], extra: bool = False) -> str:
    """SCORECARD.md from scored rows; `extra` adds the replay misses column."""
    per_type: dict[str, list[dict]] = defaultdict(list)
    for s in scored:
        per_type[s["type"]].append(s)
    head = (
        "| type | avg found | old /v1/search found | key-field fill | pass rate | dupes | p50 s |"
    )
    sep = "|---|---|---|---|---|---|---|"
    if extra:
        head, sep = head + " misses |", sep + "---|"
    lines = [f"# find scorecard ({title})", "", head, sep]
    for t, ss in per_type.items():
        base = [s["baseline_found"] for s in ss if s.get("baseline_found") is not None]
        old = f"{statistics.mean(base):.1f}" if base else "n/a"
        line = (
            f"| {t} | {statistics.mean(s['found'] for s in ss):.1f} | {old} | "
            f"{statistics.mean(s['fill'] for s in ss):.2f} | "
            f"{statistics.mean(s['pass_rate'] for s in ss):.2f} | "
            f"{sum(s['dupes'] for s in ss)} | {statistics.median(s['secs'] for s in ss):.1f} |"
        )
        if extra:
            line += f" {sum(s.get('misses', 0) for s in ss)} |"
        lines.append(line)
    text = "\n".join(lines) + "\n"
    (out_dir / "SCORECARD.md").write_text(text)
    return text


def _raw(s: dict, data: dict) -> dict:
    """The per-question line kept in find.jsonl."""
    out = {
        "id": s["id"],
        "found": s["found"],
        "baseline_found": s.get("baseline_found"),
        "fill": round(s["fill"], 2),
        "passing": s["passing"],
        "secs": round(s["secs"], 1),
        "interpreted_as": data.get("interpreted_as"),
        "stats": data.get("stats"),
    }
    if "misses" in s:
        out["misses"] = s["misses"]
    return out


def _save_live(folder: str, lines: str) -> None:
    """The live rows next to the recording: replays read the baseline column from it."""
    path = Path(folder)
    path.mkdir(parents=True, exist_ok=True)
    (path / "live.jsonl").write_text(lines)


async def main(depth: str, pause: float, save_live: str | None = None) -> None:
    base = os.environ.get("SIFT_URL", "http://localhost:8000").rstrip("/")
    rows = _rows()
    out_dir = HERE / "runs" / (datetime.now().strftime("%Y-%m-%d") + f"-find-{depth}")
    out_dir.mkdir(parents=True, exist_ok=True)
    if save_live:
        print(
            "recording: the API must run with SIFT_FIND_RECORD_DIR set, "
            f"then copy its folder into {save_live} (see the module docstring)",
            flush=True,
        )
    scored, raw = [], []
    async with httpx.AsyncClient(base_url=base, timeout=None) as c:
        for row in rows:
            t0 = time.perf_counter()
            r = await c.post(
                "/v1/find",
                json={
                    "query": row["query"],
                    "type": row["type"],
                    "depth": depth,
                    "max_results": None,
                },
            )
            secs = time.perf_counter() - t0
            data = r.json() if r.status_code == 200 else {"results": [], "error": r.text}
            s = score_row(row, data["results"], secs)
            s["baseline_found"] = None
            if row["type"] in BASELINE_VERTICAL:
                b = await c.post(
                    "/v1/search",
                    json={
                        "query": row["query"],
                        "max_results": 100,
                        "vertical": BASELINE_VERTICAL[row["type"]],
                    },
                )
                s["baseline_found"] = (
                    len(b.json().get("results", [])) if b.status_code == 200 else 0
                )
            scored.append(s)
            raw.append(_raw(s, data))
            print(
                f"{row['id']:12} found {s['found']:4} (old: {s['baseline_found']})  "
                f"fill {s['fill']:.2f}  pass {s['passing']}/{s['found']}  {secs:.1f}s",
                flush=True,
            )
            await asyncio.sleep(pause)  # be gentle with the engines behind SearXNG
    lines = "\n".join(json.dumps(x) for x in raw) + "\n"
    (out_dir / "find.jsonl").write_text(lines)
    if save_live:
        _save_live(save_live, lines)
    print(write_scorecard(out_dir, depth, scored))


async def replay(folder: str, depth: str) -> Path:
    """Score the current code on a recording: no HTTP, no engines, same input every run."""
    from sift.config import Settings
    from sift.pipeline.find.replay import ReplayIO, capture_key, capture_today, load_captures
    from sift.pipeline.find.run import run_find

    captures = load_captures(folder)
    if not captures:
        raise SystemExit(f"no recordings in {folder}")
    live_path = Path(folder) / "live.jsonl"
    live = {}
    if live_path.exists():
        for line in live_path.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                live[d["id"]] = d
    engine = _ReplayEngine(Settings())
    out_dir = (
        HERE / "runs" / (datetime.now().strftime("%Y-%m-%d") + f"-find-replay-{Path(folder).name}")
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    scored, raw, skipped, suspect = [], [], [], []
    for row in _rows():
        cap = captures.get(capture_key(row["query"], row["type"], depth))
        if cap is None:
            skipped.append(row["id"])
            continue
        if not any(cap.get("gathers", {}).values()):
            suspect.append(row["id"])  # every search came back empty when recorded
        io = ReplayIO(cap)
        t0 = time.perf_counter()
        out = await run_find(
            engine,
            row["query"],
            type_hint=row["type"],
            depth=depth,
            max_results=None,
            today=capture_today(cap),
            io=io,
        )
        s = score_row(row, out.results, time.perf_counter() - t0)
        s["baseline_found"] = (live.get(row["id"]) or {}).get("baseline_found")
        s["misses"] = io.misses
        scored.append(s)
        data = {"interpreted_as": out.interpreted_as, "stats": out.stats}
        line = _raw(s, data)
        line.pop("secs")  # timing varies; keep find.jsonl identical across replays
        line["stats"] = {k: v for k, v in (line["stats"] or {}).items() if k != "time_ms"}
        raw.append(line)
        print(
            f"{row['id']:12} found {s['found']:4}  fill {s['fill']:.2f}  "
            f"pass {s['passing']}/{s['found']}  misses {io.misses}",
            flush=True,
        )
    if skipped:
        print(f"not recorded (skipped): {', '.join(skipped)}")
    if suspect:
        print(
            f"suspect recordings (no search results at all; engines were likely failing, "
            f"record these again): {', '.join(suspect)}"
        )
    (out_dir / "find.jsonl").write_text("\n".join(json.dumps(x) for x in raw) + "\n")
    print(write_scorecard(out_dir, f"replay {Path(folder).name}, {depth}", scored, extra=True))
    return out_dir


class _ReplayEngine:
    """All run_find needs from an engine when every byte comes from a recording."""

    def __init__(self, settings):
        self.settings = settings
        self.fetcher = None
        self.providers, self.fallbacks, self.vertical_providers = [], [], {}
        self.quota = None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--depth", default="standard", choices=["quick", "standard", "deep", "exhaustive"]
    )
    ap.add_argument("--pause", type=float, default=3.0, help="seconds between questions")
    ap.add_argument(
        "--save-live", metavar="DIR", help="live run: also write DIR/live.jsonl for replays"
    )
    ap.add_argument("--replay", metavar="DIR", help="score on a recording instead of the live API")
    args = ap.parse_args()
    if args.replay:
        asyncio.run(replay(args.replay, args.depth))
    else:
        asyncio.run(main(args.depth, args.pause, args.save_live))

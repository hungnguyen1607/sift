"""Score /v1/find on eval/find.jsonl, per type: results found, key-field fill
rate, how many results pass the expectations, duplicates left, latency. For
types with an old list vertical, also runs /v1/search (the baseline) to compare.

    SIFT_URL=http://localhost:8077 python eval/find_score.py --depth standard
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


async def main(depth: str, pause: float) -> None:
    base = os.environ.get("SIFT_URL", "http://localhost:8000").rstrip("/")
    rows = [
        json.loads(line) for line in (HERE / "find.jsonl").read_text().splitlines() if line.strip()
    ]
    out_dir = HERE / "runs" / (datetime.now().strftime("%Y-%m-%d") + f"-find-{depth}")
    out_dir.mkdir(parents=True, exist_ok=True)
    per_type = defaultdict(lambda: defaultdict(list))
    raw = []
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
            res = data["results"]
            fill = (
                statistics.mean(
                    [
                        sum(
                            1 for k in row["key_fields"] if x["fields"].get(k) not in (None, "", [])
                        )
                        / len(row["key_fields"])
                        for x in res
                    ]
                )
                if res
                else 0.0
            )
            passing = sum(_passes(x["fields"], row["expect"]) for x in res)
            s = per_type[row["type"]]
            s["found"].append(len(res))
            s["fill"].append(fill)
            s["pass_rate"].append(passing / len(res) if res else 0.0)
            s["dupes"].append(_dupes(res))
            s["secs"].append(secs)
            base_n = None
            if row["type"] in BASELINE_VERTICAL:
                b = await c.post(
                    "/v1/search",
                    json={
                        "query": row["query"],
                        "max_results": 100,
                        "vertical": BASELINE_VERTICAL[row["type"]],
                    },
                )
                base_n = len(b.json().get("results", [])) if b.status_code == 200 else 0
                s["baseline_found"].append(base_n)
            raw.append(
                {
                    "id": row["id"],
                    "found": len(res),
                    "baseline_found": base_n,
                    "fill": round(fill, 2),
                    "passing": passing,
                    "secs": round(secs, 1),
                    "interpreted_as": data.get("interpreted_as"),
                    "stats": data.get("stats"),
                }
            )
            print(
                f"{row['id']:12} found {len(res):4} (old: {base_n})  fill {fill:.2f}  "
                f"pass {passing}/{len(res)}  {secs:.1f}s",
                flush=True,
            )
            await asyncio.sleep(pause)  # be gentle with the engines behind SearXNG
    (out_dir / "find.jsonl").write_text("\n".join(json.dumps(x) for x in raw) + "\n")
    lines = [
        f"# find scorecard ({depth})",
        "",
        "| type | avg found | old /v1/search found | key-field fill | pass rate | dupes | p50 s |",
        "|---|---|---|---|---|---|---|",
    ]
    for t, s in per_type.items():
        old = f"{statistics.mean(s['baseline_found']):.1f}" if s["baseline_found"] else "n/a"
        lines.append(
            f"| {t} | {statistics.mean(s['found']):.1f} | {old} | "
            f"{statistics.mean(s['fill']):.2f} | {statistics.mean(s['pass_rate']):.2f} | "
            f"{sum(s['dupes'])} | {statistics.median(s['secs']):.1f} |"
        )
    (out_dir / "SCORECARD.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--depth", default="standard", choices=["quick", "standard", "deep", "exhaustive"]
    )
    ap.add_argument("--pause", type=float, default=3.0, help="seconds between questions")
    args = ap.parse_args()
    asyncio.run(main(args.depth, args.pause))

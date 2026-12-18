"""`python -m sift.seeds build <pack> --out dir/` — build a seed pack.

`devdocs` crawls official docs; `wikipedia-200k` ranks articles by pageviews and
pulls text from the Hugging Face dataset; `commoncrawl` imports developer docs
from Common Crawl. All run best on a GPU box with ``pip install fastembed-gpu
onnxruntime-gpu`` (in place of ``fastembed``) and ``--gpu``. For a custom pack,
pass ``--pages-jsonl`` (one `{url, title, text, source, published, updated}`
object per line).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import queue
import sys
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from sift.cli.argtypes import non_negative_float, positive_float, positive_int
from sift.config import get_settings
from sift.pipeline.embed import MODEL_NAME, normalize
from sift.pipeline.models import Page
from sift.providers.base import parse_ts
from sift.seeds.packs import PACKS, build_pack


def make_embedder(gpu: bool = False):
    from fastembed import TextEmbedding

    kwargs: dict = {}
    provider = "CPUExecutionProvider"
    if gpu:
        try:
            import onnxruntime

            if "CUDAExecutionProvider" in onnxruntime.get_available_providers():
                kwargs["providers"] = ["CUDAExecutionProvider"]
                provider = "CUDAExecutionProvider"
            else:
                print(
                    "warning: CUDAExecutionProvider not available, using CPU "
                    "(install fastembed-gpu onnxruntime-gpu)",
                    file=sys.stderr,
                )
        except Exception:  # onnxruntime-gpu not installed → fall back to CPU
            print("warning: CUDA not available, using CPU", file=sys.stderr)
    print(f"embedder: {MODEL_NAME} ({provider})", flush=True)
    # Same model cache as the API and worker (SIFT_MODEL_CACHE; /models in the image).
    model = TextEmbedding(MODEL_NAME, cache_dir=get_settings().model_cache, **kwargs)

    def embed(texts: list[str]) -> list[list[float]]:
        return [normalize(v) for v in model.embed(texts, batch_size=64)]

    return embed


def _load_pages(path: Path) -> list[Page]:
    pages = []
    for line in path.read_text().splitlines():
        d = json.loads(line)
        pages.append(
            Page(
                url=d["url"],
                title=d.get("title") or d["url"],
                text=d["text"],
                source=d.get("source", "seed"),
                published=d.get("published"),
                updated=d.get("updated"),
            )
        )
    return pages


async def _build_commoncrawl(args: argparse.Namespace, embed, out: Path):
    from sift.seeds.cc_http import discover_crawls, make_cc_client
    from sift.seeds.commoncrawl import CommonCrawlSource, pattern_source, read_patterns
    from sift.seeds.ingest import FETCH_PER_ACCEPTED, CrawlReport, crawl_into_index

    patterns_path = Path(args.patterns)
    jobs = read_patterns(patterns_path)
    if not jobs:
        sys.exit(f"no patterns in {patterns_path} (one PATTERN [LABEL] per line)")
    settings = get_settings()
    workers = args.workers or os.cpu_count() or 1
    licenses = {
        (label or pattern_source(pat)): "per-site; private index use only (from Common Crawl)"
        for pat, label in jobs
    }

    # Crawl (event loop) → bounded queue → build_pack (thread). Sentinels:
    # _DONE finishes the pack; _ABORT makes build_pack raise, so a failed crawl
    # never leaves a valid-looking manifest for a partial pack.
    page_q: queue.Queue[object] = queue.Queue(maxsize=512)
    _DONE, _ABORT = object(), object()

    def iter_pages() -> Iterator[Page]:
        while True:
            item = page_q.get()
            if item is _DONE:
                return
            if item is _ABORT:
                raise RuntimeError("crawl failed; pack not written")
            yield item  # type: ignore[misc]

    async def put(item: object) -> None:
        """Put without ever blocking forever: if the builder thread has died
        (e.g. the GPU ran out of memory), stop and re-raise its error instead
        of waiting for room in a queue nobody drains."""
        while True:
            if build_task.done():
                build_task.result()  # re-raises the builder's exception
                raise RuntimeError("pack builder stopped early")
            try:
                page_q.put_nowait(item)
                return
            except queue.Full:
                await asyncio.sleep(0.05)

    async def enqueue(_kind: str, payload: dict) -> None:
        await put(
            Page(
                url=payload["url"],
                title=payload["title"],
                text=payload["text"],
                source=payload["source"],
                published=parse_ts(payload.get("published")),
                updated=parse_ts(payload.get("updated")),
            )
        )

    build_task = asyncio.create_task(
        asyncio.to_thread(
            build_pack,
            iter_pages(),
            out,
            name="commoncrawl-devdocs",
            license="per-site; private index use only (from Common Crawl)",
            source=f"Common Crawl ({len(jobs)} patterns)",
            embed=embed,
            licenses=licenses,
        )
    )

    try:
        client, data_url = make_cc_client(
            user_agent=settings.user_agent,
            source=args.cc_source,
            rate=args.cc_rate,
            concurrency=args.concurrency,
            max_block_s=args.cc_max_wait * 60,
        )
        async with client:
            crawls = await discover_crawls(client, args.crawls, data_url=data_url)
            print(f"common crawl: {', '.join(crawls)} ({data_url})", flush=True)
            with ProcessPoolExecutor(max_workers=workers) as pool:
                source = CommonCrawlSource(
                    client,
                    crawls=crawls,
                    max_pages=FETCH_PER_ACCEPTED * args.per_pattern,
                    concurrency=args.concurrency,
                    executor=pool,
                    data_url=data_url,
                )
                for pattern, label in jobs:
                    name = label or pattern_source(pattern)
                    report = CrawlReport()
                    await crawl_into_index(
                        source,
                        [pattern],
                        enqueue=enqueue,
                        scope=None,
                        source=name,
                        max_pages=args.per_pattern,
                        min_words=settings.crawl_min_words,
                        follow_links=False,
                        report=report,
                    )
                    print(f"  {name}: {report.line()}", flush=True)
    except BaseException:
        if not build_task.done():
            with contextlib.suppress(Exception):
                await put(_ABORT)
            with contextlib.suppress(Exception):
                await build_task  # let the builder stop before re-raising
        raise

    await put(_DONE)
    return await build_task


async def _build(args: argparse.Namespace) -> None:
    embed = await asyncio.to_thread(make_embedder, args.gpu)
    out = Path(args.out)

    if args.pages_jsonl:
        pages = await asyncio.to_thread(_load_pages, Path(args.pages_jsonl))
        manifest = await asyncio.to_thread(
            build_pack,
            pages,
            out,
            name=args.pack,
            license=args.license or "custom",
            source=args.source or "custom",
            embed=embed,
        )
        print(f"built {manifest.name}: {manifest.passage_count} passages → {out}")
        return

    if args.pack in ("commoncrawl", "commoncrawl-devdocs"):
        if not args.patterns:
            sys.exit("error: commoncrawl build requires --patterns FILE")
        from sift.seeds.commoncrawl import CommonCrawlBlocked

        try:
            manifest = await _build_commoncrawl(args, embed, out)
        except CommonCrawlBlocked as e:
            print(f"stopped: {e}. No pack was written; run the same build later.", file=sys.stderr)
            sys.exit(3)
        print(f"built {manifest.name}: {manifest.passage_count} passages → {out}")
    elif args.pack == "devdocs":
        from sift.seeds.devdocs import build_devdocs

        manifest, n_pages = await build_devdocs(
            out, embed, limit_per_source=args.limit, delay=args.delay
        )
        print(f"built devdocs: {manifest.passage_count} passages from {n_pages} pages → {out}")
    elif args.pack == "wikipedia-200k":
        from sift.seeds.wikipedia import build_wikipedia

        manifest, n_pages = await build_wikipedia(out, embed, top_k=args.top_k)
        print(
            f"built wikipedia-200k: {manifest.passage_count} passages "
            f"from {n_pages} articles → {out}"
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sift.seeds", description="Build seed packs")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build a pack")
    b.add_argument("pack", choices=[*PACKS, "commoncrawl"])
    b.add_argument("--out", required=True)
    b.add_argument("--pages-jsonl", help="build a custom pack from a JSONL of pages")
    b.add_argument("--license", help="license for a custom (--pages-jsonl) pack")
    b.add_argument("--source", help="source label for a custom (--pages-jsonl) pack")
    b.add_argument("--gpu", action="store_true")
    b.add_argument("--limit", type=int, default=500, help="devdocs: pages per source")
    b.add_argument("--delay", type=float, default=1.0, help="devdocs: seconds between requests")
    b.add_argument("--top-k", type=int, default=200_000, help="wikipedia: number of articles")
    b.add_argument("--patterns", help="commoncrawl: patterns file")
    b.add_argument("--crawls", type=int, default=3, help="commoncrawl: newest N crawls")
    b.add_argument(
        "--per-pattern", type=positive_int, default=5000, help="commoncrawl: pages per pattern"
    )
    b.add_argument("--workers", type=int, help="commoncrawl: ProcessPoolExecutor workers")
    b.add_argument(
        "--concurrency",
        type=int,
        default=32,
        help="commoncrawl: record fetches in flight (raise to 64 on a cloud machine)",
    )
    b.add_argument(
        "--cc-source",
        choices=["https", "s3"],
        default="https",
        help="commoncrawl: https (anywhere) or s3 (signed; AWS us-east-1 only)",
    )
    b.add_argument(
        "--cc-rate",
        type=positive_float,
        help="commoncrawl: max requests/s (default 4 https, 50 s3)",
    )
    b.add_argument(
        "--cc-max-wait",
        type=non_negative_float,
        default=20,
        help="commoncrawl: minutes to wait out a block before stopping",
    )
    args = parser.parse_args(argv)
    asyncio.run(_build(args))


if __name__ == "__main__":
    main()

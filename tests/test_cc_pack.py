"""`python -m sift.seeds build commoncrawl`: the crawl → queue → build_pack
hand-off must finish, fail fast, or abort cleanly; never hang, and never
leave a valid-looking manifest for a partial pack."""

import argparse
import asyncio

import pytest

import sift.seeds.__main__ as seeds_cli
import sift.seeds.commoncrawl as cc
from sift.pipeline.models import Page
from sift.seeds.packs import MANIFEST_FILE, verify_pack

_TEXT = " ".join(f"word{i} asyncio tasks loop{i % 37} gather{i % 11}" for i in range(80))


def _fake_embed(texts):
    return [[0.1] * 384 for _ in texts]


def _install_fakes(monkeypatch, *, pages: int, fail_after: int | None = None):
    class FakeSource:
        def __init__(self, *a, **k):
            self.stats = {}

        async def crawl(self, seeds, *, scope=None, follow_links=True):
            for i in range(pages):
                if fail_after is not None and i == fail_after:
                    raise RuntimeError("simulated network failure")
                yield Page(f"https://x.dev/{i}", f"T{i}", _TEXT + f" unique{i}", "seed")

    async def fake_recent(client, n, **k):
        return ["CC-MAIN-2026-51"]

    monkeypatch.setattr(cc, "CommonCrawlSource", FakeSource)
    monkeypatch.setattr(cc, "recent_crawls", fake_recent)


def _args(tmp_path, per_pattern):
    patterns = tmp_path / "p.txt"
    patterns.write_text("x.dev/*  x\n")
    return argparse.Namespace(
        patterns=str(patterns),
        workers=1,
        concurrency=2,
        crawls=1,
        per_pattern=per_pattern,
        cc_source="https",
        cc_rate=None,
        cc_max_wait=20,
    )


async def test_build_commoncrawl_writes_a_valid_pack(tmp_path, monkeypatch):
    _install_fakes(monkeypatch, pages=30)
    out = tmp_path / "pack"
    manifest = await asyncio.wait_for(
        seeds_cli._build_commoncrawl(_args(tmp_path, 30), _fake_embed, out), timeout=30
    )
    assert manifest.passage_count > 0
    assert verify_pack(out).name == "commoncrawl-devdocs"


async def test_embedder_crash_fails_fast_instead_of_hanging(tmp_path, monkeypatch):
    # More pages than the 512-page queue holds, so a dead builder would block the crawl.
    _install_fakes(monkeypatch, pages=2000)

    def broken_embed(texts):
        raise RuntimeError("simulated CUDA out of memory")

    out = tmp_path / "pack"
    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        await asyncio.wait_for(
            seeds_cli._build_commoncrawl(_args(tmp_path, 2000), broken_embed, out), timeout=30
        )
    assert not (out / MANIFEST_FILE).exists()


async def test_crawl_failure_leaves_no_manifest(tmp_path, monkeypatch):
    _install_fakes(monkeypatch, pages=50, fail_after=20)
    out = tmp_path / "pack"
    with pytest.raises(RuntimeError, match="simulated network failure"):
        await asyncio.wait_for(
            seeds_cli._build_commoncrawl(_args(tmp_path, 50), _fake_embed, out), timeout=30
        )
    assert not (out / MANIFEST_FILE).exists()


def test_seeds_cli_has_no_s3_flag():
    with pytest.raises(SystemExit) as e:
        seeds_cli.main(["build", "commoncrawl", "--out", "x", "--patterns", "p", "--s3"])
    assert e.value.code == 2

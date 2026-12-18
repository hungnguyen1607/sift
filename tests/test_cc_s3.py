"""Signed S3 access to Common Crawl (fake credentials; no network)."""

import httpx
import pytest
import respx

pytest.importorskip("botocore")

from botocore.credentials import Credentials  # noqa: E402

from sift.seeds.cc_http import (  # noqa: E402
    S3_RATE,
    S3_URL,
    S3SigV4,
    discover_crawls,
    make_cc_client,
    s3_list_crawls,
)
from sift.seeds.commoncrawl import CommonCrawlError  # noqa: E402

FAKE = Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
LISTING = (
    "<?xml version='1.0'?><ListBucketResult>"
    "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2026-43/</Prefix></CommonPrefixes>"
    "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2026-51/</Prefix></CommonPrefixes>"
    "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2026-47/</Prefix></CommonPrefixes>"
    "<CommonPrefixes><Prefix>cc-index/collections/CC-MAIN-2013-20/</Prefix></CommonPrefixes>"
    "<CommonPrefixes><Prefix>cc-index/collections/README/</Prefix></CommonPrefixes>"
    "</ListBucketResult>"
)


def _sign(auth, headers=None):
    request = httpx.Request("GET", S3_URL + "cc-index/x", headers=headers or {})
    return next(auth.auth_flow(request))


def test_s3_requests_are_signed():
    signed = _sign(S3SigV4(FAKE), {"Range": "bytes=0-9"})
    auth = signed.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/s3/aws4_request" in auth
    assert "range" in auth.split("SignedHeaders=")[1]
    assert "x-amz-date" in signed.headers and "x-amz-content-sha256" in signed.headers


def test_s3_session_token_is_sent():
    signed = _sign(S3SigV4(Credentials("AKID", "SECRET", "TOKEN123")))
    assert signed.headers["x-amz-security-token"] == "TOKEN123"


def test_s3_without_credentials_explains(monkeypatch):
    monkeypatch.setattr("botocore.session.Session.get_credentials", lambda self: None)
    with pytest.raises(CommonCrawlError, match="AWS credentials"):
        S3SigV4()


def test_s3_without_botocore_explains(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "botocore.session", None)
    with pytest.raises(CommonCrawlError, match="pip install"):
        S3SigV4()


async def test_s3_list_crawls_newest_first():
    with respx.mock() as router:
        route = router.get(url__startswith=S3_URL).mock(
            return_value=httpx.Response(200, text=LISTING)
        )
        async with httpx.AsyncClient(auth=S3SigV4(FAKE)) as client:
            assert await s3_list_crawls(client, 2) == ["CC-MAIN-2026-51", "CC-MAIN-2026-47"]
    assert route.calls[0].request.headers["authorization"].startswith("AWS4-HMAC-SHA256")


async def test_s3_list_crawls_403_mentions_credentials():
    with respx.mock() as router:
        router.get(url__startswith=S3_URL).mock(return_value=httpx.Response(403))
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommonCrawlError, match="credentials"):
                await s3_list_crawls(client, 3)


async def test_discover_crawls_uses_listing_in_s3_mode():
    with respx.mock() as router:
        router.get(url__startswith=S3_URL).mock(return_value=httpx.Response(200, text=LISTING))
        async with httpx.AsyncClient() as client:
            assert await discover_crawls(client, 1, data_url=S3_URL) == ["CC-MAIN-2026-51"]


async def test_make_cc_client_https_and_s3():
    client, url = make_cc_client(user_agent="t")
    assert url == "https://data.commoncrawl.org/" and client.pacer.target == 4.0
    await client.aclose()
    client, url = make_cc_client(user_agent="t", source="s3", credentials=FAKE)
    assert url == S3_URL and client.pacer.target == S3_RATE
    assert isinstance(client.auth, S3SigV4)
    await client.aclose()
    with pytest.raises(ValueError):
        make_cc_client(user_agent="t", source="ftp")


async def test_fetch_record_over_s3_is_signed():
    from sift.seeds.commoncrawl import CCRecord, fetch_record

    rec = CCRecord("https://a.dev", "crawl-data/C/x.warc.gz", 10, 4, "", "C")
    with respx.mock() as router:
        route = router.get(S3_URL + "crawl-data/C/x.warc.gz").mock(
            return_value=httpx.Response(206, content=b"warc")
        )
        client, url = make_cc_client(user_agent="t", source="s3", credentials=FAKE)
        async with client:
            assert await fetch_record(client, rec, base_delay=0, data_url=url) == b"warc"
    sent = route.calls[0].request
    assert sent.headers["range"] == "bytes=10-13"
    assert sent.headers["authorization"].startswith("AWS4-HMAC-SHA256")

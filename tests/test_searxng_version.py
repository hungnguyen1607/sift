from datetime import date

from sift.cli.sift import searxng_age_days


def test_searxng_age_days():
    assert searxng_age_days("2026.11.9+57ff753ad", date(2026, 12, 19)) == 40
    assert searxng_age_days("garbage", date(2026, 12, 19)) is None
    assert searxng_age_days("", date(2026, 12, 19)) is None
    assert searxng_age_days("2026.13.99", date(2026, 12, 19)) is None

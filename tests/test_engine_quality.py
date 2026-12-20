from sift.providers.engine_health import EngineHealth


def _clock(start: float = 100.0):
    t = [start]
    return t, lambda: t[0]


def test_quality_cools_broken_engine_with_healthy_peer():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    assert h.degraded() == ["brave"]
    assert h.cooling() == ["brave"]
    snap = h.snapshot()
    assert snap["brave"]["reason"] == "quality: 100% broken links"
    assert snap["brave"]["quality"]["window"] == 0


def test_quality_below_minimum_does_not_cool():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"brave": ["broken"] * 15, "yahoo": ["ok"] * 25})
    assert h.cooling() == []
    assert h.degraded() == []


def test_quality_no_healthy_peer_does_not_cool():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"bing": ["unrelated"] * 25, "yahoo": ["unrelated"] * 25})
    assert h.cooling() == []


def test_quality_mixed_uses_dominant_bad_label():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality(
        {
            "bing": ["ok"] * 10 + ["dictionary"] * 8 + ["unrelated"] * 7,
            "mwmbl": ["ok"] * 20,
            "yahoo": ["ok"] * 20,
        }
    )
    assert h.degraded() == ["bing"]
    assert h.snapshot()["bing"]["reason"] == "quality: 32% dictionary pages"


def test_quality_cooldown_expiry_and_recovery():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    assert h.quality("brave")["window"] == 0
    t[0] += 121.0
    assert h.cooling() == []
    h.report_quality({"brave": ["ok"] * 20})
    assert h.cooling() == []
    assert h.quality("brave")["window"] == 20


def test_quality_repeat_failure_doubles_cooldown():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 120
    t[0] += 121.0
    h.report_quality({"brave": ["broken"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 240


def test_cooling_engines_are_ignored_by_report_quality():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    t[0] += 50.0
    h.report_quality({"brave": ["broken"] * 30, "yahoo": ["ok"] * 5})
    assert h.snapshot()["brave"]["retry_in_s"] == 70
    assert h.quality("brave")["window"] == 0


def test_silent_engine_flagged_after_15_searches_with_2_peers():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"mwmbl": ["ok"]})
    # Only 1 engine answering: does not count
    h.report_silent(expected={"mwmbl", "bing", "yahoo"}, answered={"bing"})
    assert h.quality("mwmbl")["silent_streak"] == 0

    for _ in range(14):
        h.report_silent(expected={"mwmbl", "bing", "yahoo"}, answered={"bing", "yahoo"})
    assert h.cooling() == []
    h.report_silent(expected={"mwmbl", "bing", "yahoo"}, answered={"bing", "yahoo"})
    assert h.degraded() == ["mwmbl"]
    assert (
        h.snapshot()["mwmbl"]["reason"]
        == "quality: no results in 15 searches while others answered"
    )


def test_silent_ignores_never_answered_and_special_purpose():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"currency": ["ok"]})
    for _ in range(30):
        h.report_silent(
            expected={"currency", "qwant", "bing", "yahoo"},
            answered={"bing", "yahoo"},
        )
    assert h.cooling() == []


def test_silent_ignores_unresponsive_engines():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"mwmbl": ["ok"]})
    for _ in range(20):
        h.report_silent(
            expected={"mwmbl", "bing", "yahoo"},
            answered={"bing", "yahoo"},
            unresponsive=["mwmbl"],
        )
    assert h.cooling() == []


def test_loud_block_and_quality_strike_share_backoff():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report([["brave", "too many requests"]])
    assert h.snapshot()["brave"]["retry_in_s"] == 180
    t[0] += 181.0
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 240


def test_snapshot_includes_quality_for_never_blocked_engines():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"yahoo": ["ok", "ok", "unrelated"]})
    snap = h.snapshot()
    assert "yahoo" in snap
    assert snap["yahoo"]["cooling"] is False
    assert snap["yahoo"]["quality"] == {
        "window": 3,
        "ok": 2,
        "broken": 0,
        "dictionary": 0,
        "unrelated": 1,
        "bad_share": 0.33,
        "silent_streak": 0,
        "quality_skipped_last_resort": 0,
    }


def test_separate_site_and_general_windows():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    # 1. Site ok for yahoo + general unrelated for bing -> bing cooled, yahoo untouched
    h.report_quality({"yahoo": ["ok"] * 25}, kind="site")
    h.report_quality(
        {"bing": ["unrelated"] * 25, "mwmbl": ["ok"] * 20, "yahoo": ["ok"] * 20},
        kind="general",
    )
    assert h.cooling() == ["bing"]
    assert h.quality("yahoo", kind="site")["ok"] == 25

    # 2. 25 offsite site labels for bing -> site_unfit, not in cooling()
    h2 = EngineHealth(clock=clock)
    h2.report_quality({"bing": ["offsite"] * 25}, kind="site")
    assert h2.site_unfit() == ["bing"]
    assert h2.cooling() == []

    # 3. 40 offsite site labels for yahoo -> never triggers general strike
    h3 = EngineHealth(clock=clock)
    h3.report_quality({"yahoo": ["offsite"] * 40}, kind="site")
    assert h3.cooling() == []

    # 4. snapshot() shows quality and site_quality separately
    snap = h2.snapshot()
    assert snap["bing"]["quality"]["window"] == 0
    assert snap["bing"]["site_quality"]["window"] == 0  # cleared on mark
    assert snap["bing"]["site_unfit"] is True
    assert snap["bing"]["site_retry_in_s"] == 120


def test_quality_requires_two_healthy_peers():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"bing": ["unrelated"] * 25, "mwmbl": ["ok"] * 25})
    assert h.cooling() == []
    h.report_quality({"yahoo": ["ok"] * 25})
    # bing needs a new evaluation after yahoo becomes healthy
    h.report_quality({"bing": ["unrelated"]})
    assert h.cooling() == ["bing"]


def test_protected_last_resort_skips_quality_but_not_loud_blocks():
    _, clock = _clock()
    h = EngineHealth(protected=["yahoo", "google"], clock=clock)
    h.report([["google", "too many requests"]])
    h.report_quality({"yahoo": ["offsite"] * 25}, kind="site")
    assert h.site_unfit() == []
    assert h.quality("yahoo", "site")["quality_skipped_last_resort"] == 1

    # Loud block still cools a protected engine
    h.report([["yahoo", "too many requests"]])
    assert "yahoo" in h.cooling()

    # With google uncooled AND recently answered, yahoo is marked site-unfit
    h2 = EngineHealth(protected=["yahoo", "google"], clock=clock)
    h2.report_quality({"google": ["ok"]})
    h2.report_quality({"yahoo": ["offsite"] * 25}, kind="site")
    assert h2.site_unfit() == ["yahoo"]


def test_quality_cooldown_caps_at_600s_while_block_is_180s():
    t, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 120
    t[0] += 121.0
    h.report_quality({"brave": ["broken"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 240
    t[0] += 241.0
    h.report_quality({"brave": ["broken"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 480
    t[0] += 481.0
    h.report_quality({"brave": ["broken"] * 25})
    assert h.snapshot()["brave"]["retry_in_s"] == 600  # capped at 600s


def test_chronic_after_3_block_strikes_but_not_quality_strikes():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    for _ in range(2):
        h.report([["ddg", "CAPTCHA"]])
        t[0] += h.snapshot()["ddg"]["retry_in_s"] + 1
    h.report([["ddg", "CAPTCHA"]])
    assert h.chronic() == ["ddg"]
    assert h.snapshot()["ddg"]["chronic"] is True

    # Quality strikes never mark chronic even after 3+ strikes
    for _ in range(3):
        h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
        t[0] += 601.0
    h.report_quality({"brave": ["broken"] * 25})
    assert "brave" not in h.chronic()
    assert h.snapshot()["brave"]["chronic"] is False


def test_protected_backup_requires_recent_answer():
    t, clock = _clock()
    # 1. startpage never seen -> yahoo protected
    h = EngineHealth(protected=["yahoo", "startpage"], clock=clock)
    h.report_quality({"yahoo": ["offsite"] * 25}, kind="site")
    assert h.site_unfit() == []
    assert h.quality("yahoo", "site")["quality_skipped_last_resort"] == 1

    # 2. startpage answered 10 s ago -> yahoo marked site-unfit
    h2 = EngineHealth(protected=["yahoo", "startpage"], clock=clock)
    h2.report_quality({"startpage": ["ok"]})
    t[0] += 10.0
    h2.report_quality({"yahoo": ["offsite"] * 25}, kind="site")
    assert h2.site_unfit() == ["yahoo"]

    # 3. startpage answered 1801 s ago -> yahoo protected again
    h3 = EngineHealth(protected=["yahoo", "startpage"], clock=clock)
    h3.report_quality({"startpage": ["ok"]})
    t[0] += 1801.0
    h3.report_quality({"yahoo": ["offsite"] * 25}, kind="site")
    assert h3.site_unfit() == []
    assert h3.quality("yahoo", "site")["quality_skipped_last_resort"] == 1


def test_chronic_from_1h_history_even_when_strikes_reset():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    # Three rate-limit strikes with gaps > cooldown_s after cooldown ends (strikes resets to 1)
    for _ in range(2):
        h.report([["duckduckgo", "too many requests"]])
        t[0] += 400.0
    h.report([["duckduckgo", "too many requests"]])
    assert h.chronic() == ["duckduckgo"]
    snap = h.snapshot()["duckduckgo"]
    assert snap["strikes"] == 1
    assert snap["block_strikes_1h"] == 3
    assert snap["chronic_reason"] == "repeated blocks"

    # Spread over > 3600 s -> not chronic
    t2, clock2 = _clock()
    h2 = EngineHealth(cooldown_s=180.0, clock=clock2)
    for _ in range(2):
        h2.report([["duckduckgo", "too many requests"]])
        t2[0] += 2000.0
    h2.report([["duckduckgo", "too many requests"]])
    assert h2.chronic() == []
    assert h2.snapshot()["duckduckgo"]["block_strikes_1h"] == 2
    assert h2.snapshot()["duckduckgo"]["chronic_reason"] is None


def test_quality_peers_scoped_to_category_pool():
    _, clock = _clock()
    h = EngineHealth(clock=clock)
    h.report_quality(
        {"bing": ["unrelated"] * 25, "photon": ["ok"] * 25, "arxiv": ["ok"] * 25},
        peers={"bing", "mwmbl", "yahoo"},
    )
    assert h.cooling() == []

    h.report_quality(
        {"mwmbl": ["ok"] * 25, "yahoo": ["ok"] * 25, "bing": ["unrelated"]},
        peers={"bing", "mwmbl", "yahoo"},
    )
    assert h.cooling() == ["bing"]


def test_soft_suspension_vs_hard_block():
    t, clock = _clock()
    h = EngineHealth(clock=clock)

    # 1. Soft suspension -> 60 s fixed cooldown, 0 block_strikes_1h, never chronic
    for _ in range(3):
        h.report([["mwmbl", "Suspended: timeout"]])
        snap = h.snapshot()["mwmbl"]
        assert snap["retry_in_s"] == 60
        assert snap["block_strikes_1h"] == 0
        assert h.chronic() == []
        t[0] += 61.0

    # 2. Suspended: CAPTCHA -> hard block (180 s, counted in block_strikes_1h)
    h.report([["duckduckgo", "Suspended: CAPTCHA"]])
    snap_ddg = h.snapshot()["duckduckgo"]
    assert snap_ddg["retry_in_s"] == 180
    assert snap_ddg["block_strikes_1h"] == 1

    # 3. is_hard_block / is_soft_suspension classification
    for reason in ("CAPTCHA", "Suspended: access denied", "too many requests"):
        assert EngineHealth.is_hard_block(reason)
        assert not EngineHealth.is_soft_suspension(reason)
    for reason in ("Suspended: timeout", "Suspended: unexpected crash"):
        assert not EngineHealth.is_hard_block(reason)
        assert EngineHealth.is_soft_suspension(reason)
    assert not EngineHealth.is_hard_block("timeout")
    assert not EngineHealth.is_soft_suspension("timeout")


def test_permanent_block_chronic_on_first_strike_and_clears_after_cooldown():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report([["duckduckgo", "CAPTCHA"], ["google", "Suspended: access denied"]])
    assert h.chronic() == ["duckduckgo", "google"]
    snap = h.snapshot()
    assert snap["duckduckgo"]["chronic_reason"] == "permanent block"
    assert snap["google"]["chronic_reason"] == "permanent block"

    t[0] += 181.0
    assert h.chronic() == []
    assert h.snapshot()["duckduckgo"]["chronic"] is False
    assert h.snapshot()["duckduckgo"]["chronic_reason"] is None


def test_rate_limit_chronic_only_after_3_strikes_in_1h():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    h.report([["google cse", "too many requests"]])
    assert h.chronic() == []
    assert h.snapshot()["google cse"]["chronic_reason"] is None

    t[0] += 181.0
    h.report([["google cse", "too many requests"]])
    assert h.chronic() == []

    t[0] += 361.0
    h.report([["google cse", "too many requests"]])
    assert h.chronic() == ["google cse"]
    assert h.snapshot()["google cse"]["chronic_reason"] == "repeated blocks"


def test_soft_suspension_and_quality_never_chronic():
    t, clock = _clock()
    h = EngineHealth(cooldown_s=180.0, clock=clock)
    for _ in range(4):
        h.report([["bing", "Suspended: timeout"]])
        h.report_quality({"brave": ["broken"] * 25, "yahoo": ["ok"] * 25, "mwmbl": ["ok"] * 25})
        t[0] += 601.0
    h.report([["bing", "Suspended: timeout"]])
    h.report_quality({"brave": ["broken"] * 25})
    assert h.chronic() == []
    assert h.snapshot()["bing"]["chronic_reason"] is None
    assert h.snapshot()["brave"]["chronic_reason"] is None

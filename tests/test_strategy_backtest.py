"""Tests for tools/strategy_backtest.py — the diagnostics.jsonl replay tool."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

from strategy_backtest import DEFAULT_THRESHOLDS, _would_trend_fire


def _rec(**overrides) -> dict:
    """A record that passes every trend_continuation gate at default thresholds."""
    base = {
        "stage": "accepted",
        "bandwidth_pct": 60.0,
        "atr_pct": 40.0,
        "volume_pct": 55.0,
        "ofi": 100.0,
        "delta_vol": 50.0,
        "aggressive_buy_pct": 0.70,
    }
    base.update(overrides)
    return base


def test_default_thresholds_match_trend_continuation_constants():
    """DEFAULT_THRESHOLDS must be sourced from trend_continuation.py's real
    constants, not a hand-copied duplicate — this is the whole point of
    this change (today's _SCORE_THRESHOLD incident happened because a
    duplicated value drifted out of sync with production)."""
    from trend_continuation import (
        _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT, _MIN_AGGRESSION,
    )
    assert DEFAULT_THRESHOLDS["min_bandwidth_pct"] == _MIN_BANDWIDTH_PCT
    assert DEFAULT_THRESHOLDS["min_atr_pct"] == _MIN_ATR_PCT
    assert DEFAULT_THRESHOLDS["min_volume_pct"] == _MIN_VOLUME_PCT
    assert DEFAULT_THRESHOLDS["min_aggression"] == _MIN_AGGRESSION


def test_would_trend_fire_uses_defaults_when_no_thresholds_passed():
    """Existing single-argument call sites (inside analyse()) must keep
    working unchanged — this is the byte-identical-default-output guarantee."""
    assert _would_trend_fire(_rec()) is True


def test_would_trend_fire_rejects_below_default_bandwidth():
    rec = _rec(bandwidth_pct=13.3)  # matches the live example seen 2026-07-16
    assert _would_trend_fire(rec) is False


def test_would_trend_fire_override_loosens_bandwidth_gate():
    """A record that fails at the default bandwidth threshold must pass when
    a looser candidate value is substituted via the thresholds override."""
    rec = _rec(bandwidth_pct=40.0)
    assert _would_trend_fire(rec) is False  # fails default (50.0)
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 35.0}) is True


def test_would_trend_fire_override_tightens_gate_to_reject():
    """The reverse direction: a record that passes today must be rejectable
    under a stricter candidate value."""
    rec = _rec(bandwidth_pct=55.0)
    assert _would_trend_fire(rec) is True  # passes default (50.0)
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 60.0}) is False


def test_would_trend_fire_override_only_affects_named_parameter():
    """Passing a thresholds override for ONE parameter must not affect the
    other three — they stay at production defaults."""
    rec = _rec(atr_pct=20.0)  # fails default min_atr_pct=35.0
    # Loosening bandwidth doesn't help; atr_pct is still the blocker
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 10.0}) is False
    # Loosening atr_pct directly does help
    assert _would_trend_fire(rec, {"min_atr_pct": 15.0}) is True


from strategy_backtest import sweep_threshold


def _records_for_sweep() -> list[dict]:
    """5 hand-built records: 2 ineligible, 1 passes at default, 2 need a
    looser bandwidth threshold to pass. Expected counts are computed by
    hand below, not just asserted directionally."""
    return [
        {"stage": "stale_data", "bandwidth_pct": 90.0, "atr_pct": 90.0,
         "volume_pct": 90.0, "ofi": 100.0, "delta_vol": 50.0, "aggressive_buy_pct": 0.9},
        {"stage": "cooldown", "bandwidth_pct": 90.0, "atr_pct": 90.0,
         "volume_pct": 90.0, "ofi": 100.0, "delta_vol": 50.0, "aggressive_buy_pct": 0.9},
        _rec(bandwidth_pct=60.0),  # passes at default (50.0) and at 40.0
        _rec(bandwidth_pct=45.0),  # fails at default (50.0), passes at 40.0
        _rec(bandwidth_pct=42.0),  # fails at default (50.0), passes at 40.0
    ]


def test_sweep_threshold_rejects_unknown_param():
    import pytest
    with pytest.raises(ValueError, match="min_bandwidth_pct"):
        sweep_threshold("not_a_real_param", [10.0], _records_for_sweep())


def test_sweep_threshold_excludes_ineligible_stages():
    """The 2 stale_data/cooldown records must never count toward total_eligible."""
    result = sweep_threshold("min_bandwidth_pct", [50.0], _records_for_sweep())
    assert result[50.0]["total_eligible"] == 3


def test_sweep_threshold_counts_match_hand_computed_values():
    result = sweep_threshold("min_bandwidth_pct", [50.0, 40.0], _records_for_sweep())
    # At the default (50.0): only the bandwidth_pct=60.0 record passes
    assert result[50.0]["accepted"] == 1
    assert result[50.0]["total_eligible"] == 3
    assert result[50.0]["rate_pct"] == round(1 / 3 * 100, 3)
    # At 40.0: all three eligible records pass (60.0, 45.0, 42.0 all >= 40.0)
    assert result[40.0]["accepted"] == 3
    assert result[40.0]["total_eligible"] == 3
    assert result[40.0]["rate_pct"] == 100.0


def test_sweep_threshold_does_not_mutate_default_thresholds():
    """Sweeping one parameter must never leak into DEFAULT_THRESHOLDS itself
    (a shared mutable dict bug would silently corrupt every later call)."""
    before = dict(DEFAULT_THRESHOLDS)
    sweep_threshold("min_bandwidth_pct", [999.0], _records_for_sweep())
    assert DEFAULT_THRESHOLDS == before


def test_parse_sweep_values_parses_comma_separated_floats():
    from strategy_backtest import _parse_sweep_values
    assert _parse_sweep_values("30,35,40,45,50") == [30.0, 35.0, 40.0, 45.0, 50.0]


def test_parse_sweep_values_rejects_non_numeric():
    import pytest
    from strategy_backtest import _parse_sweep_values
    with pytest.raises(ValueError):
        _parse_sweep_values("30,abc,50")

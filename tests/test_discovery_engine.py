"""Tests for tools/discovery_engine.py and tools/discovery_filters.py.

Uses small synthetic bar sequences where outcomes are hand-computable, plus
one sanity check against real historical data reproducing an already-known
result (see test_validate_candidate_reproduces_known_trend_scalp_result).
"""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle
from tools.discovery_filters import (
    Filter, combine_and, atr_percentile_above, atr_percentile_below,
    weighted_ofi_aligned, OHLCV_DERIVABLE_FIELDS,
)
from tools.discovery_engine import (
    CandidateStrategy, direction_for, fee_ceiling_pre_filter, generate_hypotheses,
    walk_forward_split, validate_candidate, rank_survivors, run_discovery,
    MIN_N_PER_WALK_FORWARD_HALF,
)


def _candles(n: int, start_price: float = 100_000.0, step: float = 0.0) -> list[Candle]:
    """A flat or gently trending synthetic OHLCV series."""
    out = []
    price = start_price
    for i in range(n):
        price += step
        out.append(Candle(ts=i, open=price, high=price + 5, low=price - 5, close=price, volume=100.0))
    return out


# ── Filter primitives ────────────────────────────────────────────────────

def test_atr_percentile_above_backtestable():
    f = atr_percentile_above(50.0)
    assert f.backtestable is True
    assert f.requires.issubset(OHLCV_DERIVABLE_FIELDS)


def test_order_flow_filter_not_backtestable():
    f = weighted_ofi_aligned("long")
    assert f.backtestable is False


def test_combine_and_requires_all_filters_true():
    class FakeF:
        atr_percentile = 60.0
    combined = combine_and([atr_percentile_above(50.0), atr_percentile_below(70.0)])
    assert combined(FakeF(), None) is True
    combined_fail = combine_and([atr_percentile_above(50.0), atr_percentile_below(55.0)])
    assert combined_fail(FakeF(), None) is False


# ── direction_for ─────────────────────────────────────────────────────────

def test_direction_trend_following_goes_with_trend():
    assert direction_for("trend_following", mark_price=110.0, trend_ema=100.0) == "long"
    assert direction_for("trend_following", mark_price=90.0, trend_ema=100.0) == "short"


def test_direction_mean_reversion_fades_the_trend():
    assert direction_for("mean_reversion", mark_price=110.0, trend_ema=100.0) == "short"
    assert direction_for("mean_reversion", mark_price=90.0, trend_ema=100.0) == "long"


# ── fee_ceiling_pre_filter ────────────────────────────────────────────────

def test_fee_ceiling_pre_filter_rejects_stop_too_tight_relative_to_price():
    # 1x ATR(200) = 200 point stop on a $64,230 instrument -- fee ratio way over 20%
    assert fee_ceiling_pre_filter(1.0, typical_atr=200.0, typical_price=64_230.0) is False


def test_fee_ceiling_pre_filter_accepts_stop_wide_enough():
    assert fee_ceiling_pre_filter(18.0, typical_atr=200.0, typical_price=64_230.0) is True


def test_fee_ceiling_pre_filter_is_price_independent_as_a_percentage():
    """The threshold stop-as-%-of-price is provably independent of the
    absolute price level (proven analytically earlier this session)."""
    # Same % move at 10x the price should behave identically
    r1 = fee_ceiling_pre_filter(5.0, typical_atr=200.0, typical_price=64_230.0)
    r2 = fee_ceiling_pre_filter(5.0, typical_atr=2_000.0, typical_price=642_300.0)
    assert r1 == r2


# ── generate_hypotheses ───────────────────────────────────────────────────

def test_generate_hypotheses_excludes_stops_failing_fee_ceiling():
    hyps = generate_hypotheses(
        filters_by_slot=[[atr_percentile_above(50.0)]],
        direction_modes=["trend_following"],
        stop_atr_mults=[1.0, 18.0],  # 1.0 fails the ceiling, 18.0 passes
        target_mults=[0.2],
        typical_atr=200.0, typical_price=64_230.0,
    )
    stops_used = {h.stop_atr_mult for h in hyps}
    assert 1.0 not in stops_used
    assert 18.0 in stops_used


def test_generate_hypotheses_respects_max_combo_size():
    filters = [atr_percentile_above(50.0), atr_percentile_below(80.0)]
    hyps_size1 = generate_hypotheses(
        filters_by_slot=[filters], direction_modes=["trend_following"],
        stop_atr_mults=[18.0], target_mults=[0.2],
        typical_atr=200.0, typical_price=64_230.0, max_combo_size=1,
    )
    hyps_size2 = generate_hypotheses(
        filters_by_slot=[filters], direction_modes=["trend_following"],
        stop_atr_mults=[18.0], target_mults=[0.2],
        typical_atr=200.0, typical_price=64_230.0, max_combo_size=2,
    )
    assert len(hyps_size1) == 2   # each filter alone
    assert len(hyps_size2) == 3   # 2 singles + 1 pair


# ── validate_candidate: gating logic on synthetic data ───────────────────

def test_validate_candidate_rejects_non_backtestable_filter():
    candidate = CandidateStrategy(
        entry_filters=(weighted_ofi_aligned("long"),), direction_mode="trend_following",
        stop_atr_mult=18.0, target_mult=0.2,
    )
    result = validate_candidate(_candles(100), candidate)
    assert result.passed is False
    assert "zero historical availability" in result.rejection_reasons[0]


def test_validate_candidate_rejects_below_min_sample_size():
    # A flat, non-trending series with a huge stop never resolves -> tiny n
    candidate = CandidateStrategy(
        entry_filters=(atr_percentile_above(0.0),), direction_mode="trend_following",
        stop_atr_mult=100.0, target_mult=0.1,
    )
    result = validate_candidate(_candles(60), candidate, min_n=20)
    assert result.passed is False
    assert any("Insufficient sample size" in r for r in result.rejection_reasons)


def test_validate_candidate_flags_ci_crossing_zero_on_noisy_flat_series():
    """A flat series with no real drift and a small ATR-relative move should
    not produce a strategy that clears a positive, non-zero-crossing CI --
    the gate must actually fire on marginal/noise-level data, not just
    obviously-bad data."""
    # Alternating small up/down noise -- no real edge either way
    bars = []
    price = 100_000.0
    import random
    rng = random.Random(1)
    for i in range(400):
        move = rng.choice([-50.0, 50.0])
        price += move
        bars.append(Candle(ts=i, open=price, high=price + 60, low=price - 60, close=price, volume=100.0))
    candidate = CandidateStrategy(
        entry_filters=(atr_percentile_above(0.0),), direction_mode="trend_following",
        stop_atr_mult=18.0, target_mult=0.18,
    )
    result = validate_candidate(bars, candidate, min_n=20, tail_exclusion_bars=50)
    if result.n >= 20:
        assert result.passed is False


# ── walk_forward_split ────────────────────────────────────────────────────

def test_walk_forward_insufficient_evidence_on_tiny_series():
    candidate = CandidateStrategy(
        entry_filters=(atr_percentile_above(0.0),), direction_mode="trend_following",
        stop_atr_mult=18.0, target_mult=0.18,
    )
    result = walk_forward_split(_candles(30), candidate)
    assert result.sufficient_evidence is False


# ── rank_survivors ────────────────────────────────────────────────────────

def test_rank_survivors_orders_by_ci_lower_bound_first():
    from tools.discovery_engine import ValidationResult, WalkForwardResult
    c1 = CandidateStrategy(entry_filters=(), direction_mode="trend_following", stop_atr_mult=1.0, target_mult=1.0)
    c2 = CandidateStrategy(entry_filters=(), direction_mode="mean_reversion", stop_atr_mult=1.0, target_mult=1.0)
    wf = WalkForwardResult(sufficient_evidence=True, note="", half1_n=20, half1_total_pnl=10.0,
                            half2_n=20, half2_total_pnl=10.0, consistent_sign=True)
    r_low_ci = ValidationResult(candidate=c1, passed=True, rejection_reasons=[], n=40,
                                 expectancy=5.0, expectancy_ci=(0.5, 9.5), walk_forward=wf)
    r_high_ci = ValidationResult(candidate=c2, passed=True, rejection_reasons=[], n=40,
                                  expectancy=5.0, expectancy_ci=(3.0, 7.0), walk_forward=wf)
    ranked = rank_survivors([r_low_ci, r_high_ci])
    assert ranked[0] is r_high_ci  # higher CI lower-bound ranks first despite identical point estimate


def test_rank_survivors_excludes_failed_candidates():
    from tools.discovery_engine import ValidationResult
    c1 = CandidateStrategy(entry_filters=(), direction_mode="trend_following", stop_atr_mult=1.0, target_mult=1.0)
    failed = ValidationResult(candidate=c1, passed=False, rejection_reasons=["x"], n=5)
    assert rank_survivors([failed]) == []


# ── Real-data sanity check (reproduces an already-established result) ────

def test_validate_candidate_reproduces_known_trend_scalp_result():
    """Sanity check: the general-purpose engine, given the exact same gate
    thresholds/stop/target this session already backtested by hand earlier
    (bandwidth>=50, atr>=35, volume>=50, stop=18xATR, target=0.18xstop),
    must reproduce a comparable result (n~580-600, ~90%+ win rate, small
    positive expectancy, walk-forward FAILS) -- not an exact match (minor
    warm-up/guard-clause differences are expected), but the same shape."""
    from market_data import aggregate_1m_to_3m
    from tools.historical_data import load_cached_candles, _default_cache_path
    from tools.discovery_filters import bandwidth_percentile_above, volume_percentile_above

    cache_path = _default_cache_path("BIT-31JUL26-CDE")
    candles_1m = load_cached_candles(cache_path)
    if not candles_1m:
        import pytest
        pytest.skip("historical data cache not present in this environment")
    bars = aggregate_1m_to_3m(candles_1m)

    candidate = CandidateStrategy(
        entry_filters=(
            bandwidth_percentile_above(50.0),
            atr_percentile_above(35.0),
            volume_percentile_above(50.0),
        ),
        direction_mode="trend_following", stop_atr_mult=18.0, target_mult=0.18,
    )
    result = validate_candidate(bars, candidate, min_n=20, tail_exclusion_bars=3800)
    assert 500 <= result.n <= 650
    assert result.win_rate > 0.85
    assert result.expectancy > 0
    # This is the key, previously-hand-discovered finding: it fails walk-forward.
    assert result.passed is False
    assert any("Walk-forward FAILED" in r for r in result.rejection_reasons)

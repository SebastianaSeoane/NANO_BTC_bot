"""Tests for tools/trade_intelligence.py -- the Trade Intelligence Engine.

Focus: the statistical honesty gating is the entire point of this module.
These tests verify the gates actually fire/release at the right boundaries
and that grouping/enrichment logic is correct -- not that the numbers on
today's real (tiny) dataset look a particular way.
"""
from __future__ import annotations
import json
import sys
import os
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pytest

# shap's own internals emit PendingDeprecationWarning on matplotlib colormap
# APIs (third-party library code, not ours) -- filtered so real test output
# stays pristine.
pytestmark = pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")

from models import TradeStats
from tools.trade_intelligence import (
    Observation, bootstrap_ci, expectancy_by_group, feature_importance,
    discover_regimes, build_observations, _match_ledger_entry,
    MIN_N_FOR_GROUP_STATS, MIN_EVENTS_PER_FEATURE, MIN_N_FOR_CLUSTERING,
    MIN_N_FOR_BOOTSTRAP,
)


def _obs(strategy_id="trend_continuation", regime="T", net_pnl=10.0, win=None,
         bandwidth_pct=50.0, volume_pct=50.0, ofi=0.0, entry_score=80.0) -> Observation:
    return Observation(
        ts=0.0, strategy_id=strategy_id, direction="long", entry_price=100.0,
        exit_price=101.0, contracts=1, regime=regime, exit_reason="TP1",
        duration_s=100.0, net_r=0.5, net_pnl=net_pnl, fees=0.1, slippage_bps=0.0,
        mfe_r=0.6, mae_r=-0.1, is_maker=True, win=(win if win is not None else net_pnl > 0),
        entry_score=entry_score, bandwidth_pct=bandwidth_pct, volume_pct=volume_pct,
        ofi=ofi, risk_dollars=50.0, trend_ema=100.0, enriched=False,
    )


# ── bootstrap_ci ─────────────────────────────────────────────────────────────

def test_bootstrap_ci_reports_insufficient_evidence_below_threshold():
    values = [1.0] * (MIN_N_FOR_BOOTSTRAP - 1)
    result = bootstrap_ci(values)
    assert result.sufficient_evidence is False
    assert "Insufficient evidence" in result.note
    assert result.n == MIN_N_FOR_BOOTSTRAP - 1


def test_bootstrap_ci_computes_real_interval_at_threshold():
    values = [1.0] * MIN_N_FOR_BOOTSTRAP
    result = bootstrap_ci(values)
    assert result.sufficient_evidence is True
    assert result.point_estimate == 1.0
    # All values identical -> CI collapses to a point
    assert abs(result.ci_low - 1.0) < 1e-9
    assert abs(result.ci_high - 1.0) < 1e-9


def test_bootstrap_ci_interval_widens_with_more_variance():
    low_variance  = bootstrap_ci([10.0, 10.1, 9.9, 10.0, 10.1, 9.9, 10.0, 10.1, 9.9, 10.0])
    high_variance = bootstrap_ci([0.0, 20.0, 0.0, 20.0, 0.0, 20.0, 0.0, 20.0, 0.0, 20.0])
    assert (high_variance.ci_high - high_variance.ci_low) > (low_variance.ci_high - low_variance.ci_low)


def test_bootstrap_ci_has_correct_long_run_coverage():
    """A 95% CI is only guaranteed to contain the true mean ~95% of the time
    -- asserting containment on a single random draw is flaky by
    construction. Check the coverage RATE across many independent draws
    instead, which is what "95% confidence" actually claims."""
    rng = np.random.default_rng(0)
    hits = 0
    trials = 60
    for _ in range(trials):
        values = rng.normal(loc=5.0, scale=1.0, size=80).tolist()
        result = bootstrap_ci(values, n_resamples=500)
        if result.ci_low < 5.0 < result.ci_high:
            hits += 1
    # Loose bound (not exactly 95%) to avoid a flaky test while still
    # catching a badly broken implementation (e.g. one that never covers).
    assert hits / trials >= 0.80


# ── expectancy_by_group ──────────────────────────────────────────────────────

def test_expectancy_by_group_insufficient_evidence_below_threshold():
    obs = [_obs(net_pnl=10.0) for _ in range(MIN_N_FOR_GROUP_STATS - 1)]
    result = expectancy_by_group(obs, lambda o: o.strategy_id)
    gs = result["trend_continuation"]
    assert gs.sufficient_evidence is False
    assert gs.win_rate is None


def test_expectancy_by_group_computes_real_stats_at_threshold():
    # Half winners (+20), half losers (-10) -> win_rate 0.5, expectancy +5
    obs = (
        [_obs(net_pnl=20.0) for _ in range(MIN_N_FOR_GROUP_STATS // 2)]
        + [_obs(net_pnl=-10.0) for _ in range(MIN_N_FOR_GROUP_STATS // 2)]
    )
    result = expectancy_by_group(obs, lambda o: o.strategy_id)
    gs = result["trend_continuation"]
    assert gs.sufficient_evidence is True
    assert gs.n == MIN_N_FOR_GROUP_STATS
    assert abs(gs.win_rate - 0.5) < 1e-9
    assert abs(gs.expectancy - 5.0) < 1e-9
    assert gs.win_rate_ci[0] < gs.win_rate < gs.win_rate_ci[1] or gs.win_rate_ci[0] == gs.win_rate_ci[1]
    assert gs.profit_factor == round(20.0 * (MIN_N_FOR_GROUP_STATS // 2) / (10.0 * (MIN_N_FOR_GROUP_STATS // 2)), 2)


def test_expectancy_by_group_separates_groups_independently():
    obs = (
        [_obs(strategy_id="A", net_pnl=100.0) for _ in range(MIN_N_FOR_GROUP_STATS)]
        + [_obs(strategy_id="B", net_pnl=-100.0) for _ in range(MIN_N_FOR_GROUP_STATS)]
    )
    result = expectancy_by_group(obs, lambda o: o.strategy_id)
    assert result["A"].expectancy > 0
    assert result["B"].expectancy < 0


# ── feature_importance ───────────────────────────────────────────────────────

def test_feature_importance_insufficient_evidence_below_events_per_feature():
    features = ["bandwidth_pct", "volume_pct"]
    required = MIN_EVENTS_PER_FEATURE * len(features)
    # One fewer event in the minority (loss) class than required
    obs = (
        [_obs(net_pnl=10.0) for _ in range(required * 3)]
        + [_obs(net_pnl=-10.0) for _ in range(required - 1)]
    )
    result = feature_importance(obs, features)
    assert result.sufficient_evidence is False
    assert "Insufficient evidence" in result.note


def test_feature_importance_runs_real_model_above_threshold():
    """A feature that perfectly separates win/loss must get picked up by
    every importance method once there's enough data to fit on."""
    features = ["bandwidth_pct"]
    required = MIN_EVENTS_PER_FEATURE * len(features)
    n_per_class = required + 5
    rng = np.random.default_rng(3)
    obs = []
    for _ in range(n_per_class):
        # Winners have high bandwidth_pct, losers have low -- a real, fittable signal
        obs.append(_obs(net_pnl=10.0, bandwidth_pct=float(80 + rng.normal(0, 2))))
    for _ in range(n_per_class):
        obs.append(_obs(net_pnl=-10.0, bandwidth_pct=float(20 + rng.normal(0, 2))))

    result = feature_importance(obs, features)
    assert result.sufficient_evidence is True
    assert result.n_wins == n_per_class
    assert result.n_losses == n_per_class
    assert result.logistic_coefficients["bandwidth_pct"] > 0  # higher bandwidth -> more likely to win
    assert result.gradient_boosting_importance["bandwidth_pct"] > 0.5  # the only feature -> importance 1.0
    assert result.permutation_importance["bandwidth_pct"] > 0


# ── discover_regimes ──────────────────────────────────────────────────────────

def test_discover_regimes_insufficient_evidence_below_threshold():
    obs = [_obs(bandwidth_pct=float(i)) for i in range(MIN_N_FOR_CLUSTERING - 1)]
    result = discover_regimes(obs, ["bandwidth_pct"], k=2)
    assert result.sufficient_evidence is False


def test_discover_regimes_separates_two_distinct_clusters():
    rng = np.random.default_rng(1)
    obs = (
        [_obs(bandwidth_pct=float(10 + rng.normal(0, 1))) for _ in range(20)]
        + [_obs(bandwidth_pct=float(90 + rng.normal(0, 1))) for _ in range(20)]
    )
    result = discover_regimes(obs, ["bandwidth_pct"], k=2)
    assert result.sufficient_evidence is True
    sizes = sorted(s["n"] for s in result.cluster_stats.values())
    # Two well-separated groups of 20 should come back as ~20/~20, not lopsided
    assert sizes[0] >= 15


# ── build_observations: grouping + enrichment ────────────────────────────────

def test_build_observations_groups_partial_legs_into_one_trade(tmp_path):
    """Two legs of the same position_id (TP1 partial + stop on the runner)
    must collapse into ONE observation, matching
    PerformanceTracker._group_by_position exactly -- not two."""
    trades_path = tmp_path / "trades.jsonl"
    leg1 = dict(direction="long", entry=100.0, exit=101.0, contracts=2, pnl=2.0,
                slippage_bps=0.0, duration_s=50.0, fsm_exit_state=1, ts=1000.0,
                is_maker=True, entry_score=80.0, regime="T", bandwidth_pct=50.0,
                volume_pct=50.0, ofi=0.0, risk_dollars=50.0, r_multiple=0.04,
                exit_reason="TP1", fees=0.1, strategy_id="trend_continuation",
                position_id=555)
    leg2 = dict(direction="long", entry=100.0, exit=99.0, contracts=2, pnl=-2.0,
                slippage_bps=0.0, duration_s=200.0, fsm_exit_state=0, ts=1200.0,
                is_maker=False, entry_score=80.0, regime="T", bandwidth_pct=50.0,
                volume_pct=50.0, ofi=0.0, risk_dollars=50.0, r_multiple=-0.04,
                exit_reason="Stop", fees=0.1, strategy_id="trend_continuation",
                position_id=555)
    with open(trades_path, "w") as fh:
        fh.write(json.dumps(leg1) + "\n")
        fh.write(json.dumps(leg2) + "\n")
    empty_ledger = tmp_path / "ledger.jsonl"
    empty_ledger.write_text("")

    obs = build_observations(trades_path, empty_ledger)
    assert len(obs) == 1
    assert obs[0].net_pnl == 0.0   # +2.0 + -2.0
    assert obs[0].exit_reason == "Stop"  # reflects how the position ultimately ended
    # net_r must be recomputed from the position's TOTAL pnl (0.0/50.0 = 0.0),
    # not left as leg2's own partial r_multiple (-0.04) from
    # _group_by_position's last-leg-only default -- regression guard for the
    # bug where net_r silently used only the final leg's r.
    assert obs[0].net_r == 0.0


def test_build_observations_enriches_from_matching_ledger_entry(tmp_path):
    trades_path = tmp_path / "trades.jsonl"
    trade = dict(direction="long", entry=100.0, exit=101.0, contracts=1, pnl=1.0,
                 slippage_bps=0.0, duration_s=60.0, fsm_exit_state=0, ts=1060.0,
                 is_maker=True, entry_score=80.0, regime="T", bandwidth_pct=50.0,
                 volume_pct=50.0, ofi=0.0, risk_dollars=50.0, r_multiple=0.02,
                 exit_reason="TP1", fees=0.1, strategy_id="trend_continuation",
                 position_id=1)
    with open(trades_path, "w") as fh:
        fh.write(json.dumps(trade) + "\n")

    ledger_path = tmp_path / "ledger.jsonl"
    entry_record = dict(event="entry", ts=1000.0, direction="long", entry_price=100.0,
                         strategy_id="trend_continuation", atr=200.0, atr_pct=40.0,
                         weighted_ofi=5.0, book_pressure=0.1, queue_imbalance=0.05,
                         aggressive_buy_pct=0.6, spread_bps=2.0, funding_rate=0.0,
                         vwap=100.5, open_interest=1_000_000.0, tp1_atr_mult=1.0,
                         tp2_atr_mult=1.5, score=85.0)
    with open(ledger_path, "w") as fh:
        fh.write(json.dumps(entry_record) + "\n")

    obs = build_observations(trades_path, ledger_path)
    assert len(obs) == 1
    assert obs[0].enriched is True
    assert obs[0].atr == 200.0
    assert obs[0].weighted_ofi == 5.0
    assert obs[0].score == 85.0


def test_build_observations_does_not_enrich_when_no_match_exists(tmp_path):
    """A manually-closed trade with no matching ledger exit (the real,
    documented gap: manual_controller.py never calls ledger.record_exit)
    must not be force-matched to an unrelated ledger entry."""
    trades_path = tmp_path / "trades.jsonl"
    trade = dict(direction="long", entry=100.0, exit=101.0, contracts=1, pnl=1.0,
                 slippage_bps=0.0, duration_s=60.0, fsm_exit_state=0, ts=1060.0,
                 is_maker=True, entry_score=80.0, regime="T", bandwidth_pct=50.0,
                 volume_pct=50.0, ofi=0.0, risk_dollars=50.0, r_multiple=0.02,
                 exit_reason="MANUAL_CLOSE_100", fees=0.1, strategy_id="manual(trend_continuation)",
                 position_id=1)
    with open(trades_path, "w") as fh:
        fh.write(json.dumps(trade) + "\n")
    # A ledger entry for a totally different price -- must not match.
    ledger_path = tmp_path / "ledger.jsonl"
    entry_record = dict(event="entry", ts=1000.0, direction="long", entry_price=500.0,
                         strategy_id="trend_continuation")
    with open(ledger_path, "w") as fh:
        fh.write(json.dumps(entry_record) + "\n")

    obs = build_observations(trades_path, ledger_path)
    assert len(obs) == 1
    assert obs[0].enriched is False
    assert obs[0].atr is None


def test_match_ledger_entry_does_not_reuse_a_claimed_entry():
    """Two trades that would both match the same single ledger entry must
    not both claim it -- `used` tracking must prevent double-matching."""
    class FakeTrade:
        def __init__(self, ts, duration_s):
            self.ts = ts
            self.duration_s = duration_s
            self.strategy_id = "trend_continuation"
            self.direction = "long"
            self.entry = 100.0

    entries = [dict(strategy_id="trend_continuation", direction="long",
                     entry_price=100.0, ts=1000.0)]
    used: set[int] = set()
    t1 = FakeTrade(ts=1060.0, duration_s=60.0)
    t2 = FakeTrade(ts=1070.0, duration_s=70.0)
    m1 = _match_ledger_entry(t1, entries, used)
    m2 = _match_ledger_entry(t2, entries, used)
    assert m1 is not None
    assert m2 is None  # already claimed by t1

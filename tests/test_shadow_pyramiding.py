"""Tests for analytics/shadow_pyramiding.py

Validates trade loading, price-path analysis, model simulation,
and output generation.  Mirrors the test style of test_exit_simulator.py.
"""
import os
import sys
import math
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "analytics"))

from shadow_pyramiding import (
    load_trades, analyze_trade, simulate_model,
    _model_stats, TradeRecord, TradeAnalysis, ModelResult,
    _CV, _ADD_PCT, _TP1_ATR_MULT,
)

_TRADES_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "trades.jsonl")

pytestmark = pytest.mark.skipif(
    not os.path.exists(_TRADES_PATH),
    reason="logs/trades.jsonl not present",
)


@pytest.fixture(scope="module")
def trades():
    return load_trades()


@pytest.fixture(scope="module")
def analyses(trades):
    return [analyze_trade(t) for t in trades]


@pytest.fixture(scope="module")
def model_results(trades, analyses):
    return {
        m: [simulate_model(t, a, m) for t, a in zip(trades, analyses)]
        for m in ("A", "B", "C")
    }


# ── Loading ─────────────────────────────────────────────────────────────────────

def test_trade_count(trades):
    """At least 24 trades loaded (snapshot at Phase 7 end)."""
    assert len(trades) >= 24


def test_geometry_mostly_available(trades):
    """At least 90 % of trades have geometry from structured.jsonl."""
    geo = sum(1 for t in trades if t.geometry_available)
    assert geo / len(trades) >= 0.9


def test_all_trades_have_price_path(trades):
    """Every trade should have at least some price-path bars."""
    missing = [t.trade_id for t in trades if len(t.price_path) == 0]
    assert not missing, f"Trades with empty price path: {missing}"


def test_corrected_base_r_full_stops_near_neg_one(trades):
    """Full-stop trades should have corrected base_r close to -1.0."""
    full_stops = [
        t for t in trades
        if t.exit_reason and "stop" in t.exit_reason.lower()
        and t.base_r < -0.5
        and t.geometry_available
    ]
    for t in full_stops:
        assert abs(t.base_r - (-1.0)) < 0.15, (
            f"{t.trade_id} full-stop base_r={t.base_r:.3f} far from -1.0"
        )


def test_stop_dist_positive_when_geometry_available(trades):
    """stop_dist must be positive for all trades with geometry."""
    for t in trades:
        if t.geometry_available:
            assert t.stop_dist > 0, f"{t.trade_id} has stop_dist={t.stop_dist}"


# ── Price-path analysis ──────────────────────────────────────────────────────────

def test_price_path_bars_scale_with_duration(trades):
    """Trades with longer duration should tend to have more price-path bars.

    The relationship is approximate (~1 bar per 60s), so we only check that
    short trades (<5 min) have fewer bars than long trades (>60 min).
    """
    short_trades = [t for t in trades if t.duration_s < 300 and t.price_path]
    long_trades  = [t for t in trades if t.duration_s > 3600 and t.price_path]
    if short_trades and long_trades:
        avg_short = sum(len(t.price_path) for t in short_trades) / len(short_trades)
        avg_long  = sum(len(t.price_path) for t in long_trades)  / len(long_trades)
        assert avg_long > avg_short


def test_reached_1r_consistent_with_max_r(analyses):
    """If max_r_achieved ≥ 1.0 then reached_1r must be True."""
    for a in analyses:
        if a.max_r_achieved >= 1.0:
            assert a.reached_1r, (
                f"{a.trade_id}: max_r={a.max_r_achieved:.2f} but reached_1r=False"
            )


def test_reached_2r_implies_reached_1r(analyses):
    """Reaching +2R requires having first passed +1R."""
    for a in analyses:
        if a.reached_2r:
            assert a.reached_1r, f"{a.trade_id} reached 2R without 1R"


def test_ratchet_only_when_tp1_hit(trades, analyses):
    """ATR ratchet count > 0 only when price exceeded TP1 level."""
    for t, a in zip(trades, analyses):
        if a.ratchet_count > 0:
            assert a.max_r_achieved >= _TP1_ATR_MULT, (
                f"{t.trade_id}: ratchet>0 but max_r={a.max_r_achieved:.2f} < TP1 mult"
            )


def test_time_above_2r_le_time_above_1r(analyses):
    """Time above +2R cannot exceed time above +1R."""
    for a in analyses:
        assert a.time_above_2r_s <= a.time_above_1r_s + _BAR_S, (
            f"{a.trade_id}: time_2r={a.time_above_2r_s} > time_1r={a.time_above_1r_s}"
        )


# Import _BAR_S for the test above
from shadow_pyramiding import _BAR_S


# ── Model simulation ─────────────────────────────────────────────────────────────

def test_model_a_fires_subset_of_reached_1r(trades, analyses, model_results):
    """Model A triggers iff +1R was reached and geometry is available."""
    for t, a, r in zip(trades, analyses, model_results["A"]):
        expected = a.reached_1r and t.geometry_available and t.stop_dist > 0
        assert r.trigger_fired == expected, (
            f"{t.trade_id}: trigger_fired={r.trigger_fired} but expected={expected}"
        )


def test_model_b_fires_subset_of_reached_2r(trades, analyses, model_results):
    """Model B triggers iff +2R was reached and geometry is available."""
    for t, a, r in zip(trades, analyses, model_results["B"]):
        expected = a.reached_2r and t.geometry_available and t.stop_dist > 0
        assert r.trigger_fired == expected, (
            f"{t.trade_id}: B trigger_fired={r.trigger_fired} expected={expected}"
        )


def test_model_b_subset_of_model_a(model_results):
    """Model B can only trigger on trades where Model A also triggered."""
    a_triggered = {r.trade_id for r in model_results["A"] if r.trigger_fired}
    b_triggered = {r.trade_id for r in model_results["B"] if r.trigger_fired}
    extra = b_triggered - a_triggered
    assert not extra, f"Model B triggered without Model A: {extra}"


def test_add_entry_at_theoretical_level_model_a(trades, model_results):
    """Model A add entry = entry ± 1×stop_dist (theoretical trigger level)."""
    for t, r in zip(trades, model_results["A"]):
        if r.trigger_fired:
            sign = 1 if t.direction == "long" else -1
            expected = t.entry + sign * t.stop_dist
            assert abs(r.add_entry - expected) < 0.01, (
                f"{t.trade_id}: add_entry={r.add_entry:.2f} expected={expected:.2f}"
            )


def test_add_entry_at_theoretical_level_model_b(trades, model_results):
    """Model B add entry = entry ± 2×stop_dist."""
    for t, r in zip(trades, model_results["B"]):
        if r.trigger_fired:
            sign = 1 if t.direction == "long" else -1
            expected = t.entry + sign * 2.0 * t.stop_dist
            assert abs(r.add_entry - expected) < 0.01, (
                f"{t.trade_id}: B add_entry={r.add_entry:.2f} expected={expected:.2f}"
            )


def test_add_entry_at_tp1_level_model_c(trades, model_results):
    """Model C add entry = entry ± 1.5×stop_dist (TP1 level)."""
    for t, r in zip(trades, model_results["C"]):
        if r.trigger_fired:
            sign = 1 if t.direction == "long" else -1
            expected = t.entry + sign * _TP1_ATR_MULT * t.stop_dist
            assert abs(r.add_entry - expected) < 0.01, (
                f"{t.trade_id}: C add_entry={r.add_entry:.2f} expected={expected:.2f}"
            )


def test_add_contracts_is_25_pct_of_initial(trades, model_results):
    """Add contracts = floor(25% of initial contracts), minimum 1."""
    for t, r in zip(trades, model_results["A"]):
        if r.trigger_fired:
            expected = max(1, math.floor(t.contracts * _ADD_PCT))
            assert r.add_contracts == expected, (
                f"{t.trade_id}: add_contracts={r.add_contracts} expected={expected}"
            )


def test_combined_pnl_is_base_plus_add(trades, model_results):
    """combined_pnl = base_pnl + add_pnl for all triggered trades."""
    for t, r in zip(trades, model_results["A"]):
        if r.trigger_fired:
            assert abs(r.combined_pnl - (t.base_pnl + r.add_pnl)) < 0.01, (
                f"{t.trade_id}: combined_pnl mismatch"
            )


def test_combined_r_uses_base_risk(trades, model_results):
    """combined_r = combined_pnl / base_risk (base risk as denominator)."""
    for t, r in zip(trades, model_results["A"]):
        if r.trigger_fired and t.risk_dollars > 0:
            expected_cr = r.combined_pnl / t.risk_dollars
            assert abs(r.combined_r - expected_cr) < 0.001, (
                f"{t.trade_id}: combined_r={r.combined_r:.4f} expected={expected_cr:.4f}"
            )


def test_incremental_r_is_combined_minus_base(trades, model_results):
    """incremental_r = combined_r - base_r (primary metric definition)."""
    for t, r in zip(trades, model_results["A"]):
        if r.trigger_fired:
            expected = r.combined_r - t.base_r
            assert abs(r.incremental_r - expected) < 0.001, (
                f"{t.trade_id}: incremental_r mismatch"
            )


def test_add_r_equals_return_on_add_capital(model_results):
    """add_r and return_on_add_capital should be the same metric."""
    for r in model_results["A"]:
        if r.trigger_fired:
            assert abs(r.add_r - r.return_on_add_capital) < 0.001


def test_no_trigger_gives_zero_add_contracts(model_results):
    """If trigger did not fire, add_contracts should be 0."""
    for m in ("A", "B", "C"):
        for r in model_results[m]:
            if not r.trigger_fired:
                assert r.add_contracts == 0, (
                    f"{r.trade_id} model {m}: no trigger but add_contracts={r.add_contracts}"
                )


# ── Statistics ───────────────────────────────────────────────────────────────────

def test_model_stats_n_total_correct(trades, model_results):
    """n_total in stats matches actual trade count."""
    for m in ("A", "B", "C"):
        s = _model_stats(model_results[m], len(trades))
        assert s["n_total"] == len(trades)


def test_model_stats_trigger_rate_consistent(trades, model_results):
    """trigger_rate = n_triggered / n_total."""
    for m in ("A", "B", "C"):
        s = _model_stats(model_results[m], len(trades))
        if s["n_triggered"] > 0:
            expected = s["n_triggered"] / len(trades)
            assert abs(s["trigger_rate"] - expected) < 0.001


def test_model_a_higher_trigger_rate_than_b(trades, model_results):
    """Model A triggers more often than B (+1R easier to reach than +2R)."""
    sa = _model_stats(model_results["A"], len(trades))
    sb = _model_stats(model_results["B"], len(trades))
    assert sa["trigger_rate"] >= sb["trigger_rate"]


def test_add_win_rate_defined_correctly(trades, model_results):
    """add_win_rate = fraction of triggered trades where add_pnl > 0."""
    for m in ("A", "B", "C"):
        s = _model_stats(model_results[m], len(trades))
        if s["n_triggered"] > 0:
            triggered = [r for r in model_results[m] if r.trigger_fired]
            wins = sum(1 for r in triggered if r.add_pnl > 0)
            expected_wr = wins / len(triggered)
            assert abs(s["add_win_rate"] - expected_wr) < 0.001


# ── Output ───────────────────────────────────────────────────────────────────────

def test_csv_generated(tmp_path, monkeypatch):
    """write_csv creates the output file with correct row count."""
    import shadow_pyramiding as sp

    # Point outputs to tmp_path
    original_csv = sp._OUT_CSV
    sp._OUT_CSV = tmp_path / "shadow_pyramiding.csv"
    try:
        trs = load_trades()
        ans = [analyze_trade(t) for t in trs]
        mrs = {m: [simulate_model(t, a, m) for t, a in zip(trs, ans)] for m in ("A","B","C")}
        sp.write_csv(trs, ans, mrs)
        import csv
        with open(sp._OUT_CSV) as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == len(trs)
    finally:
        sp._OUT_CSV = original_csv


def test_report_generated(tmp_path, monkeypatch):
    """write_report creates a non-empty report file."""
    import shadow_pyramiding as sp

    original_report = sp._OUT_REPORT
    sp._OUT_REPORT = tmp_path / "shadow_pyramiding_report.txt"
    try:
        trs = load_trades()
        ans = [analyze_trade(t) for t in trs]
        mrs = {m: [simulate_model(t, a, m) for t, a in zip(trs, ans)] for m in ("A","B","C")}
        sp.write_report(trs, ans, mrs)
        content = sp._OUT_REPORT.read_text()
        assert "SHADOW PYRAMIDING RESEARCH REPORT" in content
        assert "incremental_r" in content.lower() or "Avg incremental R" in content
        assert "STATISTICAL CAVEAT" in content
    finally:
        sp._OUT_REPORT = original_report

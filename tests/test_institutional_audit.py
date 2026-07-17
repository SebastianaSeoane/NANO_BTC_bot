"""Tests for tools/institutional_audit.py.

Focus: the reprocessing math (fee recomputation, sizing rescale) must be
exactly correct, since a wrong number here drives an investment-committee
decision. Uses synthetic trades, not today's real (small, messy) dataset.
"""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import TradeStats
from tools.institutional_audit import (
    reprocess_leg, rescale_to_current_sizing, reprocess_and_group,
    portfolio_simulation, data_integrity_report, CV, CURRENT_FEE_PCT,
)


def _leg(**overrides) -> TradeStats:
    base = dict(
        direction="long", entry=100_000.0, exit=100_300.0, contracts=10,
        pnl=0.0, slippage_bps=0.0, duration_s=100.0, fsm_exit_state=0,
        ts=1000.0, is_maker=True, entry_score=80.0, regime="T",
        bandwidth_pct=50.0, volume_pct=50.0, ofi=0.0, risk_dollars=50.0,
        r_multiple=0.0, exit_reason="TP1", fees=0.0, strategy_id="trend_continuation",
        mfe_r=0.0, mae_r=0.0, mfe_time_s=0.0, post_be_mfe_r=0.0,
        distance_to_tp1=0.0, be_trigger_r=0.0, be_trigger_ofi=0.0,
        be_trigger_aggression_pct=0.0, be_trigger_volume_pct=0.0,
        ofi_at_exit=0.0, aggression_at_exit=0.0, volume_pct_at_exit=0.0,
        position_id=0, trend_ema=0.0,
    )
    base.update(overrides)
    return TradeStats(**base)


# ── reprocess_leg ─────────────────────────────────────────────────────────

def test_reprocess_leg_recomputes_fee_at_current_rate_ignoring_logged_fee():
    """A leg logged with the OLD 0.02% fee (or none at all) must be
    recomputed at CURRENT_FEE_PCT, not trust whatever was stored."""
    t = _leg(entry=100_000.0, exit=100_300.0, contracts=10, fees=999.0)  # stale/garbage logged fee
    r = reprocess_leg(t)
    expected_gross = (100_300.0 - 100_000.0) * 10 * CV
    expected_fee = (100_000.0 + 100_300.0) * 10 * CV * CURRENT_FEE_PCT
    assert abs(r.fees - expected_fee) < 1e-6
    assert abs(r.pnl - (expected_gross - expected_fee)) < 1e-6


def test_reprocess_leg_short_direction_sign():
    t = _leg(direction="short", entry=100_000.0, exit=99_700.0, contracts=10)
    r = reprocess_leg(t)
    expected_gross = (99_700.0 - 100_000.0) * 10 * CV * -1.0  # short profits on price DOWN
    assert expected_gross > 0
    assert r.pnl > 0  # short profited, fee just eats into it


def test_reprocess_leg_r_multiple_uses_risk_dollars():
    t = _leg(entry=100_000.0, exit=100_300.0, contracts=10, risk_dollars=25.0)
    r = reprocess_leg(t)
    assert abs(r.r_multiple - r.pnl / 25.0) < 1e-4


# ── rescale_to_current_sizing ────────────────────────────────────────────

def test_rescale_reduces_contracts_for_a_tight_historical_stop():
    """A tight-stop trade sized under the old price-risk-only formula must
    be rescaled DOWN under the current fee-aware formula -- not up, not
    unchanged."""
    # risk_dollars=50, contracts=27 -> implied old stop_dist = 50/(27*0.01) = 185.19
    t = _leg(entry=64_230.0, exit=64_415.0, contracts=27, risk_dollars=50.0, position_id=0)
    rescaled, was_rescaled = rescale_to_current_sizing(t)
    assert was_rescaled is True
    assert rescaled.contracts < 27
    assert rescaled.contracts >= 1


def test_rescale_skips_multi_leg_grouped_trades():
    """position_id != 0 means this record came from a multi-leg position
    merge -- contracts reflects only the last leg, not the original total,
    so rescaling would be wrong. Must be skipped, not silently misapplied."""
    t = _leg(entry=64_230.0, exit=64_415.0, contracts=27, risk_dollars=50.0, position_id=12345)
    rescaled, was_rescaled = rescale_to_current_sizing(t)
    assert was_rescaled is False
    assert rescaled.contracts == 27  # unchanged


def test_rescale_rejects_outright_when_even_one_contract_exceeds_risk():
    """Mirrors risk.py's own rejection rule: if the current fee-aware engine
    wouldn't even size 1 contract, the trade contributes nothing (contracts=0,
    pnl=0), not a phantom partial position."""
    # Extremely tight implied stop relative to a tiny risk budget
    t = _leg(entry=64_230.0, exit=64_415.0, contracts=1000, risk_dollars=0.01, position_id=0)
    rescaled, was_rescaled = rescale_to_current_sizing(t)
    assert was_rescaled is True
    assert rescaled.contracts == 0
    assert rescaled.pnl == 0.0


def test_rescale_pnl_scales_linearly_with_contract_ratio():
    t = _leg(entry=64_230.0, exit=64_415.0, contracts=27, risk_dollars=50.0, position_id=0)
    original = reprocess_leg(t)
    rescaled, _ = rescale_to_current_sizing(original)
    ratio = rescaled.contracts / original.contracts
    assert abs(rescaled.pnl - original.pnl * ratio) < 1e-4


# ── reprocess_and_group ───────────────────────────────────────────────────

def test_reprocess_and_group_recomputes_total_r_multiple_after_merge():
    """A 2-leg position (TP1 partial win, then a runner stop loss) grouped
    into one trade must have r_multiple = (summed net pnl) / risk_dollars --
    not the last leg's own partial r_multiple."""
    leg1 = _leg(contracts=5, entry=100_000.0, exit=100_300.0, exit_reason="TP1",
                risk_dollars=50.0, position_id=777, ts=1000.0)
    leg2 = _leg(contracts=5, entry=100_000.0, exit=99_700.0, exit_reason="Stop",
                risk_dollars=50.0, position_id=777, ts=1100.0)
    trades, _ = reprocess_and_group([leg1, leg2])
    assert len(trades) == 1
    t = trades[0]
    assert abs(t.r_multiple - t.pnl / 50.0) < 1e-4
    assert t.exit_reason == "Stop"  # reflects how the position ultimately ended


# ── portfolio_simulation ──────────────────────────────────────────────────

def test_portfolio_simulation_compounds_equity_correctly():
    """Two trades each at +1R and +1R with risk 0.5% should compound:
    equity *= 1.005 twice."""
    t1 = _leg(r_multiple=1.0, pnl=50.0, ts=1.0)
    t2 = _leg(r_multiple=1.0, pnl=50.0, ts=2.0)
    lines, metrics = portfolio_simulation([t1, t2])
    expected_equity = 10_000.0 * 1.005 * 1.005
    assert abs(metrics["final_equity"] - expected_equity) < 0.01


def test_portfolio_simulation_all_losses_produces_negative_return_and_drawdown():
    trades = [_leg(r_multiple=-1.0, pnl=-50.0, ts=float(i)) for i in range(5)]
    lines, metrics = portfolio_simulation(trades)
    assert metrics["final_equity"] < 10_000.0
    assert metrics["total_return_pct"] < 0
    assert metrics["max_dd_pct"] > 0


def test_portfolio_simulation_no_drawdown_when_all_wins():
    trades = [_leg(r_multiple=1.0, pnl=50.0, ts=float(i)) for i in range(5)]
    lines, metrics = portfolio_simulation(trades)
    assert metrics["max_dd_pct"] == 0.0


# ── data_integrity_report ────────────────────────────────────────────────

def test_data_integrity_report_categorizes_legacy_fee_rates(tmp_path):
    legacy_fee = (100_000.0 + 100_300.0) * 10 * CV * 0.0002
    legacy = _leg(entry=100_000.0, exit=100_300.0, contracts=10, fees=legacy_fee)
    current = _leg(entry=100_000.0, exit=100_300.0, contracts=10,
                    fees=(100_000.0 + 100_300.0) * 10 * CV * CURRENT_FEE_PCT)
    missing = _leg(entry=100_000.0, exit=100_300.0, contracts=10, fees=0.0)

    fake_ledger = tmp_path / "ledger.jsonl"
    fake_ledger.write_text("")
    lines = data_integrity_report([legacy, current, missing], fake_ledger)
    joined = "\n".join(lines)
    assert "legacy 0.02%: 1" in joined
    assert "current 0.122%: 1" in joined
    assert "zero/missing (pre-fee-tracking): 1" in joined

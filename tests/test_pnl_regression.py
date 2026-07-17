# tests/test_pnl_regression.py
"""
PnL regression suite.

Verifies that the P&L math in the current codebase produces results
that match the 22 live paper trades recorded in logs/trades.jsonl.
Tolerance is 1e-3 USD (3 decimal places) — small differences from
floating-point representation are acceptable.
"""
from __future__ import annotations
import json
import math
import os
import pytest
from instrument import BIT_INSTRUMENT

_TRADES_PATH = os.path.join(
    os.path.dirname(__file__), "..", "logs", "trades.jsonl"
)


def _load_trades():
    trades = []
    with open(_TRADES_PATH) as fh:
        for line in fh:
            line = line.strip()
            if line:
                trades.append(json.loads(line))
    return trades


def _expected_pnl(direction: str, entry: float, exit_price: float, contracts: int,
                   contract_size: float, fees: float = 0.0) -> float:
    """Gross P&L, net of round-trip fees.

    fees defaults to 0.0 for trades logged before fee modeling was added — those
    rows are genuinely fee-free (trade_manager didn't deduct anything at the time),
    not missing data.
    """
    mult = 1 if direction == "long" else -1
    return (exit_price - entry) * contracts * contract_size * mult - fees


TRADES = _load_trades()


@pytest.mark.parametrize("trade", TRADES, ids=[f"trade_{i}" for i in range(len(TRADES))])
def test_pnl_math_matches_logged_value(trade):
    """PnL computed from (exit-entry) × contracts × contract_size × mult must match stored PnL."""
    expected = _expected_pnl(
        direction=trade["direction"],
        entry=trade["entry"],
        exit_price=trade["exit"],
        contracts=trade["contracts"],
        contract_size=BIT_INSTRUMENT.contract_size,
        fees=trade.get("fees", 0.0),
    )
    stored = trade["pnl"]
    assert math.isclose(expected, stored, abs_tol=1e-3), (
        f"PnL mismatch: computed={expected:.6f} stored={stored:.6f} "
        f"dir={trade['direction']} entry={trade['entry']} exit={trade['exit']} "
        f"contracts={trade['contracts']}"
    )


def test_all_trades_use_correct_contract_size():
    """Verify no trade could be re-computed correctly with old contract_size=1.0."""
    for trade in TRADES:
        wrong = _expected_pnl(
            trade["direction"], trade["entry"], trade["exit"],
            trade["contracts"], 1.0
        )
        correct = _expected_pnl(
            trade["direction"], trade["entry"], trade["exit"],
            trade["contracts"], BIT_INSTRUMENT.contract_size,
            fees=trade.get("fees", 0.0),
        )
        stored = trade["pnl"]
        assert math.isclose(correct, stored, abs_tol=1e-3), (
            f"Correct formula doesn't reproduce stored PnL for {trade}"
        )
        # The wrong formula (contract_size=1.0) should differ by 100×
        if trade["pnl"] != 0.0:
            assert not math.isclose(wrong, stored, rel_tol=0.01), (
                f"Old contract_size=1.0 accidentally matches stored PnL — check regression"
            )


def test_r_multiples_consistent_with_risk_dollars():
    """r_multiple sign must match pnl sign; magnitude must be bounded.

    r_multiple = pnl / actual_risk where actual_risk = stop_dist × initial_contracts × cv.
    This differs from pnl / risk_dollars because sizing uses floor(), so actual_risk ≤
    risk_dollars always. For a full stop, r = -1.000 exactly even when pnl/risk_dollars
    is only -0.5 (1 contract sized when budget allowed 2). We verify sign consistency
    and a loose magnitude bound rather than a precise equality.
    """
    for trade in TRADES:
        pnl = trade["pnl"]
        stored_r = trade.get("r_multiple", None)
        if stored_r is None or abs(pnl) < 0.001:
            continue
        # Sign must always match pnl direction
        assert (pnl > 0) == (stored_r > 0), (
            f"r_multiple sign mismatch: pnl={pnl:.4f} r={stored_r} "
            f"exit={trade.get('exit_reason')}"
        )
        # |r| should not be wildly larger than |pnl/risk_dollars| (bounded by floor divergence)
        risk = trade.get("risk_dollars", 0.0)
        if risk > 0:
            budget_r = abs(pnl / risk)
            assert abs(stored_r) <= budget_r * 3.0 + 0.05, (
                f"r_multiple far exceeds pnl/risk_dollars: stored={stored_r:.3f} "
                f"budget_r={budget_r:.3f} pnl={pnl:.4f} risk={risk:.4f}"
            )


def test_all_exits_have_valid_reasons():
    valid_reasons = {"TP1", "TP2", "Stop", "Trail Stop", "Runner Stop", "BE Stop", "Time Exit", "Shutdown"}
    for trade in TRADES:
        reason = trade.get("exit_reason", "")
        assert reason in valid_reasons, (
            f"Unknown exit reason: {reason!r} in trade {trade}"
        )


def test_tp_and_entry_fills_have_zero_slippage():
    """TP/entry orders are resting limit orders -- they fill at their own
    price, never worse. Updated 2026-07-17: stops are exempted below, since
    that day's fix made stop fills use the real (possibly worse) trade
    print instead of assuming a perfect fill at the nominal stop price."""
    for trade in TRADES:
        if trade.get("exit_reason") == "Stop":
            continue
        assert trade.get("slippage_bps", 0.0) == 0.0, (
            f"Non-zero slippage in a non-stop paper fill: {trade}"
        )


def test_stop_fill_slippage_is_small_and_adverse():
    """Since 2026-07-17, a stop fills at the real trade print, which can be
    past (worse than) the nominal stop price during a fast move -- but for
    a normal (non-crash) market it should still be a small deviation, not a
    wild outlier. Bounds slippage_bps to a sanity ceiling rather than
    asserting it's exactly zero."""
    for trade in TRADES:
        if trade.get("exit_reason") != "Stop":
            continue
        slippage = trade.get("slippage_bps", 0.0)
        assert slippage < 50.0, f"Stop fill slippage implausibly large: {trade}"

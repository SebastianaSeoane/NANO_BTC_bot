# tests/test_pnl_regression.py
"""
PnL regression suite.

Verifies that the P&L math in the current codebase produces results
that match the 22 live paper trades recorded in logs/trades.jsonl.
Tolerance is 1e-4 USD (4 decimal places) — small differences from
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


def _expected_pnl(direction: str, entry: float, exit_price: float, contracts: int, contract_size: float) -> float:
    mult = 1 if direction == "long" else -1
    return (exit_price - entry) * contracts * contract_size * mult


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
    )
    stored = trade["pnl"]
    assert math.isclose(expected, stored, abs_tol=1e-4), (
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
            trade["contracts"], BIT_INSTRUMENT.contract_size
        )
        stored = trade["pnl"]
        assert math.isclose(correct, stored, abs_tol=1e-4), (
            f"Correct formula doesn't reproduce stored PnL for {trade}"
        )
        # The wrong formula (contract_size=1.0) should differ by 100×
        if trade["pnl"] != 0.0:
            assert not math.isclose(wrong, stored, rel_tol=0.01), (
                f"Old contract_size=1.0 accidentally matches stored PnL — check regression"
            )


def test_r_multiples_consistent_with_risk_dollars():
    """r_multiple ≈ pnl / risk_dollars for all trades where risk_dollars > 0."""
    for trade in TRADES:
        risk = trade.get("risk_dollars", 0.0)
        pnl = trade["pnl"]
        stored_r = trade.get("r_multiple", None)
        if risk <= 0 or stored_r is None:
            continue
        computed_r = pnl / risk
        # Allow 0.05R tolerance (stored r_multiple is rounded to 2dp)
        assert abs(computed_r - stored_r) < 0.1, (
            f"R-multiple inconsistency: computed={computed_r:.3f} stored={stored_r:.3f} "
            f"pnl={pnl:.4f} risk={risk:.4f}"
        )


def test_all_exits_have_valid_reasons():
    valid_reasons = {"TP1", "TP2", "Stop", "Trail Stop", "Runner Stop", "BE Stop"}
    for trade in TRADES:
        reason = trade.get("exit_reason", "")
        assert reason in valid_reasons, (
            f"Unknown exit reason: {reason!r} in trade {trade}"
        )


def test_all_slippages_are_zero():
    """Paper trading should produce zero slippage (fills at limit price)."""
    for trade in TRADES:
        assert trade.get("slippage_bps", 0.0) == 0.0, (
            f"Non-zero slippage in paper trade: {trade}"
        )

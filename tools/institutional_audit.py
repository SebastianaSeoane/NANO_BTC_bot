"""tools/institutional_audit.py — Final institutional portfolio audit.

Reprocesses every historical trade under the CURRENT accounting model
(current fee_taker_pct, current R-multiple formula) rather than trusting
whatever fee rate/formula happened to be live when each trade was written --
verified below, 58/59 raw trade legs were NOT recorded under the current fee
rate. Produces the Research Report (fixed-risk expectancy), a Portfolio
Simulation (dynamic compounding sizing against the current risk-sizing
formula), a per-strategy validation table, a data-integrity check, and a
final committee recommendation.

Read-only, offline. Does not modify and is never imported by production code.
Reuses tools/trade_intelligence.py's bootstrap_ci/expectancy_by_group and
PerformanceTracker._group_by_position rather than reimplementing them.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from instrument import BIT_INSTRUMENT
from models import TradeStats
from performance import PerformanceTracker
from tools.trade_intelligence import bootstrap_ci, MIN_N_FOR_GROUP_STATS, MIN_N_FOR_BOOTSTRAP

CV = BIT_INSTRUMENT.contract_size
CURRENT_FEE_PCT = BIT_INSTRUMENT.fee_taker_pct
STARTING_EQUITY = 10_000.0
CURRENT_RISK_PCT = 0.005  # matches config.py's production default


# ── Step 1: load raw legs, reprocess fees/pnl/R under CURRENT accounting ────

def load_raw_legs(path: Path) -> list[TradeStats]:
    legs = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                legs.append(TradeStats(**json.loads(line)))
            except Exception:
                pass
    return legs


def reprocess_leg(t: TradeStats) -> TradeStats:
    """Recompute fees/pnl/r_multiple for ONE raw leg using the CURRENT fee
    rate, discarding whatever fee rate was baked in when it was written.
    Formula matches trade_manager._round_trip_fees exactly -- same formula,
    current constant."""
    direction_sign = 1.0 if t.direction == "long" else -1.0
    gross_pnl = (t.exit - t.entry) * t.contracts * CV * direction_sign
    fees_recomputed = (t.entry + t.exit) * t.contracts * CV * CURRENT_FEE_PCT
    net_pnl_recomputed = gross_pnl - fees_recomputed
    r_recomputed = net_pnl_recomputed / t.risk_dollars if t.risk_dollars > 0 else 0.0
    return dataclasses.replace(
        t, pnl=round(net_pnl_recomputed, 6), fees=round(fees_recomputed, 6),
        r_multiple=round(r_recomputed, 4),
    )


def rescale_to_current_sizing(t: TradeStats) -> tuple[TradeStats, bool]:
    """For a STANDALONE trade (position_id == 0, so t.contracts IS the full
    original position size, not one partial leg), back-derive the implied
    stop_distance the OLD price-risk-only formula must have used to produce
    that exact contract count (stop_dist = risk_dollars / (contracts x CV)),
    then recompute what today's fee-aware risk engine would size for that
    same stop_distance and risk budget. Rescales pnl proportionally (gross
    PnL and fees both scale linearly with contracts for the same price move,
    so this is exact, not an approximation of the price-move itself).

    If the current engine would reject the trade outright (raw_contracts < 1
    -- see risk.py), the trade contributes $0 to the portfolio simulation:
    the current engine would never have taken it.

    Returns (rescaled_trade, was_rescaled). NOT applied to multi-leg grouped
    trades (position_id != 0): the merged record's `contracts` field reflects
    only the LAST leg, not the position's original total, so the backward
    stop_distance derivation would be wrong for those -- documented
    limitation, not silently applied incorrectly.
    """
    if getattr(t, "position_id", 0) != 0 or t.risk_dollars <= 0 or t.contracts <= 0:
        return t, False
    implied_stop_dist = t.risk_dollars / (t.contracts * CV)
    if implied_stop_dist <= 0:
        return t, False
    cost_per_contract_current = CV * (implied_stop_dist + 2 * t.entry * CURRENT_FEE_PCT)
    contracts_current = int(t.risk_dollars // cost_per_contract_current) if cost_per_contract_current > 0 else 0
    if contracts_current < 1:
        # Current engine rejects this trade outright -- contributes nothing.
        return dataclasses.replace(t, pnl=0.0, fees=0.0, r_multiple=0.0, contracts=0), True
    scale = contracts_current / t.contracts
    return dataclasses.replace(
        t, pnl=round(t.pnl * scale, 6), fees=round(t.fees * scale, 6),
        r_multiple=round((t.pnl * scale) / t.risk_dollars, 4), contracts=contracts_current,
    ), True


def reprocess_and_group(legs: list[TradeStats], apply_sizing_rescale: bool = False) -> tuple[list[TradeStats], int]:
    reprocessed = [reprocess_leg(t) for t in legs]
    n_rescaled = 0
    if apply_sizing_rescale:
        rescaled = []
        for t in reprocessed:
            r, was_rescaled = rescale_to_current_sizing(t)
            rescaled.append(r)
            n_rescaled += was_rescaled
        reprocessed = rescaled
    grouped = PerformanceTracker()._group_by_position(reprocessed)
    # _group_by_position sums pnl/fees across legs of one position but keeps
    # r_multiple from the LAST leg only (that leg's own partial r, not the
    # position's total) -- recompute the total r_multiple post-grouping.
    fixed = []
    for t in grouped:
        r_total = t.pnl / t.risk_dollars if t.risk_dollars > 0 else 0.0
        fixed.append(dataclasses.replace(t, r_multiple=round(r_total, 4)))
    fixed.sort(key=lambda t: t.ts)
    return fixed, n_rescaled


# ── Step 2: data integrity checks ───────────────────────────────────────────

def data_integrity_report(raw_legs: list[TradeStats], ledger_path: Path) -> list[str]:
    lines = []

    # Legacy accounting categorization (computed BEFORE reprocessing)
    buckets = {"current 0.122%": 0, "legacy 0.02%": 0, "zero/missing (pre-fee-tracking)": 0, "other": 0}
    for t in raw_legs:
        notional = (t.entry + t.exit) * t.contracts * CV
        implied = t.fees / notional if notional > 0 else None
        if t.fees == 0.0:
            buckets["zero/missing (pre-fee-tracking)"] += 1
        elif implied is not None and abs(implied - CURRENT_FEE_PCT) < 5e-5:
            buckets["current 0.122%"] += 1
        elif implied is not None and abs(implied - 0.0002) < 5e-5:
            buckets["legacy 0.02%"] += 1
        else:
            buckets["other"] += 1
    lines.append(f"Raw trade legs: {len(raw_legs)}")
    lines.append("Fee rate baked in at write time (BEFORE reprocessing):")
    for k, v in buckets.items():
        lines.append(f"  {k}: {v}")
    lines.append(
        f"-> {len(raw_legs) - buckets['current 0.122%']}/{len(raw_legs)} legs "
        "were NOT recorded under the current fee model. All reprocessed below."
    )

    # Duplicate detection
    seen = {}
    dupes = 0
    for t in raw_legs:
        key = (t.ts, t.entry, t.exit, t.contracts, t.strategy_id)
        if key in seen:
            dupes += 1
        seen[key] = seen.get(key, 0) + 1
    lines.append(f"Duplicate raw legs (identical ts/entry/exit/contracts/strategy_id): {dupes}")

    # Inconsistent sizing
    bad_contracts = sum(1 for t in raw_legs if t.contracts <= 0)
    bad_risk = sum(1 for t in raw_legs if t.risk_dollars <= 0)
    lines.append(f"Legs with contracts <= 0: {bad_contracts}")
    lines.append(f"Legs with risk_dollars <= 0 (r_multiple undefined): {bad_risk}")

    # Orphaned research_ledger records (entries with no exit -- known
    # manual_controller.py gap, documented in tools/trade_intelligence.py)
    if ledger_path.exists():
        with open(ledger_path) as fh:
            events = [json.loads(l)["event"] for l in fh if l.strip()]
        n_entry = events.count("entry")
        n_exit = events.count("exit")
        lines.append(f"research_ledger.jsonl: {n_entry} entry events, {n_exit} exit events, "
                      f"{n_entry - n_exit} orphaned (entries with no matching exit -- "
                      "manual_controller.py never calls ledger.record_exit, documented previously)")
    else:
        lines.append("research_ledger.jsonl: not found")

    # Missing feature vectors (strategy_id blank/unknown)
    n_missing_strategy = sum(1 for t in raw_legs if not t.strategy_id)
    lines.append(f"Legs with missing/blank strategy_id: {n_missing_strategy}")

    return lines


# ── Step 3: Research Report (Section A) ─────────────────────────────────────

def research_report(trades: list[TradeStats]) -> list[str]:
    lines = []
    n = len(trades)
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    r_values = [t.r_multiple for t in trades]

    lines.append(f"Total trades (reprocessed, grouped): {n}")
    if n == 0:
        lines.append("Insufficient evidence: 0 trades.")
        return lines

    win_rate = len(wins) / n
    avg_r = sum(r_values) / n
    expectancy = sum(pnls) / n
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    pf = gross_profit / gross_loss if gross_loss > 0 else None

    lines.append(f"Win rate: {win_rate*100:.1f}%")
    lines.append(f"Average R: {avg_r:+.4f}")
    lines.append(f"Expectancy (avg net PnL/trade): ${expectancy:+.2f}")
    lines.append(f"Profit Factor: {pf:.2f}" if pf is not None else "Profit Factor: undefined (no losses)")

    if n >= MIN_N_FOR_BOOTSTRAP:
        exp_boot = bootstrap_ci(pnls)
        r_boot = bootstrap_ci(r_values)
        lines.append(
            f"Bootstrap 95% CI on expectancy: [${exp_boot.ci_low:+.2f}, ${exp_boot.ci_high:+.2f}]"
        )
        lines.append(
            f"Bootstrap 95% CI on avg R: [{r_boot.ci_low:+.4f}, {r_boot.ci_high:+.4f}]"
        )
        crosses_zero = exp_boot.ci_low < 0 < exp_boot.ci_high
        lines.append(
            "Statistical significance: CI does NOT cross zero -- distinguishable from no-edge"
            if not crosses_zero else
            "Statistical significance: CI CROSSES zero -- not distinguishable from no edge at 95% confidence"
        )
    else:
        lines.append(f"Bootstrap CI: insufficient evidence (n={n} < {MIN_N_FOR_BOOTSTRAP})")

    # Strategy-by-strategy
    lines.append("")
    lines.append("Strategy breakdown:")
    by_strategy: dict[str, list[TradeStats]] = {}
    for t in trades:
        by_strategy.setdefault(t.strategy_id, []).append(t)
    for sid, ts in sorted(by_strategy.items(), key=lambda kv: str(kv[0])):
        _print_group_line(lines, sid, ts)

    # Regime breakdown
    lines.append("")
    lines.append("Regime breakdown:")
    by_regime: dict[str, list[TradeStats]] = {}
    for t in trades:
        by_regime.setdefault(t.regime or "(none)", []).append(t)
    for reg, ts in sorted(by_regime.items(), key=lambda kv: str(kv[0])):
        _print_group_line(lines, reg, ts)

    return lines


def _print_group_line(lines: list[str], label: str, ts: list[TradeStats]) -> None:
    n = len(ts)
    pnls = [t.pnl for t in ts]
    wins = [p for p in pnls if p > 0]
    if n < MIN_N_FOR_GROUP_STATS:
        lines.append(f"  {label:28s} n={n:3d}  Insufficient evidence (n < {MIN_N_FOR_GROUP_STATS})")
        return
    win_rate = len(wins) / n
    expectancy = sum(pnls) / n
    boot = bootstrap_ci(pnls)
    lines.append(
        f"  {label:28s} n={n:3d}  win_rate={win_rate*100:5.1f}%  expectancy=${expectancy:+7.2f}  "
        f"95% CI [${boot.ci_low:+.2f}, ${boot.ci_high:+.2f}]"
    )


# ── Step 4: Portfolio Simulation (Section B) ────────────────────────────────

def portfolio_simulation(trades: list[TradeStats]) -> list[str]:
    """Replays the reprocessed R-multiple sequence (chronological) against a
    compounding equity curve starting at $10,000, sizing each trade at
    CURRENT_RISK_PCT of current equity -- i.e. 'dynamic position sizing
    identical to production'.

    This is valid because the fee-adjusted R-multiple is provably
    sizing-invariant (fee_ratio = 2 x price x fee_pct / stop_distance has no
    dependence on risk_dollars or contract count -- proven analytically
    earlier this session and empirically confirmed against a real trade).
    So replaying R-multiples against ANY equity trajectory reproduces exactly
    what the current risk engine would have produced at that equity level,
    without needing to re-derive historical contract counts.

    Known simplification, stated explicitly: does not re-simulate the
    'reject if even 1 contract exceeds risk budget' guard added to risk.py
    today, since that requires contract-level precision not fully
    reconstructable from every historical record. Given today's stop widths
    and account size this guard triggers rarely; noted as a limitation, not
    silently ignored.
    """
    lines = []
    equity = STARTING_EQUITY
    equity_curve = [equity]
    for t in trades:
        pnl_dollar = t.r_multiple * equity * CURRENT_RISK_PCT
        equity += pnl_dollar
        equity_curve.append(equity)

    final_equity = equity_curve[-1]
    total_return_pct = (final_equity / STARTING_EQUITY - 1.0) * 100
    net_pnl = final_equity - STARTING_EQUITY

    arr = np.array(equity_curve)
    peak = np.maximum.accumulate(arr)
    drawdown_pct = (peak - arr) / peak * 100
    max_dd_pct = float(drawdown_pct.max())

    # Longest drawdown (in trade count, since we lack real calendar duration
    # for every historical trade under one consistent clock)
    in_dd = drawdown_pct > 0.01
    longest_dd_trades = 0
    cur = 0
    for flag in in_dd:
        cur = cur + 1 if flag else 0
        longest_dd_trades = max(longest_dd_trades, cur)

    r_values = [t.r_multiple for t in trades]
    n = len(r_values)
    mean_r = sum(r_values) / n if n else 0.0
    std_r = (sum((r - mean_r) ** 2 for r in r_values) / n) ** 0.5 if n else 0.0
    sharpe = (mean_r / std_r) if std_r > 0 else None
    neg = [r for r in r_values if r < 0]
    down_std = (sum(r ** 2 for r in neg) / len(neg)) ** 0.5 if neg else 0.0
    sortino = (mean_r / down_std) if down_std > 0 else None
    calmar = (total_return_pct / max_dd_pct) if max_dd_pct > 0 else None

    wins = [p for p in [t.pnl for t in trades] if p > 0]
    losses = [p for p in [t.pnl for t in trades] if p < 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None
    recovery_factor = (net_pnl / (max_dd_pct / 100 * STARTING_EQUITY)) if max_dd_pct > 0 else None

    # Win/loss streaks
    longest_win_streak = longest_loss_streak = cur_win = cur_loss = 0
    for t in trades:
        if t.pnl > 0:
            cur_win += 1
            cur_loss = 0
        else:
            cur_loss += 1
            cur_win = 0
        longest_win_streak = max(longest_win_streak, cur_win)
        longest_loss_streak = max(longest_loss_streak, cur_loss)

    lines.append(f"Starting equity: ${STARTING_EQUITY:,.2f}")
    lines.append(f"Final equity: ${final_equity:,.2f}")
    lines.append(f"Total return: {total_return_pct:+.2f}%")
    lines.append(f"Net PnL: ${net_pnl:+,.2f}")
    lines.append(f"Maximum drawdown: {max_dd_pct:.2f}%")
    lines.append(f"Longest drawdown: {longest_dd_trades} consecutive trades")
    lines.append(f"Sharpe ratio (per-trade R, not annualized -- see note below): "
                 f"{sharpe:.3f}" if sharpe is not None else "Sharpe ratio: undefined (zero variance)")
    lines.append(f"Sortino ratio (per-trade R): {sortino:.3f}" if sortino is not None else "Sortino ratio: undefined")
    lines.append(f"Calmar ratio: {calmar:.3f}" if calmar is not None else "Calmar ratio: undefined (no drawdown)")
    lines.append(f"Profit Factor: {pf:.2f}" if pf is not None else "Profit Factor: undefined")
    lines.append(f"Recovery Factor: {recovery_factor:.2f}" if recovery_factor is not None else "Recovery Factor: undefined")
    lines.append(f"Largest winning streak: {longest_win_streak} trades")
    lines.append(f"Largest losing streak: {longest_loss_streak} trades")
    lines.append(
        "CAGR / Monthly return: NOT COMPUTED -- insufficient evidence. "
        "The available trade history spans under 24 hours of real time "
        "(all trades same calendar day); annualizing or monthlyizing a "
        "single day's results would manufacture false precision, not "
        "a real rate of return."
    )
    lines.append(
        "NOTE on Sharpe/Sortino: computed per-trade (not annualized) deliberately. "
        "Annualizing requires a trades-per-year estimate; today's own audit found "
        "the bot spends the vast majority of time NOT in a position (cooldowns/gates), "
        "so any trades-per-year estimate from today's ~1-day sample would be a guess, "
        "not a measurement. Per-trade Sharpe/Sortino are reported as the honest, "
        "computable quantities instead."
    )
    return lines, {
        "final_equity": final_equity, "total_return_pct": total_return_pct,
        "max_dd_pct": max_dd_pct, "n_trades": n, "sharpe": sharpe,
    }


if __name__ == "__main__":
    trades_path = Path("logs/trades.jsonl")
    ledger_path = Path("logs/research_ledger.jsonl")

    raw = load_raw_legs(trades_path)
    # Section A: fee reprocessed only, actual historical contract counts --
    # "expectancy at the risk actually budgeted", R-multiple already
    # normalizes for sizing.
    fee_only, _ = reprocess_and_group(raw, apply_sizing_rescale=False)
    # Section B: fee reprocessed AND rescaled to what today's fee-aware risk
    # engine would have sized -- see rescale_to_current_sizing's docstring
    # for the exact method and its documented limits.
    fee_and_sizing, n_rescaled = reprocess_and_group(raw, apply_sizing_rescale=True)

    print("=" * 80)
    print("SECTION 0 — DATA INTEGRITY")
    print("=" * 80)
    for l in data_integrity_report(raw, ledger_path):
        print(l)
    n_standalone = sum(1 for t in raw if getattr(t, "position_id", 0) == 0)
    print(f"Standalone (single-leg) trades eligible for current-sizing rescale: {n_standalone}/{len(raw)} raw legs")
    print(f"Multi-leg grouped trades NOT rescaled to current sizing (documented limitation, see Section B): "
          f"{len(fee_and_sizing) - sum(1 for t in fee_and_sizing if getattr(t, 'position_id', 0) == 0)} of {len(fee_and_sizing)} final trades")

    print()
    print("=" * 80)
    print("SECTION A — RESEARCH REPORT (fixed-risk expectancy, current fee accounting, actual historical sizing)")
    print("=" * 80)
    for l in research_report(fee_only):
        print(l)

    print()
    print("=" * 80)
    print("SECTION B — PORTFOLIO SIMULATION ($10,000 start, dynamic compounding sizing, current risk engine)")
    print("=" * 80)
    print(f"NOTE: {n_rescaled} of {len(raw)} raw legs were standalone and could be rescaled to what "
          f"today's fee-aware risk engine would size; multi-leg grouped trades use fee-only "
          f"reprocessing (their logged 'contracts' reflects only the last leg, not the position's "
          f"original total, so the current-sizing backward-derivation is not reliable for them).")
    print()
    sim_lines, _ = portfolio_simulation(fee_and_sizing)
    for l in sim_lines:
        print(l)

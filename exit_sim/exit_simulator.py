"""exit_simulator.py — Historical exit simulation framework for NANO BTC Futures.

PURPOSE
-------
Replay historical trades with alternative exit management rules to determine
whether negative expectancy is caused by entry quality or exit architecture.
This is a read-only research module. No production code is modified.

DATA SOURCE
-----------
Primary: logs/trades.jsonl (45 trade records → 35 positions, as of the frozen
  test fixture tests/fixtures/trades_snapshot_45.jsonl, 2026-07-16)
Future:  logs/research_ledger.jsonl (once populated)

RECONSTRUCTION METHODOLOGY
--------------------------
trades.jsonl was written by pre-Phase-1 code so mfe_r/mae_r are in OLD units:
  mfe_r_old = mfe_per × contracts × 0.01 / risk_dollars

BE trigger is logged as: be_trigger_r = pnl_at_trigger / risk_dollars (old units)

Correction:
  mfe_per = mfe_r_old × risk_dollars / (contracts × 0.01)           [price pts]
  corrected_mfe_r = mfe_per / stop_dist                              [dimensionless]

For distance_to_tp1 (code: pos.tp1 - pos.mfe_price for long):
  tp1_dist = mfe_per + distance_to_tp1                               [price pts]
  stop_dist = tp1_dist / tp1_atr_mult                                [price pts]

Both strategies use tp1_atr_mult=1.5, stop_mult=1.0 (Regime A/T) or 1.5 (B).

Exit types derived from exit_reason and pnl sign:
  TP_HIT   : exit_reason contains "TP" or "Runner"
  BE_STOP  : exit_reason == "Stop" and pnl > 0
  FULL_STOP: exit_reason == "Stop" and pnl <= 0

EXPERIMENT PARAMETERS
---------------------
Experiments change only the NUMERIC PARAMETER being tested — all other
logic is held constant. The model uses MFE/MAE summary data, not tick data.

For simulated TP1 hits, position is split:
  - TP1 portion (TP1_PCT = 20%) closed at new TP1 price
  - Runner portion (80%) closed based on assumed path:
    * If original exit was BE_STOP (price reversed from MFE to ~entry):
      runner exits at the BE stop level (be_exit_r ≈ 35.6/stop_dist)
    * If original exit was FULL_STOP (price continued to full loss):
      runner hits trailing stop at: trail_stop_r = new_tp1_atr_mult/stop_mult - trail_mult/stop_mult

BE exit level for 40-contract BIT positions (updated 2026-07-17: exit_manager.
breakeven_stop() now charges fee_pct on BOTH legs of the round trip, not one —
see the breakeven fee-calibration fix. Updated again same day: fee_pct
corrected from 0.0002/0.02% to 0.00122/0.122%, verified against a live
Coinbase order form — the old rate was never verified and was 6.1x too low):
  BE stop is placed at entry ± (2 × fee_pct × entry + offset_ticks × tick_size)
  ≈ entry ± (2 × 0.00122 × 64000 + 2.0 × 5.0) = entry ± 166.16 pts
  be_exit_r ≈ 166.16 / stop_dist

ASSUMPTIONS (document honestly, don't pretend these are exact)
  1. Price path between known MFE and exit is linear/monotone
  2. TP1_PCT = 20% (matches MomentumScaling for score ≥ 70)
  3. Runner after simulated TP1 exits at BE level for BE-stop paths
  4. Runner after simulated TP1 exits at trail stop for full-stop paths
  5. Positions with unknown MFE (T01-T03): unchanged for Exp A/B
  6. Time exit (Exp D): exit at entry (0R) if no TP1 hit by time limit
  7. For TP-hit positions in Exp D: TP1 portion unchanged; runner exits at 0R
     if runner duration > time_limit - tp1_time_s
"""
from __future__ import annotations

import json
import math
import os
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Support running as a script (python exit_sim/exit_simulator.py) as well as
# being imported by tests that already put the project root on sys.path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from instrument import BIT_INSTRUMENT


# ── Constants ─────────────────────────────────────────────────────────────────

_CV             = BIT_INSTRUMENT.contract_size  # BTC per contract
_FEE_PCT        = BIT_INSTRUMENT.fee_taker_pct  # read live instead of a copy that can go stale
_TP1_PCT        = 0.20    # fraction of position closed at TP1
_RUNNER_PCT     = 1.0 - _TP1_PCT
_TP1_ATR_MULT   = 1.5     # current (baseline) TP1 target multiplier
_TP2_ATR_MULT   = 3.0     # current TP2 target multiplier
# Breakeven stop offset from entry: 2x round-trip fee (at a representative
# ~$64,000 BTC price) + a 2-tick buffer. Recomputed from the live fee rate
# rather than hardcoded so this can't silently drift from production again.
_BE_OFFSET_PTS  = 2 * _FEE_PCT * 64_000.0 + 2.0 * 5.0

# Per-regime parameters
_REGIME_PARAMS = {
    "A": {"stop_mult": 1.0, "trail_mult": 1.5},
    "B": {"stop_mult": 1.5, "trail_mult": 2.0},
    "C": {"stop_mult": 2.0, "trail_mult": 2.5},
    "T": {"stop_mult": 1.0, "trail_mult": 1.5},  # trend_continuation uses same as A
}


def _leg_fee(record: dict) -> float:
    """Actual round-trip fee for one trade leg.

    Uses the logged 'fees' field when present (trades written after fee
    modeling was added to trade_manager.py); reconstructs it from
    entry/exit/contracts using the same formula for older records that
    predate that field.
    """
    if "fees" in record:
        return record["fees"]
    entry = record.get("entry", 0.0)
    exit_ = record.get("exit", 0.0)
    contracts = record.get("contracts", 0)
    return (entry + exit_) * contracts * _CV * _FEE_PCT


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class PositionRecord:
    """Reconstructed position with corrected analytics."""
    pos_id:        str
    direction:     str
    strategy_id:   str
    regime:        str
    stop_dist:     float    # reconstructed stop distance in price pts
    actual_risk:   float    # stop_dist × initial_contracts × CV (USD)
    tp1_dist:      float    # TP1 distance from entry in price pts
    tp1_r:         float    # tp1_dist / stop_dist (corrected R units)
    mfe_per:       float    # max favorable excursion in price pts (0 = unknown)
    mfe_r:         float    # mfe_per / stop_dist (0 = unknown)
    mae_r:         float    # MAE in corrected R units
    mfe_time_s:    float    # seconds to MFE
    duration_s:    float    # total trade duration
    pnl:           float    # actual realised PnL (USD)
    corrected_r:   float    # pnl / actual_risk
    exit_type:     str      # "BE_STOP", "FULL_STOP", "TP_HIT"
    mfe_available: bool     # False for T01-T03 (no MFE data)
    total_fee_usd: float = 0.0   # actual round-trip fee(s) for this position (USD)
    # Derived at construction
    be_exit_r:     float = field(init=False)  # R value at BE-stop exit level
    fee_r:         float = field(init=False)  # total_fee_usd / actual_risk

    def __post_init__(self) -> None:
        self.be_exit_r = _BE_OFFSET_PTS / self.stop_dist if self.stop_dist > 0 else 0.0
        self.fee_r = self.total_fee_usd / self.actual_risk if self.actual_risk > 0 else 0.0


@dataclass
class ExperimentResult:
    """Per-position result under one experiment."""
    pos_id:    str
    baseline_r: float
    simulated_r: float
    changed:   bool
    change_reason: str = ""


# ── Reconstruction logic ───────────────────────────────────────────────────────

def _exit_type(record: dict) -> str:
    reason = record.get("exit_reason", "")
    pnl    = record.get("pnl", 0.0)
    if "TP" in reason or "Runner" in reason or "Trail" in reason:
        return "TP_HIT"
    return "BE_STOP" if pnl > 0 else "FULL_STOP"


def _reconstruct_stop_dist(
    records:    list[dict],
    regime:     str,
    pnl_total:  float,
    contracts_init: int,
) -> Optional[float]:
    """
    Reconstruct stop distance in price points.

    Priority:
    1. From total PnL of a FULL_STOP position: stop_dist = abs(pnl)/(contracts×CV)
    2. From TP1 exit price: stop_dist = tp1_dist / tp1_atr_mult
    3. From mfe_r_old + distance_to_tp1: stop_dist = (mfe_per + dist_tp1) / tp1_atr_mult
    4. Returns None if data insufficient (T01-T03)
    """
    # Case 1: full-stop — pnl = -stop_dist × contracts × CV
    if pnl_total < 0:
        return abs(pnl_total) / (contracts_init * _CV)

    # Case 2: TP1 was hit (exit price gives tp1_dist directly)
    for r in records:
        if "TP" in r.get("exit_reason", "") and r.get("entry") is not None:
            entry = r["entry"]
            exit_ = r["exit"]
            direction = r["direction"]
            tp1_dist = (exit_ - entry) if direction == "long" else (entry - exit_)
            if tp1_dist > 0:
                return tp1_dist / _TP1_ATR_MULT

    # Case 3: BE stop with mfe_r_old and distance_to_tp1 both present
    for r in records:
        mfe_r_old  = r.get("mfe_r", math.nan)
        dist_tp1   = r.get("distance_to_tp1", math.nan)
        risk_usd   = r.get("risk_dollars", 0.0)
        contracts  = r.get("contracts", contracts_init)
        if not (math.isnan(mfe_r_old) or math.isnan(dist_tp1)) and mfe_r_old > 0:
            mfe_per = mfe_r_old * risk_usd / (contracts * _CV)
            tp1_dist = mfe_per + dist_tp1
            if tp1_dist > 0:
                return tp1_dist / _TP1_ATR_MULT

    return None  # T01-T03 no MFE data


def _reconstruct_mfe(record: dict, stop_dist: float) -> tuple[float, float]:
    """Return (mfe_per, corrected_mfe_r). (0, 0) if data unavailable."""
    mfe_r_old = record.get("mfe_r", math.nan)
    if math.isnan(mfe_r_old) or mfe_r_old == 0:
        return 0.0, 0.0
    risk_usd  = record.get("risk_dollars", 0.0)
    contracts = record.get("contracts", 40)
    mfe_per   = mfe_r_old * risk_usd / (contracts * _CV)
    mfe_r_corr = mfe_per / stop_dist if stop_dist > 0 else 0.0
    return mfe_per, mfe_r_corr


def _reconstruct_mae(record: dict, stop_dist: float) -> float:
    """Return corrected MAE in R units."""
    mae_r_old = record.get("mae_r", math.nan)
    if math.isnan(mae_r_old) or mae_r_old == 0:
        return 0.0
    risk_usd  = record.get("risk_dollars", 0.0)
    contracts = record.get("contracts", 40)
    mae_per   = abs(mae_r_old) * risk_usd / (contracts * _CV)
    return -(mae_per / stop_dist) if stop_dist > 0 else 0.0


def load_positions(path: str | Path = "logs/trades.jsonl") -> list[PositionRecord]:
    """
    Load trades.jsonl and reconstruct position records.

    Only one position is ever open at a time in this bot (risk.py rejects new
    signals while a position is open), so consecutive raw records sharing the
    same direction AND entry price are unambiguously legs of the same logical
    position (e.g. a TP1 partial followed by the eventual TP2/Trail/
    Runner-Stop/Stop close of the remaining contracts).
    """
    raw: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                raw.append(json.loads(line))
    raw.sort(key=lambda r: r.get("ts", 0.0))

    groups: list[list[dict]] = []
    for r in raw:
        if (groups
                and r["direction"] == groups[-1][0]["direction"]
                and abs(r["entry"] - groups[-1][0]["entry"]) < 1e-6):
            groups[-1].append(r)
        else:
            groups.append([r])

    positions: list[PositionRecord] = []
    for pos_num, records in enumerate(groups, start=1):
        if len(records) == 1:
            _build_single(pos_num, records, positions)
        else:
            _build_group(pos_num, records, positions)
    return positions


def _build_single(pos_num: int, records: list[dict], out: list[PositionRecord]) -> None:
    r = records[0]
    direction    = r["direction"]
    regime       = r.get("regime", "A")
    strategy_id  = r.get("strategy_id", "?")
    contracts    = r.get("contracts", 40)
    pnl          = r.get("pnl", 0.0)
    duration_s   = r.get("duration_s", 0.0)
    mfe_time_s   = r.get("mfe_time_s", 0.0)
    exit_t       = _exit_type(r)

    stop_dist = _reconstruct_stop_dist(records, regime, pnl, contracts)
    if stop_dist is None:
        # T01-T03: estimate from corrected R derived from pnl and exit price
        # pnl = be_exit_r × stop_dist × contracts × CV → stop_dist = pnl / (be_exit_r × cv × contracts)
        # But we don't know be_exit_r without stop_dist. Use the actual exit PnL
        # and assume the exit is at the BE level: be_exit_pts = exit - entry (approx 22.8 pts).
        # Then: stop_dist = actual_exit_pnl / (be_exit_pts × contracts × CV) × be_exit_pts
        # Simplify: stop_dist = abs(pnl) / (contracts × CV) × (stop_dist / exit_pts)
        # We know exit is ~22.8 pts: stop_dist = (pnl / (22.8 × contracts × CV)) × stop_dist
        # Circular. Instead, back-calculate from pnl and the known be_exit_r from Phase 6:
        # Assigned from the Phase 6 corrected R analysis:
        corr_r_by_pos = {1: 0.182, 2: 0.070, 3: 0.170}
        corr_r = corr_r_by_pos.get(pos_num, 0.15)
        actual_risk = abs(pnl) / abs(corr_r) if corr_r != 0 else abs(pnl)
        stop_dist = actual_risk / (contracts * _CV)
        mfe_available = False
    else:
        mfe_available = True

    actual_risk = stop_dist * contracts * _CV
    tp1_dist    = stop_dist * _TP1_ATR_MULT
    tp1_r       = tp1_dist / stop_dist  # always = _TP1_ATR_MULT / stop_mult; = 1.5 here
    corrected_r = pnl / actual_risk if actual_risk > 0 else 0.0

    mfe_per, mfe_r = _reconstruct_mfe(r, stop_dist) if mfe_available else (0.0, 0.0)
    mae_r = _reconstruct_mae(r, stop_dist) if mfe_available else 0.0

    out.append(PositionRecord(
        pos_id=f"P{pos_num:02d}",
        direction=direction,
        strategy_id=strategy_id,
        regime=regime,
        stop_dist=round(stop_dist, 1),
        actual_risk=round(actual_risk, 2),
        tp1_dist=round(tp1_dist, 1),
        tp1_r=round(tp1_r, 3),
        mfe_per=round(mfe_per, 1),
        mfe_r=round(mfe_r, 3),
        mae_r=round(mae_r, 3),
        mfe_time_s=mfe_time_s,
        duration_s=duration_s,
        pnl=round(pnl, 4),
        corrected_r=round(corrected_r, 3),
        exit_type=exit_t,
        mfe_available=mfe_available,
        total_fee_usd=round(_leg_fee(r), 4),
    ))


def _build_group(
    pos_num: int,
    records: list[dict],
    out: list[PositionRecord],
) -> None:
    """Merge multi-record position (TP1+TP2+Runner or TP1+Trail)."""
    r0           = records[0]      # anchor record (TP1 hit gives entry/stop data)
    direction    = r0["direction"]
    regime       = r0.get("regime", "A")
    strategy_id  = r0.get("strategy_id", "?")
    # Initial contracts = sum of all records' contracts
    contracts_init = sum(r.get("contracts", 0) for r in records)
    pnl_total    = sum(r.get("pnl", 0.0) for r in records)
    duration_s   = sum(r.get("duration_s", 0.0) for r in records)
    mfe_time_s   = max(r.get("mfe_time_s", 0.0) for r in records)

    stop_dist = _reconstruct_stop_dist(records, regime, pnl_total, contracts_init)
    if stop_dist is None:
        stop_dist = 132.0  # fallback

    actual_risk = stop_dist * contracts_init * _CV
    tp1_dist    = stop_dist * _TP1_ATR_MULT
    tp1_r       = tp1_dist / stop_dist
    corrected_r = pnl_total / actual_risk if actual_risk > 0 else 0.0

    # MFE for combined position = TP1 distance (the TP was hit = max confirmed)
    mfe_per = tp1_dist
    mfe_r   = 1.0 * _TP1_ATR_MULT  # = tp1_r = 1.5

    out.append(PositionRecord(
        pos_id=f"P{pos_num:02d}",
        direction=direction,
        strategy_id=strategy_id,
        regime=regime,
        stop_dist=round(stop_dist, 1),
        actual_risk=round(actual_risk, 2),
        tp1_dist=round(tp1_dist, 1),
        tp1_r=round(tp1_r, 3),
        mfe_per=round(mfe_per, 1),
        mfe_r=round(mfe_r, 3),
        mae_r=0.0,
        mfe_time_s=mfe_time_s,
        duration_s=duration_s,
        pnl=round(pnl_total, 4),
        corrected_r=round(corrected_r, 3),
        exit_type="TP_HIT",
        mfe_available=True,
        total_fee_usd=round(sum(_leg_fee(rec) for rec in records), 4),
    ))


# ── Simulation core ───────────────────────────────────────────────────────────

def simulate_baseline(positions: list[PositionRecord]) -> list[float]:
    return [p.corrected_r for p in positions]


def simulate_exp_a(
    positions: list[PositionRecord],
    new_tp1_atr_mult: float = 1.0,
) -> list[ExperimentResult]:
    """
    EXP A / EXP B: Change TP1 target from 1.5×ATR to new_tp1_atr_mult×ATR.

    For each position:
    - Compute new_tp1_r = new_tp1_atr_mult / stop_mult (in corrected R units)
    - If mfe_r >= new_tp1_r AND not already a TP_HIT in baseline:
      * Close TP1_PCT at new_tp1_r
      * Runner exits at:
        - BE stop path → runner exits at be_exit_r (known from actual exit)
        - Full stop path → runner hits trail stop at trail_stop_r (computed from regime)
    - Already TP_HIT: unchanged (conservative assumption)
    - Unknown MFE (T01-T03): unchanged
    """
    results = []
    for p in positions:
        params     = _REGIME_PARAMS.get(p.regime, _REGIME_PARAMS["A"])
        stop_mult  = params["stop_mult"]
        trail_mult = params["trail_mult"]

        new_tp1_r     = new_tp1_atr_mult / stop_mult
        # After TP1 hit, trailing stop at (tp1_dist - trail_mult×ATR) / stop_dist
        trail_stop_r  = new_tp1_atr_mult / stop_mult - trail_mult / stop_mult

        # Positions already hitting TP1 in baseline: conservative, keep unchanged
        if p.exit_type == "TP_HIT":
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=p.corrected_r, changed=False,
                change_reason="already TP_HIT (conservative: unchanged)",
            ))
            continue

        # Unknown MFE: can't determine if new TP1 hit → unchanged
        if not p.mfe_available:
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=p.corrected_r, changed=False,
                change_reason="MFE unknown (T01-T03), unchanged",
            ))
            continue

        # Did MFE reach the new TP1?
        if p.mfe_r >= new_tp1_r:
            if p.exit_type == "BE_STOP":
                # Price went to MFE then reversed to BE level
                # Runner exits at the same BE level as actual exit
                sim_r = _TP1_PCT * new_tp1_r + _RUNNER_PCT * p.be_exit_r
                reason = (f"BE→TP1 at {new_tp1_r:.2f}R: "
                          f"20%×{new_tp1_r:.2f}R + 80%×{p.be_exit_r:.3f}R(BE)")
            else:
                # Full stop: price went to MFE then continued to full stop
                # Runner hits trailing stop at trail_stop_r on the way down
                sim_r = _TP1_PCT * new_tp1_r + _RUNNER_PCT * trail_stop_r
                reason = (f"FS→TP1 at {new_tp1_r:.2f}R: "
                          f"20%×{new_tp1_r:.2f}R + 80%×{trail_stop_r:.3f}R(trail)")
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=round(sim_r, 3), changed=True, change_reason=reason,
            ))
        else:
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=p.corrected_r, changed=False,
                change_reason=f"MFE {p.mfe_r:.3f}R < {new_tp1_r:.2f}R threshold",
            ))
    return results


def simulate_exp_c(positions: list[PositionRecord]) -> list[ExperimentResult]:
    """
    EXP C: No BE movement. Static stop at initial level until TP1 or full stop.

    Effect:
    - BE_STOP positions → FULL_STOP (-1.0R): without BE, the stop never moves
      so if price reverses it hits the full stop rather than the breakeven stop.
    - TP_HIT positions unchanged (BE is irrelevant once TP1 fires).
    - FULL_STOP positions unchanged (stop was already static — the BE wasn't
      triggered on these trades so Exp C makes no difference to them).

    Assumption: all BE_STOP trades (including T01-T03) would have become full
    stops because their MFE was < 1.5R (the TP1 target was not reached in any of
    the BE-stop positions except P09 and P12 which were actual TP hits).
    """
    results = []
    for p in positions:
        if p.exit_type == "BE_STOP":
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=-1.0, changed=True,
                change_reason="BE removed → full stop (-1.0R)",
            ))
        else:
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=p.corrected_r, changed=False,
                change_reason="unchanged (TP_HIT or FULL_STOP)",
            ))
    return results


def simulate_exp_d(
    positions:       list[PositionRecord],
    time_limit_min:  float = 60.0,
) -> list[ExperimentResult]:
    """
    EXP D: Time-based exit after time_limit_min with no sufficient progress.

    Rules:
    - Non-TP positions with duration_s > time_limit:
        Exit at entry (0R). Converts long-duration full stops to breakeven.
    - TP_HIT positions where TP1 was hit BEFORE the time limit:
        TP1 portion (20%) is captured at actual TP1 price.
        Runner is time-exited at entry (0R contribution) if the runner
        duration would exceed the time limit.
        Estimate: TP1 was hit at mfe_time_s; runner runs from there.
        If (mfe_time_s + runner_slack) > time_limit_s, runner exits at 0R.
        Simplification: assume runner_slack = mfe_time_s (conservative).
    - Positions with duration_s <= time_limit: unchanged.

    Key insight: long-duration full stops (P10: 174 min, P11: 83 min, P13: 102 min)
    suggest the position was trending against the entry for an extended period.
    A time limit forces the exit before the full stop is reached.
    """
    time_limit_s = time_limit_min * 60.0
    results = []

    for p in positions:
        if p.exit_type == "TP_HIT":
            # TP1 was hit. Was it hit before the time limit?
            # mfe_time_s ≈ time to TP1 (TP1 hit = MFE for these positions)
            if p.mfe_time_s > 0 and p.mfe_time_s < time_limit_s:
                # TP1 captured. Check if runner runs past time limit.
                runner_duration = p.duration_s - p.mfe_time_s
                if runner_duration > (time_limit_s - p.mfe_time_s):
                    # Runner time-exited at entry (0R contribution)
                    sim_r = _TP1_PCT * p.tp1_r  # only TP1 portion
                    results.append(ExperimentResult(
                        pos_id=p.pos_id, baseline_r=p.corrected_r,
                        simulated_r=round(sim_r, 3), changed=True,
                        change_reason=(f"TP1 hit at {p.mfe_time_s/60:.1f}min, "
                                       f"runner time-exited at {time_limit_min:.0f}min"),
                    ))
                else:
                    results.append(ExperimentResult(
                        pos_id=p.pos_id, baseline_r=p.corrected_r,
                        simulated_r=p.corrected_r, changed=False,
                        change_reason="TP1 + runner within time limit",
                    ))
            else:
                results.append(ExperimentResult(
                    pos_id=p.pos_id, baseline_r=p.corrected_r,
                    simulated_r=p.corrected_r, changed=False,
                    change_reason="TP_HIT within time limit",
                ))
        elif p.duration_s > time_limit_s:
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=0.0, changed=True,
                change_reason=(f"Time exit at {time_limit_min:.0f}min "
                               f"(held {p.duration_s/60:.1f}min as {p.exit_type})"),
            ))
        else:
            results.append(ExperimentResult(
                pos_id=p.pos_id, baseline_r=p.corrected_r,
                simulated_r=p.corrected_r, changed=False,
                change_reason=f"duration {p.duration_s/60:.1f}min ≤ {time_limit_min:.0f}min limit",
            ))
    return results


# ── Statistics ────────────────────────────────────────────────────────────────

def compute_stats(r_list: list[float], label: str) -> dict:
    n     = len(r_list)
    wins  = [r for r in r_list if r > 0]
    losses = [r for r in r_list if r <= 0]
    total_r = sum(r_list)
    avg_r   = total_r / n if n else 0.0
    avg_win  = sum(wins)  / len(wins)  if wins   else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    gross_profit = sum(wins)
    gross_loss   = abs(sum(losses))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")
    win_rate = len(wins) / n if n else 0.0

    # Max drawdown (peak-to-trough on equity curve starting at 0)
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in r_list:
        equity += r
        peak = max(peak, equity)
        dd = peak - equity
        max_dd = max(max_dd, dd)

    # MFE capture: percent of positions that ended at or above 0R
    non_losses = len([r for r in r_list if r >= 0])

    return {
        "label":          label,
        "n":              n,
        "win_rate":       win_rate,
        "total_r":        total_r,
        "expectancy":     avg_r,
        "avg_win":        avg_win,
        "avg_loss":       avg_loss,
        "profit_factor":  profit_factor,
        "max_dd":         max_dd,
        "gross_profit":   gross_profit,
        "gross_loss":     gross_loss,
        "non_loss_pct":   non_losses / n if n else 0.0,
    }


# ── Report ────────────────────────────────────────────────────────────────────

def _fmt(value: float, decimals: int = 3) -> str:
    if math.isinf(value):
        return "∞"
    return f"{value:+.{decimals}f}" if value != 0 else f"{value:.{decimals}f}"


def print_position_table(positions: list[PositionRecord]) -> None:
    print("\n═══════════════════════════════════════════════════════════════")
    print("RECONSTRUCTED POSITION DATA")
    print("═══════════════════════════════════════════════════════════════")
    hdr = (f"{'Pos':>4} {'Dir':>5} {'Strat':>6} {'Rgm':>3} "
           f"{'StpDst':>6} {'Act$':>6} "
           f"{'MFE_r':>6} {'MAE_r':>6} "
           f"{'Dur_m':>5} {'MFE_t':>5} "
           f"{'Corr_R':>7} {'ExitType':>10}")
    print(hdr)
    print("─" * len(hdr))
    for p in positions:
        mfe_str = f"{p.mfe_r:6.3f}" if p.mfe_available else " ?    "
        mae_str = f"{p.mae_r:6.3f}" if p.mfe_available else " ?    "
        print(
            f"{p.pos_id:>4} {p.direction:>5} "
            f"{p.strategy_id[:6]:>6} {p.regime:>3} "
            f"{p.stop_dist:6.1f} {p.actual_risk:6.2f} "
            f"{mfe_str} {mae_str} "
            f"{p.duration_s/60:5.1f} {p.mfe_time_s/60:5.1f} "
            f"{p.corrected_r:+7.3f} {p.exit_type:>10}"
        )


def print_scenario_detail(
    label: str,
    results: list[ExperimentResult],
    positions: list[PositionRecord],
) -> None:
    print(f"\n{'─'*65}")
    print(f"  {label} — Position-level changes")
    print(f"{'─'*65}")
    pos_map = {p.pos_id: p for p in positions}
    for res in results:
        if res.changed:
            delta = res.simulated_r - res.baseline_r
            print(f"  {res.pos_id}  {res.baseline_r:+.3f}R → {res.simulated_r:+.3f}R  "
                  f"({delta:+.3f}R)  {res.change_reason}")


def print_comparison_table(all_stats: list[dict]) -> None:
    print("\n" + "═" * 80)
    print("EXPERIMENT COMPARISON SUMMARY")
    print("═" * 80)
    col_w = 13
    metrics = [
        ("Win Rate", "win_rate", ":.1%"),
        ("Total R", "total_r", ":+.3f"),
        ("Expectancy", "expectancy", ":+.3f"),
        ("Avg Winner", "avg_win", ":+.3f"),
        ("Avg Loser", "avg_loss", ":+.3f"),
        ("Profit Fac.", "profit_factor", ":.3f"),
        ("Max DD (R)", "max_dd", ":.3f"),
    ]
    # Header
    header = f"{'Metric':<14}" + "".join(f"{s['label']:>{col_w}}" for s in all_stats)
    print(header)
    print("─" * len(header))
    for name, key, fmt in metrics:
        row = f"{name:<14}"
        for s in all_stats:
            val = s[key]
            formatted = format(val, fmt.lstrip(":")) if not math.isinf(val) else "∞"
            row += f"{formatted:>{col_w}}"
        print(row)
    # Delta rows vs baseline
    print("─" * len(header))
    print("Δ vs Baseline")
    for key, name in [("total_r", "ΔTotal R"), ("expectancy", "ΔExpectancy")]:
        row = f"{name:<14}"
        for i, s in enumerate(all_stats):
            if i == 0:
                row += f"{'—':>{col_w}}"
            else:
                delta = s[key] - all_stats[0][key]
                row += f"{delta:>+{col_w}.3f}"
        print(row)


def print_findings_summary(
    baseline_stats: dict,
    all_stats:      list[dict],
    positions:      list[PositionRecord],
) -> None:
    print("\n" + "═" * 80)
    print("DIAGNOSTIC FINDINGS")
    print("═" * 80)

    # BE value analysis
    be_positions = [p for p in positions if p.exit_type == "BE_STOP"]
    be_r_sum     = sum(p.corrected_r for p in be_positions)
    full_r_sum   = sum(p.corrected_r for p in positions if p.exit_type == "FULL_STOP")
    tp_r_sum     = sum(p.corrected_r for p in positions if p.exit_type == "TP_HIT")

    n_be   = len(be_positions)
    n_fs   = sum(1 for p in positions if p.exit_type == "FULL_STOP")
    n_tp   = sum(1 for p in positions if p.exit_type == "TP_HIT")

    print(f"\n1. R CONTRIBUTION BY EXIT TYPE")
    print(f"   BE stops     ({n_be:2d} pos): {be_r_sum:+.3f}R  avg {be_r_sum/n_be:+.3f}R")
    print(f"   Full stops   ({n_fs:2d} pos): {full_r_sum:+.3f}R  avg {full_r_sum/n_fs:+.3f}R")
    print(f"   TP hits      ({n_tp:2d} pos): {tp_r_sum:+.3f}R  avg {tp_r_sum/n_tp:+.3f}R")
    print(f"   TOTAL                {baseline_stats['total_r']:+.3f}R")

    # BE stops are keeping expectancy from being worse
    be_counterfactual = full_r_sum + tp_r_sum + n_be * (-1.0)
    print(f"\n   Without BE mechanism (all BE→full stop): {be_counterfactual:+.3f}R "
          f"(Exp C result)")

    # MFE distribution for non-TP positions
    mfe_known = [p.mfe_r for p in positions
                 if p.exit_type != "TP_HIT" and p.mfe_available and p.mfe_r > 0]
    if mfe_known:
        avg_mfe = sum(mfe_known) / len(mfe_known)
        print(f"\n2. MFE ANALYSIS (non-TP, N={len(mfe_known)})")
        print(f"   Avg MFE (corrected R): {avg_mfe:.3f}R  "
              f"(baseline TP1 target: {_TP1_ATR_MULT:.1f}R)")
        print(f"   Gap to TP1: {_TP1_ATR_MULT - avg_mfe:.3f}R — avg trade reaches "
              f"{avg_mfe/_TP1_ATR_MULT:.1%} of the way to TP1")
        mfe_pct_reach_1r = sum(1 for m in mfe_known if m >= 1.0) / len(mfe_known)
        mfe_pct_reach_075r = sum(1 for m in mfe_known if m >= 0.75) / len(mfe_known)
        print(f"   Reach ≥1.0R (Exp A threshold): {mfe_pct_reach_1r:.1%} of positions")
        print(f"   Reach ≥0.75R (Exp B threshold): {mfe_pct_reach_075r:.1%} of positions")

    # Long-duration stops
    long_stops = [p for p in positions
                  if p.exit_type == "FULL_STOP" and p.duration_s > 3600]
    if long_stops:
        print(f"\n3. LONG-DURATION FULL STOPS (>60 min)")
        for p in long_stops:
            print(f"   {p.pos_id}: {p.duration_s/60:.0f} min, "
                  f"MFE={p.mfe_r:.3f}R → full stop -1.0R")
        ls_contribution = sum(p.corrected_r for p in long_stops)
        print(f"   Combined R drag: {ls_contribution:.3f}R "
              f"({len(long_stops)} positions × avg "
              f"{ls_contribution/len(long_stops):.3f}R)")
        print(f"   Time-exit (60min) converts {len(long_stops)} positions to 0R: "
              f"+{abs(ls_contribution):.3f}R improvement")

    # Best experiment
    best = max(all_stats[1:], key=lambda s: s["total_r"])
    print(f"\n4. BEST EXPERIMENT: {best['label']}")
    delta = best["total_r"] - baseline_stats["total_r"]
    print(f"   {baseline_stats['total_r']:+.3f}R → {best['total_r']:+.3f}R "
          f"(+{delta:.3f}R improvement, {delta/abs(baseline_stats['total_r']):.1%} of drag)")

    # Still-negative conclusion
    if best["total_r"] < 0:
        print(f"\n   ⚠  Even the best experiment ({best['label']}) has NEGATIVE total R.")
        print(f"      This indicates the entries themselves lack sufficient edge to overcome")
        print(f"      transaction costs and adverse selection — not just an exit problem.")
    else:
        print(f"\n   ✓  {best['label']} achieves positive total R. "
              f"Exit architecture may be a primary drag.")


def print_edge_verdict(all_stats: list[dict]) -> None:
    print("\n" + "═" * 80)
    print("VERDICT: IS THIS AN ENTRY PROBLEM OR AN EXIT PROBLEM?")
    print("═" * 80)
    baseline = all_stats[0]
    best_exp = max(all_stats[1:], key=lambda s: s["total_r"])
    delta    = best_exp["total_r"] - baseline["total_r"]
    pct_drag = delta / abs(baseline["total_r"]) * 100

    texts = [
        f"Baseline total R:  {baseline['total_r']:+.3f}R over {baseline['n']} positions",
        f"Best experiment:   {best_exp['label']} → {best_exp['total_r']:+.3f}R",
        f"Exit improvement:  +{delta:.3f}R ({pct_drag:.1f}% of baseline drag recovered)",
        "",
        "INTERPRETATION:",
    ]
    if best_exp["total_r"] < -1.0:
        texts += [
            "Exit architecture accounts for <50% of the performance deficit.",
            "Even perfect exit management (best simulated scenario) leaves",
            "substantial negative expectancy. The entries lack sufficient edge.",
            "",
            "PRIMARY CAUSE: Entry quality (entries are not predictive enough",
            "of directional moves that sustain to any reasonable TP target).",
            "SECONDARY CAUSE: TP targets too far for current market regime.",
            "",
            "RECOMMENDATION: Accumulate 50-100 more trades before any changes.",
            "The signal score must discriminate better OR the market regime must",
            "provide more directional momentum for these entries to be viable.",
        ]
    elif best_exp["total_r"] < 0:
        texts += [
            "Exit architecture accounts for a significant fraction of the deficit,",
            "but entries are still not breakeven under optimal exits.",
            "",
            "MIXED CAUSE: Both entry quality and exit structure contribute.",
            "Closer TP targets (Exp B) or time-based exits (Exp D) reduce but",
            "do not eliminate the negative expectancy.",
            "",
            "RECOMMENDATION: Test Exp D (time exit) in paper trading for 50+",
            "trades to see if the improvement persists. Do NOT change entries yet.",
        ]
    else:
        texts += [
            "EXIT ARCHITECTURE is the primary cause of negative expectancy.",
            "Under the best alternative exit rules, the strategy is profitable.",
            "",
            "RECOMMENDATION: Carefully implement the winning experiment's",
            "exit logic in production (paper first). Monitor for 30+ live trades.",
        ]

    for line in texts:
        print(f"  {line}" if line else "")


def print_fee_comparison(
    baseline_stats: dict,
    exp_b_stats: dict,
    exp_b_result: list[ExperimentResult],
) -> None:
    print("\n" + "═" * 80)
    print("FEE-AWARE RE-VALIDATION: BASELINE vs EXP B (TP1 @ 0.75×ATR)")
    print("═" * 80)
    print(f"  Baseline (fee-adjusted):  total_r={baseline_stats['total_r']:+.3f}R  "
          f"win_rate={baseline_stats['win_rate']:.1%}")
    print(f"  Exp B    (fee-adjusted):  total_r={exp_b_stats['total_r']:+.3f}R  "
          f"win_rate={exp_b_stats['win_rate']:.1%}")
    delta = exp_b_stats["total_r"] - baseline_stats["total_r"]
    n_changed = sum(1 for r in exp_b_result if r.changed)
    n_total = len(exp_b_result)
    print(f"  Delta: {delta:+.3f}R  (driven by {n_changed}/{n_total} positions "
          f"that changed outcome — the rest are identical to baseline)")
    if delta <= 0:
        print("  VERDICT: improvement does NOT hold after fees — do not deploy.")
        return
    # A positive delta is not automatically "significant" at N=35. Flag it
    # explicitly when the effect is concentrated in a small fraction of
    # positions and is the same order of magnitude as a single full-stop
    # loss (-1.0R) — do not round this up to a confident "works."
    if n_changed <= 5 and delta < 2.0:
        print(f"  VERDICT: improvement HOLDS after fees, but is THIN — "
              f"{delta:+.3f}R from only {n_changed} positions is within the "
              f"range ordinary sample noise could produce at N={n_total}. "
              f"Treat as a real, mechanically-explained improvement (tighter "
              f"TP1 banks partial profit on more trades before reversal), "
              f"not as proof the change is robust. Re-check once more trades "
              f"accumulate under the new multiplier.")
    else:
        print("  VERDICT: TP1-at-0.75x-ATR improvement HOLDS after fees.")


# ── Main ──────────────────────────────────────────────────────────────────────

def run_simulation(
    trades_path:     str | Path = "logs/trades.jsonl",
    time_limit_min:  float      = 60.0,
    verbose:         bool       = True,
) -> dict:
    """Run all experiments and return results dict."""
    positions = load_positions(trades_path)

    if verbose:
        print_position_table(positions)

    # Run experiments
    baseline_r   = simulate_baseline(positions)
    exp_a_result = simulate_exp_a(positions, new_tp1_atr_mult=1.0)
    exp_b_result = simulate_exp_a(positions, new_tp1_atr_mult=0.75)  # reuses same logic
    exp_c_result = simulate_exp_c(positions)
    exp_d_result = simulate_exp_d(positions, time_limit_min=time_limit_min)

    # Collect R lists
    exp_a_r = [r.simulated_r for r in exp_a_result]
    exp_b_r = [r.simulated_r for r in exp_b_result]
    exp_c_r = [r.simulated_r for r in exp_c_result]
    exp_d_r = [r.simulated_r for r in exp_d_result]

    # Fee-adjusted baseline vs Exp B — see docstring note in
    # test_exp_b_improvement_over_baseline_is_unchanged_by_fees for why the
    # SAME per-position fee_r is subtracted from both sides.
    baseline_r_fee_adj = [p.corrected_r - p.fee_r for p in positions]
    exp_b_r_fee_adj = [r.simulated_r - p.fee_r for r, p in zip(exp_b_result, positions)]

    # Statistics
    all_stats = [
        compute_stats(baseline_r, "BASELINE"),
        compute_stats(exp_a_r,    "EXP A (TP1@1.0×)"),
        compute_stats(exp_b_r,    "EXP B (TP1@0.75×)"),
        compute_stats(exp_c_r,    "EXP C (No BE)"),
        compute_stats(exp_d_r,    f"EXP D ({time_limit_min:.0f}min)"),
    ]

    if verbose:
        # Per-scenario detail
        scenarios = [
            ("EXP A — TP1 at 1.0×ATR", exp_a_result),
            ("EXP B — TP1 at 0.75×ATR", exp_b_result),
            ("EXP C — No BE movement", exp_c_result),
            (f"EXP D — {time_limit_min:.0f}-min time exit", exp_d_result),
        ]
        for label, res in scenarios:
            print_scenario_detail(label, res, positions)

        print_comparison_table(all_stats)
        print_findings_summary(all_stats[0], all_stats, positions)
        print_edge_verdict(all_stats)
        print_fee_comparison(
            compute_stats(baseline_r_fee_adj, "BASELINE (fee-adj)"),
            compute_stats(exp_b_r_fee_adj, "EXP B (fee-adj)"),
            exp_b_result,
        )

        print("\n" + "═" * 80)
        print("CAVEATS")
        print("═" * 80)
        n_pos = len(positions)
        ci_pct = (0.5 * (1 - 0.5) / n_pos) ** 0.5 * 1.96 * 100 if n_pos > 0 else 0.0
        caveat_text = f"""
  N={n_pos} positions — all findings are directional indicators only.
  95% CI on win rate: ±{ci_pct:.0f} percentage points (normal approximation).
  Simulations use MFE/MAE summary data, not tick-by-tick price paths.
  Runner outcomes are approximated (conservative assumption: runner to BE level).
  Fee-adjusted figures use the SAME per-position fee for baseline and Exp B
  (see print_fee_comparison) — this is a simplifying assumption, not a
  scenario-specific fee recomputation.
  Target sample for reliable conclusions: >= 100 positions.
        """.strip()
        for line in caveat_text.split("\n"):
            print(line)

    return {
        "positions": positions,
        "baseline":  {"r": baseline_r, "stats": all_stats[0]},
        "exp_a":     {"r": exp_a_r,    "stats": all_stats[1], "results": exp_a_result},
        "exp_b":     {"r": exp_b_r,    "stats": all_stats[2], "results": exp_b_result},
        "exp_c":     {"r": exp_c_r,    "stats": all_stats[3], "results": exp_c_result},
        "exp_d":     {"r": exp_d_r,    "stats": all_stats[4], "results": exp_d_result},
        "baseline_fee_adj": {"r": baseline_r_fee_adj, "stats": compute_stats(baseline_r_fee_adj, "BASELINE (fee-adj)")},
        "exp_b_fee_adj":    {"r": exp_b_r_fee_adj,    "stats": compute_stats(exp_b_r_fee_adj, "EXP B (fee-adj)")},
    }


if __name__ == "__main__":
    import os
    import sys

    # Support running from project root or from research/
    for candidate in ["logs/trades.jsonl", "../logs/trades.jsonl"]:
        if os.path.exists(candidate):
            trades_path = candidate
            break
    else:
        print("ERROR: cannot find logs/trades.jsonl", file=sys.stderr)
        sys.exit(1)

    run_simulation(trades_path=trades_path)

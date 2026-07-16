"""analytics/shadow_pyramiding.py

Shadow Pyramiding Research Module — PMMS-1 Paper Trial Analytics.

Reads completed paper trade data and simulates three shadow pyramiding
models to determine whether adding to winning positions would have
improved expectancy.  Research-only; never imported by production code.

Run:   python3 analytics/shadow_pyramiding.py
Output:
  logs/shadow_pyramiding.csv           — one row per trade, all models
  reports/shadow_pyramiding_report.txt — statistical summary

Models:
  A  Add 25% at +1R, shared stop
  B  Add 25% at +2R, shared stop
  C  Add 25% at first ATR trail ratchet after TP1, shared stop

NON-NEGOTIABLE: this module does not modify, import, or influence
any production trading code.  It is strictly observational.
"""
from __future__ import annotations

import csv
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

# ── Constants ──────────────────────────────────────────────────────────────────
_CV            = 0.01   # 1 contract = 0.01 BTC (nano BIT futures)
_TP1_ATR_MULT  = 1.5    # default TP1 multiplier used by PMMS-1
_ADD_PCT       = 0.25   # shadow add = 25 % of initial contracts (all models)
_BAR_S         = 60.0   # approximate bar width in seconds (basis_update cadence)

_LOG_DIR         = Path("logs")
_TRADES_PATH     = _LOG_DIR / "trades.jsonl"
_STRUCTURED_PATH = _LOG_DIR / "structured.jsonl"
_OUT_CSV         = _LOG_DIR / "shadow_pyramiding.csv"
_OUT_REPORT      = Path("reports") / "shadow_pyramiding_report.txt"

_MODELS = ("A", "B", "C")
_MODEL_DESC = {
    "A": "Add 25% at +1R (shared stop)",
    "B": "Add 25% at +2R (shared stop)",
    "C": "Add 25% at first ATR trail ratchet after TP1 (shared stop)",
}


# ── Dataclasses ─────────────────────────────────────────────────────────────────

@dataclass
class TradeRecord:
    """Reconstructed geometry and outcome for one completed trade."""
    trade_id: str
    date: str
    symbol: str = "BIT"
    direction: str = ""
    entry: float = 0.0
    exit_price: float = 0.0
    contracts: int = 0
    stop: float = 0.0
    tp1: float = 0.0
    stop_dist: float = 0.0
    risk_dollars: float = 0.0
    exit_reason: str = ""
    duration_s: float = 0.0
    base_r: float = 0.0      # corrected R: pnl / (contracts × stop_dist × CV)
    base_pnl: float = 0.0
    mfe_r: float = 0.0       # corrected: mfe_per / stop_dist
    mae_r: float = 0.0       # corrected: mae_per / stop_dist
    strategy_id: str = ""
    regime: str = ""
    entry_ts: float = 0.0
    exit_ts: float = 0.0
    geometry_available: bool = False
    price_path: list = field(default_factory=list, repr=False)  # [(ts, price)]


@dataclass
class TradeAnalysis:
    """Price-path derived analytics for one completed trade."""
    trade_id: str
    # +1R
    reached_1r: bool = False
    ts_1r_offset_s: Optional[float] = None
    price_at_1r: Optional[float] = None
    # +2R
    reached_2r: bool = False
    ts_2r_offset_s: Optional[float] = None
    price_at_2r: Optional[float] = None
    # ATR trail ratchet
    ratchet_count: int = 0
    ts_first_ratchet_offset_s: Optional[float] = None
    first_ratchet_price: Optional[float] = None
    # Summary
    max_r_achieved: float = 0.0
    time_above_1r_s: float = 0.0
    time_above_2r_s: float = 0.0
    add_possible: bool = False
    # Observation tags
    continued_immediately: bool = False   # stayed ≥ +1R for 3 bars after trigger
    revisited_entry_first: bool = False   # dipped to entry before reaching +1R
    formed_higher_low: bool = False       # pulled back above entry after +1R
    exploded_vertically: bool = False     # hit +2R within 5 bars of +1R


@dataclass
class ModelResult:
    """Shadow simulation result for one trade under one model."""
    trade_id: str
    model: str
    trigger_fired: bool = False
    trigger_price: Optional[float] = None
    trigger_ts_offset_s: Optional[float] = None
    add_contracts: int = 0
    add_entry: Optional[float] = None
    add_risk: float = 0.0       # additional capital at risk
    add_pnl: float = 0.0
    add_r: float = 0.0          # add_pnl / add_risk
    base_r: float = 0.0
    combined_r: float = 0.0     # (base_pnl + add_pnl) / base_risk
    combined_pnl: float = 0.0
    additional_capital: float = 0.0
    max_position_size: int = 0
    incremental_r: float = 0.0  # combined_r - base_r  (PRIMARY METRIC)
    incremental_pnl: float = 0.0
    return_on_add_capital: float = 0.0  # add_pnl / add_risk


# ── Price-path cache ────────────────────────────────────────────────────────────

_daily_cache: dict[str, list[tuple[float, float]]] = {}


def _load_daily_bars(date_str: str) -> list[tuple[float, float]]:
    """Load basis_update events from one daily log. Cached by date string."""
    if date_str in _daily_cache:
        return _daily_cache[date_str]
    path = _LOG_DIR / f"deribit_bot_{date_str}.jsonl"
    bars: list[tuple[float, float]] = []
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    if r.get("event") == "basis_update":
                        bars.append((r["ts"], r["futures"]))
                except (json.JSONDecodeError, KeyError):
                    pass
    _daily_cache[date_str] = bars
    return bars


def _get_price_path(entry_ts: float, exit_ts: float) -> list[tuple[float, float]]:
    """Return sorted (ts, price) bars within [entry_ts, exit_ts] from daily logs."""
    result: list[tuple[float, float]] = []
    d = datetime.fromtimestamp(entry_ts, tz=timezone.utc).date()
    end_d = datetime.fromtimestamp(exit_ts, tz=timezone.utc).date()
    while d <= end_d:
        for ts, price in _load_daily_bars(d.strftime("%Y%m%d")):
            if entry_ts <= ts <= exit_ts:
                result.append((ts, price))
        d += timedelta(days=1)
    return sorted(result, key=lambda x: x[0])


# ── Trade loading ───────────────────────────────────────────────────────────────

def _load_openings() -> dict[tuple[str, float], dict]:
    """Build (direction, round_entry) → position_opened event lookup."""
    lookup: dict[tuple[str, float], dict] = {}
    if not _STRUCTURED_PATH.exists():
        return lookup
    with open(_STRUCTURED_PATH, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
                if r.get("event") == "position_opened":
                    key = (r["direction"], round(r["entry"]))
                    lookup[key] = r
            except (json.JSONDecodeError, KeyError):
                pass
    return lookup


def _estimate_stop_dist(t: dict) -> Optional[float]:
    """Estimate stop_dist for trades lacking structured.jsonl geometry."""
    # Full-stop: |pnl| = contracts × stop_dist × CV
    reason = t.get("exit_reason", "").lower()
    if reason in ("stop", "full_stop", "stop loss"):
        pnl = abs(t.get("pnl", 0.0))
        contracts = t.get("contracts", 0)
        if contracts > 0 and pnl > 0:
            return pnl / (contracts * _CV)
    # MFE + distance_to_tp1 reconstruction (same method as exit_simulator.py)
    if "mfe_r" in t and "distance_to_tp1" in t:
        mfe_r_old = t["mfe_r"]
        risk = t.get("risk_dollars", 103.0)
        contracts = t.get("contracts", 0)
        if contracts > 0 and mfe_r_old > 0:
            mfe_per = mfe_r_old * risk / (contracts * _CV)
            return (mfe_per + t["distance_to_tp1"]) / _TP1_ATR_MULT
    return None


def load_trades() -> list[TradeRecord]:
    """Build TradeRecord list by joining trades.jsonl with structured.jsonl."""
    openings = _load_openings()

    with open(_TRADES_PATH, encoding="utf-8") as fh:
        raw = [json.loads(line) for line in fh if line.strip()]

    records: list[TradeRecord] = []
    for idx, t in enumerate(raw):
        trade_id  = f"T{idx + 1:02d}"
        direction = t.get("direction", "")
        entry     = t.get("entry", 0.0)
        exit_ts   = t.get("ts", 0.0)
        duration_s = t.get("duration_s", 0.0)
        entry_ts  = exit_ts - duration_s

        date_str = (
            datetime.fromtimestamp(entry_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            if entry_ts > 0 else "unknown"
        )

        # Match with structured.jsonl for exact stop/TP geometry
        opening = openings.get((direction, round(entry)))
        stop_dist: float = 0.0
        stop: float = 0.0
        tp1: float = 0.0
        geometry_available = False

        if opening:
            stop = opening["stop"]
            tp1  = opening["tp1"]
            stop_dist = abs(entry - stop)
            geometry_available = True
        else:
            est = _estimate_stop_dist(t)
            if est:
                stop_dist = est
                # Reconstruct approximate stop and TP1 from direction
                sign = 1 if direction == "long" else -1
                stop = entry - sign * stop_dist
                tp1  = entry + sign * _TP1_ATR_MULT * stop_dist
                geometry_available = True

        # Corrected R: use pnl / actual_contracted_risk
        base_pnl = t.get("pnl", 0.0)
        contracts = t.get("contracts", 0)
        actual_risk = contracts * stop_dist * _CV if (contracts > 0 and stop_dist > 0) else 0.0
        base_r = base_pnl / actual_risk if actual_risk > 0 else t.get("r_multiple", 0.0)

        # Corrected MFE/MAE (convert from old units if field present)
        mfe_r = 0.0
        mae_r = 0.0
        if stop_dist > 0 and "mfe_r" in t and contracts > 0:
            risk_d = t.get("risk_dollars", 103.0)
            mfe_per = t["mfe_r"] * risk_d / (contracts * _CV)
            mfe_r = mfe_per / stop_dist
            if "mae_r" in t:
                mae_per = abs(t["mae_r"]) * risk_d / (contracts * _CV)
                mae_r = mae_per / stop_dist

        # Load price path from daily logs
        price_path: list[tuple[float, float]] = []
        if entry_ts > 0 and exit_ts > 0:
            price_path = _get_price_path(entry_ts, exit_ts)

        records.append(TradeRecord(
            trade_id=trade_id,
            date=date_str,
            direction=direction,
            entry=entry,
            exit_price=t.get("exit", 0.0),
            contracts=contracts,
            stop=stop,
            tp1=tp1,
            stop_dist=stop_dist,
            risk_dollars=actual_risk if actual_risk > 0 else t.get("risk_dollars", 0.0),
            exit_reason=t.get("exit_reason", ""),
            duration_s=duration_s,
            base_r=base_r,
            base_pnl=base_pnl,
            mfe_r=mfe_r,
            mae_r=mae_r,
            strategy_id=t.get("strategy_id", ""),
            regime=t.get("regime", ""),
            entry_ts=entry_ts,
            exit_ts=exit_ts,
            geometry_available=geometry_available,
            price_path=price_path,
        ))

    return records


# ── Price-path analysis ─────────────────────────────────────────────────────────

def analyze_trade(t: TradeRecord) -> TradeAnalysis:
    """Derive +1R/+2R timestamps, ratchet count, and observation tags from price path."""
    a = TradeAnalysis(trade_id=t.trade_id)

    if not t.geometry_available or t.stop_dist <= 0 or not t.price_path:
        return a

    sign = 1 if t.direction == "long" else -1
    entry_ts = t.entry_ts

    def _excursion(price: float) -> float:
        return sign * (price - t.entry) / t.stop_dist

    # Max R from price path
    excursions = [_excursion(p) for _, p in t.price_path]
    a.max_r_achieved = max(excursions) if excursions else 0.0

    # +1R detection (first bar where excursion ≥ 1.0)
    idx_1r: Optional[int] = None
    for i, (ts, price) in enumerate(t.price_path):
        if _excursion(price) >= 1.0:
            a.reached_1r = True
            a.ts_1r_offset_s = ts - entry_ts
            a.price_at_1r = price
            idx_1r = i
            break

    # +2R detection
    for ts, price in t.price_path:
        if _excursion(price) >= 2.0:
            a.reached_2r = True
            a.ts_2r_offset_s = ts - entry_ts
            a.price_at_2r = price
            break

    # Time above +1R and +2R (~_BAR_S per qualifying bar)
    a.time_above_1r_s = sum(_BAR_S for _, p in t.price_path if _excursion(p) >= 1.0)
    a.time_above_2r_s = sum(_BAR_S for _, p in t.price_path if _excursion(p) >= 2.0)

    # ATR trail ratchet detection: count new price extremes after TP1 is hit
    tp1_excursion = _TP1_ATR_MULT  # TP1 is at 1.5 × stop_dist from entry
    tp1_hit_idx: Optional[int] = None
    for i, (ts, price) in enumerate(t.price_path):
        if _excursion(price) >= tp1_excursion:
            tp1_hit_idx = i
            break

    if tp1_hit_idx is not None:
        post_tp1 = t.price_path[tp1_hit_idx:]
        peak = post_tp1[0][1]
        ratchets = 0
        first_done = False

        for j, (ts, price) in enumerate(post_tp1):
            new_extreme = (
                (t.direction == "long"  and price > peak) or
                (t.direction == "short" and price < peak)
            )
            if new_extreme:
                ratchets += 1
                peak = price
                if not first_done and j > 0:
                    a.ts_first_ratchet_offset_s = ts - entry_ts
                    a.first_ratchet_price = price
                    first_done = True

        a.ratchet_count = ratchets
        # If TP1 was hit but no further ratchet, the TP1 bar itself is the trigger
        if a.ts_first_ratchet_offset_s is None:
            a.ts_first_ratchet_offset_s = post_tp1[0][0] - entry_ts
            a.first_ratchet_price = post_tp1[0][1]

    # add_possible: minimum condition is +1R was reached
    a.add_possible = a.reached_1r

    # ── Observation tags ────────────────────────────────────────────────────
    if idx_1r is not None:
        pre_1r  = t.price_path[:idx_1r]
        post_1r = t.price_path[idx_1r:]

        # continued_immediately: next 3 bars all remain ≥ +1R
        next_bars = [p for _, p in post_1r[1:4]]
        a.continued_immediately = bool(next_bars) and all(
            _excursion(p) >= 1.0 for p in next_bars
        )

        # revisited_entry_first: price returned to entry side before +1R
        a.revisited_entry_first = any(_excursion(p) <= 0.0 for _, p in pre_1r)

        # formed_higher_low: after +1R, pullback stayed above entry (not below 0R)
        pullback_window = [p for _, p in post_1r[1:11]]
        if pullback_window:
            worst = min(_excursion(p) for p in pullback_window)
            a.formed_higher_low = 0.0 < worst < 1.0

        # exploded_vertically: +2R reached within 5 bars of +1R trigger
        burst_window = [p for _, p in post_1r[:6]]
        a.exploded_vertically = any(_excursion(p) >= 2.0 for p in burst_window)

    return a


# ── Model simulation ────────────────────────────────────────────────────────────

def simulate_model(t: TradeRecord, a: TradeAnalysis, model: str) -> ModelResult:
    """Simulate shadow add under one model.  Add exits at same price as base.

    Add entry uses the theoretical trigger LEVEL (not the bar price) because
    60-second bar resolution means price often overshoots the trigger level
    before the first captured bar.  A real limit order would fill at the level.
    """
    r = ModelResult(trade_id=t.trade_id, model=model, base_r=t.base_r)

    if not t.geometry_available or t.stop_dist <= 0:
        return r

    sign = 1 if t.direction == "long" else -1

    # Resolve trigger: did the condition fire, and when?
    trigger_offset: Optional[float] = None

    if model == "A" and a.reached_1r:
        trigger_offset = a.ts_1r_offset_s
    elif model == "B" and a.reached_2r:
        trigger_offset = a.ts_2r_offset_s
    elif model == "C" and a.ts_first_ratchet_offset_s is not None:
        trigger_offset = a.ts_first_ratchet_offset_s

    if trigger_offset is None:
        return r

    r.trigger_fired       = True
    r.trigger_ts_offset_s = trigger_offset

    # Add entry at THEORETICAL trigger level (limit-order precision).
    # Bar prices at ~60s resolution can overshoot by many R; using the level
    # produces an accurate simulation of a resting limit order at the trigger.
    if model == "A":
        add_entry     = t.entry + sign * t.stop_dist          # +1R level
        add_stop_dist = 2.0 * t.stop_dist                     # shared stop: 2R from add entry
    elif model == "B":
        add_entry     = t.entry + sign * 2.0 * t.stop_dist    # +2R level
        add_stop_dist = 3.0 * t.stop_dist
    else:  # C
        add_entry     = t.entry + sign * _TP1_ATR_MULT * t.stop_dist  # TP1 level
        add_stop_dist = (_TP1_ATR_MULT + 1.0) * t.stop_dist

    r.trigger_price = add_entry
    r.add_entry     = add_entry

    # Add sizing
    add_contracts       = max(1, math.floor(t.contracts * _ADD_PCT))
    r.add_contracts     = add_contracts
    r.max_position_size = t.contracts + add_contracts

    add_risk             = add_contracts * add_stop_dist * _CV
    r.add_risk           = add_risk
    r.additional_capital = add_risk

    # Add P&L: add exits at the same price as the base position
    add_pnl = add_contracts * sign * (t.exit_price - add_entry) * _CV
    r.add_pnl = add_pnl
    r.add_r   = add_pnl / add_risk if add_risk > 0 else 0.0

    # Combined R expressed in units of BASE risk (primary comparator)
    r.combined_pnl = t.base_pnl + add_pnl
    r.combined_r   = r.combined_pnl / t.risk_dollars if t.risk_dollars > 0 else 0.0

    # Incremental metrics
    r.incremental_pnl       = add_pnl
    r.incremental_r         = r.combined_r - t.base_r
    r.return_on_add_capital = r.add_r

    return r


# ── Statistics ──────────────────────────────────────────────────────────────────

def _model_stats(results: list[ModelResult], n_total: int) -> dict:
    fired    = [r for r in results if r.trigger_fired]
    n_fired  = len(fired)
    if n_fired == 0:
        return {"n_total": n_total, "n_triggered": 0, "trigger_rate": 0.0}

    incr_rs  = [r.incremental_r         for r in fired]
    add_rs   = [r.add_r                 for r in fired]
    combined = [r.combined_r            for r in fired]
    base_rs  = [r.base_r                for r in fired]
    add_caps = [r.additional_capital    for r in fired]
    add_pnls = [r.add_pnl               for r in fired]

    wins  = [r for r in fired if r.add_pnl > 0]
    losses= [r for r in fired if r.add_pnl <= 0]

    def _mean(lst: list[float]) -> float:
        return sum(lst) / len(lst) if lst else 0.0

    return {
        "n_total":             n_total,
        "n_triggered":         n_fired,
        "trigger_rate":        round(n_fired / n_total, 3),
        "avg_base_r":          round(_mean(base_rs), 3),
        "avg_combined_r":      round(_mean(combined), 3),
        "avg_incremental_r":   round(_mean(incr_rs), 3),   # PRIMARY
        "total_incremental_r": round(sum(incr_rs), 3),
        "add_win_rate":        round(len(wins) / n_fired, 3),
        "avg_add_win_r":       round(_mean([r.add_r for r in wins]), 3),
        "avg_add_loss_r":      round(_mean([r.add_r for r in losses]), 3),
        "avg_return_on_add":   round(_mean(add_rs), 3),
        "avg_additional_capital": round(_mean(add_caps), 2),
        "total_incremental_pnl": round(sum(add_pnls), 2),
        "worst_add_r":         round(min(add_rs), 3),
        "best_add_r":          round(max(add_rs), 3),
    }


def _observation_stats(analyses: list[TradeAnalysis]) -> dict:
    n1r = sum(1 for a in analyses if a.reached_1r)
    if n1r == 0:
        return {}
    return {
        "n_reached_1r":          n1r,
        "n_reached_2r":          sum(1 for a in analyses if a.reached_2r),
        "continued_immediately": sum(1 for a in analyses if a.continued_immediately),
        "revisited_entry_first": sum(1 for a in analyses if a.revisited_entry_first),
        "formed_higher_low":     sum(1 for a in analyses if a.formed_higher_low),
        "exploded_vertically":   sum(1 for a in analyses if a.exploded_vertically),
        "avg_time_above_1r_min": round(
            sum(a.time_above_1r_s for a in analyses if a.reached_1r) / n1r / 60, 1
        ),
    }


# ── Output ──────────────────────────────────────────────────────────────────────

_CSV_FIELDS = [
    "trade_id", "date", "symbol", "direction", "entry", "exit_price",
    "contracts", "stop_dist", "base_r", "base_pnl", "mfe_r", "mae_r",
    "exit_reason", "duration_min", "strategy_id", "regime",
    "price_bars_available",
    # +1R
    "reached_1r", "ts_1r_offset_s", "price_at_1r",
    # +2R
    "reached_2r", "ts_2r_offset_s", "price_at_2r",
    # ratchet
    "ratchet_count", "ts_first_ratchet_offset_s", "first_ratchet_price",
    # summary
    "max_r_achieved", "time_above_1r_min", "time_above_2r_min",
    "add_possible",
    # observation tags
    "continued_immediately", "revisited_entry_first",
    "formed_higher_low", "exploded_vertically",
    # Model A
    "a_trigger_fired", "a_trigger_price", "a_trigger_offset_s",
    "a_add_contracts", "a_add_entry", "a_add_risk",
    "a_add_pnl", "a_add_r", "a_combined_r", "a_combined_pnl",
    "a_incremental_r", "a_incremental_pnl", "a_return_on_add",
    # Model B
    "b_trigger_fired", "b_trigger_price", "b_trigger_offset_s",
    "b_add_contracts", "b_add_entry", "b_add_risk",
    "b_add_pnl", "b_add_r", "b_combined_r", "b_combined_pnl",
    "b_incremental_r", "b_incremental_pnl", "b_return_on_add",
    # Model C
    "c_trigger_fired", "c_trigger_price", "c_trigger_offset_s",
    "c_add_contracts", "c_add_entry", "c_add_risk",
    "c_add_pnl", "c_add_r", "c_combined_r", "c_combined_pnl",
    "c_incremental_r", "c_incremental_pnl", "c_return_on_add",
]


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def write_csv(
    trades: list[TradeRecord],
    analyses: list[TradeAnalysis],
    model_results: dict[str, list[ModelResult]],
) -> None:
    _OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    a_map = {a.trade_id: a for a in analyses}
    mr_map: dict[str, dict[str, ModelResult]] = {
        m: {r.trade_id: r for r in model_results[m]} for m in _MODELS
    }

    with open(_OUT_CSV, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_CSV_FIELDS)
        writer.writeheader()

        for t in trades:
            a  = a_map[t.trade_id]
            ma = mr_map["A"][t.trade_id]
            mb = mr_map["B"][t.trade_id]
            mc = mr_map["C"][t.trade_id]

            row: dict = {
                "trade_id": t.trade_id,
                "date": t.date,
                "symbol": t.symbol,
                "direction": t.direction,
                "entry": _fmt(t.entry),
                "exit_price": _fmt(t.exit_price),
                "contracts": t.contracts,
                "stop_dist": _fmt(round(t.stop_dist, 2)),
                "base_r": _fmt(round(t.base_r, 3)),
                "base_pnl": _fmt(round(t.base_pnl, 2)),
                "mfe_r": _fmt(round(t.mfe_r, 3)),
                "mae_r": _fmt(round(t.mae_r, 3)),
                "exit_reason": t.exit_reason,
                "duration_min": _fmt(round(t.duration_s / 60, 1)),
                "strategy_id": t.strategy_id,
                "regime": t.regime,
                "price_bars_available": len(t.price_path),
                # +1R
                "reached_1r": a.reached_1r,
                "ts_1r_offset_s": _fmt(a.ts_1r_offset_s),
                "price_at_1r": _fmt(a.price_at_1r),
                # +2R
                "reached_2r": a.reached_2r,
                "ts_2r_offset_s": _fmt(a.ts_2r_offset_s),
                "price_at_2r": _fmt(a.price_at_2r),
                # ratchet
                "ratchet_count": a.ratchet_count,
                "ts_first_ratchet_offset_s": _fmt(a.ts_first_ratchet_offset_s),
                "first_ratchet_price": _fmt(a.first_ratchet_price),
                # summary
                "max_r_achieved": _fmt(round(a.max_r_achieved, 3)),
                "time_above_1r_min": _fmt(round(a.time_above_1r_s / 60, 1)),
                "time_above_2r_min": _fmt(round(a.time_above_2r_s / 60, 1)),
                "add_possible": a.add_possible,
                # observation tags
                "continued_immediately": a.continued_immediately,
                "revisited_entry_first": a.revisited_entry_first,
                "formed_higher_low": a.formed_higher_low,
                "exploded_vertically": a.exploded_vertically,
            }

            for prefix, mr in [("a", ma), ("b", mb), ("c", mc)]:
                row.update({
                    f"{prefix}_trigger_fired":    mr.trigger_fired,
                    f"{prefix}_trigger_price":    _fmt(mr.trigger_price),
                    f"{prefix}_trigger_offset_s": _fmt(mr.trigger_ts_offset_s),
                    f"{prefix}_add_contracts":    mr.add_contracts,
                    f"{prefix}_add_entry":        _fmt(mr.add_entry),
                    f"{prefix}_add_risk":         _fmt(round(mr.add_risk, 2)),
                    f"{prefix}_add_pnl":          _fmt(round(mr.add_pnl, 2)),
                    f"{prefix}_add_r":            _fmt(round(mr.add_r, 3)),
                    f"{prefix}_combined_r":       _fmt(round(mr.combined_r, 3)),
                    f"{prefix}_combined_pnl":     _fmt(round(mr.combined_pnl, 2)),
                    f"{prefix}_incremental_r":    _fmt(round(mr.incremental_r, 3)),
                    f"{prefix}_incremental_pnl":  _fmt(round(mr.incremental_pnl, 2)),
                    f"{prefix}_return_on_add":    _fmt(round(mr.return_on_add_capital, 3)),
                })

            writer.writerow(row)


def write_report(
    trades: list[TradeRecord],
    analyses: list[TradeAnalysis],
    model_results: dict[str, list[ModelResult]],
) -> None:
    _OUT_REPORT.parent.mkdir(parents=True, exist_ok=True)
    n = len(trades)
    obs = _observation_stats(analyses)
    stats = {m: _model_stats(model_results[m], n) for m in _MODELS}

    lines: list[str] = []
    sep = "=" * 72

    lines += [
        sep,
        "SHADOW PYRAMIDING RESEARCH REPORT — PMMS-1 PAPER TRIAL",
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"Trades analysed: {n}",
        "Classification: Research Only — No Production Changes",
        sep, "",
    ]

    lines += [
        "PRICE-PATH COVERAGE",
        "-" * 40,
    ]
    covered = sum(1 for t in trades if t.price_path)
    lines.append(f"  Trades with price-path bars:  {covered} / {n}")
    lines.append(f"  Avg bars per trade:           "
                 f"{sum(len(t.price_path) for t in trades) // max(covered, 1)}")
    lines.append(f"  Bar resolution:               ~{_BAR_S:.0f}s (basis_update cadence)")
    lines.append("")

    if obs:
        lines += [
            "TRADE BEHAVIOUR OBSERVATIONS (all trades with geometry)",
            "-" * 40,
            f"  Trades that reached +1R:        {obs['n_reached_1r']} / {n}  "
            f"({100*obs['n_reached_1r']//n}%)",
            f"  Trades that reached +2R:        {obs['n_reached_2r']} / {n}  "
            f"({100*obs['n_reached_2r']//n}%)",
            "",
            "  Of trades that reached +1R:",
            f"    Continued immediately (≥3 bars above +1R): "
            f"{obs['continued_immediately']}",
            f"    Revisited entry before +1R:                "
            f"{obs['revisited_entry_first']}",
            f"    Formed higher low after +1R:               "
            f"{obs['formed_higher_low']}",
            f"    Exploded to +2R within 5 bars:             "
            f"{obs['exploded_vertically']}",
            f"    Avg time above +1R:                        "
            f"{obs['avg_time_above_1r_min']} min",
            "",
        ]

    lines += [
        "MODEL RESULTS",
        "-" * 40,
        "METHODOLOGY: Add entry uses the theoretical trigger LEVEL, not bar price.",
        "  (~60s bars can overshoot; a real limit order fills at the trigger level.)",
        "  incremental_r is expressed in units of the BASE trade risk.",
        "  Positive incremental_r = adding improved the trade.",
        "  return_on_add_capital  = add_pnl / add_risk (efficiency of extra capital).",
        "",
    ]

    for m in _MODELS:
        s = stats[m]
        lines += [
            f"  {_MODEL_DESC[m]}",
            f"  {'─' * 60}",
            f"  Trades triggered:            {s['n_triggered']} / {s['n_total']}"
            f"  (trigger rate {s['trigger_rate']:.0%})",
        ]
        if s["n_triggered"] == 0:
            lines.append("  [No triggers fired — insufficient data]")
            lines.append("")
            continue

        lines += [
            f"  Avg base R (triggered set):  {s['avg_base_r']:+.3f}R",
            f"  Avg combined R:              {s['avg_combined_r']:+.3f}R",
            f"  *** Avg incremental R:       {s['avg_incremental_r']:+.3f}R  ***",
            f"  Total incremental R:         {s['total_incremental_r']:+.3f}R",
            f"  Total incremental P&L:       ${s['total_incremental_pnl']:+.2f}",
            "",
            f"  Add win rate:                {s['add_win_rate']:.0%}",
            f"  Avg add R (winner):          {s['avg_add_win_r']:+.3f}R",
            f"  Avg add R (loser):           {s['avg_add_loss_r']:+.3f}R",
            f"  Best add outcome:            {s['best_add_r']:+.3f}R",
            f"  Worst add outcome:           {s['worst_add_r']:+.3f}R",
            f"  Avg return on add capital:   {s['avg_return_on_add']:+.3f}R",
            f"  Avg additional capital:      ${s['avg_additional_capital']:.2f}",
            "",
        ]

    lines += [
        sep,
        "STATISTICAL CAVEAT",
        f"  N = {n} trades.  Confidence intervals are wide at this sample size.",
        "  Do not draw strategy conclusions until N ≥ 30–50.",
        "  This report is purely observational.",
        sep,
        "",
        "DO NOT modify production code based on these results.",
        "DO NOT implement live pyramiding based on this report.",
        "Evidence is being collected.  Conclusions come later.",
    ]

    _OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")


# ── Entry point ─────────────────────────────────────────────────────────────────

def run() -> None:
    print("Shadow Pyramiding Research Module — PMMS-1")
    print("Loading trades...", end=" ", flush=True)
    trades = load_trades()
    print(f"{len(trades)} trades loaded.")

    print("Analysing price paths...", end=" ", flush=True)
    analyses = [analyze_trade(t) for t in trades]
    print("done.")

    print("Simulating models A / B / C...", end=" ", flush=True)
    model_results: dict[str, list[ModelResult]] = {}
    for m in _MODELS:
        model_results[m] = [simulate_model(t, a, m) for t, a in zip(trades, analyses)]
    print("done.")

    write_csv(trades, analyses, model_results)
    write_report(trades, analyses, model_results)

    print(f"\nOutputs:")
    print(f"  {_OUT_CSV}")
    print(f"  {_OUT_REPORT}")
    print()

    # Quick console summary of incremental expectancy
    n = len(trades)
    for m in _MODELS:
        s = _model_stats(model_results[m], n)
        if s["n_triggered"]:
            print(f"  Model {m}: {s['n_triggered']}/{n} triggered  |  "
                  f"avg incremental R = {s['avg_incremental_r']:+.3f}R  |  "
                  f"add win rate = {s['add_win_rate']:.0%}")
        else:
            print(f"  Model {m}: 0/{n} triggered")


if __name__ == "__main__":
    run()

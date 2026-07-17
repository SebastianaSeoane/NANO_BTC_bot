#!/usr/bin/env python3
"""Offline strategy validation: reads diagnostics.jsonl and classifies each
evaluation as compression-only, trend-only, both, or neither.

Usage:
    python tools/strategy_backtest.py [--log logs/diagnostics.jsonl]

Output: signal-frequency breakdown by strategy; overlap analysis.
"""
from __future__ import annotations
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from trend_continuation import (
    _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT, _MIN_AGGRESSION,
)

DEFAULT_THRESHOLDS: dict[str, float] = {
    "min_bandwidth_pct": _MIN_BANDWIDTH_PCT,
    "min_atr_pct":       _MIN_ATR_PCT,
    "min_volume_pct":    _MIN_VOLUME_PCT,
    "min_aggression":    _MIN_AGGRESSION,
}


def _would_compression_fire(rec: dict) -> bool:
    """Compression Breakout fires when bandwidth_percentile < 10 (squeeze gate)."""
    return rec.get("bandwidth_pct", 0) < 10.0


def _would_trend_fire(rec: dict, thresholds: dict | None = None) -> bool:
    """Trend Continuation fires on expansion with strong directional flow.

    Uses available diagnostics fields; atr_percentile approximated from
    bandwidth_pct expansion correlation when missing from log.

    thresholds optionally overrides one or more of DEFAULT_THRESHOLDS's
    keys (used by sweep_threshold() to test candidate values). Defaults to
    the real production values imported from trend_continuation.py, so
    this can never silently drift out of sync with the live strategy.

    NOTE: this does not model trend_continuation's confidence-score
    threshold (_SCORE_THRESHOLD) at all — it never has. Computing that
    score requires vwap, which is not in the diagnostics log. Only the
    four gate checks below are modeled.
    """
    t = {**DEFAULT_THRESHOLDS, **(thresholds or {})}

    bw_pct   = rec.get("bandwidth_pct", 0)
    vol_pct  = rec.get("volume_pct", 0)
    ofi      = rec.get("ofi", 0)
    agg_buy  = rec.get("aggressive_buy_pct", 0.5)
    agg_sell = 1.0 - agg_buy

    # atr_pct logged in new format; approximate from bw_pct for old logs
    atr_pct = rec.get("atr_pct", 50.0 if bw_pct > 50 else 20.0)

    if bw_pct < t["min_bandwidth_pct"]:
        return False
    if atr_pct < t["min_atr_pct"]:
        return False
    if vol_pct < t["min_volume_pct"]:
        return False

    # delta_vol sign: approximate from aggressive_buy_pct when delta_vol absent
    delta_vol = rec.get("delta_vol", (agg_buy - 0.5) * 200)

    long_ok  = (ofi > 0 and delta_vol > 0 and agg_buy  > t["min_aggression"])
    short_ok = (ofi < 0 and delta_vol < 0 and agg_sell > t["min_aggression"])
    return long_ok or short_ok


def sweep_threshold(
    param_name: str,
    candidate_values: list[float],
    records: list[dict],
) -> dict[float, dict]:
    """For one trend_continuation threshold, hold every other threshold at
    its production default and recompute acceptance across all eligible
    records at each candidate value.

    param_name must be one of DEFAULT_THRESHOLDS's keys. Ineligible records
    (stale_data/open_position/cooldown stages) are excluded, matching the
    same filter analyse() already uses for its default report -- this is
    intentionally NOT extended to also exclude post_stop_cooldown, even
    though that stage exists in the log; changing the existing filter is
    out of scope here.

    Returns {candidate_value: {"accepted": int, "total_eligible": int, "rate_pct": float}}.
    """
    if param_name not in DEFAULT_THRESHOLDS:
        raise ValueError(
            f"Unknown sweep parameter {param_name!r}. Must be one of: "
            f"{sorted(DEFAULT_THRESHOLDS)}"
        )

    eligible = [
        r for r in records
        if r.get("stage") not in ("stale_data", "open_position", "cooldown")
    ]
    total = len(eligible)

    results: dict[float, dict] = {}
    for value in candidate_values:
        thresholds = {**DEFAULT_THRESHOLDS, param_name: value}
        accepted = sum(1 for r in eligible if _would_trend_fire(r, thresholds))
        results[value] = {
            "accepted": accepted,
            "total_eligible": total,
            "rate_pct": round(accepted / total * 100, 3) if total else 0.0,
        }
    return results


def _parse_sweep_values(raw: str) -> list[float]:
    """Parse a comma-separated CLI argument like '30,35,40' into floats.
    Raises ValueError with the offending token on any non-numeric entry."""
    return [float(v.strip()) for v in raw.split(",")]


def _load_records(path: str) -> list[dict]:
    """Load and parse every valid JSON line from a diagnostics.jsonl-style file."""
    records: list[dict] = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def print_sweep_report(param_name: str, results: dict[float, dict]) -> None:
    print(f"\n── Threshold Sweep: {param_name}")
    print(f"   Production default: {DEFAULT_THRESHOLDS[param_name]}")
    print()
    header = f"   {'Value':>10} {'Accepted':>10} {'Eligible':>10} {'Rate':>8}"
    print(header)
    print("   " + "─" * (len(header) - 3))
    for value, stats in sorted(results.items()):
        marker = " *" if value == DEFAULT_THRESHOLDS[param_name] else ""
        print(f"   {value:>10} {stats['accepted']:>10,} {stats['total_eligible']:>10,} "
              f"{stats['rate_pct']:>7.3f}%{marker}")
    print("\n   (* = production default value)")


def analyse(path: str) -> None:
    p = Path(path)
    if not p.exists():
        print(f"File not found: {path}")
        return

    totals = Counter()     # {"compression", "trend", "both", "neither"}
    by_stage: Counter = Counter()

    with open(p) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            stage = rec.get("stage", "unknown")
            by_stage[stage] += 1

            # Skip records that were never eligible (stale, open position, etc.)
            if stage in ("stale_data", "open_position", "cooldown"):
                totals["ineligible"] += 1
                continue

            c = _would_compression_fire(rec)
            t = _would_trend_fire(rec)

            if c and t:
                totals["both"] += 1
            elif c:
                totals["compression_only"] += 1
            elif t:
                totals["trend_only"] += 1
            else:
                totals["neither"] += 1

    total_eligible = sum(v for k, v in totals.items() if k != "ineligible")
    total_all = sum(totals.values())

    print(f"\n── Strategy Backtest: {path}")
    print(f"   Total log records  : {total_all:,}")
    print(f"   Ineligible (stale/ : {totals['ineligible']:,}")
    print(f"   open position)     :")
    print(f"   Eligible evaluations: {total_eligible:,}")
    print()
    print(f"   Compression only   : {totals['compression_only']:,}  "
          f"({totals['compression_only']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Trend only         : {totals['trend_only']:,}  "
          f"({totals['trend_only']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Both strategies    : {totals['both']:,}  "
          f"({totals['both']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Neither            : {totals['neither']:,}  "
          f"({totals['neither']/max(total_eligible,1)*100:.1f}%)")
    print()
    print(f"   Compression coverage: "
          f"{(totals['compression_only']+totals['both'])/max(total_eligible,1)*100:.1f}%")
    print(f"   Trend coverage      : "
          f"{(totals['trend_only']+totals['both'])/max(total_eligible,1)*100:.1f}%")
    print(f"   Combined coverage   : "
          f"{(total_eligible-totals['neither'])/max(total_eligible,1)*100:.1f}%")

    print("\n── Stage breakdown")
    for stage, count in sorted(by_stage.items(), key=lambda x: -x[1]):
        print(f"   {stage:<25}: {count:,}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default="logs/diagnostics.jsonl")
    parser.add_argument(
        "--sweep", nargs=2, metavar=("PARAM", "VALUES"), default=None,
        help=(
            "Sweep one threshold across candidate values, e.g. "
            "--sweep min_bandwidth_pct 30,35,40,45,50. PARAM must be one "
            f"of: {sorted(DEFAULT_THRESHOLDS)}"
        ),
    )
    args = parser.parse_args()

    if args.sweep is None:
        analyse(args.log)
    else:
        param_name, raw_values = args.sweep
        candidate_values = _parse_sweep_values(raw_values)
        records = _load_records(args.log)
        results = sweep_threshold(param_name, candidate_values, records)
        print_sweep_report(param_name, results)

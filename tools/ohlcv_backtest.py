"""tools/ohlcv_backtest.py — OHLCV entry-direction backtester.

Tests whether entering with the 4-hour trend (trend_ema) beats entering
against it, under the same volatility/volume conditions trend_continuation.py
already gates on, using real historical price simulation. Does NOT replay
trend_continuation's exact entry formula — weighted_ofi and aggression
require order-book/trade-tape data with zero historical availability on any
public API (see docs/superpowers/specs/2026-07-17-ohlcv-entry-backtester-design.md).
Read-only research tool — does not touch any production trading path.
"""
from __future__ import annotations
import os
import sys
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle, MarketSnapshot
from feature_store import FeatureEngine
from trend_continuation import _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT


def build_snapshot_for_bars(bars: list[Candle]) -> MarketSnapshot:
    """Build a synthetic MarketSnapshot from a rolling window of 3-min bars.

    bids/asks/last_trades are intentionally empty. Every OFI/aggression/VWAP
    field FeatureEngine computes from these has a guarded zero/neutral
    fallback (see feature_store.py's division guards) and none of those
    fields are read by this tool's candidate/direction logic.
    """
    last_close = bars[-1].close if bars else 0.0
    window = deque(bars[-500:], maxlen=500)
    return MarketSnapshot(
        timestamp=float(bars[-1].ts) if bars else 0.0,
        received_at=0.0,
        best_bid=last_close, best_ask=last_close, mid_price=last_close,
        mark_price=last_close, index_price=last_close,
        funding_rate=0.0, next_funding_ts=0,
        open_interest=0.0, open_interest_change=0.0,
        bids=[], asks=[],
        last_trades=deque(maxlen=500),
        candles_3m=window,
        equity=0.0, margin_used=0.0,
        unrealized_pnl=0.0, realized_pnl_today=0.0,
        is_stale=False,
    )


def replay_features(bars: list[Candle]) -> list:
    """Feed 3-min bars through one persistent FeatureEngine, one bar at a
    time, with no look-ahead: step i only ever sees bars[0..i].

    Returns a list of FeatureSnapshot | None, same length and order as bars.
    """
    engine = FeatureEngine()
    results: list = []
    for i in range(len(bars)):
        snap = build_snapshot_for_bars(bars[: i + 1])
        results.append(engine.compute(snap))
    return results


def find_candidates(features: list) -> list[int]:
    """Bar indices where the OHLCV-computable subset of trend_continuation's
    gates passes. Skips bars with no feature snapshot (warm-up, <20 bars)."""
    out: list[int] = []
    for i, f in enumerate(features):
        if f is None:
            continue
        if (f.bandwidth_percentile >= _MIN_BANDWIDTH_PCT
                and f.atr_percentile >= _MIN_ATR_PCT
                and f.volume_percentile >= _MIN_VOLUME_PCT):
            out.append(i)
    return out


from dataclasses import dataclass


@dataclass
class SimResult:
    entry_idx:   int
    direction:   str      # "long" | "short"
    entry_price: float
    exit_price:  float
    exit_idx:    int
    outcome:     str      # "stop" | "target"
    r_multiple:  float


def simulate_from_bar(
    bars: list[Candle],
    entry_idx: int,
    direction: str,
    entry_price: float,
    stop_dist: float,
    target_dist: float,
) -> SimResult | None:
    """Walk forward from entry_idx+1 through real subsequent bars to find
    which level is hit first. If both the stop and the target would be
    touched within the same bar, the stop wins (conservative — matches this
    project's existing exit-priority convention). Returns None if neither
    level is hit before the data runs out (still open — the caller must
    exclude this from results, never force-close at a fabricated price).
    """
    if direction == "long":
        stop_price = entry_price - stop_dist
        target_price = entry_price + target_dist
    else:
        stop_price = entry_price + stop_dist
        target_price = entry_price - target_dist

    for i in range(entry_idx + 1, len(bars)):
        bar = bars[i]
        if direction == "long":
            stop_hit = bar.low <= stop_price
            target_hit = bar.high >= target_price
        else:
            stop_hit = bar.high >= stop_price
            target_hit = bar.low <= target_price

        if stop_hit:
            return SimResult(
                entry_idx=entry_idx, direction=direction, entry_price=entry_price,
                exit_price=stop_price, exit_idx=i, outcome="stop", r_multiple=-1.0,
            )
        if target_hit:
            r = target_dist / stop_dist if stop_dist > 0 else 0.0
            return SimResult(
                entry_idx=entry_idx, direction=direction, entry_price=entry_price,
                exit_price=target_price, exit_idx=i, outcome="target", r_multiple=r,
            )
    return None

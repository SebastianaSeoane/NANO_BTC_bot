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


_CV = 0.01                  # BTC per contract (matches instrument.BIT_INSTRUMENT.contract_size)
_FEE_PCT = 0.0002            # taker fee (matches instrument.BIT_INSTRUMENT.fee_taker_pct)
_REFERENCE_RISK_USD = 50.0   # fixed per-trade risk for comparable R-to-$ conversion —
                             # this tool reports outcome distributions, not a compounding
                             # equity simulation (see design spec's "explicitly out of scope")


def _round_trip_fee(entry: float, exit_: float, contracts: int) -> float:
    return (entry + exit_) * contracts * _CV * _FEE_PCT


def _contracts_for_risk(stop_dist: float, risk_usd: float) -> int:
    if stop_dist <= 0:
        return 0
    return max(1, int(risk_usd / (stop_dist * _CV)))


def sim_result_to_pnl(result: SimResult, stop_dist: float, risk_usd: float = _REFERENCE_RISK_USD) -> float:
    """Fee-adjusted USD PnL for one simulated result, using a fixed reference
    risk per trade (see _REFERENCE_RISK_USD)."""
    contracts = _contracts_for_risk(stop_dist, risk_usd)
    gross = result.r_multiple * risk_usd
    fee = _round_trip_fee(result.entry_price, result.exit_price, contracts)
    return gross - fee


@dataclass
class BucketStats:
    n:          int
    win_rate:   float | None
    avg_r:      float
    total_pnl:  float
    unresolved: int


def _bucket_stats(results: list[SimResult], stop_dists: list[float], unresolved: int) -> BucketStats:
    if not results:
        return BucketStats(n=0, win_rate=None, avg_r=0.0, total_pnl=0.0, unresolved=unresolved)
    wins = sum(1 for r in results if r.r_multiple > 0)
    total_r = sum(r.r_multiple for r in results)
    pnls = [sim_result_to_pnl(r, sd) for r, sd in zip(results, stop_dists)]
    return BucketStats(
        n=len(results),
        win_rate=round(wins / len(results) * 100, 1),
        avg_r=round(total_r / len(results), 3),
        total_pnl=round(sum(pnls), 2),
        unresolved=unresolved,
    )


def run_backtest(bars: list[Candle]) -> dict:
    """Run the full entry-direction backtest over an already-3min-aggregated
    bar series. Returns {"n_candidates": int, "aligned": BucketStats, "counter_trend": BucketStats}."""
    features = replay_features(bars)
    candidates = find_candidates(features)

    aligned_results: list[SimResult] = []
    counter_results: list[SimResult] = []
    unresolved_aligned = 0
    unresolved_counter = 0

    for idx in candidates:
        f = features[idx]
        bar = bars[idx]
        stop_dist = f.atr_14 * 1.0        # stop_mult=1.0, matches TREND_REGIME
        target_dist = stop_dist * 0.75    # matches live tp1_atr_mult

        aligned_dir = "long" if bar.close > f.trend_ema else "short"
        counter_dir = "short" if aligned_dir == "long" else "long"

        r_aligned = simulate_from_bar(bars, idx, aligned_dir, bar.close, stop_dist, target_dist)
        r_counter = simulate_from_bar(bars, idx, counter_dir, bar.close, stop_dist, target_dist)

        if r_aligned is None:
            unresolved_aligned += 1
        else:
            aligned_results.append(r_aligned)

        if r_counter is None:
            unresolved_counter += 1
        else:
            counter_results.append(r_counter)

    aligned_stop_dists = [features[r.entry_idx].atr_14 * 1.0 for r in aligned_results]
    counter_stop_dists = [features[r.entry_idx].atr_14 * 1.0 for r in counter_results]

    return {
        "n_candidates": len(candidates),
        "aligned": _bucket_stats(aligned_results, aligned_stop_dists, unresolved_aligned),
        "counter_trend": _bucket_stats(counter_results, counter_stop_dists, unresolved_counter),
    }


def print_report(result: dict) -> None:
    print("\n" + "=" * 70)
    print("OHLCV ENTRY-DIRECTION BACKTEST — trend-aligned vs. counter-trend")
    print("=" * 70)
    print(f"Candidate bars (bandwidth/ATR/volume gates passed): {result['n_candidates']}")
    for label, key in (("Trend-aligned", "aligned"), ("Counter-trend", "counter_trend")):
        s = result[key]
        wr = f"{s.win_rate:.1f}%" if s.win_rate is not None else "n/a"
        print(f"\n{label}:")
        print(f"  n={s.n}  win_rate={wr}  avg_r={s.avg_r:+.3f}  "
              f"total_pnl=${s.total_pnl:+.2f}  unresolved={s.unresolved}")
    print()


if __name__ == "__main__":
    from market_data import aggregate_1m_to_3m
    from tools.historical_data import load_cached_candles, _default_cache_path

    symbol = sys.argv[1] if len(sys.argv) > 1 else "BIT-31JUL26-CDE"
    cache_path = _default_cache_path(symbol)
    candles_1m = load_cached_candles(cache_path)
    bars_3m = aggregate_1m_to_3m(candles_1m)
    print(f"Loaded {len(candles_1m)} 1-min candles -> {len(bars_3m)} 3-min bars")
    result = run_backtest(bars_3m)
    print_report(result)

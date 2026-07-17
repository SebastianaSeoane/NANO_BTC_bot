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
from instrument import BIT_INSTRUMENT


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


_CV = BIT_INSTRUMENT.contract_size   # BTC per contract
_FEE_PCT = BIT_INSTRUMENT.fee_taker_pct   # fee, read live instead of a copy that can go stale
_REFERENCE_RISK_USD = 50.0   # fixed per-trade risk for comparable R-to-$ conversion —
                             # this tool reports outcome distributions, not a compounding
                             # equity simulation (see design spec's "explicitly out of scope")


def _round_trip_fee(entry: float, exit_: float, contracts: float) -> float:
    return (entry + exit_) * contracts * _CV * _FEE_PCT


def _exact_contracts_for_risk(stop_dist: float, risk_usd: float) -> float:
    """Exact (fractional) contracts implied by risk_usd at this stop_dist.

    Deliberately NOT rounded/floored to a whole contract. Real production
    position sizing must use whole contracts (trade_manager.py's real
    sizing is untouched by this research tool) — but this tool's gross PnL
    (sim_result_to_pnl) already assumes exactly risk_usd was at risk, so
    the fee must be computed on that SAME exact basis. An integer-floored
    contract count desyncs from that assumption once stop_dist widens
    enough that contracts drops into the single digits, understating fees
    by 10-30%+ relative to what risk_usd actually implies — see
    docs/superpowers/specs/2026-07-17-ohlcv-entry-backtester-design.md's
    follow-up notes on the wide-stop sweep investigation.
    """
    if stop_dist <= 0:
        return 0.0
    return risk_usd / (stop_dist * _CV)


def sim_result_to_pnl(result: SimResult, stop_dist: float, risk_usd: float = _REFERENCE_RISK_USD) -> float:
    """Fee-adjusted USD PnL for one simulated result, using a fixed reference
    risk per trade (see _REFERENCE_RISK_USD). Fee is computed on the exact
    same risk_usd basis as gross PnL (see _exact_contracts_for_risk) so the
    two never silently diverge."""
    contracts = _exact_contracts_for_risk(stop_dist, risk_usd)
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


def sweep_target_multiplier(bars: list[Candle], multipliers: list[float]) -> dict:
    """Re-run the TREND-ALIGNED-ONLY simulation at different target_dist
    multipliers (target_dist = stop_dist * multiplier), holding stop_dist,
    candidate set, and direction assignment fixed. Only the aligned side is
    swept — the aligned-vs-counter-trend comparison in run_backtest already
    established that trend_ema carries real signal; this isolates whether a
    different reward:risk ratio closes the small remaining gap to
    profitability. Returns {multiplier: BucketStats}.
    """
    features = replay_features(bars)
    candidates = find_candidates(features)

    results_by_mult: dict[float, BucketStats] = {}
    for mult in multipliers:
        aligned_results: list[SimResult] = []
        stop_dists: list[float] = []
        unresolved = 0
        for idx in candidates:
            f = features[idx]
            bar = bars[idx]
            stop_dist = f.atr_14 * 1.0
            target_dist = stop_dist * mult
            direction = "long" if bar.close > f.trend_ema else "short"
            r = simulate_from_bar(bars, idx, direction, bar.close, stop_dist, target_dist)
            if r is None:
                unresolved += 1
            else:
                aligned_results.append(r)
                stop_dists.append(stop_dist)
        results_by_mult[mult] = _bucket_stats(aligned_results, stop_dists, unresolved)
    return results_by_mult


def sweep_stop_and_target(
    bars: list[Candle],
    stop_mults: list[float],
    target_mults: list[float],
    tail_exclusion_bars: int = 0,
) -> dict:
    """Re-run the TREND-ALIGNED-ONLY simulation across a grid of (stop_mult,
    target_mult) combinations. stop_dist = atr_14 * stop_mult (stop_mult=1.0
    is the current production value); target_dist = stop_dist * target_mult.

    Rationale: fee drag as a fraction of the fixed $50 reference risk is
    proportional to 1/stop_dist (fee = 2*price*contracts*CV*fee_pct, and
    contracts = risk_usd/(stop_dist*CV), so fee/risk_usd = 2*price*fee_pct/
    stop_dist — independent of risk_usd itself). Widening the stop reduces
    fee drag mechanically; this sweep tests whether that reduction, combined
    with trend-alignment's real signal, produces genuine net PnL, or whether
    real price-path behavior at wider stops erodes the win rate too much to
    compensate.

    tail_exclusion_bars: candidates within this many bars of the end of the
    dataset are dropped BEFORE the sweep runs, uniformly across every
    (stop_mult, target_mult) combo. Without this, wider stops take longer to
    resolve and silently lose more late-dataset candidates to "unresolved"
    than narrower stops do — a differential survivorship bias that makes
    different rows of the sweep non-comparable (each is averaged over a
    different, shrinking sample). Set this to comfortably exceed the
    slowest resolution time you expect at the widest stop_mult tested (see
    docs/superpowers/specs/2026-07-17-ohlcv-entry-backtester-design.md's
    follow-up notes) so every combo is evaluated on the exact same
    candidate set with (ideally) zero unresolved trades.

    Returns {(stop_mult, target_mult): BucketStats}.
    """
    features = replay_features(bars)
    all_candidates = find_candidates(features)
    cutoff = len(bars) - 1 - tail_exclusion_bars
    candidates = [i for i in all_candidates if i <= cutoff]

    results: dict[tuple[float, float], BucketStats] = {}
    for stop_mult in stop_mults:
        for target_mult in target_mults:
            aligned_results: list[SimResult] = []
            stop_dists: list[float] = []
            unresolved = 0
            for idx in candidates:
                f = features[idx]
                bar = bars[idx]
                stop_dist = f.atr_14 * stop_mult
                target_dist = stop_dist * target_mult
                direction = "long" if bar.close > f.trend_ema else "short"
                r = simulate_from_bar(bars, idx, direction, bar.close, stop_dist, target_dist)
                if r is None:
                    unresolved += 1
                else:
                    aligned_results.append(r)
                    stop_dists.append(stop_dist)
            results[(stop_mult, target_mult)] = _bucket_stats(aligned_results, stop_dists, unresolved)
    return results


def print_grid_report(results: dict) -> None:
    print("\n" + "=" * 78)
    print("STOP x TARGET GRID SWEEP — trend-aligned entries only")
    print("=" * 78)
    print(f"{'StopMult':>9} {'TgtMult':>8} {'n':>6} {'WinRate':>9} {'AvgR':>8} {'TotalPnL':>14} {'Unresolved':>11}")
    for (stop_mult, target_mult) in sorted(results.keys()):
        s = results[(stop_mult, target_mult)]
        wr = f"{s.win_rate:.1f}%" if s.win_rate is not None else "n/a"
        print(f"{stop_mult:9.2f} {target_mult:8.2f} {s.n:6d} {wr:>9} {s.avg_r:+8.3f} "
              f"${s.total_pnl:>+12.2f} {s.unresolved:>11d}")
    print()


def print_sweep_report(results_by_mult: dict) -> None:
    print("\n" + "=" * 70)
    print("TARGET-MULTIPLIER SWEEP — trend-aligned entries only")
    print("=" * 70)
    print(f"{'Mult':>6} {'n':>6} {'WinRate':>9} {'AvgR':>8} {'TotalPnL':>14} {'Unresolved':>11}")
    for mult in sorted(results_by_mult.keys()):
        s = results_by_mult[mult]
        wr = f"{s.win_rate:.1f}%" if s.win_rate is not None else "n/a"
        print(f"{mult:6.2f} {s.n:6d} {wr:>9} {s.avg_r:+8.3f} ${s.total_pnl:>+12.2f} {s.unresolved:>11d}")
    print()


if __name__ == "__main__":
    from market_data import aggregate_1m_to_3m
    from tools.historical_data import load_cached_candles, _default_cache_path

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    symbol = args[0] if args else "BIT-31JUL26-CDE"

    cache_path = _default_cache_path(symbol)
    candles_1m = load_cached_candles(cache_path)
    bars_3m = aggregate_1m_to_3m(candles_1m)
    print(f"Loaded {len(candles_1m)} 1-min candles -> {len(bars_3m)} 3-min bars")

    if "--sweep-grid" in sys.argv:
        raw_stop = sys.argv[sys.argv.index("--sweep-grid") + 1]
        raw_target = sys.argv[sys.argv.index("--sweep-grid") + 2]
        stop_mults = [float(x) for x in raw_stop.split(",")]
        target_mults = [float(x) for x in raw_target.split(",")]
        tail_exclusion = 0
        if "--tail-exclusion" in sys.argv:
            tail_exclusion = int(sys.argv[sys.argv.index("--tail-exclusion") + 1])
        grid_result = sweep_stop_and_target(bars_3m, stop_mults, target_mults,
                                             tail_exclusion_bars=tail_exclusion)
        print_grid_report(grid_result)
    elif "--sweep-target" in sys.argv:
        raw = sys.argv[sys.argv.index("--sweep-target") + 1]
        multipliers = [float(x) for x in raw.split(",")]
        sweep_result = sweep_target_multiplier(bars_3m, multipliers)
        print_sweep_report(sweep_result)
    else:
        result = run_backtest(bars_3m)
        print_report(result)

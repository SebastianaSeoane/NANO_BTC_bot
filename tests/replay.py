#!/usr/bin/env python3
"""Offline replay: feed JSONL log events through the signal pipeline.

Usage:
    # Analyse an existing JSONL log file
    python tests/replay.py logs/coinbase_bot_20260630.jsonl

    # Run self-contained synthetic demo (no live connection needed)
    python tests/replay.py
"""
from __future__ import annotations
import json
import math
import random
import sys
from collections import deque
from dataclasses import dataclass

sys.path.insert(0, ".")

from feature_store import FeatureEngine
from models import Candle, MarketSnapshot, Trade
from signal_engine import SignalEngine


@dataclass
class ReplaySummary:
    total_events: int = 0
    signals_generated: int = 0
    signals_rejected: int = 0
    trades_closed: int = 0
    total_pnl: float = 0.0
    wins: int = 0
    losses: int = 0


def _mock_snapshot(equity: float = 500.0) -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=0.0, received_at=0.0,
        best_bid=0.0, best_ask=0.0, mid_price=0.0,
        mark_price=0.0, index_price=0.0,
        funding_rate=0.0, next_funding_ts=0,
        open_interest=0.0, open_interest_change=0.0,
        bids=[], asks=[],
        last_trades=deque(maxlen=500),
        candles_3m=deque(maxlen=500),
        equity=equity, margin_used=0.0,
        unrealized_pnl=0.0, realized_pnl_today=0.0,
        is_stale=False,
    )


class MockConfig:
    MAX_FUNDING_LONG = 0.0001
    MAX_FUNDING_SHORT = 0.0001
    MAX_SPREAD_BPS = 10.0
    MIN_BOOK_DEPTH_USD = 5000.0
    MIN_VOLUME_PERCENTILE = 20.0
    MAX_BOOK_IMBALANCE = 0.80
    MIN_TRADE_INTERVAL_S = 0.0  # no cooldown in replay


def replay(path: str) -> ReplaySummary:
    """Read a JSONL log file and tally signal / trade events."""
    summary = ReplaySummary()
    config = MockConfig()
    engine = SignalEngine(config)  # noqa: F841 – available for future use

    print(f"Replaying {path}")
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            summary.total_events += 1
            ev = event.get("event", "")

            if ev == "signal_generated":
                summary.signals_generated += 1

            elif ev == "signal_rejected":
                summary.signals_rejected += 1

            elif ev == "trade_closed":
                summary.trades_closed += 1
                pnl = event.get("pnl", 0.0)
                summary.total_pnl += pnl
                if pnl > 0:
                    summary.wins += 1
                else:
                    summary.losses += 1

    return summary


def _print_summary(s: ReplaySummary) -> None:
    total_trades = s.wins + s.losses
    win_rate = (s.wins / total_trades * 100) if total_trades > 0 else 0
    print("\n── Replay Summary ──────────────────────────")
    print(f"  Total log events : {s.total_events:,}")
    print(f"  Signals generated: {s.signals_generated:,}")
    print(f"  Signals rejected : {s.signals_rejected:,}")
    print(f"  Trades closed    : {s.trades_closed:,}")
    print(f"  Wins / Losses    : {s.wins} / {s.losses}  ({win_rate:.1f}% win rate)")
    print(f"  Total PnL        : ${s.total_pnl:+.2f}")
    print("─────────────────────────────────────────────\n")


# ── Synthetic pipeline demo ───────────────────────────────────────────────────

def _build_snapshot(
    idx: int,
    base_price: float,
    candle_std: float,
    buy_fraction: float,
    funding_rate: float,
    oi_change: float,
    volume: float,
    rng: random.Random,
) -> MarketSnapshot:
    """Construct one synthetic MarketSnapshot."""
    timestamp = float(idx * 180_000)

    # 25 candles — last 20 set the Bollinger bandwidth seen by FeatureStore
    candles: deque = deque(maxlen=500)
    for i in range(25):
        noise = rng.gauss(0, candle_std)
        p = base_price + noise
        half = max(abs(noise) * 0.5, 1.0)
        candles.append(Candle(
            ts=int(timestamp) - (24 - i) * 180_000,
            open=p,
            high=p + half,
            low=p - half,
            close=p,
            volume=volume * rng.uniform(0.8, 1.2),
        ))

    # 100 recent trades weighted toward the desired direction
    trades: deque = deque(maxlen=500)
    for i in range(100):
        direction = "buy" if rng.random() < buy_fraction else "sell"
        trades.append(Trade(price=base_price, size=rng.uniform(0.1, 1.0),
                            direction=direction, ts=i * 100))

    # Order book — bids heavier for bullish setups, asks heavier otherwise
    bid_base = 8.0 if buy_fraction > 0.6 else 3.0
    ask_base = 3.0 if buy_fraction > 0.6 else 5.0
    bids = [(base_price - i * 5, bid_base - i * 0.1) for i in range(20)]
    asks = [(base_price + 2 + i * 5, ask_base - i * 0.05) for i in range(20)]

    return MarketSnapshot(
        timestamp=timestamp,
        received_at=timestamp / 1000,
        best_bid=base_price,
        best_ask=base_price + 2.0,
        mid_price=base_price + 1.0,
        mark_price=base_price + 1.0,
        index_price=base_price,
        funding_rate=funding_rate,
        next_funding_ts=int(timestamp) + 28_800_000,
        open_interest=5_000_000.0,
        open_interest_change=oi_change,
        bids=bids,
        asks=asks,
        last_trades=trades,
        candles_3m=candles,
        equity=500.0,
        margin_used=0.0,
        unrealized_pnl=0.0,
        realized_pnl_today=0.0,
        is_stale=False,
    )


def _generate_snapshots(
    n_normal: int = 120,
    n_squeeze: int = 30,
    base_price: float = 100_000.0,
    seed: int = 42,
) -> list[MarketSnapshot]:
    """
    Generate a synthetic snapshot sequence.

    Phase 1 — normal (n_normal bars): wide Bollinger bands, neutral flow.
    Phase 2 — squeeze (n_squeeze bars): very tight bands, aggressive buy flow,
               negative funding.  These should trigger long signals.
    """
    rng = random.Random(seed)
    snapshots: list[MarketSnapshot] = []

    for i in range(n_normal):
        price = base_price + rng.uniform(-500, 500)
        snapshots.append(_build_snapshot(
            idx=i,
            base_price=price,
            candle_std=200.0,           # high std → wide bands → high bandwidth
            buy_fraction=0.50,          # balanced flow
            funding_rate=0.00005,       # mildly positive
            oi_change=rng.uniform(-1_000, 1_000),
            volume=1.0,
            rng=rng,
        ))

    for i in range(n_squeeze):
        price = base_price + rng.uniform(-50, 50)
        snapshots.append(_build_snapshot(
            idx=n_normal + i,
            base_price=price,
            candle_std=0.5,             # near-zero std → squeeze
            buy_fraction=0.75,          # aggressive buying
            funding_rate=-0.00001,      # negative → favours longs
            oi_change=10_000.0,         # OI expanding
            volume=3.0,                 # elevated volume
            rng=rng,
        ))

    return snapshots


def pipeline_replay(
    snapshots: list[MarketSnapshot],
    config=None,
) -> ReplaySummary:
    """
    Run a list of MarketSnapshots through the full signal pipeline:
        FeatureStore  →  StrategyRouter  →  SignalEngine
    Returns a ReplaySummary with counts aggregated across all snapshots.
    """
    if config is None:
        config = MockConfig()

    from compression_breakout import CompressionBreakoutStrategy
    from trend_continuation import TrendContinuationStrategy
    from strategy_router import StrategyRouter

    feature_store   = FeatureEngine()
    strategy_router = StrategyRouter([
        CompressionBreakoutStrategy(has_funding=False),
        TrendContinuationStrategy(),
    ])
    signal_engine   = SignalEngine(config)

    summary = ReplaySummary()
    summary.total_events = len(snapshots)

    for snap in snapshots:
        features = feature_store.compute(snap)
        if features is None:
            # Not enough candle history yet
            summary.signals_rejected += 1
            continue

        router_result = strategy_router.evaluate_all(features)
        signal = signal_engine.evaluate(router_result, open_position=None, snapshot=snap)

        if signal is not None:
            summary.signals_generated += 1
        else:
            summary.signals_rejected += 1

    return summary


def demo() -> None:
    """Self-contained demo: generate synthetic data and run the full pipeline."""
    print("Running synthetic pipeline demo (no live connection needed).")
    print("  Phase 1: 120 normal snapshots  — wide bands, neutral flow")
    print("  Phase 2: 30 squeeze snapshots  — tight bands, aggressive buy flow")
    print()
    snapshots = _generate_snapshots()
    summary = pipeline_replay(snapshots)
    _print_summary(summary)


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        summary = replay(sys.argv[1])
        _print_summary(summary)
    else:
        demo()

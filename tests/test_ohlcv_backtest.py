from __future__ import annotations
import sys
import os
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from models import Candle
from tools.ohlcv_backtest import build_snapshot_for_bars, replay_features, find_candidates, simulate_from_bar, SimResult, run_backtest, BucketStats


def _flat_bars(n: int, price: float = 100.0) -> list[Candle]:
    return [Candle(ts=i * 180, open=price, high=price + 0.1, low=price - 0.1,
                    close=price, volume=1.0) for i in range(n)]


def _volatile_bars(n: int, start_price: float = 100.0) -> list[Candle]:
    """Bars with expanding range and rising volume — should eventually clear
    the bandwidth/ATR/volume gates."""
    bars = []
    price = start_price
    for i in range(n):
        rng = 1.0 + i * 0.5
        vol = 1.0 + i * 0.3
        bars.append(Candle(ts=i * 180, open=price, high=price + rng,
                            low=price - rng, close=price + (rng * 0.3), volume=vol))
        price += rng * 0.1
    return bars


def test_build_snapshot_for_bars_uses_empty_book_and_trades():
    bars = _flat_bars(25)
    snap = build_snapshot_for_bars(bars)
    assert snap.bids == []
    assert snap.asks == []
    assert len(snap.last_trades) == 0
    assert snap.candles_3m[-1].close == bars[-1].close


def test_build_snapshot_for_bars_windows_to_last_500():
    bars = _flat_bars(600)
    snap = build_snapshot_for_bars(bars)
    assert len(snap.candles_3m) == 500
    assert snap.candles_3m[-1].ts == bars[-1].ts


def test_replay_features_returns_none_before_warmup():
    bars = _flat_bars(15)   # FeatureEngine needs >= 20 bars
    features = replay_features(bars)
    assert len(features) == 15
    assert all(f is None for f in features)


def test_replay_features_no_lookahead():
    """Feature at index i must be identical whether or not later bars exist —
    proves step i never sees bars after i."""
    bars = _volatile_bars(40)
    features_full = replay_features(bars)
    features_truncated = replay_features(bars[:25])
    assert features_full[24].bandwidth_percentile == features_truncated[24].bandwidth_percentile
    assert features_full[24].trend_ema == features_truncated[24].trend_ema


def test_find_candidates_returns_only_qualifying_indices():
    bars = _flat_bars(25)                       # never qualifies: flat, low ATR/volume
    features = replay_features(bars)
    assert find_candidates(features) == []


def test_find_candidates_skips_none_entries():
    bars = _flat_bars(10)   # all None (below warmup)
    features = replay_features(bars)
    assert find_candidates(features) == []


def _candle(ts, o, h, l, c, v=1.0):
    return Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v)


def test_simulate_from_bar_long_target_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 104, 98, 103),   # high=104 >= target(103.75); low=98 > stop(95)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "target"
    assert result.exit_idx == 1
    assert result.r_multiple == pytest.approx(0.75)


def test_simulate_from_bar_long_stop_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101, 94, 96),    # low=94 <= stop(95); high=101 < target(103.75)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"
    assert result.r_multiple == -1.0


def test_simulate_from_bar_same_bar_tie_stop_wins():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 110, 90, 95),    # both stop(95) and target(103.75) touched
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"


def test_simulate_from_bar_never_resolved_returns_none():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101, 99, 100),   # neither stop nor target touched
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is None


def test_simulate_from_bar_short_target_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101.5, 96, 97),  # low=96 <= target(96.25); high=101.5 < stop(105)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="short",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "target"


def test_simulate_from_bar_short_stop_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 106, 98, 105),   # high=106 >= stop(105); low=98 > target(96.25)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="short",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"


def test_run_backtest_on_flat_history_finds_no_candidates():
    bars = _flat_bars(60)
    result = run_backtest(bars)
    assert result["n_candidates"] == 0
    assert result["aligned"].n == 0
    assert result["aligned"].win_rate is None
    assert result["counter_trend"].n == 0


def test_run_backtest_smoke_on_volatile_synthetic_history():
    """Full-pipeline smoke test: must complete and return well-formed stats
    for both buckets on data that actually clears the gates somewhere."""
    bars = _volatile_bars(300)
    result = run_backtest(bars)
    assert isinstance(result["n_candidates"], int)
    assert result["n_candidates"] >= 0
    for bucket_key in ("aligned", "counter_trend"):
        stats = result[bucket_key]
        assert isinstance(stats, BucketStats)
        assert stats.n >= 0
        assert stats.unresolved >= 0
        if stats.n > 0:
            assert stats.win_rate is not None
            assert 0.0 <= stats.win_rate <= 100.0


def test_bucket_stats_empty_bucket_has_none_win_rate():
    from tools.ohlcv_backtest import _bucket_stats
    stats = _bucket_stats([], [], unresolved=0)
    assert stats.n == 0
    assert stats.win_rate is None
    assert stats.total_pnl == 0.0


def test_sim_result_to_pnl_subtracts_fees():
    from tools.ohlcv_backtest import sim_result_to_pnl, SimResult
    win = SimResult(entry_idx=0, direction="long", entry_price=100.0,
                     exit_price=103.75, exit_idx=1, outcome="target", r_multiple=0.75)
    pnl = sim_result_to_pnl(win, stop_dist=5.0, risk_usd=50.0)
    gross = 0.75 * 50.0
    assert pnl < gross    # fees must reduce the gross reference-risk PnL
    assert pnl > 0        # this win is large enough to survive fees at this size

import math
from collections import deque
from models import MarketSnapshot, Candle, Trade
from feature_store import FeatureEngine, FeatureStore, _std, _percentile_rank


def _make_snapshot(n_candles: int = 25, n_trades: int = 50) -> MarketSnapshot:
    candles: deque = deque(maxlen=500)
    for i in range(n_candles):
        price = 100_000.0 + i * 10
        candles.append(Candle(ts=i * 180_000, open=price, high=price + 50,
                               low=price - 50, close=price, volume=1.0 + i * 0.1))
    trades: deque = deque(maxlen=500)
    for i in range(n_trades):
        direction = 'buy' if i % 3 != 0 else 'sell'
        trades.append(Trade(price=100_000.0, size=0.5, direction=direction, ts=i * 1000))
    bids = [(100_000.0 - i * 10, 2.0 + i * 0.5) for i in range(20)]  # top-5 bid sum=15 > ask sum=10
    asks = [(100_010.0 + i * 10, 1.0 + i * 0.5) for i in range(20)]
    return MarketSnapshot(
        timestamp=1_000_000.0,
        received_at=1.0,
        best_bid=100_000.0,
        best_ask=100_010.0,
        mid_price=100_005.0,
        mark_price=100_005.0,
        index_price=100_000.0,
        funding_rate=0.00005,
        next_funding_ts=9_999_999,
        open_interest=5_000_000.0,
        open_interest_change=10_000.0,
        bids=bids,
        asks=asks,
        last_trades=trades,
        candles_3m=candles,
        equity=500.0,
        margin_used=50.0,
        unrealized_pnl=0.0,
        realized_pnl_today=0.0,
        is_stale=False,
    )


def test_returns_none_below_20_candles():
    snap = _make_snapshot(n_candles=15)
    fs = FeatureStore()
    assert fs.compute(snap) is None


def test_returns_feature_snapshot_with_25_candles():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    result = fs.compute(snap)
    assert result is not None


def test_ofi_sign_matches_bid_dominance():
    snap = _make_snapshot(n_candles=25)
    # Bids heavier than asks at top 5 → raw_ofi > 0
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.raw_ofi > 0


def test_aggressive_buy_pct_above_half():
    snap = _make_snapshot(n_candles=25, n_trades=60)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.aggressive_buy_pct > 0.5


def test_bandwidth_is_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.bandwidth > 0


def test_bandwidth_percentile_in_range():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert 0.0 <= f.bandwidth_percentile <= 100.0


def test_spread_bps_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.spread_bps > 0


def test_atr_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.atr_14 > 0


def test_std_helper():
    assert abs(_std([1.0, 2.0, 3.0, 4.0, 5.0]) - 1.4142135) < 1e-5


def test_percentile_rank_helper():
    values = list(range(100))
    assert _percentile_rank(50.0, deque(values)) == 50.0
    assert _percentile_rank(0.0, deque(values)) == 0.0
    assert _percentile_rank(99.0, deque(values)) == 99.0


def test_feature_engine_class_exists():
    fe = FeatureEngine()
    assert fe is not None


# ── Trend EMA (higher-timeframe trend proxy) ───────────────────────────────────

def _rising_snapshot(n_candles: int, start_price: float = 100_000.0, step: float = 10.0) -> MarketSnapshot:
    """Build a snapshot whose candles_3m form a clean, steady uptrend."""
    candles: deque = deque(maxlen=500)
    for i in range(n_candles):
        price = start_price + i * step
        candles.append(Candle(ts=i * 180, open=price, high=price + 5,
                               low=price - 5, close=price, volume=1.0))
    trades: deque = deque(maxlen=500)
    bids = [(price - i * 10, 2.0) for i in range(20)]
    asks = [(price + 10 + i * 10, 2.0) for i in range(20)]
    return MarketSnapshot(
        timestamp=1_000_000.0, received_at=1.0,
        best_bid=price, best_ask=price + 10, mid_price=price + 5, mark_price=price + 5,
        index_price=price, funding_rate=0.0, next_funding_ts=9_999_999,
        open_interest=5_000_000.0, open_interest_change=0.0,
        bids=bids, asks=asks, last_trades=trades, candles_3m=candles,
        equity=500.0, margin_used=50.0, unrealized_pnl=0.0, realized_pnl_today=0.0,
        is_stale=False,
    )


def test_trend_ema_present_and_positive():
    snap = _rising_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.trend_ema > 0


def test_trend_ema_seeds_within_recent_price_range():
    """First compute (no prior state) should seed near the available closes,
    not at zero or an arbitrary default."""
    snap = _rising_snapshot(n_candles=25, start_price=100_000.0, step=10.0)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    closes = [c.close for c in snap.candles_3m]
    assert min(closes) <= f.trend_ema <= max(closes)


def test_trend_ema_lags_below_price_in_sustained_uptrend():
    """A slow EMA must sit below the current close during a steady uptrend
    (it's a lagging smoother) — this is what makes it usable as a trend filter:
    price > trend_ema signals an established uptrend."""
    fs = FeatureStore()
    snap = _rising_snapshot(n_candles=25, start_price=100_000.0, step=50.0)
    f = None
    # Feed many additional rising bars so the EMA has time to develop lag.
    candles = list(snap.candles_3m)
    for i in range(25, 120):
        price = 100_000.0 + i * 50.0
        candles.append(Candle(ts=i * 180, open=price, high=price + 5,
                               low=price - 5, close=price, volume=1.0))
        snap.candles_3m = deque(candles, maxlen=500)
        f = fs.compute(snap)
    assert f is not None
    assert f.trend_ema < candles[-1].close


def test_trend_ema_updates_once_per_new_bar_not_per_tick():
    """Repeated compute() calls within the SAME bar (unchanged last candle ts)
    must not re-advance the EMA — matches the existing ATR/bandwidth/volume
    once-per-bar update discipline."""
    fs = FeatureStore()
    snap = _rising_snapshot(n_candles=25)
    f1 = fs.compute(snap)
    f2 = fs.compute(snap)  # same snapshot, same last candle ts
    assert f1 is not None and f2 is not None
    assert f1.trend_ema == f2.trend_ema


def test_vwap_computed():
    from feature_store import FeatureEngine
    from datetime import datetime, timezone
    snap = _make_snapshot(n_candles=25)
    snap.last_trades = deque(maxlen=500)  # empty deque — no new trades
    fe = FeatureEngine()
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    fe._vwap_cum_pv = 201_000.0
    fe._vwap_cum_vol = 2.0
    fe._vwap_reset_date = today
    result = fe.compute(snap)
    assert result is not None
    assert abs(result.vwap - 100_500.0) < 1.0


def test_poc_price_is_float():
    from feature_store import FeatureEngine
    snap = _make_snapshot(n_candles=25)
    fe = FeatureEngine()
    result = fe.compute(snap)
    assert result is not None
    assert isinstance(result.poc_price, float)


def test_feature_engine_get_state_restore_state_roundtrip():
    from feature_store import FeatureEngine
    from collections import deque

    fe = FeatureEngine()
    fe._prev_atr = 182.4
    fe._bandwidth_history = deque([0.021, 0.019], maxlen=500)
    fe._volume_history = deque([1.2, 0.8], maxlen=500)
    fe._atr_history = deque([180.1, 181.3], maxlen=500)
    fe._last_candle_ts = 1720476000

    state = fe.get_state()
    assert state["atr_value"] == 182.4
    assert state["bandwidth_history"] == [0.021, 0.019]
    assert state["last_candle_ts"] == 1720476000

    fe2 = FeatureEngine()
    fe2.restore_state(state)
    assert fe2._prev_atr == 182.4
    assert list(fe2._bandwidth_history) == [0.021, 0.019]
    assert list(fe2._volume_history) == [1.2, 0.8]
    assert list(fe2._atr_history) == [180.1, 181.3]
    assert fe2._last_candle_ts == 1720476000


def test_feature_engine_restore_state_preserves_maxlen():
    from feature_store import FeatureEngine

    fe = FeatureEngine()
    state = {
        "atr_value": None,
        "bandwidth_history": list(range(10)),
        "volume_history": list(range(10)),
        "atr_history": list(range(10)),
        "last_candle_ts": 0,
    }
    fe.restore_state(state)
    assert fe._bandwidth_history.maxlen == 500
    assert fe._volume_history.maxlen == 500
    assert fe._atr_history.maxlen == 500


def test_feature_engine_get_state_returns_lists_not_deques():
    from feature_store import FeatureEngine
    import json

    fe = FeatureEngine()
    fe._prev_atr = 100.0
    state = fe.get_state()
    # Must be JSON-serialisable (list, not deque)
    serialised = json.dumps(state)
    assert serialised  # no TypeError
    assert isinstance(state["bandwidth_history"], list)


# ── VWAP freeze regression (trades_total counter) ─────────────────────────────
# last_trades is a deque(maxlen=500): once saturated, len() stops changing and the
# old count-based slicing saw zero "new" trades forever, freezing VWAP/POC.

import pytest
from models import Trade as _Trade


def test_vwap_updates_after_trade_deque_saturation():
    snap = _make_snapshot(n_candles=25, n_trades=500)   # deque full (maxlen=500)
    snap.trades_total = 500
    fe = FeatureEngine()
    f1 = fe.compute(snap)
    assert f1.vwap == pytest.approx(100_000.0)

    # 100 new trades at a different price; deque evicts 100 old, len() stays 500
    for i in range(100):
        snap.last_trades.append(
            _Trade(price=110_000.0, size=0.5, direction="buy", ts=600_000 + i))
        snap.trades_total += 1

    f2 = fe.compute(snap)
    expected = (500 * 0.5 * 100_000.0 + 100 * 0.5 * 110_000.0) / (600 * 0.5)
    assert f2.vwap == pytest.approx(expected), "VWAP froze after deque saturation"


def test_vwap_does_not_double_count_without_new_trades():
    snap = _make_snapshot(n_candles=25, n_trades=500)
    snap.trades_total = 500
    fe = FeatureEngine()
    f1 = fe.compute(snap)
    f2 = fe.compute(snap)   # no new trades between computes
    assert f2.vwap == pytest.approx(f1.vwap)
    assert fe._vwap_cum_vol == pytest.approx(500 * 0.5)


def test_vwap_fallback_when_counter_not_maintained():
    """Snapshots that never set trades_total (test/replay harnesses) still process
    the deque contents on first compute."""
    snap = _make_snapshot(n_candles=25, n_trades=50)    # trades_total left at 0
    fe = FeatureEngine()
    f = fe.compute(snap)
    assert f.vwap == pytest.approx(100_000.0)

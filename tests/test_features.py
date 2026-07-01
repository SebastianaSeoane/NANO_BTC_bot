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


def test_vwap_computed():
    from feature_store import FeatureEngine
    snap = _make_snapshot(n_candles=25)
    # Add some trades with known prices and sizes
    from models import Trade
    from collections import deque
    trades = deque(maxlen=500)
    trades.append(Trade(price=100_000.0, size=1.0, direction='buy', ts=1000))
    trades.append(Trade(price=101_000.0, size=1.0, direction='buy', ts=2000))
    snap.last_trades = trades
    fe = FeatureEngine()
    # Prime VWAP with those trades
    fe._vwap_cum_pv = 100_000.0 + 101_000.0
    fe._vwap_cum_vol = 2.0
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

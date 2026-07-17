# tests/test_trend_scalp.py
from trend_scalp import TrendScalpStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=120.0, queue_imbalance=0.15,
        book_pressure=0.2, bid_ask_ratio=1.3,
        buyer_vol=400.0, seller_vol=200.0, delta_vol=200.0,
        aggressive_buy_pct=0.70, aggressive_sell_pct=0.30,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=65.0,
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=101_500.0,
        funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=5_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
        trend_ema=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    assert TrendScalpStrategy().strategy_id == "trend_scalp"


def test_fires_when_all_gates_pass_and_trend_ema_warmed_up():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert result.strategy_id == "trend_scalp"


def test_low_bandwidth_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(bandwidth_percentile=8.0))
    assert result is None


def test_low_atr_percentile_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(atr_percentile=20.0))
    assert result is None


def test_low_volume_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(volume_percentile=30.0))
    assert result is None


def test_zero_trend_ema_blocks_signal():
    """trend_ema == 0.0 means the field isn't warmed up yet -- must not guess
    a direction from it."""
    result = TrendScalpStrategy().analyse(_features(trend_ema=0.0))
    assert result is None


def test_long_direction_when_price_above_trend_ema():
    result = TrendScalpStrategy().analyse(_features(mark_price=101_500.0, trend_ema=100_000.0))
    assert result is not None
    assert result.direction == "long"


def test_short_direction_when_price_below_trend_ema():
    result = TrendScalpStrategy().analyse(_features(mark_price=98_500.0, trend_ema=100_000.0))
    assert result is not None
    assert result.direction == "short"


def test_stop_distance_is_atr_times_18():
    result = TrendScalpStrategy().analyse(_features(atr_14=300.0))
    assert result is not None
    assert abs(result.stop_distance - 300.0 * 18.0) < 0.001


def test_tp1_and_tp2_atr_mult_are_3_24():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert abs(result.tp1_atr_mult - 3.24) < 0.001
    assert abs(result.tp2_atr_mult - 3.24) < 0.001


def test_confidence_is_fixed_at_70():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert result.confidence == 70.0

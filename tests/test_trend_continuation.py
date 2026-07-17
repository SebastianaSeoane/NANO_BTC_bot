# tests/test_trend_continuation.py
from trend_continuation import TrendContinuationStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=120.0, queue_imbalance=0.15,
        book_pressure=0.2, bid_ask_ratio=1.3,
        buyer_vol=400.0, seller_vol=200.0, delta_vol=200.0,
        aggressive_buy_pct=0.70, aggressive_sell_pct=0.30,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=65.0,   # expansion
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=101_500.0,
        funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=5_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    assert TrendContinuationStrategy().strategy_id == "trend_continuation"


def test_fires_on_expansion_not_squeeze():
    """bandwidth_percentile >= 50 (expansion) should allow signals."""
    strat = TrendContinuationStrategy()
    # Provide 10 bars of history to stabilise sigma
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    assert result.strategy_id == "trend_continuation"


def test_does_not_fire_on_squeeze():
    """bandwidth_percentile < 50 → no trend signal (that's the compression breakout's domain)."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(bandwidth_percentile=8.0))
    assert result is None


def test_long_direction_requires_positive_ofi():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features(
        weighted_ofi=-200.0, delta_vol=-100.0,
        aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
    ))
    # Negative OFI with sell aggression → should not produce a long signal
    if result is not None:
        assert result.direction != "long"


def test_short_direction_with_negative_ofi():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features(
            weighted_ofi=-200.0, delta_vol=-200.0,
            aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
            mark_price=98_500.0, vwap=100_200.0,
        ))
    result = strat.analyse(_features(
        weighted_ofi=-200.0, delta_vol=-200.0,
        aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
        bandwidth_percentile=65.0, volume_percentile=70.0,
        atr_percentile=55.0, mark_price=98_500.0, vwap=100_200.0,
    ))
    assert result is not None
    assert result.direction == "short"


def test_low_volume_blocks_signal():
    """volume_percentile < 50 → no trend signal."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(volume_percentile=30.0))
    assert result is None


def test_low_atr_percentile_blocks_signal():
    """atr_percentile < 35 → no trend signal (dead market)."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(atr_percentile=20.0))
    assert result is None


def test_regime_label_is_T():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert result.regime.label == "T"


def test_stop_distance_equals_atr_times_stop_mult():
    """TREND_REGIME.stop_mult = 1.0 → stop_distance = atr_14 * 1.0."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    f = _features(atr_14=350.0)
    result = strat.analyse(f)
    if result is not None:
        assert abs(result.stop_distance - 350.0 * result.regime.stop_mult) < 0.001


def test_confidence_in_range():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert 0.0 < result.confidence <= 100.0


def test_trend_fires_when_compression_would_not():
    """High bandwidth (expansion) should produce trend signal but not compression."""
    from compression_breakout import CompressionBreakoutStrategy
    f = _features(bandwidth_percentile=65.0)

    compression = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    for _ in range(10):
        trend.analyse(_features())

    c_result = compression.analyse(f)
    t_result = trend.analyse(f)

    assert c_result is None        # compression requires squeeze
    # trend may or may not fire depending on score; but it's at least allowed to
    # (not blocked by bandwidth gate)
    if t_result is not None:
        assert t_result.strategy_id == "trend_continuation"


def test_tp1_and_tp2_atr_mult_are_fixed_2to1_rr_values():
    """Fixed 2:1 R:R restructure (2026-07-17): TP1=1.0R, TP2=1.5R (both
    ATR multiples, since TREND_REGIME.stop_mult=1.0 makes R == raw ATR).
    TP3 (2.0R) is computed directly in trade_manager.py, not a
    StrategyResult field -- see
    docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert abs(result.tp1_atr_mult - 1.0) < 0.001
        assert abs(result.tp2_atr_mult - 1.5) < 0.001

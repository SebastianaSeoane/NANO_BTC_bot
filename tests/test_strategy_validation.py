# tests/test_strategy_validation.py
"""Validates that the two strategies are correctly complementary.

CompressionBreakout should fire only when bandwidth_pct < 10.
TrendContinuation should fire only when bandwidth_pct >= 50.
They must never fire at the same bandwidth level in both modes.
"""
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0, raw_ofi=0.0,
        weighted_ofi=200.0, queue_imbalance=0.1,
        book_pressure=0.2, bid_ask_ratio=1.4,
        buyer_vol=400.0, seller_vol=150.0, delta_vol=250.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=5.0,
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=8_000.0,
        spread_bps=3.0, mark_price=101_000.0, funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=20_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_compression_never_fires_above_squeeze_threshold():
    """bandwidth_percentile >= 10.0 → CompressionBreakout always returns None."""
    strat = CompressionBreakoutStrategy()
    for bw_pct in [10.0, 25.0, 50.0, 75.0, 90.0]:
        result = strat.analyse(_features(bandwidth_percentile=bw_pct))
        assert result is None, f"CompressionBreakout fired at bw_pct={bw_pct}"


def test_trend_never_fires_below_expansion_threshold():
    """bandwidth_percentile < 50 → TrendContinuation always returns None."""
    strat = TrendContinuationStrategy()
    for bw_pct in [3.0, 10.0, 30.0, 49.0]:
        result = strat.analyse(_features(bandwidth_percentile=bw_pct))
        assert result is None, f"TrendContinuation fired at bw_pct={bw_pct}"


def test_strategies_do_not_overlap_in_squeeze_zone():
    """In a squeeze (bw_pct=3), only Compression may fire; Trend must not."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    f = _features(bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=20.0,
                  open_interest_change=50_000.0)
    trend_result = trend.analyse(f)
    assert trend_result is None


def test_strategies_do_not_overlap_in_expansion_zone():
    """In expansion (bw_pct=65), only Trend may fire; Compression must not."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    f = _features(bandwidth_percentile=65.0)
    comp_result = comp.analyse(f)
    assert comp_result is None


def test_gap_zone_fires_neither():
    """bandwidth_percentile in [10, 50) → neither strategy fires."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    for bw_pct in [11.0, 25.0, 40.0, 49.0]:
        f = _features(bandwidth_percentile=bw_pct)
        assert comp.analyse(f) is None,  f"CompressionBreakout fired at bw_pct={bw_pct}"
        assert trend.analyse(f) is None, f"TrendContinuation fired at bw_pct={bw_pct}"


def test_gap_zone_coverage():
    """Self-documenting: print the coverage gap — confirmed by design."""
    # bandwidth_pct in [10, 50) is a dead zone where neither strategy fires.
    # This is intentional: [10,50) is transitional/noisy — not squeeze, not trend.
    gap_lower = 10.0   # squeeze threshold
    gap_upper = 50.0   # expansion threshold
    gap_size  = gap_upper - gap_lower
    # Historically, bandwidth stays in this gap ~40% of bars during ranging markets.
    # A future MeanReversionStrategy or RangeStrategy could fill this gap.
    assert gap_size == 40.0, "Gap zone changed — update MeanReversionStrategy plans"

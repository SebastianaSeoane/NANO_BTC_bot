# tests/test_compression_breakout.py
import pytest
import compression_breakout as _cb_module
from compression_breakout import CompressionBreakoutStrategy
from strategy_base import StrategyResult
from models import FeatureSnapshot


# Tests verify strategy logic independent of the runtime suspension flag.
@pytest.fixture(autouse=True)
def _unsuspend(monkeypatch):
    monkeypatch.setattr(_cb_module, "_SUSPENDED", False)


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.001, bandwidth_percentile=3.0,   # squeeze
        atr_14=200.0, atr_percentile=20.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    strat = CompressionBreakoutStrategy()
    assert strat.strategy_id == "compression_breakout"


def test_no_squeeze_returns_none():
    """bandwidth_percentile >= 10.0 → no signal regardless of scores."""
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(bandwidth_percentile=15.0))
    assert result is None


def test_squeeze_active_score_below_threshold_returns_none():
    """bandwidth_percentile < 10 but scores below threshold → None."""
    strat = CompressionBreakoutStrategy()
    # All scores will be low due to: neutral OFI, neutral aggression, small bandwidth
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=0.0, delta_vol=0.0,
        aggressive_buy_pct=0.50, aggressive_sell_pct=0.50,
        open_interest_change=-10_000.0,
    ))
    assert result is None


def test_squeeze_with_strong_long_signal_returns_result():
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "long"
    assert result.strategy_id == "compression_breakout"
    assert 0.0 < result.confidence <= 100.0
    assert result.stop_distance > 0


def test_squeeze_with_strong_short_signal_returns_result():
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=-200.0, delta_vol=-300.0,
        aggressive_buy_pct=0.20, aggressive_sell_pct=0.80,
        funding_rate=0.0002, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "short"
    assert result.strategy_id == "compression_breakout"


def test_long_conditions_fail_returns_none():
    """Score passes threshold but OFI is negative → long conditions fail → None."""
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=-50.0, delta_vol=-100.0,   # negative OFI
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        open_interest_change=50_000.0,
    ))
    # With negative OFI the short score may qualify; if long was chosen it's blocked
    # Either None (both fail) or short direction — never long with negative OFI
    if result is not None:
        assert result.direction != "long"


def test_stop_distance_equals_atr_times_stop_mult():
    """Verify stop_distance = atr_14 * regime.stop_mult."""
    strat = CompressionBreakoutStrategy()
    atr = 250.0
    result = strat.analyse(_features(
        bandwidth_percentile=3.0, atr_14=atr, atr_percentile=20.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    expected_stop = atr * result.regime.stop_mult
    assert abs(result.stop_distance - expected_stop) < 0.001


def test_tp_multipliers_match_trend_continuations_fixed_rr():
    """2026-07-18: compression_breakout now shares trend_continuation's
    fixed 1.0R/1.5R (TP3=2.0R computed in trade_manager.py) exit structure."""
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.tp1_atr_mult == 1.0
    assert result.tp2_atr_mult == 1.5


def test_no_funding_does_not_block_long():
    """has_funding=False: positive funding_rate must not block a valid long signal."""
    strat = CompressionBreakoutStrategy(has_funding=False)
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=0.0005,           # would block long if has_funding=True
        open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "long"

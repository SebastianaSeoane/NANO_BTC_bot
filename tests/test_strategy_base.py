from unittest.mock import MagicMock
from strategy_base import BaseStrategy, RouterResult, StrategyResult
from models import FeatureSnapshot, Regime


def _regime() -> Regime:
    return Regime(label="A", stop_mult=1.0, trail_mult=1.5, score_threshold=82.0, urgency_mult=0.5)


def _features() -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=0.0, weighted_ofi=0.0,
        queue_imbalance=0.0, book_pressure=0.0, bid_ask_ratio=1.0,
        buyer_vol=0.0, seller_vol=0.0, delta_vol=0.0,
        aggressive_buy_pct=0.5, aggressive_sell_pct=0.5,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=5.0,
        atr_14=200.0, atr_percentile=20.0, realized_vol_20=0.5,
        volume_percentile=60.0, top5_bid_depth_usd=8_000.0,
        top5_ask_depth_usd=7_000.0, spread_bps=3.0,
        mark_price=100_000.0, funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )


def test_strategy_result_fields():
    sr = StrategyResult(
        strategy_id="test", direction="long", confidence=85.0,
        stop_distance=200.0, tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=_features(),
    )
    assert sr.strategy_id == "test"
    assert sr.direction == "long"
    assert sr.confidence == 85.0
    assert sr.diagnostic == {}


def test_router_result_no_candidates():
    f = _features()
    rr = RouterResult(timestamp=1_000_000.0, selected=None, candidates=[], features=f)
    assert rr.selected is None
    assert rr.candidates == []


def test_router_result_with_selected():
    f = _features()
    sr = StrategyResult(
        strategy_id="compression_breakout", direction="short", confidence=88.0,
        stop_distance=200.0, tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=f,
    )
    rr = RouterResult(timestamp=f.timestamp, selected=sr, candidates=[sr], features=f)
    assert rr.selected is sr
    assert len(rr.candidates) == 1


def test_base_strategy_is_abstract():
    import inspect
    assert inspect.isabstract(BaseStrategy)


def test_signal_has_strategy_id():
    from models import Signal, ResearchResult
    sig = Signal(
        timestamp=0.0, direction="long", score=85.0,
        regime=_regime(), features=_features(),
        research=None, rejection_reason=None,
    )
    assert sig.strategy_id == ""


def test_trade_stats_has_strategy_id():
    from models import TradeStats
    ts = TradeStats(
        direction="long", entry=100_000.0, exit=101_000.0,
        contracts=10, pnl=100.0, slippage_bps=0.0,
        duration_s=300.0, fsm_exit_state=3, ts=1_000_000.0,
    )
    assert ts.strategy_id == ""

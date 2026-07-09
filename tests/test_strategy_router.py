# tests/test_strategy_router.py
from unittest.mock import MagicMock
from strategy_base import BaseStrategy, RouterResult, StrategyResult
from strategy_router import StrategyRouter
from models import FeatureSnapshot, Regime


def _regime(label="A") -> Regime:
    m = {"A": (1.0, 1.5, 82.0, 0.5), "T": (1.0, 1.5, 70.0, 1.0)}
    sm, tm, thr, um = m[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm,
                  score_threshold=thr, urgency_mult=um)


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
        open_interest=5_000_000.0, open_interest_change=0.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )


def _mock_strategy(strategy_id: str, result: StrategyResult | None) -> BaseStrategy:
    strat = MagicMock(spec=BaseStrategy)
    strat.strategy_id = strategy_id
    strat.analyse.return_value = result
    return strat


def _mock_result(strategy_id: str, confidence: float, direction: str = "long") -> StrategyResult:
    return StrategyResult(
        strategy_id=strategy_id, direction=direction,
        confidence=confidence, stop_distance=200.0,
        tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=_features(),
    )


def test_no_strategies_returns_empty_router_result():
    router = StrategyRouter([])
    f = _features()
    result = router.evaluate_all(f)
    assert isinstance(result, RouterResult)
    assert result.selected is None
    assert result.candidates == []
    assert result.features is f


def test_single_strategy_fires_is_selected():
    sr = _mock_result("compression_breakout", 88.0)
    strat = _mock_strategy("compression_breakout", sr)
    router = StrategyRouter([strat])
    result = router.evaluate_all(_features())
    assert result.selected is sr
    assert len(result.candidates) == 1


def test_single_strategy_returns_none_gives_no_selected():
    strat = _mock_strategy("compression_breakout", None)
    router = StrategyRouter([strat])
    result = router.evaluate_all(_features())
    assert result.selected is None
    assert result.candidates == []


def test_highest_confidence_wins_when_multiple_strategies_fire():
    sr_low  = _mock_result("compression_breakout", 72.0)
    sr_high = _mock_result("trend_continuation",   88.0)
    strat_a = _mock_strategy("compression_breakout", sr_low)
    strat_b = _mock_strategy("trend_continuation",  sr_high)
    router = StrategyRouter([strat_a, strat_b])
    result = router.evaluate_all(_features())
    assert result.selected is sr_high
    assert len(result.candidates) == 2


def test_all_strategies_evaluated():
    """Router calls analyse() on every registered strategy."""
    strats = [_mock_strategy(f"s{i}", None) for i in range(3)]
    router = StrategyRouter(strats)
    router.evaluate_all(_features())
    for s in strats:
        s.analyse.assert_called_once()


def test_router_result_timestamp_matches_features():
    sr = _mock_result("compression_breakout", 85.0)
    strat = _mock_strategy("compression_breakout", sr)
    router = StrategyRouter([strat])
    f = _features()
    result = router.evaluate_all(f)
    assert result.timestamp == f.timestamp


def test_candidates_excludes_none_returning_strategies():
    sr = _mock_result("trend_continuation", 75.0)
    strat_a = _mock_strategy("compression_breakout", None)
    strat_b = _mock_strategy("trend_continuation", sr)
    router = StrategyRouter([strat_a, strat_b])
    result = router.evaluate_all(_features())
    candidate_ids = [c.strategy_id for c in result.candidates]
    assert "compression_breakout" not in candidate_ids
    assert "trend_continuation" in candidate_ids


def test_exception_in_strategy_is_treated_as_none():
    strat = MagicMock(spec=BaseStrategy)
    strat.strategy_id = "bad_strategy"
    strat.analyse.side_effect = RuntimeError("boom")
    router = StrategyRouter([strat])
    result = router.evaluate_all(_features())
    assert result.selected is None
    assert result.candidates == []

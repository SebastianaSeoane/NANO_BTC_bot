from models import FeatureSnapshot
from research import ResearchEngine


def _make_features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0,
        atr_14=200.0, atr_percentile=20.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_regime_a_low_atr_low_bw():
    f = _make_features(atr_percentile=20.0, bandwidth_percentile=20.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'A'
    assert result.regime.stop_mult == 1.0
    assert result.regime.score_threshold == 90.0


def test_regime_c_high_atr():
    f = _make_features(atr_percentile=80.0, bandwidth_percentile=30.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'C'
    assert result.regime.stop_mult == 2.0
    assert result.regime.score_threshold == 80.0


def test_regime_b_normal():
    f = _make_features(atr_percentile=50.0, bandwidth_percentile=50.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'B'
    assert result.regime.stop_mult == 1.5
    assert result.regime.score_threshold == 85.0


def test_squeeze_active_below_5_pct():
    f = _make_features(bandwidth_percentile=3.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.squeeze_active is True


def test_squeeze_inactive_above_5_pct():
    f = _make_features(bandwidth_percentile=10.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.squeeze_active is False


def test_scores_in_range():
    f = _make_features()
    re = ResearchEngine()
    result = re.analyse(f)
    assert 0.0 <= result.long_score <= 100.0
    assert 0.0 <= result.short_score <= 100.0


def test_long_score_higher_with_buyer_dominance():
    f = _make_features(aggressive_buy_pct=0.9, aggressive_sell_pct=0.1,
                       weighted_ofi=500.0, delta_vol=400.0,
                       funding_rate=-0.0001, open_interest_change=50_000.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.long_score > result.short_score


def test_short_score_higher_with_seller_dominance():
    f = _make_features(aggressive_buy_pct=0.1, aggressive_sell_pct=0.9,
                       weighted_ofi=-500.0, delta_vol=-400.0,
                       funding_rate=0.0002, open_interest_change=50_000.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.short_score > result.long_score


def test_funding_score_neutral_when_no_funding():
    """When has_funding=False, funding_alignment contributes 50.0 (neutral) not 0 or 100."""
    # Build a feature with a positive funding rate that would score 0 for long
    # when has_funding=True, but should score 50 when has_funding=False
    f = _make_features(funding_rate=0.0005)  # positive → would block long funding score
    engine_with_funding    = ResearchEngine(has_funding=True)
    engine_without_funding = ResearchEngine(has_funding=False)

    result_with    = engine_with_funding.analyse(f)
    result_without = engine_without_funding.analyse(f)

    # With funding: long score is penalised by positive funding (fund_score=0)
    # Without funding: fund_score=50 (neutral), so long score is higher
    assert result_without.long_score > result_with.long_score

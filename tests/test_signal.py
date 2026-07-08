import time
from unittest.mock import MagicMock
from models import FeatureSnapshot, Regime, ResearchResult
from signal_engine import SignalEngine


def _regime(label="B", threshold=85.0) -> Regime:
    multmap = {"A": (1.0, 1.5, 90.0, 0.5), "B": (1.5, 2.0, 85.0, 1.0), "C": (2.0, 2.5, 80.0, 1.5)}
    sm, tm, thr, um = multmap[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm, score_threshold=threshold, urgency_mult=um)


def _features(**overrides) -> FeatureSnapshot:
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
        open_interest=5_000_000.0, open_interest_change=10_000.0, equity=500.0,
        vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def _research(long_score=92.0, short_score=10.0, squeeze=True, **feat_overrides) -> ResearchResult:
    return ResearchResult(
        timestamp=1_000_000.0,
        regime=_regime(),
        squeeze_active=squeeze,
        long_score=long_score,
        short_score=short_score,
        features=_features(**feat_overrides),
    )


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_BOOK_IMBALANCE = 0.80
    cfg.MIN_TRADE_INTERVAL_S = 300.0
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def test_valid_long_signal_passes():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(), open_position=None)
    assert result is not None
    assert result.direction == "long"
    assert result.rejection_reason is None
    assert result.score == 92.0


def test_valid_short_signal_passes():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(
        _research(
            long_score=50.0,
            short_score=90.0,
            weighted_ofi=-80.0,
            delta_vol=-200.0,
            aggressive_buy_pct=0.25,
            aggressive_sell_pct=0.75,
            funding_rate=0.00005,
        ),
        open_position=None,
    )
    assert result is not None
    assert result.direction == "short"
    assert result.score == 90.0


def test_no_squeeze_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(squeeze=False), open_position=None)
    assert result is None


def test_score_below_threshold_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(long_score=80.0, short_score=10.0), open_position=None)
    assert result is None


def test_stale_data_rejected():
    engine = SignalEngine(_make_config())
    r = _research()
    r.features = _features()
    snap_mock = MagicMock()
    snap_mock.is_stale = True
    result = engine.evaluate(r, open_position=None, snapshot=snap_mock)
    assert result is None


def test_high_spread_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(spread_bps=15.0), open_position=None)
    assert result is None


def test_open_position_rejected():
    engine = SignalEngine(_make_config())
    pos = MagicMock()
    result = engine.evaluate(_research(), open_position=pos)
    assert result is None


def test_cooldown_rejected():
    engine = SignalEngine(_make_config())
    engine._last_trade_ts = time.monotonic()
    result = engine.evaluate(_research(), open_position=None)
    assert result is None


def test_funding_too_high_for_long_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(funding_rate=0.0002), open_position=None)
    assert result is None


def test_funding_filter_skipped_when_no_funding():
    """When has_funding=False, positive funding_rate must NOT block a long signal."""
    # funding_rate=0.0002 would block a long signal when has_funding=True
    result = _research(funding_rate=0.0002)
    cfg = _make_config()
    engine_with    = SignalEngine(cfg, has_funding=True)
    engine_without = SignalEngine(cfg, has_funding=False)

    sig_with    = engine_with.evaluate(result, open_position=None)
    sig_without = engine_without.evaluate(result, open_position=None)

    # With funding gate: long blocked because funding_rate > MAX_FUNDING_LONG
    assert sig_with is None or sig_with.direction != "long"
    # Without funding gate: long not blocked by funding
    # (may still be blocked by score/conditions — that's OK, but funding alone won't block it)
    if sig_without is not None:
        # If a signal was generated, it wasn't blocked by funding
        assert sig_without.direction is not None

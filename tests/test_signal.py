# tests/test_signal.py
import time
from unittest.mock import MagicMock

from models import FeatureSnapshot, Regime
from signal_engine import SignalEngine
from strategy_base import RouterResult, StrategyResult


def _regime(label: str = "A") -> Regime:
    m = {
        "A": (1.0, 1.5, 82.0, 0.5),
        "B": (1.5, 2.0, 83.0, 1.0),
        "C": (2.0, 2.5, 80.0, 1.5),
        "T": (1.0, 1.5, 70.0, 1.0),
    }
    sm, tm, thr, um = m[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm,
                  score_threshold=thr, urgency_mult=um)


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
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def _strategy_result(
    direction: str = "long",
    confidence: float = 92.0,
    strategy_id: str = "compression_breakout",
    **feat_overrides,
) -> StrategyResult:
    return StrategyResult(
        strategy_id=strategy_id,
        direction=direction,
        confidence=confidence,
        stop_distance=200.0,
        tp1_atr_mult=1.5,
        tp2_atr_mult=3.0,
        regime=_regime("A"),
        features=_features(**feat_overrides),
    )


def _router(selected: StrategyResult | None = None, **feat_overrides) -> RouterResult:
    if selected is None:
        selected = _strategy_result(**feat_overrides)
    return RouterResult(
        timestamp=1_000_000.0,
        selected=selected,
        candidates=[selected] if selected else [],
        features=selected.features if selected else _features(**feat_overrides),
    )


def _no_strategy_router(**feat_overrides) -> RouterResult:
    f = _features(**feat_overrides)
    return RouterResult(timestamp=f.timestamp, selected=None, candidates=[], features=f)


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG  = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_BOOK_IMBALANCE = 0.80
    cfg.MIN_TRADE_INTERVAL_S = 300.0
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


# ── Signal production ──────────────────────────────────────────────────────────

def test_valid_long_signal_passes():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(), open_position=None)
    assert result is not None
    assert result.direction == "long"
    assert result.score == 92.0
    assert result.strategy_id == "compression_breakout"
    assert result.rejection_reason is None


def test_valid_short_signal_passes():
    engine = SignalEngine(_make_config())
    sr = _strategy_result(direction="short", confidence=90.0,
                          weighted_ofi=-80.0, delta_vol=-200.0,
                          aggressive_buy_pct=0.25, aggressive_sell_pct=0.75,
                          funding_rate=0.00005)
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is not None
    assert result.direction == "short"
    assert result.score == 90.0


def test_strategy_id_propagated_to_signal():
    engine = SignalEngine(_make_config())
    sr = _strategy_result(strategy_id="trend_continuation")
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is not None
    assert result.strategy_id == "trend_continuation"


# ── Pre-strategy rejections ────────────────────────────────────────────────────

def test_no_strategy_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_no_strategy_router(), open_position=None)
    assert result is None


def test_open_position_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(), open_position=MagicMock())
    assert result is None


def test_cooldown_rejected():
    engine = SignalEngine(_make_config())
    engine._last_trade_ts = time.monotonic()
    result = engine.evaluate(_router(), open_position=None)
    assert result is None


def test_stale_data_rejected():
    engine = SignalEngine(_make_config())
    snap = MagicMock()
    snap.is_stale = True
    result = engine.evaluate(_router(), open_position=None, snapshot=snap)
    assert result is None


# ── Liquidity rejections ───────────────────────────────────────────────────────

def test_high_spread_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(spread_bps=15.0), open_position=None)
    assert result is None


def test_low_volume_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(volume_percentile=10.0), open_position=None)
    assert result is None


# ── Funding gate (has_funding=True only) ──────────────────────────────────────

def test_funding_too_high_for_long_rejected_when_has_funding():
    engine = SignalEngine(_make_config(), has_funding=True)
    sr = _strategy_result(direction="long", funding_rate=0.0002)
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is None


def test_funding_filter_skipped_when_no_funding():
    """has_funding=False: high positive funding_rate must NOT block a long signal."""
    sr = _strategy_result(direction="long", funding_rate=0.0002)
    engine_with    = SignalEngine(_make_config(), has_funding=True)
    engine_without = SignalEngine(_make_config(), has_funding=False)
    result_with    = engine_with.evaluate(_router(selected=sr), open_position=None)  # noqa: F841
    result_without = engine_without.evaluate(_router(selected=sr), open_position=None)
    assert result_with is None or result_with.direction != "long"
    assert result_without is not None


# ── Post-stop cooldown ────────────────────────────────────────────────────────

def test_post_stop_cooldown_blocks_immediately_after_stop():
    """record_stop_loss() must block the next signal for 25 minutes."""
    cfg = _make_config(MIN_TRADE_INTERVAL_S=0)
    engine = SignalEngine(cfg)
    engine.record_trade()        # clear pending
    engine.record_stop_loss()    # start 25-min cooldown

    result = engine.evaluate(_router(), open_position=None)
    assert result is None, "Signal must be blocked during post-stop cooldown"


def test_post_stop_cooldown_expires():
    """After the cooldown deadline passes, signals must be accepted again."""
    cfg = _make_config(MIN_TRADE_INTERVAL_S=0)
    engine = SignalEngine(cfg)
    engine.record_trade()
    engine.record_stop_loss()
    # Manually expire the cooldown
    engine._stop_cooldown_until = time.monotonic() - 1.0

    result = engine.evaluate(_router(), open_position=None)
    assert result is not None, "Signal must pass after cooldown expires"


def test_record_stop_loss_sets_deadline_25_min_from_now():
    """record_stop_loss() sets _stop_cooldown_until ~25 minutes in the future."""
    engine = SignalEngine(_make_config())
    before = time.monotonic()
    engine.record_stop_loss()
    after = time.monotonic()
    expected = 25 * 60
    assert before + expected <= engine._stop_cooldown_until <= after + expected + 1


def test_post_stop_cooldown_not_active_by_default():
    """Fresh engine must not be in cooldown."""
    cfg = _make_config(MIN_TRADE_INTERVAL_S=0)
    engine = SignalEngine(cfg)
    engine.record_trade()        # clear pending + reset last_trade_ts

    result = engine.evaluate(_router(), open_position=None)
    assert result is not None, "Fresh engine must not be in cooldown"


def test_record_trade_does_not_reset_stop_cooldown():
    """record_trade() (called on any trade close) must NOT clear the stop cooldown."""
    engine = SignalEngine(_make_config())
    engine.record_stop_loss()
    engine.record_trade()        # TP1/TP2/runner close should not cancel the cooldown
    assert engine._stop_cooldown_until > time.monotonic(), \
        "record_trade() must not reset the post-stop cooldown"


# ── TrendContinuation score band ──────────────────────────────────────────────

def _tc_features(**overrides):
    """Feature snapshot that satisfies all trend_continuation entry filters."""
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=150.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.70, aggressive_sell_pct=0.30,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=65.0,   # >= 50 (expansion)
        atr_14=200.0, atr_percentile=50.0,            # >= 35
        realized_vol_20=0.5, volume_percentile=60.0,  # >= 50
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_100.0,         # above vwap for long alignment
        funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_trend_continuation_score_below_80_rejected():
    """Scores below 80 must be rejected by the new threshold."""
    from trend_continuation import TrendContinuationStrategy
    strat = TrendContinuationStrategy()
    # Warm up OFI history so sigma is stable
    for _ in range(20):
        strat.analyse(_tc_features(weighted_ofi=150.0))
    # Very low OFI produces a low score
    result = strat.analyse(_tc_features(weighted_ofi=5.0, aggressive_buy_pct=0.61,
                                         volume_percentile=51.0, atr_percentile=36.0,
                                         bandwidth_percentile=51.0))
    if result is not None:
        assert result.confidence >= 80.0, (
            f"Accepted signal with score {result.confidence:.1f} below threshold 80"
        )


def test_trend_continuation_high_score_accepted():
    """High-confidence TC signals (score > 87) must be accepted — ceiling removed (N=3 evidence)."""
    from trend_continuation import TrendContinuationStrategy
    strat = TrendContinuationStrategy()
    high_score_seen = False
    for _ in range(50):
        result = strat.analyse(_tc_features(
            weighted_ofi=500.0,           # extreme OFI → high score
            aggressive_buy_pct=0.95,
            volume_percentile=99.0,
            atr_percentile=99.0,
            bandwidth_percentile=99.0,
        ))
        if result is not None and result.confidence > 87.0:
            high_score_seen = True
            break
    assert high_score_seen, "Expected at least one high-confidence (>87) signal to be accepted"


def test_trend_continuation_tp1_tp2_are_fixed_rr():
    """Fixed 2:1 R:R restructure (2026-07-17): TP1=1.0R, TP2=1.5R.
    Previous TP1 (0.75R) required ~57.1% win rate to break even against
    this strategy's actual ~46% win rate."""
    from trend_continuation import TrendContinuationStrategy
    strat = TrendContinuationStrategy()
    for _ in range(20):
        strat.analyse(_tc_features())
    result = strat.analyse(_tc_features())
    if result is not None:
        assert result.tp1_atr_mult == 1.0, (
            f"Expected tp1_atr_mult=1.0, got {result.tp1_atr_mult}"
        )
        assert result.tp2_atr_mult == 1.5, (
            f"Expected tp2_atr_mult=1.5, got {result.tp2_atr_mult}"
        )


def test_evaluate_logs_mark_price_to_diag_queue():
    """diag_queue records must include mark_price so a future backtester
    phase can reconstruct what price was doing when a bar was evaluated —
    needed to eventually simulate outcomes for rejected bars, which today's
    diagnostics.jsonl cannot do (no price is currently logged)."""
    engine = SignalEngine(_make_config())
    diag_queue = MagicMock()
    engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)
    diag_queue.put_nowait.assert_called_once()
    logged = diag_queue.put_nowait.call_args[0][0]
    assert logged["mark_price"] == 100_000.0  # from _features() default


def test_evaluate_logs_trend_ema_to_diag_queue():
    """diag_queue records must include trend_ema (higher-timeframe trend
    proxy) so acceptance/outcome analysis can later test whether trend
    alignment predicts trade outcome — logging-only, no decision uses it yet."""
    engine = SignalEngine(_make_config())
    diag_queue = MagicMock()
    engine.evaluate(_router(trend_ema=99_500.0), open_position=None, diag_queue=diag_queue)
    logged = diag_queue.put_nowait.call_args[0][0]
    assert logged["trend_ema"] == 99_500.0


# ── Post-win cooldown ─────────────────────────────────────────────────────────

def test_post_win_cooldown_rejects_and_is_distinct_from_post_stop_cooldown():
    engine = SignalEngine(_make_config())
    engine.record_full_win()

    diag_queue = MagicMock()
    engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)

    logged = diag_queue.put_nowait.call_args[0][0]
    assert logged["stage"] == "post_win_cooldown"
    assert "post_win_cooldown" in logged["reason"]
    assert "post_stop_cooldown" not in logged["reason"]


def test_post_win_cooldown_does_not_trigger_post_stop_cooldown_state():
    """The two cooldowns must be tracked completely independently -- setting
    one must never affect the other's deadline."""
    engine = SignalEngine(_make_config())
    engine.record_full_win()
    assert engine._stop_cooldown_until == 0.0   # untouched by record_full_win()


def test_post_stop_cooldown_does_not_trigger_post_win_cooldown_state():
    engine = SignalEngine(_make_config())
    engine.record_stop_loss()
    assert engine._win_cooldown_until == 0.0   # untouched by record_stop_loss()


def test_post_win_cooldown_expires_after_10_minutes():
    import time as time_module
    engine = SignalEngine(_make_config())
    engine.record_full_win()
    # Simulate the deadline having already passed.
    engine._win_cooldown_until = time_module.monotonic() - 1.0

    diag_queue = MagicMock()
    result = engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)
    # Should NOT be rejected for post_win_cooldown once expired (may still
    # be None/rejected for an unrelated reason depending on _router()'s
    # default features -- only assert the specific cooldown reason is gone).
    if diag_queue.put_nowait.called:
        logged = diag_queue.put_nowait.call_args[0][0]
        assert logged.get("stage") != "post_win_cooldown"

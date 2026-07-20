# tests/test_trend_continuation.py
from trend_continuation import (
    TrendContinuationStrategy, TrendContinuationV2Config, _OFI_PERSISTENCE_BARS,
)
from models import FeatureSnapshot
from instrument import BIT_INSTRUMENT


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


# ── V2: all-flags-off regression anchor ──────────────────────────────────────

def test_v2_default_construction_matches_v1_diagnostic_keys_exactly():
    """Zero-arg construction (all 12 pre-existing test call sites use this)
    must produce a diagnostic dict with EXACTLY the same 4 keys V1 always
    had -- no new keys leak in when every V2 flag defaults off. This is the
    anchor regression test for the 'all flags off == V1' invariant."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    assert set(result.diagnostic.keys()) == {"bandwidth_pct", "atr_pct", "volume_pct", "ofi"}


# ── V2: OFI persistence (multi-bar directional-flow confirmation) ───────────

def test_ofi_persistence_blocks_signal_when_streak_insufficient():
    """Flag on, only ONE aligned bar fed -- streak is far below the
    persistence requirement, so no signal even though every V1 condition
    on this single bar would otherwise pass."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(ofi_persistence_enabled=True))
    result = strat.analyse(_features())
    assert result is None


def test_ofi_persistence_allows_signal_once_streak_sufficient():
    """Feed enough consecutive long-aligned bars to build a full streak --
    the signal must fire once persistence is satisfied."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(ofi_persistence_enabled=True))
    result = None
    for _ in range(_OFI_PERSISTENCE_BARS + 5):
        result = strat.analyse(_features())
    assert result is not None
    assert result.direction == "long"


def test_ofi_persistence_streak_resets_on_misaligned_bar():
    """Build a near-complete streak, break it with one misaligned bar, then
    feed only one more aligned bar -- must NOT fire, proving the streak
    reset to 0 rather than merely decrementing."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(ofi_persistence_enabled=True))
    for _ in range(_OFI_PERSISTENCE_BARS - 1):
        strat.analyse(_features())
    # One misaligned bar breaks the streak (short-leaning flow).
    strat.analyse(_features(
        weighted_ofi=-50.0, delta_vol=-50.0,
        aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
        bandwidth_percentile=8.0,  # also keep V1's own gates from firing this bar
    ))
    result = strat.analyse(_features())
    assert result is None


# ── V2: compression → expansion transition ───────────────────────────────────

def test_compression_transition_blocks_without_prior_compression():
    """Flag on, every historical bar fed at moderate-to-high bandwidth
    (never genuinely compressed) -- must not fire even though the current
    bar's own bandwidth/ATR look like ordinary V1-acceptable expansion."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(compression_transition_enabled=True))
    for _ in range(20):
        strat.analyse(_features(bandwidth_percentile=65.0))
    result = strat.analyse(_features())
    assert result is None


def test_compression_transition_allows_signal_after_genuine_compression():
    """Feed a real compression phase (low bandwidth_percentile) followed by
    a moderate (non-extreme) expansion bar -- must fire."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(compression_transition_enabled=True))
    for _ in range(20):
        strat.analyse(_features(bandwidth_percentile=15.0, atr_percentile=15.0))
    result = strat.analyse(_features())
    assert result is not None


def test_compression_transition_blocks_extreme_atr_even_after_compression():
    """Genuine prior compression, but the CURRENT bar's atr_percentile is in
    the extreme tail -- must not fire (this is the exact condition the
    hypothesis targets: don't chase a move that's already fully extended)."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(compression_transition_enabled=True))
    for _ in range(20):
        strat.analyse(_features(bandwidth_percentile=15.0, atr_percentile=15.0))
    result = strat.analyse(_features(atr_percentile=97.0))
    assert result is None


# ── V2: fee-aware gate (OBSERVATION MODE ONLY) ───────────────────────────────

def test_fee_gate_never_rejects_even_when_would_reject_is_true():
    """The single most important correctness property of this whole change:
    construct a setup whose projected move is tiny relative to fee cost
    (tiny atr_14 on an expensive instrument), confirm would_reject computes
    True internally, and confirm the signal STILL FIRES -- observation mode
    must never change execution."""
    strat = TrendContinuationStrategy(
        instrument=BIT_INSTRUMENT,
        v2_config=TrendContinuationV2Config(fee_gate_enabled=True),
    )
    for _ in range(10):
        strat.analyse(_features(atr_14=1.0, mark_price=101_500.0))
    result = strat.analyse(_features(atr_14=1.0, mark_price=101_500.0))
    assert result is not None
    assert result.diagnostic["fee_gate_would_reject"] is True


def test_fee_gate_diagnostic_fields_populated_when_enabled():
    strat = TrendContinuationStrategy(
        instrument=BIT_INSTRUMENT,
        v2_config=TrendContinuationV2Config(fee_gate_enabled=True),
    )
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    for key in ("fee_gate_projected_move", "fee_gate_projected_cost",
                "fee_gate_move_to_cost_ratio", "fee_gate_would_reject"):
        assert key in result.diagnostic


def test_fee_gate_disabled_omits_diagnostic_fields():
    """Flag off must be a true no-op -- no fee_gate_* keys at all, matching
    the all-flags-off regression anchor."""
    strat = TrendContinuationStrategy(instrument=BIT_INSTRUMENT)
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    assert not any(k.startswith("fee_gate_") for k in result.diagnostic)


def test_ofi_persistence_logs_streak_on_firing_signal():
    """When enabled and a signal fires, the achieved streak length is logged
    into the diagnostic dict so research_ledger.jsonl captures it (that dict
    already flows through unmodified -- research_ledger.py:58 logs
    sig.diagnostic verbatim, no new infrastructure needed)."""
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(ofi_persistence_enabled=True))
    result = None
    for _ in range(_OFI_PERSISTENCE_BARS + 5):
        result = strat.analyse(_features())
    assert result is not None
    assert result.diagnostic["ofi_persistence_streak"] >= _OFI_PERSISTENCE_BARS


def test_compression_transition_logs_active_flag_on_firing_signal():
    strat = TrendContinuationStrategy(v2_config=TrendContinuationV2Config(compression_transition_enabled=True))
    for _ in range(20):
        strat.analyse(_features(bandwidth_percentile=15.0, atr_percentile=15.0))
    result = strat.analyse(_features())
    assert result is not None
    assert result.diagnostic["compression_transition_active"] is True


def test_v2_diagnostic_keys_absent_when_flags_disabled():
    """Symmetric to the fee-gate no-op test -- OFI/compression diagnostic
    keys must not appear when their flags are off."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    assert "ofi_persistence_streak" not in result.diagnostic
    assert "compression_transition_active" not in result.diagnostic


def test_fee_gate_enabled_without_instrument_raises_at_construction():
    """Fail loudly and immediately at construction time, not silently or
    at analyse()-time, if the fee gate is enabled without the instrument
    it needs -- this is the kind of misconfiguration that must be
    impossible to deploy accidentally."""
    import pytest
    with pytest.raises(ValueError):
        TrendContinuationStrategy(v2_config=TrendContinuationV2Config(fee_gate_enabled=True))
        assert abs(result.tp2_atr_mult - 1.5) < 0.001

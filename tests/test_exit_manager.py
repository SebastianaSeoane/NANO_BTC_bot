from __future__ import annotations
import sys
import os
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from exit_manager import (
    AdaptiveTrailConfig,
    BreakevenConfig,
    MomentumScalingConfig,
    ScaleLevel,
    TrailBand,
    ExitManager,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _features(
    ofi: float = 1.0,
    buy_pct: float = 0.60,
    sell_pct: float = 0.40,
    book_pressure: float = 1.0,
    vol_pct: float = 80.0,
    mark: float = 62_100.0,
    vwap: float = 62_000.0,
    atr_pct: float = 60.0,
):
    from types import SimpleNamespace
    return SimpleNamespace(
        weighted_ofi        = ofi,
        aggressive_buy_pct  = buy_pct,
        aggressive_sell_pct = sell_pct,
        book_pressure       = book_pressure,
        volume_percentile   = vol_pct,
        mark_price          = mark,
        vwap                = vwap,
        atr_percentile      = atr_pct,
    )


def _trail_mgr(**kw) -> ExitManager:
    cfg = AdaptiveTrailConfig(
        low_band=TrailBand(1.2, 1.2),
        mid_band=TrailBand(1.8, 1.8),
        high_band=TrailBand(2.5, 2.5),
        **kw,
    )
    return ExitManager(trail_cfg=cfg)


# ── Upgrade 1: Adaptive Trail ──────────────────────────────────────────────────

class TestAdaptiveTrail:
    def test_disabled_uses_fallback_mult(self):
        mgr = _trail_mgr(enabled=False, fallback_mult=2.0)
        assert mgr.trail_distance(100.0, 50.0, "long") == pytest.approx(200.0)

    def test_low_vol_band_long(self):
        mgr = _trail_mgr(low_pct_threshold=30.0)
        assert mgr.trail_distance(100.0, 20.0, "long") == pytest.approx(120.0)

    def test_mid_vol_band_long(self):
        mgr = _trail_mgr()
        assert mgr.trail_distance(100.0, 50.0, "long") == pytest.approx(180.0)

    def test_high_vol_band_long(self):
        mgr = _trail_mgr(high_pct_threshold=70.0)
        assert mgr.trail_distance(100.0, 80.0, "long") == pytest.approx(250.0)

    def test_at_low_threshold_uses_mid_band(self):
        # exactly AT threshold → mid band (not low)
        mgr = _trail_mgr(low_pct_threshold=30.0)
        assert mgr.trail_distance(100.0, 30.0, "long") == pytest.approx(180.0)

    def test_at_high_threshold_uses_mid_band(self):
        # exactly AT high threshold → mid band (not high)
        mgr = _trail_mgr(high_pct_threshold=70.0)
        assert mgr.trail_distance(100.0, 70.0, "long") == pytest.approx(180.0)

    def test_just_above_high_threshold_uses_high_band(self):
        mgr = _trail_mgr(high_pct_threshold=70.0)
        assert mgr.trail_distance(100.0, 70.1, "long") == pytest.approx(250.0)

    def test_short_uses_short_mult(self):
        cfg = AdaptiveTrailConfig(
            low_band=TrailBand(long_mult=1.0, short_mult=1.5),
            mid_band=TrailBand(long_mult=1.8, short_mult=1.8),
            high_band=TrailBand(long_mult=2.5, short_mult=2.5),
        )
        mgr = ExitManager(trail_cfg=cfg)
        long_dist  = mgr.trail_distance(100.0, 10.0, "long")
        short_dist = mgr.trail_distance(100.0, 10.0, "short")
        assert long_dist  == pytest.approx(100.0)
        assert short_dist == pytest.approx(150.0)

    def test_zero_atr_returns_zero(self):
        mgr = _trail_mgr()
        assert mgr.trail_distance(0.0, 50.0, "long") == pytest.approx(0.0)

    def test_metrics_recorded(self):
        mgr = _trail_mgr()
        mgr.trail_distance(100.0, 20.0, "long")
        mgr.trail_distance(100.0, 50.0, "short")
        assert len(mgr.metrics.trail_distances) == 2

    def test_metrics_not_recorded_when_disabled(self):
        mgr = _trail_mgr(enabled=False)
        mgr.trail_distance(100.0, 50.0, "long")
        assert len(mgr.metrics.trail_distances) == 0

    def test_custom_thresholds(self):
        cfg = AdaptiveTrailConfig(
            low_pct_threshold=20.0,
            high_pct_threshold=80.0,
            low_band=TrailBand(1.0, 1.0),
            mid_band=TrailBand(2.0, 2.0),
            high_band=TrailBand(3.0, 3.0),
        )
        mgr = ExitManager(trail_cfg=cfg)
        assert mgr.trail_distance(100.0, 10.0, "long") == pytest.approx(100.0)  # low
        assert mgr.trail_distance(100.0, 50.0, "long") == pytest.approx(200.0)  # mid
        assert mgr.trail_distance(100.0, 90.0, "long") == pytest.approx(300.0)  # high


# ── Upgrade 2: Breakeven ───────────────────────────────────────────────────────

class TestBreakevenStop:
    def _mgr(self, **kw) -> ExitManager:
        return ExitManager(be_cfg=BreakevenConfig(**kw))

    def test_long_no_fees(self):
        mgr = self._mgr(offset_ticks=2, tick_size=0.5, include_fees=False, fee_pct=0.0)
        be = mgr.breakeven_stop(62_000.0, "long")
        assert be == pytest.approx(62_001.0)

    def test_short_no_fees(self):
        mgr = self._mgr(offset_ticks=2, tick_size=0.5, include_fees=False, fee_pct=0.0)
        be = mgr.breakeven_stop(62_000.0, "short")
        assert be == pytest.approx(61_999.0)

    def test_long_with_fees(self):
        # fee_adj covers the ROUND-TRIP fee (both legs), so it's 2x the
        # one-sided entry * fee_pct.
        mgr = self._mgr(offset_ticks=0, include_fees=True, fee_pct=0.001)
        be = mgr.breakeven_stop(62_000.0, "long")
        assert be == pytest.approx(62_124.0)

    def test_short_with_fees(self):
        mgr = self._mgr(offset_ticks=0, include_fees=True, fee_pct=0.001)
        be = mgr.breakeven_stop(62_000.0, "short")
        assert be == pytest.approx(61_876.0)

    def test_hitting_breakeven_exactly_is_not_net_negative_after_real_fees(self):
        """Regression guard for the fee-under-compensation bug.

        Real round-trip fee is (entry + exit) * contracts * contract_size *
        fee_pct (trade_manager._round_trip_fees) — charged on BOTH legs. If
        breakeven_stop only buffers for ONE leg's fee, a position exiting at
        exactly the computed breakeven price still nets a loss. This must
        not happen: net PnL at the calculated breakeven price must be >= 0.
        """
        fee_pct = 0.0002       # BIT taker fee
        contract_size = 0.01   # BIT contract size
        tick_size = 5.0        # BIT tick size
        contracts = 28
        entry = 63_075.0

        mgr = self._mgr(
            offset_ticks=2, tick_size=tick_size,
            include_fees=True, fee_pct=fee_pct,
        )

        for direction, sign in (("long", 1), ("short", -1)):
            exit_price = mgr.breakeven_stop(entry, direction)
            gross_pnl = (exit_price - entry) * sign * contracts * contract_size
            real_fee = (entry + exit_price) * contracts * contract_size * fee_pct
            net_pnl = gross_pnl - real_fee
            assert net_pnl >= 0, (
                f"{direction}: breakeven stop netted a loss after real fees "
                f"(gross={gross_pnl:.4f}, fee={real_fee:.4f}, net={net_pnl:.4f})"
            )


class TestCheckBreakeven:
    def _mgr(self, **kw) -> ExitManager:
        return ExitManager(be_cfg=BreakevenConfig(**kw))

    def test_disabled_returns_none(self):
        mgr = self._mgr(enabled=False)
        result = mgr.check_breakeven(62_000, 61_800, "long", 1.0, False)
        assert result is None

    def test_already_activated_returns_none(self):
        mgr = self._mgr()
        result = mgr.check_breakeven(62_000, 61_800, "long", 1.0, True)
        assert result is None

    def test_below_trigger_returns_none(self):
        mgr = self._mgr(trigger_r=0.5)
        result = mgr.check_breakeven(62_000, 61_800, "long", 0.3, False)
        assert result is None

    def test_long_triggers_correctly(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=2, tick_size=0.5, include_fees=False)
        result = mgr.check_breakeven(62_000, 61_800, "long", 0.6, False)
        assert result == pytest.approx(62_001.0)

    def test_short_triggers_correctly(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=2, tick_size=0.5, include_fees=False)
        result = mgr.check_breakeven(62_000, 62_200, "short", 0.6, False)
        assert result == pytest.approx(61_999.0)

    def test_long_no_move_when_stop_already_better(self):
        # Stop already above the breakeven level → no move
        mgr = self._mgr(trigger_r=0.5, offset_ticks=0, include_fees=False)
        result = mgr.check_breakeven(62_000, 62_100, "long", 0.6, False)
        assert result is None

    def test_short_no_move_when_stop_already_better(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=0, include_fees=False)
        result = mgr.check_breakeven(62_000, 61_900, "short", 0.6, False)
        assert result is None

    def test_metrics_incremented_on_trigger(self):
        mgr = self._mgr(trigger_r=0.5, include_fees=False, offset_ticks=0)
        assert mgr.metrics.be_activations == 0
        mgr.check_breakeven(62_000, 61_800, "long", 0.6, False)
        assert mgr.metrics.be_activations == 1

    def test_metrics_not_incremented_when_no_improvement(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=0, include_fees=False)
        mgr.check_breakeven(62_000, 62_100, "long", 0.6, False)  # stop already better
        assert mgr.metrics.be_activations == 0

    def test_exactly_at_trigger(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=0, include_fees=False)
        # r == trigger_r: should NOT fire (strict <)
        result = mgr.check_breakeven(62_000, 61_800, "long", 0.5, False)
        assert result is None

    def test_just_above_trigger(self):
        mgr = self._mgr(trigger_r=0.5, offset_ticks=0, include_fees=False)
        result = mgr.check_breakeven(62_000, 61_800, "long", 0.51, False)
        assert result is not None


# ── Upgrade 3: Momentum Score ──────────────────────────────────────────────────

class TestMomentumScore:
    def test_perfect_long_score_is_100(self):
        f = _features(ofi=1.0, buy_pct=1.0, book_pressure=1.0,
                      vol_pct=100.0, mark=62_100, vwap=62_000, atr_pct=100.0)
        mgr = ExitManager()
        assert mgr.momentum_score(f, "long") == pytest.approx(100.0)

    def test_perfect_short_score_is_100(self):
        f = _features(ofi=-1.0, buy_pct=0.0, sell_pct=1.0, book_pressure=-1.0,
                      vol_pct=100.0, mark=61_900, vwap=62_000, atr_pct=100.0)
        mgr = ExitManager()
        assert mgr.momentum_score(f, "short") == pytest.approx(100.0)

    def test_all_against_long_is_zero(self):
        f = _features(ofi=-1.0, buy_pct=0.0, sell_pct=1.0, book_pressure=-1.0,
                      vol_pct=0.0, mark=61_900, vwap=62_000, atr_pct=0.0)
        mgr = ExitManager()
        assert mgr.momentum_score(f, "long") == pytest.approx(0.0)

    def test_long_respects_buy_aggression(self):
        # All aligned long except aggression = 0 (25% weight)
        f_full = _features(ofi=1.0, buy_pct=1.0, book_pressure=1.0,
                           vol_pct=100.0, mark=62_100, vwap=62_000, atr_pct=100.0)
        f_no_aggr = _features(ofi=1.0, buy_pct=0.0, book_pressure=1.0,
                              vol_pct=100.0, mark=62_100, vwap=62_000, atr_pct=100.0)
        mgr = ExitManager()
        assert mgr.momentum_score(f_full, "long") - mgr.momentum_score(f_no_aggr, "long") == pytest.approx(25.0)

    def test_short_uses_sell_aggression(self):
        f = _features(ofi=-1.0, buy_pct=0.0, sell_pct=0.8, book_pressure=-1.0,
                      vol_pct=100.0, mark=61_900, vwap=62_000, atr_pct=100.0)
        mgr = ExitManager()
        score = mgr.momentum_score(f, "short")
        # aggr contribution = 0.8 * 100 * 0.25 = 20, rest = 80 → total = 100 * 0.75 + 20 = 95
        assert score == pytest.approx(95.0)

    def test_score_capped_at_100(self):
        f = _features(buy_pct=2.0, vol_pct=200.0, atr_pct=200.0)  # absurdly high values
        mgr = ExitManager()
        assert mgr.momentum_score(f, "long") <= 100.0


# ── Upgrade 3: Compute Scale ───────────────────────────────────────────────────

class TestComputeScale:
    def _strong_features(self) -> object:
        return _features(ofi=1.0, buy_pct=1.0, book_pressure=1.0,
                         vol_pct=100.0, mark=62_100, vwap=62_000, atr_pct=100.0)

    def _weak_features(self) -> object:
        return _features(ofi=-1.0, buy_pct=0.0, sell_pct=0.0, book_pressure=-1.0,
                         vol_pct=0.0, mark=61_900, vwap=62_000, atr_pct=0.0)

    def test_disabled_gives_50_50_no_runner(self):
        cfg = MomentumScalingConfig(enabled=False)
        mgr = ExitManager(scale_cfg=cfg)
        tp1, tp2, runner = mgr.compute_scale(20, self._strong_features(), "long")
        assert tp1 == 10
        assert tp2 == 10
        assert runner == 0
        assert tp1 + tp2 + runner == 20

    def test_small_position_fallback_no_runner(self):
        # contracts < 3 always falls back
        mgr = ExitManager()
        for n in (1, 2):
            tp1, tp2, runner = mgr.compute_scale(n, self._strong_features(), "long")
            assert runner == 0
            assert tp1 + tp2 == n

    def test_totals_always_match(self):
        mgr = ExitManager()
        for n in range(3, 51):
            tp1, tp2, runner = mgr.compute_scale(n, self._strong_features(), "long")
            assert tp1 + tp2 + runner == n, f"total mismatch for n={n}"

    def test_all_components_at_least_1_when_nonzero(self):
        mgr = ExitManager()
        for n in range(3, 30):
            tp1, tp2, runner = mgr.compute_scale(n, self._strong_features(), "long")
            assert tp1 >= 1
            assert tp2 >= 1
            # runner may be 0 (when momentum is weak and runner_pct rounds to 0)

    def test_strong_momentum_produces_large_runner(self):
        cfg = MomentumScalingConfig(
            enabled=True,
            levels=[ScaleLevel(momentum_min=70.0, tp1_pct=0.20, tp2_pct=0.20)],
        )
        mgr = ExitManager(scale_cfg=cfg)
        tp1, tp2, runner = mgr.compute_scale(10, self._strong_features(), "long")
        assert tp1 + tp2 + runner == 10
        # 60% runner on 10 contracts: runner should be ≥ 5
        assert runner >= 5

    def test_weak_momentum_gives_smaller_runner(self):
        cfg = MomentumScalingConfig(
            enabled=True,
            levels=[
                ScaleLevel(momentum_min=70.0, tp1_pct=0.20, tp2_pct=0.20),
                ScaleLevel(momentum_min=0.0,  tp1_pct=0.50, tp2_pct=0.30),
            ],
        )
        mgr = ExitManager(scale_cfg=cfg)
        tp1, tp2, runner = mgr.compute_scale(10, self._weak_features(), "long")
        # Weak: tp1=50%, tp2=30%, runner=20%  → runner ≈ 2 on 10 contracts
        assert runner <= 3

    def test_level_selection_strongest_first(self):
        cfg = MomentumScalingConfig(
            enabled=True,
            levels=[
                ScaleLevel(momentum_min=70.0, tp1_pct=0.20, tp2_pct=0.20),  # strong
                ScaleLevel(momentum_min=40.0, tp1_pct=0.30, tp2_pct=0.30),  # medium
                ScaleLevel(momentum_min=0.0,  tp1_pct=0.50, tp2_pct=0.30),  # weak
            ],
        )
        mgr = ExitManager(scale_cfg=cfg)
        # Strong features → should pick the 70.0 level (smallest tp1)
        tp1_strong, _, _ = mgr.compute_scale(10, self._strong_features(), "long")
        tp1_weak,   _, _ = mgr.compute_scale(10, self._weak_features(),   "long")
        assert tp1_strong < tp1_weak  # strong momentum → close less at TP1

    def test_pct_metrics_recorded(self):
        mgr = ExitManager()
        mgr.compute_scale(10, self._strong_features(), "long")
        assert len(mgr.metrics.tp1_exit_pcts) == 1
        assert len(mgr.metrics.tp2_exit_pcts) == 1
        assert 0.0 < mgr.metrics.tp1_exit_pcts[0] <= 1.0

    def test_no_runner_when_pcts_sum_to_1(self):
        cfg = MomentumScalingConfig(
            enabled=True,
            levels=[ScaleLevel(momentum_min=0.0, tp1_pct=0.50, tp2_pct=0.50)],
        )
        mgr = ExitManager(scale_cfg=cfg)
        _, _, runner = mgr.compute_scale(10, self._weak_features(), "long")
        assert runner == 0


# ── ExitMetrics Summary ────────────────────────────────────────────────────────

class TestExitMetricsSummary:
    def test_empty_summary_has_none_averages(self):
        mgr = ExitManager()
        s = mgr.metrics.summary()
        assert s["avg_trail_distance"] is None
        assert s["avg_captured_move_pct"] is None
        assert s["be_activations"] == 0

    def test_summary_after_data(self):
        mgr = ExitManager()
        mgr.metrics.trail_distances = [100.0, 200.0]
        mgr.metrics.be_activations  = 3
        s = mgr.metrics.summary()
        assert s["avg_trail_distance"] == pytest.approx(150.0)
        assert s["be_activations"] == 3

    def test_record_trade_quality_capture(self):
        mgr = ExitManager()
        mgr.record_trade_quality(peak_total_pnl=200.0, final_total_pnl=150.0,
                                 risk_dollars=100.0, post_tp1_pnl=75.0)
        assert mgr.metrics.captured_moves[-1] == pytest.approx(0.75)
        assert mgr.metrics.pnl_given_back[-1] == pytest.approx(50.0)
        assert mgr.metrics.r_after_tp1[-1] == pytest.approx(0.75)

    def test_record_trade_quality_peak_zero(self):
        # Should not crash or record nonsense when peak_pnl = 0
        mgr = ExitManager()
        mgr.record_trade_quality(0.0, -50.0, 100.0, -50.0)
        assert len(mgr.metrics.captured_moves) == 0

    def test_record_runner_return(self):
        mgr = ExitManager()
        mgr.record_runner_return(45.0)
        assert mgr.metrics.runner_returns == [45.0]


# ── Tick Size Propagation ──────────────────────────────────────────────────────

def test_breakeven_buffer_bit_tick_size():
    """BIT tick_size=$5 gives 2-tick buffer of $10 (not $1 as with PERP's $0.50 tick)."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            offset_ticks=2,
            tick_size=5.0,   # BIT tick size
            include_fees=False,
            fee_pct=0.0,
        )
    )
    entry = 60_000.0
    be = mgr.breakeven_stop(entry, "long")
    # Expected: 60_000 + 0 + 2*5 = 60_010.0
    assert abs(be - 60_010.0) < 1e-9


def test_breakeven_buffer_perp_tick_size():
    """Legacy BTC-PERP-INTX tick_size=$0.50 gives 2-tick buffer of $1."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            offset_ticks=2,
            tick_size=0.5,   # PERP tick size (legacy)
            include_fees=False,
            fee_pct=0.0,
        )
    )
    entry = 60_000.0
    be = mgr.breakeven_stop(entry, "long")
    # Expected: 60_000 + 0 + 2*0.5 = 60_001.0
    assert abs(be - 60_001.0) < 1e-9

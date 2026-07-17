from __future__ import annotations
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


# ── Trail Configuration ────────────────────────────────────────────────────────

@dataclass
class TrailBand:
    """ATR multiplier for one volatility band, independently configurable per direction."""
    long_mult:  float
    short_mult: float


@dataclass
class AdaptiveTrailConfig:
    """Volatility-adaptive trailing stop configuration.

    ATR percentile drives which band is selected:
      < low_pct_threshold  → low_band   (tightest trail)
      low … high           → mid_band   (current behaviour baseline)
      > high_pct_threshold → high_band  (widest trail)

    When disabled, fallback_mult × ATR is used — identical to the legacy 2.0×ATR trail.
    """
    enabled:             bool      = True
    low_pct_threshold:   float     = 30.0
    high_pct_threshold:  float     = 70.0
    low_band:            TrailBand = field(default_factory=lambda: TrailBand(long_mult=1.2, short_mult=1.2))
    mid_band:            TrailBand = field(default_factory=lambda: TrailBand(long_mult=1.8, short_mult=1.8))
    high_band:           TrailBand = field(default_factory=lambda: TrailBand(long_mult=2.5, short_mult=2.5))
    fallback_mult:       float     = 2.0   # legacy value; used when enabled=False


# ── Breakeven Configuration ────────────────────────────────────────────────────

@dataclass
class BreakevenConfig:
    """Automatic breakeven protection before TP1 can fire.

    When disabled, the existing TP1 breakeven logic in trade_manager remains
    unchanged — behaviour is identical to pre-upgrade.

    When enabled, also activates at trigger_r multiples of realised profit,
    which may fire before TP1.

    offset_ticks × tick_size is added in the direction of profit so the stop
    rests inside the spread rather than exactly at entry.
    """
    enabled:         bool  = True
    trigger_r:       float = 0.30    # activate when cumulative P&L ≥ this × risk_dollars
    offset_ticks:    float = 2.0     # ticks beyond entry (safety buffer)
    tick_size:       float = 0.50    # legacy default (BTC-PERP-INTX $0.50); override with instrument.tick_size
    include_fees:    bool  = True
    fee_pct:         float = 0.0002  # 0.02% fee buffer (matches _FEE_BUFFER_PCT)


# ── Momentum Scaling Configuration ────────────────────────────────────────────

@dataclass
class ScaleLevel:
    """Scale-out percentages for one momentum tier.

    runner_pct = 1 - tp1_pct - tp2_pct  (derived; must be ≥ 0).
    The runner portion trails to a final stop with no fixed target.
    """
    momentum_min: float   # minimum momentum score (0–100) to use this level
    tp1_pct:      float   # fraction of position to close at TP1  (0–1)
    tp2_pct:      float   # fraction of position to close at TP2  (0–1)


@dataclass
class MomentumScalingConfig:
    """Adaptive scale-out configuration.

    levels must be sorted strongest-first (highest momentum_min first).
    The first level whose momentum_min ≤ computed score is applied.

    When disabled, falls back to the legacy 50% TP1 / 50% TP2 split with
    no runner — behaviour is identical to pre-upgrade.
    """
    enabled: bool = True
    levels:  list[ScaleLevel] = field(default_factory=lambda: [
        ScaleLevel(momentum_min=70.0, tp1_pct=0.20, tp2_pct=0.20),  # strong: 60% runner
        ScaleLevel(momentum_min=40.0, tp1_pct=0.30, tp2_pct=0.30),  # medium: 40% runner
        ScaleLevel(momentum_min=0.0,  tp1_pct=0.50, tp2_pct=0.30),  # weak:   20% runner
    ])


# ── Exit Metrics ───────────────────────────────────────────────────────────────

@dataclass
class ExitMetrics:
    """Accumulated exit quality metrics, updated as trades close."""
    trail_distances:     list[float] = field(default_factory=list)
    captured_moves:      list[float] = field(default_factory=list)  # final_pnl / peak_pnl
    pnl_given_back:      list[float] = field(default_factory=list)  # peak − final ($)
    r_after_tp1:         list[float] = field(default_factory=list)  # runner+TP2 R contribution

    be_activations:      int         = 0
    be_exits:            int         = 0
    be_pnl_saved:        list[float] = field(default_factory=list)

    tp1_exit_pcts:       list[float] = field(default_factory=list)  # fraction closed at TP1
    tp2_exit_pcts:       list[float] = field(default_factory=list)
    runner_returns:      list[float] = field(default_factory=list)

    def summary(self) -> dict:
        def avg(lst: list) -> float | None:
            return round(sum(lst) / len(lst), 4) if lst else None
        return {
            "avg_trail_distance":    avg(self.trail_distances),
            "avg_captured_move_pct": avg(self.captured_moves),
            "avg_pnl_given_back":    avg(self.pnl_given_back),
            "avg_r_after_tp1":       avg(self.r_after_tp1),
            "be_activations":        self.be_activations,
            "be_exits":              self.be_exits,
            "avg_be_pnl_saved":      avg(self.be_pnl_saved),
            "avg_tp1_pct":           avg(self.tp1_exit_pcts),
            "avg_tp2_pct":           avg(self.tp2_exit_pcts),
            "avg_runner_return":     avg(self.runner_returns),
        }


# ── ExitManager ───────────────────────────────────────────────────────────────

class ExitManager:
    """Pure, side-effect-free exit decision engine.

    All methods return values only — the caller (TradeManager) acts on them.
    No async, no I/O, fully unit-testable.

    When all three configs are disabled, every method produces output
    identical to the pre-upgrade bot.
    """

    def __init__(
        self,
        trail_cfg:  AdaptiveTrailConfig   | None = None,
        be_cfg:     BreakevenConfig       | None = None,
        scale_cfg:  MomentumScalingConfig | None = None,
    ) -> None:
        self._trail = trail_cfg  or AdaptiveTrailConfig()
        self._be    = be_cfg    or BreakevenConfig()
        self._scale = scale_cfg or MomentumScalingConfig()
        self.metrics = ExitMetrics()

    # ── Upgrade 1: Adaptive Trail ──────────────────────────────────────────────

    def trail_distance(self, atr: float, atr_percentile: float, direction: str) -> float:
        """Return the adaptive trail distance in price points.

        Never raises; returns the fallback on bad input.
        The returned distance is always non-negative.
        """
        if atr <= 0:
            # Bad/missing volatility data. Return 0.0 so the caller holds the
            # current stop — a zero (or negative) trail distance would collapse
            # the stop onto the mark and exit the position instantly.
            return 0.0
        if not self._trail.enabled:
            return atr * self._trail.fallback_mult

        cfg = self._trail
        if atr_percentile < cfg.low_pct_threshold:
            band, band_name = cfg.low_band, "low"
        elif atr_percentile > cfg.high_pct_threshold:
            band, band_name = cfg.high_band, "high"
        else:
            band, band_name = cfg.mid_band, "mid"

        mult = band.long_mult if direction == "long" else band.short_mult
        dist = atr * mult
        logger.debug(
            "AdaptiveTrail: atr=%.1f pct=%.1f band=%s mult=%.2f dist=%.1f dir=%s",
            atr, atr_percentile, band_name, mult, dist, direction,
        )
        self.metrics.trail_distances.append(dist)
        return dist

    # ── Upgrade 2: Breakeven ───────────────────────────────────────────────────

    def breakeven_stop(self, entry: float, direction: str) -> float:
        """Compute the breakeven stop price: entry ± (fees + offset buffer).

        fee_adj covers the ROUND-TRIP fee (entry leg + exit leg), not just
        one side — actual fees are charged on both legs (see
        trade_manager._round_trip_fees), so a one-sided buffer left this
        stop net-negative after fees even when hit exactly as calculated.
        """
        cfg = self._be
        fee_adj  = entry * cfg.fee_pct * 2 if cfg.include_fees else 0.0
        tick_adj = cfg.offset_ticks * cfg.tick_size
        if direction == "long":
            return entry + fee_adj + tick_adj
        return entry - fee_adj - tick_adj

    def check_breakeven(
        self,
        entry:         float,
        current_stop:  float,
        direction:     str,
        current_r:     float,
        activated:     bool,
    ) -> float | None:
        """Return a new stop price if early breakeven should activate, else None.

        Monotonic guarantee: only returns a price that moves the stop
        in the profitable direction (never widens the stop).
        """
        if not self._be.enabled or activated or current_r <= self._be.trigger_r:
            return None

        be = self.breakeven_stop(entry, direction)
        if direction == "long" and be > current_stop:
            logger.info(
                "Breakeven triggered: r=%.2fR be_price=%.2f prev_stop=%.2f",
                current_r, be, current_stop,
            )
            self.metrics.be_activations += 1
            return be
        if direction == "short" and be < current_stop:
            logger.info(
                "Breakeven triggered: r=%.2fR be_price=%.2f prev_stop=%.2f",
                current_r, be, current_stop,
            )
            self.metrics.be_activations += 1
            return be
        return None

    def record_breakeven_exit(self, pnl_saved: float) -> None:
        """Record that a breakeven stop fired (saved a losing trade)."""
        self.metrics.be_exits += 1
        if pnl_saved > 0:
            self.metrics.be_pnl_saved.append(pnl_saved)

    # ── Upgrade 3: Momentum Score ──────────────────────────────────────────────

    def momentum_score(self, features, direction: str) -> float:
        """Exit momentum score 0–100. Higher = stronger trend = hold more.

        Weights:
          OFI alignment         25%
          Trade aggression      25%
          Book pressure         20%
          Volume expansion      15%
          VWAP alignment        10%
          ATR expansion          5%
        """
        f = features
        is_long = direction == "long"

        ofi_score  = 100.0 if (f.weighted_ofi > 0) == is_long else 0.0
        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100.0
        bp_score   = 100.0 if (f.book_pressure > 0) == is_long else 0.0
        vol_score  = f.volume_percentile
        vwap_score = 100.0 if (f.mark_price > f.vwap) == is_long else 0.0
        atr_score  = f.atr_percentile

        return min(100.0, (
            ofi_score  * 0.25 +
            aggr_score * 0.25 +
            bp_score   * 0.20 +
            vol_score  * 0.15 +
            vwap_score * 0.10 +
            atr_score  * 0.05
        ))

    # ── Upgrade 3: Scaling ─────────────────────────────────────────────────────

    def compute_scale(
        self, total_contracts: int, features, direction: str
    ) -> tuple[int, int, int]:
        """Return (tp1_contracts, tp2_contracts, runner_contracts).

        Invariant:  tp1 + tp2 + runner == total_contracts
        Each non-zero component is ≥ 1.

        Disabled or total < 3 → legacy 50/50 split with runner=0.
        """
        if not self._scale.enabled or total_contracts < 3:
            half = total_contracts // 2
            remaining = max(1, total_contracts - half)
            return half, remaining, 0

        score = self.momentum_score(features, direction)
        level = self._find_level(score)
        runner_pct = max(0.0, 1.0 - level.tp1_pct - level.tp2_pct)

        # Allocate tp1 and tp2 first (both guaranteed ≥ 1); runner gets the rest.
        # This prevents rounding from pushing the sum above total_contracts.
        tp1_ct = max(1, round(total_contracts * level.tp1_pct))
        tp2_ct = max(1, round(total_contracts * level.tp2_pct))
        if tp1_ct + tp2_ct > total_contracts:
            # Edge case: small position can't fit both at their rounded sizes
            tp1_ct = max(1, total_contracts - 1)
            tp2_ct = 1
        runner_ct = total_contracts - tp1_ct - tp2_ct  # always ≥ 0

        logger.info(
            "Scale: score=%.1f level_min=%.0f tp1=%d tp2=%d runner=%d total=%d",
            score, level.momentum_min, tp1_ct, tp2_ct, runner_ct, total_contracts,
        )
        self.metrics.tp1_exit_pcts.append(tp1_ct / total_contracts)
        self.metrics.tp2_exit_pcts.append(tp2_ct / total_contracts)
        return tp1_ct, tp2_ct, runner_ct

    def _find_level(self, score: float) -> ScaleLevel:
        levels = sorted(self._scale.levels, key=lambda l: -l.momentum_min)
        for lvl in levels:
            if score >= lvl.momentum_min:
                return lvl
        return levels[-1]

    # ── Trade quality accounting ───────────────────────────────────────────────

    def record_trade_quality(
        self,
        peak_total_pnl:  float,
        final_total_pnl: float,
        risk_dollars:    float,
        post_tp1_pnl:    float,
    ) -> None:
        """Capture give-back and move-capture metrics at trade close."""
        if peak_total_pnl > 0:
            captured = max(0.0, final_total_pnl / peak_total_pnl)
            self.metrics.captured_moves.append(round(captured, 4))
            self.metrics.pnl_given_back.append(max(0.0, peak_total_pnl - final_total_pnl))
        if risk_dollars > 0 and post_tp1_pnl != 0.0:
            self.metrics.r_after_tp1.append(round(post_tp1_pnl / risk_dollars, 3))

    def record_runner_return(self, pnl: float) -> None:
        self.metrics.runner_returns.append(pnl)

# trend_scalp.py
from __future__ import annotations

from models import FeatureSnapshot, Regime
from strategy_base import BaseStrategy, StrategyResult
from trend_continuation import _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT

_STRATEGY_ID = "trend_scalp"

# Wide-stop, quick-target scalp regime. UNPROVEN out-of-sample -- validated
# only in-sample via tools/ohlcv_backtest.py's stop x target sweep against
# 26 days of real historical OHLCV (no true holdout was possible at these
# stop distances given the data available). See
# docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md.
# stop_mult=18.0 matches the sweep's stop_mult=18; tp1_atr_mult=3.24 is
# stop_mult(18.0) x the sweep's target_mult(0.18) -- NOT 0.18 directly, since
# the sweep's target_mult was relative to the swept stop distance, not raw ATR.
SCALP_REGIME = Regime(
    label="S",
    stop_mult=18.0,
    trail_mult=18.0,   # unused: this strategy's positions never reach RUNNER
                       # state (trade_manager.py forces tp1_pct=1.0/tp2_pct=0.0
                       # for strategy_id=="trend_scalp") -- set equal to
                       # stop_mult only so this is never a confusing smaller value.
    score_threshold=0.0,   # unused: no graduated score gate on this strategy,
                           # only the three binary gates below plus fixed confidence
    urgency_mult=1.0,
)

_STOP_MULT      = 18.0
_TP1_ATR_MULT   = 3.24    # = stop_mult(18.0) * target_mult(0.18) from the sweep
_TP2_ATR_MULT   = 3.24    # same as TP1 -- irrelevant once trade_manager.py forces
                          # tp2_pct=0.0 for this strategy_id; kept equal to TP1
                          # only so it's never a smaller, confusing value if inspected.
_CONFIDENCE     = 70.0    # fixed; below trend_continuation's typical 80-95 so
                          # routing ties (same bar, multiple strategies fire) go
                          # to the more-scored existing strategy


class TrendScalpStrategy(BaseStrategy):
    """Wide-stop, quick-target scalp: trades WITH the higher-timeframe trend,
    using a much wider stop than trend_continuation but a proportionally
    much smaller target. UNPROVEN out-of-sample; monitored experiment only
    -- see the design spec for the full mechanism and honesty caveats.
    """

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        f = features

        if f.bandwidth_percentile < _MIN_BANDWIDTH_PCT:
            return None
        if f.atr_percentile < _MIN_ATR_PCT:
            return None
        if f.volume_percentile < _MIN_VOLUME_PCT:
            return None
        if f.trend_ema == 0.0:
            return None   # not yet warmed up -- direction cannot be determined safely

        direction = "long" if f.mark_price > f.trend_ema else "short"

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=_CONFIDENCE,
            stop_distance=f.atr_14 * _STOP_MULT,
            tp1_atr_mult=_TP1_ATR_MULT,
            tp2_atr_mult=_TP2_ATR_MULT,
            regime=SCALP_REGIME,
            features=features,
            diagnostic={
                "bandwidth_pct": round(f.bandwidth_percentile, 1),
                "atr_pct":       round(f.atr_percentile, 1),
                "volume_pct":    round(f.volume_percentile, 1),
                "trend_ema":     round(f.trend_ema, 2),
            },
        )

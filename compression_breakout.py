# compression_breakout.py
from __future__ import annotations

from models import FeatureSnapshot
from research import ResearchEngine
from strategy_base import BaseStrategy, StrategyResult

_STRATEGY_ID = "compression_breakout"

# Suspended: CB score (avg 82.9 winners vs 82.6 losers) has zero discriminating power
# across 19 trades. Re-enable once entry signal quality is understood.
_SUSPENDED = True


class CompressionBreakoutStrategy(BaseStrategy):
    """Compression breakout: fires only when bandwidth_percentile < 10 (squeeze).

    Mathematically identical to the original ResearchEngine + SignalEngine
    squeeze/score/conditions pipeline. research.py is not modified.
    """

    def __init__(self, has_funding: bool = True) -> None:
        self._has_funding = has_funding
        self._engine = ResearchEngine(has_funding=has_funding)

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        if _SUSPENDED:
            return None

        result = self._engine.analyse(features)

        # Hard squeeze gate — identical to original signal_engine.py line 84
        if not result.squeeze_active:
            return None

        regime = result.regime
        long_q = result.long_score >= regime.score_threshold
        short_q = result.short_score >= regime.score_threshold

        if not long_q and not short_q:
            return None

        if long_q and short_q:
            direction = "long" if result.long_score >= result.short_score else "short"
        elif long_q:
            direction = "long"
        else:
            direction = "short"

        f = features
        if direction == "long":
            # Identical to signal_engine.py lines 129-133 (funding moved to SignalEngine)
            if not (f.weighted_ofi > 0 and f.delta_vol > 0 and f.aggressive_buy_pct > 0.55):
                return None
        else:
            # Identical to signal_engine.py lines 138-143 (funding moved to SignalEngine)
            if not (f.weighted_ofi < 0 and f.delta_vol < 0 and f.aggressive_sell_pct > 0.55):
                return None

        confidence = result.long_score if direction == "long" else result.short_score

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=confidence,
            stop_distance=f.atr_14 * regime.stop_mult,
            # Fixed 2:1 R:R (2026-07-18): matches trend_continuation's exit
            # structure exactly -- TP1=1.0R, TP2=1.5R, third level (TP3=2.0R,
            # full close, 35/35/30 split, no runner) computed in
            # trade_manager.py's shared strategy_id-scoped override. See
            # docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md.
            tp1_atr_mult=1.0,
            tp2_atr_mult=1.5,
            regime=regime,
            features=features,
            diagnostic={
                "squeeze": True,
                "long_score": round(result.long_score, 2),
                "short_score": round(result.short_score, 2),
                "regime": regime.label,
            },
        )

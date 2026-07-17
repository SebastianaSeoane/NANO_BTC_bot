# trend_continuation.py
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, Regime
from strategy_base import BaseStrategy, StrategyResult

_STRATEGY_ID = "trend_continuation"

# Trend regime: tighter stop (1.0x ATR), moderate trail (1.5x), lower threshold (70)
TREND_REGIME = Regime(
    label="T",
    stop_mult=1.0,
    trail_mult=1.5,
    score_threshold=70.0,
    urgency_mult=1.0,
)

_MIN_BANDWIDTH_PCT = 50.0   # must be in expansion, not squeeze
_MIN_ATR_PCT       = 35.0   # volatility must be present (not a dead market)
_MIN_VOLUME_PCT    = 50.0   # above-average volume required
_MIN_AGGRESSION    = 0.60   # buy (or sell) pct threshold
_SCORE_THRESHOLD   = 80.0   # raised from 70: 70-80 bucket was -3.06R on 12 trades
# Independently re-verified 2026-07-17 against the current 39-position dataset:
# score 70-80 (11 trades) = -$304.57 net, confirming the original claim. But
# score >= 80 (13 trades) is STILL -$305.46 net (46% win rate) — raising the
# floor removed the worst bucket without making the survivors profitable.
# entry_score has ~zero linear correlation with outcome (r=-0.03, n=39).
# Conclusion: this threshold is a real, justified exclusion — not sufficient
# on its own. The score components measure "is momentum happening now", not
# "will it follow through" — a higher-timeframe trend-alignment filter is
# under evaluation as a complementary signal (see project analysis notes).


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class TrendContinuationStrategy(BaseStrategy):
    """Trend continuation: fires during bandwidth expansion (bandwidth_pct >= 50).

    Intentionally targets the market conditions that CompressionBreakoutStrategy
    ignores. Uses its own OFI history for adaptive normalisation.
    """

    def __init__(self) -> None:
        self._ofi_history: deque[float] = deque(maxlen=100)

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def _sigma(self) -> float:
        if len(self._ofi_history) < 2:
            return 1.0
        lst = list(self._ofi_history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, features: FeatureSnapshot, direction: str) -> float:
        f = features
        is_long = direction == "long"
        sigma = self._sigma()

        ofi_val   = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, sigma)

        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # VWAP alignment: 100 if price is on the trend side of VWAP, else 50
        if f.vwap > 0:
            vwap_aligned = (f.mark_price > f.vwap) if is_long else (f.mark_price < f.vwap)
            vwap_score = 100.0 if vwap_aligned else 50.0
        else:
            vwap_score = 50.0

        vol_score = f.volume_percentile

        # ATR expansion: 100 at 50th percentile, capped at 100
        atr_exp_score = min(100.0, f.atr_percentile * 2.0)

        bw_exp_score = f.bandwidth_percentile

        return (
            ofi_score    * 0.30 +
            aggr_score   * 0.25 +
            vwap_score   * 0.15 +
            vol_score    * 0.15 +
            atr_exp_score * 0.10 +
            bw_exp_score * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        f = features
        self._ofi_history.append(f.weighted_ofi)

        # Must be in expansion (opposite of squeeze)
        if f.bandwidth_percentile < _MIN_BANDWIDTH_PCT:
            return None

        # Must have meaningful volatility
        if f.atr_percentile < _MIN_ATR_PCT:
            return None

        # Must have above-average volume
        if f.volume_percentile < _MIN_VOLUME_PCT:
            return None

        # Determine direction from flow
        long_ok  = (f.weighted_ofi > 0 and f.delta_vol > 0
                    and f.aggressive_buy_pct  > _MIN_AGGRESSION)
        short_ok = (f.weighted_ofi < 0 and f.delta_vol < 0
                    and f.aggressive_sell_pct > _MIN_AGGRESSION)

        if not long_ok and not short_ok:
            return None

        if long_ok:
            direction = "long"
        else:
            direction = "short"

        confidence = self._score(f, direction)
        if confidence < _SCORE_THRESHOLD:
            return None

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=confidence,
            stop_distance=f.atr_14 * TREND_REGIME.stop_mult,
            # Fixed 2:1 R:R restructure (2026-07-17): the prior momentum-adaptive
            # structure's TP1 (0.75R) required a ~57.1% win rate to break even
            # against this strategy's actual ~46% win rate -- a core driver of
            # negative expectancy all session. TP1=1.0R, TP2=1.5R here; the
            # third level (TP3=2.0R, full close, 35/35/30 split, no runner) is
            # computed directly in trade_manager.py's strategy_id-scoped
            # override, not a StrategyResult field. See
            # docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md.
            tp1_atr_mult=1.0,
            tp2_atr_mult=1.5,
            regime=TREND_REGIME,
            features=features,
            diagnostic={
                "bandwidth_pct": round(f.bandwidth_percentile, 1),
                "atr_pct":       round(f.atr_percentile, 1),
                "volume_pct":    round(f.volume_percentile, 1),
                "ofi":           round(f.weighted_ofi, 2),
            },
        )

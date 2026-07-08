from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, Regime, ResearchResult

_REGIME_A = Regime(label="A", stop_mult=1.0, trail_mult=1.5, score_threshold=82.0, urgency_mult=0.5)
_REGIME_B = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=83.0, urgency_mult=1.0)
_REGIME_C = Regime(label="C", stop_mult=2.0, trail_mult=2.5, score_threshold=80.0, urgency_mult=1.5)


def _classify_regime(f: FeatureSnapshot) -> Regime:
    if f.atr_percentile < 33 and f.bandwidth_percentile < 33:
        return _REGIME_A
    if f.atr_percentile > 66 or f.bandwidth_percentile > 66:
        return _REGIME_C
    return _REGIME_B


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class ResearchEngine:
    def __init__(self, has_funding: bool = True) -> None:
        self._has_funding = has_funding
        self._ofi_history: deque[float] = deque(maxlen=100)
        self._bp_history: deque[float] = deque(maxlen=100)

    def _sigma(self, history: deque) -> float:
        if len(history) < 2:
            return 1.0
        lst = list(history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, f: FeatureSnapshot, squeeze: bool, regime: Regime,
               direction: str) -> float:
        sigma_ofi = self._sigma(self._ofi_history)
        sigma_bp = self._sigma(self._bp_history)

        is_long = direction == "long"

        # weighted_OFI 25%
        ofi_val = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, sigma_ofi)

        # trade_aggression 20%
        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # compression 15%
        comp_score = 100.0 if squeeze else 0.0

        # funding_alignment 10%
        if self._has_funding:
            if is_long:
                fund_score = 100.0 if f.funding_rate <= 0 else 0.0
            else:
                fund_score = 100.0 if f.funding_rate >= 0 else 0.0
        else:
            # Dated futures have no funding — neutral contribution preserves other scores
            fund_score = 50.0

        # volume_expansion 10%
        vol_score = f.volume_percentile

        # book_pressure 10%
        bp_val = f.book_pressure if is_long else -f.book_pressure
        bp_score = _tanh_norm(bp_val, sigma_bp)

        # regime 5%
        regime_score = {"A": 100.0, "B": 100.0, "C": 100.0}[regime.label]

        # spread_quality 5%
        spread_score = max(0.0, 100.0 - f.spread_bps * 10)

        # OI_confirmation 5%
        oi_score = 100.0 if f.open_interest_change > 0 else 0.0

        return (
            ofi_score    * 0.25 +
            aggr_score   * 0.20 +
            comp_score   * 0.15 +
            fund_score   * 0.10 +
            vol_score    * 0.10 +
            bp_score     * 0.10 +
            regime_score * 0.05 +
            spread_score * 0.05 +
            oi_score     * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> ResearchResult:
        regime = _classify_regime(features)
        squeeze = features.bandwidth_percentile < 10.0
        self._ofi_history.append(features.weighted_ofi)
        self._bp_history.append(features.book_pressure)
        long_score = self._score(features, squeeze, regime, "long")
        short_score = self._score(features, squeeze, regime, "short")
        return ResearchResult(
            timestamp=features.timestamp,
            regime=regime,
            squeeze_active=squeeze,
            long_score=long_score,
            short_score=short_score,
            features=features,
        )

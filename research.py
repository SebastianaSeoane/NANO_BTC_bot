"""research.py — Compression Breakout signal research engine.

Score formula revision (Phase 2 — Analytics Integrity):

REMOVED dead-weight components that provided zero discrimination for BIT futures:
  - comp_score (15% weight): CB requires squeeze as a hard gate, so this was
    always 100.0 inside CB — contributed a fixed 15 pts to every entry.
  - regime_score (5% weight): returned 100.0 for all three labels — placeholder
    logic that was never implemented with real discriminatory content.
  - fund_score (10% weight): BIT is a dated futures contract with no funding rate,
    so has_funding=False always returned 50.0 — a fixed 5 pt floor.

These three components collectively added 25 fixed points to every CB score,
compressing the effective discrimination range from 100 pts down to ~75 pts.
This is why winner avg score (81.1) ≈ loser avg score (80.0) in the live data.

NEW weights (sum to 1.0):
  OFI           40%   (was 25%) — the strongest live predictor
  Aggression    30%   (was 20%) — trade-tape directional conviction
  Volume        10%   (unchanged)
  Book pressure 10%   (unchanged)
  Spread         5%   (unchanged)
  OI change      5%   (unchanged)
"""
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, ResearchResult
from regime import classify_regime  # single source of truth


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class ResearchEngine:
    def __init__(self, has_funding: bool = True) -> None:
        # has_funding kept for API compatibility; BIT always passes False.
        # No longer used inside _score (fund_score removed).
        self._has_funding = has_funding
        self._ofi_history: deque[float] = deque(maxlen=100)
        self._bp_history: deque[float] = deque(maxlen=100)

    def _sigma(self, history: deque) -> float:
        if len(history) < 2:
            return 1.0
        lst = list(history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, f: FeatureSnapshot, direction: str) -> float:
        """Compute entry quality score 0–100.

        Only components that actually vary per trade are included.
        See module docstring for the reasoning behind each removed component.
        """
        sigma_ofi = self._sigma(self._ofi_history)
        sigma_bp  = self._sigma(self._bp_history)

        is_long = direction == "long"

        # OFI — 40%: tanh-normalised relative to its own recent distribution
        ofi_val   = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, sigma_ofi)

        # Trade aggression — 30%: fraction of tape in our direction
        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # Volume expansion — 10%
        vol_score = f.volume_percentile

        # Book pressure — 10%: tanh-normalised
        bp_val    = f.book_pressure if is_long else -f.book_pressure
        bp_score  = _tanh_norm(bp_val, sigma_bp)

        # Spread quality — 5%: tighter spread = better fill
        spread_score = max(0.0, 100.0 - f.spread_bps * 10)

        # Open-interest confirmation — 5%: rising OI supports the move
        oi_score = 100.0 if f.open_interest_change > 0 else 0.0

        return (
            ofi_score    * 0.40 +
            aggr_score   * 0.30 +
            vol_score    * 0.10 +
            bp_score     * 0.10 +
            spread_score * 0.05 +
            oi_score     * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> ResearchResult:
        regime  = classify_regime(features)
        squeeze = features.bandwidth_percentile < 10.0
        self._ofi_history.append(features.weighted_ofi)
        self._bp_history.append(features.book_pressure)
        long_score  = self._score(features, "long")
        short_score = self._score(features, "short")
        return ResearchResult(
            timestamp=features.timestamp,
            regime=regime,
            squeeze_active=squeeze,
            long_score=long_score,
            short_score=short_score,
            features=features,
        )

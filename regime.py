"""regime.py — Single source of truth for regime classification.

Previously the same logic lived in both research.py and signal_engine.py,
creating a silent divergence risk. All callers now import from here.
"""
from __future__ import annotations

from models import FeatureSnapshot, Regime

# ── Regime constants ──────────────────────────────────────────────────────────

REGIME_A = Regime(label="A", stop_mult=1.0, trail_mult=1.5, score_threshold=82.0, urgency_mult=0.5)
REGIME_B = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=83.0, urgency_mult=1.0)
REGIME_C = Regime(label="C", stop_mult=2.0, trail_mult=2.5, score_threshold=80.0, urgency_mult=1.5)

# Back-compat aliases used by existing research.py tests / internal references
_REGIME_A = REGIME_A
_REGIME_B = REGIME_B
_REGIME_C = REGIME_C


def classify_regime(f: FeatureSnapshot) -> Regime:
    """Classify market regime from ATR and bandwidth percentiles.

    A — low volatility, tight bands  → tightest stop (1.0×ATR)
    B — moderate conditions          → medium stop   (1.5×ATR)
    C — high volatility or expansion → widest stop   (2.0×ATR)
    """
    if f.atr_percentile < 33 and f.bandwidth_percentile < 33:
        return REGIME_A
    if f.atr_percentile > 66 or f.bandwidth_percentile > 66:
        return REGIME_C
    return REGIME_B

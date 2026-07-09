# strategy_base.py
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from models import FeatureSnapshot, Regime


@dataclass
class StrategyResult:
    strategy_id: str
    direction: str           # "long" | "short"
    confidence: float        # 0-100; maps to Signal.score
    stop_distance: float     # ATR-based stop distance (price units)
    tp1_atr_mult: float      # TP1 = entry ± atr_14 * tp1_atr_mult
    tp2_atr_mult: float      # TP2 = entry ± atr_14 * tp2_atr_mult
    regime: Regime
    features: FeatureSnapshot
    diagnostic: dict = field(default_factory=dict)


@dataclass
class RouterResult:
    timestamp: float
    selected: StrategyResult | None    # winning strategy (or None if none triggered)
    candidates: list[StrategyResult]   # all strategies that triggered this bar
    features: FeatureSnapshot


class BaseStrategy(ABC):
    @property
    @abstractmethod
    def strategy_id(self) -> str:
        """Unique identifier string for this strategy."""

    @abstractmethod
    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        """Evaluate features; return StrategyResult if a signal is valid, else None."""

# strategy_router.py
from __future__ import annotations
import logging

from models import FeatureSnapshot
from strategy_base import BaseStrategy, RouterResult, StrategyResult

logger = logging.getLogger(__name__)


class StrategyRouter:
    """Evaluates all registered strategies per bar; selects the highest-confidence winner."""

    def __init__(self, strategies: list[BaseStrategy]) -> None:
        self._strategies = strategies

    def evaluate_all(self, features: FeatureSnapshot) -> RouterResult:
        candidates: list[StrategyResult] = []
        for strat in self._strategies:
            try:
                result = strat.analyse(features)
            except Exception as exc:
                logger.warning("Strategy %s raised: %s", strat.strategy_id, exc)
                result = None
            if result is not None:
                candidates.append(result)

        selected: StrategyResult | None = None
        if candidates:
            selected = max(candidates, key=lambda r: r.confidence)
            if len(candidates) > 1:
                rejected = [c.strategy_id for c in candidates if c is not selected]
                logger.info(
                    "Router selected %s (confidence=%.1f) over %s",
                    selected.strategy_id, selected.confidence, rejected,
                )

        return RouterResult(
            timestamp=features.timestamp,
            selected=selected,
            candidates=candidates,
            features=features,
        )

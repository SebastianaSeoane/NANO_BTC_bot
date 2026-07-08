# execution_analytics.py
from __future__ import annotations
import logging
from collections import deque
from models import ExecutionRecord

logger = logging.getLogger(__name__)

_DEFAULT_MAX = 1000


class ExecutionAnalytics:
    """Stores per-fill execution quality records for analysis.

    The ExecutionEngine appends records here on every fill.
    Does not affect order placement or strategy logic.
    """

    def __init__(self, max_records: int = _DEFAULT_MAX) -> None:
        self.records: deque[ExecutionRecord] = deque(maxlen=max_records)

    def record(self, rec: ExecutionRecord) -> None:
        self.records.append(rec)
        logger.debug(
            "EXEC  dir=%s  contracts=%d  expected=%.2f  fill=%.2f  "
            "slip=%.2f ticks  latency=%.0fms  maker=%s",
            rec.direction, rec.contracts, rec.expected_price, rec.fill_price,
            rec.slippage_ticks, rec.latency_ms, rec.is_maker,
        )

    def summary(self) -> dict:
        if not self.records:
            return {
                "total_fills": 0,
                "avg_latency_ms": None,
                "max_latency_ms": None,
                "avg_slippage_ticks": None,
                "max_slippage_ticks": None,
                "maker_rate_pct": None,
            }
        latencies = [r.latency_ms for r in self.records]
        slippages = [r.slippage_ticks for r in self.records]
        makers = sum(1 for r in self.records if r.is_maker)
        n = len(self.records)
        return {
            "total_fills":         n,
            "avg_latency_ms":      round(sum(latencies) / n, 1),
            "max_latency_ms":      round(max(latencies), 1),
            "avg_slippage_ticks":  round(sum(slippages) / n, 4),
            "max_slippage_ticks":  round(max(slippages), 4),
            "maker_rate_pct":      round(makers / n * 100, 2),
        }

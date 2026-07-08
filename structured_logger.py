"""Structured JSON event logger.

Appends one JSON object per line to logs/structured.jsonl.
Each record is self-contained and fully describes the event.
"""
from __future__ import annotations
import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)


class StructuredLogger:
    """Appends structured JSON events to a file.

    Thread-safe via the GIL (single-threaded asyncio). Does not use
    asyncio — writes are synchronous to avoid adding latency to the
    event loop (the file is local and writes are small).
    """

    def __init__(self, log_dir: str, filename: str = "structured.jsonl") -> None:
        os.makedirs(log_dir, exist_ok=True)
        self._path = os.path.join(log_dir, filename)

    def log(self, event: str, **fields: Any) -> None:
        record = {"ts": time.time(), "event": event, **fields}
        try:
            with open(self._path, "a") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception as exc:
            logger.warning("StructuredLogger write failed: %s", exc)

    def log_signal_generated(
        self, contract: str, direction: str, score: float, regime: str,
        equity: float, contracts: int, entry_price: float,
    ) -> None:
        self.log(
            "signal_generated",
            contract=contract, direction=direction, score=round(score, 3),
            regime=regime, equity=round(equity, 2),
            contracts=contracts, entry_price=round(entry_price, 2),
        )

    def log_position_opened(
        self, contract: str, direction: str, entry: float, contracts: int,
        stop: float, tp1: float, tp2: float, risk_dollars: float, leverage: float,
    ) -> None:
        self.log(
            "position_opened",
            contract=contract, direction=direction, entry=round(entry, 2),
            contracts=contracts, stop=round(stop, 2), tp1=round(tp1, 2),
            tp2=round(tp2, 2), risk_dollars=round(risk_dollars, 4),
            leverage=round(leverage, 3),
        )

    def log_position_closed(
        self, contract: str, direction: str, entry: float, exit_price: float,
        pnl: float, r_multiple: float, exit_reason: str, duration_s: float,
    ) -> None:
        self.log(
            "position_closed",
            contract=contract, direction=direction, entry=round(entry, 2),
            exit=round(exit_price, 2), pnl=round(pnl, 4),
            r_multiple=round(r_multiple, 3), exit_reason=exit_reason,
            duration_s=round(duration_s, 1),
        )

    def log_rollover(self, old_contract: str, new_contract: str) -> None:
        self.log("rollover_executed", old_contract=old_contract, new_contract=new_contract)

    def log_heartbeat(
        self, contract: str, equity: float, mark_price: float,
        days_to_expiry: int, is_near_expiry: bool,
    ) -> None:
        self.log(
            "heartbeat",
            contract=contract, equity=round(equity, 2),
            mark_price=round(mark_price, 2),
            days_to_expiry=days_to_expiry, is_near_expiry=is_near_expiry,
        )

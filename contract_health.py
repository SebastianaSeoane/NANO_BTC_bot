# contract_health.py
from __future__ import annotations
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


class ContractHealthMonitor:
    """Background task that watches the active contract's health.

    Properties `is_healthy` and `entry_blocked` are consulted by callers
    (e.g. signal_task) to gate new entries. Does NOT modify strategy logic.
    """

    def __init__(
        self,
        contract_manager: object,
        metrics_queue: asyncio.Queue,
        check_interval_s: float = 60.0,
    ) -> None:
        self._cm = contract_manager
        self._metrics = metrics_queue
        self._interval = check_interval_s

    @property
    def entry_blocked(self) -> bool:
        """True when new entries should be blocked (near expiry or expired)."""
        return self._cm.is_near_expiry or self._cm.needs_rollover

    @property
    def is_healthy(self) -> bool:
        """False when the contract has expired and rollover is needed."""
        return not self._cm.needs_rollover

    async def run(self) -> None:
        """Continuously monitor contract health. Never returns normally."""
        while True:
            await asyncio.sleep(self._interval)
            ts = time.time()

            if self._cm.needs_rollover:
                logger.error(
                    "CONTRACT HEALTH: %s has expired — rollover required immediately",
                    self._cm.active_symbol,
                )
                await self._metrics.put({
                    "event": "contract_rollover_needed",
                    "ts": ts,
                    "symbol": self._cm.active_symbol,
                    "days_to_expiry": self._cm.days_to_expiry,
                })
            elif self._cm.is_near_expiry:
                logger.warning(
                    "CONTRACT HEALTH: %s near expiry — %d day(s) remaining, new entries blocked",
                    self._cm.active_symbol,
                    self._cm.days_to_expiry,
                )
                await self._metrics.put({
                    "event": "contract_near_expiry",
                    "ts": ts,
                    "symbol": self._cm.active_symbol,
                    "days_to_expiry": self._cm.days_to_expiry,
                })
            else:
                logger.debug(
                    "CONTRACT HEALTH: %s OK — %d days to expiry",
                    self._cm.active_symbol,
                    self._cm.days_to_expiry,
                )

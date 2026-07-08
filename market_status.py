# market_status.py
from __future__ import annotations
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


class MarketStatusMonitor:
    """Polls the exchange for trading availability.

    Sets `trading_available` based on the API response.
    Publishes metrics on halt and recovery. Does not affect strategy logic
    — callers read `trading_available` to gate entries.
    """

    def __init__(
        self,
        gateway: object,
        contract_manager: object,
        metrics_queue: asyncio.Queue,
        poll_interval_s: float = 120.0,
    ) -> None:
        self._gateway = gateway
        self._cm = contract_manager
        self._metrics = metrics_queue
        self._interval = poll_interval_s
        self.trading_available: bool = True  # optimistic until first poll
        self._was_halted: bool = False

    async def run(self) -> None:
        """Poll exchange status indefinitely."""
        while True:
            await asyncio.sleep(self._interval)
            symbol = self._cm.active_symbol
            try:
                status = await self._gateway.get_product_status(symbol)
                available = _is_tradeable(status)
            except Exception as exc:
                logger.warning("MarketStatusMonitor poll error: %s", exc)
                available = True  # assume up on error (fail-open for monitoring)

            if not available and not self._was_halted:
                logger.warning(
                    "MARKET STATUS: %s trading halted or disabled — new entries blocked",
                    symbol,
                )
                await self._metrics.put({
                    "event": "market_trading_halted",
                    "ts": time.time(),
                    "symbol": symbol,
                    "status": (status or {}).get("status", "unknown"),
                })
                self._was_halted = True

            elif available and self._was_halted:
                logger.info("MARKET STATUS: %s trading resumed", symbol)
                await self._metrics.put({
                    "event": "market_trading_resumed",
                    "ts": time.time(),
                    "symbol": symbol,
                })
                self._was_halted = False

            self.trading_available = available


def _is_tradeable(status: dict | None) -> bool:
    if status is None:
        return True  # fail-open: assume tradeable when API unreachable
    return (
        not status.get("trading_disabled", False)
        and not status.get("cancel_only", False)
        and not status.get("is_disabled", False)
    )

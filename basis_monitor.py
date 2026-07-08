# basis_monitor.py
from __future__ import annotations
import asyncio
import logging
import time
from typing import Callable

logger = logging.getLogger(__name__)


class BasisMonitor:
    """Computes spot–futures basis for diagnostics.

    Diagnostics only — does NOT influence trading decisions.

    Logs:
        Spot:    $109,850
        Future:  $109,910
        Basis:   +$60.00 (+0.055%)
    """

    def __init__(
        self,
        gateway: object,
        metrics_queue: asyncio.Queue,
        futures_price_fn: Callable[[], float],
        poll_interval_s: float = 60.0,
    ) -> None:
        self._gateway = gateway
        self._metrics = metrics_queue
        self._futures_price = futures_price_fn
        self._interval = poll_interval_s
        self.last_basis: float | None = None
        self.last_basis_pct: float | None = None

    async def run(self) -> None:
        """Poll spot price and compute basis indefinitely."""
        while True:
            await asyncio.sleep(self._interval)
            try:
                spot = await self._gateway.get_spot_price()
                futures = self._futures_price()
                if spot is None or spot <= 0 or futures <= 0:
                    continue
                basis = futures - spot
                basis_pct = (basis / spot) * 100
                self.last_basis = basis
                self.last_basis_pct = basis_pct
                sign = "+" if basis >= 0 else ""
                logger.info(
                    "BASIS  spot=$%,.2f  future=$%,.2f  basis=%s$%.2f (%s%.4f%%)",
                    spot, futures, sign, basis, sign, basis_pct,
                )
                await self._metrics.put({
                    "event": "basis_update",
                    "ts": time.time(),
                    "spot": round(spot, 2),
                    "futures": round(futures, 2),
                    "basis": round(basis, 2),
                    "basis_pct": round(basis_pct, 4),
                })
            except Exception as exc:
                logger.debug("BasisMonitor poll error: %s", exc)

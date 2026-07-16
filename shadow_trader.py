from __future__ import annotations
import asyncio
import logging
import time

from instrument import Instrument
from models import SizedSignal

logger = logging.getLogger(__name__)

_ENTERED  = 0
_TP1_HIT  = 1


class _ShadowPosition:
    """Mirrors the real TradeManager FSM without touching the exchange."""

    def __init__(self, sized: SizedSignal, entry_price: float, cv: float,
                 fee_pct: float = 0.0) -> None:
        self.direction  = sized.signal.direction
        self.contracts  = sized.contracts
        self.entry      = entry_price
        self.stop       = sized.initial_stop
        self.tp1        = sized.tp1
        self.tp2        = sized.tp2
        self.state      = _ENTERED
        self.opened_at  = time.monotonic()
        self._cv        = cv
        self._fee_pct   = fee_pct
        # TP1 closes half; remaining rides to TP2
        half            = max(1, sized.contracts // 2)
        self._half      = half
        self._rest      = sized.contracts - half
        self._realized  = 0.0

    def _fees(self, exit_price: float, contracts: int) -> float:
        """Round-trip fees for a closed chunk (entry + exit notional × taker rate)."""
        return (self.entry + exit_price) * contracts * self._cv * self._fee_pct

    def update(self, mark: float) -> dict | None:
        """Return close record when position is finished, else None."""
        is_long = self.direction == "long"

        # P&L: price_change × contracts × contract_size BTC/contract, net of fees
        if self.state == _ENTERED:
            if (is_long and mark <= self.stop) or (not is_long and mark >= self.stop):
                pnl = ((self.stop - self.entry) * self.contracts * self._cv * (1 if is_long else -1)
                       - self._fees(self.stop, self.contracts))
                return self._close(self.stop, "stop", self._realized + pnl)
            if (is_long and mark >= self.tp1) or (not is_long and mark <= self.tp1):
                pnl_half = ((self.tp1 - self.entry) * self._half * self._cv * (1 if is_long else -1)
                            - self._fees(self.tp1, self._half))
                self._realized += pnl_half
                self.stop   = self.entry   # move stop to breakeven
                self.state  = _TP1_HIT

        if self.state == _TP1_HIT:
            if (is_long and mark <= self.stop) or (not is_long and mark >= self.stop):
                pnl = ((self.stop - self.entry) * self._rest * self._cv * (1 if is_long else -1)
                       - self._fees(self.stop, self._rest))
                return self._close(self.stop, "be_stop", self._realized + pnl)
            if (is_long and mark >= self.tp2) or (not is_long and mark <= self.tp2):
                pnl = ((self.tp2 - self.entry) * self._rest * self._cv * (1 if is_long else -1)
                       - self._fees(self.tp2, self._rest))
                return self._close(self.tp2, "tp2", self._realized + pnl)

        return None

    def _close(self, exit_price: float, reason: str, total_pnl: float) -> dict:
        return {
            "direction":    self.direction,
            "entry":        round(self.entry, 2),
            "exit_price":   round(exit_price, 2),
            "exit_reason":  reason,
            "contracts":    self.contracts,
            "pnl":          round(total_pnl, 4),
            "duration_s":   int(time.monotonic() - self.opened_at),
            "ts":           time.time(),
        }


class ShadowTrader:
    """Simulates every valid signal through the same FSM without placing orders."""

    def __init__(self, diagnostics, instrument: "Instrument | None" = None) -> None:
        self._diag      = diagnostics
        self._cv        = instrument.contract_size if instrument is not None else 0.01
        self._fee_pct   = instrument.fee_taker_pct if instrument is not None else 0.0002
        self._positions: list[_ShadowPosition] = []

    def enter(self, sized: SizedSignal, mark_price: float) -> None:
        if mark_price <= 0:
            return
        pos = _ShadowPosition(sized, mark_price, self._cv, self._fee_pct)
        self._positions.append(pos)
        self._diag.record_shadow_open()
        logger.info(
            "Shadow ENTER %s %d ct @ %.2f | stop=%.2f tp1=%.2f tp2=%.2f",
            sized.signal.direction, sized.contracts, mark_price,
            sized.initial_stop, sized.tp1, sized.tp2,
        )

    def update(self, mark_price: float) -> None:
        if not self._positions or mark_price <= 0:
            return
        alive = []
        for pos in self._positions:
            result = pos.update(mark_price)
            if result is not None:
                self._diag.record_shadow_close(result)
                logger.info(
                    "Shadow EXIT %s pnl=%.2f via=%s dur=%ds",
                    result["direction"], result["pnl"],
                    result["exit_reason"], result["duration_s"],
                )
            else:
                alive.append(pos)
        self._positions = alive

    async def run(
        self,
        shadow_queue: asyncio.Queue,
        get_mark_price,
    ) -> None:
        while True:
            # Drain any new signals (non-blocking)
            while True:
                try:
                    sized = shadow_queue.get_nowait()
                    self.enter(sized, get_mark_price())
                    shadow_queue.task_done()
                except asyncio.QueueEmpty:
                    break
            self.update(get_mark_price())
            await asyncio.sleep(1.0)

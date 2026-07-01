from __future__ import annotations
import asyncio
import logging
import time
from datetime import datetime, timezone

from models import Position, TradeStats

logger = logging.getLogger(__name__)


class PortfolioSupervisor:
    def __init__(self, config) -> None:
        self._config = config
        self.halt: bool = False
        self.daily_drawdown: float = 0.0
        self.open_position: Position | None = None
        self._starting_equity: float = 0.0
        self._consecutive_losses: int = 0
        self._shutdown_requested: bool = False
        self._last_reset_day: int = -1  # UTC day-of-year for daily reset

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def consecutive_losses(self) -> int:
        return self._consecutive_losses

    # ------------------------------------------------------------------
    # Trade result recording
    # ------------------------------------------------------------------

    def record_trade(self, trade_stats: TradeStats) -> None:
        """Update consecutive_losses based on trade outcome."""
        if trade_stats.pnl >= 0:
            self.record_win()
        else:
            self.record_loss()

    def record_loss(self) -> None:
        self._consecutive_losses += 1

    def record_win(self) -> None:
        self._consecutive_losses = 0

    def request_shutdown(self) -> None:
        self._shutdown_requested = True

    # ------------------------------------------------------------------
    # Daily reset (UTC midnight)
    # ------------------------------------------------------------------

    def _maybe_daily_reset(self) -> None:
        """Reset daily counters at UTC midnight."""
        today = datetime.now(timezone.utc).timetuple().tm_yday
        if today != self._last_reset_day and self._last_reset_day != -1:
            logger.info("Daily reset: drawdown=%.4f consecutive_losses=%d",
                        self.daily_drawdown, self._consecutive_losses)
            self.daily_drawdown = 0.0
            self._consecutive_losses = 0
            self._starting_equity = 0.0  # recapture from next snapshot
        self._last_reset_day = today

    # ------------------------------------------------------------------
    # Circuit breaker checks
    # ------------------------------------------------------------------

    def _check_triggers(self, snapshot, gateway) -> str | None:
        cfg = self._config
        if self._starting_equity > 0:
            daily_pnl = snapshot.realized_pnl_today + snapshot.unrealized_pnl
            self.daily_drawdown = daily_pnl / self._starting_equity
        margin_usage = snapshot.margin_used / snapshot.equity if snapshot.equity > 0 else 0
        heartbeat_age = time.monotonic() - gateway.last_heartbeat_ts
        latency_ms = gateway.last_roundtrip_ms

        if self.daily_drawdown < -cfg.DAILY_DRAWDOWN_LIMIT:
            return f"daily_drawdown={self.daily_drawdown:.3f}"
        if margin_usage > 0.90:
            return f"margin_usage={margin_usage:.2f}"
        if self._consecutive_losses >= cfg.MAX_CONSECUTIVE_LOSSES:
            return f"consecutive_losses={self._consecutive_losses}"
        if heartbeat_age > cfg.HEARTBEAT_TIMEOUT_S:
            return f"heartbeat_age={heartbeat_age:.1f}s"
        if latency_ms > cfg.LATENCY_HALT_MS:
            return f"latency={latency_ms:.0f}ms"
        if self._shutdown_requested:
            return "shutdown_requested"
        return None

    async def _fire_circuit_breaker(self, reason: str, gateway,
                                    metrics_queue: asyncio.Queue) -> None:
        self.halt = True
        logger.critical("Circuit breaker fired: %s", reason)
        await metrics_queue.put({
            "event": "circuit_breaker",
            "ts": time.time(),
            "reason": reason,
        })
        try:
            await gateway.send("private/cancel_all_by_instrument", {
                "instrument_name": self._config.SYMBOL,
            })
        except Exception as exc:
            logger.error("Cancel all failed: %s", exc)
        try:
            await gateway.send("private/close_position", {
                "instrument_name": self._config.SYMBOL,
                "type": "market",
            })
        except Exception as exc:
            logger.error("Close position failed: %s", exc)
        raise SystemExit(f"Circuit breaker: {reason}")

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(
        self,
        get_snapshot,
        gateway,
        execution_engine,
        metrics_queue: asyncio.Queue,
    ) -> None:
        while True:
            await asyncio.sleep(1.0)
            self._maybe_daily_reset()
            snapshot = get_snapshot()
            if snapshot is None:
                continue
            if self._starting_equity == 0.0 and snapshot.equity > 0:
                self._starting_equity = snapshot.equity

            self.open_position = execution_engine.open_position
            trigger = self._check_triggers(snapshot, gateway)
            if trigger:
                await self._fire_circuit_breaker(trigger, gateway, metrics_queue)

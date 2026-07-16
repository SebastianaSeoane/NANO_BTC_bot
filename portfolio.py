from __future__ import annotations
import asyncio
import logging
import time
from datetime import date, datetime, timezone

from models import Position, TradeStats

logger = logging.getLogger(__name__)


class PortfolioMonitor:
    def __init__(self, config) -> None:
        self._config = config
        self.halt: bool = False
        self.daily_drawdown: float = 0.0
        self.open_position: Position | None = None
        self._paper_balance: float = float(getattr(config, "PAPER_BALANCE", 10000.0))
        self._starting_equity: float = 0.0  # captured from snapshot in run(); kept for backward compat
        self._daily_pnl: float = 0.0
        self._consecutive_losses: int = 0
        self._shutdown_requested: bool = False
        self._last_reset_date: date | None = None
        self._last_heartbeat_ts: float = time.monotonic()
        self._last_latency_ms: float = 0.0
        self._execution_engine = None
        self._performance_tracker = None
        self._daily_snapshot = None
        self._persist_balance = None
        self.closed_trades: list[TradeStats] = []

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def consecutive_losses(self) -> int:
        return self._consecutive_losses

    @property
    def equity(self) -> float:
        """Current paper trading balance."""
        return self._paper_balance

    # ------------------------------------------------------------------
    # Setter methods
    # ------------------------------------------------------------------

    def set_execution_engine(self, eng: object) -> None:
        """Inject the execution engine (used by circuit breaker to cancel orders)."""
        self._execution_engine = eng

    def set_performance_tracker(self, pt: object) -> None:
        """Inject the performance tracker for recording trade stats."""
        self._performance_tracker = pt

    def set_daily_snapshot(self, ds: object) -> None:
        """Inject the DailySnapshot so trades are recorded to it as they close
        (not replayed from full history at shutdown)."""
        self._daily_snapshot = ds

    def set_balance_persister(self, fn: object) -> None:
        """Inject a callable(balance: float) invoked after every balance change.

        Persisting on every close (not only clean shutdown) bounds the data lost
        on a crash to the currently-open position's unrealized P&L.
        """
        self._persist_balance = fn

    # ------------------------------------------------------------------
    # Public update methods
    # ------------------------------------------------------------------

    def update_heartbeat(self, ts: float) -> None:
        """Record a heartbeat timestamp from the gateway."""
        self._last_heartbeat_ts = ts

    def update_latency(self, ms: float) -> None:
        """Record a round-trip latency measurement."""
        self._last_latency_ms = ms
        if ms >= self._config.LATENCY_HALT_MS:
            self._halt(f"latency {ms:.0f}ms >= {self._config.LATENCY_HALT_MS}ms")

    def update_snapshot(self, snapshot) -> None:
        """Update equity and margin state from a MarketSnapshot."""
        # _equity and _margin_used were removed (dead code); _check_triggers
        # reads from self._paper_balance directly.
        pass

    # ------------------------------------------------------------------
    # Trade result recording
    # ------------------------------------------------------------------

    def record_trade(self, trade_stats: TradeStats) -> None:
        """Update paper balance, daily PnL and consecutive losses based on trade outcome."""
        self.closed_trades.append(trade_stats)
        pnl = trade_stats.pnl
        self._paper_balance += pnl
        self._daily_pnl += pnl
        if self._paper_balance > 0:
            self.daily_drawdown = max(0.0, -self._daily_pnl / self._paper_balance)

        if pnl >= 0:
            self._consecutive_losses = 0
        else:
            self._consecutive_losses += 1
            if self._consecutive_losses >= self._config.MAX_CONSECUTIVE_LOSSES:
                self._halt(f"consecutive losses {self._consecutive_losses}")

        if self.daily_drawdown >= self._config.DAILY_DRAWDOWN_LIMIT:
            self._halt(f"daily drawdown {self.daily_drawdown:.2%}")

        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(trade_stats)

        if self._daily_snapshot is not None:
            self._daily_snapshot.record_trade(
                strategy_id=trade_stats.strategy_id,
                direction=trade_stats.direction,
                pnl=trade_stats.pnl,
                r_multiple=trade_stats.r_multiple,
            )

        if self._persist_balance is not None:
            self._persist_balance(self._paper_balance)

    def credit_manual_close(self, pnl: float) -> None:
        """Update paper balance and daily PnL for a manual (operator) close.

        Manual closes bypass performance_tracker (analytics must remain unbiased),
        but the balance and drawdown gauges must still reflect real capital movement.
        Unlike record_trade() this does NOT touch consecutive_losses or emit a
        circuit-breaker check — operator overrides are intentional exits.
        """
        self._paper_balance += pnl
        self._daily_pnl += pnl
        if self._paper_balance > 0:
            self.daily_drawdown = max(0.0, -self._daily_pnl / self._paper_balance)

        if self._persist_balance is not None:
            self._persist_balance(self._paper_balance)

    def record_loss(self) -> None:
        self._consecutive_losses += 1

    def record_win(self) -> None:
        self._consecutive_losses = 0

    def request_shutdown(self) -> None:
        self._shutdown_requested = True

    # ------------------------------------------------------------------
    # Internal halt helper (synchronous)
    # ------------------------------------------------------------------

    def _halt(self, reason: str) -> None:
        """Set halt flag and log. Safe to call from non-async context."""
        self.halt = True
        logger.critical("Circuit breaker triggered: %s", reason)

    # ------------------------------------------------------------------
    # Daily reset (UTC midnight)
    # ------------------------------------------------------------------

    def _maybe_daily_reset(self) -> None:
        """Reset daily counters at UTC midnight."""
        today = datetime.now(timezone.utc).date()
        if self._last_reset_date is not None and today != self._last_reset_date:
            logger.info("Daily reset: drawdown=%.4f consecutive_losses=%d",
                        self.daily_drawdown, self._consecutive_losses)
            self.daily_drawdown = 0.0
            self._consecutive_losses = 0
            self._daily_pnl = 0.0
            self._starting_equity = 0.0  # recapture from next snapshot
        self._last_reset_date = today

    # ------------------------------------------------------------------
    # Circuit breaker checks
    # ------------------------------------------------------------------

    def _check_triggers(self, snapshot, gateway) -> str | None:
        cfg = self._config
        if self._paper_balance > 0:
            self.daily_drawdown = max(0.0, -self._daily_pnl / self._paper_balance)
        heartbeat_age = time.monotonic() - gateway.last_heartbeat_ts
        # last_roundtrip_ms is set by CoinbaseGateway._get() on each REST call; it is
        # stale between polls (same staleness caveat as heartbeat_age) but is the only
        # round-trip signal available since the WS feed has no request/reply latency.
        latency_ms = getattr(gateway, "last_roundtrip_ms", 0.0)

        if self.daily_drawdown >= cfg.DAILY_DRAWDOWN_LIMIT:
            return f"daily_drawdown={self.daily_drawdown:.3f}"
        if self._consecutive_losses >= cfg.MAX_CONSECUTIVE_LOSSES:
            return f"consecutive_losses={self._consecutive_losses}"
        if heartbeat_age >= cfg.HEARTBEAT_TIMEOUT_S:
            return f"heartbeat_age={heartbeat_age:.1f}s"
        if latency_ms >= cfg.LATENCY_HALT_MS:
            return f"latency_ms={latency_ms:.0f}"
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
        # Paper mode: cancel all simulated orders via execution_engine if available
        if self._execution_engine is not None:
            try:
                await self._execution_engine.cancel_all()
            except Exception as exc:
                logger.warning("cancel_all failed during circuit breaker: %s", exc)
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


# Backward-compatibility alias
PortfolioSupervisor = PortfolioMonitor

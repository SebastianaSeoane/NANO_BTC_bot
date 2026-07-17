from __future__ import annotations
import asyncio
import contextlib
import logging
import time
from uuid import uuid4

from models import ExecutionRecord, PaperOrder, Position, Trade

logger = logging.getLogger(__name__)


class ExecutionEngine:
    def __init__(self, config: "Config", metrics_queue: asyncio.Queue[dict], instrument=None) -> None:
        self._config = config
        self._metrics = metrics_queue
        self._trade_manager = None
        self._instrument = instrument
        self._analytics: object | None = None   # ExecutionAnalytics, set post-init
        self._enter_ts: float = 0.0             # wall-clock time at entry submission

        self.open_position: Position | None = None
        self.paper_orders: dict[str, PaperOrder] = {}

    def set_trade_manager(self, tm: object) -> None:
        self._trade_manager = tm

    def set_execution_analytics(self, analytics: object) -> None:
        self._analytics = analytics

    async def place_limit(
        self,
        direction: str,
        price: float,
        contracts: int,
        reduce_only: bool,
        post_only: bool = True,
    ) -> str:
        order_id = str(uuid4())
        self.paper_orders[order_id] = PaperOrder(
            id=order_id,
            direction=direction,
            price=price,
            contracts=contracts,
            order_type="limit",
            reduce_only=reduce_only,
            post_only=post_only,
            status="open",
            placed_at=time.monotonic(),
            is_maker=post_only,
        )
        return order_id

    async def cancel(self, order_id: str) -> None:
        if order_id in self.paper_orders:
            self.paper_orders[order_id].status = "cancelled"

    async def cancel_all(self) -> None:
        for order in self.paper_orders.values():
            if order.status == "open":
                order.status = "cancelled"

    def prune_closed_orders(self, max_age_s: float = 3600.0) -> None:
        """Remove filled/cancelled orders older than max_age_s to bound dict growth.

        Called after each position closes. Orders newer than max_age_s are kept
        so that any in-flight cancel/fill race can still find the order.
        """
        cutoff = time.monotonic() - max_age_s
        to_remove = [
            oid for oid, o in self.paper_orders.items()
            if o.status != "open" and o.placed_at < cutoff
        ]
        for oid in to_remove:
            del self.paper_orders[oid]

    def check_fills(self, trades: list[Trade]) -> list[tuple[str, float]]:
        filled: list[tuple[str, float]] = []
        for order_id, order in list(self.paper_orders.items()):
            if order.status != "open":
                continue
            is_stop = order.reduce_only and not order.post_only
            for trade in trades:
                if order.direction == "long":
                    # long: fill when price reaches or goes below limit (stop = short dir, so inverted)
                    should_fill = trade.price >= order.price if is_stop else trade.price <= order.price
                else:
                    # short: fill when price reaches or goes above limit (stop = long dir, so inverted)
                    should_fill = trade.price <= order.price if is_stop else trade.price >= order.price
                if should_fill:
                    order.status = "filled"
                    # A stop can't guarantee execution at its trigger price during
                    # a fast move -- fill at the actual print, which may be past
                    # (worse than) the stop level. A resting TP/entry limit fills
                    # at its own price: it was already sitting in the book there.
                    fill_price = trade.price if is_stop else order.price
                    order.fill_price = fill_price
                    filled.append((order_id, fill_price))
                    break
        return filled

    async def _enter(self, sized) -> None:
        if self.open_position is not None:
            logger.warning("_enter ignored: position already open")
            return
        entry_price = sized.entry_price
        self._enter_ts = time.time()
        t0 = time.monotonic()
        order_id = await self.place_limit(
            sized.signal.direction, entry_price, sized.contracts,
            reduce_only=False, post_only=True,
        )
        deadline = t0 + self._config.MAX_QUEUE_SECS

        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            order = self.paper_orders.get(order_id)
            if order and order.status == "filled":
                fill_p = order.fill_price or entry_price
                self.open_position = Position(
                    direction=sized.signal.direction,
                    contracts=sized.contracts,
                    entry_price=fill_p,
                    stop=sized.initial_stop,
                    tp1=sized.tp1,
                    tp2=sized.tp2,
                    fsm_state=0,
                    opened_at=time.monotonic(),
                )
                if self._analytics is not None:
                    tick_size = self._instrument.tick_size if self._instrument is not None else 5.0
                    slippage_ticks = (fill_p - sized.entry_price) / tick_size
                    if sized.signal.direction == "short":
                        slippage_ticks = -slippage_ticks
                    fill_ts = time.time()
                    rec = ExecutionRecord(
                        signal_ts=sized.signal.timestamp,
                        submit_ts=self._enter_ts,
                        fill_ts=fill_ts,
                        expected_price=sized.entry_price,
                        fill_price=fill_p,
                        slippage_ticks=slippage_ticks,
                        latency_ms=(fill_ts - self._enter_ts) * 1000,
                        is_maker=order.is_maker,
                        direction=sized.signal.direction,
                        contracts=sized.contracts,
                    )
                    self._analytics.record(rec)
                if self._trade_manager is not None:
                    await self._trade_manager.on_entry(sized, self.open_position)
                return

            time_in_q = time.monotonic() - t0
            urgency = 1.0 + time_in_q / self._config.MAX_QUEUE_SECS
            if urgency > self._config.URGENCY_CROSS_THRESHOLD:
                await self.cancel(order_id)
                slippage = entry_price * self._config.MAX_SLIPPAGE_PCT
                cross_price = (entry_price + slippage
                               if sized.signal.direction == "long"
                               else entry_price - slippage)
                order_id = await self.place_limit(
                    sized.signal.direction, cross_price, sized.contracts,
                    reduce_only=False, post_only=False,
                )
                entry_price = cross_price
                t0 = time.monotonic()

        await self.cancel(order_id)
        logger.info("Entry timed out — signal discarded")
        await self._metrics.put({"event": "entry_timeout", "ts": time.time()})

    async def run(
        self,
        sized_signal_queue: asyncio.Queue[object],
        trades_fill_queue: asyncio.Queue[dict],
    ) -> None:
        async def _fill_loop() -> None:
            while True:
                msg = await trades_fill_queue.get()
                trades: list[Trade] = []
                for event in msg.get("events", []):
                    for t in event.get("trades", []):
                        trades.append(Trade(
                            price=float(t["price"]),
                            size=float(t["size"]),
                            direction="buy" if t["side"].upper() == "BUY" else "sell",
                            ts=0,
                        ))
                if trades:
                    filled = self.check_fills(trades)
                    for order_id, fill_price in filled:
                        if self._trade_manager is not None:
                            await self._trade_manager.on_fill(order_id, fill_price)
                trades_fill_queue.task_done()

        fill_task = asyncio.create_task(_fill_loop())
        try:
            while True:
                sized = await sized_signal_queue.get()
                sized_signal_queue.task_done()
                await self._enter(sized)
        finally:
            fill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await fill_task

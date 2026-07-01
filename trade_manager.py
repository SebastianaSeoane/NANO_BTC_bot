from __future__ import annotations
import asyncio
import logging
import time

from models import Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

ENTERED = 0
TP1_HIT = 1
TRAILING = 2
TP2_RESTING = 3

_FEE_BUFFER_PCT = 0.0002


class TradeManager:
    def __init__(self, config, execution_engine, metrics_queue: asyncio.Queue) -> None:
        self._config = config
        self._exec = execution_engine
        self._metrics = metrics_queue
        self._performance_tracker = None

        self.open_position: Position | None = None

    def set_performance_tracker(self, pt) -> None:
        self._performance_tracker = pt

    async def on_entry(self, sized: SizedSignal, pos: Position) -> None:
        self.open_position = pos
        half = max(1, pos.contracts // 2)
        close_dir = "short" if pos.direction == "long" else "long"

        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        tp1_id = await self._exec.place_limit(
            close_dir, pos.tp1, half,
            reduce_only=True, post_only=True,
        )
        pos.stop_order_id = stop_id
        pos.tp1_order_id = tp1_id
        pos.fsm_state = ENTERED

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": ENTERED,
            "ts": time.time(), "stop": pos.stop, "tp1": pos.tp1,
        })

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)

        fee_adj = pos.entry_price * _FEE_BUFFER_PCT
        be_price = (pos.entry_price + fee_adj if pos.direction == "long"
                    else pos.entry_price - fee_adj)

        remaining = max(1, pos.contracts - (pos.contracts // 2))
        pos.contracts = remaining

        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, be_price, remaining,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        pos.stop = be_price
        pos.fsm_state = TP1_HIT

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": TP1_HIT, "ts": time.time(),
        })

    async def update_trail(self, mark_price: float, atr: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        if pos.fsm_state == TP1_HIT:
            pos.fsm_state = TRAILING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time(),
            })

        if pos.fsm_state != TRAILING:
            return

        if ((pos.direction == "long" and mark_price > pos.tp2) or
                (pos.direction == "short" and mark_price < pos.tp2)):
            if pos.stop_order_id:
                await self._exec.cancel(pos.stop_order_id)
                pos.stop_order_id = None
            close_dir = "short" if pos.direction == "long" else "long"
            tp2_id = await self._exec.place_limit(
                close_dir, pos.tp2, pos.contracts,
                reduce_only=True, post_only=True,
            )
            pos.tp2_order_id = tp2_id
            pos.fsm_state = TP2_RESTING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TP2_RESTING, "ts": time.time(),
            })
            return

        trail_distance = atr * 2.0
        close_dir = "short" if pos.direction == "long" else "long"
        if pos.direction == "long":
            candidate = mark_price - trail_distance
            if candidate > pos.stop:
                if pos.stop_order_id:
                    await self._exec.cancel(pos.stop_order_id)
                stop_id = await self._exec.place_limit(
                    close_dir, candidate, pos.contracts,
                    reduce_only=True, post_only=False,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate
        else:
            candidate = mark_price + trail_distance
            if candidate < pos.stop:
                if pos.stop_order_id:
                    await self._exec.cancel(pos.stop_order_id)
                stop_id = await self._exec.place_limit(
                    close_dir, candidate, pos.contracts,
                    reduce_only=True, post_only=False,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate

    async def _close_position(self, pos: Position, exit_price: float,
                               exit_state: int) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid:
                order = self._exec.paper_orders.get(oid)
                if order and order.status == "open":
                    await self._exec.cancel(oid)

        duration = time.monotonic() - pos.opened_at
        pnl_per = (exit_price - pos.entry_price if pos.direction == "long"
                   else pos.entry_price - exit_price)
        pnl = pnl_per * pos.contracts
        expected = pos.tp2 if exit_state == TP2_RESTING else pos.stop
        slippage_bps = abs(exit_price - expected) / expected * 10_000 if expected else 0.0

        stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=exit_price,
            contracts=pos.contracts, pnl=pnl, slippage_bps=slippage_bps,
            duration_s=duration, fsm_exit_state=exit_state, ts=time.time(),
        )

        self.open_position = None
        self._exec.open_position = None

        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(stats)

        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.2f slippage=%.1fbps",
                    pos.direction, pnl, slippage_bps)

from __future__ import annotations
import asyncio
import contextlib
import logging
import time

from models import PaperOrder, Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

# FSM states
ENTERED = 0
TP1_HIT = 1
TRAILING = 2
TP2_RESTING = 3

_FEE_BUFFER_PCT = 0.0002   # 0.02% breakeven buffer


# NOTE: This file is rewritten in Task 6. The gateway.send() calls below
# are Deribit-specific and will be removed. PaperOrder is used here only
# so models.py has no backward-compat alias.
class ExecutionEngine:
    def __init__(self, config, gateway, metrics_queue: asyncio.Queue,
                 signal_engine, contract_value: float, supervisor=None) -> None:
        self._config = config
        self._gateway = gateway
        self._metrics = metrics_queue
        self._signal_engine = signal_engine
        self._contract_value = contract_value
        self._supervisor = supervisor

        self.open_position: Position | None = None
        self._active_orders: dict[str, PaperOrder] = {}
        self._stats: list[TradeStats] = []

    # ------------------------------------------------------------------
    # Fix 2: run() main loop
    # ------------------------------------------------------------------

    async def run(
        self,
        sized_signal_queue: asyncio.Queue,
        user_changes_queue: asyncio.Queue,
    ) -> None:
        """Main loop: consume signals and fill events."""
        async def consume_fills():
            while True:
                msg = await user_changes_queue.get()
                await self._handle_user_change(msg)

        fill_task = asyncio.create_task(consume_fills())
        try:
            while True:
                sized_signal = await sized_signal_queue.get()
                await self._enter(sized_signal)
        finally:
            fill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await fill_task

    async def _handle_user_change(self, msg: dict) -> None:
        """Dispatch fill events from Deribit user_changes channel to on_fill()."""
        order = msg.get("order", {})
        if order.get("order_state") == "filled":
            order_id = order.get("order_id")
            fill_price = order.get("average_price") or order.get("price", 0.0)
            if order_id:
                await self.on_fill(order_id, fill_price)

    # ------------------------------------------------------------------
    # Order placement helpers
    # ------------------------------------------------------------------

    async def _place_limit(self, direction: str, price: float, contracts: int,
                            reduce_only: bool, post_only: bool = False) -> str:
        method = "private/buy" if direction == "long" else "private/sell"
        params = {
            "instrument_name": self._config.SYMBOL,
            "amount": contracts,
            "type": "limit",
            "price": price,
            "reduce_only": reduce_only,
        }
        if post_only:
            params["post_only"] = True
        result = await self._gateway.send(method, params)
        order_id = result["order"]["order_id"]
        self._active_orders[order_id] = PaperOrder(
            id=order_id,
            direction=direction,
            price=price,
            contracts=contracts,
            order_type="limit",
            reduce_only=reduce_only,
            post_only=post_only,
            status="open",
            placed_at=time.monotonic(),
        )
        return order_id

    async def _place_stop_market(self, direction: str, stop_price: float,
                                  contracts: int, reduce_only: bool) -> str:
        """Place a stop-market order (Fix 5: replaces limit with offset)."""
        method = "private/buy" if direction == "long" else "private/sell"
        params = {
            "instrument_name": self._config.SYMBOL,
            "amount": contracts,
            "type": "stop_market",
            "trigger_price": stop_price,
            "trigger": "last_price",
            "reduce_only": reduce_only,
        }
        result = await self._gateway.send(method, params)
        order_id = result["order"]["order_id"]
        self._active_orders[order_id] = PaperOrder(
            id=order_id,
            direction=direction,
            price=stop_price,
            contracts=contracts,
            order_type="stop_market",
            reduce_only=reduce_only,
            post_only=False,
            status="open",
            placed_at=time.monotonic(),
        )
        return order_id

    async def _cancel(self, order_id: str) -> None:
        try:
            await self._gateway.send("private/cancel", {"order_id": order_id})
            if order_id in self._active_orders:
                self._active_orders[order_id].status = "cancelled"
        except Exception as exc:
            logger.warning("Cancel failed %s: %s", order_id, exc)

    # ------------------------------------------------------------------
    # Entry
    # ------------------------------------------------------------------

    async def _enter(self, sized: SizedSignal, snapshot=None) -> None:
        if snapshot is not None:
            best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
        else:
            best = sized.entry_price
        entry_price = best
        t0 = time.monotonic()
        order_id = await self._place_limit(
            sized.signal.direction, entry_price, sized.contracts,
            reduce_only=False, post_only=True,
        )
        deadline = t0 + self._config.MAX_QUEUE_SECS
        base_urgency = self._config.URGENCY_CROSS_THRESHOLD

        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            order = self._active_orders.get(order_id)
            if order and order.status == "filled":
                self.open_position = Position(
                    direction=sized.signal.direction,
                    contracts=sized.contracts,
                    entry_price=order.price,
                    stop=sized.initial_stop,
                    tp1=sized.tp1,
                    tp2=sized.tp2,
                    fsm_state=ENTERED,
                    opened_at=time.monotonic(),
                )
                await self._state_entered(sized, snapshot)
                return

            # Urgency check — repost if book moved
            time_in_q = time.monotonic() - t0
            urgency = 1.0 + time_in_q / self._config.MAX_QUEUE_SECS
            if snapshot is not None:
                new_best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
            else:
                new_best = entry_price  # no live book; don't repost on price movement
            if abs(new_best - entry_price) > 1e-6 or urgency > base_urgency:
                await self._cancel(order_id)
                entry_price = new_best
                order_id = await self._place_limit(
                    sized.signal.direction, entry_price, sized.contracts,
                    reduce_only=False, post_only=(urgency <= base_urgency),
                )
                t0 = time.monotonic()

        await self._cancel(order_id)
        logger.info("Entry timed out — signal discarded")
        await self._metrics.put({"event": "entry_timeout", "ts": time.time()})

    async def _state_entered(self, sized: SizedSignal, snapshot=None) -> None:
        pos = self.open_position
        half = max(1, pos.contracts // 2)
        direction = pos.direction

        # Stop-market order at initial stop (Fix 5: stop_market, not limit with offset)
        stop_id = await self._place_stop_market(
            "short" if direction == "long" else "long",
            pos.stop, pos.contracts, reduce_only=True,
        )
        pos.stop_order_id = stop_id

        # TP1 resting limit
        tp1_id = await self._place_limit(
            "short" if direction == "long" else "long",
            pos.tp1, half, reduce_only=True,
        )
        pos.tp1_order_id = tp1_id
        pos.fsm_state = ENTERED

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": ENTERED,
            "ts": time.time(), "stop": pos.stop, "tp1": pos.tp1,
        })

    # ------------------------------------------------------------------
    # Fill dispatch
    # ------------------------------------------------------------------

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        if order_id in self._active_orders:
            self._active_orders[order_id].status = "filled"
            self._active_orders[order_id].price = fill_price

        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            # Fix 1/4: TP2 resting limit fills only from TP2_RESTING state
            await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    # ------------------------------------------------------------------
    # FSM transitions
    # ------------------------------------------------------------------

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        """ENTERED → TP1_HIT: cancel initial stop, move to breakeven, update contracts."""
        # Cancel existing initial stop
        if pos.stop_order_id:
            await self._cancel(pos.stop_order_id)

        direction = pos.direction
        fee_adj = pos.entry_price * _FEE_BUFFER_PCT
        be_price = (pos.entry_price + fee_adj if direction == "long"
                    else pos.entry_price - fee_adj)

        # Fix 3: update contracts to remaining after TP1 partial close
        remaining = max(1, pos.contracts - (pos.contracts // 2))
        pos.contracts = remaining

        # Fix 5: use stop-market at breakeven
        stop_id = await self._place_stop_market(
            "short" if direction == "long" else "long",
            be_price, remaining, reduce_only=True,
        )
        pos.stop_order_id = stop_id
        pos.stop = be_price

        # Fix 1: set TP1_HIT — NOT TRAILING; no TP2 order placed here (Fix 4)
        pos.fsm_state = TP1_HIT
        await self._metrics.put({"event": "fsm_transition", "fsm_state": TP1_HIT, "ts": time.time()})

    async def update_trail(self, mark_price: float, atr: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        # TP1_HIT → TRAILING: transition state then fall through so the
        # ratchet runs on this same tick (first trail tick is not a no-op).
        if pos.fsm_state == TP1_HIT:
            pos.fsm_state = TRAILING
            await self._metrics.put({"event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time()})
            # fall through to TRAILING ratchet logic below

        if pos.fsm_state != TRAILING:
            return

        # Fix 4: TRAILING → TP2_RESTING when price strictly crosses tp2
        # Cancel trailing stop first, then place resting limit (no race condition)
        if ((pos.direction == "long" and mark_price > pos.tp2) or
                (pos.direction == "short" and mark_price < pos.tp2)):
            if pos.stop_order_id:
                await self._cancel(pos.stop_order_id)
                pos.stop_order_id = None
            pos.fsm_state = TP2_RESTING
            tp2_id = await self._place_limit(
                "short" if pos.direction == "long" else "long",
                pos.tp2, pos.contracts, reduce_only=True,
            )
            pos.tp2_order_id = tp2_id
            await self._metrics.put({"event": "fsm_transition", "fsm_state": TP2_RESTING, "ts": time.time()})
            return

        # Ratchet trailing stop upward (long) or downward (short)
        trail_distance = atr * 2.0
        if pos.direction == "long":
            candidate = mark_price - trail_distance
            if candidate > pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                # Fix 5: stop-market instead of limit with offset
                stop_id = await self._place_stop_market(
                    "short", candidate, pos.contracts, reduce_only=True,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate
        else:
            candidate = mark_price + trail_distance
            if candidate < pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                stop_id = await self._place_stop_market(
                    "long", candidate, pos.contracts, reduce_only=True,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate

    async def _close_position(self, pos: Position, exit_price: float,
                               exit_state: int) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid and self._active_orders.get(oid, MagicOrderStatus()).status == "open":
                await self._cancel(oid)
        duration = time.monotonic() - pos.opened_at
        pnl_per_contract = (exit_price - pos.entry_price
                            if pos.direction == "long"
                            else pos.entry_price - exit_price)
        # Fix 3: pos.contracts already reflects remaining after TP1 partial close
        pnl = pnl_per_contract * pos.contracts
        expected_price = pos.tp2 if exit_state == TP2_RESTING else pos.stop
        slippage_bps = abs(exit_price - expected_price) / expected_price * 10_000
        stats = TradeStats(
            direction=pos.direction,
            entry=pos.entry_price,
            exit=exit_price,
            contracts=pos.contracts,
            pnl=pnl,
            slippage_bps=slippage_bps,
            duration_s=duration,
            fsm_exit_state=exit_state,
            ts=time.time(),
        )
        self._stats.append(stats)
        self.open_position = None
        self._signal_engine.record_trade()
        if self._supervisor is not None:
            self._supervisor.record_trade(stats)
        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.2f slippage=%.1fbps", pos.direction, pnl, slippage_bps)


class MagicOrderStatus:
    status = "cancelled"

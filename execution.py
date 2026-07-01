from __future__ import annotations
import asyncio
import logging
import time

from models import Order, Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

# FSM states
ENTERED = 0
TP1_HIT = 1
TRAILING = 2
TP2_RESTING = 3

_FEE_BUFFER_PCT = 0.0002   # 0.02% breakeven buffer


class ExecutionEngine:
    def __init__(self, config, gateway, metrics_queue: asyncio.Queue,
                 signal_engine, contract_value: float) -> None:
        self._config = config
        self._gateway = gateway
        self._metrics = metrics_queue
        self._signal_engine = signal_engine
        self._contract_value = contract_value

        self.open_position: Position | None = None
        self._active_orders: dict[str, Order] = {}
        self._stats: list[TradeStats] = []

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
        self._active_orders[order_id] = Order(
            id=order_id,
            direction=direction,
            price=price,
            contracts=contracts,
            order_type="limit",
            reduce_only=reduce_only,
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

    async def _enter(self, sized: SizedSignal, snapshot) -> None:
        best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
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
            new_best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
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

    async def _state_entered(self, sized: SizedSignal, snapshot) -> None:
        pos = self.open_position
        cfg = self._config
        half = max(1, pos.contracts // 2)
        direction = pos.direction

        # Stop order (limit with 0.1% offset beyond stop for fill certainty)
        if direction == "long":
            stop_limit_price = pos.stop * (1 - 0.001)
        else:
            stop_limit_price = pos.stop * (1 + 0.001)

        stop_id = await self._place_limit(
            "short" if direction == "long" else "long",
            stop_limit_price, pos.contracts, reduce_only=True,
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

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        if order_id in self._active_orders:
            self._active_orders[order_id].status = "filled"
            self._active_orders[order_id].price = fill_price

        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state in (TRAILING, TP2_RESTING):
            await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._cancel(pos.stop_order_id)
        direction = pos.direction
        fee_adj = pos.entry_price * _FEE_BUFFER_PCT
        be_price = (pos.entry_price + fee_adj if direction == "long"
                    else pos.entry_price - fee_adj)
        remaining = max(1, pos.contracts - (pos.contracts // 2))
        if direction == "long":
            stop_limit = be_price * (1 - 0.001)
        else:
            stop_limit = be_price * (1 + 0.001)
        stop_id = await self._place_limit(
            "short" if direction == "long" else "long",
            stop_limit, remaining, reduce_only=True,
        )
        pos.stop_order_id = stop_id
        pos.stop = be_price

        tp2_id = await self._place_limit(
            "short" if direction == "long" else "long",
            pos.tp2, remaining, reduce_only=True,
        )
        pos.tp2_order_id = tp2_id
        pos.fsm_state = TRAILING
        await self._metrics.put({"event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time()})

    async def update_trail(self, mark_price: float, atr: float) -> None:
        pos = self.open_position
        if pos is None or pos.fsm_state != TRAILING:
            return
        regime_trail = pos.tp2  # re-derive trail_mult from position context (ATR × 2.0 typical)
        # trail_distance stored implicitly; we use atr × 2.0 (Regime B default, safest fallback)
        trail_distance = atr * 2.0
        if pos.direction == "long":
            candidate = mark_price - trail_distance
            if candidate > pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                stop_limit = candidate * (1 - 0.001)
                stop_id = await self._place_limit(
                    "short", stop_limit, pos.contracts - (pos.contracts // 2), reduce_only=True,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate
        else:
            candidate = mark_price + trail_distance
            if candidate < pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                stop_limit = candidate * (1 + 0.001)
                stop_id = await self._place_limit(
                    "long", stop_limit, pos.contracts - (pos.contracts // 2), reduce_only=True,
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
        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.2f slippage=%.1fbps", pos.direction, pnl, slippage_bps)


class MagicOrderStatus:
    status = "cancelled"

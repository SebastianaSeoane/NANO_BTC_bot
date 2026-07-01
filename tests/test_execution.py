from __future__ import annotations
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from execution import (
    ENTERED,
    TP1_HIT,
    TRAILING,
    TP2_RESTING,
    ExecutionEngine,
    MagicOrderStatus,
)
from models import PaperOrder, Position, TradeStats


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config() -> MagicMock:
    cfg = MagicMock()
    cfg.SYMBOL = "BTC_USDC-PERPETUAL"
    cfg.MAX_QUEUE_SECS = 30.0
    cfg.URGENCY_CROSS_THRESHOLD = 1.8
    return cfg


def _make_order_response(order_id: str, price: float = 100_000.0) -> dict:
    return {"order": {"order_id": order_id, "price": price}}


def _gateway(order_counter: list[int] | None = None) -> MagicMock:
    """Return a gateway mock whose send() auto-generates order IDs."""
    gw = MagicMock()
    counter = [0]

    async def _send(method: str, params: dict) -> dict:
        if method in ("private/buy", "private/sell"):
            counter[0] += 1
            oid = f"ord-{counter[0]}"
            return _make_order_response(oid, params.get("price", 100_000.0))
        return {}  # cancel

    gw.send = _send
    return gw


def _metrics_queue() -> asyncio.Queue:
    return asyncio.Queue()


def _signal_engine() -> MagicMock:
    se = MagicMock()
    se.record_trade = MagicMock()
    return se


def _engine(gw=None) -> ExecutionEngine:
    gw = gw or _gateway()
    return ExecutionEngine(
        config=_config(),
        gateway=gw,
        metrics_queue=_metrics_queue(),
        signal_engine=_signal_engine(),
        contract_value=1.0,
    )


def _open_position(
    direction: str = "long",
    contracts: int = 4,
    entry_price: float = 100_000.0,
    stop: float = 99_500.0,
    tp1: float = 100_300.0,
    tp2: float = 100_800.0,
    fsm_state: int = ENTERED,
    stop_order_id: str = "stop-1",
    tp1_order_id: str = "tp1-1",
    tp2_order_id: str | None = None,
) -> Position:
    return Position(
        direction=direction,
        contracts=contracts,
        entry_price=entry_price,
        stop=stop,
        tp1=tp1,
        tp2=tp2,
        fsm_state=fsm_state,
        opened_at=time.monotonic(),
        stop_order_id=stop_order_id,
        tp1_order_id=tp1_order_id,
        tp2_order_id=tp2_order_id,
    )


# ---------------------------------------------------------------------------
# FSM state constants
# ---------------------------------------------------------------------------

def test_fsm_constants():
    assert ENTERED == 0
    assert TP1_HIT == 1
    assert TRAILING == 2
    assert TP2_RESTING == 3


# ---------------------------------------------------------------------------
# _place_limit
# ---------------------------------------------------------------------------

async def test_place_limit_records_order():
    eng = _engine()
    oid = await eng._place_limit("long", 100_000.0, 2, reduce_only=False)
    assert oid in eng._active_orders
    order = eng._active_orders[oid]
    assert order.direction == "long"
    assert order.contracts == 2
    assert order.status == "open"


async def test_place_limit_short_uses_sell():
    sent_methods = []

    async def _send(method, params):
        sent_methods.append(method)
        return {"order": {"order_id": "ord-1", "price": params["price"]}}

    gw = MagicMock()
    gw.send = _send
    eng = ExecutionEngine(_config(), gw, _metrics_queue(), _signal_engine(), 1.0)
    await eng._place_limit("short", 99_000.0, 1, reduce_only=True)
    assert "private/sell" in sent_methods


async def test_place_limit_post_only_flag():
    params_sent = {}

    async def _send(method, params):
        params_sent.update(params)
        return {"order": {"order_id": "ord-1", "price": params["price"]}}

    gw = MagicMock()
    gw.send = _send
    eng = ExecutionEngine(_config(), gw, _metrics_queue(), _signal_engine(), 1.0)
    await eng._place_limit("long", 100_000.0, 1, reduce_only=False, post_only=True)
    assert params_sent.get("post_only") is True


# ---------------------------------------------------------------------------
# _place_stop_market (Fix 5)
# ---------------------------------------------------------------------------

async def test_place_stop_market_records_order():
    sent_params = {}

    async def _send(method, params):
        sent_params.update(params)
        return {"order": {"order_id": "ord-1", "price": 100_000.0}}

    gw = MagicMock()
    gw.send = _send
    eng = ExecutionEngine(_config(), gw, _metrics_queue(), _signal_engine(), 1.0)
    oid = await eng._place_stop_market("short", 99_500.0, 2, reduce_only=True)

    assert oid == "ord-1"
    assert sent_params["type"] == "stop_market"
    assert sent_params["trigger_price"] == 99_500.0
    assert sent_params["trigger"] == "last_price"
    assert sent_params["reduce_only"] is True
    assert eng._active_orders["ord-1"].order_type == "stop_market"


# ---------------------------------------------------------------------------
# _cancel
# ---------------------------------------------------------------------------

async def test_cancel_marks_order_cancelled():
    eng = _engine()
    oid = await eng._place_limit("long", 100_000.0, 1, reduce_only=False)
    assert eng._active_orders[oid].status == "open"
    await eng._cancel(oid)
    assert eng._active_orders[oid].status == "cancelled"


async def test_cancel_swallows_exception():
    async def _bad_send(method, params):
        if method == "private/cancel":
            raise RuntimeError("network error")
        return {"order": {"order_id": "ord-1", "price": params.get("price", 0)}}

    gw = MagicMock()
    gw.send = _bad_send
    eng = ExecutionEngine(_config(), gw, _metrics_queue(), _signal_engine(), 1.0)
    oid = await eng._place_limit("long", 100_000.0, 1, reduce_only=False)
    # Should not raise
    await eng._cancel(oid)


# ---------------------------------------------------------------------------
# on_fill — TP1 hit → TP1_HIT state (Fix 1)
# ---------------------------------------------------------------------------

async def test_on_fill_tp1_transitions_to_tp1_hit():
    """After TP1 fills, FSM must be TP1_HIT (not TRAILING). Fix 1."""
    eng = _engine()
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp1-1", fill_price=100_300.0)

    assert eng.open_position is not None
    # Fix 1: must be TP1_HIT, not TRAILING
    assert eng.open_position.fsm_state == TP1_HIT
    # Fix 4: no TP2 order placed yet (only placed on TRAILING → TP2_RESTING)
    assert eng.open_position.tp2_order_id is None
    # BE stop-market should have been placed
    assert eng.open_position.stop_order_id is not None


async def test_fsm_tp1_hit_state_set():
    """Explicit assertion: TP1_HIT state (1) is written after TP1 fill."""
    eng = _engine()
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp1-1", fill_price=100_300.0)

    assert eng.open_position.fsm_state == 1   # TP1_HIT


async def test_on_fill_tp1_sets_breakeven_stop_long():
    eng = _engine()
    pos = _open_position(direction="long", entry_price=100_000.0)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_500.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp1-1", fill_price=100_300.0)

    # Breakeven stop should be at or above entry_price (fee-adjusted)
    assert eng.open_position.stop >= 100_000.0


async def test_on_fill_tp1_sets_breakeven_stop_short():
    eng = _engine()
    pos = _open_position(
        direction="short", entry_price=100_000.0,
        stop=100_500.0, tp1=99_700.0, tp2=99_200.0,
    )
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="long", price=100_500.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="long", price=99_700.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp1-1", fill_price=99_700.0)

    # Breakeven stop for short should be at or below entry_price
    assert eng.open_position.stop <= 100_000.0


async def test_on_fill_tp1_updates_contracts():
    """Fix 3: pos.contracts must be decremented to remaining after TP1."""
    eng = _engine()
    pos = _open_position(contracts=4)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp1-1", fill_price=100_300.0)

    # 4 contracts, TP1 takes half (2), remaining = 2
    assert eng.open_position.contracts == 2


# ---------------------------------------------------------------------------
# on_fill — stop hit closes position
# ---------------------------------------------------------------------------

async def test_on_fill_stop_closes_position():
    se = _signal_engine()
    eng = ExecutionEngine(_config(), _gateway(), _metrics_queue(), se, 1.0)
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("stop-1", fill_price=99_500.0)

    assert eng.open_position is None
    assert len(eng._stats) == 1
    se.record_trade.assert_called_once()


async def test_on_fill_stop_emits_trade_closed_metric():
    metrics = _metrics_queue()
    eng = ExecutionEngine(_config(), _gateway(), metrics, _signal_engine(), 1.0)
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("stop-1", fill_price=99_500.0)

    events = []
    while not metrics.empty():
        events.append(await metrics.get())
    event_names = [e["event"] for e in events]
    assert "trade_closed" in event_names


# ---------------------------------------------------------------------------
# on_fill — TP2 hit closes position (must be TP2_RESTING state — Fix 1/4)
# ---------------------------------------------------------------------------

async def test_on_fill_tp2_closes_position():
    se = _signal_engine()
    eng = ExecutionEngine(_config(), _gateway(), _metrics_queue(), se, 1.0)
    # Fix: must be TP2_RESTING state (not TRAILING) for TP2 close
    pos = _open_position(fsm_state=TP2_RESTING, tp2_order_id="tp2-1")
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp2-1"] = PaperOrder(
        id="tp2-1", direction="short", price=100_800.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("tp2-1", fill_price=100_800.0)

    assert eng.open_position is None
    assert len(eng._stats) == 1
    stats = eng._stats[0]
    assert stats.fsm_exit_state == TP2_RESTING
    se.record_trade.assert_called_once()


# ---------------------------------------------------------------------------
# on_fill — stale fill (no open position)
# ---------------------------------------------------------------------------

async def test_on_fill_no_position_is_noop():
    eng = _engine()
    # Should not raise even with no open position
    await eng.on_fill("some-order-id", fill_price=100_000.0)
    assert eng.open_position is None


# ---------------------------------------------------------------------------
# update_trail — TP1_HIT → TRAILING transition (Fix 1)
# ---------------------------------------------------------------------------

async def test_update_trail_tp1_hit_starts_trailing():
    """update_trail must transition TP1_HIT → TRAILING and ratchet stop on the same tick."""
    eng = _engine()
    pos = _open_position(fsm_state=TP1_HIT, stop=100_020.0)
    eng.open_position = pos

    await eng.update_trail(mark_price=100_500.0, atr=100.0)

    assert eng.open_position.fsm_state == TRAILING
    # Ratchet fires on the first tick: candidate = 100_500 - (100 * 2) = 100_300 > 100_020
    assert eng.open_position.stop == pytest.approx(100_300.0)


# ---------------------------------------------------------------------------
# update_trail — TRAILING → TP2_RESTING transition (Fix 4)
# ---------------------------------------------------------------------------

async def test_fsm_tp2_resting_state_set():
    """Explicit assertion: TP2_RESTING state (3) is written when price crosses tp2."""
    eng = _engine()
    pos = _open_position(fsm_state=TRAILING, tp2=100_800.0, stop=99_500.0)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=2,
        order_type="stop_market", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    # mark_price strictly above tp2
    await eng.update_trail(mark_price=100_900.0, atr=100.0)

    assert eng.open_position.fsm_state == 3   # TP2_RESTING
    assert eng.open_position.tp2_order_id is not None
    assert eng.open_position.stop_order_id is None   # stop cancelled on transition


async def test_update_trail_tp2_crossing_places_resting_limit():
    """When price crosses tp2 in TRAILING, stop is cancelled and resting limit placed."""
    eng = _engine()
    pos = _open_position(fsm_state=TRAILING, tp2=100_800.0, stop=99_500.0, contracts=2)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=2,
        order_type="stop_market", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    await eng.update_trail(mark_price=100_850.0, atr=50.0)

    assert eng.open_position.fsm_state == TP2_RESTING
    # stop was cancelled
    assert eng._active_orders["stop-1"].status == "cancelled"
    # new resting limit placed at tp2
    tp2_oid = eng.open_position.tp2_order_id
    assert tp2_oid is not None
    assert eng._active_orders[tp2_oid].price == pytest.approx(100_800.0)


# ---------------------------------------------------------------------------
# update_trail — ratcheting stop
# ---------------------------------------------------------------------------

async def test_update_trail_raises_stop_long():
    eng = _engine()
    pos = _open_position(fsm_state=TRAILING, stop=99_500.0)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=98_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    # mark_price at 100_800, atr=100 → candidate = 100_800 - 200 = 100_600 > 99_500
    # tp2=100_800, mark_price=100_800, strict '>' means no TP2 transition
    await eng.update_trail(mark_price=100_800.0, atr=100.0)

    assert eng.open_position.stop == pytest.approx(100_600.0)
    assert eng.open_position.stop_order_id != "stop-1"  # new stop placed


async def test_update_trail_does_not_lower_stop_long():
    eng = _engine()
    pos = _open_position(fsm_state=TRAILING, stop=99_500.0)
    eng.open_position = pos

    # mark_price at 99_600, atr=1000 → candidate = 99_600 - 2000 = 97_600 < 99_500
    initial_stop = pos.stop
    await eng.update_trail(mark_price=99_600.0, atr=1000.0)

    # Stop should not have changed
    assert eng.open_position.stop == initial_stop


async def test_update_trail_lowers_stop_short():
    eng = _engine()
    pos = _open_position(
        direction="short", stop=100_500.0, tp1=99_700.0, tp2=99_200.0,
        fsm_state=TRAILING,
    )
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="long", price=101_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    # mark_price at 99_200, atr=100 → candidate = 99_200 + 200 = 99_400 < 100_500
    # tp2=99_200, mark_price=99_200, strict '<' means no TP2 transition
    await eng.update_trail(mark_price=99_200.0, atr=100.0)

    assert eng.open_position.stop == pytest.approx(99_400.0)


async def test_update_trail_noop_when_no_position():
    eng = _engine()
    # Should not raise
    await eng.update_trail(mark_price=100_000.0, atr=200.0)


async def test_update_trail_noop_when_not_trailing():
    eng = _engine()
    pos = _open_position(fsm_state=ENTERED)
    eng.open_position = pos
    initial_stop = pos.stop
    await eng.update_trail(mark_price=101_000.0, atr=50.0)
    assert eng.open_position.stop == initial_stop


# ---------------------------------------------------------------------------
# TradeStats content
# ---------------------------------------------------------------------------

async def test_trade_stats_pnl_long():
    eng = _engine()
    pos = _open_position(entry_price=100_000.0, contracts=2, stop=99_500.0)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("stop-1", fill_price=99_400.0)

    stats = eng._stats[0]
    # pnl = (99_400 - 100_000) * 2 = -1200
    assert stats.pnl == pytest.approx(-1_200.0)
    assert stats.direction == "long"
    assert stats.contracts == 2


async def test_trade_stats_pnl_short():
    eng = _engine()
    pos = _open_position(
        direction="short", entry_price=100_000.0, contracts=2,
        stop=100_500.0, tp1=99_700.0, tp2=99_200.0,
    )
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="long", price=101_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("stop-1", fill_price=100_600.0)

    stats = eng._stats[0]
    # pnl = (100_000 - 100_600) * 2 = -1200
    assert stats.pnl == pytest.approx(-1_200.0)


async def test_trade_stats_slippage_bps():
    eng = _engine()
    # stop at 99_500, fill at 99_400 → slippage = |99_400 - 99_500| / 99_500 * 10_000
    pos = _open_position(stop=99_500.0, contracts=2)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    await eng.on_fill("stop-1", fill_price=99_400.0)

    expected_slip = abs(99_400.0 - 99_500.0) / 99_500.0 * 10_000
    assert eng._stats[0].slippage_bps == pytest.approx(expected_slip)


async def test_trade_stats_pnl_uses_remaining_contracts_after_tp1():
    """Fix 3: PnL after TP1 partial close must use remaining contracts, not original."""
    eng = _engine()
    pos = _open_position(entry_price=100_000.0, contracts=4, stop=99_500.0)
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    eng._active_orders["tp1-1"] = PaperOrder(
        id="tp1-1", direction="short", price=100_300.0, contracts=2,
        order_type="limit", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )
    # TP1 fills → contracts updated to 2 (remaining), BE stop placed
    await eng.on_fill("tp1-1", fill_price=100_300.0)
    assert eng.open_position.contracts == 2

    # Now stop fills at a loss (below entry)
    be_stop_id = eng.open_position.stop_order_id
    eng._active_orders[be_stop_id].status = "open"  # reset to open so cancel works
    be_stop_price = eng.open_position.stop
    await eng.on_fill(be_stop_id, fill_price=99_800.0)

    stats = eng._stats[0]
    # pnl = (99_800 - 100_000) * 2 (remaining, NOT 4)
    assert stats.pnl == pytest.approx(-400.0)
    assert stats.contracts == 2


# ---------------------------------------------------------------------------
# run() / _handle_user_change (Fix 2)
# ---------------------------------------------------------------------------

async def test_handle_user_change_dispatches_fill():
    """_handle_user_change must call on_fill for filled orders."""
    eng = _engine()
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="stop_market", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    msg = {"order": {"order_id": "stop-1", "order_state": "filled", "average_price": 99_500.0}}
    await eng._handle_user_change(msg)

    assert eng.open_position is None
    assert len(eng._stats) == 1


async def test_handle_user_change_ignores_non_filled():
    """_handle_user_change must ignore non-filled order states."""
    eng = _engine()
    pos = _open_position()
    eng.open_position = pos

    msg = {"order": {"order_id": "stop-1", "order_state": "open", "price": 99_000.0}}
    await eng._handle_user_change(msg)

    # Position still open — no on_fill dispatched
    assert eng.open_position is not None


async def test_run_consumes_signals_and_fills():
    """run() must process both a sized_signal and a fill message concurrently."""
    signal_q: asyncio.Queue = asyncio.Queue()
    fills_q: asyncio.Queue = asyncio.Queue()

    gw = _gateway()
    eng = ExecutionEngine(_config(), gw, _metrics_queue(), _signal_engine(), 1.0)

    # Manually open a position (bypass _enter for simplicity)
    pos = _open_position()
    eng.open_position = pos
    eng._active_orders["stop-1"] = PaperOrder(
        id="stop-1", direction="short", price=99_000.0, contracts=4,
        order_type="stop_market", reduce_only=True, post_only=False, status="open", placed_at=time.monotonic(),
    )

    # Enqueue a fill message
    fill_msg = {"order": {"order_id": "stop-1", "order_state": "filled", "average_price": 99_400.0}}
    await fills_q.put(fill_msg)

    # Run the engine briefly then cancel
    task = asyncio.create_task(eng.run(signal_q, fills_q))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # The fill should have been processed
    assert eng.open_position is None


# ---------------------------------------------------------------------------
# MagicOrderStatus
# ---------------------------------------------------------------------------

def test_magic_order_status_is_cancelled():
    m = MagicOrderStatus()
    assert m.status == "cancelled"

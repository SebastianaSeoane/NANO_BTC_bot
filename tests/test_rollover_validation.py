"""
Rollover stress tests.

Verifies the complete rollover sequence produces a clean state:
no ghost positions, no duplicate subscriptions, no stale product IDs,
trade_manager synced, metrics published.
"""
from __future__ import annotations
import asyncio
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock
from instrument import BIT_INSTRUMENT
from contract_manager import ContractManager


def _make_expired_cm() -> ContractManager:
    cm = ContractManager(BIT_INSTRUMENT)
    cm._set_active("BIT-25JUL25")
    cm.expiry_date = datetime.now(timezone.utc) - timedelta(days=1)
    return cm


def _make_gateway(new_symbol: str = "BIT-29AUG26") -> MagicMock:
    gw = MagicMock()
    gw._channels = ["level2", "ticker", "market_trades", "candles", "heartbeats", "user"]
    gw.subscribe = AsyncMock()
    gw._get = AsyncMock(return_value={
        "products": [{"product_id": new_symbol, "product_type": "FUTURE"}]
    })
    gw.active_product_id = "BIT-25JUL25"
    return gw


def _make_exec_eng() -> MagicMock:
    exec_eng = MagicMock()
    exec_eng.open_position = MagicMock()
    exec_eng.open_position.direction = "long"
    exec_eng.open_position.contracts = 5
    exec_eng.open_position.entry_price = 62_000.0
    exec_eng.cancel_all = AsyncMock()
    return exec_eng


def _make_snapshot(price: float = 62_500.0) -> MagicMock:
    snap = MagicMock()
    snap.mark_price = price
    return snap


# ── Test 1: No ghost position after rollover ──────────────────────────────────

def test_no_ghost_position_after_rollover():
    """execution_engine.open_position must be None after handle_rollover."""
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    assert exec_eng.open_position is None, "Ghost position remains after rollover"


# ── Test 2: No duplicate WebSocket subscriptions ──────────────────────────────

def test_no_duplicate_subscriptions_after_rollover():
    """handle_rollover must subscribe exactly once (not trigger double-subscribe)."""
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    gw.subscribe.assert_called_once()


# ── Test 3: No stale product ID after rollover ────────────────────────────────

def test_product_id_updated_after_rollover():
    """gateway.active_product_id must point to the new contract after rollover."""
    cm = _make_expired_cm()
    gw = _make_gateway(new_symbol="BIT-29AUG26")
    exec_eng = _make_exec_eng()

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    assert gw.active_product_id == "BIT-29AUG26", (
        f"Stale product ID: {gw.active_product_id!r}, expected 'BIT-29AUG26'"
    )


# ── Test 4: cancel_all called exactly once ────────────────────────────────────

def test_cancel_all_called_once_on_rollover():
    """All open orders must be cancelled exactly once during rollover."""
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    exec_eng.cancel_all.assert_called_once()


# ── Test 5: ContractManager switches to new symbol ───────────────────────────

def test_active_symbol_updated_after_rollover():
    """ContractManager.active_symbol must be the new contract after rollover."""
    cm = _make_expired_cm()
    gw = _make_gateway(new_symbol="BIT-29AUG26")
    exec_eng = _make_exec_eng()
    old_symbol = cm.active_symbol

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    assert cm.active_symbol != old_symbol
    assert cm.active_symbol == "BIT-29AUG26"


# ── Test 6: Rollover with no open position ────────────────────────────────────

def test_rollover_with_no_open_position_is_safe():
    """handle_rollover must not crash when there is no open position."""
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()
    exec_eng.open_position = None   # no position

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    assert exec_eng.open_position is None


# ── Test 7: needs_rollover is False after successful rollover ─────────────────

def test_needs_rollover_false_after_successful_rollover():
    """After rollover, needs_rollover must be False (new contract has future expiry)."""
    cm = _make_expired_cm()
    gw = _make_gateway(new_symbol="BIT-29AUG26")
    exec_eng = _make_exec_eng()

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    # The new symbol's expiry should be parsed as a future date
    # If no expiry is set, days_to_expiry defaults to 999
    assert not cm.needs_rollover, (
        f"needs_rollover still True after rollover; days_to_expiry={cm.days_to_expiry}"
    )


# ── Test 8: trade_manager sync simulation ─────────────────────────────────────

def test_trade_manager_sync_pattern():
    """The rollover_task sync pattern clears trade_manager.open_position correctly."""
    # Simulate what rollover_task does in main.py after handle_rollover:
    #   if execution_engine.open_position is None:
    #       trade_manager.open_position = None
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()
    trade_manager = MagicMock()
    trade_manager.open_position = MagicMock()  # ghost would persist here

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))

    # Apply the sync pattern
    if exec_eng.open_position is None:
        trade_manager.open_position = None

    assert trade_manager.open_position is None, "trade_manager.open_position not synced after rollover"


# ── Rollover PnL booking (regression: PnL was logged but never booked) ────────

def test_rollover_books_pnl_via_trade_manager():
    """With trade_manager wired, the forced close must go through
    TradeManager._close_position so balance/analytics record the trade."""
    import time
    from models import Position
    from trade_manager import TradeManager, ENTERED

    cm = _make_expired_cm()
    gw = _make_gateway()

    exec_eng = MagicMock()
    exec_eng.cancel = AsyncMock()
    exec_eng.cancel_all = AsyncMock()
    exec_eng.prune_closed_orders = MagicMock()

    pos = Position(direction="long", contracts=5, entry_price=62_000.0,
                   stop=61_500.0, tp1=62_500.0, tp2=63_000.0,
                   fsm_state=ENTERED, opened_at=time.monotonic())
    exec_eng.open_position = pos

    recorded = []
    tracker = MagicMock()
    tracker.record_trade = MagicMock(side_effect=recorded.append)

    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue(), BIT_INSTRUMENT)
    tm.open_position = pos
    tm.set_performance_tracker(tracker)

    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot(62_500.0),
                                   trade_manager=tm))

    assert tm.open_position is None
    assert exec_eng.open_position is None
    assert len(recorded) == 1
    stats = recorded[0]
    assert stats.exit_reason == "Rollover"
    # gross = (62500 - 62000) × 5 contracts × 0.01 BTC = $25.00
    # fees  = (62000 + 62500) × 5 × 0.01 × 0.00122 = $7.5945
    assert stats.pnl == pytest.approx(17.4055)


def test_rollover_without_trade_manager_still_clears_position():
    """Legacy 3-arg call path must keep working (backward compat)."""
    cm = _make_expired_cm()
    gw = _make_gateway()
    exec_eng = _make_exec_eng()
    asyncio.run(cm.handle_rollover(gw, exec_eng, _make_snapshot()))
    assert exec_eng.open_position is None

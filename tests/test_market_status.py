# tests/test_market_status.py
from __future__ import annotations
import asyncio
import contextlib
import pytest
from unittest.mock import AsyncMock, MagicMock


def _make_gw(status_dict=None):
    gw = MagicMock()
    if status_dict is None:
        status_dict = {
            "product_id": "BIT-25JUL25",
            "status": "online",
            "trading_disabled": False,
            "cancel_only": False,
            "is_disabled": False,
        }
    gw.get_product_status = AsyncMock(return_value=status_dict)
    return gw


def _make_cm():
    cm = MagicMock()
    cm.active_symbol = "BIT-25JUL25"
    return cm


def test_trading_available_when_online():
    from market_status import MarketStatusMonitor
    monitor = MarketStatusMonitor(_make_gw(), _make_cm(), asyncio.Queue())
    # Before first poll — optimistic default
    assert monitor.trading_available is True


def test_poll_updates_to_unavailable_when_disabled():
    from market_status import MarketStatusMonitor
    disabled_status = {
        "product_id": "BIT-25JUL25",
        "status": "online",
        "trading_disabled": True,
        "cancel_only": False,
        "is_disabled": False,
    }
    gw = _make_gw(disabled_status)
    cm = _make_cm()
    monitor = MarketStatusMonitor(gw, cm, asyncio.Queue(), poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert monitor.trading_available is False


def test_poll_publishes_metric_on_halt():
    from market_status import MarketStatusMonitor
    q = asyncio.Queue()
    halt_status = {
        "product_id": "BIT-25JUL25",
        "status": "offline",
        "trading_disabled": False,
        "cancel_only": False,
        "is_disabled": True,
    }
    gw = _make_gw(halt_status)
    monitor = MarketStatusMonitor(gw, _make_cm(), q, poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert any(e.get("event") == "market_trading_halted" for e in events)


def test_poll_recovers_after_halt():
    from market_status import MarketStatusMonitor
    q = asyncio.Queue()
    call_count = [0]

    async def _status(_sym):
        call_count[0] += 1
        if call_count[0] == 1:
            return {"product_id": "BIT-25JUL25", "status": "offline", "trading_disabled": True, "cancel_only": False, "is_disabled": False}
        return {"product_id": "BIT-25JUL25", "status": "online", "trading_disabled": False, "cancel_only": False, "is_disabled": False}

    gw = MagicMock()
    gw.get_product_status = _status
    monitor = MarketStatusMonitor(gw, _make_cm(), q, poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert monitor.trading_available is True  # recovered
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert any(e.get("event") == "market_trading_resumed" for e in events)


def test_gateway_get_product_status_returns_dict():
    from gateway import CoinbaseGateway
    from unittest.mock import patch, AsyncMock
    config = MagicMock()
    config.SYMBOL = "BIT"
    gw = CoinbaseGateway(config, asyncio.Queue())
    with patch.object(gw, "_get", AsyncMock(return_value={"product": {"product_id": "BIT-25JUL25", "status": "online"}})):
        result = asyncio.run(gw.get_product_status("BIT-25JUL25"))
    assert result is not None
    assert result.get("product_id") == "BIT-25JUL25"


def test_gateway_get_product_status_returns_none_on_error():
    from gateway import CoinbaseGateway
    from unittest.mock import patch, AsyncMock
    config = MagicMock()
    config.SYMBOL = "BIT"
    gw = CoinbaseGateway(config, asyncio.Queue())
    with patch.object(gw, "_get", AsyncMock(side_effect=RuntimeError("timeout"))):
        result = asyncio.run(gw.get_product_status("BIT-25JUL25"))
    assert result is None

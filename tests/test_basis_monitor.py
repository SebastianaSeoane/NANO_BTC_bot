from __future__ import annotations
import asyncio
import contextlib
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _make_gw(spot_price=109850.0):
    gw = MagicMock()
    gw.get_spot_price = AsyncMock(return_value=spot_price)
    return gw


def test_last_basis_is_none_before_first_poll():
    from basis_monitor import BasisMonitor
    gw = _make_gw()
    monitor = BasisMonitor(gw, asyncio.Queue(), futures_price_fn=lambda: 109910.0)
    assert monitor.last_basis is None
    assert monitor.last_basis_pct is None


def test_basis_computed_correctly():
    from basis_monitor import BasisMonitor
    q = asyncio.Queue()
    monitor = BasisMonitor(_make_gw(spot_price=109850.0), q,
                           futures_price_fn=lambda: 109910.0, poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert monitor.last_basis == pytest.approx(60.0, abs=0.01)
    assert monitor.last_basis_pct == pytest.approx(60.0 / 109850.0 * 100, abs=0.001)


def test_basis_publishes_metric():
    from basis_monitor import BasisMonitor
    import pytest
    q = asyncio.Queue()
    monitor = BasisMonitor(_make_gw(spot_price=109850.0), q,
                           futures_price_fn=lambda: 109910.0, poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert not q.empty()
    event = q.get_nowait()
    assert event.get("event") == "basis_update"
    assert "basis" in event
    assert "basis_pct" in event
    assert "spot" in event
    assert "futures" in event


def test_basis_none_when_spot_unavailable():
    from basis_monitor import BasisMonitor
    gw = MagicMock()
    gw.get_spot_price = AsyncMock(return_value=None)
    monitor = BasisMonitor(gw, asyncio.Queue(),
                           futures_price_fn=lambda: 109910.0, poll_interval_s=0.0)

    async def _run():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert monitor.last_basis is None


def test_gateway_get_spot_price_returns_float():
    from gateway import CoinbaseGateway
    from unittest.mock import patch, AsyncMock
    config = MagicMock()
    config.SYMBOL = "BIT"
    gw = CoinbaseGateway(config, asyncio.Queue())
    mock_response = {
        "trades": [{"price": "109850.00", "size": "0.01", "side": "BUY", "trade_id": "1"}]
    }
    with patch.object(gw, "_get", AsyncMock(return_value=mock_response)):
        price = asyncio.run(gw.get_spot_price())
    assert price == pytest.approx(109850.0)


def test_gateway_get_spot_price_returns_none_on_error():
    from gateway import CoinbaseGateway
    from unittest.mock import patch, AsyncMock
    config = MagicMock()
    config.SYMBOL = "BIT"
    gw = CoinbaseGateway(config, asyncio.Queue())
    with patch.object(gw, "_get", AsyncMock(side_effect=RuntimeError("timeout"))):
        price = asyncio.run(gw.get_spot_price())
    assert price is None

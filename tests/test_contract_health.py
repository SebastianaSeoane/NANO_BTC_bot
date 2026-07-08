# tests/test_contract_health.py
from __future__ import annotations
import asyncio
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, AsyncMock
from instrument import BIT_INSTRUMENT
from contract_manager import ContractManager


def _make_cm(days_to_expiry: int = 30) -> ContractManager:
    cm = ContractManager(BIT_INSTRUMENT)
    cm._set_active("BIT-25JUL25")
    cm.expiry_date = datetime.now(timezone.utc) + timedelta(days=days_to_expiry)
    return cm


def test_healthy_when_days_remaining():
    from contract_health import ContractHealthMonitor
    cm = _make_cm(days_to_expiry=15)
    q = asyncio.Queue()
    monitor = ContractHealthMonitor(cm, q)
    assert monitor.is_healthy is True
    assert monitor.entry_blocked is False


def test_entry_blocked_when_near_expiry():
    from contract_health import ContractHealthMonitor
    cm = _make_cm(days_to_expiry=1)   # <= 2 days → is_near_expiry
    q = asyncio.Queue()
    monitor = ContractHealthMonitor(cm, q)
    assert cm.is_near_expiry is True
    assert monitor.entry_blocked is True


def test_not_healthy_when_needs_rollover():
    from contract_health import ContractHealthMonitor
    cm = _make_cm(days_to_expiry=-1)  # past expiry
    q = asyncio.Queue()
    monitor = ContractHealthMonitor(cm, q)
    assert monitor.is_healthy is False
    assert monitor.entry_blocked is True


def test_run_publishes_warning_metric_when_near_expiry():
    from contract_health import ContractHealthMonitor
    cm = _make_cm(days_to_expiry=1)
    q = asyncio.Queue()
    monitor = ContractHealthMonitor(cm, q, check_interval_s=0.0)

    async def _run_one():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with __import__("contextlib").suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run_one())
    assert not q.empty()
    event = q.get_nowait()
    assert event.get("event") == "contract_near_expiry"
    assert event.get("days_to_expiry") == 1


def test_run_publishes_rollover_needed_metric():
    from contract_health import ContractHealthMonitor
    cm = _make_cm(days_to_expiry=-1)
    q = asyncio.Queue()
    monitor = ContractHealthMonitor(cm, q, check_interval_s=0.0)

    async def _run_one():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with __import__("contextlib").suppress(asyncio.CancelledError):
            await task

    asyncio.run(_run_one())
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    event_names = {e.get("event") for e in events}
    assert "contract_rollover_needed" in event_names

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from instrument import BIT_INSTRUMENT
from contract_manager import ContractManager


def _cm() -> ContractManager:
    return ContractManager(BIT_INSTRUMENT)


# ── Symbol parsing ─────────────────────────────────────────────────────────────

def test_parse_symbol_july():
    cm = _cm()
    dt = cm._parse_expiry("BIT-25JUL25")
    assert dt.year == 2025
    assert dt.month == 7
    assert dt.day == 25


def test_parse_symbol_december():
    cm = _cm()
    dt = cm._parse_expiry("BIT-26DEC25")
    assert dt.year == 2025
    assert dt.month == 12
    assert dt.day == 26


def test_parse_symbol_invalid_returns_none():
    cm = _cm()
    assert cm._parse_expiry("INVALID") is None
    assert cm._parse_expiry("BIT") is None
    assert cm._parse_expiry("") is None


# ── Active symbol and expiry tracking ─────────────────────────────────────────

def test_set_active_symbol_updates_expiry():
    cm = _cm()
    cm._set_active("BIT-25JUL25")
    assert cm.active_symbol == "BIT-25JUL25"
    assert cm.expiry_date is not None
    assert cm.expiry_date.month == 7
    assert cm.expiry_date.day == 25


def test_days_to_expiry_future():
    import datetime as dt_mod
    cm = _cm()
    future = datetime.now(timezone.utc) + dt_mod.timedelta(days=30)
    cm.expiry_date = future
    assert cm.days_to_expiry >= 29  # at least 29 (may be 30 depending on time of day)


def test_is_near_expiry_when_two_days_out():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=2)
    assert cm.is_near_expiry is True


def test_is_not_near_expiry_when_three_days_out():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=3)
    assert cm.is_near_expiry is False


def test_needs_rollover_when_expired():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(days=1)
    assert cm.needs_rollover is True


def test_needs_rollover_false_for_future_contract():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=10)
    assert cm.needs_rollover is False


# ── Default (no expiry set yet) ────────────────────────────────────────────────

def test_initial_state():
    cm = _cm()
    # Before refresh is called, active_symbol is based on base instrument symbol
    assert "BIT" in cm.active_symbol
    assert cm.expiry_date is None
    assert cm.is_near_expiry is False
    assert cm.needs_rollover is False


# ── refresh_active_contract (uses asyncio.run — no pytest-asyncio needed) ─────

def test_refresh_picks_nearest_expiry():
    import datetime as dt_mod
    cm = _cm()
    gateway = MagicMock()
    now = datetime.now(timezone.utc)
    near_date = now + dt_mod.timedelta(days=5)
    far_date  = now + dt_mod.timedelta(days=35)
    near_sym  = f"BIT-{near_date.day:02d}{near_date.strftime('%b').upper()}{near_date.strftime('%y')}"
    far_sym   = f"BIT-{far_date.day:02d}{far_date.strftime('%b').upper()}{far_date.strftime('%y')}"
    gateway._get = AsyncMock(return_value={
        "products": [
            {"product_id": far_sym,  "product_type": "FUTURE"},
            {"product_id": near_sym, "product_type": "FUTURE"},
        ]
    })
    result = asyncio.run(cm.refresh_active_contract(gateway))
    assert result == near_sym
    assert cm.active_symbol == near_sym


def test_refresh_falls_back_on_api_error():
    cm = _cm()
    gateway = MagicMock()
    gateway._get = AsyncMock(side_effect=Exception("API unreachable"))
    result = asyncio.run(cm.refresh_active_contract(gateway))
    # Falls back to computed front month — must still be a valid BIT symbol
    assert result.startswith("BIT-")
    assert len(result) > 4


def test_handle_rollover_closes_position_and_updates_symbol():
    """handle_rollover closes the open position and switches to the next contract."""
    import asyncio
    import datetime as dt_mod
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock
    from instrument import BIT_INSTRUMENT
    from contract_manager import ContractManager

    cm = ContractManager(BIT_INSTRUMENT)

    # Simulate an expired contract
    cm._set_active("BIT-25JUL25")
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(days=1)

    # Mock gateway
    gateway = MagicMock()
    gateway._channels = ["level2", "ticker"]
    gateway.subscribe = AsyncMock()
    near_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=30)
    new_sym = f"BIT-{near_date.day:02d}{near_date.strftime('%b').upper()}{near_date.strftime('%y')}"
    gateway._get = AsyncMock(return_value={
        "products": [{"product_id": new_sym, "product_type": "FUTURE"}]
    })

    # Mock execution engine with an open position
    exec_eng = MagicMock()
    exec_eng.open_position = MagicMock()
    exec_eng.open_position.direction = "long"
    exec_eng.open_position.contracts = 5
    exec_eng.open_position.entry_price = 60_000.0
    exec_eng.cancel_all = AsyncMock()

    # Mock market snapshot
    snapshot = MagicMock()
    snapshot.mark_price = 62_000.0

    asyncio.run(cm.handle_rollover(gateway, exec_eng, snapshot))

    # Position should be closed
    assert exec_eng.open_position is None
    exec_eng.cancel_all.assert_called_once()

    # Gateway should have been re-subscribed
    gateway.subscribe.assert_called_once()

    # Active symbol should have changed to the new contract
    assert cm.active_symbol != "BIT-25JUL25"
    assert cm.active_symbol.startswith("BIT-")

    # active_product_id should be set on gateway (consumed by Task 6)
    assert gateway.active_product_id == cm.active_symbol


def test_handle_rollover_execution_engine_position_cleared():
    """handle_rollover must clear execution_engine.open_position so callers can sync trade_manager."""
    import asyncio
    import datetime as dt_mod
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock
    from instrument import BIT_INSTRUMENT
    from contract_manager import ContractManager

    cm = ContractManager(BIT_INSTRUMENT)
    cm._set_active("BIT-25JUL25")
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(days=1)

    gateway = MagicMock()
    gateway._channels = ["level2", "ticker"]
    gateway.subscribe = AsyncMock()
    near_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=30)
    new_sym = f"BIT-{near_date.day:02d}{near_date.strftime('%b').upper()}{near_date.strftime('%y')}"
    gateway._get = AsyncMock(return_value={
        "products": [{"product_id": new_sym, "product_type": "FUTURE"}]
    })

    exec_eng = MagicMock()
    exec_eng.open_position = MagicMock()
    exec_eng.cancel_all = AsyncMock()
    snapshot = MagicMock()
    snapshot.mark_price = 62_000.0

    asyncio.run(cm.handle_rollover(gateway, exec_eng, snapshot))

    # Callers must be able to sync trade_manager by checking exec_eng.open_position is None
    assert exec_eng.open_position is None, (
        "handle_rollover must clear execution_engine.open_position so "
        "rollover_task can sync trade_manager.open_position"
    )

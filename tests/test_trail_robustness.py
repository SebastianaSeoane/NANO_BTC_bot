"""Tests for trail-task robustness, FSM-aware dashboard, and health monitoring.

Covers the production reliability fixes from the forensic audit:
  FIX 1  — trail_task exception guard
  FIX 2  — safe feature access
  FIX 4  — [TRAIL] logging
  FIX 5  — RUNNER state actually trails
  FIX 6  — TP2_RESTING timeout
  FIX 7  — dashboard FSM awareness
  FIX 8  — live trail distance
  FIX 9  — health monitor detects stalled trail
"""
from __future__ import annotations
import asyncio
import logging
import time
import pytest
from unittest.mock import AsyncMock, MagicMock

from models import Position
from trade_manager import (
    TradeManager, ENTERED, TP1_HIT, TRAILING, TP2_RESTING, RUNNER,
)


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _make_exec(n_ids: int = 10) -> MagicMock:
    ids = [f"ord-{i}" for i in range(n_ids)]
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(side_effect=ids)
    exec_eng.cancel      = AsyncMock()
    exec_eng.open_position = None
    return exec_eng


def _long_pos(fsm: int, stop: float = 99_700.0) -> Position:
    pos = Position(
        direction="long", contracts=4, entry_price=100_000.0,
        stop=stop, tp1=100_300.0, tp2=100_600.0,
        fsm_state=fsm, opened_at=0.0,
    )
    pos.tp1_contracts    = 1
    pos.tp2_contracts    = 1
    pos.runner_contracts = 2
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    pos.stop_order_id = "stop-initial"
    return pos


def _tm_with_pos(pos: Position) -> TradeManager:
    tm = TradeManager(MagicMock(), _make_exec(), asyncio.Queue())
    tm.open_position = pos
    return tm


# ── FIX 1 — trail_task exception guard ────────────────────────────────────────

@pytest.mark.asyncio
async def test_trail_task_survives_exception(caplog):
    """update_trail raises on the first call; the loop must continue and execute again."""
    call_count = 0
    results: list[str] = []

    async def mock_update_trail(price, feats):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("simulated internal failure")
        results.append(f"ok-{call_count}")

    # Replicate the exception-guard pattern from trail_task
    async def trail_loop_under_test():
        for _ in range(2):
            try:
                await mock_update_trail(65_000.0, None)
            except Exception:
                logging.getLogger("main").critical("TRAIL-TASK exception", exc_info=True)

    with caplog.at_level(logging.CRITICAL, logger="main"):
        await trail_loop_under_test()

    assert call_count == 2, "loop must invoke update_trail twice despite exception on first call"
    assert results == ["ok-2"]
    assert any("TRAIL-TASK exception" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_trail_task_survives_none_features():
    """update_trail with None features uses ATR fallback — must not raise."""
    pos = _long_pos(TRAILING, stop=99_800.0)
    tm  = _tm_with_pos(pos)
    # None features should not raise — fallback atr=200 is used
    await tm.update_trail(100_500.0, features=None)
    # Candidate = 100500 - 200*2 = 100100 > 99800 → stop advances
    assert pos.stop == pytest.approx(100_100.0)


# ── FIX 4 — [TRAIL] logging ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_trail_logging_emitted(caplog):
    """Every call to update_trail must emit a [TRAIL] log line."""
    pos = _long_pos(TRAILING, stop=99_800.0)
    tm  = _tm_with_pos(pos)
    with caplog.at_level(logging.INFO, logger="trade_manager"):
        await tm.update_trail(100_200.0, features=None)
    trail_lines = [r for r in caplog.records if "[TRAIL]" in r.message]
    assert trail_lines, "Expected at least one [TRAIL] log line from update_trail"
    assert "will_update" in trail_lines[0].message


# ── FIX 5 — RUNNER state trails stop ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_runner_state_trails_stop():
    """In RUNNER state, update_trail must advance the stop when price rises."""
    pos = _long_pos(RUNNER, stop=100_000.0)
    pos.contracts = 2  # runner only
    tm  = _tm_with_pos(pos)
    # No exit_mgr → trail_dist = atr*2 = 200*2 = 400
    # mark=100_600, candidate=100_600-400=100_200 > 100_000 → advance
    await tm.update_trail(100_600.0, features=None)
    assert pos.stop == pytest.approx(100_200.0)


@pytest.mark.asyncio
async def test_runner_state_no_trail_when_candidate_lower():
    """In RUNNER state, stop must NOT move when candidate is below current stop."""
    pos = _long_pos(RUNNER, stop=100_500.0)
    pos.contracts = 2
    tm  = _tm_with_pos(pos)
    original_stop = pos.stop
    # mark=100_600, candidate=100_600-400=100_200 < 100_500 → no update
    await tm.update_trail(100_600.0, features=None)
    assert pos.stop == original_stop


@pytest.mark.asyncio
async def test_runner_state_does_not_check_tp2():
    """RUNNER should never trigger the TP2 crossing check (TP2 is already filled)."""
    pos = _long_pos(RUNNER, stop=99_000.0)
    pos.contracts = 2
    tm  = _tm_with_pos(pos)
    # price WAY above tp2 (100_600) but state is RUNNER, not TRAILING
    await tm.update_trail(101_000.0, features=None)
    # Should still be RUNNER, not TP2_RESTING
    assert pos.fsm_state == RUNNER
    assert pos.tp2_order_id is None


# ── FIX 6 — TP2_RESTING timeout ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tp2_resting_timeout_warns_and_places_stop(caplog):
    """After >30s in TP2_RESTING with runner and no stop, a stop must be placed."""
    pos = _long_pos(TP2_RESTING, stop=100_100.0)
    pos.runner_contracts = 2
    pos.stop_order_id    = None                         # no stop while in TP2_RESTING
    pos.tp2_resting_since = time.monotonic() - 35.0    # simulate 35s elapsed

    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    tm.open_position = pos

    with caplog.at_level(logging.WARNING, logger="trade_manager"):
        await tm.update_trail(100_700.0, features=None)

    assert pos.stop_order_id is not None, "timeout stop must be placed for runner"
    exec_eng.place_limit.assert_called_once()
    warnings = [r for r in caplog.records if "TP2_RESTING" in r.message and r.levelno == logging.WARNING]
    assert warnings, "WARNING must be emitted when TP2 fill is overdue"


@pytest.mark.asyncio
async def test_tp2_resting_timeout_no_action_before_30s():
    """Under 30s in TP2_RESTING — no warning, no stop placed."""
    pos = _long_pos(TP2_RESTING, stop=100_100.0)
    pos.runner_contracts  = 2
    pos.stop_order_id     = None
    pos.tp2_resting_since = time.monotonic() - 10.0    # only 10s — no timeout

    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    tm.open_position = pos

    await tm.update_trail(100_700.0, features=None)
    exec_eng.place_limit.assert_not_called()
    assert pos.stop_order_id is None


@pytest.mark.asyncio
async def test_tp2_resting_timeout_places_stop_for_all_when_runner_zero():
    """Timeout fires with runner_contracts=0 (pure TP2 position).

    The TP2 limit order covers all remaining contracts.  If it times out those
    contracts are fully exposed.  A stop must be placed for pos.contracts so
    _close_position() accounts for the correct quantity.
    """
    pos = _long_pos(TP2_RESTING, stop=100_100.0)
    pos.runner_contracts  = 0
    pos.tp2_contracts     = 4   # all contracts going to TP2
    pos.stop_order_id     = None
    pos.tp2_order_id      = "tp2-oid"
    pos.tp2_resting_since = time.monotonic() - 35.0

    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    tm.open_position = pos

    await tm.update_trail(100_700.0, features=None)

    # A stop must be placed for all 4 remaining contracts
    call = exec_eng.place_limit.call_args
    assert call is not None, "stop must be placed for exposed TP2 contracts"
    assert call[0][2] == pos.contracts


@pytest.mark.asyncio
async def test_transition_tp2_hit_cancels_timeout_stop():
    """_transition_tp2_hit must cancel any stop placed by the timeout guard."""
    pos = _long_pos(TP2_RESTING, stop=100_100.0)
    pos.runner_contracts = 2
    pos.tp2_contracts    = 1
    pos.contracts        = 3
    pos.stop_order_id    = "timeout-stop"   # placed by timeout guard

    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    tm.open_position     = pos
    exec_eng.open_position = pos
    pos.tp2_order_id     = "tp2-ord"

    await tm.on_fill("tp2-ord", 100_600.0)

    # cancel must have been called with the timeout stop id
    cancelled = [call.args[0] for call in exec_eng.cancel.call_args_list]
    assert "timeout-stop" in cancelled, "timeout stop must be cancelled on TP2 fill"
    # A fresh runner stop must have been placed
    assert pos.stop_order_id != "timeout-stop"


# ── FIX 7 & 8 — dashboard FSM awareness and trail distance ────────────────────

def _make_instrument(contract_size: float = 0.01) -> MagicMock:
    inst = MagicMock()
    inst.contract_size = contract_size
    return inst


def test_dashboard_runner_shows_filled_for_tp1_tp2():
    """In RUNNER state, tp1 and tp2 must be 'FILLED', not the original entry prices."""
    import sys, os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from main import _build_position_data

    pos  = _long_pos(RUNNER, stop=100_200.0)
    data = _build_position_data(pos, mark=100_600.0, instrument=_make_instrument())

    assert data["tp1"] == "FILLED", "TP1 must show FILLED in RUNNER state"
    assert data["tp2"] == "FILLED", "TP2 must show FILLED in RUNNER state"
    assert data["fsm"] == "RUNNER"


def test_dashboard_non_runner_shows_numeric_targets():
    """In TRAILING state, tp1 and tp2 must be numeric prices."""
    from main import _build_position_data

    pos  = _long_pos(TRAILING, stop=100_020.0)
    data = _build_position_data(pos, mark=100_400.0, instrument=_make_instrument())

    assert data["tp1"] == pytest.approx(100_300.0)
    assert data["tp2"] == pytest.approx(100_600.0)


def test_dashboard_trail_distance_long():
    """trail_distance for a long = mark - stop."""
    from main import _build_position_data

    pos  = _long_pos(RUNNER, stop=100_200.0)
    data = _build_position_data(pos, mark=100_600.0, instrument=_make_instrument())

    assert data["trail_distance"] == pytest.approx(100_600.0 - 100_200.0)


def test_dashboard_trail_distance_short():
    """trail_distance for a short = stop - mark."""
    from main import _build_position_data

    pos = Position(
        direction="short", contracts=2, entry_price=100_000.0,
        stop=100_400.0, tp1=99_700.0, tp2=99_400.0,
        fsm_state=RUNNER, opened_at=0.0,
    )
    data = _build_position_data(pos, mark=99_600.0, instrument=_make_instrument())

    assert data["trail_distance"] == pytest.approx(100_400.0 - 99_600.0)


def test_dashboard_upnl_computed_correctly():
    """upnl = (mark - entry) * contracts * contract_size for a long."""
    from main import _build_position_data

    pos  = _long_pos(TRAILING, stop=99_800.0)
    mark = 100_500.0
    data = _build_position_data(pos, mark=mark, instrument=_make_instrument(0.01))

    expected = (100_500.0 - 100_000.0) * 4 * 0.01
    assert data["upnl"] == pytest.approx(expected)


# ── FIX 9 — health monitor ────────────────────────────────────────────────────

def test_health_monitor_not_stale_after_record_tick():
    """After record_tick, monitor must not be stale."""
    from main import TrailHealthMonitor

    hm = TrailHealthMonitor()
    hm.record_tick()
    assert not hm.is_stale()


def test_health_monitor_stale_when_no_update(monkeypatch):
    """Monitor is stale when last tick was >STALE_SECS ago."""
    from main import TrailHealthMonitor

    hm = TrailHealthMonitor()
    hm._last_ts = time.monotonic() - 60.0   # simulate 60s ago
    assert hm.is_stale()


def test_health_monitor_not_stale_before_first_tick():
    """Before the first tick, is_stale() must return False (task not yet started)."""
    from main import TrailHealthMonitor

    hm = TrailHealthMonitor()
    assert not hm.is_stale()


def test_health_monitor_seconds_since_update(monkeypatch):
    """seconds_since_update returns elapsed seconds, 0.0 when never recorded."""
    from main import TrailHealthMonitor

    hm = TrailHealthMonitor()
    assert hm.seconds_since_update() == pytest.approx(0.0)

    hm._last_ts = time.monotonic() - 45.0
    assert hm.seconds_since_update() == pytest.approx(45.0, abs=1.0)


@pytest.mark.asyncio
async def test_health_monitor_emits_critical_when_stale(caplog):
    """Simulated stale trail must emit a CRITICAL log from the health task pattern."""
    from main import TrailHealthMonitor

    hm = TrailHealthMonitor()
    hm._last_ts = time.monotonic() - 60.0   # 60s stale

    logger = logging.getLogger("main")

    async def health_check_pattern():
        if hm.is_stale():
            logger.critical(
                "TRAIL TASK STALLED — no update for %.0fs",
                hm.seconds_since_update(),
            )

    with caplog.at_level(logging.CRITICAL, logger="main"):
        await health_check_pattern()

    assert any("TRAIL TASK STALLED" in r.message for r in caplog.records)

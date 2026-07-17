"""Unit tests for ManualController — manual position override feature.

Covers:
  - close_50_pct: happy path, odd contracts, no position, double-click guard
  - close_100_pct: happy path, all orders cancelled, position cleared
  - FSM preserved (RUNNER after partial) / reset after full close
  - Stop order resized to remaining contracts after 50% close
  - All TP orders cancelled after 50% close
  - Analytics: performance_tracker.record_trade() IS called (strategy_id="manual")
  - CSV audit log written
  - Position + order consistency check (CRITICAL logged on mismatch)
  - Exception handling (exchange rejection simulation)
  - TP2 quantity audit: runner quantity verification post-close
  - Exchange quantity == internal quantity after every action
"""
from __future__ import annotations
import asyncio
import csv
import os
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from models import Position
from manual_controller import (
    ManualController, MANUAL_CLOSE_50, MANUAL_CLOSE_100, RUNNER,
)

# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_exec(n_ids: int = 20):
    ids = [f"ord-{i}" for i in range(n_ids)]
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(side_effect=ids)
    exec_eng.cancel = AsyncMock()
    exec_eng.paper_orders = {}
    exec_eng.open_position = None
    return exec_eng


def _long_pos(contracts: int = 4, fsm: int = 2, stop: float = 99_700.0) -> Position:
    pos = Position(
        direction="long", contracts=contracts, entry_price=100_000.0,
        stop=stop, tp1=100_300.0, tp2=100_600.0,
        fsm_state=fsm, opened_at=0.0,
    )
    pos.stop_order_id = "stop-0"
    pos.tp1_order_id  = "tp1-0"
    pos.tp2_order_id  = None
    pos.tp1_contracts    = 1
    pos.tp2_contracts    = 1
    pos.runner_contracts = 2
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    return pos


def _short_pos(contracts: int = 4, fsm: int = 2, stop: float = 100_300.0) -> Position:
    pos = Position(
        direction="short", contracts=contracts, entry_price=100_000.0,
        stop=stop, tp1=99_700.0, tp2=99_400.0,
        fsm_state=fsm, opened_at=0.0,
    )
    pos.stop_order_id = "stop-s"
    pos.tp1_order_id  = None
    pos.tp2_order_id  = None
    pos.tp1_contracts    = 1
    pos.tp2_contracts    = 1
    pos.runner_contracts = 2
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    return pos


def _make_tm(pos: "Position | None") -> MagicMock:
    tm = MagicMock()
    tm.open_position = pos
    return tm


def _make_ctrl(
    tm, exec_eng, log_dir: str,
    portfolio_monitor=None,
    performance_tracker=None,
) -> ManualController:
    inst = MagicMock()
    inst.contract_size = 0.01
    inst.fee_taker_pct = 0.0002
    q    = asyncio.Queue()
    return ManualController(
        tm, exec_eng, q, log_dir, inst,
        portfolio_monitor=portfolio_monitor,
        performance_tracker=performance_tracker,
    )


# ── close_50_pct ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_happy_path(tmp_path):
    """Closing 50% reduces contracts by half and places a new stop."""
    pos     = _long_pos(contracts=4)
    exec_eng = _make_exec()
    tm      = _make_tm(pos)
    ctrl    = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is True
    assert result["contracts_closed"]    == 2
    assert result["contracts_remaining"] == 2
    assert pos.contracts == 2


@pytest.mark.asyncio
async def test_close_50_odd_contracts_rounds_down(tmp_path):
    """With 3 contracts, close 1 (floor(3/2)=1) and keep 2."""
    pos      = _long_pos(contracts=3)
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is True
    assert result["contracts_closed"]    == 1
    assert result["contracts_remaining"] == 2
    assert pos.contracts == 2


@pytest.mark.asyncio
async def test_close_50_stop_resized_to_remaining(tmp_path):
    """After 50% close the new stop order must be for remaining contracts only."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.paper_orders["ord-0"] = MagicMock(contracts=2, status="open")
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    # place_limit called for new stop with remaining=2 contracts
    calls = exec_eng.place_limit.call_args_list
    assert len(calls) == 1
    _, kwargs = calls[0][0], calls[0][1] if calls[0][1] else {}
    args = calls[0][0]
    # place_limit(close_dir, price, contracts, reduce_only, post_only)
    assert args[2] == 2, f"Expected stop for 2 contracts, got {args[2]}"


@pytest.mark.asyncio
async def test_close_50_cancels_all_existing_orders(tmp_path):
    """All existing exit orders (stop, tp1, tp2) must be cancelled on 50% close."""
    pos = _long_pos(contracts=4)
    pos.stop_order_id = "stop-X"
    pos.tp1_order_id  = "tp1-X"
    pos.tp2_order_id  = "tp2-X"
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    cancelled = [call.args[0] for call in exec_eng.cancel.call_args_list]
    assert "stop-X" in cancelled
    assert "tp1-X"  in cancelled
    assert "tp2-X"  in cancelled


@pytest.mark.asyncio
async def test_close_50_fsm_transitions_to_runner(tmp_path):
    """After partial close the FSM must be RUNNER (pure trailing, no TP targets)."""
    pos = _long_pos(contracts=4, fsm=2)  # TRAILING
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    assert pos.fsm_state == RUNNER, f"Expected RUNNER(4), got {pos.fsm_state}"
    assert pos.runner_contracts == 2
    assert pos.tp2_contracts    == 0
    assert pos.tp1_contracts    == 0


@pytest.mark.asyncio
async def test_close_50_no_position(tmp_path):
    """Without an open position close_50_pct must return ok=False."""
    exec_eng = _make_exec()
    tm       = _make_tm(None)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is False
    assert "No open position" in result["error"]


@pytest.mark.asyncio
async def test_close_50_double_click_prevention(tmp_path):
    """A second call while _in_progress=True must be rejected immediately."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    ctrl._in_progress = True
    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is False
    assert "in progress" in result["error"].lower()
    exec_eng.place_limit.assert_not_called()


@pytest.mark.asyncio
async def test_close_50_pnl_calculation_long(tmp_path):
    """P&L = (mark - entry) × contracts_closed × cv for long."""
    pos = _long_pos(contracts=4)
    pos.entry_price = 100_000.0
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    # gross = (101000 - 100000) * 2 * 0.01 = 20.0
    # fees  = (100000 + 101000) * 2 * 0.01 * 0.0002 = 0.804
    assert result["pnl"] == pytest.approx(19.196, abs=0.001)


@pytest.mark.asyncio
async def test_close_50_pnl_calculation_short(tmp_path):
    """P&L = (entry - mark) × contracts_closed × cv for short."""
    pos = _short_pos(contracts=4)
    pos.entry_price = 100_000.0
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=99_000.0)

    # gross = (100000 - 99000) * 2 * 0.01 = 20.0
    # fees  = (100000 + 99000) * 2 * 0.01 * 0.0002 = 0.796
    assert result["pnl"] == pytest.approx(19.204, abs=0.001)


# ── close_100_pct ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_100_happy_path(tmp_path):
    """Full close clears position from both trade_manager and execution_engine."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is True
    assert result["contracts_closed"]    == 4
    assert result["contracts_remaining"] == 0
    assert tm.open_position   is None
    assert exec_eng.open_position is None


@pytest.mark.asyncio
async def test_close_100_cancels_all_orders(tmp_path):
    """All three order IDs (stop, tp1, tp2) must be cancelled on full close."""
    pos = _long_pos(contracts=4)
    pos.stop_order_id = "s1"
    pos.tp1_order_id  = "t1"
    pos.tp2_order_id  = "t2"
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_100_pct(mark_price=101_000.0)

    cancelled = [call.args[0] for call in exec_eng.cancel.call_args_list]
    assert "s1" in cancelled
    assert "t1" in cancelled
    assert "t2" in cancelled


@pytest.mark.asyncio
async def test_close_100_no_orphaned_orders(tmp_path):
    """After full close no new orders may be placed (no orphans)."""
    pos = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_100_pct(mark_price=101_000.0)

    exec_eng.place_limit.assert_not_called()


@pytest.mark.asyncio
async def test_close_100_no_position(tmp_path):
    """Without an open position close_100_pct must return ok=False."""
    exec_eng = _make_exec()
    tm       = _make_tm(None)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is False
    assert "No open position" in result["error"]


@pytest.mark.asyncio
async def test_close_100_double_click_prevention(tmp_path):
    """Double-click guard applies to close_100_pct as well."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    ctrl._in_progress = True
    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is False
    exec_eng.cancel.assert_not_called()


@pytest.mark.asyncio
async def test_close_100_fsm_position_cleared(tmp_path):
    """After full close, tm.open_position must be None (FSM reset)."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_100_pct(mark_price=101_000.0)

    assert tm.open_position is None


# ── Analytics isolation ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_writes_to_performance_tracker(tmp_path):
    """close_50_pct must call performance_tracker.record_trade() so the trade appears
    in trades.jsonl and the dashboard trade table."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    pt       = MagicMock()
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path), performance_tracker=pt)

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is True
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.exit_reason == MANUAL_CLOSE_50
    assert stats.pnl > 0   # long closed above entry
    assert stats.contracts == 2  # half of 4


@pytest.mark.asyncio
async def test_close_100_writes_to_performance_tracker(tmp_path):
    """close_100_pct must call performance_tracker.record_trade() for the full exit."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    pt       = MagicMock()
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path), performance_tracker=pt)

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is True
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.exit_reason == MANUAL_CLOSE_100
    assert stats.pnl > 0
    assert stats.contracts == 4


@pytest.mark.asyncio
async def test_close_100_duration_uses_monotonic_clock_not_wall_clock(tmp_path):
    """Bug found in a full-platform audit 2026-07-17: _build_trade_stats computed
    duration_s as time.time() - pos.opened_at, but pos.opened_at is always
    stamped with time.monotonic() everywhere else in the codebase (on_entry in
    trade_manager.py). Mixing the two clocks produced a nonsensical duration_s
    (~1.78 billion seconds) on every manually-closed trade in the real log.
    Pin both clocks to controlled values and assert the real, small duration."""
    pos = _long_pos(contracts=4)
    pos.opened_at = 1000.0   # a time.monotonic()-style timestamp
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm = _make_tm(pos)
    pt = MagicMock()
    ctrl = _make_ctrl(tm, exec_eng, str(tmp_path), performance_tracker=pt)

    with patch("manual_controller.time.monotonic", return_value=1090.0), \
         patch("manual_controller.time.time", return_value=1_784_400_000.0):
        result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is True
    stats = pt.record_trade.call_args[0][0]
    assert stats.duration_s == 90.0


# ── Analytics exit reason classification ──────────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_exit_reason_label(tmp_path):
    """Result action must be MANUAL_CLOSE_50."""
    pos  = _long_pos(contracts=4)
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["action"] == MANUAL_CLOSE_50


@pytest.mark.asyncio
async def test_close_100_exit_reason_label(tmp_path):
    """Result action must be MANUAL_CLOSE_100."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    ctrl = _make_ctrl(_make_tm(pos), exec_eng, str(tmp_path))

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["action"] == MANUAL_CLOSE_100


# ── Audit logging ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_writes_csv(tmp_path):
    """50% close must append a row to manual_interventions.csv."""
    pos  = _long_pos(contracts=4)
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    csv_path = tmp_path / "manual_interventions.csv"
    assert csv_path.exists(), "CSV file not created"
    rows = list(csv.DictReader(open(csv_path)))
    assert len(rows) == 1
    assert rows[0]["action"] == MANUAL_CLOSE_50
    assert int(rows[0]["contracts_closed"]) == 2


@pytest.mark.asyncio
async def test_close_100_writes_csv(tmp_path):
    """100% close must append a row to manual_interventions.csv."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    ctrl = _make_ctrl(_make_tm(pos), exec_eng, str(tmp_path))

    await ctrl.close_100_pct(mark_price=101_000.0)

    csv_path = tmp_path / "manual_interventions.csv"
    assert csv_path.exists()
    rows = list(csv.DictReader(open(csv_path)))
    assert rows[0]["action"] == MANUAL_CLOSE_100
    assert int(rows[0]["contracts_closed"]) == 4
    assert rows[0]["fsm_after"] == "CLOSED"


@pytest.mark.asyncio
async def test_consecutive_closes_append_csv_rows(tmp_path):
    """Multiple manual actions append separate CSV rows."""
    pos1  = _long_pos(contracts=4)
    exec1 = _make_exec()
    tm1   = _make_tm(pos1)
    ctrl  = _make_ctrl(tm1, exec1, str(tmp_path))
    await ctrl.close_50_pct(mark_price=101_000.0)

    # Simulate a second trade
    pos2  = _long_pos(contracts=2)
    exec2 = _make_exec()
    exec2.open_position = pos2
    ctrl._tm   = _make_tm(pos2)
    ctrl._exec = exec2
    await ctrl.close_100_pct(mark_price=102_000.0)

    rows = list(csv.DictReader(open(tmp_path / "manual_interventions.csv")))
    assert len(rows) == 2


# ── Position and order consistency ────────────────────────────────────────────

def test_consistency_check_logs_critical_on_contract_mismatch(tmp_path, caplog):
    """_check_consistency must log CRITICAL when pos.contracts != expected."""
    import logging
    pos      = _long_pos(contracts=99)   # corrupted — doesn't match expected
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    with caplog.at_level(logging.CRITICAL, logger="manual_controller"):
        ctrl._check_consistency(pos, expected_contracts=2, stop_order_id=None)

    assert any("CONSISTENCY FAIL" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_close_50_stop_order_qty_matches_remaining(tmp_path):
    """The new stop order's contract quantity must equal pos.contracts."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    # Pre-populate the paper_orders dict with the new stop we're about to place
    ctrl = _make_ctrl(_make_tm(pos), exec_eng, str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    new_stop_id = pos.stop_order_id
    assert new_stop_id is not None
    # The place_limit call for the new stop must have used remaining=2
    call_args = exec_eng.place_limit.call_args
    assert call_args[0][2] == 2, f"Expected 2 contracts for new stop, got {call_args[0][2]}"


# ── Exchange rejection (simulation) ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_exchange_rejection_returns_error(tmp_path):
    """If place_limit raises, close_50_pct must return ok=False and release the lock."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.place_limit = AsyncMock(side_effect=RuntimeError("Exchange rejected"))
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is False
    assert not ctrl.in_progress, "Lock must be released after exception"


@pytest.mark.asyncio
async def test_close_100_cancel_failure_returns_error(tmp_path):
    """If cancel raises, close_100_pct must return ok=False and release the lock."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.cancel = AsyncMock(side_effect=RuntimeError("Cancel failed"))
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is False
    assert not ctrl.in_progress


# ── TP2 execution audit ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tp2_resting_manual_close_50_leaves_correct_runner(tmp_path):
    """Manual 50% close in TP2_RESTING must leave exactly half the contracts as runner."""
    TP2_RESTING = 3
    pos = _long_pos(contracts=4, fsm=TP2_RESTING)
    pos.tp2_contracts    = 1
    pos.runner_contracts = 2
    # Simulate TP2_RESTING: stop was cancelled, TP2 limit open
    pos.stop_order_id = None
    pos.tp2_order_id  = "tp2-pending"
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    result = await ctrl.close_50_pct(mark_price=101_500.0)

    assert result["ok"] is True
    assert result["contracts_remaining"] == 2
    assert pos.contracts == 2
    assert pos.fsm_state == RUNNER


@pytest.mark.asyncio
async def test_runner_quantity_equals_remaining_after_partial_close(tmp_path):
    """After 50% close, runner_contracts must equal remaining contracts."""
    pos  = _long_pos(contracts=4)
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    assert pos.runner_contracts == pos.contracts


@pytest.mark.asyncio
async def test_exchange_qty_equals_internal_qty_after_partial_close(tmp_path):
    """Stop order quantity placed at exchange must equal pos.contracts."""
    pos      = _long_pos(contracts=6)
    exec_eng = _make_exec()
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    # place_limit called with remaining=3
    call = exec_eng.place_limit.call_args
    assert call[0][2] == 3
    assert pos.contracts == 3


@pytest.mark.asyncio
async def test_exchange_qty_cleared_after_full_close(tmp_path):
    """After full close, both tm.open_position and exec.open_position must be None."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    tm       = _make_tm(pos)
    ctrl     = _make_ctrl(tm, exec_eng, str(tmp_path))

    await ctrl.close_100_pct(mark_price=101_000.0)

    assert tm.open_position      is None
    assert exec_eng.open_position is None


# ── Balance accounting (credit_manual_close) ──────────────────────────────────

@pytest.mark.asyncio
async def test_close_50_credits_portfolio_balance(tmp_path):
    """close_50_pct must call portfolio_monitor.credit_manual_close(pnl)."""
    pos  = _long_pos(contracts=4)
    pos.entry_price = 100_000.0
    pm   = MagicMock()
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path), portfolio_monitor=pm)

    result = await ctrl.close_50_pct(mark_price=101_000.0)

    assert result["ok"] is True
    # gross=20.0; fees=(100000+101000)*2*0.01*0.0002=0.804
    expected_pnl = 20.0 - 0.804
    pm.credit_manual_close.assert_called_once_with(pytest.approx(expected_pnl, abs=0.001))


@pytest.mark.asyncio
async def test_close_100_credits_portfolio_balance(tmp_path):
    """close_100_pct must call portfolio_monitor.credit_manual_close(pnl)."""
    pos      = _long_pos(contracts=4)
    pos.entry_price = 100_000.0
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    pm   = MagicMock()
    ctrl = _make_ctrl(_make_tm(pos), exec_eng, str(tmp_path), portfolio_monitor=pm)

    result = await ctrl.close_100_pct(mark_price=101_000.0)

    assert result["ok"] is True
    # gross=40.0; fees=(100000+101000)*4*0.01*0.0002=1.608
    expected_pnl = 40.0 - 1.608
    pm.credit_manual_close.assert_called_once_with(pytest.approx(expected_pnl, abs=0.001))


@pytest.mark.asyncio
async def test_close_50_without_portfolio_monitor_no_error(tmp_path):
    """close_50_pct with no portfolio_monitor must not raise (backward compat)."""
    pos  = _long_pos(contracts=4)
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path), portfolio_monitor=None)
    result = await ctrl.close_50_pct(mark_price=101_000.0)
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_close_100_without_portfolio_monitor_no_error(tmp_path):
    """close_100_pct with no portfolio_monitor must not raise (backward compat)."""
    pos      = _long_pos(contracts=4)
    exec_eng = _make_exec()
    exec_eng.open_position = pos
    ctrl = _make_ctrl(_make_tm(pos), exec_eng, str(tmp_path), portfolio_monitor=None)
    result = await ctrl.close_100_pct(mark_price=101_000.0)
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_close_50_credits_cumulative_realized_pnl(tmp_path):
    """Partial close must accumulate to pos.cumulative_realized_pnl."""
    pos  = _long_pos(contracts=4)
    pos.entry_price = 100_000.0
    pos.cumulative_realized_pnl = 5.0  # pre-existing from TP1
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    # 5.0 existing + (20.0 gross - 0.804 fees) from this close
    assert pos.cumulative_realized_pnl == pytest.approx(24.196, abs=0.001)


@pytest.mark.asyncio
async def test_close_50_loss_credits_negative_pnl(tmp_path):
    """A losing manual close (mark < entry for long) credits a negative PnL."""
    pos      = _long_pos(contracts=4)
    pos.entry_price = 100_000.0
    pm       = MagicMock()
    ctrl     = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path), portfolio_monitor=pm)

    await ctrl.close_50_pct(mark_price=99_000.0)

    # gross=-20.0; fees=(100000+99000)*2*0.01*0.0002=0.796
    expected_pnl = -20.0 - 0.796
    pm.credit_manual_close.assert_called_once_with(pytest.approx(expected_pnl, abs=0.001))


@pytest.mark.asyncio
async def test_manual_partial_close_flag_set(tmp_path):
    """After close_50_pct, pos.manual_partial_close must be True."""
    pos  = _long_pos(contracts=4)
    ctrl = _make_ctrl(_make_tm(pos), _make_exec(), str(tmp_path))

    await ctrl.close_50_pct(mark_price=101_000.0)

    assert pos.manual_partial_close is True

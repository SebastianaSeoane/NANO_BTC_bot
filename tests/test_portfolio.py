from __future__ import annotations
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from models import Position, TradeStats
from portfolio import PortfolioMonitor, PortfolioSupervisor


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _config() -> MagicMock:
    cfg = MagicMock()
    cfg.DAILY_DRAWDOWN_LIMIT = 0.02
    cfg.MAX_CONSECUTIVE_LOSSES = 3
    cfg.HEARTBEAT_TIMEOUT_S = 15.0
    cfg.LATENCY_HALT_MS = 2000.0
    cfg.MARGIN_USAGE_LIMIT = 0.90
    cfg.SYMBOL = "BTC_USDC-PERPETUAL"
    cfg.PAPER_BALANCE = 10000.0
    return cfg


def _supervisor() -> PortfolioMonitor:
    return PortfolioMonitor(_config())


def _gateway(heartbeat_age: float = 0.0, latency_ms: float = 0.0) -> MagicMock:
    gw = MagicMock()
    gw.last_heartbeat_ts = time.monotonic() - heartbeat_age
    gw.last_roundtrip_ms = latency_ms
    gw.send = AsyncMock(return_value={})
    return gw


def _snapshot(
    equity: float = 1000.0,
    margin_used: float = 100.0,
    realized_pnl_today: float = 0.0,
    unrealized_pnl: float = 0.0,
) -> MagicMock:
    snap = MagicMock()
    snap.equity = equity
    snap.margin_used = margin_used
    snap.realized_pnl_today = realized_pnl_today
    snap.unrealized_pnl = unrealized_pnl
    return snap


def _trade_stats(pnl: float) -> TradeStats:
    return TradeStats(
        direction="long",
        entry=100_000.0,
        exit=100_000.0 + pnl,
        contracts=1,
        pnl=pnl,
        slippage_bps=0.5,
        duration_s=120.0,
        fsm_exit_state=0,
        ts=time.time(),
    )


# ---------------------------------------------------------------------------
# Alias
# ---------------------------------------------------------------------------

def test_portfolio_monitor_alias():
    assert PortfolioSupervisor is PortfolioMonitor


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

def test_initial_state():
    s = _supervisor()
    assert s.halt is False
    assert s.daily_drawdown == 0.0
    assert s.open_position is None
    assert s.consecutive_losses == 0


def test_equity_starts_at_paper_balance():
    cfg = MagicMock()
    cfg.PAPER_BALANCE = 5000.0
    cfg.DAILY_DRAWDOWN_LIMIT = 0.02
    cfg.MARGIN_USAGE_LIMIT = 0.90
    cfg.MAX_CONSECUTIVE_LOSSES = 3
    cfg.HEARTBEAT_TIMEOUT_S = 15.0
    cfg.LATENCY_HALT_MS = 2000.0
    pm = PortfolioMonitor(cfg)
    assert pm.equity == 5000.0


# ---------------------------------------------------------------------------
# record_trade / record_loss / record_win
# ---------------------------------------------------------------------------

def test_record_loss_increments():
    s = _supervisor()
    s.record_loss()
    s.record_loss()
    assert s.consecutive_losses == 2


def test_record_win_resets():
    s = _supervisor()
    s.record_loss()
    s.record_loss()
    s.record_win()
    assert s.consecutive_losses == 0


def test_record_trade_win():
    s = _supervisor()
    s.record_loss()
    s.record_trade(_trade_stats(pnl=50.0))
    assert s.consecutive_losses == 0


def test_record_trade_loss():
    s = _supervisor()
    s.record_trade(_trade_stats(pnl=-20.0))
    assert s.consecutive_losses == 1


def test_record_trade_breakeven_counts_as_win():
    s = _supervisor()
    s.record_loss()
    s.record_trade(_trade_stats(pnl=0.0))
    assert s.consecutive_losses == 0


def test_record_trade_updates_daily_pnl():
    """record_trade must accumulate _daily_pnl, update paper_balance, and update daily_drawdown."""
    s = _supervisor()
    s._paper_balance = 1000.0
    s.record_trade(_trade_stats(pnl=-15.0))
    s.record_trade(_trade_stats(pnl=-10.0))
    assert s._daily_pnl == -25.0
    # After -15: paper_balance=985; after -10: paper_balance=975
    # drawdown = max(0, -(-25)/975) = 25/975
    assert abs(s.daily_drawdown - 25.0 / 975.0) < 1e-9


def test_record_trade_drawdown_positive_magnitude():
    """daily_drawdown is always >= 0 even for losses."""
    s = _supervisor()
    s.record_trade(_trade_stats(pnl=-20.0))
    assert s.daily_drawdown >= 0.0


def test_record_trade_fires_halt_on_max_consecutive_losses():
    """record_trade sets halt when consecutive losses hit the limit."""
    s = _supervisor()
    for _ in range(3):
        s.record_trade(_trade_stats(pnl=-5.0))
    assert s.halt is True


def test_record_trade_fires_halt_on_daily_drawdown():
    """record_trade sets halt when daily drawdown reaches limit."""
    s = _supervisor()
    s._paper_balance = 1000.0
    # 3% loss on first trade exceeds 2% limit
    s.record_trade(_trade_stats(pnl=-30.0))
    assert s.halt is True


def test_record_trade_updates_paper_balance():
    """record_trade updates paper balance by the trade PnL."""
    cfg = MagicMock()
    cfg.PAPER_BALANCE = 10000.0
    cfg.DAILY_DRAWDOWN_LIMIT = 0.02
    cfg.MAX_CONSECUTIVE_LOSSES = 3
    pm = PortfolioMonitor(cfg)
    stats = TradeStats("long", 50000.0, 50200.0, 1, 200.0, 1.0, 300.0, 3, 0.0)
    pm.record_trade(stats)
    assert pm.equity == 10200.0


def test_record_trade_calls_performance_tracker():
    """record_trade calls performance_tracker.record_trade if tracker is set."""
    s = _supervisor()
    pt = MagicMock()
    s.set_performance_tracker(pt)
    stats = _trade_stats(pnl=100.0)
    s.record_trade(stats)
    pt.record_trade.assert_called_once_with(stats)


def test_record_trade_no_tracker_no_error():
    """record_trade does not raise when performance_tracker is None."""
    s = _supervisor()
    s.record_trade(_trade_stats(pnl=50.0))  # must not raise


# ---------------------------------------------------------------------------
# update_heartbeat / update_latency / update_snapshot
# ---------------------------------------------------------------------------

def test_update_heartbeat_stores_timestamp():
    s = _supervisor()
    ts = time.monotonic() - 5.0
    s.update_heartbeat(ts)
    assert s._last_heartbeat_ts == ts


def test_update_latency_below_threshold_no_halt():
    s = _supervisor()
    s.update_latency(1999.0)
    assert s._last_latency_ms == 1999.0
    assert s.halt is False


def test_update_latency_at_threshold_fires_halt():
    """At exactly LATENCY_HALT_MS (>=), halt should be set."""
    s = _supervisor()
    s.update_latency(2000.0)
    assert s._last_latency_ms == 2000.0
    assert s.halt is True


def test_update_latency_above_threshold_fires_halt():
    s = _supervisor()
    s.update_latency(2500.0)
    assert s.halt is True


def test_update_snapshot_no_error():
    """update_snapshot should not raise (equity read from self._paper_balance in paper mode)."""
    s = _supervisor()
    snap = _snapshot(equity=5000.0, margin_used=1200.0)
    s.update_snapshot(snap)  # should be a no-op, must not raise


# ---------------------------------------------------------------------------
# set_execution_engine / set_performance_tracker
# ---------------------------------------------------------------------------

def test_set_execution_engine_stores_reference():
    s = _supervisor()
    eng = MagicMock()
    s.set_execution_engine(eng)
    assert s._execution_engine is eng


def test_set_performance_tracker_stores_reference():
    s = _supervisor()
    pt = MagicMock()
    s.set_performance_tracker(pt)
    assert s._performance_tracker is pt


# ---------------------------------------------------------------------------
# _check_triggers
# ---------------------------------------------------------------------------

def test_no_trigger_when_healthy():
    s = _supervisor()
    gw = _gateway()
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is None


def test_daily_drawdown_trigger():
    s = _supervisor()
    gw = _gateway()
    # Force daily_pnl to cause > 2% drawdown against paper_balance
    s._paper_balance = 1000.0
    s._daily_pnl = -25.0  # 25/1000 = 2.5% > 2% limit
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is not None
    assert "daily_drawdown" in result


def test_consecutive_losses_trigger():
    s = _supervisor()
    s._consecutive_losses = 3
    gw = _gateway()
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is not None
    assert "consecutive_losses" in result


def test_heartbeat_timeout_trigger():
    s = _supervisor()
    # Simulate a heartbeat received 20s ago (read from gateway, not supervisor)
    gw = _gateway(heartbeat_age=20.0)
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is not None
    assert "heartbeat_age" in result


def test_heartbeat_at_boundary_trips():
    """heartbeat_age == HEARTBEAT_TIMEOUT_S must trigger (>= check)."""
    s = _supervisor()
    gw = _gateway(heartbeat_age=15.0)
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is not None
    assert "heartbeat_age" in result


def test_shutdown_requested_trigger():
    s = _supervisor()
    gw = _gateway()
    s.request_shutdown()
    snap = _snapshot()
    result = s._check_triggers(snap, gw)
    assert result is not None
    assert "shutdown" in result


def test_zero_equity_avoids_division():
    """Snapshot with equity=0 must not raise ZeroDivisionError (paper mode uses _paper_balance)."""
    s = _supervisor()
    gw = _gateway()
    snap = _snapshot(equity=0.0, margin_used=500.0)
    # Should not raise — paper mode uses self._paper_balance (10000.0), not snapshot.equity
    s._check_triggers(snap, gw)


# ---------------------------------------------------------------------------
# _fire_circuit_breaker (async)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fire_circuit_breaker_sets_halt():
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    with pytest.raises(SystemExit):
        await s._fire_circuit_breaker("test_reason", gw, q)
    assert s.halt is True


@pytest.mark.asyncio
async def test_fire_circuit_breaker_emits_metric():
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    with pytest.raises(SystemExit):
        await s._fire_circuit_breaker("test_reason", gw, q)
    event = q.get_nowait()
    assert event["event"] == "circuit_breaker"
    assert event["reason"] == "test_reason"


@pytest.mark.asyncio
async def test_fire_circuit_breaker_calls_execution_engine_cancel():
    """Paper mode: circuit breaker calls execution_engine.cancel_all(), not gateway.send."""
    s = _supervisor()
    eng = MagicMock()
    eng.cancel_all = AsyncMock()
    s.set_execution_engine(eng)
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    with pytest.raises(SystemExit):
        await s._fire_circuit_breaker("test_reason", gw, q)
    eng.cancel_all.assert_called_once()
    # gateway.send must NOT be called in paper mode
    gw.send.assert_not_called()


@pytest.mark.asyncio
async def test_fire_circuit_breaker_no_execution_engine_no_error():
    """If no execution_engine is set, circuit breaker still fires cleanly."""
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    with pytest.raises(SystemExit):
        await s._fire_circuit_breaker("test_reason", gw, q)
    assert s.halt is True
    # gateway.send must NOT be called in paper mode
    gw.send.assert_not_called()


@pytest.mark.asyncio
async def test_fire_circuit_breaker_still_halts_if_cancel_raises():
    """If execution_engine.cancel_all raises, circuit breaker still sets halt and raises SystemExit."""
    s = _supervisor()
    eng = MagicMock()
    eng.cancel_all = AsyncMock(side_effect=Exception("engine dead"))
    s.set_execution_engine(eng)
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    with pytest.raises((SystemExit, Exception)):
        await s._fire_circuit_breaker("latency=9999ms", gw, q)
    assert s.halt is True


# ---------------------------------------------------------------------------
# run() loop (async)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_captures_starting_equity():
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()

    snap = _snapshot(equity=2000.0)
    execution_engine = MagicMock()
    execution_engine.open_position = None

    async def _run_one_tick():
        # patch asyncio.sleep to return immediately then cancel
        call_count = 0

        async def fast_sleep(_):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError

        import portfolio as portfolio_module
        original_sleep = asyncio.sleep
        asyncio.sleep = fast_sleep
        try:
            await s.run(lambda: snap, gw, execution_engine, q)
        except asyncio.CancelledError:
            pass
        finally:
            asyncio.sleep = original_sleep

    await _run_one_tick()
    assert s._starting_equity == 2000.0


@pytest.mark.asyncio
async def test_run_mirrors_open_position():
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()

    pos = MagicMock(spec=Position)
    snap = _snapshot(equity=1000.0)
    execution_engine = MagicMock()
    execution_engine.open_position = pos

    call_count = 0
    original_sleep = asyncio.sleep

    async def fast_sleep(_):
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            raise asyncio.CancelledError

    asyncio.sleep = fast_sleep
    try:
        await s.run(lambda: snap, gw, execution_engine, q)
    except asyncio.CancelledError:
        pass
    finally:
        asyncio.sleep = original_sleep

    assert s.open_position is pos


@pytest.mark.asyncio
async def test_run_skips_none_snapshot():
    """If get_snapshot() returns None, the loop should continue without error."""
    s = _supervisor()
    gw = _gateway()
    q: asyncio.Queue = asyncio.Queue()
    execution_engine = MagicMock()
    execution_engine.open_position = None

    call_count = 0
    original_sleep = asyncio.sleep

    async def fast_sleep(_):
        nonlocal call_count
        call_count += 1
        if call_count > 2:
            raise asyncio.CancelledError

    asyncio.sleep = fast_sleep
    try:
        await s.run(lambda: None, gw, execution_engine, q)
    except asyncio.CancelledError:
        pass
    finally:
        asyncio.sleep = original_sleep

    # No error — starting equity stays 0 since no snapshot ever returned
    assert s._starting_equity == 0.0

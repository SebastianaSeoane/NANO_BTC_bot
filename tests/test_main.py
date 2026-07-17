"""Tests for main.py Task-6 wiring: StartupManager + CheckpointManager integration."""
from __future__ import annotations
import asyncio
import contextlib
import hashlib
import os
import sys
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_main_source() -> str:
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
    with open(path) as f:
        return f.read()


def _import_main():
    sys.modules.pop("main", None)
    import main as m
    return m


# ── Module-level constants ────────────────────────────────────────────────────

def test_strategy_version_exists():
    m = _import_main()
    assert hasattr(m, "STRATEGY_VERSION")
    assert m.STRATEGY_VERSION == "1.0"


def test_strategy_version_is_string():
    m = _import_main()
    assert isinstance(m.STRATEGY_VERSION, str)


# ── _config_hash ──────────────────────────────────────────────────────────────

def test_config_hash_is_stable():
    """Same config → same hash on repeated calls (deterministic)."""
    m = _import_main()
    config = MagicMock()
    config.MAX_LEVERAGE = 3
    config.DAILY_DRAWDOWN_LIMIT = 0.05
    config.MAX_CONSECUTIVE_LOSSES = 3
    assert m._config_hash(config) == m._config_hash(config)


def test_config_hash_format():
    """Hash starts with 'sha256:' and has exactly 16 hex chars appended."""
    m = _import_main()
    config = MagicMock()
    config.MAX_LEVERAGE = 3
    config.DAILY_DRAWDOWN_LIMIT = 0.05
    config.MAX_CONSECUTIVE_LOSSES = 3
    h = m._config_hash(config)
    assert h.startswith("sha256:")
    assert len(h) == len("sha256:") + 16


def test_config_hash_matches_manual_computation():
    """Hash value matches manual SHA-256 of the pipe-delimited config string."""
    m = _import_main()
    config = MagicMock()
    config.MAX_LEVERAGE = 3
    config.DAILY_DRAWDOWN_LIMIT = 0.05
    config.MAX_CONSECUTIVE_LOSSES = 3
    raw = f"{config.MAX_LEVERAGE}|{config.DAILY_DRAWDOWN_LIMIT}|{config.MAX_CONSECUTIVE_LOSSES}"
    expected = "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:16]
    assert m._config_hash(config) == expected


def test_config_hash_changes_with_different_leverage():
    """Different leverage → different config hash."""
    m = _import_main()
    c1, c2 = MagicMock(), MagicMock()
    c1.MAX_LEVERAGE = 3
    c1.DAILY_DRAWDOWN_LIMIT = 0.05
    c1.MAX_CONSECUTIVE_LOSSES = 3
    c2.MAX_LEVERAGE = 5
    c2.DAILY_DRAWDOWN_LIMIT = 0.05
    c2.MAX_CONSECUTIVE_LOSSES = 3
    assert m._config_hash(c1) != m._config_hash(c2)


# ── Structural / source checks ────────────────────────────────────────────────

def test_subscribe_after_startup_manager_run():
    """gateway.subscribe(CHANNELS) must appear AFTER startup_mgr.run() in source."""
    src = _get_main_source()
    startup_idx = src.index("_startup_result = await startup_mgr.run()")
    subscribe_idx = src.index("await gateway.subscribe(CHANNELS)")
    assert startup_idx < subscribe_idx, (
        "startup_mgr.run() must be called before gateway.subscribe()"
    )


def test_core_tasks_created_before_startup_manager():
    """core_tasks list is created before StartupManager is instantiated."""
    src = _get_main_source()
    core_tasks_idx = src.index("core_tasks = [")
    startup_mgr_idx = src.index("startup_mgr = StartupManager(")
    assert core_tasks_idx < startup_mgr_idx, (
        "core_tasks must be created before StartupManager is instantiated"
    )


def test_startup_manager_correct_keyword_args_in_source():
    """StartupManager call uses the required keyword arguments."""
    src = _get_main_source()
    assert "active_contract=gateway.active_product_id" in src
    assert "strategy_version=STRATEGY_VERSION" in src
    assert "config_hash=_config_hash(config)" in src
    assert "checkpoint_path=_checkpoint_path" in src


def test_checkpoint_write_before_save_balance_in_source():
    """CheckpointManager.write() appears in finally block before _save_balance()."""
    src = _get_main_source()
    assert "CheckpointManager(_checkpoint_path).write(" in src
    ckpt_idx = src.index("CheckpointManager(_checkpoint_path).write(")
    save_idx = src.index("_save_balance(")
    assert ckpt_idx < save_idx, (
        "Checkpoint write must happen before _save_balance() in the finally block"
    )


def test_stats_startup_key_present_in_source():
    """dashboard_task sets stats['startup'] from _startup_result."""
    src = _get_main_source()
    assert 'stats["startup"]' in src
    assert "_startup_result.source" in src
    assert "_startup_result.bars_loaded" in src
    assert "_startup_result.init_time_s" in src


def test_checkpoint_manager_imported():
    """CheckpointManager is importable from main."""
    m = _import_main()
    from checkpoint import CheckpointManager
    assert hasattr(m, "CheckpointManager")
    assert m.CheckpointManager is CheckpointManager


def test_startup_manager_imported():
    """StartupManager and StartupResult are importable from main."""
    m = _import_main()
    from startup_manager import StartupManager, StartupResult
    assert hasattr(m, "StartupManager")
    assert m.StartupManager is StartupManager


# ── Integration: StartupManager called with correct args ──────────────────────

def _make_main_patches(tmp_path, *, startup_mgr_cls=None, checkpoint_cls=None):
    """Return a dict of patches to run main() briefly in a test."""
    from startup_manager import StartupResult

    startup_result = StartupResult(source="live", bars_loaded=0, init_time_s=0.01)

    gateway_mock = MagicMock()
    gateway_mock.connected = True
    gateway_mock.raw_queue = asyncio.Queue()
    gateway_mock.active_product_id = "BIT-31JUL26-CDE"
    gateway_mock.run = AsyncMock(side_effect=asyncio.CancelledError)
    gateway_mock.subscribe = AsyncMock()

    pm_mock = MagicMock()
    pm_mock.equity = 1000.0
    pm_mock._daily_pnl = 0.0
    pm_mock.daily_drawdown = 0.0
    pm_mock._consecutive_losses = 0
    pm_mock.halt = False
    pm_mock._paper_balance = 1000.0
    pm_mock.closed_trades = []
    pm_mock.request_shutdown = MagicMock()

    class _TestShutdown(Exception):
        pass

    async def _pm_run(*args, **kwargs):
        # Raise a plain Exception so it is caught by main()'s
        # `except (SystemExit, Exception)` and triggers the finally block.
        raise _TestShutdown("test shutdown — exits gather")

    pm_mock.run = _pm_run

    mde_mock = MagicMock()
    mde_mock.snapshot = MagicMock()
    mde_mock.snapshot.mark_price = 0.0
    mde_mock.snapshot.candles_3m = []
    mde_mock.get_state = MagicMock(return_value={"candles_3m": [], "min1_buffer": {}})

    async def _mde_run(*_args, **_kwargs):
        await asyncio.sleep(9999)

    mde_mock.run = _mde_run

    fe_mock = MagicMock()
    fe_mock.compute = MagicMock(return_value=None)
    fe_mock.get_state = MagicMock(return_value={
        "atr_value": None, "bandwidth_history": [],
        "volume_history": [], "atr_history": [], "last_candle_ts": -1,
    })

    val_result = MagicMock()
    val_result.passed = True
    val_result.report = "OK"
    val_result.active_symbol = "BIT-31JUL26-CDE"

    if startup_mgr_cls is None:
        sm_mock = MagicMock()
        sm_mock.run = AsyncMock(return_value=startup_result)
        startup_mgr_cls_to_use = MagicMock(return_value=sm_mock)
    else:
        startup_mgr_cls_to_use = startup_mgr_cls

    if checkpoint_cls is None:
        ckpt_instance = MagicMock()
        checkpoint_cls_to_use = MagicMock(return_value=ckpt_instance)
    else:
        checkpoint_cls_to_use = checkpoint_cls

    config_mock = MagicMock()
    config_mock.LOG_DIR = str(tmp_path)
    config_mock.LOG_RETAIN_DAYS = 7
    config_mock.MAX_LEVERAGE = 3
    config_mock.DAILY_DRAWDOWN_LIMIT = 0.05
    config_mock.MAX_CONSECUTIVE_LOSSES = 3

    iv_mock = MagicMock()
    iv_mock.validate = AsyncMock(return_value=val_result)

    cm_mock = MagicMock()
    cm_mock.refresh_active_contract = AsyncMock(return_value="BIT-31JUL26-CDE")
    cm_mock.active_symbol = "BIT-31JUL26-CDE"
    cm_mock.days_to_expiry = 10
    cm_mock.expiry_date = None
    cm_mock.is_near_expiry = False
    cm_mock.needs_rollover = False

    return {
        "gateway_mock": gateway_mock,
        "pm_mock": pm_mock,
        "mde_mock": mde_mock,
        "fe_mock": fe_mock,
        "val_result": val_result,
        "startup_mgr_cls": startup_mgr_cls_to_use,
        "checkpoint_cls": checkpoint_cls_to_use,
        "config_mock": config_mock,
        "iv_mock": iv_mock,
        "cm_mock": cm_mock,
    }


async def _run_main_with_patches(mocks):
    sys.modules.pop("main", None)
    import main as m

    patches = [
        patch.object(m, "load_config", return_value=mocks["config_mock"]),
        patch.object(m, "MetricsLogger"),
        patch.object(m, "StructuredLogger"),
        patch.object(m, "DiagnosticsCollector"),
        patch.object(m, "ShadowTrader"),
        patch.object(m, "DashboardServer"),
        patch.object(m, "CoinbaseGateway", return_value=mocks["gateway_mock"]),
        patch.object(m, "MarketDataEngine", return_value=mocks["mde_mock"]),
        patch.object(m, "FeatureEngine", return_value=mocks["fe_mock"]),
        patch.object(m, "CompressionBreakoutStrategy"),
        patch.object(m, "TrendContinuationStrategy"),
        patch.object(m, "StrategyRouter"),
        patch.object(m, "SignalEngine"),
        patch.object(m, "RiskManager"),
        patch.object(m, "PerformanceTracker"),
        patch.object(m, "PortfolioMonitor", return_value=mocks["pm_mock"]),
        patch.object(m, "ExecutionEngine"),
        patch.object(m, "ExecutionAnalytics"),
        patch.object(m, "TradeManager"),
        patch.object(m, "ExitManager"),
        patch.object(m, "InstrumentValidator", return_value=mocks["iv_mock"]),
        patch.object(m, "ContractManager", return_value=mocks["cm_mock"]),
        patch.object(m, "ContractHealthMonitor"),
        patch.object(m, "MarketStatusMonitor"),
        patch.object(m, "BasisMonitor"),
        patch.object(m, "StartupManager", mocks["startup_mgr_cls"]),
        patch.object(m, "CheckpointManager", mocks["checkpoint_cls"]),
        patch.object(m, "signal"),
        patch.object(m, "_save_balance"),
        # Patch os.makedirs so it doesn't actually create dirs
        patch("os.makedirs"),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        try:
            await m.main()
        except (SystemExit, asyncio.CancelledError, Exception):
            pass


@pytest.mark.asyncio
async def test_startup_manager_called_with_correct_args(tmp_path):
    """StartupManager must be instantiated with the right kwargs inside main()."""
    captured: dict = {}

    class CapturingStartupManager:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def run(self):
            from startup_manager import StartupResult
            return StartupResult(source="live", bars_loaded=0, init_time_s=0.0)

    mocks = _make_main_patches(tmp_path, startup_mgr_cls=CapturingStartupManager)
    await _run_main_with_patches(mocks)

    assert captured.get("active_contract") == "BIT-31JUL26-CDE", (
        f"active_contract mismatch: {captured}"
    )
    assert captured.get("strategy_version") == "1.0", (
        f"strategy_version mismatch: {captured}"
    )
    ch = captured.get("config_hash", "")
    assert ch.startswith("sha256:"), f"config_hash not sha256: {ch!r}"
    assert "checkpoint_path" in captured, "checkpoint_path not passed to StartupManager"


@pytest.mark.asyncio
async def test_checkpoint_written_on_shutdown(tmp_path):
    """CheckpointManager.write() must be called during shutdown (finally block)."""
    write_calls: list = []

    class RecordingCheckpointManager:
        def __init__(self, path: str):
            self._path = path

        def write(self, *args, **kwargs):
            write_calls.append({"args": args, "kwargs": kwargs})

    mocks = _make_main_patches(tmp_path, checkpoint_cls=RecordingCheckpointManager)
    await _run_main_with_patches(mocks)

    assert len(write_calls) >= 1, "CheckpointManager.write() was never called"


@pytest.mark.asyncio
async def test_checkpoint_path_uses_log_dir(tmp_path):
    """Checkpoint path should be inside config.LOG_DIR."""
    checkpoint_paths: list[str] = []

    class PathCapturingCheckpointManager:
        def __init__(self, path: str):
            checkpoint_paths.append(path)

        def write(self, *args, **kwargs):
            pass

    mocks = _make_main_patches(tmp_path, checkpoint_cls=PathCapturingCheckpointManager)
    await _run_main_with_patches(mocks)

    assert len(checkpoint_paths) >= 1, "CheckpointManager was never instantiated"
    assert str(tmp_path) in checkpoint_paths[-1], (
        f"checkpoint path {checkpoint_paths[-1]!r} is not under LOG_DIR {tmp_path}"
    )
    assert "startup_checkpoint.json" in checkpoint_paths[-1]


# ── _is_full_stop (post-stop cooldown gate) ───────────────────────────────────

def _trade(fsm_exit_state: int, exit_reason: str, pnl: float):
    from models import TradeStats
    return TradeStats(
        direction="long", entry=100_000.0, exit=99_000.0, contracts=5,
        pnl=pnl, slippage_bps=0.0, duration_s=60.0,
        fsm_exit_state=fsm_exit_state, ts=0.0, exit_reason=exit_reason,
    )


def test_full_stop_triggers_cooldown():
    """A full -1R initial stop (ENTERED + 'Stop' + negative PnL) qualifies."""
    m = _import_main()
    assert m._is_full_stop(_trade(0, "Stop", -52.0)) is True


def test_tp1_partial_does_not_trigger_cooldown():
    """Regression: TP1 partials are recorded with fsm_exit_state=ENTERED but must
    NOT start the 25-minute post-stop cooldown (they are wins)."""
    m = _import_main()
    assert m._is_full_stop(_trade(0, "TP1", 30.0)) is False


def test_time_exit_does_not_trigger_cooldown():
    m = _import_main()
    assert m._is_full_stop(_trade(0, "Time Exit", -4.0)) is False


def test_breakeven_stop_in_entered_does_not_trigger_cooldown():
    """Early-BE exits happen in ENTERED state with exit_reason='Stop' but ~0R PnL."""
    m = _import_main()
    assert m._is_full_stop(_trade(0, "Stop", 1.2)) is False


def test_trail_stop_does_not_trigger_cooldown():
    m = _import_main()
    assert m._is_full_stop(_trade(2, "Trail Stop", -10.0)) is False


def test_shutdown_close_does_not_trigger_cooldown():
    m = _import_main()
    assert m._is_full_stop(_trade(0, "Shutdown", -3.0)) is False


# ── _is_full_win (post-win cooldown gate) ────────────────────────────────────

def test_full_win_triggers_cooldown():
    """A full TP3 close (exit_reason='TP3', positive pnl) qualifies."""
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP3", 45.0)) is True


def test_tp1_partial_does_not_trigger_win_cooldown():
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP1", 30.0)) is False


def test_negative_pnl_tp3_does_not_trigger_win_cooldown():
    """Defensive: TP3 is a profit target, but guard against a hypothetical
    negative-pnl TP3 record (e.g. from a data anomaly) still not
    triggering a WIN cooldown -- belt and suspenders, mirrors _is_full_stop's
    own defensive pnl-sign check."""
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP3", -5.0)) is False


def test_full_stop_does_not_trigger_win_cooldown():
    m = _import_main()
    assert m._is_full_win(_trade(0, "Stop", -52.0)) is False


# ── Gateway connect timeout (regression: infinite hang on bad credentials) ────

@pytest.mark.asyncio
async def test_gateway_connect_timeout_raises_instead_of_hanging(tmp_path):
    """If gateway.connected never becomes True, main() must raise within the
    configured timeout instead of spinning forever (e.g. bad API credentials)."""
    sys.modules.pop("main", None)
    import main as m

    async def _hang():
        await asyncio.sleep(9999)

    mocks = _make_main_patches(tmp_path)
    mocks["gateway_mock"].connected = False   # never connects
    mocks["gateway_mock"].run = AsyncMock(side_effect=_hang)

    patches = [
        patch.object(m, "load_config", return_value=mocks["config_mock"]),
        patch.object(m, "MetricsLogger"),
        patch.object(m, "StructuredLogger"),
        patch.object(m, "DiagnosticsCollector"),
        patch.object(m, "ShadowTrader"),
        patch.object(m, "DashboardServer"),
        patch.object(m, "CoinbaseGateway", return_value=mocks["gateway_mock"]),
        patch.object(m, "MarketDataEngine", return_value=mocks["mde_mock"]),
        patch.object(m, "FeatureEngine", return_value=mocks["fe_mock"]),
        patch.object(m, "_GATEWAY_CONNECT_TIMEOUT_S", 0.05),
        patch("os.makedirs"),
    ]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(RuntimeError, match="did not connect"):
            await m.main()


# ── _save_balance (regression: re.sub silently no-ops when line is missing) ───

def test_save_balance_replaces_existing_line(tmp_path, monkeypatch):
    m = _import_main()
    env = tmp_path / ".env"
    env.write_text("CDP_KEY_NAME=x\nPAPER_BALANCE=1000.00\nMAX_LEVERAGE=3.0\n")
    monkeypatch.setattr(m.os.path, "abspath", lambda _f: str(tmp_path / "main.py"))
    m._save_balance(1234.56)
    content = env.read_text()
    assert "PAPER_BALANCE=1234.56" in content
    assert "MAX_LEVERAGE=3.0" in content   # other lines untouched
    assert content.count("PAPER_BALANCE=") == 1


def test_save_balance_appends_when_line_missing(tmp_path, monkeypatch):
    """Regression: re.sub() silently no-ops when PAPER_BALANCE isn't present —
    the balance must still be written, not dropped."""
    m = _import_main()
    env = tmp_path / ".env"
    env.write_text("CDP_KEY_NAME=x\nMAX_LEVERAGE=3.0\n")
    monkeypatch.setattr(m.os.path, "abspath", lambda _f: str(tmp_path / "main.py"))
    m._save_balance(500.25)
    content = env.read_text()
    assert "PAPER_BALANCE=500.25" in content
    assert "MAX_LEVERAGE=3.0" in content


# ── _trend_ema_progress (dashboard progress counter) ──────────────────────────

def _ema_trade(ts: float, direction: str, entry: float, trend_ema: float, pnl: float):
    from models import TradeStats
    return TradeStats(
        direction=direction, entry=entry, exit=entry, contracts=5,
        pnl=pnl, slippage_bps=0.0, duration_s=60.0,
        fsm_exit_state=0, ts=ts, exit_reason="Stop",
        trend_ema=trend_ema,
    )


def test_trend_ema_progress_excludes_legs_before_deploy():
    m = _import_main()
    old = _ema_trade(ts=m._TREND_EMA_DEPLOY_TS - 1000, direction="long",
                      entry=100.0, trend_ema=90.0, pnl=10.0)
    result = m._trend_ema_progress([old])
    assert result["new_trade_legs"] == 0


def test_trend_ema_progress_excludes_legs_with_zero_trend_ema():
    """trend_ema == 0.0 means the field predates the deploy (default), even if
    ts happens to be after the cutoff (e.g. a backfilled/replayed record)."""
    m = _import_main()
    t = _ema_trade(ts=m._TREND_EMA_DEPLOY_TS + 1000, direction="long",
                    entry=100.0, trend_ema=0.0, pnl=10.0)
    result = m._trend_ema_progress([t])
    assert result["new_trade_legs"] == 0


def test_trend_ema_progress_splits_aligned_vs_not():
    m = _import_main()
    after = m._TREND_EMA_DEPLOY_TS + 1000
    trades = [
        # long, entry above trend_ema -> aligned, win
        _ema_trade(ts=after, direction="long", entry=105.0, trend_ema=100.0, pnl=+20.0),
        # long, entry below trend_ema -> not aligned, loss
        _ema_trade(ts=after, direction="long", entry=95.0, trend_ema=100.0, pnl=-10.0),
        # short, entry below trend_ema -> aligned, loss
        _ema_trade(ts=after, direction="short", entry=95.0, trend_ema=100.0, pnl=-5.0),
    ]
    result = m._trend_ema_progress(trades)
    assert result["new_trade_legs"] == 3
    assert result["threshold"] == 15
    assert result["aligned"]["n"] == 2
    assert result["aligned"]["total_pnl"] == pytest.approx(15.0)
    assert result["not_aligned"]["n"] == 1
    assert result["not_aligned"]["win_rate"] == 0.0


def test_trend_ema_progress_empty_bucket_has_none_win_rate():
    m = _import_main()
    result = m._trend_ema_progress([])
    assert result["aligned"]["win_rate"] is None
    assert result["not_aligned"]["win_rate"] is None


# ── TrendScalpStrategy registration ───────────────────────────────────────────

def test_trend_scalp_strategy_instantiated_but_paused_in_router():
    """TrendScalpStrategy stays imported and instantiated (ready to resume) but
    is deliberately excluded from the router: paused 2026-07-17 because its
    ~1h time-exit + near-immediate re-entry cadence was monopolizing the bot's
    single open-position slot, preventing trend_continuation from trading."""
    src = _get_main_source()
    assert "from trend_scalp import TrendScalpStrategy" in src
    assert "TrendScalpStrategy()" in src
    assert "trend_scalp_strategy" in src
    # The router construction line must include the two active strategies only.
    router_line = [l for l in src.splitlines() if "StrategyRouter([" in l]
    assert len(router_line) == 1
    assert "compression_strategy" in router_line[0]
    assert "trend_strategy" in router_line[0]
    assert "trend_scalp_strategy" not in router_line[0]

from __future__ import annotations
import asyncio
import atexit
import contextlib
import hashlib
import logging
import os
import signal
import sys
import time

from config import load_config
from models import TradeStats
from contract_health import ContractHealthMonitor
from contract_manager import ContractManager
from dashboard import DashboardServer
from diagnostics import DiagnosticsCollector
from execution import ExecutionEngine
from exit_manager import (
    AdaptiveTrailConfig, BreakevenConfig, MomentumScalingConfig, ExitManager,
)
from feature_store import FeatureEngine
from gateway import CoinbaseGateway
from instrument import BIT_INSTRUMENT
from instrument_validator import InstrumentValidator
from market_data import MarketDataEngine
from basis_monitor import BasisMonitor
from execution_analytics import ExecutionAnalytics
from market_status import MarketStatusMonitor
from metrics import MetricsLogger
from structured_logger import StructuredLogger
from research_ledger import ResearchLedger
from daily_snapshot import DailySnapshot
from performance import PerformanceTracker
from portfolio import PortfolioMonitor
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy, TrendContinuationV2Config
from trend_scalp import TrendScalpStrategy
from strategy_router import StrategyRouter
from risk import RiskManager
from shadow_trader import ShadowTrader
from signal_engine import SignalEngine
from trade_manager import TradeManager, RUNNER
from manual_controller import ManualController
from checkpoint import CheckpointManager
from startup_manager import StartupManager, StartupResult
from process_lock import ProcessLock, AlreadyRunningError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


class TrailHealthMonitor:
    """Tracks whether the trail task is alive by recording its last successful tick."""

    STALE_SECS: float = 5.0

    def __init__(self) -> None:
        self._last_ts: float = 0.0

    def record_tick(self) -> None:
        self._last_ts = time.monotonic()

    def is_stale(self) -> bool:
        return self._last_ts > 0.0 and (time.monotonic() - self._last_ts) > self.STALE_SECS

    def seconds_since_update(self) -> float:
        return 0.0 if self._last_ts == 0.0 else time.monotonic() - self._last_ts


_FSM_LABELS = {0: "ENTERED", 1: "TP1_HIT", 2: "TRAILING", 3: "TP2_RESTING", 4: "RUNNER", 5: "TP3_RESTING"}


def _is_full_stop(trade) -> bool:
    """True only for a full initial-stop exit (the -1R case that warrants a cooldown).

    fsm_exit_state == ENTERED (0) alone is NOT sufficient: TP1 partial closes and
    time exits are also recorded with fsm_exit_state=ENTERED. Require the exit_reason
    to be the initial stop AND a negative PnL (a breakeven stop also exits in ENTERED
    state with exit_reason='Stop' but at ~0R — the market did not fully invalidate).
    """
    return (
        getattr(trade, "fsm_exit_state", -1) == 0
        and getattr(trade, "exit_reason", "") == "Stop"
        and getattr(trade, "pnl", 0.0) < 0.0
    )


def _is_full_win(trade) -> bool:
    """True only for a full TP3 close (the fixed 2:1 R:R structure shared by
    trend_continuation and compression_breakout) -- triggers the post-win
    cooldown. No strategy_id check needed: only those two strategies'
    positions ever produce a "TP3" exit_reason, the same way _is_full_stop
    needs no strategy check today.
    """
    return (
        getattr(trade, "exit_reason", "") == "TP3"
        and getattr(trade, "pnl", 0.0) > 0.0
    )


def _build_position_data(pos: "Position", mark: float, instrument: object) -> dict:
    """Build the dashboard position dict, FSM-state-aware.

    In RUNNER state TP1 and TP2 are already filled — showing their original entry-time
    prices would be misleading, so they are replaced with the string 'FILLED'.
    trail_distance is the primary operational metric in RUNNER: it shows how far price
    can fall (long) or rise (short) before the trailing stop is triggered.
    """
    mult           = 1 if pos.direction == "long" else -1
    upnl           = (mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
    trail_distance = mark - pos.stop if pos.direction == "long" else pos.stop - mark

    manual_close = getattr(pos, 'manual_partial_close', False)
    if pos.fsm_state == RUNNER:
        tp1_label = "CANCELLED" if manual_close else "FILLED"
        tp2_label = "CANCELLED" if manual_close else "FILLED"
    else:
        tp1_label = round(pos.tp1, 2)
        tp2_label = round(pos.tp2, 2)

    return {
        "direction":      pos.direction,
        "contracts":      pos.contracts,
        "entry":          round(pos.entry_price, 2),
        "mark":           round(mark, 2),
        "upnl":           round(upnl, 4),
        "stop":           round(pos.stop, 2),
        "tp1":            tp1_label,
        "tp2":            tp2_label,
        "trail_distance": round(trail_distance, 2),
        "fsm":            _FSM_LABELS.get(pos.fsm_state, str(pos.fsm_state)),
        "runner":         pos.runner_contracts,
        "be_active":      pos.breakeven_activated,
        "momentum_score": round(pos.momentum_score_at_entry, 1),
        "realized_pnl":   round(pos.cumulative_realized_pnl, 4),
    }


def _trend_ema_progress(trades: list) -> dict:
    """Live progress counter for the trend_ema hypothesis (see _TREND_EMA_DEPLOY_TS).

    Per-LEG, not per-position — a lightweight running indicator for the
    dashboard, not the rigorous grouped analysis used for the real backtest
    report. Legs with trend_ema == 0.0 predate the field and are excluded
    rather than miscounted as "not aligned".
    """
    new = [t for t in trades if t.ts > _TREND_EMA_DEPLOY_TS and t.trend_ema != 0.0]
    aligned: list = []
    not_aligned: list = []
    for t in new:
        is_aligned = (t.entry > t.trend_ema) if t.direction == "long" else (t.entry < t.trend_ema)
        (aligned if is_aligned else not_aligned).append(t)

    def _bucket(legs: list) -> dict:
        if not legs:
            return {"n": 0, "win_rate": None, "total_pnl": 0.0}
        wins = sum(1 for t in legs if t.pnl > 0)
        return {
            "n":         len(legs),
            "win_rate":  round(wins / len(legs) * 100, 1),
            "total_pnl": round(sum(t.pnl for t in legs), 2),
        }

    return {
        "new_trade_legs": len(new),
        "threshold":       15,
        "aligned":         _bucket(aligned),
        "not_aligned":     _bucket(not_aligned),
    }


CHANNELS = [
    "heartbeats",
    "level2",
    "market_trades",
    "ticker",
    "candles",
    "user",
]

STRATEGY_VERSION = "1.0"
_GATEWAY_CONNECT_TIMEOUT_S = 30.0

# trend_ema logging went live 2026-07-17 07:26:56 local — trades before this
# have trend_ema=0.0 (field didn't exist yet), so they're excluded from the
# trend-alignment progress counter rather than miscounted as "unaligned".
_TREND_EMA_DEPLOY_TS = 1784287616.0


def _config_hash(config) -> str:
    raw = f"{config.MAX_LEVERAGE}|{config.DAILY_DRAWDOWN_LIMIT}|{config.MAX_CONSECUTIVE_LOSSES}"
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


async def main() -> None:
    config = load_config()
    os.makedirs(config.LOG_DIR, exist_ok=True)

    # ── Single-instance lock ─────────────────────────────────────────────────
    # Must happen before any exchange/WebSocket connection, dashboard bind, or
    # background task -- a second live instance racing this one on the same
    # account was the root cause of a heartbeat-timeout circuit-breaker trip
    # (2026-07-18): two concurrent WebSocket clients under one Coinbase
    # account went silently stale rather than erroring, so the existing
    # reconnect-on-exception path never triggered.
    lock = ProcessLock(os.path.join(config.LOG_DIR, "main.lock"))
    try:
        lock.acquire()
    except AlreadyRunningError as exc:
        # sys.exit(1) here would raise SystemExit, which the top-level
        # `except (KeyboardInterrupt, SystemExit): pass` handler below would
        # silently swallow, turning this into exit code 0. Re-raise
        # AlreadyRunningError instead so __main__ can catch it specifically
        # and exit(1) from outside that handler.
        logger.critical(str(exc))
        raise
    atexit.register(lock.release)

    # ── Queues ────────────────────────────────────────────────────────────────
    metrics_queue: asyncio.Queue = asyncio.Queue()
    market_queue: asyncio.Queue = asyncio.Queue()
    trades_fill_queue: asyncio.Queue = asyncio.Queue()
    feature_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    research_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=5)
    sized_queue: asyncio.Queue = asyncio.Queue(maxsize=5)
    diag_queue: asyncio.Queue = asyncio.Queue(maxsize=500)
    shadow_queue: asyncio.Queue = asyncio.Queue(maxsize=50)

    # ── Components ────────────────────────────────────────────────────────────
    metrics_logger = MetricsLogger(config.LOG_DIR, config.LOG_RETAIN_DAYS)
    structured_log = StructuredLogger(config.LOG_DIR)
    diagnostics = DiagnosticsCollector(config.LOG_DIR)
    instrument = BIT_INSTRUMENT
    shadow_trader = ShadowTrader(diagnostics, instrument)
    dashboard = DashboardServer(port=config.DASHBOARD_PORT, host=config.DASHBOARD_HOST)
    dashboard.start()
    gateway = CoinbaseGateway(config, metrics_queue)
    market_data = MarketDataEngine()
    feature_engine = FeatureEngine()
    signal_engine = SignalEngine(config, has_funding=instrument.has_funding)
    compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
    trend_strategy       = TrendContinuationStrategy(
        instrument=instrument,
        v2_config=TrendContinuationV2Config(
            ofi_persistence_enabled=config.TC_V2_OFI_PERSISTENCE_ENABLED,
            compression_transition_enabled=config.TC_V2_COMPRESSION_TRANSITION_ENABLED,
            fee_gate_enabled=config.TC_V2_FEE_GATE_ENABLED,
        ),
    )
    trend_scalp_strategy = TrendScalpStrategy()  # noqa: F841 -- paused, see strategy_router line below
    # trend_scalp paused 2026-07-17: its ~1h time-exit + 5-min re-entry cadence was
    # monopolizing the bot's single open-position slot, preventing trend_continuation
    # (the strategy this session's fixed 2:1 R:R work targets) from ever trading.
    # Re-add trend_scalp_strategy to this list to resume its forward test.
    strategy_router      = StrategyRouter([compression_strategy, trend_strategy])
    risk_manager = RiskManager(config, instrument)
    performance_tracker = PerformanceTracker(log_dir=config.LOG_DIR)
    portfolio_monitor = PortfolioMonitor(config)
    portfolio_monitor.set_performance_tracker(performance_tracker)

    market_data.set_equity_source(lambda: portfolio_monitor.equity)

    execution_engine = ExecutionEngine(config, metrics_queue, instrument)
    execution_analytics = ExecutionAnalytics()
    execution_engine.set_execution_analytics(execution_analytics)
    portfolio_monitor.set_execution_engine(execution_engine)

    trade_manager = TradeManager(config, execution_engine, metrics_queue, instrument)
    trade_manager.set_performance_tracker(portfolio_monitor)
    execution_engine.set_trade_manager(trade_manager)

    manual_controller = ManualController(
        trade_manager, execution_engine, metrics_queue,
        config.LOG_DIR, instrument,
        portfolio_monitor=portfolio_monitor,
        performance_tracker=performance_tracker,
    )
    # Wire manual controls now that all components exist and the event loop is running.
    # The dashboard HTTP handler forwards whatever mark_price the client POSTs — ignore
    # it and use the server's own last-known mark so a manipulated or stale request body
    # cannot force a close at an arbitrary (attacker- or bug-chosen) fill price.
    dashboard.set_manual_callbacks(
        loop=asyncio.get_running_loop(),
        close50_fn=lambda _client_mark: manual_controller.close_50_pct(market_data.snapshot.mark_price),
        close100_fn=lambda _client_mark: manual_controller.close_100_pct(market_data.snapshot.mark_price),
    )

    # ── Exit Manager (Upgrades 1-3) ───────────────────────────────────────────
    exit_manager = ExitManager(
        trail_cfg=AdaptiveTrailConfig(
            enabled=True,
            low_pct_threshold=30.0, high_pct_threshold=70.0,
        ),
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.30,   # lowered from 0.5 — catches MFE 0.30-0.50R reversal to full stop
            tick_size=instrument.tick_size,       # BIT: $5.00 (was $0.50 for PERP)
            fee_pct=instrument.fee_taker_pct,     # 0.02%
        ),
        scale_cfg=MomentumScalingConfig(
            enabled=True,
        ),
    )
    trade_manager.set_exit_manager(exit_manager)
    trade_manager.set_structured_logger(structured_log)
    trade_manager.set_research_ledger(ResearchLedger(os.path.join(config.LOG_DIR, "research_ledger.jsonl")))
    daily_snap = DailySnapshot(os.path.join(config.LOG_DIR, "daily_snapshots.jsonl"))
    # Trades are recorded to the daily snapshot as they close via portfolio_monitor
    # (NOT replayed from performance_tracker history at shutdown — that history
    # includes every trade ever loaded from trades.jsonl, not just today's).
    portfolio_monitor.set_daily_snapshot(daily_snap)
    # Persist balance after every close (not only clean shutdown) so a crash
    # loses at most the currently-open position's unrealized P&L.
    portfolio_monitor.set_balance_persister(_save_balance)

    # ── Startup: fetch contract specs ─────────────────────────────────────────
    gw_task = asyncio.create_task(gateway.run())
    _connect_deadline = time.monotonic() + _GATEWAY_CONNECT_TIMEOUT_S
    while not gateway.connected:
        if time.monotonic() > _connect_deadline:
            gw_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await gw_task
            raise RuntimeError(
                f"Gateway did not connect within {_GATEWAY_CONNECT_TIMEOUT_S:.0f}s — "
                "check CDP_KEY_NAME/CDP_PRIVATE_KEY and network connectivity"
            )
        await asyncio.sleep(0.1)

    # ── Startup: validate instrument ─────────────────────────────────────────
    validator = InstrumentValidator(instrument, gateway)
    val_result = await validator.validate()
    for line in val_result.report.splitlines():
        logger.info(line)
    if not val_result.passed:
        logger.error("INSTRUMENT VALIDATION FAILED — refusing to start trading")
        portfolio_monitor.halt = True   # block all entries

    # BIT_INSTRUMENT: contract specs are static — no REST call needed for spec
    logger.info(
        "Instrument: %s contract_size=%.3f tick_size=%.2f has_funding=%s has_expiry=%s",
        instrument.symbol_base, instrument.contract_size,
        instrument.tick_size, instrument.has_funding, instrument.has_expiry,
    )

    # Active contract resolved by ContractManager from the Coinbase API
    contract_manager = ContractManager(instrument)
    try:
        active_symbol = await contract_manager.refresh_active_contract(gateway)
        gateway.active_product_id = active_symbol
        trade_manager._active_contract = active_symbol
        logger.info(
            "Active contract: %s  expiry=%s  days_to_expiry=%d",
            active_symbol,
            contract_manager.expiry_date.strftime("%Y-%m-%d") if contract_manager.expiry_date else "?",
            contract_manager.days_to_expiry,
        )
    except Exception as exc:
        fallback = val_result.active_symbol or instrument.symbol_base
        logger.warning("ContractManager refresh failed (%s) — using %s as fallback", exc, fallback)
        gateway.active_product_id = fallback
        trade_manager._active_contract = fallback

    # ── Monitors (created before warmup; used by closures below) ─────────────
    health_monitor = ContractHealthMonitor(contract_manager, metrics_queue)
    market_status_monitor = MarketStatusMonitor(gateway, contract_manager, metrics_queue)
    basis_monitor = BasisMonitor(
        gateway, metrics_queue,
        futures_price_fn=lambda: market_data.snapshot.mark_price,
    )

    # ── Signal handlers ───────────────────────────────────────────────────────
    def _handle_shutdown(sig_num, frame):  # type: ignore[type-arg]
        logger.info("Received signal %s — requesting shutdown", sig_num)
        portfolio_monitor.request_shutdown()

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    _last_features: list[object] = [None]   # latest FeatureSnapshot for adaptive trail
    _trail_health  = TrailHealthMonitor()

    # ── Core pipeline closures (defined before warmup for task creation) ──────

    async def demux_task() -> None:
        while True:
            msg = await gateway.raw_queue.get()
            try:
                channel = msg.get("channel", "")
                await market_queue.put(msg)
                if channel == "market_trades":
                    await trades_fill_queue.put(msg)
            except Exception:
                logger.critical("[DEMUX-TASK] exception — continuing", exc_info=True)
            finally:
                gateway.raw_queue.task_done()

    async def market_data_task() -> None:
        await market_data.run(market_queue, feature_queue, gateway)

    async def feature_task() -> None:
        while True:
            snapshot = await feature_queue.get()
            try:
                features = feature_engine.compute(snapshot)
                if features is not None:
                    _last_features[0] = features          # cache for adaptive trail
                    await research_queue.put(features)
            except Exception:
                logger.critical("[FEATURE-TASK] exception — continuing", exc_info=True)
            finally:
                feature_queue.task_done()

    async def router_task() -> None:
        while True:
            features = await research_queue.get()
            try:
                router_result = strategy_router.evaluate_all(features)
                await signal_queue.put(router_result)
            except Exception:
                logger.critical("[ROUTER-TASK] exception — continuing", exc_info=True)
            finally:
                research_queue.task_done()

    _last_closed_count = 0

    async def signal_task() -> None:
        nonlocal _last_closed_count
        while True:
            result = await signal_queue.get()
            signal_queue.task_done()
            try:
                # Detect trade close → reset pending flag; start post-stop cooldown on full stops
                closed_count = len(portfolio_monitor.closed_trades)
                if closed_count > _last_closed_count:
                    signal_engine.record_trade()
                    latest = portfolio_monitor.closed_trades[-1]
                    if _is_full_stop(latest):
                        signal_engine.record_stop_loss()
                    if _is_full_win(latest):
                        signal_engine.record_full_win()
                    _last_closed_count = closed_count

                if portfolio_monitor.halt:
                    continue

                sig = signal_engine.evaluate(
                    result,
                    open_position=trade_manager.open_position,
                    snapshot=market_data.snapshot,
                    diag_queue=diag_queue,
                )
                if sig is not None:
                    if contract_manager.is_near_expiry or not market_status_monitor.trading_available:
                        reason = "near_expiry" if contract_manager.is_near_expiry else "market_halted"
                        logger.info("Signal blocked: %s (%s)", contract_manager.active_symbol, reason)
                        await metrics_queue.put({"event": f"signal_blocked_{reason}", "ts": time.time()})
                        structured_log.log(
                            "signal_blocked",
                            contract=contract_manager.active_symbol,
                            reason="near_expiry" if contract_manager.is_near_expiry else "market_halted",
                            days_to_expiry=contract_manager.days_to_expiry,
                        )
                    else:
                        daily_snap.record_signal_generated(
                            score=sig.score,
                            ofi=sig.features.weighted_ofi,
                            bandwidth_pct=sig.features.bandwidth_percentile,
                        )
                        sized = risk_manager.size(
                            sig,
                            mark_price=market_data.snapshot.mark_price,
                            margin_available=portfolio_monitor.equity,
                            supervisor=portfolio_monitor,
                        )
                        if sized is not None:
                            signal_engine.mark_accepted()   # block duplicates until exec confirms
                            daily_snap.record_signal_taken()
                            await sized_queue.put(sized)
                            structured_log.log_signal_generated(
                                contract=contract_manager.active_symbol,
                                direction=sig.direction,
                                score=sig.score,
                                regime=sig.regime.label,
                                equity=portfolio_monitor.equity,
                                contracts=sized.contracts,
                                entry_price=sized.entry_price,
                            )
                            # Shadow trade runs in parallel without placing real orders
                            try:
                                shadow_queue.put_nowait(sized)
                            except asyncio.QueueFull:
                                pass
                            await metrics_queue.put({
                                "event": "signal_generated", "ts": time.time(),
                                "direction": sig.direction, "score": sig.score,
                                "regime": sig.regime.label,
                                "contracts": sized.contracts,
                            })
                        else:
                            await metrics_queue.put({"event": "signal_rejected_by_risk", "ts": time.time()})
                else:
                    await metrics_queue.put({"event": "signal_rejected", "ts": time.time()})
            except Exception:
                logger.critical("[SIGNAL-TASK] exception — continuing", exc_info=True)

    async def exec_task() -> None:
        await execution_engine.run(sized_queue, trades_fill_queue)

    async def trail_task() -> None:
        _iter = 0
        while True:
            await asyncio.sleep(1.0)
            _iter += 1
            snap     = market_data.snapshot
            pos_snap = trade_manager.open_position
            logger.info(
                "[TRAIL-TASK] tick=%d mark=%.0f pos=%s",
                _iter,
                snap.mark_price,
                f"fsm={pos_snap.fsm_state} stop={pos_snap.stop:.0f}" if pos_snap else "none",
            )
            try:
                if snap.mark_price > 0.0:
                    # _last_features is [None] at init; None features uses ATR fallback
                    feats = _last_features[0]
                    await trade_manager.update_trail(snap.mark_price, feats)
                    _trail_health.record_tick()
                    if feats is not None:
                        daily_snap.record_market(feats)
            except Exception:
                logger.critical("[TRAIL-TASK] UNHANDLED EXCEPTION — tick=%d continuing", _iter, exc_info=True)

    async def trail_health_task() -> None:
        while True:
            try:
                await asyncio.sleep(15.0)
                if not _trail_health.is_stale():
                    continue
                pos  = trade_manager.open_position
                mark = market_data.snapshot.mark_price
                logger.critical(
                    "TRAIL TASK STALLED — no update for %.0fs | fsm=%s stop=%s mark=%.0f",
                    _trail_health.seconds_since_update(),
                    pos.fsm_state if pos else "no_pos",
                    f"{pos.stop:.0f}" if pos else "n/a",
                    mark,
                )
            except Exception:
                logger.critical("[TRAIL-HEALTH] exception — continuing", exc_info=True)

    # ── Start core pipeline tasks so warmup candles are processed ─────────────
    core_tasks = [
        asyncio.create_task(demux_task()),
        asyncio.create_task(market_data_task()),
        asyncio.create_task(feature_task()),
        asyncio.create_task(router_task()),
        asyncio.create_task(signal_task()),
        asyncio.create_task(exec_task()),
        asyncio.create_task(trail_task()),
    ]

    # ── Startup warmup ────────────────────────────────────────────────────────
    _checkpoint_path = os.path.join(config.LOG_DIR, "startup_checkpoint.json")
    startup_mgr = StartupManager(
        gateway=gateway,
        market_data=market_data,
        feature_engine=feature_engine,
        active_contract=gateway.active_product_id,
        strategy_version=STRATEGY_VERSION,
        config_hash=_config_hash(config),
        checkpoint_path=_checkpoint_path,
    )
    _startup_result = await startup_mgr.run()
    logger.info(
        "Startup complete: source=%s bars=%d init_time=%.2fs",
        _startup_result.source, _startup_result.bars_loaded, _startup_result.init_time_s,
    )
    dashboard.set_startup_result(_startup_result)

    # ── Subscribe to live feed (AFTER warmup) ─────────────────────────────────
    await gateway.subscribe(CHANNELS)

    # ── Remaining tasks ───────────────────────────────────────────────────────

    async def rollover_task() -> None:
        """Check hourly whether the active contract needs rolling."""
        while True:
            await asyncio.sleep(3600.0)  # check every hour
            try:
                if contract_manager.is_near_expiry:
                    logger.warning(
                        "CONTRACT NEAR EXPIRY: %s  days_to_expiry=%d  new entries blocked",
                        contract_manager.active_symbol,
                        contract_manager.days_to_expiry,
                    )
                if contract_manager.needs_rollover:
                    logger.warning(
                        "CONTRACT ROLLOVER: %s has expired — rolling to next contract",
                        contract_manager.active_symbol,
                    )
                    old_contract_symbol = contract_manager.active_symbol
                    await contract_manager.handle_rollover(
                        gateway, execution_engine, market_data.snapshot,
                        trade_manager=trade_manager,
                    )
                    # Sync trade_manager after forced close (handle_rollover clears
                    # execution_engine.open_position; trade_manager must match or
                    # signal_task will see a ghost open position indefinitely).
                    if execution_engine.open_position is None:
                        trade_manager.open_position = None
                    structured_log.log_rollover(
                        old_contract=old_contract_symbol,
                        new_contract=gateway.active_product_id,
                    )
                    trade_manager._active_contract = gateway.active_product_id
                    # handle_rollover already re-subscribed; no second subscribe needed
            except Exception:
                logger.critical("[ROLLOVER-TASK] exception — continuing", exc_info=True)

    async def health_task() -> None:
        await health_monitor.run()

    async def market_status_task() -> None:
        await market_status_monitor.run()

    async def basis_task() -> None:
        await basis_monitor.run()

    async def perf_task() -> None:
        while True:
            await asyncio.sleep(300.0)
            try:
                await metrics_queue.put({
                    "event": "performance_snapshot",
                    "ts": time.time(),
                    **performance_tracker.summary(),
                })
                structured_log.log_heartbeat(
                    contract=contract_manager.active_symbol,
                    equity=portfolio_monitor.equity,
                    mark_price=market_data.snapshot.mark_price,
                    days_to_expiry=contract_manager.days_to_expiry,
                    is_near_expiry=contract_manager.is_near_expiry,
                )
            except Exception:
                logger.critical("[PERF-TASK] exception — continuing", exc_info=True)

    async def metrics_task() -> None:
        await metrics_logger.run(metrics_queue)

    async def diag_drain_task() -> None:
        while True:
            record = await diag_queue.get()
            try:
                diagnostics.record_eval(record)
            except Exception:
                logger.critical("[DIAG-TASK] exception — continuing", exc_info=True)
            finally:
                diag_queue.task_done()

    async def shadow_task() -> None:
        await shadow_trader.run(shadow_queue, lambda: market_data.snapshot.mark_price)

    async def dashboard_task() -> None:
        while True:
            await asyncio.sleep(5.0)
            try:
                stats = diagnostics.get_stats()

                # Live paper trading state
                pos  = execution_engine.open_position
                mark = market_data.snapshot.mark_price
                paper: dict = {
                    "balance":            round(portfolio_monitor.equity, 2),
                    "daily_pnl":          round(portfolio_monitor._daily_pnl, 2),
                    "daily_drawdown_pct": round(portfolio_monitor.daily_drawdown * 100, 2),
                    "consecutive_losses": portfolio_monitor._consecutive_losses,
                    "halt":               portfolio_monitor.halt,
                    "mark_price":         round(mark, 2),
                    "position":           None,
                }
                if pos is not None and mark > 0:
                    # BIT is a regulated futures contract — no perpetual-specific
                    # liquidation price API. Unrealized PnL is computed locally.
                    paper["position"] = _build_position_data(pos, mark, instrument)
                stats["paper"]               = paper
                stats["perf"]                = performance_tracker.summary()
                stats["per_strategy"]        = performance_tracker.per_strategy_summaries()
                stats["exit_metrics"]        = exit_manager.metrics.summary()
                stats["execution_analytics"] = execution_analytics.summary()
                stats["instrument"] = {
                    "symbol":           contract_manager.active_symbol,
                    "exchange":         instrument.exchange,
                    "contract_size":    instrument.contract_size,
                    "tick_size":        instrument.tick_size,
                    "tick_value":       instrument.tick_value,
                    "settlement":       instrument.settlement,
                    "has_funding":      instrument.has_funding,
                    "expiry":           contract_manager.expiry_date.strftime("%Y-%m-%d") if contract_manager.expiry_date else None,
                    "days_to_expiry":   contract_manager.days_to_expiry,
                    "is_near_expiry":   contract_manager.is_near_expiry,
                    "needs_rollover":   contract_manager.needs_rollover,
                }
                stats["basis"] = {
                    "basis":     round(basis_monitor.last_basis, 2) if basis_monitor.last_basis is not None else None,
                    "basis_pct": round(basis_monitor.last_basis_pct, 4) if basis_monitor.last_basis_pct is not None else None,
                }
                stats["trend_ema_progress"] = _trend_ema_progress(performance_tracker.trades)
                stats["trades"] = [
                    {
                        "ts":                t.ts,
                        "direction":         t.direction,
                        "entry":             t.entry,
                        "exit":              t.exit,
                        "exit_reason":       t.exit_reason,
                        "pnl":               round(t.pnl, 4),
                        "r_multiple":        t.r_multiple,
                        "duration_min":      round(t.duration_s / 60, 1),
                        "entry_score":       round(t.entry_score, 1),
                        "regime":            t.regime,
                        "bandwidth_pct":     round(t.bandwidth_pct, 1),
                        "volume_pct":        round(t.volume_pct, 1),
                        "ofi":               round(t.ofi, 4),
                        "contracts":         t.contracts,
                        "strategy_id":       t.strategy_id,
                        "mfe_r":             t.mfe_r,
                        "distance_to_tp1":   t.distance_to_tp1,
                        "be_trigger_ofi":    t.be_trigger_ofi,
                        "trend_ema":         round(t.trend_ema, 2),
                    }
                    for t in performance_tracker.trades[-50:]
                ][::-1]   # newest first
                stats["startup"] = {
                    "source":             _startup_result.source,
                    "bars_loaded":        _startup_result.bars_loaded,
                    "init_time_s":        round(_startup_result.init_time_s, 2),
                    "checkpoint_age_s":   round(_startup_result.checkpoint_age_s, 1)
                                          if _startup_result.checkpoint_age_s is not None else None,
                    "warmup_bars_now":    len(market_data.snapshot.candles_3m),
                }
                dashboard.update_stats(stats)
            except Exception:
                logger.critical("[DASHBOARD-TASK] exception — continuing", exc_info=True)

    # ── Launch ────────────────────────────────────────────────────────────────
    tasks = core_tasks + [
        asyncio.create_task(rollover_task()),
        asyncio.create_task(trail_health_task()),
        asyncio.create_task(health_task()),
        asyncio.create_task(market_status_task()),
        asyncio.create_task(basis_task()),
        asyncio.create_task(perf_task()),
        asyncio.create_task(portfolio_monitor.run(
            lambda: market_data.snapshot, gateway, execution_engine, metrics_queue,
        )),
        asyncio.create_task(metrics_task()),
        asyncio.create_task(diag_drain_task()),
        asyncio.create_task(shadow_task()),
        asyncio.create_task(dashboard_task()),
    ]

    try:
        await asyncio.gather(*tasks, gw_task)
    except (SystemExit, Exception) as exc:
        logger.info("Pipeline terminated: %s", exc)
    finally:
        for t in [*tasks, gw_task]:
            t.cancel()
        await asyncio.gather(*tasks, gw_task, return_exceptions=True)

        # ── Write checkpoint for fast restart ────────────────────────────────
        try:
            CheckpointManager(_checkpoint_path).write(
                market_data,
                feature_engine,
                gateway.active_product_id,
                STRATEGY_VERSION,
                _config_hash(config),
            )
            logger.info("Checkpoint written to %s", _checkpoint_path)
        except Exception as exc:
            logger.warning("Checkpoint write failed at shutdown: %s", exc)

        # ── Auto-close open position at shutdown ──────────────────────────────
        pos = execution_engine.open_position
        mark = market_data.snapshot.mark_price if market_data.snapshot else 0.0
        if pos is not None and mark > 0:
            mult = 1 if pos.direction == "long" else -1
            shutdown_fees = ((pos.entry_price + mark) * pos.contracts
                             * instrument.contract_size * instrument.fee_taker_pct)
            pnl = ((mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
                   - shutdown_fees)
            new_balance = portfolio_monitor._paper_balance + pnl
            logger.info(
                "SHUTDOWN CLOSE: %s %d contracts | entry=%.2f exit=%.2f | P&L=%.2f | balance %.2f → %.2f",
                pos.direction.upper(), pos.contracts,
                pos.entry_price, mark, pnl,
                portfolio_monitor._paper_balance, new_balance,
            )
            portfolio_monitor._paper_balance = new_balance

            # Record shutdown close to trades.jsonl so the trade appears in analytics.
            try:
                stop_dist = (abs(pos.entry_price - pos.entry_signal.initial_stop)
                             if pos.entry_signal is not None else 0.0)
                initial_ct = pos.initial_contracts or pos.contracts
                actual_risk = stop_dist * initial_ct * instrument.contract_size if stop_dist > 0 else pos.risk_dollars
                r_multiple = round(pnl / actual_risk, 2) if actual_risk > 0 else 0.0
                entry_score = regime_label = strategy_id = risk_dollars_val = 0.0
                regime_str = strategy_str = ""
                if pos.entry_signal is not None:
                    sig = pos.entry_signal.signal
                    entry_score = sig.score
                    regime_str = sig.regime.label
                    strategy_str = sig.strategy_id
                    risk_dollars_val = pos.entry_signal.risk_dollars
                shutdown_stats = TradeStats(
                    direction=pos.direction,
                    entry=pos.entry_price,
                    exit=mark,
                    contracts=pos.contracts,
                    pnl=round(pnl, 4),
                    slippage_bps=0.0,
                    duration_s=time.monotonic() - pos.opened_at,
                    fsm_exit_state=pos.fsm_state,
                    ts=time.time(),
                    entry_score=entry_score,
                    regime=regime_str,
                    risk_dollars=risk_dollars_val,
                    r_multiple=r_multiple,
                    exit_reason="Shutdown",
                    strategy_id=strategy_str,
                    fees=round(shutdown_fees, 4),
                    position_id=getattr(pos, "position_id", 0),
                )
                performance_tracker.record_trade(shutdown_stats)
                daily_snap.record_trade(
                    strategy_id=shutdown_stats.strategy_id,
                    direction=shutdown_stats.direction,
                    pnl=shutdown_stats.pnl,
                    r_multiple=shutdown_stats.r_multiple,
                )
                logger.info("SHUTDOWN CLOSE recorded to trades.jsonl r=%.2f", r_multiple)
            except Exception as exc:
                logger.warning("SHUTDOWN CLOSE: failed to record trade stats: %s", exc)

        # ── Flush daily snapshot (session trades were recorded at close time) ─
        try:
            daily_snap.flush()
        except Exception as exc:
            logger.warning("Daily snapshot flush failed: %s", exc)

        # ── Persist final balance to .env ─────────────────────────────────────
        _save_balance(portfolio_monitor._paper_balance)


def _save_balance(balance: float) -> None:
    """Rewrite PAPER_BALANCE in .env so the next run starts from where this one ended.

    Called after every trade close (not only clean shutdown) so a crash loses at
    most the currently-open position's unrealized P&L, not the whole session.
    """
    import re
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path) as fh:
            content = fh.read()
        new_content, n_subs = re.subn(
            r"^PAPER_BALANCE=.*$",
            f"PAPER_BALANCE={balance:.2f}",
            content,
            flags=re.MULTILINE,
        )
        if n_subs == 0:
            # Line missing entirely — re.sub would silently no-op and the balance
            # would never persist. Append it instead.
            if new_content and not new_content.endswith("\n"):
                new_content += "\n"
            new_content += f"PAPER_BALANCE={balance:.2f}\n"
        with open(env_path, "w") as fh:
            fh.write(new_content)
        logger.info("Saved PAPER_BALANCE=%.2f to .env", balance)
    except Exception as exc:
        logger.warning("Could not save balance to .env: %s", exc)


def _suppress_ws_cleanup(args: sys.UnraisableHookArgs) -> None:
    if args.exc_type is RuntimeError and "no running event loop" in str(args.exc_value):
        return
    sys.__unraisablehook__(args)


if __name__ == "__main__":
    sys.unraisablehook = _suppress_ws_cleanup
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)
    try:
        asyncio.run(main())
    except AlreadyRunningError:
        sys.exit(1)
    except (KeyboardInterrupt, SystemExit):
        pass

from __future__ import annotations
import asyncio
import hashlib
import logging
import os
import signal
import sys
import time

from config import load_config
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
from performance import PerformanceTracker
from portfolio import PortfolioMonitor
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy
from strategy_router import StrategyRouter
from risk import RiskManager
from shadow_trader import ShadowTrader
from signal_engine import SignalEngine
from trade_manager import TradeManager
from checkpoint import CheckpointManager
from startup_manager import StartupManager, StartupResult

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

CHANNELS = [
    "heartbeats",
    "level2",
    "market_trades",
    "ticker",
    "candles",
    "user",
]

STRATEGY_VERSION = "1.0"


def _config_hash(config) -> str:
    raw = f"{config.MAX_LEVERAGE}|{config.DAILY_DRAWDOWN_LIMIT}|{config.MAX_CONSECUTIVE_LOSSES}"
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


async def main() -> None:
    config = load_config()
    os.makedirs(config.LOG_DIR, exist_ok=True)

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
    dashboard = DashboardServer(port=8080)
    dashboard.start()
    gateway = CoinbaseGateway(config, metrics_queue)
    market_data = MarketDataEngine()
    feature_engine = FeatureEngine()
    signal_engine = SignalEngine(config, has_funding=instrument.has_funding)
    compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
    trend_strategy       = TrendContinuationStrategy()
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

    # ── Exit Manager (Upgrades 1-3) ───────────────────────────────────────────
    exit_manager = ExitManager(
        trail_cfg=AdaptiveTrailConfig(
            enabled=True,
            low_pct_threshold=30.0, high_pct_threshold=70.0,
        ),
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            tick_size=instrument.tick_size,       # BIT: $5.00 (was $0.50 for PERP)
            fee_pct=instrument.fee_taker_pct,     # 0.02%
        ),
        scale_cfg=MomentumScalingConfig(
            enabled=True,
        ),
    )
    trade_manager.set_exit_manager(exit_manager)
    trade_manager.set_structured_logger(structured_log)

    # ── Startup: fetch contract specs ─────────────────────────────────────────
    gw_task = asyncio.create_task(gateway.run())
    while not gateway.connected:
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

    # ── Core pipeline closures (defined before warmup for task creation) ──────

    async def demux_task() -> None:
        while True:
            msg = await gateway.raw_queue.get()
            channel = msg.get("channel", "")
            await market_queue.put(msg)
            if channel == "market_trades":
                await trades_fill_queue.put(msg)
            gateway.raw_queue.task_done()

    async def market_data_task() -> None:
        await market_data.run(market_queue, feature_queue, gateway)

    async def feature_task() -> None:
        while True:
            snapshot = await feature_queue.get()
            features = feature_engine.compute(snapshot)
            feature_queue.task_done()
            if features is not None:
                _last_features[0] = features          # cache for adaptive trail
                await research_queue.put(features)

    async def router_task() -> None:
        while True:
            features = await research_queue.get()
            router_result = strategy_router.evaluate_all(features)
            research_queue.task_done()
            await signal_queue.put(router_result)

    _last_closed_count = 0

    async def signal_task() -> None:
        nonlocal _last_closed_count
        while True:
            result = await signal_queue.get()
            signal_queue.task_done()

            # Detect trade close → reset signal_engine cooldown
            closed_count = len(portfolio_monitor.closed_trades)
            if closed_count > _last_closed_count:
                signal_engine.record_trade()
                _last_closed_count = closed_count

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
                    sized = risk_manager.size(
                        sig,
                        mark_price=market_data.snapshot.mark_price,
                        margin_available=portfolio_monitor.equity,
                        supervisor=portfolio_monitor,
                    )
                    if sized is not None:
                        signal_engine.mark_accepted()   # block duplicates until exec confirms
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

    async def exec_task() -> None:
        await execution_engine.run(sized_queue, trades_fill_queue)

    async def trail_task() -> None:
        while True:
            await asyncio.sleep(10.0)
            snap = market_data.snapshot
            if snap.mark_price > 0.0:
                await trade_manager.update_trail(snap.mark_price, _last_features[0])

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

    async def health_task() -> None:
        await health_monitor.run()

    async def market_status_task() -> None:
        await market_status_monitor.run()

    async def basis_task() -> None:
        await basis_monitor.run()

    async def perf_task() -> None:
        while True:
            await asyncio.sleep(300.0)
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

    async def metrics_task() -> None:
        await metrics_logger.run(metrics_queue)

    async def diag_drain_task() -> None:
        while True:
            record = await diag_queue.get()
            diagnostics.record_eval(record)
            diag_queue.task_done()

    async def shadow_task() -> None:
        await shadow_trader.run(shadow_queue, lambda: market_data.snapshot.mark_price)

    async def dashboard_task() -> None:
        while True:
            await asyncio.sleep(5.0)
            stats = diagnostics.get_stats()

            # Live paper trading state
            pos = execution_engine.open_position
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
                mult  = 1 if pos.direction == "long" else -1
                upnl  = (mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
                # BIT is a regulated futures contract — no perpetual-specific
                # liquidation price API. Unrealized PnL is computed locally.
                liq_price: float | None = None

                fsm_labels = {0: "ENTERED", 1: "TP1_HIT", 2: "TRAILING", 3: "TP2_RESTING", 4: "RUNNER"}
                pos_data: dict = {
                    "direction":      pos.direction,
                    "contracts":      pos.contracts,
                    "entry":          round(pos.entry_price, 2),
                    "mark":           round(mark, 2),
                    "upnl":           round(upnl, 4),
                    "stop":           round(pos.stop, 2),
                    "tp1":            round(pos.tp1, 2),
                    "tp2":            round(pos.tp2, 2),
                    "fsm":            fsm_labels.get(pos.fsm_state, str(pos.fsm_state)),
                    "runner":         pos.runner_contracts,
                    "be_active":      pos.breakeven_activated,
                    "momentum_score": round(pos.momentum_score_at_entry, 1),
                }
                if liq_price is not None:
                    pos_data["liq_price"] = round(liq_price, 2)
                paper["position"] = pos_data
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
            stats["trades"] = [
                {
                    "ts":            t.ts,
                    "direction":     t.direction,
                    "entry":         t.entry,
                    "exit":          t.exit,
                    "exit_reason":   t.exit_reason,
                    "pnl":           round(t.pnl, 4),
                    "r_multiple":    t.r_multiple,
                    "duration_min":  round(t.duration_s / 60, 1),
                    "entry_score":   round(t.entry_score, 1),
                    "regime":        t.regime,
                    "bandwidth_pct": round(t.bandwidth_pct, 1),
                    "volume_pct":    round(t.volume_pct, 1),
                    "ofi":           round(t.ofi, 4),
                    "contracts":     t.contracts,
                    "strategy_id":   t.strategy_id,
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

    # ── Launch ────────────────────────────────────────────────────────────────
    tasks = core_tasks + [
        asyncio.create_task(rollover_task()),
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
            pnl = (mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
            new_balance = portfolio_monitor._paper_balance + pnl
            logger.info(
                "SHUTDOWN CLOSE: %s %d contracts | entry=%.2f exit=%.2f | P&L=%.2f | balance %.2f → %.2f",
                pos.direction.upper(), pos.contracts,
                pos.entry_price, mark, pnl,
                portfolio_monitor._paper_balance, new_balance,
            )
            portfolio_monitor._paper_balance = new_balance

        # ── Persist final balance to .env ─────────────────────────────────────
        _save_balance(portfolio_monitor._paper_balance)


def _save_balance(balance: float) -> None:
    """Rewrite PAPER_BALANCE in .env so the next run starts from where this one ended."""
    import re
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path) as fh:
            content = fh.read()
        content = re.sub(
            r"^PAPER_BALANCE=.*$",
            f"PAPER_BALANCE={balance:.2f}",
            content,
            flags=re.MULTILINE,
        )
        with open(env_path, "w") as fh:
            fh.write(content)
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
    except (KeyboardInterrupt, SystemExit):
        pass

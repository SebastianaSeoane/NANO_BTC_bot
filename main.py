from __future__ import annotations
import asyncio
import logging
import os
import signal
import sys
import time

from config import load_config
from execution import ExecutionEngine
from feature_store import FeatureEngine
from gateway import CoinbaseGateway
from market_data import MarketDataEngine
from metrics import MetricsLogger
from performance import PerformanceTracker
from portfolio import PortfolioMonitor
from research import ResearchEngine
from risk import RiskManager
from signal_engine import SignalEngine
from trade_manager import TradeManager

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

    # ── Components ────────────────────────────────────────────────────────────
    metrics_logger = MetricsLogger(config.LOG_DIR, config.LOG_RETAIN_DAYS)
    gateway = CoinbaseGateway(config, metrics_queue)
    market_data = MarketDataEngine()
    feature_engine = FeatureEngine()
    research_engine = ResearchEngine()
    signal_engine = SignalEngine(config)
    risk_manager = RiskManager(config)
    performance_tracker = PerformanceTracker()
    portfolio_monitor = PortfolioMonitor(config)
    portfolio_monitor.set_performance_tracker(performance_tracker)

    market_data.set_equity_source(lambda: portfolio_monitor.equity)

    execution_engine = ExecutionEngine(config, metrics_queue)
    portfolio_monitor.set_execution_engine(execution_engine)

    trade_manager = TradeManager(config, execution_engine, metrics_queue)
    trade_manager.set_performance_tracker(portfolio_monitor)
    execution_engine.set_trade_manager(trade_manager)

    # ── Startup: fetch contract specs ─────────────────────────────────────────
    gw_task = asyncio.create_task(gateway.run())
    while not gateway.connected:
        await asyncio.sleep(0.1)

    try:
        await gateway.get_product()
    except Exception as exc:
        logger.warning("get_product failed (continuing): %s", exc)
    # BTC-PERP-INTX: 1 contract = 1 USD notional
    contract_value = 1.0
    logger.info("Product %s: contract_value=%s", config.SYMBOL, contract_value)

    await gateway.subscribe(CHANNELS)

    # ── Signal handlers ───────────────────────────────────────────────────────
    def _handle_shutdown(sig_num, frame):  # type: ignore[type-arg]
        logger.info("Received signal %s — requesting shutdown", sig_num)
        portfolio_monitor.request_shutdown()

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    _last_atr: list[float] = [200.0]

    # ── Pipeline tasks ────────────────────────────────────────────────────────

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
                _last_atr[0] = features.atr_14
                await research_queue.put(features)

    async def research_task() -> None:
        while True:
            features = await research_queue.get()
            result = research_engine.analyse(features)
            research_queue.task_done()
            await signal_queue.put(result)

    async def signal_task() -> None:
        while True:
            result = await signal_queue.get()
            signal_queue.task_done()
            sig = signal_engine.evaluate(
                result,
                open_position=trade_manager.open_position,
                snapshot=market_data.snapshot,
            )
            if sig is not None:
                sized = risk_manager.size(
                    sig,
                    mark_price=market_data.snapshot.mark_price,
                    margin_available=portfolio_monitor.equity,
                    contract_value=contract_value,
                    supervisor=portfolio_monitor,
                )
                if sized is not None:
                    await sized_queue.put(sized)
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
                await trade_manager.update_trail(snap.mark_price, _last_atr[0])

    async def perf_task() -> None:
        while True:
            await asyncio.sleep(300.0)
            await metrics_queue.put({
                "event": "performance_snapshot",
                "ts": time.time(),
                **performance_tracker.summary(),
            })

    async def metrics_task() -> None:
        await metrics_logger.run(metrics_queue)

    # ── Launch ────────────────────────────────────────────────────────────────
    tasks = [
        asyncio.create_task(demux_task()),
        asyncio.create_task(market_data_task()),
        asyncio.create_task(feature_task()),
        asyncio.create_task(research_task()),
        asyncio.create_task(signal_task()),
        asyncio.create_task(exec_task()),
        asyncio.create_task(trail_task()),
        asyncio.create_task(perf_task()),
        asyncio.create_task(portfolio_monitor.run(
            lambda: market_data.snapshot, gateway, execution_engine, metrics_queue,
        )),
        asyncio.create_task(metrics_task()),
    ]

    try:
        await asyncio.gather(*tasks, gw_task)
    except (SystemExit, Exception) as exc:
        logger.info("Pipeline terminated: %s", exc)
    finally:
        for t in [*tasks, gw_task]:
            t.cancel()
        await asyncio.gather(*tasks, gw_task, return_exceptions=True)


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

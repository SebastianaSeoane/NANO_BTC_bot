from __future__ import annotations
import asyncio
import logging
import os
import signal
import sys
import time

from config import load_config
from execution import ExecutionEngine
from feature_store import FeatureStore
from gateway import ExchangeGateway
from market_data import MarketDataEngine
from metrics import MetricsLogger
from portfolio import PortfolioSupervisor
from research import ResearchEngine
from risk import RiskEngine
from signal_engine import SignalEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

CHANNELS = [
    "book.{sym}.100ms",
    "trades.{sym}.100ms",
    "quote.{sym}",
    "ticker.{sym}.100ms",
    "perpetual.{sym}.100ms",
    "chart.trades.{sym}.3",
    "user.changes.{sym}.raw",
    "user.portfolio.USDC",
]


async def _verify_contract_value(gateway: ExchangeGateway, symbol: str) -> float:
    result = await gateway.send("public/get_instrument", {"instrument_name": symbol})
    contract_size = result.get("contract_size", 1.0)
    logger.info("Contract size for %s: %s USD", symbol, contract_size)
    return float(contract_size)


async def main() -> None:
    config = load_config()
    os.makedirs(config.LOG_DIR, exist_ok=True)

    # ── Queues ────────────────────────────────────────────────────────────────
    metrics_queue: asyncio.Queue = asyncio.Queue()
    market_queue: asyncio.Queue = asyncio.Queue()         # demux'd market data
    user_changes_queue: asyncio.Queue = asyncio.Queue()   # demux'd fill events
    feature_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    research_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=5)
    sized_queue: asyncio.Queue = asyncio.Queue(maxsize=5)

    # ── Components ────────────────────────────────────────────────────────────
    metrics_logger = MetricsLogger(config.LOG_DIR, config.LOG_RETAIN_DAYS)
    gateway = ExchangeGateway(config, metrics_queue)
    market_data = MarketDataEngine()
    feature_store = FeatureStore()
    research_engine = ResearchEngine()
    signal_engine = SignalEngine(config)
    risk_engine = RiskEngine(config)
    supervisor = PortfolioSupervisor(config)

    channels = [c.format(sym=config.SYMBOL) for c in CHANNELS]

    # ── Signal handlers ───────────────────────────────────────────────────────
    def _handle_shutdown(sig_num, frame):  # type: ignore[type-arg]
        logger.info("Received signal %s — requesting shutdown", sig_num)
        supervisor.request_shutdown()

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    # ── Start gateway & wait for initial connection ───────────────────────────
    gw = asyncio.create_task(gateway.run())
    while not gateway.connected:
        await asyncio.sleep(0.1)

    contract_value = await _verify_contract_value(gateway, config.SYMBOL)
    await gateway.subscribe(channels)

    # ExecutionEngine requires contract_value, so created after instrument lookup
    exec_engine = ExecutionEngine(
        config, gateway, metrics_queue, signal_engine, contract_value, supervisor,
    )

    # Shared mutable slot: updated by feature_task, read by trail_task
    _last_atr: list[float] = [200.0]

    # ── Pipeline task coroutines ──────────────────────────────────────────────

    async def demux_task() -> None:
        """Route gateway.raw_queue → market_queue | user_changes_queue.

        All Deribit subscription messages arrive on gateway.raw_queue.
        user.changes events carry fill data for the execution engine;
        everything else feeds the market-data pipeline.
        """
        while True:
            params = await gateway.raw_queue.get()
            channel = params.get("channel", "")
            if channel.startswith("user.changes."):
                data = params.get("data", {})
                for order in data.get("orders", []):
                    await user_changes_queue.put({"order": order})
            else:
                await market_queue.put(params)
            gateway.raw_queue.task_done()

    async def market_data_task() -> None:
        await market_data.run(market_queue, feature_queue, gateway)

    async def feature_task() -> None:
        while True:
            snapshot = await feature_queue.get()
            features = feature_store.compute(snapshot)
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
                open_position=supervisor.open_position,
                snapshot=market_data.snapshot,
            )
            if sig is not None:
                sized = risk_engine.size(
                    sig,
                    mark_price=market_data.snapshot.mark_price,
                    margin_available=(
                        market_data.snapshot.equity - market_data.snapshot.margin_used
                    ),
                    contract_value=contract_value,
                    supervisor=supervisor,
                )
                if sized is not None:
                    await sized_queue.put(sized)
                    await metrics_queue.put({
                        "event": "signal_generated",
                        "ts": time.time(),
                        "direction": sig.direction,
                        "score": sig.score,
                        "regime": sig.regime.label,
                        "contracts": sized.contracts,
                    })
                else:
                    await metrics_queue.put({
                        "event": "signal_rejected_by_risk",
                        "ts": time.time(),
                    })
            else:
                await metrics_queue.put({"event": "signal_rejected", "ts": time.time()})

    async def exec_task() -> None:
        await exec_engine.run(sized_queue, user_changes_queue)

    async def trail_task() -> None:
        """Ratchet trailing stop on open positions every 10 s."""
        while True:
            await asyncio.sleep(10.0)
            snap = market_data.snapshot
            if snap.mark_price > 0.0:
                await exec_engine.update_trail(snap.mark_price, _last_atr[0])

    async def metrics_task() -> None:
        await metrics_logger.run(metrics_queue)

    # ── Launch all tasks ──────────────────────────────────────────────────────
    tasks = [
        asyncio.create_task(demux_task()),
        asyncio.create_task(market_data_task()),
        asyncio.create_task(feature_task()),
        asyncio.create_task(research_task()),
        asyncio.create_task(signal_task()),
        asyncio.create_task(exec_task()),
        asyncio.create_task(trail_task()),
        asyncio.create_task(supervisor.run(
            lambda: market_data.snapshot, gateway, exec_engine, metrics_queue,
        )),
        asyncio.create_task(metrics_task()),
    ]

    try:
        await asyncio.gather(*tasks, gw)
    except (SystemExit, Exception) as exc:
        logger.info("Pipeline terminated: %s", exc)
    finally:
        for t in [*tasks, gw]:
            t.cancel()
        await asyncio.gather(*tasks, gw, return_exceptions=True)
        sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())

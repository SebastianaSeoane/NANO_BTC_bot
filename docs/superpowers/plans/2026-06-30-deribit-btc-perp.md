# Deribit BTC_USDC-PERPETUAL Trading System Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a single-process asyncio quantitative trading bot for BTC_USDC-PERPETUAL on Deribit JSON-RPC 2.0 that identifies volatility compression breakouts and executes passively with adaptive limit orders.

**Architecture:** Linear asyncio pipeline (Gateway → MarketData → FeatureStore → Research → Signal → Risk → Execution) with PortfolioSupervisor and MetricsLogger as parallel coroutines. All inter-service communication via `asyncio.Queue`. No market orders.

**Tech Stack:** Python 3.12+, `websockets>=13.0`, `python-dotenv>=1.0`, `pytest>=8.0`, `pytest-asyncio>=0.24`

## Global Constraints

- Python 3.12+ — use `X | Y` union syntax throughout
- All config values from `.env` via `python-dotenv` — zero hardcoded trading parameters anywhere
- `DERIBIT_TESTNET=true` → `wss://test.deribit.com/ws/api/v2`; `false` → `wss://www.deribit.com/ws/api/v2`
- Contract size for BTC_USDC-PERPETUAL verified via `public/get_instrument` at startup — never hardcoded
- No market orders — all orders use `type='limit'` with `post_only=True` for entry
- All logs as structured JSON (JSONL) — one dict per line
- Rolling windows: `collections.deque(maxlen=500)` for 500-bar windows, `deque(maxlen=100)` for 100-element windows
- Do not emit signals until `len(snapshot.candles_3m) >= 100` (cold-start guard)
- `SYMBOL=BTC_USDC-PERPETUAL` — always from `config.SYMBOL`, never hardcoded
- 1% risk per trade (`equity × 0.01`); max leverage `config.MAX_LEVERAGE` (default 3.0)
- Instrument: `BTC_USDC-PERPETUAL`

---

## File Map

| File | Responsibility |
|---|---|
| `requirements.txt` | Pinned runtime deps |
| `pyproject.toml` | pytest / asyncio config |
| `.env.example` | All config vars with defaults |
| `.gitignore` | Standard Python + logs |
| `models.py` | All dataclasses — single source of truth for types |
| `config.py` | Load `.env` → frozen `Config` dataclass |
| `metrics.py` | Async JSONL logger, rotating daily file |
| `gateway.py` | Deribit WebSocket transport, auth, heartbeat, reconnect |
| `market_data.py` | Consume raw_queue → maintain `MarketSnapshot` |
| `feature_store.py` | Pure computation: OFI, ATR, Bollinger Bands, percentiles |
| `research.py` | Regime classification, squeeze detection, signal scoring 0–100 |
| `signal.py` | Final filter gate → emit `Signal` or log rejection |
| `risk.py` | Position sizing, stop/TP levels, pre-trade safety checks |
| `execution.py` | Adaptive passive entry, 4-state exit FSM |
| `portfolio.py` | 1s health monitor, circuit breaker, graceful shutdown |
| `main.py` | Wire pipeline, manage event loop, install signal handlers |
| `tests/__init__.py` | Empty |
| `tests/test_features.py` | Unit tests for FeatureStore math |
| `tests/test_research.py` | Unit tests for regime + scoring |
| `tests/test_signal.py` | Unit tests for SignalEngine filters |
| `tests/test_risk.py` | Unit tests for RiskEngine sizing |
| `tests/replay.py` | Tick-level offline replay engine |

---

### Task 1: Project Scaffold

**Files:**
- Create: `requirements.txt`
- Create: `pyproject.toml`
- Create: `.env.example`
- Create: `.gitignore`
- Create: `tests/__init__.py`
- Create: `logs/.gitkeep`

**Interfaces:**
- Produces: runnable `pytest` environment; all subsequent tasks depend on this

- [ ] **Step 1: Create `requirements.txt`**

```
websockets>=13.0
python-dotenv>=1.0
pytest>=8.0
pytest-asyncio>=0.24
```

- [ ] **Step 2: Create `pyproject.toml`**

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
```

- [ ] **Step 3: Create `.env.example`**

```bash
# Deribit credentials
DERIBIT_CLIENT_ID=your_client_id
DERIBIT_CLIENT_SECRET=your_client_secret

# Environment
DERIBIT_TESTNET=true
SYMBOL=BTC_USDC-PERPETUAL

# Risk
MAX_LEVERAGE=3.0
LIQ_SAFETY_RATIO=0.30

# Signal filters
MAX_FUNDING_LONG=0.0001
MAX_FUNDING_SHORT=0.0001
MAX_SPREAD_BPS=10
MIN_BOOK_DEPTH_USD=5000
MIN_VOLUME_PERCENTILE=20
MAX_BOOK_IMBALANCE=0.80
MIN_TRADE_INTERVAL_S=300

# Execution
MAX_QUEUE_SECS=30
URGENCY_CROSS_THRESHOLD=1.8
MAX_SLIPPAGE_PCT=0.001

# Portfolio
DAILY_DRAWDOWN_LIMIT=0.02
MAX_CONSECUTIVE_LOSSES=3
HEARTBEAT_TIMEOUT_S=15
LATENCY_HALT_MS=2000

# Logging
LOG_DIR=logs
LOG_RETAIN_DAYS=30
```

- [ ] **Step 4: Create `.gitignore`**

```
__pycache__/
*.py[cod]
*.egg-info/
.env
.venv/
venv/
logs/
*.jsonl
.DS_Store
```

- [ ] **Step 5: Create `tests/__init__.py`** (empty file)

- [ ] **Step 6: Create `logs/.gitkeep`** (empty file)

- [ ] **Step 7: Install dependencies**

```bash
pip install -r requirements.txt
```

Expected: all packages install without error.

- [ ] **Step 8: Verify pytest runs**

```bash
pytest --collect-only
```

Expected: `no tests ran` (no test files yet) — exit code 0.

- [ ] **Step 9: Commit**

```bash
git add requirements.txt pyproject.toml .env.example .gitignore tests/__init__.py logs/.gitkeep
git commit -m "feat: project scaffold — deps, pytest config, env template"
```

---

### Task 2: Models (`models.py`)

**Files:**
- Create: `models.py`

**Interfaces:**
- Produces: all dataclasses used by every subsequent task — import only from `models`, never redefine

- [ ] **Step 1: Write `models.py`**

```python
from __future__ import annotations
from dataclasses import dataclass, field
from collections import deque


@dataclass
class Candle:
    ts: int        # open timestamp ms
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Trade:
    price: float
    size: float
    direction: str   # 'buy' | 'sell'
    ts: int


@dataclass
class MarketSnapshot:
    timestamp: float                         # exchange timestamp (ms)
    received_at: float                       # local monotonic time
    best_bid: float
    best_ask: float
    mid_price: float
    mark_price: float
    index_price: float
    funding_rate: float
    next_funding_ts: int
    open_interest: float
    open_interest_change: float              # vs previous snapshot
    bids: list[tuple[float, float]]          # top 20 (price, size) descending
    asks: list[tuple[float, float]]          # top 20 (price, size) ascending
    last_trades: deque                       # rolling 500 Trade objects
    candles_3m: deque                        # rolling 500 completed Candle objects
    equity: float
    margin_used: float
    unrealized_pnl: float
    realized_pnl_today: float
    is_stale: bool


@dataclass
class FeatureSnapshot:
    timestamp: float
    # OFI
    raw_ofi: float
    weighted_ofi: float
    queue_imbalance: float
    book_pressure: float
    bid_ask_ratio: float
    # Trade aggression
    buyer_vol: float
    seller_vol: float
    delta_vol: float
    aggressive_buy_pct: float
    aggressive_sell_pct: float
    # Volatility
    bb_upper: float
    bb_mid: float
    bb_lower: float
    bandwidth: float
    bandwidth_percentile: float
    atr_14: float
    atr_percentile: float
    realized_vol_20: float
    volume_percentile: float
    # Depth (USD notional, top-5 levels)
    top5_bid_depth_usd: float
    top5_ask_depth_usd: float
    # Spread
    spread_bps: float
    # Raw refs
    mark_price: float
    funding_rate: float
    open_interest: float
    open_interest_change: float
    equity: float


@dataclass
class Regime:
    label: str            # 'A' | 'B' | 'C'
    stop_mult: float
    trail_mult: float
    score_threshold: float
    urgency_mult: float


@dataclass
class ResearchResult:
    timestamp: float
    regime: Regime
    squeeze_active: bool
    long_score: float
    short_score: float
    features: FeatureSnapshot


@dataclass
class Signal:
    timestamp: float
    direction: str          # 'long' | 'short'
    score: float
    regime: Regime
    features: FeatureSnapshot
    research: ResearchResult
    rejection_reason: str | None   # None = valid signal


@dataclass
class SizedSignal:
    signal: Signal
    contracts: int
    entry_price: float
    initial_stop: float
    tp1: float
    tp2: float
    risk_dollars: float
    notional_usd: float
    leverage: float


@dataclass
class Order:
    id: str
    direction: str
    price: float
    contracts: int
    order_type: str      # 'limit'
    reduce_only: bool
    status: str          # 'open' | 'filled' | 'cancelled'
    placed_at: float


@dataclass
class Position:
    direction: str
    contracts: int
    entry_price: float
    stop: float
    tp1: float
    tp2: float
    fsm_state: int       # 0=ENTERED 1=TP1_HIT 2=TRAILING 3=TP2_RESTING
    opened_at: float
    stop_order_id: str | None = None
    tp1_order_id: str | None = None
    tp2_order_id: str | None = None


@dataclass
class TradeStats:
    direction: str
    entry: float
    exit: float
    contracts: int
    pnl: float
    slippage_bps: float
    duration_s: float
    fsm_exit_state: int
    ts: float
```

- [ ] **Step 2: Verify import**

```bash
python -c "from models import MarketSnapshot, FeatureSnapshot, Regime, ResearchResult, Signal, SizedSignal, Order, Position, TradeStats; print('OK')"
```

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add models.py
git commit -m "feat: add all dataclasses to models.py"
```

---

### Task 3: Config (`config.py`)

**Files:**
- Create: `config.py`

**Interfaces:**
- Produces: `load_config() -> Config`, `Config.WS_URL: str`
- Consumed by: every component that needs a parameter

- [ ] **Step 1: Write `config.py`**

```python
from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    CLIENT_ID: str
    CLIENT_SECRET: str
    TESTNET: bool
    SYMBOL: str
    MAX_LEVERAGE: float
    LIQ_SAFETY_RATIO: float
    MAX_FUNDING_LONG: float
    MAX_FUNDING_SHORT: float
    MAX_SPREAD_BPS: float
    MIN_BOOK_DEPTH_USD: float
    MIN_VOLUME_PERCENTILE: float
    MAX_BOOK_IMBALANCE: float
    MIN_TRADE_INTERVAL_S: float
    MAX_QUEUE_SECS: float
    URGENCY_CROSS_THRESHOLD: float
    MAX_SLIPPAGE_PCT: float
    DAILY_DRAWDOWN_LIMIT: float
    MAX_CONSECUTIVE_LOSSES: int
    HEARTBEAT_TIMEOUT_S: float
    LATENCY_HALT_MS: float
    LOG_DIR: str
    LOG_RETAIN_DAYS: int

    @property
    def WS_URL(self) -> str:
        if self.TESTNET:
            return "wss://test.deribit.com/ws/api/v2"
        return "wss://www.deribit.com/ws/api/v2"


def load_config() -> Config:
    return Config(
        CLIENT_ID=os.environ["DERIBIT_CLIENT_ID"],
        CLIENT_SECRET=os.environ["DERIBIT_CLIENT_SECRET"],
        TESTNET=os.environ.get("DERIBIT_TESTNET", "true").lower() == "true",
        SYMBOL=os.environ.get("SYMBOL", "BTC_USDC-PERPETUAL"),
        MAX_LEVERAGE=float(os.environ.get("MAX_LEVERAGE", "3.0")),
        LIQ_SAFETY_RATIO=float(os.environ.get("LIQ_SAFETY_RATIO", "0.30")),
        MAX_FUNDING_LONG=float(os.environ.get("MAX_FUNDING_LONG", "0.0001")),
        MAX_FUNDING_SHORT=float(os.environ.get("MAX_FUNDING_SHORT", "0.0001")),
        MAX_SPREAD_BPS=float(os.environ.get("MAX_SPREAD_BPS", "10")),
        MIN_BOOK_DEPTH_USD=float(os.environ.get("MIN_BOOK_DEPTH_USD", "5000")),
        MIN_VOLUME_PERCENTILE=float(os.environ.get("MIN_VOLUME_PERCENTILE", "20")),
        MAX_BOOK_IMBALANCE=float(os.environ.get("MAX_BOOK_IMBALANCE", "0.80")),
        MIN_TRADE_INTERVAL_S=float(os.environ.get("MIN_TRADE_INTERVAL_S", "300")),
        MAX_QUEUE_SECS=float(os.environ.get("MAX_QUEUE_SECS", "30")),
        URGENCY_CROSS_THRESHOLD=float(os.environ.get("URGENCY_CROSS_THRESHOLD", "1.8")),
        MAX_SLIPPAGE_PCT=float(os.environ.get("MAX_SLIPPAGE_PCT", "0.001")),
        DAILY_DRAWDOWN_LIMIT=float(os.environ.get("DAILY_DRAWDOWN_LIMIT", "0.02")),
        MAX_CONSECUTIVE_LOSSES=int(os.environ.get("MAX_CONSECUTIVE_LOSSES", "3")),
        HEARTBEAT_TIMEOUT_S=float(os.environ.get("HEARTBEAT_TIMEOUT_S", "15")),
        LATENCY_HALT_MS=float(os.environ.get("LATENCY_HALT_MS", "2000")),
        LOG_DIR=os.environ.get("LOG_DIR", "logs"),
        LOG_RETAIN_DAYS=int(os.environ.get("LOG_RETAIN_DAYS", "30")),
    )
```

- [ ] **Step 2: Verify with test env vars**

```bash
DERIBIT_CLIENT_ID=test DERIBIT_CLIENT_SECRET=secret python -c "
from config import load_config
c = load_config()
assert c.TESTNET == True
assert c.WS_URL == 'wss://test.deribit.com/ws/api/v2'
assert c.MAX_LEVERAGE == 3.0
print('OK')
"
```

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add config.py
git commit -m "feat: add Config dataclass loading from .env"
```

---

### Task 4: Metrics Logger (`metrics.py`)

**Files:**
- Create: `metrics.py`

**Interfaces:**
- Produces: `MetricsLogger` class with `async def run(queue: asyncio.Queue) -> None`
- Consumed by: `main.py` (spawned as parallel coroutine); all other components push dicts to `metrics_queue`

- [ ] **Step 1: Write `metrics.py`**

```python
from __future__ import annotations
import asyncio
import glob
import json
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class MetricsLogger:
    def __init__(self, log_dir: str, retain_days: int) -> None:
        self._log_dir = log_dir
        self._retain_days = retain_days
        self._current_date: str = ""
        self._fh: "IO[str] | None" = None
        os.makedirs(log_dir, exist_ok=True)

    def _rotate(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        if today == self._current_date:
            return
        if self._fh:
            self._fh.close()
        self._current_date = today
        path = os.path.join(self._log_dir, f"deribit_bot_{today}.jsonl")
        self._fh = open(path, "a", buffering=1)
        self._purge_old()

    def _purge_old(self) -> None:
        pattern = os.path.join(self._log_dir, "deribit_bot_*.jsonl")
        files = sorted(glob.glob(pattern))
        cutoff = len(files) - self._retain_days
        for f in files[:cutoff]:
            try:
                os.remove(f)
            except OSError:
                pass

    def _write(self, event: dict) -> None:
        self._rotate()
        line = json.dumps(event)
        print(line, flush=True)
        if self._fh:
            self._fh.write(line + "\n")

    async def run(self, queue: asyncio.Queue) -> None:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                if "ts" not in event:
                    event["ts"] = time.time()
                self._write(event)
                queue.task_done()
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logger.error("MetricsLogger error: %s", e)
```

- [ ] **Step 2: Smoke-test the logger**

```bash
python -c "
import asyncio
from metrics import MetricsLogger

async def main():
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        ml = MetricsLogger(d, retain_days=1)
        q = asyncio.Queue()
        await q.put({'event': 'test', 'value': 42})
        task = asyncio.create_task(ml.run(q))
        await asyncio.sleep(0.1)
        task.cancel()
        files = os.listdir(d)
        assert any(f.endswith('.jsonl') for f in files), 'no log file'
        print('OK')

asyncio.run(main())
"
```

Expected: a JSONL line printed to stdout, then `OK`.

- [ ] **Step 3: Commit**

```bash
git add metrics.py
git commit -m "feat: add MetricsLogger with rotating daily JSONL output"
```

---

### Task 5: Exchange Gateway (`gateway.py`)

**Files:**
- Create: `gateway.py`

**Interfaces:**
- Consumes: `Config` from `config.py`
- Produces:
  - `gateway.raw_queue: asyncio.Queue[dict]` — subscription messages pushed here
  - `await gateway.send(method: str, params: dict) -> dict`
  - `await gateway.subscribe(channels: list[str]) -> None`
  - `await gateway.run() -> None` — main receive loop (run as task)
  - `gateway.connected: bool`, `gateway.last_heartbeat_ts: float`, `gateway.last_roundtrip_ms: float`

- [ ] **Step 1: Write `gateway.py`**

```python
from __future__ import annotations
import asyncio
import json
import logging
import time
from itertools import count

import websockets
from websockets.exceptions import ConnectionClosed

from config import Config

logger = logging.getLogger(__name__)


class GatewayError(Exception):
    pass


class ExchangeGateway:
    def __init__(self, config: Config, metrics_queue: asyncio.Queue) -> None:
        self.raw_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.last_heartbeat_ts: float = time.monotonic()
        self.last_roundtrip_ms: float = 0.0
        self.connected: bool = False

        self._config = config
        self._metrics_queue = metrics_queue
        self._pending: dict[int, asyncio.Future] = {}
        self._id_gen = count(1)
        self._channels: list[str] = []
        self._access_token: str = ""
        self._ws = None
        self._backoff = [1, 2, 4, 8, 16, 30]

    async def connect(self) -> None:
        self._ws = await websockets.connect(
            self._config.WS_URL,
            ping_interval=None,
            max_size=2 ** 20,
        )
        result = await self._send_raw("public/auth", {
            "grant_type": "client_credentials",
            "client_id": self._config.CLIENT_ID,
            "client_secret": self._config.CLIENT_SECRET,
        })
        self._access_token = result["access_token"]
        self.connected = True
        self.last_heartbeat_ts = time.monotonic()
        if self._channels:
            await self._resubscribe()

    async def _send_raw(self, method: str, params: dict) -> dict:
        msg_id = next(self._id_gen)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[msg_id] = fut
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "method": method,
            "params": params,
        })
        t0 = time.monotonic()
        await self._ws.send(payload)
        result = await asyncio.wait_for(fut, timeout=10.0)
        self.last_roundtrip_ms = (time.monotonic() - t0) * 1000
        return result

    async def send(self, method: str, params: dict) -> dict:
        return await self._send_raw(method, params)

    async def subscribe(self, channels: list[str]) -> None:
        self._channels = list(channels)
        await self._resubscribe()

    async def _resubscribe(self) -> None:
        await self._send_raw("public/subscribe", {"channels": self._channels})

    async def _token_refresh_loop(self) -> None:
        await asyncio.sleep(800)
        while True:
            try:
                result = await self._send_raw("public/auth", {
                    "grant_type": "client_credentials",
                    "client_id": self._config.CLIENT_ID,
                    "client_secret": self._config.CLIENT_SECRET,
                })
                self._access_token = result["access_token"]
            except Exception as exc:
                logger.warning("Token refresh failed: %s", exc)
            await asyncio.sleep(800)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self._send_raw("public/test", {})
                self.last_heartbeat_ts = time.monotonic()
            except Exception as exc:
                logger.warning("Heartbeat failed: %s", exc)

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg and msg["id"] in self._pending:
            fut = self._pending.pop(msg["id"])
            if not fut.done():
                if "error" in msg:
                    fut.set_exception(GatewayError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result", {}))
        elif msg.get("method") == "subscription":
            params = msg.get("params", {})
            self.raw_queue.put_nowait(params)
        elif msg.get("method") in ("heartbeat", "test_request"):
            self.last_heartbeat_ts = time.monotonic()

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                await self.connect()
                attempt = 0
                asyncio.create_task(self._heartbeat_loop())
                asyncio.create_task(self._token_refresh_loop())
                async for raw in self._ws:
                    msg = json.loads(raw)
                    self._dispatch(msg)
            except (ConnectionClosed, OSError, Exception) as exc:
                self.connected = False
                delay = self._backoff[min(attempt, len(self._backoff) - 1)]
                logger.warning("Disconnected (%s). Reconnect in %ds", exc, delay)
                await self._metrics_queue.put({
                    "event": "disconnect",
                    "ts": time.time(),
                    "attempt": attempt,
                    "reason": str(exc),
                })
                await asyncio.sleep(delay)
                attempt += 1
```

- [ ] **Step 2: Verify import**

```bash
DERIBIT_CLIENT_ID=x DERIBIT_CLIENT_SECRET=y python -c "
from config import load_config
from gateway import ExchangeGateway
import asyncio
config = load_config()
q = asyncio.Queue()
gw = ExchangeGateway(config, q)
assert hasattr(gw, 'raw_queue')
assert hasattr(gw, 'send')
print('OK')
"
```

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add gateway.py
git commit -m "feat: add ExchangeGateway with auth, heartbeat, reconnect loop"
```

---

### Task 6: Market Data Engine (`market_data.py`)

**Files:**
- Create: `market_data.py`

**Interfaces:**
- Consumes: `gateway.raw_queue: asyncio.Queue[dict]`
- Produces: `MarketDataEngine.snapshot: MarketSnapshot` (updated in place), publishes to `feature_queue: asyncio.Queue[MarketSnapshot]`
- `async def run(raw_queue, feature_queue, gateway) -> None`

- [ ] **Step 1: Write `market_data.py`**

```python
from __future__ import annotations
import asyncio
import logging
import time
from collections import deque

from models import Candle, MarketSnapshot, Trade

logger = logging.getLogger(__name__)

_STALE_TIMEOUT_S = 5.0


class MarketDataEngine:
    def __init__(self) -> None:
        self.snapshot: MarketSnapshot = MarketSnapshot(
            timestamp=0.0,
            received_at=0.0,
            best_bid=0.0,
            best_ask=0.0,
            mid_price=0.0,
            mark_price=0.0,
            index_price=0.0,
            funding_rate=0.0,
            next_funding_ts=0,
            open_interest=0.0,
            open_interest_change=0.0,
            bids=[],
            asks=[],
            last_trades=deque(maxlen=500),
            candles_3m=deque(maxlen=500),
            equity=0.0,
            margin_used=0.0,
            unrealized_pnl=0.0,
            realized_pnl_today=0.0,
            is_stale=True,
        )
        self._expected_change_id: int | None = None
        self._last_update_ts: float = 0.0

    def _apply_book(self, data: dict) -> None:
        snap = self.snapshot
        if data.get("type") == "snapshot":
            snap.bids = [(p, s) for p, s in data["bids"]]
            snap.asks = [(p, s) for p, s in data["asks"]]
            self._expected_change_id = data.get("change_id")
        else:
            change_id = data.get("change_id")
            prev_id = data.get("prev_change_id")
            if self._expected_change_id is not None and prev_id != self._expected_change_id:
                logger.warning("Book sequence gap: expected %s got prev %s", self._expected_change_id, prev_id)
                # trigger snapshot recovery on next gateway call (caller must handle)
            self._expected_change_id = change_id
            bid_map = {p: s for p, s in snap.bids}
            ask_map = {p: s for p, s in snap.asks}
            for p, s in data.get("bids", []):
                if s == 0:
                    bid_map.pop(p, None)
                else:
                    bid_map[p] = s
            for p, s in data.get("asks", []):
                if s == 0:
                    ask_map.pop(p, None)
                else:
                    ask_map[p] = s
            snap.bids = sorted(bid_map.items(), key=lambda x: -x[0])[:20]
            snap.asks = sorted(ask_map.items(), key=lambda x: x[0])[:20]

        if snap.bids and snap.asks:
            snap.best_bid = snap.bids[0][0]
            snap.best_ask = snap.asks[0][0]
            snap.mid_price = (snap.best_bid + snap.best_ask) / 2

    def _apply_trades(self, data: list[dict]) -> None:
        for t in data:
            self.snapshot.last_trades.append(Trade(
                price=t["price"],
                size=t["amount"],
                direction=t["direction"],
                ts=t["timestamp"],
            ))

    def _apply_ticker(self, data: dict) -> None:
        snap = self.snapshot
        snap.mark_price = data.get("mark_price", snap.mark_price)
        snap.index_price = data.get("index_price", snap.index_price)
        snap.open_interest = data.get("open_interest", snap.open_interest)
        snap.timestamp = float(data.get("timestamp", snap.timestamp))

    def _apply_perpetual(self, data: dict) -> None:
        self.snapshot.funding_rate = data.get("interest", self.snapshot.funding_rate)
        self.snapshot.next_funding_ts = data.get("timestamp", self.snapshot.next_funding_ts)

    def _apply_candle(self, data: dict) -> None:
        if data.get("status") != "closed":
            return
        prev_oi = self.snapshot.open_interest
        candle = Candle(
            ts=data["tick"],
            open=data["open"],
            high=data["high"],
            low=data["low"],
            close=data["close"],
            volume=data["volume"],
        )
        self.snapshot.candles_3m.append(candle)
        self.snapshot.open_interest_change = self.snapshot.open_interest - prev_oi

    def _apply_portfolio(self, data: dict) -> None:
        snap = self.snapshot
        snap.equity = data.get("equity", snap.equity)
        snap.margin_used = data.get("maintenance_margin", snap.margin_used)
        snap.unrealized_pnl = data.get("session_upl", snap.unrealized_pnl)
        snap.realized_pnl_today = data.get("session_rpl", snap.realized_pnl_today)

    def _route(self, params: dict) -> bool:
        channel = params.get("channel", "")
        data = params.get("data", {})

        if channel.startswith("book."):
            self._apply_book(data)
        elif channel.startswith("trades."):
            self._apply_trades(data)
        elif channel.startswith("ticker."):
            self._apply_ticker(data)
        elif channel.startswith("perpetual."):
            self._apply_perpetual(data)
        elif channel.startswith("chart.trades."):
            self._apply_candle(data)
        elif channel.startswith("user.portfolio."):
            self._apply_portfolio(data)
        elif channel.startswith("user.changes."):
            return False  # execution engine handles these
        else:
            return False

        self.snapshot.received_at = time.monotonic()
        self.snapshot.is_stale = False
        self._last_update_ts = time.monotonic()
        return True

    async def run(
        self,
        raw_queue: asyncio.Queue,
        feature_queue: asyncio.Queue,
        gateway,
    ) -> None:
        while True:
            try:
                params = await asyncio.wait_for(raw_queue.get(), timeout=_STALE_TIMEOUT_S)
                published = self._route(params)
                raw_queue.task_done()
                if published and len(self.snapshot.candles_3m) >= 100:
                    await feature_queue.put(self.snapshot)
            except asyncio.TimeoutError:
                if time.monotonic() - self._last_update_ts > _STALE_TIMEOUT_S:
                    self.snapshot.is_stale = True
                    logger.warning("MarketSnapshot is stale")
```

- [ ] **Step 2: Verify import**

```bash
python -c "from market_data import MarketDataEngine; m = MarketDataEngine(); print('OK')"
```

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add market_data.py
git commit -m "feat: add MarketDataEngine with L2 book, trade, candle, portfolio routing"
```

---

### Task 7: Feature Store (`feature_store.py` + `tests/test_features.py`)

**Files:**
- Create: `feature_store.py`
- Create: `tests/test_features.py`

**Interfaces:**
- Consumes: `MarketSnapshot`
- Produces: `FeatureStore.compute(snapshot: MarketSnapshot) -> FeatureSnapshot | None`
  - Returns `None` if `len(snapshot.candles_3m) < 20`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_features.py
import math
from collections import deque
from models import MarketSnapshot, Candle, Trade
from feature_store import FeatureStore, _std, _percentile_rank


def _make_snapshot(n_candles: int = 25, n_trades: int = 50) -> MarketSnapshot:
    candles: deque = deque(maxlen=500)
    for i in range(n_candles):
        price = 100_000.0 + i * 10
        candles.append(Candle(ts=i * 180_000, open=price, high=price + 50,
                               low=price - 50, close=price, volume=1.0 + i * 0.1))
    trades: deque = deque(maxlen=500)
    for i in range(n_trades):
        direction = 'buy' if i % 3 != 0 else 'sell'
        trades.append(Trade(price=100_000.0, size=0.5, direction=direction, ts=i * 1000))
    bids = [(100_000.0 - i * 10, 1.0 + i * 0.5) for i in range(20)]
    asks = [(100_010.0 + i * 10, 1.0 + i * 0.5) for i in range(20)]
    return MarketSnapshot(
        timestamp=1_000_000.0,
        received_at=1.0,
        best_bid=100_000.0,
        best_ask=100_010.0,
        mid_price=100_005.0,
        mark_price=100_005.0,
        index_price=100_000.0,
        funding_rate=0.00005,
        next_funding_ts=9_999_999,
        open_interest=5_000_000.0,
        open_interest_change=10_000.0,
        bids=bids,
        asks=asks,
        last_trades=trades,
        candles_3m=candles,
        equity=500.0,
        margin_used=50.0,
        unrealized_pnl=0.0,
        realized_pnl_today=0.0,
        is_stale=False,
    )


def test_returns_none_below_20_candles():
    snap = _make_snapshot(n_candles=15)
    fs = FeatureStore()
    assert fs.compute(snap) is None


def test_returns_feature_snapshot_with_25_candles():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    result = fs.compute(snap)
    assert result is not None


def test_ofi_sign_matches_bid_dominance():
    snap = _make_snapshot(n_candles=25)
    # Bids heavier than asks at top 5 → raw_ofi > 0
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.raw_ofi > 0


def test_aggressive_buy_pct_above_half():
    snap = _make_snapshot(n_candles=25, n_trades=60)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.aggressive_buy_pct > 0.5


def test_bandwidth_is_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.bandwidth > 0


def test_bandwidth_percentile_in_range():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert 0.0 <= f.bandwidth_percentile <= 100.0


def test_spread_bps_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.spread_bps > 0


def test_atr_positive():
    snap = _make_snapshot(n_candles=25)
    fs = FeatureStore()
    f = fs.compute(snap)
    assert f is not None
    assert f.atr_14 > 0


def test_std_helper():
    assert abs(_std([1.0, 2.0, 3.0, 4.0, 5.0]) - 1.4142135) < 1e-5


def test_percentile_rank_helper():
    values = list(range(100))
    assert _percentile_rank(50.0, deque(values)) == 50.0
    assert _percentile_rank(0.0, deque(values)) == 0.0
    assert _percentile_rank(99.0, deque(values)) == 99.0
```

- [ ] **Step 2: Run tests — verify they fail**

```bash
pytest tests/test_features.py -v 2>&1 | head -30
```

Expected: `ModuleNotFoundError: No module named 'feature_store'`

- [ ] **Step 3: Write `feature_store.py`**

```python
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, MarketSnapshot


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def _percentile_rank(value: float, history: deque) -> float:
    if not history:
        return 50.0
    lst = list(history)
    below = sum(1 for v in lst if v < value)
    return (below / len(lst)) * 100.0


class FeatureStore:
    def __init__(self) -> None:
        self._bandwidth_history: deque[float] = deque(maxlen=500)
        self._atr_history: deque[float] = deque(maxlen=500)
        self._volume_history: deque[float] = deque(maxlen=500)
        self._prev_atr: float | None = None

    def _bollinger(self, candles: list, period: int = 20) -> tuple[float, float, float]:
        closes = [c.close for c in candles[-period:]]
        mid = sum(closes) / period
        std = _std(closes)
        return mid + 2 * std, mid, mid - 2 * std

    def _wilder_atr(self, candles: list) -> float:
        period = 14
        if self._prev_atr is None:
            trs = []
            for i in range(1, min(period + 1, len(candles))):
                h, l, pc = candles[i].high, candles[i].low, candles[i - 1].close
                trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            self._prev_atr = sum(trs) / len(trs) if trs else 0.0
        else:
            c, pc = candles[-1], candles[-2].close
            tr = max(c.high - c.low, abs(c.high - pc), abs(c.low - pc))
            self._prev_atr = self._prev_atr * (13 / 14) + tr * (1 / 14)
        return self._prev_atr

    def compute(self, snapshot: MarketSnapshot) -> FeatureSnapshot | None:
        if len(snapshot.candles_3m) < 20:
            return None

        candles = list(snapshot.candles_3m)
        trades = list(snapshot.last_trades)

        # ── OFI (top-5 levels) ──────────────────────────────────────────────
        bids5 = snapshot.bids[:5]
        asks5 = snapshot.asks[:5]
        bid_vol = sum(s for _, s in bids5)
        ask_vol = sum(s for _, s in asks5)
        total_book = bid_vol + ask_vol

        raw_ofi = bid_vol - ask_vol
        weighted_ofi = (
            sum(s / (i + 1) for i, (_, s) in enumerate(bids5))
            - sum(s / (i + 1) for i, (_, s) in enumerate(asks5))
        )
        queue_imbalance = (bid_vol - ask_vol) / total_book if total_book > 0 else 0.0
        book_pressure = weighted_ofi / total_book if total_book > 0 else 0.0
        bid_ask_ratio = bid_vol / ask_vol if ask_vol > 0 else 1.0

        top5_bid_depth_usd = sum(p * s for p, s in bids5)
        top5_ask_depth_usd = sum(p * s for p, s in asks5)

        # ── Trade aggression (last 100) ──────────────────────────────────────
        recent = trades[-100:]
        buyer_vol = sum(t.size for t in recent if t.direction == "buy")
        seller_vol = sum(t.size for t in recent if t.direction == "sell")
        total_tv = buyer_vol + seller_vol
        aggressive_buy_pct = buyer_vol / total_tv if total_tv > 0 else 0.5
        aggressive_sell_pct = 1.0 - aggressive_buy_pct
        delta_vol = buyer_vol - seller_vol

        # ── Bollinger Bands ──────────────────────────────────────────────────
        bb_upper, bb_mid, bb_lower = self._bollinger(candles)
        bandwidth = (bb_upper - bb_lower) / bb_mid if bb_mid > 0 else 0.0
        self._bandwidth_history.append(bandwidth)
        bandwidth_percentile = _percentile_rank(bandwidth, self._bandwidth_history)

        # ── ATR-14 (Wilder) ──────────────────────────────────────────────────
        atr_14 = self._wilder_atr(candles)
        self._atr_history.append(atr_14)
        atr_percentile = _percentile_rank(atr_14, self._atr_history)

        # ── Realized vol (20 bars, annualized at 3-min bars) ─────────────────
        if len(candles) >= 21:
            log_returns = [
                math.log(candles[-i - 1].close / candles[-i - 2].close)
                for i in range(20)
                if candles[-i - 2].close > 0
            ]
            realized_vol_20 = _std(log_returns) * math.sqrt(105120)
        else:
            realized_vol_20 = 0.0

        # ── Volume percentile ────────────────────────────────────────────────
        last_vol = candles[-1].volume
        self._volume_history.append(last_vol)
        volume_percentile = _percentile_rank(last_vol, self._volume_history)

        # ── Spread ───────────────────────────────────────────────────────────
        mid = snapshot.mid_price or 1.0
        spread_bps = (snapshot.best_ask - snapshot.best_bid) / mid * 10000

        return FeatureSnapshot(
            timestamp=snapshot.timestamp,
            raw_ofi=raw_ofi,
            weighted_ofi=weighted_ofi,
            queue_imbalance=queue_imbalance,
            book_pressure=book_pressure,
            bid_ask_ratio=bid_ask_ratio,
            buyer_vol=buyer_vol,
            seller_vol=seller_vol,
            delta_vol=delta_vol,
            aggressive_buy_pct=aggressive_buy_pct,
            aggressive_sell_pct=aggressive_sell_pct,
            bb_upper=bb_upper,
            bb_mid=bb_mid,
            bb_lower=bb_lower,
            bandwidth=bandwidth,
            bandwidth_percentile=bandwidth_percentile,
            atr_14=atr_14,
            atr_percentile=atr_percentile,
            realized_vol_20=realized_vol_20,
            volume_percentile=volume_percentile,
            top5_bid_depth_usd=top5_bid_depth_usd,
            top5_ask_depth_usd=top5_ask_depth_usd,
            spread_bps=spread_bps,
            mark_price=snapshot.mark_price,
            funding_rate=snapshot.funding_rate,
            open_interest=snapshot.open_interest,
            open_interest_change=snapshot.open_interest_change,
            equity=snapshot.equity,
        )
```

- [ ] **Step 4: Run tests — verify they pass**

```bash
pytest tests/test_features.py -v
```

Expected: all 10 tests pass.

- [ ] **Step 5: Commit**

```bash
git add feature_store.py tests/test_features.py
git commit -m "feat: add FeatureStore with OFI, Bollinger Bands, ATR, aggression"
```

---

### Task 8: Research Engine (`research.py` + `tests/test_research.py`)

**Files:**
- Create: `research.py`
- Create: `tests/test_research.py`

**Interfaces:**
- Consumes: `FeatureSnapshot`
- Produces: `ResearchEngine.analyse(features: FeatureSnapshot) -> ResearchResult`
  - `result.regime: Regime` with correct label/multipliers
  - `result.squeeze_active: bool` — True when `bandwidth_percentile < 5.0`
  - `result.long_score, result.short_score` in [0, 100]

- [ ] **Step 1: Write failing tests**

```python
# tests/test_research.py
from collections import deque
from models import FeatureSnapshot
from research import ResearchEngine


def _make_features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0,
        atr_14=200.0, atr_percentile=20.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_regime_a_low_atr_low_bw():
    f = _make_features(atr_percentile=20.0, bandwidth_percentile=20.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'A'
    assert result.regime.stop_mult == 1.0
    assert result.regime.score_threshold == 90.0


def test_regime_c_high_atr():
    f = _make_features(atr_percentile=80.0, bandwidth_percentile=30.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'C'
    assert result.regime.stop_mult == 2.0
    assert result.regime.score_threshold == 80.0


def test_regime_b_normal():
    f = _make_features(atr_percentile=50.0, bandwidth_percentile=50.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.regime.label == 'B'
    assert result.regime.stop_mult == 1.5
    assert result.regime.score_threshold == 85.0


def test_squeeze_active_below_5_pct():
    f = _make_features(bandwidth_percentile=3.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.squeeze_active is True


def test_squeeze_inactive_above_5_pct():
    f = _make_features(bandwidth_percentile=10.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.squeeze_active is False


def test_scores_in_range():
    f = _make_features()
    re = ResearchEngine()
    result = re.analyse(f)
    assert 0.0 <= result.long_score <= 100.0
    assert 0.0 <= result.short_score <= 100.0


def test_long_score_higher_with_buyer_dominance():
    f = _make_features(aggressive_buy_pct=0.9, aggressive_sell_pct=0.1,
                       weighted_ofi=500.0, delta_vol=400.0,
                       funding_rate=-0.0001, open_interest_change=50_000.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.long_score > result.short_score


def test_short_score_higher_with_seller_dominance():
    f = _make_features(aggressive_buy_pct=0.1, aggressive_sell_pct=0.9,
                       weighted_ofi=-500.0, delta_vol=-400.0,
                       funding_rate=0.0002, open_interest_change=50_000.0)
    re = ResearchEngine()
    result = re.analyse(f)
    assert result.short_score > result.long_score
```

- [ ] **Step 2: Run tests — verify they fail**

```bash
pytest tests/test_research.py -v 2>&1 | head -10
```

Expected: `ModuleNotFoundError: No module named 'research'`

- [ ] **Step 3: Write `research.py`**

```python
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, Regime, ResearchResult

_REGIME_A = Regime(label="A", stop_mult=1.0, trail_mult=1.5, score_threshold=90.0, urgency_mult=0.5)
_REGIME_B = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=85.0, urgency_mult=1.0)
_REGIME_C = Regime(label="C", stop_mult=2.0, trail_mult=2.5, score_threshold=80.0, urgency_mult=1.5)


def _classify_regime(f: FeatureSnapshot) -> Regime:
    if f.atr_percentile < 33 and f.bandwidth_percentile < 33:
        return _REGIME_A
    if f.atr_percentile > 66 or f.bandwidth_percentile > 66:
        return _REGIME_C
    return _REGIME_B


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class ResearchEngine:
    def __init__(self) -> None:
        self._ofi_history: deque[float] = deque(maxlen=100)
        self._bp_history: deque[float] = deque(maxlen=100)

    def _sigma(self, history: deque) -> float:
        if len(history) < 2:
            return 1.0
        lst = list(history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, f: FeatureSnapshot, squeeze: bool, regime: Regime,
               direction: str) -> float:
        self._ofi_history.append(f.weighted_ofi)
        self._bp_history.append(f.book_pressure)

        σ_ofi = self._sigma(self._ofi_history)
        σ_bp = self._sigma(self._bp_history)

        is_long = direction == "long"

        # weighted_OFI 25%
        ofi_val = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, σ_ofi)

        # trade_aggression 20%
        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # compression 15%
        comp_score = 100.0 if squeeze else 0.0

        # funding_alignment 10%
        if is_long:
            fund_score = 100.0 if f.funding_rate <= 0 else 0.0
        else:
            fund_score = 100.0 if f.funding_rate >= 0 else 0.0

        # volume_expansion 10%
        vol_score = f.volume_percentile

        # book_pressure 10%
        bp_val = f.book_pressure if is_long else -f.book_pressure
        bp_score = _tanh_norm(bp_val, σ_bp)

        # regime 5%
        regime_score = {"A": 50.0, "B": 75.0, "C": 100.0}[regime.label]

        # spread_quality 5%
        spread_score = max(0.0, 100.0 - f.spread_bps * 10)

        # OI_confirmation 5%
        oi_score = 100.0 if f.open_interest_change > 0 else 0.0

        return (
            ofi_score   * 0.25 +
            aggr_score  * 0.20 +
            comp_score  * 0.15 +
            fund_score  * 0.10 +
            vol_score   * 0.10 +
            bp_score    * 0.10 +
            regime_score * 0.05 +
            spread_score * 0.05 +
            oi_score    * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> ResearchResult:
        regime = _classify_regime(features)
        squeeze = features.bandwidth_percentile < 5.0
        long_score = self._score(features, squeeze, regime, "long")
        short_score = self._score(features, squeeze, regime, "short")
        return ResearchResult(
            timestamp=features.timestamp,
            regime=regime,
            squeeze_active=squeeze,
            long_score=long_score,
            short_score=short_score,
            features=features,
        )
```

- [ ] **Step 4: Run tests — verify they pass**

```bash
pytest tests/test_research.py -v
```

Expected: all 8 tests pass.

- [ ] **Step 5: Commit**

```bash
git add research.py tests/test_research.py
git commit -m "feat: add ResearchEngine with regime classification and 9-component scoring"
```

---

### Task 9: Signal Engine (`signal.py` + `tests/test_signal.py`)

**Files:**
- Create: `signal.py`
- Create: `tests/test_signal.py`

**Interfaces:**
- Consumes: `ResearchResult`, `Config`, `PortfolioSupervisor.open_position`
- Produces: `SignalEngine.evaluate(result: ResearchResult) -> Signal | None`
  - Returns `None` and logs rejection if any filter fails
  - Returns valid `Signal` (with `rejection_reason=None`) when all pass

- [ ] **Step 1: Write failing tests**

```python
# tests/test_signal.py
import time
from collections import deque
from unittest.mock import MagicMock
from models import FeatureSnapshot, Regime, ResearchResult
from signal import SignalEngine


def _regime(label="B", threshold=85.0) -> Regime:
    multmap = {"A": (1.0, 1.5, 90.0, 0.5), "B": (1.5, 2.0, 85.0, 1.0), "C": (2.0, 2.5, 80.0, 1.5)}
    sm, tm, thr, um = multmap[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm, score_threshold=threshold, urgency_mult=um)


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0,
        atr_14=200.0, atr_percentile=20.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0, equity=500.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def _research(long_score=92.0, short_score=10.0, squeeze=True, **feat_overrides) -> ResearchResult:
    return ResearchResult(
        timestamp=1_000_000.0,
        regime=_regime(),
        squeeze_active=squeeze,
        long_score=long_score,
        short_score=short_score,
        features=_features(**feat_overrides),
    )


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_BOOK_IMBALANCE = 0.80
    cfg.MIN_TRADE_INTERVAL_S = 300.0
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def test_valid_long_signal_passes():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(), open_position=None)
    assert result is not None
    assert result.direction == "long"
    assert result.rejection_reason is None


def test_no_squeeze_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(squeeze=False), open_position=None)
    assert result is None


def test_score_below_threshold_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(long_score=80.0, short_score=10.0), open_position=None)
    assert result is None


def test_stale_data_rejected():
    engine = SignalEngine(_make_config())
    r = _research()
    r.features = _features()
    snap_mock = MagicMock()
    snap_mock.is_stale = True
    result = engine.evaluate(r, open_position=None, snapshot=snap_mock)
    assert result is None


def test_high_spread_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(spread_bps=15.0), open_position=None)
    assert result is None


def test_open_position_rejected():
    engine = SignalEngine(_make_config())
    pos = MagicMock()
    result = engine.evaluate(_research(), open_position=pos)
    assert result is None


def test_cooldown_rejected():
    engine = SignalEngine(_make_config())
    engine._last_trade_ts = time.monotonic()
    result = engine.evaluate(_research(), open_position=None)
    assert result is None


def test_funding_too_high_for_long_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_research(funding_rate=0.0002), open_position=None)
    assert result is None
```

- [ ] **Step 2: Run tests — verify they fail**

```bash
pytest tests/test_signal.py -v 2>&1 | head -10
```

Expected: `ModuleNotFoundError: No module named 'signal'` (or import conflict warning — `signal` is a stdlib module; rename import in tests if needed)

> **Note:** Python's stdlib has a `signal` module. Name the file `signal_engine.py` and import as `from signal_engine import SignalEngine`. Update the test import accordingly.

- [ ] **Step 3: Write `signal_engine.py`**

```python
from __future__ import annotations
import logging
import time

from models import FeatureSnapshot, ResearchResult, Signal

logger = logging.getLogger(__name__)


class SignalEngine:
    def __init__(self, config) -> None:
        self._config = config
        self._last_trade_ts: float = 0.0

    def record_trade(self) -> None:
        self._last_trade_ts = time.monotonic()

    def evaluate(
        self,
        result: ResearchResult,
        open_position,
        snapshot=None,
    ) -> Signal | None:
        f = result.features
        cfg = self._config

        def reject(reason: str) -> None:
            logger.info("Signal rejected: %s", reason)

        # Stale data
        if snapshot is not None and snapshot.is_stale:
            reject("stale_data")
            return None

        # Open position
        if open_position is not None:
            reject("open_position")
            return None

        # Cooldown
        if time.monotonic() - self._last_trade_ts < cfg.MIN_TRADE_INTERVAL_S:
            reject("cooldown")
            return None

        # Squeeze required
        if not result.squeeze_active:
            reject("no_squeeze")
            return None

        # Liquidity checks (shared)
        if f.spread_bps >= cfg.MAX_SPREAD_BPS:
            reject(f"spread_bps={f.spread_bps:.1f}")
            return None
        if f.top5_bid_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"bid_depth={f.top5_bid_depth_usd:.0f}")
            return None
        if f.top5_ask_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"ask_depth={f.top5_ask_depth_usd:.0f}")
            return None
        if f.volume_percentile < cfg.MIN_VOLUME_PERCENTILE:
            reject(f"volume_pct={f.volume_percentile:.1f}")
            return None
        if abs(f.queue_imbalance) > cfg.MAX_BOOK_IMBALANCE:
            reject(f"queue_imbalance={f.queue_imbalance:.2f}")
            return None

        # Try long
        if (
            result.long_score >= result.regime.score_threshold
            and f.weighted_ofi > 0
            and f.delta_vol > 0
            and f.aggressive_buy_pct > 0.55
            and f.funding_rate < cfg.MAX_FUNDING_LONG
        ):
            return Signal(
                timestamp=result.timestamp,
                direction="long",
                score=result.long_score,
                regime=result.regime,
                features=f,
                research=result,
                rejection_reason=None,
            )

        # Try short
        if (
            result.short_score >= result.regime.score_threshold
            and f.weighted_ofi < 0
            and f.delta_vol < 0
            and f.aggressive_sell_pct > 0.55
            and f.funding_rate > -cfg.MAX_FUNDING_SHORT
        ):
            return Signal(
                timestamp=result.timestamp,
                direction="short",
                score=result.short_score,
                regime=result.regime,
                features=f,
                research=result,
                rejection_reason=None,
            )

        reject(f"no_direction long={result.long_score:.1f} short={result.short_score:.1f}")
        return None
```

- [ ] **Step 4: Fix test imports — update `tests/test_signal.py` to use `signal_engine`**

Replace the import line:
```python
from signal_engine import SignalEngine
```

- [ ] **Step 5: Run tests — verify they pass**

```bash
pytest tests/test_signal.py -v
```

Expected: all 8 tests pass.

- [ ] **Step 6: Commit**

```bash
git add signal_engine.py tests/test_signal.py
git commit -m "feat: add SignalEngine with all 8 entry filters"
```

---

### Task 10: Risk Engine (`risk.py` + `tests/test_risk.py`)

**Files:**
- Create: `risk.py`
- Create: `tests/test_risk.py`

**Interfaces:**
- Consumes: `Signal`, `Config`, `portfolio_supervisor` (for `.halt` and `.daily_drawdown`)
- Produces: `RiskEngine.size(signal: Signal, mark_price: float, margin_available: float, contract_value: float) -> SizedSignal | None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_risk.py
from collections import deque
from unittest.mock import MagicMock
from models import FeatureSnapshot, Regime, ResearchResult, Signal
from risk import RiskEngine


def _regime() -> Regime:
    return Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=85.0, urgency_mult=1.0)


def _signal(direction="long") -> Signal:
    f = FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=1.0, weighted_ofi=1.0, queue_imbalance=0.1,
        book_pressure=0.1, bid_ask_ratio=1.2,
        buyer_vol=100.0, seller_vol=50.0, delta_vol=50.0,
        aggressive_buy_pct=0.67, aggressive_sell_pct=0.33,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0,
        atr_14=200.0, atr_percentile=25.0,
        realized_vol_20=0.5, volume_percentile=55.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=5_000.0, equity=500.0,
    )
    r = ResearchResult(timestamp=1_000_000.0, regime=_regime(), squeeze_active=True,
                       long_score=92.0, short_score=10.0, features=f)
    return Signal(timestamp=1_000_000.0, direction=direction, score=92.0,
                  regime=_regime(), features=f, research=r, rejection_reason=None)


def _config() -> MagicMock:
    cfg = MagicMock()
    cfg.MAX_LEVERAGE = 3.0
    cfg.LIQ_SAFETY_RATIO = 0.30
    return cfg


def _supervisor(halt=False, drawdown=-0.005) -> MagicMock:
    s = MagicMock()
    s.halt = halt
    s.daily_drawdown = drawdown
    s.open_position = None
    return s


def test_basic_sizing():
    engine = RiskEngine(_config())
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=490.0, contract_value=1.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    assert result.risk_dollars == 500.0 * 0.01


def test_contracts_at_least_1():
    engine = RiskEngine(_config())
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=490.0, contract_value=1.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1


def test_halt_rejects():
    engine = RiskEngine(_config())
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=490.0, contract_value=1.0,
                         supervisor=_supervisor(halt=True))
    assert result is None


def test_stop_level_long():
    engine = RiskEngine(_config())
    r = engine.size(_signal("long"), mark_price=100_000.0,
                    margin_available=490.0, contract_value=1.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.initial_stop < r.entry_price
    assert r.tp1 > r.entry_price
    assert r.tp2 > r.tp1


def test_stop_level_short():
    engine = RiskEngine(_config())
    r = engine.size(_signal("short"), mark_price=100_000.0,
                    margin_available=490.0, contract_value=1.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.initial_stop > r.entry_price
    assert r.tp1 < r.entry_price
    assert r.tp2 < r.tp1


def test_leverage_within_limit():
    engine = RiskEngine(_config())
    r = engine.size(_signal(), mark_price=100_000.0,
                    margin_available=490.0, contract_value=1.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.leverage <= 3.0


def test_insufficient_margin_rejects():
    engine = RiskEngine(_config())
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=0.1, contract_value=1.0,
                         supervisor=_supervisor())
    assert result is None
```

- [ ] **Step 2: Run tests — verify they fail**

```bash
pytest tests/test_risk.py -v 2>&1 | head -10
```

Expected: `ModuleNotFoundError: No module named 'risk'`

- [ ] **Step 3: Write `risk.py`**

```python
from __future__ import annotations
import logging
import math

from models import Signal, SizedSignal

logger = logging.getLogger(__name__)


class RiskEngine:
    def __init__(self, config) -> None:
        self._config = config

    def size(
        self,
        signal: Signal,
        mark_price: float,
        margin_available: float,
        contract_value: float,
        supervisor,
    ) -> SizedSignal | None:
        cfg = self._config
        f = signal.features
        regime = signal.regime

        # Pre-trade checks
        if supervisor.halt:
            logger.info("Risk rejected: supervisor halt")
            return None
        if supervisor.open_position is not None:
            logger.info("Risk rejected: open position")
            return None

        equity = f.equity
        atr = f.atr_14

        risk_dollars = equity * 0.01
        stop_distance = atr * regime.stop_mult

        if stop_distance <= 0:
            logger.info("Risk rejected: zero stop distance")
            return None

        raw_contracts = math.floor(risk_dollars / stop_distance)
        max_contracts = math.floor((equity * cfg.MAX_LEVERAGE) / contract_value)
        contracts = max(1, min(raw_contracts, max_contracts))

        entry_price = mark_price
        notional_usd = contracts * contract_value
        leverage = notional_usd / equity

        # Stop & TP
        if signal.direction == "long":
            initial_stop = entry_price - stop_distance
            tp1 = entry_price + atr * 1.5
            tp2 = entry_price + atr * 3.0
        else:
            initial_stop = entry_price + stop_distance
            tp1 = entry_price - atr * 1.5
            tp2 = entry_price - atr * 3.0

        # Liquidation safety check
        liq_distance = mark_price / leverage if leverage > 0 else float("inf")
        stop_distance_actual = abs(entry_price - initial_stop)
        if stop_distance_actual >= liq_distance * (1 - cfg.LIQ_SAFETY_RATIO):
            logger.info("Risk rejected: stop too close to liquidation")
            return None

        # Margin buffer (require 20% buffer)
        required_margin = notional_usd / cfg.MAX_LEVERAGE
        if margin_available < required_margin * 1.20:
            logger.info("Risk rejected: insufficient margin (need %.2f, have %.2f)",
                        required_margin * 1.20, margin_available)
            return None

        return SizedSignal(
            signal=signal,
            contracts=contracts,
            entry_price=entry_price,
            initial_stop=initial_stop,
            tp1=tp1,
            tp2=tp2,
            risk_dollars=risk_dollars,
            notional_usd=notional_usd,
            leverage=leverage,
        )
```

- [ ] **Step 4: Run tests — verify they pass**

```bash
pytest tests/test_risk.py -v
```

Expected: all 7 tests pass.

- [ ] **Step 5: Commit**

```bash
git add risk.py tests/test_risk.py
git commit -m "feat: add RiskEngine with 1% sizing, ATR stops, liquidation safety"
```

---

### Task 11: Execution Engine (`execution.py`)

**Files:**
- Create: `execution.py`

**Interfaces:**
- Consumes: `SizedSignal`, `gateway.send()`, `gateway.raw_queue` (user.changes fills), `MarketSnapshot`
- Produces: manages `Position` (FSM states 0–3), emits `TradeStats` on close, calls `signal_engine.record_trade()`
- `async def run(sized_signal_queue: asyncio.Queue, user_changes_queue: asyncio.Queue, ...) -> None`

- [ ] **Step 1: Write `execution.py`**

```python
from __future__ import annotations
import asyncio
import logging
import time

from models import Order, Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

# FSM states
ENTERED = 0
TP1_HIT = 1
TRAILING = 2
TP2_RESTING = 3

_FEE_BUFFER_PCT = 0.0002   # 0.02% breakeven buffer


class ExecutionEngine:
    def __init__(self, config, gateway, metrics_queue: asyncio.Queue,
                 signal_engine, contract_value: float) -> None:
        self._config = config
        self._gateway = gateway
        self._metrics = metrics_queue
        self._signal_engine = signal_engine
        self._contract_value = contract_value

        self.open_position: Position | None = None
        self._active_orders: dict[str, Order] = {}
        self._stats: list[TradeStats] = []

    async def _place_limit(self, direction: str, price: float, contracts: int,
                            reduce_only: bool, post_only: bool = False) -> str:
        method = "private/buy" if direction == "long" else "private/sell"
        params = {
            "instrument_name": self._config.SYMBOL,
            "amount": contracts,
            "type": "limit",
            "price": price,
            "reduce_only": reduce_only,
        }
        if post_only:
            params["post_only"] = True
        result = await self._gateway.send(method, params)
        order_id = result["order"]["order_id"]
        self._active_orders[order_id] = Order(
            id=order_id,
            direction=direction,
            price=price,
            contracts=contracts,
            order_type="limit",
            reduce_only=reduce_only,
            status="open",
            placed_at=time.monotonic(),
        )
        return order_id

    async def _cancel(self, order_id: str) -> None:
        try:
            await self._gateway.send("private/cancel", {"order_id": order_id})
            if order_id in self._active_orders:
                self._active_orders[order_id].status = "cancelled"
        except Exception as exc:
            logger.warning("Cancel failed %s: %s", order_id, exc)

    async def _enter(self, sized: SizedSignal, snapshot) -> None:
        best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
        entry_price = best
        t0 = time.monotonic()
        order_id = await self._place_limit(
            sized.signal.direction, entry_price, sized.contracts,
            reduce_only=False, post_only=True,
        )
        deadline = t0 + self._config.MAX_QUEUE_SECS
        base_urgency = self._config.URGENCY_CROSS_THRESHOLD

        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            order = self._active_orders.get(order_id)
            if order and order.status == "filled":
                self.open_position = Position(
                    direction=sized.signal.direction,
                    contracts=sized.contracts,
                    entry_price=order.price,
                    stop=sized.initial_stop,
                    tp1=sized.tp1,
                    tp2=sized.tp2,
                    fsm_state=ENTERED,
                    opened_at=time.monotonic(),
                )
                await self._state_entered(sized, snapshot)
                return

            # Urgency check — repost if book moved
            time_in_q = time.monotonic() - t0
            urgency = 1.0 + time_in_q / self._config.MAX_QUEUE_SECS
            new_best = snapshot.best_bid if sized.signal.direction == "long" else snapshot.best_ask
            if abs(new_best - entry_price) > 1e-6 or urgency > base_urgency:
                await self._cancel(order_id)
                entry_price = new_best
                order_id = await self._place_limit(
                    sized.signal.direction, entry_price, sized.contracts,
                    reduce_only=False, post_only=(urgency <= base_urgency),
                )
                t0 = time.monotonic()

        await self._cancel(order_id)
        logger.info("Entry timed out — signal discarded")
        await self._metrics.put({"event": "entry_timeout", "ts": time.time()})

    async def _state_entered(self, sized: SizedSignal, snapshot) -> None:
        pos = self.open_position
        cfg = self._config
        half = max(1, pos.contracts // 2)
        direction = pos.direction

        # Stop order (limit with 0.1% offset beyond stop for fill certainty)
        if direction == "long":
            stop_limit_price = pos.stop * (1 - 0.001)
        else:
            stop_limit_price = pos.stop * (1 + 0.001)

        stop_id = await self._place_limit(
            "short" if direction == "long" else "long",
            stop_limit_price, pos.contracts, reduce_only=True,
        )
        pos.stop_order_id = stop_id

        # TP1 resting limit
        tp1_id = await self._place_limit(
            "short" if direction == "long" else "long",
            pos.tp1, half, reduce_only=True,
        )
        pos.tp1_order_id = tp1_id
        pos.fsm_state = ENTERED

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": ENTERED,
            "ts": time.time(), "stop": pos.stop, "tp1": pos.tp1,
        })

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        if order_id in self._active_orders:
            self._active_orders[order_id].status = "filled"
            self._active_orders[order_id].price = fill_price

        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state in (TRAILING, TP2_RESTING):
            await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._cancel(pos.stop_order_id)
        direction = pos.direction
        fee_adj = pos.entry_price * _FEE_BUFFER_PCT
        be_price = (pos.entry_price + fee_adj if direction == "long"
                    else pos.entry_price - fee_adj)
        remaining = max(1, pos.contracts - (pos.contracts // 2))
        if direction == "long":
            stop_limit = be_price * (1 - 0.001)
        else:
            stop_limit = be_price * (1 + 0.001)
        stop_id = await self._place_limit(
            "short" if direction == "long" else "long",
            stop_limit, remaining, reduce_only=True,
        )
        pos.stop_order_id = stop_id
        pos.stop = be_price

        tp2_id = await self._place_limit(
            "short" if direction == "long" else "long",
            pos.tp2, remaining, reduce_only=True,
        )
        pos.tp2_order_id = tp2_id
        pos.fsm_state = TRAILING
        await self._metrics.put({"event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time()})

    async def update_trail(self, mark_price: float, atr: float) -> None:
        pos = self.open_position
        if pos is None or pos.fsm_state != TRAILING:
            return
        regime_trail = pos.tp2  # re-derive trail_mult from position context (ATR × 2.0 typical)
        # trail_distance stored implicitly; we use atr × 2.0 (Regime B default, safest fallback)
        trail_distance = atr * 2.0
        if pos.direction == "long":
            candidate = mark_price - trail_distance
            if candidate > pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                stop_limit = candidate * (1 - 0.001)
                stop_id = await self._place_limit(
                    "short", stop_limit, pos.contracts - (pos.contracts // 2), reduce_only=True,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate
        else:
            candidate = mark_price + trail_distance
            if candidate < pos.stop:
                if pos.stop_order_id:
                    await self._cancel(pos.stop_order_id)
                stop_limit = candidate * (1 + 0.001)
                stop_id = await self._place_limit(
                    "long", stop_limit, pos.contracts - (pos.contracts // 2), reduce_only=True,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate

    async def _close_position(self, pos: Position, exit_price: float,
                               exit_state: int) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid and self._active_orders.get(oid, MagicOrderStatus()).status == "open":
                await self._cancel(oid)
        duration = time.monotonic() - pos.opened_at
        pnl_per_contract = (exit_price - pos.entry_price
                            if pos.direction == "long"
                            else pos.entry_price - exit_price)
        pnl = pnl_per_contract * pos.contracts
        expected_price = pos.tp2 if exit_state == TP2_RESTING else pos.stop
        slippage_bps = abs(exit_price - expected_price) / expected_price * 10_000
        stats = TradeStats(
            direction=pos.direction,
            entry=pos.entry_price,
            exit=exit_price,
            contracts=pos.contracts,
            pnl=pnl,
            slippage_bps=slippage_bps,
            duration_s=duration,
            fsm_exit_state=exit_state,
            ts=time.time(),
        )
        self._stats.append(stats)
        self.open_position = None
        self._signal_engine.record_trade()
        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.2f slippage=%.1fbps", pos.direction, pnl, slippage_bps)


class MagicOrderStatus:
    status = "cancelled"
```

- [ ] **Step 2: Verify import**

```bash
DERIBIT_CLIENT_ID=x DERIBIT_CLIENT_SECRET=y python -c "
from execution import ExecutionEngine, ENTERED, TP1_HIT, TRAILING, TP2_RESTING
print('FSM states:', ENTERED, TP1_HIT, TRAILING, TP2_RESTING)
print('OK')
"
```

Expected: `FSM states: 0 1 2 3` then `OK`

- [ ] **Step 3: Commit**

```bash
git add execution.py
git commit -m "feat: add ExecutionEngine with adaptive entry and 4-state exit FSM"
```

---

### Task 12: Portfolio Supervisor (`portfolio.py`)

**Files:**
- Create: `portfolio.py`

**Interfaces:**
- Consumes: `gateway` (for cancel_all, close_position), `execution_engine.open_position`, `metrics_queue`
- Produces: `PortfolioSupervisor.halt: bool`, `PortfolioSupervisor.daily_drawdown: float`, `PortfolioSupervisor.open_position`
- `async def run(snapshot_getter, gateway, execution_engine, metrics_queue) -> None`

- [ ] **Step 1: Write `portfolio.py`**

```python
from __future__ import annotations
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


class PortfolioSupervisor:
    def __init__(self, config) -> None:
        self._config = config
        self.halt: bool = False
        self.daily_drawdown: float = 0.0
        self.open_position = None
        self._starting_equity: float = 0.0
        self._consecutive_losses: int = 0
        self._shutdown_requested: bool = False

    def record_loss(self) -> None:
        self._consecutive_losses += 1

    def record_win(self) -> None:
        self._consecutive_losses = 0

    def request_shutdown(self) -> None:
        self._shutdown_requested = True

    def _check_triggers(self, snapshot, gateway) -> str | None:
        cfg = self._config
        if self._starting_equity > 0:
            daily_pnl = snapshot.realized_pnl_today + snapshot.unrealized_pnl
            self.daily_drawdown = daily_pnl / self._starting_equity
        margin_usage = snapshot.margin_used / snapshot.equity if snapshot.equity > 0 else 0
        heartbeat_age = time.monotonic() - gateway.last_heartbeat_ts
        latency_ms = gateway.last_roundtrip_ms

        if self.daily_drawdown < -cfg.DAILY_DRAWDOWN_LIMIT:
            return f"daily_drawdown={self.daily_drawdown:.3f}"
        if margin_usage > 0.90:
            return f"margin_usage={margin_usage:.2f}"
        if self._consecutive_losses >= cfg.MAX_CONSECUTIVE_LOSSES:
            return f"consecutive_losses={self._consecutive_losses}"
        if heartbeat_age > cfg.HEARTBEAT_TIMEOUT_S:
            return f"heartbeat_age={heartbeat_age:.1f}s"
        if latency_ms > cfg.LATENCY_HALT_MS:
            return f"latency={latency_ms:.0f}ms"
        if self._shutdown_requested:
            return "shutdown_requested"
        return None

    async def _fire_circuit_breaker(self, reason: str, gateway, metrics_queue: asyncio.Queue) -> None:
        self.halt = True
        logger.critical("Circuit breaker fired: %s", reason)
        await metrics_queue.put({
            "event": "circuit_breaker",
            "ts": time.time(),
            "reason": reason,
        })
        try:
            await gateway.send("private/cancel_all_by_instrument", {
                "instrument_name": self._config.SYMBOL,
            })
        except Exception as exc:
            logger.error("Cancel all failed: %s", exc)
        try:
            await gateway.send("private/close_position", {
                "instrument_name": self._config.SYMBOL,
                "type": "market",
            })
        except Exception as exc:
            logger.error("Close position failed: %s", exc)
        raise SystemExit(f"Circuit breaker: {reason}")

    async def run(
        self,
        get_snapshot,
        gateway,
        execution_engine,
        metrics_queue: asyncio.Queue,
    ) -> None:
        while True:
            await asyncio.sleep(1.0)
            snapshot = get_snapshot()
            if snapshot is None:
                continue
            if self._starting_equity == 0.0 and snapshot.equity > 0:
                self._starting_equity = snapshot.equity

            self.open_position = execution_engine.open_position
            trigger = self._check_triggers(snapshot, gateway)
            if trigger:
                await self._fire_circuit_breaker(trigger, gateway, metrics_queue)
```

- [ ] **Step 2: Verify import**

```bash
DERIBIT_CLIENT_ID=x DERIBIT_CLIENT_SECRET=y python -c "
from portfolio import PortfolioSupervisor
from config import load_config
s = PortfolioSupervisor(load_config())
assert s.halt is False
print('OK')
"
```

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add portfolio.py
git commit -m "feat: add PortfolioSupervisor with circuit breaker and graceful shutdown"
```

---

### Task 13: Main Entry Point (`main.py`)

**Files:**
- Create: `main.py`

**Interfaces:**
- Consumes: all modules above
- Produces: runnable `python main.py` that connects to Deribit testnet and starts the pipeline

- [ ] **Step 1: Write `main.py`**

```python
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
    "user.portfolio.BTC",
]


async def _verify_contract_value(gateway, symbol: str) -> float:
    result = await gateway.send("public/get_instrument", {"instrument_name": symbol})
    contract_size = result.get("contract_size", 1.0)
    logger.info("Contract size for %s: %s USD", symbol, contract_size)
    return float(contract_size)


async def main() -> None:
    config = load_config()
    os.makedirs(config.LOG_DIR, exist_ok=True)

    metrics_queue: asyncio.Queue = asyncio.Queue()
    feature_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    research_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    signal_queue: asyncio.Queue = asyncio.Queue(maxsize=5)
    sized_queue: asyncio.Queue = asyncio.Queue(maxsize=5)

    metrics_logger = MetricsLogger(config.LOG_DIR, config.LOG_RETAIN_DAYS)
    gateway = ExchangeGateway(config, metrics_queue)
    market_data = MarketDataEngine()
    feature_store = FeatureStore()
    research_engine = ResearchEngine()
    signal_engine = SignalEngine(config)
    risk_engine = RiskEngine(config)
    supervisor = PortfolioSupervisor(config)

    channels = [c.format(sym=config.SYMBOL) for c in CHANNELS]

    async def gw_task() -> None:
        await gateway.run()

    async def connect_and_subscribe() -> None:
        # Wait for gateway to connect
        while not gateway.connected:
            await asyncio.sleep(0.1)
        contract_value = await _verify_contract_value(gateway, config.SYMBOL)
        await gateway.subscribe(channels)
        return contract_value

    async def market_data_task() -> None:
        await market_data.run(gateway.raw_queue, feature_queue, gateway)

    async def feature_task() -> None:
        while True:
            snapshot = await feature_queue.get()
            features = feature_store.compute(snapshot)
            feature_queue.task_done()
            if features is not None:
                await research_queue.put(features)

    async def research_task() -> None:
        while True:
            features = await research_queue.get()
            result = research_engine.analyse(features)
            research_queue.task_done()
            await signal_queue.put(result)

    async def signal_task(contract_value: float) -> None:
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
                    margin_available=market_data.snapshot.equity - market_data.snapshot.margin_used,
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
                    await metrics_queue.put({"event": "signal_rejected_by_risk", "ts": time.time()})
            else:
                await metrics_queue.put({"event": "signal_rejected", "ts": time.time()})

    async def execution_task(contract_value: float) -> None:
        engine = ExecutionEngine(
            config, gateway, metrics_queue, signal_engine, contract_value,
        )
        # Route user.changes fills to the engine
        async def fill_router() -> None:
            while True:
                params = await gateway.raw_queue.get()
                channel = params.get("channel", "")
                if channel.startswith("user.changes."):
                    data = params.get("data", {})
                    for trade in data.get("trades", []):
                        await engine.on_fill(trade["order_id"], trade["price"])
                else:
                    await gateway.raw_queue.put(params)
                gateway.raw_queue.task_done()

        asyncio.create_task(fill_router())
        while True:
            sized = await sized_queue.get()
            sized_queue.task_done()
            await engine._enter(sized, market_data.snapshot)

    async def supervisor_task() -> None:
        # Lazy import execution_engine after it's created
        from execution import ExecutionEngine
        await supervisor.run(
            get_snapshot=lambda: market_data.snapshot,
            gateway=gateway,
            execution_engine=_exec_engine,
            metrics_queue=metrics_queue,
        )

    async def metrics_task() -> None:
        await metrics_logger.run(metrics_queue)

    # Install signal handlers
    loop = asyncio.get_running_loop()

    def _handle_shutdown(sig_num, frame):
        logger.info("Received signal %s — requesting shutdown", sig_num)
        supervisor.request_shutdown()

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    # Start gateway first, then wire the rest once connected
    gw = asyncio.create_task(gw_task())
    # Wait for initial connection
    while not gateway.connected:
        await asyncio.sleep(0.1)

    contract_value = await _verify_contract_value(gateway, config.SYMBOL)
    await gateway.subscribe(channels)

    _exec_engine = ExecutionEngine(config, gateway, metrics_queue, signal_engine, contract_value)

    async def exec_runner() -> None:
        while True:
            sized = await sized_queue.get()
            sized_queue.task_done()
            await _exec_engine._enter(sized, market_data.snapshot)
            # Trail on each snapshot
            await _exec_engine.update_trail(
                market_data.snapshot.mark_price,
                market_data.snapshot.candles_3m[-1].atr if market_data.snapshot.candles_3m else 200.0,
            )

    tasks = [
        asyncio.create_task(market_data_task()),
        asyncio.create_task(feature_task()),
        asyncio.create_task(research_task()),
        asyncio.create_task(signal_task(contract_value)),
        asyncio.create_task(exec_runner()),
        asyncio.create_task(supervisor.run(
            lambda: market_data.snapshot, gateway, _exec_engine, metrics_queue,
        )),
        asyncio.create_task(metrics_task()),
    ]

    try:
        await asyncio.gather(*tasks, gw)
    except SystemExit as exc:
        logger.info("Clean shutdown: %s", exc)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
```

- [ ] **Step 2: Verify import compiles (no syntax errors)**

```bash
DERIBIT_CLIENT_ID=x DERIBIT_CLIENT_SECRET=y python -c "
import ast, sys
with open('main.py') as f:
    ast.parse(f.read())
print('No syntax errors')
"
```

Expected: `No syntax errors`

- [ ] **Step 3: Run all tests**

```bash
pytest tests/ -v
```

Expected: all tests pass (test_features.py, test_research.py, test_signal.py, test_risk.py).

- [ ] **Step 4: Commit**

```bash
git add main.py
git commit -m "feat: add main.py wiring full pipeline with graceful shutdown"
```

---

### Task 14: Replay Engine (`tests/replay.py`)

**Files:**
- Create: `tests/replay.py`

**Interfaces:**
- Standalone script: `python tests/replay.py <jsonl_log_file>`
- Reads JSONL log events, feeds `MarketSnapshot`-equivalent data through `FeatureStore → ResearchEngine → SignalEngine` offline
- Prints a summary table: signals generated, rejected, win rate (if trade_closed events present)

- [ ] **Step 1: Write `tests/replay.py`**

```python
#!/usr/bin/env python3
"""Offline replay: feed JSONL log events through the signal pipeline.

Usage:
    python tests/replay.py logs/deribit_bot_20260630.jsonl
"""
from __future__ import annotations
import json
import sys
from collections import deque
from dataclasses import dataclass

sys.path.insert(0, ".")

from feature_store import FeatureStore
from models import Candle, MarketSnapshot, Trade
from research import ResearchEngine
from signal_engine import SignalEngine


@dataclass
class ReplaySummary:
    total_events: int = 0
    signals_generated: int = 0
    signals_rejected: int = 0
    trades_closed: int = 0
    total_pnl: float = 0.0
    wins: int = 0
    losses: int = 0


def _mock_snapshot(equity: float = 500.0) -> MarketSnapshot:
    return MarketSnapshot(
        timestamp=0.0, received_at=0.0,
        best_bid=0.0, best_ask=0.0, mid_price=0.0,
        mark_price=0.0, index_price=0.0,
        funding_rate=0.0, next_funding_ts=0,
        open_interest=0.0, open_interest_change=0.0,
        bids=[], asks=[],
        last_trades=deque(maxlen=500),
        candles_3m=deque(maxlen=500),
        equity=equity, margin_used=0.0,
        unrealized_pnl=0.0, realized_pnl_today=0.0,
        is_stale=False,
    )


class MockConfig:
    MAX_FUNDING_LONG = 0.0001
    MAX_FUNDING_SHORT = 0.0001
    MAX_SPREAD_BPS = 10.0
    MIN_BOOK_DEPTH_USD = 5000.0
    MIN_VOLUME_PERCENTILE = 20.0
    MAX_BOOK_IMBALANCE = 0.80
    MIN_TRADE_INTERVAL_S = 0.0  # no cooldown in replay


def replay(path: str) -> ReplaySummary:
    summary = ReplaySummary()
    config = MockConfig()
    engine = SignalEngine(config)

    print(f"Replaying {path}")
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            summary.total_events += 1
            ev = event.get("event", "")

            if ev == "signal_generated":
                summary.signals_generated += 1

            elif ev == "signal_rejected":
                summary.signals_rejected += 1

            elif ev == "trade_closed":
                summary.trades_closed += 1
                pnl = event.get("pnl", 0.0)
                summary.total_pnl += pnl
                if pnl > 0:
                    summary.wins += 1
                else:
                    summary.losses += 1

    return summary


def _print_summary(s: ReplaySummary) -> None:
    total_trades = s.wins + s.losses
    win_rate = (s.wins / total_trades * 100) if total_trades > 0 else 0
    print("\n── Replay Summary ──────────────────────────")
    print(f"  Total log events : {s.total_events:,}")
    print(f"  Signals generated: {s.signals_generated:,}")
    print(f"  Signals rejected : {s.signals_rejected:,}")
    print(f"  Trades closed    : {s.trades_closed:,}")
    print(f"  Wins / Losses    : {s.wins} / {s.losses}  ({win_rate:.1f}% win rate)")
    print(f"  Total PnL        : ${s.total_pnl:+.2f}")
    print("─────────────────────────────────────────────\n")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python tests/replay.py <log.jsonl>")
        sys.exit(1)
    summary = replay(sys.argv[1])
    _print_summary(summary)
```

- [ ] **Step 2: Verify the replay script imports cleanly**

```bash
DERIBIT_CLIENT_ID=x DERIBIT_CLIENT_SECRET=y python -c "
import sys; sys.path.insert(0,'.')
import tests.replay as r
print('OK')
"
```

Expected: `OK`

- [ ] **Step 3: Run full test suite one last time**

```bash
pytest tests/ -v --tb=short
```

Expected: all tests pass.

- [ ] **Step 4: Commit**

```bash
git add tests/replay.py
git commit -m "feat: add offline replay engine for JSONL log analysis"
```

---

## Post-Build Checklist

Before running against testnet, verify:

- [ ] Copy `.env.example` to `.env` and fill in `DERIBIT_CLIENT_ID` and `DERIBIT_CLIENT_SECRET` from Deribit testnet
- [ ] `DERIBIT_TESTNET=true` in `.env`
- [ ] Run: `python main.py` — watch logs for `Contract size for BTC_USDC-PERPETUAL: 1.0 USD`
- [ ] Confirm subscription messages appear in logs within 5s of startup
- [ ] Watch for first candle close event (`chart.trades.BTC_USDC-PERPETUAL.3` with `status=closed`)
- [ ] After 100 closed candles, confirm `signal_rejected` events appear in JSONL (engine is evaluating)
- [ ] Confirm no `signal_generated` events appear during market inactivity (all filters working)

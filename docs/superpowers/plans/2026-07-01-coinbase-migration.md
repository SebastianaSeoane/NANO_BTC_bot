# Coinbase Advanced Trade Perpetuals Paper Trading Bot — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Migrate the existing Deribit bot to Coinbase Advanced Trade perpetuals (BTC-PERP-INTX) as a paper trading bot that consumes real market data but simulates all fills in-memory.

**Architecture:** In-place rewrite of exchange-specific layers (gateway, execution) while preserving signal/feature/risk logic. Paper fills detected by comparing open PaperOrder prices against incoming trade events; no real orders ever sent to Coinbase REST API.

**Tech Stack:** Python 3.12+, asyncio, websockets, PyJWT[cryptography], httpx, python-dotenv, pytest

## Global Constraints

- Python 3.12+; asyncio only — no threads
- All inter-component communication via `asyncio.Queue`
- Type hints on every public method
- Dataclasses for all DTOs
- TDD: write failing test first, verify fail, implement, verify pass, commit
- Paper trading: zero real REST API order calls — fills simulated from trade events
- Product ID: `BTC-PERP-INTX`
- WebSocket URL: `wss://advanced-trade-ws.coinbase.com`
- Auth: CDP API keys — JWT signed with ES256
- Candles: subscribe to `ONE_MINUTE` granularity; aggregate every 3 bars → one 3-minute Candle
- Signal score threshold: ≥ 85; risk 1% equity per trade; max leverage 3×
- Daily drawdown limit: 2%; consecutive losses halt at 3; heartbeat timeout 15 s

---

### Task 1: Config + Models

**Files:**
- Modify: `config.py`
- Modify: `models.py`
- Modify: `tests/test_features.py` (fixture update only)
- Modify: `tests/test_research.py` (fixture update only)
- Modify: `tests/test_risk.py` (fixture update only)
- Modify: `tests/test_signal.py` (fixture update only)

**Interfaces:**
- Produces: `Config` with `CDP_KEY_NAME: str`, `CDP_PRIVATE_KEY: str`, `PAPER_BALANCE: float`, `SYMBOL: str = "BTC-PERP-INTX"` (all other fields unchanged)
- Produces: `PaperOrder` dataclass (replaces `Order`); `FeatureSnapshot` gains `vwap: float`, `poc_price: float`
- Produces: module-level constants `WS_URL = "wss://advanced-trade-ws.coinbase.com"` and `REST_URL = "https://api.coinbase.com/api/v3/brokerage"` in `config.py`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_config.py  (new file)
import os, pytest
from unittest.mock import patch

def test_config_loads_cdp_keys():
    env = {
        "CDP_KEY_NAME": "organizations/abc/apiKeys/xyz",
        "CDP_PRIVATE_KEY": "-----BEGIN EC PRIVATE KEY-----\\nfake\\n-----END EC PRIVATE KEY-----",
    }
    with patch.dict(os.environ, env, clear=False):
        from config import load_config
        cfg = load_config()
    assert cfg.CDP_KEY_NAME == "organizations/abc/apiKeys/xyz"
    assert cfg.PAPER_BALANCE == 10000.0
    assert cfg.SYMBOL == "BTC-PERP-INTX"
    assert cfg.MAX_LEVERAGE == 3.0

def test_config_missing_key_raises():
    with patch.dict(os.environ, {}, clear=True):
        import importlib, config as cfg_mod
        importlib.reload(cfg_mod)
        with pytest.raises(KeyError):
            cfg_mod.load_config()

def test_paper_order_defaults():
    from models import PaperOrder
    o = PaperOrder(id="1", direction="long", price=50000.0,
                   contracts=1, order_type="limit", reduce_only=False,
                   post_only=True, status="open", placed_at=1.0)
    assert o.fill_price is None
    assert o.is_maker is True

def test_feature_snapshot_has_vwap_and_poc():
    from models import FeatureSnapshot
    import inspect
    fields = {f.name for f in FeatureSnapshot.__dataclass_fields__.values()}
    assert "vwap" in fields
    assert "poc_price" in fields
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_config.py -v 2>&1 | head -20
```

Expected: ImportError or AttributeError (fields don't exist yet).

- [ ] **Step 3: Rewrite `config.py`**

```python
from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

WS_URL = "wss://advanced-trade-ws.coinbase.com"
REST_URL = "https://api.coinbase.com/api/v3/brokerage"


@dataclass(frozen=True)
class Config:
    CDP_KEY_NAME: str
    CDP_PRIVATE_KEY: str
    SYMBOL: str
    PAPER_BALANCE: float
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
    MARGIN_USAGE_LIMIT: float
    MAX_CONSECUTIVE_LOSSES: int
    HEARTBEAT_TIMEOUT_S: float
    LATENCY_HALT_MS: float
    LOG_DIR: str
    LOG_RETAIN_DAYS: int


def load_config() -> Config:
    return Config(
        CDP_KEY_NAME=os.environ["CDP_KEY_NAME"],
        CDP_PRIVATE_KEY=os.environ["CDP_PRIVATE_KEY"].replace("\\n", "\n"),
        SYMBOL=os.environ.get("SYMBOL", "BTC-PERP-INTX"),
        PAPER_BALANCE=float(os.environ.get("PAPER_BALANCE", "10000.0")),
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
        MARGIN_USAGE_LIMIT=float(os.environ.get("MARGIN_USAGE_LIMIT", "0.90")),
        MAX_CONSECUTIVE_LOSSES=int(os.environ.get("MAX_CONSECUTIVE_LOSSES", "3")),
        HEARTBEAT_TIMEOUT_S=float(os.environ.get("HEARTBEAT_TIMEOUT_S", "15")),
        LATENCY_HALT_MS=float(os.environ.get("LATENCY_HALT_MS", "2000")),
        LOG_DIR=os.environ.get("LOG_DIR", "logs"),
        LOG_RETAIN_DAYS=int(os.environ.get("LOG_RETAIN_DAYS", "30")),
    )
```

- [ ] **Step 4: Update `models.py`**

Replace the `Order` dataclass with `PaperOrder` and add `vwap`/`poc_price` to `FeatureSnapshot`. Full file:

```python
from __future__ import annotations
from dataclasses import dataclass, field
from collections import deque


@dataclass
class Candle:
    ts: int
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
    timestamp: float
    received_at: float
    best_bid: float
    best_ask: float
    mid_price: float
    mark_price: float
    index_price: float
    funding_rate: float
    next_funding_ts: int
    open_interest: float
    open_interest_change: float
    bids: list[tuple[float, float]]
    asks: list[tuple[float, float]]
    last_trades: deque
    candles_3m: deque
    equity: float
    margin_used: float
    unrealized_pnl: float
    realized_pnl_today: float
    is_stale: bool


@dataclass
class FeatureSnapshot:
    timestamp: float
    raw_ofi: float
    weighted_ofi: float
    queue_imbalance: float
    book_pressure: float
    bid_ask_ratio: float
    buyer_vol: float
    seller_vol: float
    delta_vol: float
    aggressive_buy_pct: float
    aggressive_sell_pct: float
    bb_upper: float
    bb_mid: float
    bb_lower: float
    bandwidth: float
    bandwidth_percentile: float
    atr_14: float
    atr_percentile: float
    realized_vol_20: float
    volume_percentile: float
    top5_bid_depth_usd: float
    top5_ask_depth_usd: float
    spread_bps: float
    mark_price: float
    funding_rate: float
    open_interest: float
    open_interest_change: float
    equity: float
    vwap: float
    poc_price: float


@dataclass
class Regime:
    label: str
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
    direction: str
    score: float
    regime: Regime
    features: FeatureSnapshot
    research: ResearchResult
    rejection_reason: str | None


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
class PaperOrder:
    id: str
    direction: str           # 'long' | 'short'
    price: float
    contracts: int
    order_type: str          # 'limit'
    reduce_only: bool
    post_only: bool
    status: str              # 'open' | 'filled' | 'cancelled'
    placed_at: float
    fill_price: float | None = None
    is_maker: bool = True


@dataclass
class Position:
    direction: str
    contracts: int
    entry_price: float
    stop: float
    tp1: float
    tp2: float
    fsm_state: int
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
    is_maker: bool = True
```

- [ ] **Step 5: Update existing test fixtures** — add `vwap=100_000.0, poc_price=99_900.0` to every `FeatureSnapshot(...)` constructor in `tests/test_features.py`, `tests/test_research.py`, `tests/test_risk.py`, `tests/test_signal.py`. Also replace any `Order(` with `PaperOrder(` and add `post_only=False` parameter.

- [ ] **Step 6: Run all tests — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/ -v 2>&1 | tail -20
```

Expected: all previously passing tests still pass; new config tests pass.

- [ ] **Step 7: Commit**

```bash
git add config.py models.py tests/test_config.py tests/test_features.py tests/test_research.py tests/test_risk.py tests/test_signal.py
git commit -m "feat: replace Deribit auth with CDP keys; add PaperOrder, vwap/poc_price to models"
```

---

### Task 2: OrderBookEngine

**Files:**
- Create: `order_book.py`
- Create: `tests/test_order_book.py`

**Interfaces:**
- Produces: `OrderBookEngine` with:
  - `apply(msg: dict) -> None` — processes Coinbase `l2_data` WebSocket messages
  - `bids: list[tuple[float, float]]` property — top-20 (price, size) descending
  - `asks: list[tuple[float, float]]` property — top-20 (price, size) ascending
  - `best_bid: float` property
  - `best_ask: float` property
  - `mid_price: float` property
  - `spread_bps: float` property
  - `top_n_bids(n: int) -> list[tuple[float, float]]`
  - `top_n_asks(n: int) -> list[tuple[float, float]]`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_order_book.py
import pytest, logging
from order_book import OrderBookEngine


def _snap_msg(bids: list, asks: list, seq: int = 0) -> dict:
    updates = []
    for p, s in bids:
        updates.append({"side": "bid", "price_level": str(p), "new_quantity": str(s), "event_time": "t"})
    for p, s in asks:
        updates.append({"side": "offer", "price_level": str(p), "new_quantity": str(s), "event_time": "t"})
    return {"channel": "l2_data", "sequence_num": seq,
            "events": [{"type": "snapshot", "product_id": "BTC-PERP-INTX", "updates": updates}]}


def _update_msg(side: str, price: float, qty: float, seq: int) -> dict:
    return {"channel": "l2_data", "sequence_num": seq,
            "events": [{"type": "update", "product_id": "BTC-PERP-INTX",
                        "updates": [{"side": side, "price_level": str(price),
                                     "new_quantity": str(qty), "event_time": "t"}]}]}


def test_snapshot_sets_best_bid_ask():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0), (49999.0, 2.0)], [(50001.0, 0.5)]))
    assert book.best_bid == 50000.0
    assert book.best_ask == 50001.0


def test_mid_price():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50002.0, 1.0)]))
    assert book.mid_price == 50001.0


def test_spread_bps():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50010.0, 1.0)]))
    # spread = 10, mid = 50005, spread_bps = 10/50005*10000 ≈ 2.0
    assert abs(book.spread_bps - 2.0) < 0.01


def test_update_adds_new_level():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 49998.0, 3.0, seq=1))
    prices = [p for p, _ in book.bids]
    assert 49998.0 in prices


def test_update_removes_level_on_zero_qty():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0), (49999.0, 2.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 50000.0, 0.0, seq=1))
    assert book.best_bid == 49999.0


def test_update_modifies_existing_level():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 50000.0, 5.0, seq=1))
    sizes = {p: s for p, s in book.bids}
    assert sizes[50000.0] == 5.0


def test_gap_logged(caplog):
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)], seq=0))
    with caplog.at_level(logging.WARNING):
        book.apply(_update_msg("bid", 49998.0, 1.0, seq=5))  # gap: expected 1, got 5
    assert "gap" in caplog.text.lower()


def test_empty_book_returns_zero():
    book = OrderBookEngine()
    assert book.best_bid == 0.0
    assert book.best_ask == 0.0
    assert book.mid_price == 0.0


def test_top_n_bids():
    book = OrderBookEngine()
    bids = [(50000.0 - i, 1.0) for i in range(10)]
    book.apply(_snap_msg(bids, [(50010.0, 1.0)]))
    assert len(book.top_n_bids(5)) == 5
    assert book.top_n_bids(5)[0][0] == 50000.0
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_order_book.py -v 2>&1 | head -10
```

Expected: `ModuleNotFoundError: No module named 'order_book'`

- [ ] **Step 3: Create `order_book.py`**

```python
from __future__ import annotations
import logging

logger = logging.getLogger(__name__)


class OrderBookEngine:
    def __init__(self) -> None:
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self._sequence: int | None = None

    @property
    def bids(self) -> list[tuple[float, float]]:
        return sorted(self._bids.items(), key=lambda x: -x[0])[:20]

    @property
    def asks(self) -> list[tuple[float, float]]:
        return sorted(self._asks.items(), key=lambda x: x[0])[:20]

    @property
    def best_bid(self) -> float:
        return max(self._bids.keys(), default=0.0)

    @property
    def best_ask(self) -> float:
        return min(self._asks.keys(), default=0.0)

    @property
    def mid_price(self) -> float:
        bb, ba = self.best_bid, self.best_ask
        return (bb + ba) / 2.0 if bb > 0 and ba > 0 else 0.0

    @property
    def spread_bps(self) -> float:
        mid = self.mid_price
        if mid <= 0:
            return 0.0
        return (self.best_ask - self.best_bid) / mid * 10_000.0

    def top_n_bids(self, n: int) -> list[tuple[float, float]]:
        return self.bids[:n]

    def top_n_asks(self, n: int) -> list[tuple[float, float]]:
        return self.asks[:n]

    def apply(self, msg: dict) -> None:
        sequence = msg.get("sequence_num")
        for event in msg.get("events", []):
            if event["type"] == "snapshot":
                self._bids.clear()
                self._asks.clear()
                for upd in event.get("updates", []):
                    price = float(upd["price_level"])
                    qty = float(upd["new_quantity"])
                    if upd["side"] == "bid" and qty > 0:
                        self._bids[price] = qty
                    elif upd["side"] == "offer" and qty > 0:
                        self._asks[price] = qty
                self._sequence = sequence
            elif event["type"] == "update":
                if self._sequence is not None and sequence is not None:
                    if sequence != self._sequence + 1:
                        logger.warning(
                            "Book sequence gap: expected %d got %d",
                            self._sequence + 1, sequence,
                        )
                self._sequence = sequence
                for upd in event.get("updates", []):
                    price = float(upd["price_level"])
                    qty = float(upd["new_quantity"])
                    if upd["side"] == "bid":
                        if qty == 0.0:
                            self._bids.pop(price, None)
                        else:
                            self._bids[price] = qty
                    else:
                        if qty == 0.0:
                            self._asks.pop(price, None)
                        else:
                            self._asks[price] = qty
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_order_book.py -v
```

Expected: 10/10 PASSED.

- [ ] **Step 5: Commit**

```bash
git add order_book.py tests/test_order_book.py
git commit -m "feat: add OrderBookEngine for Coinbase l2_data channel"
```

---

### Task 3: CoinbaseGateway

**Files:**
- Modify: `gateway.py` (full rewrite)
- Create: `tests/test_gateway.py`

**Interfaces:**
- Consumes: `Config` with `CDP_KEY_NAME`, `CDP_PRIVATE_KEY`, `SYMBOL`; `WS_URL`, `REST_URL` from `config`
- Produces: `CoinbaseGateway` with:
  - `raw_queue: asyncio.Queue[dict]` — all non-heartbeat WebSocket messages
  - `connected: bool`
  - `last_heartbeat_ts: float`
  - `last_roundtrip_ms: float` (always 0.0 — paper trading has no order round-trips)
  - `async subscribe(channels: list[str]) -> None`
  - `async get_product() -> dict` — one startup REST call
  - `async run() -> None` — reconnect loop

- [ ] **Step 1: Install dependencies**

```bash
pip install "PyJWT[cryptography]>=2.8" "httpx>=0.27"
```

- [ ] **Step 2: Write failing tests**

```python
# tests/test_gateway.py
import time, json, pytest
from unittest.mock import MagicMock, patch


def _make_config(key_name: str = "organizations/o/apiKeys/k") -> MagicMock:
    cfg = MagicMock()
    cfg.CDP_KEY_NAME = key_name
    # Minimal valid EC key (P-256) — generated offline for tests only
    cfg.CDP_PRIVATE_KEY = (
        "-----BEGIN EC PRIVATE KEY-----\n"
        "MHQCAQEEIOaKkRbNWyniMvfGFizuZLBLjOXoMSPGWuFLiXVwQnuBoAoGCCqGSM49\n"
        "AwEHoWQDYgAE6pBNl93zyqBIxRXuPdIpkVt5OaqiGpK1A3MbrMSHJIr9Tg1Skhfi\n"
        "fAV+tAJfH2LhXi2JGWr7TPlzN3y6iQ==\n"
        "-----END EC PRIVATE KEY-----"
    )
    cfg.SYMBOL = "BTC-PERP-INTX"
    return cfg


def test_build_jwt_returns_string():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    token = gw._build_jwt()
    assert isinstance(token, str)
    assert len(token) > 50


def test_build_jwt_contains_key_name():
    import asyncio, jwt as pyjwt
    from gateway import CoinbaseGateway
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    cfg = _make_config()
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    token = gw._build_jwt()
    pubkey = load_pem_private_key(cfg.CDP_PRIVATE_KEY.encode(), password=None).public_key()
    payload = pyjwt.decode(token, pubkey, algorithms=["ES256"])
    assert payload["sub"] == "organizations/o/apiKeys/k"
    assert payload["iss"] == "cdp"
    assert payload["exp"] > int(time.time())


def test_subscribe_message_format():
    import asyncio, json
    from gateway import CoinbaseGateway
    cfg = _make_config()
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    msg = gw._build_subscribe_msg("level2")
    assert msg["type"] == "subscribe"
    assert msg["channel"] == "level2"
    assert msg["product_ids"] == ["BTC-PERP-INTX"]
    assert "api_key" in msg
    assert "signature" in msg
    assert "timestamp" in msg


def test_subscribe_candles_includes_granularity():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    msg = gw._build_subscribe_msg("candles")
    assert msg.get("granularity") == "ONE_MINUTE"


def test_heartbeat_updates_ts():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    before = gw.last_heartbeat_ts
    gw._dispatch({"channel": "heartbeat", "events": []})
    assert gw.last_heartbeat_ts >= before


def test_non_heartbeat_goes_to_raw_queue():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    gw._dispatch({"channel": "ticker", "events": [{"tickers": []}]})
    assert not gw.raw_queue.empty()
```

- [ ] **Step 3: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_gateway.py -v 2>&1 | head -10
```

Expected: `ImportError` or `AttributeError`.

- [ ] **Step 4: Rewrite `gateway.py`**

```python
from __future__ import annotations
import asyncio
import json
import logging
import time
from uuid import uuid4

import httpx
import jwt
import websockets
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from websockets.exceptions import ConnectionClosed

from config import Config, REST_URL, WS_URL

logger = logging.getLogger(__name__)


class CoinbaseGateway:
    def __init__(self, config: Config, metrics_queue: asyncio.Queue) -> None:
        self.raw_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.last_heartbeat_ts: float = time.monotonic()
        self.last_roundtrip_ms: float = 0.0
        self.connected: bool = False

        self._config = config
        self._metrics_queue = metrics_queue
        self._channels: list[str] = []
        self._ws = None
        self._backoff = [1, 2, 4, 8, 16, 30, 60]

    def _build_jwt(self) -> str:
        key_bytes = self._config.CDP_PRIVATE_KEY.encode()
        private_key = load_pem_private_key(key_bytes, password=None)
        now = int(time.time())
        payload = {
            "sub": self._config.CDP_KEY_NAME,
            "iss": "cdp",
            "nbf": now,
            "exp": now + 120,
        }
        return jwt.encode(
            payload,
            private_key,
            algorithm="ES256",
            headers={"kid": self._config.CDP_KEY_NAME, "nonce": str(uuid4())},
        )

    def _build_subscribe_msg(self, channel: str) -> dict:
        msg: dict = {
            "type": "subscribe",
            "product_ids": [self._config.SYMBOL],
            "channel": channel,
            "api_key": self._config.CDP_KEY_NAME,
            "timestamp": str(int(time.time())),
            "signature": self._build_jwt(),
        }
        if channel == "candles":
            msg["granularity"] = "ONE_MINUTE"
        return msg

    async def subscribe(self, channels: list[str]) -> None:
        self._channels = list(channels)
        if self.connected and self._ws is not None:
            for ch in channels:
                await self._ws.send(json.dumps(self._build_subscribe_msg(ch)))

    async def get_product(self) -> dict:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{REST_URL}/products/{self._config.SYMBOL}",
                headers={"Authorization": f"Bearer {self._build_jwt()}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            return resp.json()

    def _dispatch(self, msg: dict) -> None:
        if msg.get("channel") == "heartbeat":
            self.last_heartbeat_ts = time.monotonic()
        else:
            self.raw_queue.put_nowait(msg)

    async def _connect(self) -> None:
        self._ws = await websockets.connect(
            WS_URL, ping_interval=None, max_size=2 ** 20,
        )
        self.connected = True
        self.last_heartbeat_ts = time.monotonic()
        for ch in self._channels:
            await self._ws.send(json.dumps(self._build_subscribe_msg(ch)))

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                await self._connect()
                attempt = 0
                async for raw in self._ws:
                    self._dispatch(json.loads(raw))
            except (ConnectionClosed, OSError, Exception) as exc:
                self.connected = False
                delay = self._backoff[min(attempt, len(self._backoff) - 1)]
                logger.warning("Disconnected (%s). Reconnect in %ds", exc, delay)
                await self._metrics_queue.put({
                    "event": "disconnect", "ts": time.time(),
                    "attempt": attempt, "reason": str(exc),
                })
                await asyncio.sleep(delay)
                attempt += 1
```

- [ ] **Step 5: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_gateway.py -v
```

Expected: 6/6 PASSED.

- [ ] **Step 6: Commit**

```bash
git add gateway.py tests/test_gateway.py
git commit -m "feat: rewrite gateway for Coinbase Advanced Trade — CDP JWT auth, WebSocket subscribe protocol"
```

---

### Task 4: MarketDataEngine

**Files:**
- Modify: `market_data.py` (full rewrite)
- Modify: `tests/test_market_data.py` (if it exists) or create it

**Interfaces:**
- Consumes: `OrderBookEngine` (from Task 2); Coinbase WebSocket message format
- Produces: `MarketDataEngine` with:
  - `snapshot: MarketSnapshot` — live mutable state
  - `set_equity_source(fn: Callable[[], float]) -> None` — late-bind equity from PortfolioMonitor
  - `async run(raw_queue, feature_queue, gateway) -> None`
  - Emits `MarketSnapshot` to `feature_queue` on every 3-minute candle close (after ≥ 21 candles)

- [ ] **Step 1: Write failing tests**

```python
# tests/test_market_data.py
import pytest
from collections import deque
from market_data import MarketDataEngine


def test_l2_data_updates_best_bid_ask():
    md = MarketDataEngine()
    msg = {"channel": "l2_data", "sequence_num": 0, "events": [
        {"type": "snapshot", "product_id": "BTC-PERP-INTX", "updates": [
            {"side": "bid", "price_level": "50000.0", "new_quantity": "1.0", "event_time": "t"},
            {"side": "offer", "price_level": "50010.0", "new_quantity": "0.5", "event_time": "t"},
        ]}
    ]}
    md._route(msg)
    assert md.snapshot.best_bid == 50000.0
    assert md.snapshot.best_ask == 50010.0


def test_market_trades_appended():
    md = MarketDataEngine()
    msg = {"channel": "market_trades", "sequence_num": 1, "events": [
        {"type": "update", "trades": [
            {"trade_id": "1", "product_id": "BTC-PERP-INTX",
             "price": "50005.0", "size": "0.1", "side": "BUY",
             "time": "2026-01-01T00:00:00Z"}
        ]}
    ]}
    md._route(msg)
    assert len(md.snapshot.last_trades) == 1
    assert md.snapshot.last_trades[0].price == 50005.0
    assert md.snapshot.last_trades[0].direction == "buy"


def test_ticker_updates_mark_price():
    md = MarketDataEngine()
    msg = {"channel": "ticker", "sequence_num": 2, "events": [
        {"type": "update", "tickers": [
            {"type": "ticker", "product_id": "BTC-PERP-INTX",
             "price": "50100.0", "best_bid": "50099.0", "best_ask": "50101.0",
             "volume_24_h": "1000.0"}
        ]}
    ]}
    md._route(msg)
    assert md.snapshot.mark_price == 50100.0


def test_three_1m_candles_emits_3m_bar():
    md = MarketDataEngine()
    for i in range(3):
        msg = {"channel": "candles", "sequence_num": i, "events": [
            {"type": "update", "candles": [
                {"start": str(1_700_000_000 + i * 60),
                 "open": "50000", "high": "50100", "low": "49900",
                 "close": "50050", "volume": "1.0",
                 "product_id": "BTC-PERP-INTX"}
            ]}
        ]}
        md._route(msg)
    assert len(md.snapshot.candles_3m) == 1
    bar = md.snapshot.candles_3m[0]
    assert bar.high == 50100.0
    assert bar.low == 49900.0
    assert bar.volume == 3.0
    assert bar.open == 50000.0
    assert bar.close == 50050.0


def test_six_1m_candles_emits_two_3m_bars():
    md = MarketDataEngine()
    for i in range(6):
        msg = {"channel": "candles", "sequence_num": i, "events": [
            {"type": "update", "candles": [
                {"start": str(1_700_000_000 + i * 60),
                 "open": "50000", "high": "50000", "low": "50000",
                 "close": "50000", "volume": "1.0",
                 "product_id": "BTC-PERP-INTX"}
            ]}
        ]}
        md._route(msg)
    assert len(md.snapshot.candles_3m) == 2


def test_stale_flag_set_on_timeout():
    import time
    md = MarketDataEngine()
    md._last_update_ts = time.monotonic() - 10.0
    md._maybe_mark_stale()
    assert md.snapshot.is_stale is True


def test_equity_source_injected():
    md = MarketDataEngine()
    md.set_equity_source(lambda: 12345.0)
    md._route({"channel": "ticker", "sequence_num": 0, "events": [
        {"type": "update", "tickers": [
            {"type": "ticker", "product_id": "BTC-PERP-INTX",
             "price": "50000.0", "best_bid": "50000.0", "best_ask": "50001.0",
             "volume_24_h": "100.0"}
        ]}
    ]})
    assert md.snapshot.equity == 12345.0
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_market_data.py -v 2>&1 | head -15
```

- [ ] **Step 3: Rewrite `market_data.py`**

```python
from __future__ import annotations
import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable

from models import Candle, MarketSnapshot, Trade
from order_book import OrderBookEngine

logger = logging.getLogger(__name__)
_STALE_TIMEOUT_S = 5.0


class MarketDataEngine:
    def __init__(self) -> None:
        self._book = OrderBookEngine()
        self._min1_buffer: list[Candle] = []
        self._prev_candle_oi: float = 0.0
        self._last_update_ts: float = 0.0
        self._get_equity: Callable[[], float] = lambda: 0.0

        self.snapshot: MarketSnapshot = MarketSnapshot(
            timestamp=0.0, received_at=0.0,
            best_bid=0.0, best_ask=0.0, mid_price=0.0,
            mark_price=0.0, index_price=0.0,
            funding_rate=0.0, next_funding_ts=0,
            open_interest=0.0, open_interest_change=0.0,
            bids=[], asks=[],
            last_trades=deque(maxlen=500),
            candles_3m=deque(maxlen=500),
            equity=0.0, margin_used=0.0,
            unrealized_pnl=0.0, realized_pnl_today=0.0,
            is_stale=True,
        )

    def set_equity_source(self, fn: Callable[[], float]) -> None:
        self._get_equity = fn

    def _apply_l2(self, msg: dict) -> None:
        self._book.apply(msg)
        snap = self.snapshot
        snap.bids = self._book.bids
        snap.asks = self._book.asks
        snap.best_bid = self._book.best_bid
        snap.best_ask = self._book.best_ask
        snap.mid_price = self._book.mid_price

    def _apply_trades(self, trades: list[dict]) -> None:
        for t in trades:
            self.snapshot.last_trades.append(Trade(
                price=float(t["price"]),
                size=float(t["size"]),
                direction="buy" if t["side"].upper() == "BUY" else "sell",
                ts=int(datetime.fromisoformat(
                    t["time"].replace("Z", "+00:00")).timestamp() * 1000),
            ))

    def _apply_ticker(self, ticker: dict) -> None:
        snap = self.snapshot
        price = float(ticker.get("price", snap.mark_price))
        snap.mark_price = float(ticker.get("mark_price", price))
        snap.index_price = float(ticker.get("index_price", snap.index_price))
        snap.open_interest = float(ticker.get("open_interest", snap.open_interest))
        if "funding_rate" in ticker:
            snap.funding_rate = float(ticker["funding_rate"])
        if "best_bid" in ticker:
            snap.best_bid = float(ticker["best_bid"])
        if "best_ask" in ticker:
            snap.best_ask = float(ticker["best_ask"])
            snap.mid_price = (snap.best_bid + snap.best_ask) / 2.0

    def _apply_candle(self, candle: dict) -> None:
        bar = Candle(
            ts=int(candle["start"]),
            open=float(candle["open"]),
            high=float(candle["high"]),
            low=float(candle["low"]),
            close=float(candle["close"]),
            volume=float(candle["volume"]),
        )
        self._min1_buffer.append(bar)
        if len(self._min1_buffer) >= 3:
            three = self._min1_buffer[-3:]
            bar_3m = Candle(
                ts=three[0].ts,
                open=three[0].open,
                high=max(c.high for c in three),
                low=min(c.low for c in three),
                close=three[2].close,
                volume=sum(c.volume for c in three),
            )
            self.snapshot.candles_3m.append(bar_3m)
            self.snapshot.open_interest_change = (
                self.snapshot.open_interest - self._prev_candle_oi
            )
            self._prev_candle_oi = self.snapshot.open_interest
            self._min1_buffer.clear()

    def _maybe_mark_stale(self) -> None:
        if time.monotonic() - self._last_update_ts > _STALE_TIMEOUT_S:
            self.snapshot.is_stale = True

    def _route(self, msg: dict) -> bool:
        channel = msg.get("channel", "")
        events = msg.get("events", [])

        if channel == "l2_data":
            self._apply_l2(msg)
        elif channel == "market_trades":
            for event in events:
                self._apply_trades(event.get("trades", []))
        elif channel == "ticker":
            for event in events:
                for ticker in event.get("tickers", []):
                    self._apply_ticker(ticker)
        elif channel == "candles":
            for event in events:
                for candle in event.get("candles", []):
                    self._apply_candle(candle)
        elif channel in ("user", "subscriptions"):
            return False
        else:
            return False

        self.snapshot.equity = self._get_equity()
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
                msg = await asyncio.wait_for(raw_queue.get(), timeout=_STALE_TIMEOUT_S)
                published = self._route(msg)
                raw_queue.task_done()
                if published and len(self.snapshot.candles_3m) >= 21:
                    await feature_queue.put(self.snapshot)
            except asyncio.TimeoutError:
                self._maybe_mark_stale()
                if self.snapshot.is_stale:
                    logger.warning("MarketSnapshot is stale")
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_market_data.py -v
```

Expected: 7/7 PASSED.

- [ ] **Step 5: Commit**

```bash
git add market_data.py tests/test_market_data.py
git commit -m "feat: rewrite MarketDataEngine for Coinbase channels; 1-min → 3-min candle aggregation"
```

---

### Task 5: FeatureEngine

**Files:**
- Modify: `feature_store.py` (rename class, add VWAP + volume profile)
- Modify: `tests/test_features.py` (update class name, add VWAP/POC tests)

**Interfaces:**
- Consumes: `MarketSnapshot` (unchanged structure)
- Produces: `FeatureEngine` (renamed from `FeatureStore`) with `compute(snapshot) -> FeatureSnapshot | None`; `FeatureSnapshot` now has `vwap` and `poc_price` populated

- [ ] **Step 1: Write failing tests** (add to `tests/test_features.py` after existing tests)

```python
# Add these tests to the bottom of tests/test_features.py

from feature_store import FeatureEngine   # new class name


def test_feature_engine_class_exists():
    fe = FeatureEngine()
    assert fe is not None


def test_vwap_computed():
    from feature_store import FeatureEngine
    snap = _make_snapshot(n_candles=25)
    # Add some trades with known prices and sizes
    from models import Trade
    from collections import deque
    trades = deque(maxlen=500)
    trades.append(Trade(price=100_000.0, size=1.0, direction='buy', ts=1000))
    trades.append(Trade(price=101_000.0, size=1.0, direction='buy', ts=2000))
    snap.last_trades = trades
    fe = FeatureEngine()
    # Prime VWAP with those trades
    fe._vwap_cum_pv = 100_000.0 + 101_000.0
    fe._vwap_cum_vol = 2.0
    result = fe.compute(snap)
    assert result is not None
    assert abs(result.vwap - 100_500.0) < 1.0


def test_poc_price_is_float():
    from feature_store import FeatureEngine
    snap = _make_snapshot(n_candles=25)
    fe = FeatureEngine()
    result = fe.compute(snap)
    assert result is not None
    assert isinstance(result.poc_price, float)
```

Also update the import at top of `tests/test_features.py`:
```python
from feature_store import FeatureEngine, FeatureStore, _std, _percentile_rank
```
(keep `FeatureStore` import temporarily if tests use it — add alias `FeatureStore = FeatureEngine` in feature_store.py)

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_features.py -v 2>&1 | tail -15
```

Expected: ImportError for `FeatureEngine` or AttributeError for `vwap`.

- [ ] **Step 3: Update `feature_store.py`**

Add to existing imports at top:
```python
from datetime import datetime, timezone
```

Rename class `FeatureStore` → `FeatureEngine`. Add alias `FeatureStore = FeatureEngine` at bottom for backward compatibility.

Add three instance variables to `__init__`:
```python
self._vwap_cum_pv: float = 0.0
self._vwap_cum_vol: float = 0.0
self._vwap_reset_date: str = ""
self._volume_profile: dict[int, float] = {}
self._vol_profile_reset_date: str = ""
```

Add two methods before `compute()`:

```python
def _update_vwap(self, trades: list) -> float:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    if today != self._vwap_reset_date:
        self._vwap_cum_pv = 0.0
        self._vwap_cum_vol = 0.0
        self._vwap_reset_date = today
    for t in trades:
        self._vwap_cum_pv += t.price * t.size
        self._vwap_cum_vol += t.size
    return self._vwap_cum_pv / self._vwap_cum_vol if self._vwap_cum_vol > 0 else 0.0

def _update_volume_profile(self, trades: list) -> float:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    if today != self._vol_profile_reset_date:
        self._volume_profile.clear()
        self._vol_profile_reset_date = today
    for t in trades:
        bucket = int(t.price / 100) * 100
        self._volume_profile[bucket] = self._volume_profile.get(bucket, 0.0) + t.size
    if not self._volume_profile:
        return 0.0
    poc_bucket = max(self._volume_profile, key=self._volume_profile.__getitem__)
    return float(poc_bucket)
```

In `compute()`, after the existing volume_percentile calculation, add:
```python
# ── VWAP + Volume Profile ────────────────────────────────────────────────
vwap = self._update_vwap(trades)
poc_price = self._update_volume_profile(trades)
```

In the `return FeatureSnapshot(...)` call, add at the end:
```python
vwap=vwap,
poc_price=poc_price,
```

At the very bottom of the file, add:
```python
FeatureStore = FeatureEngine  # backward-compat alias
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_features.py -v
```

Expected: all tests PASSED.

- [ ] **Step 5: Commit**

```bash
git add feature_store.py tests/test_features.py
git commit -m "feat: rename FeatureStore→FeatureEngine; add VWAP and volume profile (POC)"
```

---

### Task 6: ExecutionEngine (Paper Trading)

**Files:**
- Modify: `execution.py` (full rewrite — paper fills, no real API)
- Modify: `tests/test_execution.py` (full rewrite)

**Interfaces:**
- Consumes: `Config`; `asyncio.Queue` for metrics; `PaperOrder` from `models`
- Produces: `ExecutionEngine` with:
  - `open_position: Position | None`
  - `paper_orders: dict[str, PaperOrder]`
  - `async place_limit(direction, price, contracts, reduce_only, post_only) -> str` — returns order id
  - `async cancel(order_id: str) -> None`
  - `async cancel_all() -> None`
  - `check_fills(trades: list[Trade]) -> list[tuple[str, float]]` — returns list of (order_id, fill_price) for orders filled by these trades
  - `async run(sized_signal_queue, trades_fill_queue) -> None`
  - `set_trade_manager(tm) -> None` — late-bind to avoid circular constructor dep

- [ ] **Step 1: Write failing tests**

```python
# tests/test_execution.py  (full replacement)
import asyncio, pytest, time
from unittest.mock import MagicMock, AsyncMock
from models import PaperOrder, Trade


def _config():
    cfg = MagicMock()
    cfg.MAX_QUEUE_SECS = 5.0
    cfg.URGENCY_CROSS_THRESHOLD = 1.8
    cfg.MAX_SLIPPAGE_PCT = 0.001
    cfg.SYMBOL = "BTC-PERP-INTX"
    return cfg


def test_place_limit_creates_paper_order():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())
    order_id = asyncio.get_event_loop().run_until_complete(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    assert order_id in eng.paper_orders
    assert eng.paper_orders[order_id].status == "open"
    assert eng.paper_orders[order_id].post_only is True


def test_cancel_sets_cancelled():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.get_event_loop().run_until_complete(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    asyncio.get_event_loop().run_until_complete(eng.cancel(oid))
    assert eng.paper_orders[oid].status == "cancelled"


def test_maker_buy_fills_when_trade_at_or_below_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.get_event_loop().run_until_complete(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=49999.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled
    assert eng.paper_orders[oid].status == "filled"


def test_maker_sell_fills_when_trade_at_or_above_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.get_event_loop().run_until_complete(
        eng.place_limit("short", 50000.0, 1, reduce_only=True, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled


def test_buy_does_not_fill_when_trade_above_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.get_event_loop().run_until_complete(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert not filled


def test_cancel_all_cancels_open_orders():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())
    loop = asyncio.get_event_loop()
    oid1 = loop.run_until_complete(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True))
    oid2 = loop.run_until_complete(
        eng.place_limit("short", 51000.0, 1, reduce_only=True, post_only=True))
    loop.run_until_complete(eng.cancel_all())
    assert eng.paper_orders[oid1].status == "cancelled"
    assert eng.paper_orders[oid2].status == "cancelled"
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_execution.py -v 2>&1 | head -15
```

- [ ] **Step 3: Rewrite `execution.py`**

```python
from __future__ import annotations
import asyncio
import contextlib
import logging
import time
from uuid import uuid4

from models import PaperOrder, Position, Trade

logger = logging.getLogger(__name__)


class ExecutionEngine:
    def __init__(self, config, metrics_queue: asyncio.Queue) -> None:
        self._config = config
        self._metrics = metrics_queue
        self._trade_manager = None

        self.open_position: Position | None = None
        self.paper_orders: dict[str, PaperOrder] = {}

    def set_trade_manager(self, tm) -> None:
        self._trade_manager = tm

    async def place_limit(
        self,
        direction: str,
        price: float,
        contracts: int,
        reduce_only: bool,
        post_only: bool = True,
    ) -> str:
        order_id = str(uuid4())
        self.paper_orders[order_id] = PaperOrder(
            id=order_id,
            direction=direction,
            price=price,
            contracts=contracts,
            order_type="limit",
            reduce_only=reduce_only,
            post_only=post_only,
            status="open",
            placed_at=time.monotonic(),
            is_maker=post_only,
        )
        return order_id

    async def cancel(self, order_id: str) -> None:
        if order_id in self.paper_orders:
            self.paper_orders[order_id].status = "cancelled"

    async def cancel_all(self) -> None:
        for order in self.paper_orders.values():
            if order.status == "open":
                order.status = "cancelled"

    def check_fills(self, trades: list[Trade]) -> list[tuple[str, float]]:
        filled: list[tuple[str, float]] = []
        for order_id, order in list(self.paper_orders.items()):
            if order.status != "open":
                continue
            for trade in trades:
                if order.direction == "long" and trade.price <= order.price:
                    order.status = "filled"
                    order.fill_price = order.price
                    filled.append((order_id, order.price))
                    break
                elif order.direction == "short" and trade.price >= order.price:
                    order.status = "filled"
                    order.fill_price = order.price
                    filled.append((order_id, order.price))
                    break
        return filled

    async def _enter(self, sized) -> None:
        entry_price = sized.entry_price
        t0 = time.monotonic()
        order_id = await self.place_limit(
            sized.signal.direction, entry_price, sized.contracts,
            reduce_only=False, post_only=True,
        )
        deadline = t0 + self._config.MAX_QUEUE_SECS

        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            order = self.paper_orders.get(order_id)
            if order and order.status == "filled":
                self.open_position = Position(
                    direction=sized.signal.direction,
                    contracts=sized.contracts,
                    entry_price=order.fill_price or entry_price,
                    stop=sized.initial_stop,
                    tp1=sized.tp1,
                    tp2=sized.tp2,
                    fsm_state=0,
                    opened_at=time.monotonic(),
                )
                if self._trade_manager is not None:
                    await self._trade_manager.on_entry(sized, self.open_position)
                return

            time_in_q = time.monotonic() - t0
            urgency = 1.0 + time_in_q / self._config.MAX_QUEUE_SECS
            if urgency > self._config.URGENCY_CROSS_THRESHOLD:
                await self.cancel(order_id)
                slippage = entry_price * self._config.MAX_SLIPPAGE_PCT
                cross_price = (entry_price + slippage
                               if sized.signal.direction == "long"
                               else entry_price - slippage)
                order_id = await self.place_limit(
                    sized.signal.direction, cross_price, sized.contracts,
                    reduce_only=False, post_only=False,
                )
                t0 = time.monotonic()

        await self.cancel(order_id)
        logger.info("Entry timed out — signal discarded")
        await self._metrics.put({"event": "entry_timeout", "ts": time.time()})

    async def run(
        self,
        sized_signal_queue: asyncio.Queue,
        trades_fill_queue: asyncio.Queue,
    ) -> None:
        async def _fill_loop() -> None:
            while True:
                msg = await trades_fill_queue.get()
                trades: list[Trade] = []
                for event in msg.get("events", []):
                    for t in event.get("trades", []):
                        trades.append(Trade(
                            price=float(t["price"]),
                            size=float(t["size"]),
                            direction="buy" if t["side"].upper() == "BUY" else "sell",
                            ts=0,
                        ))
                if trades:
                    filled = self.check_fills(trades)
                    for order_id, fill_price in filled:
                        if self._trade_manager is not None:
                            await self._trade_manager.on_fill(order_id, fill_price)
                trades_fill_queue.task_done()

        fill_task = asyncio.create_task(_fill_loop())
        try:
            while True:
                sized = await sized_signal_queue.get()
                sized_signal_queue.task_done()
                await self._enter(sized)
        finally:
            fill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await fill_task
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_execution.py -v
```

Expected: 6/6 PASSED.

- [ ] **Step 5: Commit**

```bash
git add execution.py tests/test_execution.py
git commit -m "feat: rewrite ExecutionEngine as paper trading engine — in-memory fill simulation"
```

---

### Task 7: TradeManager

**Files:**
- Create: `trade_manager.py`
- Create: `tests/test_trade_manager.py`

**Interfaces:**
- Consumes: `ExecutionEngine` (for `place_limit`, `cancel`); `PerformanceTracker` (Task 8); metrics queue
- Produces: `TradeManager` with:
  - `open_position: Position | None`
  - `async on_entry(sized_signal, position) -> None` — places initial stop + TP1 orders
  - `async on_fill(order_id, fill_price) -> None` — FSM transitions
  - `async update_trail(mark_price, atr) -> None` — ratchet trailing stop
  - `set_performance_tracker(pt) -> None` — late-bind

FSM states: `ENTERED=0`, `TP1_HIT=1`, `TRAILING=2`, `TP2_RESTING=3`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_trade_manager.py
import asyncio, pytest
from unittest.mock import AsyncMock, MagicMock
from models import Position, SizedSignal, Signal, Regime, FeatureSnapshot, ResearchResult


def _regime():
    return Regime(label="B", stop_mult=1.5, trail_mult=2.0,
                  score_threshold=85.0, urgency_mult=1.0)


def _feature():
    return FeatureSnapshot(
        timestamp=0.0, raw_ofi=1.0, weighted_ofi=1.0, queue_imbalance=0.1,
        book_pressure=0.1, bid_ask_ratio=1.1, buyer_vol=100.0, seller_vol=50.0,
        delta_vol=50.0, aggressive_buy_pct=0.67, aggressive_sell_pct=0.33,
        bb_upper=101000.0, bb_mid=100000.0, bb_lower=99000.0,
        bandwidth=0.02, bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=25.0,
        realized_vol_20=0.5, volume_percentile=55.0,
        top5_bid_depth_usd=8000.0, top5_ask_depth_usd=7000.0,
        spread_bps=3.0, mark_price=100000.0, funding_rate=-0.00002,
        open_interest=5000000.0, open_interest_change=5000.0, equity=500.0,
        vwap=100000.0, poc_price=99900.0,
    )


def _sized(direction="long"):
    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction=direction, score=92.0, regime=r,
                 features=f, research=ResearchResult(0.0, r, True, 92.0, 10.0, f),
                 rejection_reason=None)
    return SizedSignal(signal=sig, contracts=2, entry_price=100000.0,
                       initial_stop=99700.0, tp1=100300.0, tp2=100600.0,
                       risk_dollars=5.0, notional_usd=200000.0, leverage=2.0)


def _make_exec():
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(side_effect=["stop-id", "tp1-id", "tp2-id",
                                                   "stop2-id", "stop3-id", "stop4-id",
                                                   "stop5-id"])
    exec_eng.cancel = AsyncMock()
    exec_eng.open_position = None
    return exec_eng


def test_on_entry_places_stop_and_tp1():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=0, opened_at=0.0)
    asyncio.get_event_loop().run_until_complete(tm.on_entry(_sized(), pos))
    assert exec_eng.place_limit.call_count == 2
    assert pos.stop_order_id == "stop-id"
    assert pos.tp1_order_id == "tp1-id"
    assert pos.fsm_state == 0


def test_tp1_fill_moves_stop_to_breakeven():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=0, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    tm.open_position = pos
    asyncio.get_event_loop().run_until_complete(tm.on_fill("tp1-id", 100300.0))
    assert pos.fsm_state == 1   # TP1_HIT
    assert pos.stop >= pos.entry_price  # breakeven + fees
    assert pos.contracts == 1   # 50% closed


def test_update_trail_transitions_tp1_hit_to_trailing():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100020.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=1, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.get_event_loop().run_until_complete(tm.update_trail(100400.0, 200.0))
    assert pos.fsm_state == 2   # TRAILING


def test_update_trail_ratchets_stop_upward():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100020.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=2, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.get_event_loop().run_until_complete(tm.update_trail(100500.0, 200.0))
    # trail distance = 200*2 = 400; candidate = 100500 - 400 = 100100 > 100020
    assert pos.stop == 100100.0


def test_trailing_to_tp2_resting_when_price_crosses_tp2():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100400.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=2, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.get_event_loop().run_until_complete(tm.update_trail(100700.0, 200.0))
    assert pos.fsm_state == 3   # TP2_RESTING
    assert pos.tp2_order_id is not None
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_trade_manager.py -v 2>&1 | head -10
```

- [ ] **Step 3: Create `trade_manager.py`**

```python
from __future__ import annotations
import asyncio
import logging
import time

from models import Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

ENTERED = 0
TP1_HIT = 1
TRAILING = 2
TP2_RESTING = 3

_FEE_BUFFER_PCT = 0.0002


class TradeManager:
    def __init__(self, config, execution_engine, metrics_queue: asyncio.Queue) -> None:
        self._config = config
        self._exec = execution_engine
        self._metrics = metrics_queue
        self._performance_tracker = None

        self.open_position: Position | None = None

    def set_performance_tracker(self, pt) -> None:
        self._performance_tracker = pt

    async def on_entry(self, sized: SizedSignal, pos: Position) -> None:
        self.open_position = pos
        half = max(1, pos.contracts // 2)
        close_dir = "short" if pos.direction == "long" else "long"

        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        tp1_id = await self._exec.place_limit(
            close_dir, pos.tp1, half,
            reduce_only=True, post_only=True,
        )
        pos.stop_order_id = stop_id
        pos.tp1_order_id = tp1_id
        pos.fsm_state = ENTERED

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": ENTERED,
            "ts": time.time(), "stop": pos.stop, "tp1": pos.tp1,
        })

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)

        fee_adj = pos.entry_price * _FEE_BUFFER_PCT
        be_price = (pos.entry_price + fee_adj if pos.direction == "long"
                    else pos.entry_price - fee_adj)

        remaining = max(1, pos.contracts - (pos.contracts // 2))
        pos.contracts = remaining

        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, be_price, remaining,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        pos.stop = be_price
        pos.fsm_state = TP1_HIT

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": TP1_HIT, "ts": time.time(),
        })

    async def update_trail(self, mark_price: float, atr: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        if pos.fsm_state == TP1_HIT:
            pos.fsm_state = TRAILING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time(),
            })

        if pos.fsm_state != TRAILING:
            return

        if ((pos.direction == "long" and mark_price > pos.tp2) or
                (pos.direction == "short" and mark_price < pos.tp2)):
            if pos.stop_order_id:
                await self._exec.cancel(pos.stop_order_id)
                pos.stop_order_id = None
            close_dir = "short" if pos.direction == "long" else "long"
            tp2_id = await self._exec.place_limit(
                close_dir, pos.tp2, pos.contracts,
                reduce_only=True, post_only=True,
            )
            pos.tp2_order_id = tp2_id
            pos.fsm_state = TP2_RESTING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TP2_RESTING, "ts": time.time(),
            })
            return

        trail_distance = atr * 2.0
        close_dir = "short" if pos.direction == "long" else "long"
        if pos.direction == "long":
            candidate = mark_price - trail_distance
            if candidate > pos.stop:
                if pos.stop_order_id:
                    await self._exec.cancel(pos.stop_order_id)
                stop_id = await self._exec.place_limit(
                    close_dir, candidate, pos.contracts,
                    reduce_only=True, post_only=False,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate
        else:
            candidate = mark_price + trail_distance
            if candidate < pos.stop:
                if pos.stop_order_id:
                    await self._exec.cancel(pos.stop_order_id)
                stop_id = await self._exec.place_limit(
                    close_dir, candidate, pos.contracts,
                    reduce_only=True, post_only=False,
                )
                pos.stop_order_id = stop_id
                pos.stop = candidate

    async def _close_position(self, pos: Position, exit_price: float,
                               exit_state: int) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid:
                order = self._exec.paper_orders.get(oid)
                if order and order.status == "open":
                    await self._exec.cancel(oid)

        duration = time.monotonic() - pos.opened_at
        pnl_per = (exit_price - pos.entry_price if pos.direction == "long"
                   else pos.entry_price - exit_price)
        pnl = pnl_per * pos.contracts
        expected = pos.tp2 if exit_state == TP2_RESTING else pos.stop
        slippage_bps = abs(exit_price - expected) / expected * 10_000 if expected else 0.0

        stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=exit_price,
            contracts=pos.contracts, pnl=pnl, slippage_bps=slippage_bps,
            duration_s=duration, fsm_exit_state=exit_state, ts=time.time(),
        )

        self.open_position = None
        self._exec.open_position = None

        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(stats)

        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.2f slippage=%.1fbps",
                    pos.direction, pnl, slippage_bps)
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_trade_manager.py -v
```

Expected: 5/5 PASSED.

- [ ] **Step 5: Commit**

```bash
git add trade_manager.py tests/test_trade_manager.py
git commit -m "feat: add TradeManager with 4-state FSM (ENTERED→TP1_HIT→TRAILING→TP2_RESTING)"
```

---

### Task 8: PerformanceTracker

**Files:**
- Create: `performance.py`
- Create: `tests/test_performance.py`

**Interfaces:**
- Consumes: `TradeStats` objects
- Produces: `PerformanceTracker` with:
  - `record_trade(stats: TradeStats) -> None`
  - `summary() -> dict` — all metrics as JSON-serializable dict; returns zeros/None until ≥5 trades

- [ ] **Step 1: Write failing tests**

```python
# tests/test_performance.py
import pytest
from models import TradeStats


def _stats(pnl: float, duration_s: float = 300.0,
           slippage_bps: float = 1.0, is_maker: bool = True) -> TradeStats:
    return TradeStats(
        direction="long", entry=50000.0,
        exit=50000.0 + pnl, contracts=1,
        pnl=pnl, slippage_bps=slippage_bps,
        duration_s=duration_s, fsm_exit_state=3,
        ts=1_700_000_000.0, is_maker=is_maker,
    )


def test_empty_summary_has_zero_trades():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    s = pt.summary()
    assert s["total_trades"] == 0
    assert s["win_rate"] is None


def test_win_rate():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["win_rate"] - 0.6) < 0.001


def test_profit_factor():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["profit_factor"] - 3.0) < 0.001  # 300 / 100


def test_expectancy():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    # (3*100 + 2*(-50)) / 5 = 200/5 = 40
    assert abs(s["expectancy"] - 40.0) < 0.001


def test_max_drawdown():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    pt.record_trade(_stats(100.0))
    pt.record_trade(_stats(-200.0))
    pt.record_trade(_stats(50.0))
    s = pt.summary()
    # cumulative: 100, -100, -50. Peak=100, trough=-100 → dd=200
    assert s["max_drawdown"] == pytest.approx(200.0)


def test_average_hold_time():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    pt.record_trade(_stats(10.0, duration_s=60.0))
    pt.record_trade(_stats(10.0, duration_s=120.0))
    pt.record_trade(_stats(10.0, duration_s=180.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    s = pt.summary()
    assert s["avg_hold_time_s"] == pytest.approx(96.0)


def test_maker_taker_ratio():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(4): pt.record_trade(_stats(10.0, is_maker=True))
    for _ in range(1): pt.record_trade(_stats(10.0, is_maker=False))
    s = pt.summary()
    assert s["maker_ratio"] == pytest.approx(0.8)
```

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_performance.py -v 2>&1 | head -10
```

- [ ] **Step 3: Create `performance.py`**

```python
from __future__ import annotations
import math

from models import TradeStats

_MIN_TRADES = 5


class PerformanceTracker:
    def __init__(self) -> None:
        self._trades: list[TradeStats] = []

    def record_trade(self, stats: TradeStats) -> None:
        self._trades.append(stats)

    def summary(self) -> dict:
        trades = self._trades
        n = len(trades)
        base: dict = {
            "total_trades": n,
            "win_rate": None,
            "profit_factor": None,
            "expectancy": None,
            "sharpe": None,
            "sortino": None,
            "max_drawdown": None,
            "avg_winner": None,
            "avg_loser": None,
            "avg_hold_time_s": None,
            "avg_slippage_bps": None,
            "maker_ratio": None,
        }
        if n == 0:
            return base

        pnls = [t.pnl for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]

        base["win_rate"] = len(wins) / n if n >= _MIN_TRADES else None
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        base["profit_factor"] = (
            gross_profit / gross_loss if gross_loss > 0 and n >= _MIN_TRADES else None
        )
        base["expectancy"] = sum(pnls) / n if n >= _MIN_TRADES else None

        # Sharpe / Sortino (daily PnL series, annualized)
        if n >= _MIN_TRADES:
            mean_pnl = sum(pnls) / n
            variance = sum((p - mean_pnl) ** 2 for p in pnls) / n
            std_pnl = math.sqrt(variance) if variance > 0 else 0.0
            base["sharpe"] = (mean_pnl / std_pnl * math.sqrt(365)) if std_pnl > 0 else None
            neg_sq = [(p - mean_pnl) ** 2 for p in pnls if p < mean_pnl]
            down_std = math.sqrt(sum(neg_sq) / len(neg_sq)) if neg_sq else 0.0
            base["sortino"] = (mean_pnl / down_std * math.sqrt(365)) if down_std > 0 else None

        # Max drawdown
        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for p in pnls:
            cum += p
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > max_dd:
                max_dd = dd
        base["max_drawdown"] = max_dd

        base["avg_winner"] = sum(wins) / len(wins) if wins else None
        base["avg_loser"] = sum(losses) / len(losses) if losses else None
        base["avg_hold_time_s"] = sum(t.duration_s for t in trades) / n
        base["avg_slippage_bps"] = sum(t.slippage_bps for t in trades) / n
        base["maker_ratio"] = sum(1 for t in trades if t.is_maker) / n

        return base
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_performance.py -v
```

Expected: 7/7 PASSED.

- [ ] **Step 5: Commit**

```bash
git add performance.py tests/test_performance.py
git commit -m "feat: add PerformanceTracker — win rate, profit factor, Sharpe, Sortino, drawdown"
```

---

### Task 9: PortfolioMonitor

**Files:**
- Modify: `portfolio.py` (rename class, paper balance, circuit breaker adaptation)
- Modify: `tests/test_portfolio.py` (update class name, add paper balance tests)

**Interfaces:**
- Consumes: `Config`, `PerformanceTracker` (Task 8), `ExecutionEngine` (Task 6), `CoinbaseGateway` (Task 3)
- Produces: `PortfolioMonitor` (renamed from `PortfolioSupervisor`) with same public API plus:
  - `equity: float` property — returns `_paper_balance`
  - `record_trade(stats: TradeStats) -> None` — updates paper balance + calls performance_tracker
  - Circuit breaker `_fire_circuit_breaker` cancels paper orders (no real gateway calls)
  - Alias `PortfolioSupervisor = PortfolioMonitor` for backward compat

- [ ] **Step 1: Update `tests/test_portfolio.py`**

Add these tests (keep existing tests, update class import):

```python
# At top of tests/test_portfolio.py, change import to:
from portfolio import PortfolioMonitor, PortfolioSupervisor

# Add these tests at the bottom:

def test_portfolio_monitor_alias():
    assert PortfolioSupervisor is PortfolioMonitor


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


def test_record_trade_updates_paper_balance():
    from models import TradeStats
    cfg = MagicMock()
    cfg.PAPER_BALANCE = 10000.0
    cfg.DAILY_DRAWDOWN_LIMIT = 0.02
    cfg.MAX_CONSECUTIVE_LOSSES = 3
    pm = PortfolioMonitor(cfg)
    stats = TradeStats("long", 50000.0, 50200.0, 1, 200.0, 1.0, 300.0, 3, 0.0)
    pm.record_trade(stats)
    assert pm.equity == 10200.0
```

Also update all `PortfolioSupervisor(` to `PortfolioMonitor(` in existing tests, and update any `FeatureSnapshot` fixture to include `vwap=100_000.0, poc_price=99_900.0`.

- [ ] **Step 2: Run — verify fail**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_portfolio.py -v 2>&1 | head -20
```

- [ ] **Step 3: Update `portfolio.py`**

Make these changes to the existing `portfolio.py`:

**a)** Rename class `PortfolioSupervisor` → `PortfolioMonitor` throughout the file.

**b)** Add `__init__` parameters and instance variables:

```python
def __init__(self, config) -> None:
    self._config = config
    self.halt: bool = False
    self.daily_drawdown: float = 0.0
    self.open_position = None
    self._paper_balance: float = float(getattr(config, "PAPER_BALANCE", 10000.0))
    self._daily_pnl: float = 0.0
    self._consecutive_losses: int = 0
    self._shutdown_requested: bool = False
    self._last_reset_date = None
    self._performance_tracker = None
```

**c)** Add `equity` property:

```python
@property
def equity(self) -> float:
    return self._paper_balance
```

**d)** Update `record_trade` to also update `_paper_balance`:

```python
def record_trade(self, trade_stats: TradeStats) -> None:
    pnl = trade_stats.pnl
    self._daily_pnl += pnl
    self._paper_balance += pnl
    if self._paper_balance > 0:
        self.daily_drawdown = max(0.0, -self._daily_pnl / self._paper_balance)

    if pnl >= 0:
        self._consecutive_losses = 0
    else:
        self._consecutive_losses += 1
        if self._consecutive_losses >= self._config.MAX_CONSECUTIVE_LOSSES:
            self._halt(f"consecutive losses {self._consecutive_losses}")

    if self.daily_drawdown >= self._config.DAILY_DRAWDOWN_LIMIT:
        self._halt(f"daily drawdown {self.daily_drawdown:.2%}")

    if self._performance_tracker is not None:
        self._performance_tracker.record_trade(trade_stats)
```

**e)** Add `set_performance_tracker`:

```python
def set_performance_tracker(self, pt) -> None:
    self._performance_tracker = pt
```

**f)** Replace `_fire_circuit_breaker` — remove `gateway.send(...)` calls (no real orders in paper mode):

```python
async def _fire_circuit_breaker(self, reason: str, gateway,
                                metrics_queue: asyncio.Queue) -> None:
    self.halt = True
    logger.critical("Circuit breaker fired: %s", reason)
    await metrics_queue.put({
        "event": "circuit_breaker", "ts": time.time(), "reason": reason,
    })
    # Paper mode: cancel all simulated orders via execution_engine if available
    if self._execution_engine is not None:
        await self._execution_engine.cancel_all()
    raise SystemExit(f"Circuit breaker: {reason}")
```

Add `self._execution_engine = None` to `__init__` and method:

```python
def set_execution_engine(self, eng) -> None:
    self._execution_engine = eng
```

**g)** Update `_check_triggers` — remove `snapshot.equity` / `snapshot.margin_used` dependency (use `self.equity` for paper balance; margin circuit breaker reads as 0 in paper mode):

```python
def _check_triggers(self, snapshot, gateway) -> str | None:
    cfg = self._config
    if self._paper_balance > 0:
        self.daily_drawdown = max(0.0, -self._daily_pnl / self._paper_balance)
    heartbeat_age = time.monotonic() - gateway.last_heartbeat_ts

    if self.daily_drawdown >= cfg.DAILY_DRAWDOWN_LIMIT:
        return f"daily_drawdown={self.daily_drawdown:.3f}"
    if self._consecutive_losses >= cfg.MAX_CONSECUTIVE_LOSSES:
        return f"consecutive_losses={self._consecutive_losses}"
    if heartbeat_age >= cfg.HEARTBEAT_TIMEOUT_S:
        return f"heartbeat_age={heartbeat_age:.1f}s"
    if self._shutdown_requested:
        return "shutdown_requested"
    return None
```

**h)** At bottom of file, add alias:

```python
PortfolioSupervisor = PortfolioMonitor
```

- [ ] **Step 4: Run — verify pass**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/test_portfolio.py -v
```

Expected: all tests PASSED.

- [ ] **Step 5: Commit**

```bash
git add portfolio.py tests/test_portfolio.py
git commit -m "feat: rename PortfolioSupervisor→PortfolioMonitor; paper balance tracking; remove real-order circuit breaker calls"
```

---

### Task 10: Pipeline Wiring + Cleanup

**Files:**
- Modify: `main.py` (full rewrite)
- Modify: `tests/replay.py` (update for Coinbase message format)
- Create: `.env.example`
- Modify: `risk.py` (rename `RiskEngine` → `RiskManager`, add alias)

**Interfaces:**
- Consumes: all components from Tasks 1–9
- Produces: runnable `main.py`; updated `replay.py` that accepts Coinbase JSONL

- [ ] **Step 1: Rename `RiskEngine` → `RiskManager` in `risk.py`**

In `risk.py`, rename the class:
```python
class RiskManager:   # was RiskEngine
```
At the bottom of `risk.py`, add:
```python
RiskEngine = RiskManager  # backward-compat alias
```
Update `tests/test_risk.py` import to use `RiskManager` (or keep `RiskEngine` — alias handles it).

- [ ] **Step 2: Write `main.py`**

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
    "heartbeat",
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
    trade_manager.set_performance_tracker(performance_tracker)
    execution_engine.set_trade_manager(trade_manager)

    # ── Startup: fetch contract specs ─────────────────────────────────────────
    gw_task = asyncio.create_task(gateway.run())
    while not gateway.connected:
        await asyncio.sleep(0.1)

    product = await gateway.get_product()
    contract_value = float(product.get("base_increment", "0.001"))
    logger.info("Product %s: base_increment=%s", config.SYMBOL, contract_value)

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
        sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
```

- [ ] **Step 3: Create `.env.example`**

```bash
cat > /Users/sebastian.seoane/Desktop/deribit_bot/.env.example << 'EOF'
# Coinbase CDP API Key (from https://portal.cdp.coinbase.com)
CDP_KEY_NAME=organizations/YOUR_ORG_ID/apiKeys/YOUR_KEY_ID
# Paste PEM private key with literal \n (not actual newlines)
CDP_PRIVATE_KEY=-----BEGIN EC PRIVATE KEY-----\nYOUR_KEY_HERE\n-----END EC PRIVATE KEY-----

# Trading settings
SYMBOL=BTC-PERP-INTX
PAPER_BALANCE=10000.0
MAX_LEVERAGE=3.0
DAILY_DRAWDOWN_LIMIT=0.02
MAX_CONSECUTIVE_LOSSES=3
MIN_TRADE_INTERVAL_S=300

# Logging
LOG_DIR=logs
LOG_RETAIN_DAYS=30
EOF
```

- [ ] **Step 4: Update `tests/replay.py`** — update the synthetic demo to produce Coinbase-format messages. Replace Deribit channel names with Coinbase channel names in the demo data generator:

```python
# In tests/replay.py, update _synthetic_messages() or equivalent to produce:
# {"channel": "ticker", "events": [{"type": "update", "tickers": [...]}]}
# {"channel": "market_trades", "events": [{"type": "update", "trades": [...]}]}
# {"channel": "candles", "events": [{"type": "update", "candles": [...]}]}
# {"channel": "l2_data", "sequence_num": 0, "events": [{"type": "snapshot", "updates": [...]}]}
```

Read the existing `tests/replay.py` first, then update the message format constants to match Coinbase WebSocket format. The overall harness structure (demo mode / file mode) stays the same.

- [ ] **Step 5: Run full test suite**

```bash
cd /Users/sebastian.seoane/Desktop/deribit_bot && pytest tests/ -v 2>&1 | tail -30
```

Expected: all tests pass. Fix any import errors (e.g., remaining references to `ExchangeGateway`, `FeatureStore`, `RiskEngine`, `PortfolioSupervisor` — all have backward-compat aliases).

- [ ] **Step 6: Commit**

```bash
git add main.py risk.py .env.example tests/replay.py tests/test_risk.py
git commit -m "feat: wire Coinbase Advanced Trade pipeline; rename RiskEngine→RiskManager; update replay for Coinbase format"
```

---

## Self-Review Notes

- **Spec coverage:** All 10 classes from spec implemented. VWAP, Volume Profile, POC ✓. Signal score 85 threshold ✓. 4-state FSM ✓. Circuit breakers ✓. Performance metrics ✓.
- **Type consistency:** `PaperOrder` used in Task 6 execution.py and referenced from trade_manager.py via `self._exec.paper_orders`. `TradeStats.is_maker` field added in Task 1.
- **Backward compat aliases:** `FeatureStore = FeatureEngine`, `RiskEngine = RiskManager`, `PortfolioSupervisor = PortfolioMonitor` prevent existing test breakage.
- **Trades_fill_queue:** fed by `demux_task` copying `market_trades` messages. `ExecutionEngine.run()` reads both `sized_signal_queue` and `trades_fill_queue`. The `exec_task` and fill loop share the same `ExecutionEngine.run()` call.
- **Equity injection:** `market_data.set_equity_source(lambda: portfolio_monitor.equity)` called in `main.py` before launching tasks.

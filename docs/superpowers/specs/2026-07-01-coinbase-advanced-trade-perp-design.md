# Coinbase Advanced Trade BTC-PERP-INTX Paper Trading Bot — Design Spec

**Date:** 2026-07-01
**Status:** Approved

---

## Overview

Migrate the existing Deribit BTC_USDC-PERPETUAL async Python trading bot to Coinbase Advanced Trade Perpetuals (`BTC-PERP-INTX`). Replace the exchange-specific layers (gateway, execution) while preserving all signal, feature, risk, and portfolio logic. The result is a paper trading bot: it consumes real Coinbase market data via WebSocket but simulates all order fills in-memory — no real orders are ever sent to the exchange.

---

## General Requirements

- Python 3.12+
- `asyncio` throughout — single process, no threads
- All inter-component communication via `asyncio.Queue`
- Type hints on all public methods
- Dataclasses for all data transfer objects
- Structured JSON logging via `MetricsLogger` (rotating JSONL)
- Graceful shutdown on SIGINT/SIGTERM
- Automatic reconnect with exponential backoff on disconnect

---

## Architecture

### Migration Approach

In-place rewrite within the existing `deribit_bot/` directory. Git history preserved. All 117 existing tests kept — those covering unchanged modules remain valid; exchange-specific tests are replaced.

### Component Map

| Class | File | Status |
|-------|------|--------|
| `CoinbaseGateway` | `gateway.py` | **Full rewrite** |
| `MarketDataEngine` | `market_data.py` | **Significant update** — channel remapping |
| `OrderBookEngine` | `order_book.py` | **New** — dedicated L2 book |
| `FeatureEngine` | `feature_store.py` | **Update** — add VWAP, volume profile |
| `ResearchEngine` | `research.py` | **Minor update** — signal weights |
| `SignalEngine` | `signal_engine.py` | **Minor update** — class rename in imports |
| `RiskManager` | `risk.py` | **Keep** — rename class only |
| `ExecutionEngine` | `execution.py` | **Full rewrite** — paper fill simulation |
| `TradeManager` | `trade_manager.py` | **New** — owns 4-state exit FSM |
| `PortfolioMonitor` | `portfolio.py` | **Update** — add PerformanceTracker |
| `PerformanceTracker` | `performance.py` | **New** — metrics aggregation |
| `MetricsLogger` | `metrics.py` | **Keep as-is** |
| `Config` | `config.py` | **Update** — CDP keys, Coinbase URLs |
| All models | `models.py` | **Update** — new fields |
| Pipeline | `main.py` | **Update** — new wiring |

### Unchanged (no modification)

`metrics.py`, `risk.py` (logic only — rename `RiskEngine` → `RiskManager`), `signal_engine.py` (logic only), all existing tests for unchanged modules, `tests/replay.py`

---

## CoinbaseGateway

### Connection

- **WebSocket URL:** `wss://advanced-trade-ws.coinbase.com`
- **Reconnect:** Exponential backoff starting at 1s, doubling each attempt, capped at 60s
- **State:** `gateway.connected: bool`, `gateway.last_heartbeat_ts: float`, `gateway.last_roundtrip_ms: float`

### Authentication

CDP API keys use EC private key (PEM) + key name. Every subscribe message is JWT-signed:

```python
# JWT payload
{
    "sub": api_key_name,          # e.g. "organizations/xxx/apiKeys/yyy"
    "iss": "cdp",
    "nbf": int(time.time()),
    "exp": int(time.time()) + 120,
    "uri": ""                     # empty string for WebSocket
}
# Header: {"kid": api_key_name, "nonce": str(uuid4())}
# Algorithm: ES256
```

JWT is regenerated for each subscribe call (120s TTL).

### Subscribe Protocol

Each channel subscribed individually:

```json
{
    "type": "subscribe",
    "product_ids": ["BTC-PERP-INTX"],
    "channel": "level2",
    "api_key": "organizations/xxx/apiKeys/yyy",
    "timestamp": "1234567890",
    "signature": "<jwt>"
}
```

### Channels

| Channel | Purpose |
|---------|---------|
| `heartbeat` | Connection liveness (fires every second) |
| `level2` | L2 order book snapshots and diffs |
| `market_trades` | Individual trade prints |
| `ticker` | Best bid/ask, last price, mark price, funding rate |
| `candles` | 1-minute OHLCV candles (aggregated to 3-minute in MarketDataEngine) |
| `user` | Real account position data (authenticated; not used for paper fills) |

### REST (startup only)

One `GET /api/v3/brokerage/products/BTC-PERP-INTX` call at startup to fetch:
- `contract_expiry_type` — confirm perpetual
- `base_increment` — minimum order size
- `quote_increment` — tick size

No other REST calls. All order management is in-memory (paper trading).

### Message Routing

All incoming messages placed on `gateway.raw_queue`. `demux_task` in `main.py` routes by `channel` field:
- Everything → `market_queue` (including `user` channel events for account state logging)

Paper fill events are NOT sourced from the WebSocket. `ExecutionEngine` detects fills internally (by comparing trade prices against open paper order prices) and places fill notifications directly on `user_changes_queue`.

---

## OrderBookEngine

New dedicated class (`order_book.py`) that manages the L2 book state.

- Applies Coinbase `snapshot` and `l2_data` (update) events
- Maintains sorted `bids: list[tuple[float, float]]` and `asks: list[tuple[float, float]]` (price, size)
- Removes levels when `new_quantity == "0"`
- Exposes: `mid_price`, `best_bid`, `best_ask`, `spread_bps`, `top_n_bids(n)`, `top_n_asks(n)`
- Sequence number validation — logs a warning and requests a fresh snapshot if a gap is detected

Previously L2 book logic lived in `market_data.py`. Splitting it out gives `MarketDataEngine` a single routing responsibility and makes the book independently testable.

---

## MarketDataEngine

Consumes `market_queue`, routes events by `channel` to the appropriate handler, and assembles `MarketSnapshot` objects for the feature pipeline.

**Channel → handler mapping:**

| Channel | Handler |
|---------|---------|
| `l2_data` | `OrderBookEngine.apply()` |
| `market_trades` | `_handle_trades()` → appends to `last_trades` deque |
| `ticker` | `_handle_ticker()` → updates best bid/ask, mark price, funding rate |
| `candles` | `_handle_candles()` → accumulates 1-minute bars, emits 3-minute bars every 3 bars |
| `heartbeat` | `gateway.update_heartbeat()` |
| `user` | Forwarded to `user_changes_queue` (already done in demux) |

Publishes a `MarketSnapshot` to `feature_queue` on every 3-minute candle close (every third 1-minute candle). The 3-minute bar is: `open` from first bar, `high` from max of three, `low` from min of three, `close` from last bar, `volume` summed.

---

## FeatureEngine

Renamed from `FeatureStore`. Adds three new computations:

### VWAP (session)

Cumulative `(price × size) / size` across all `market_trades` since midnight UTC. Resets at 00:00 UTC. Exposed as `FeatureSnapshot.vwap`.

### Volume Profile

Dict of `int(price / 100) * 100 → cumulative_volume` for the session. The `poc_price` (Point of Control — bucket with highest volume) is derived and exposed as `FeatureSnapshot.poc_price`. Resets daily.

### Rolling Volume Percentile

Already implemented as `volume_percentile`. No change.

### Unchanged Features

All existing features remain: OFI, weighted OFI, queue imbalance, book pressure, bid/ask ratio, buyer/seller aggression, trade delta, Bollinger Bands, bandwidth percentile, ATR-14, realized volatility, spread BPS, top-5 depth.

---

## Signal Scoring (ResearchEngine)

Scoring weights updated to match spec:

| Component | Weight |
|-----------|--------|
| Weighted OFI | 25% |
| Trade Aggression | 20% |
| Compression (bandwidth percentile < 5%) | 15% |
| Funding rate acceptability | 10% |
| Volume Expansion | 10% |
| Book Pressure | 10% |
| Spread Quality | 5% |
| Market Regime | 5% |
| Open Interest change | 5% |

Entry threshold: **score ≥ 85**. Structure of `ResearchEngine` and `SignalEngine` unchanged.

### Entry Filters

**Long:** bandwidth_percentile < 5%, candle closes above BB upper, weighted_ofi > 0, delta_vol > 0, aggressive_buy_pct > 0.5, top5_bid_depth_usd ≥ MIN_BOOK_DEPTH_USD, spread_bps ≤ MAX_SPREAD_BPS, funding_rate ≤ MAX_FUNDING_LONG, score ≥ 85

**Short:** bandwidth_percentile < 5%, candle closes below BB lower, weighted_ofi < 0, delta_vol < 0, aggressive_sell_pct > 0.5, top5_ask_depth_usd ≥ MIN_BOOK_DEPTH_USD, spread_bps ≤ MAX_SPREAD_BPS, funding_rate ≥ -MAX_FUNDING_SHORT, score ≥ 85

---

## ExecutionEngine (Paper Trading)

Owns paper order lifecycle. No REST API calls.

### PaperOrder Dataclass

```python
@dataclass
class PaperOrder:
    id: str                  # uuid4
    direction: str           # "long" | "short"
    price: float
    contracts: int
    order_type: str          # "limit"
    reduce_only: bool
    post_only: bool
    status: str              # "open" | "filled" | "cancelled"
    placed_at: float         # time.monotonic()
    fill_price: float | None = None
    is_maker: bool = True
```

### Fill Simulation

On every `market_trades` event, for each open paper order:
- **Post-only buy limit at price P:** fill when a trade prints at `trade.price ≤ P`. Fill price = `P` (maker fill, no slippage).
- **Post-only sell limit at price P:** fill when a trade prints at `trade.price ≥ P`. Fill price = `P`.
- **Aggressive (crossing) limit:** fills immediately at order placement if current best ask ≤ buy price (or best bid ≥ sell price). Fill price = best ask / best bid at placement time.

### Adaptive Passive Entry

1. Place post-only limit at current best bid (long) or best ask (short)
2. Poll every 100ms; if fill detected, open position and transition to `_state_entered()`
3. If book moves >1 tick or urgency threshold exceeded: cancel and repost
4. Urgency = `1.0 + time_in_queue / MAX_QUEUE_SECS`; cross spread if urgency > `URGENCY_CROSS_THRESHOLD`
5. If deadline (`MAX_QUEUE_SECS`) exceeded: cancel, discard signal

### Never Use Market Orders

All fills, including stop triggers, use limit orders. Stop trigger sends an aggressive limit at `mark_price ± MAX_SLIPPAGE_PCT`. Slippage recorded in `TradeStats`.

---

## TradeManager

New file (`trade_manager.py`). Owns the 4-state exit FSM. Previously this logic lived in `execution.py`.

### FSM States

| State | Value | Description |
|-------|-------|-------------|
| `ENTERED` | 0 | Initial stop + TP1 resting limit placed |
| `TP1_HIT` | 1 | TP1 filled, 50% closed, stop moved to breakeven |
| `TRAILING` | 2 | ATR trailing stop active |
| `TP2_RESTING` | 3 | Price crossed TP2, resting limit placed |

### Transitions

- **ENTERED → TP1_HIT:** TP1 paper order fills → close 50% of position, move stop to `entry_price ± (entry_price × 0.0002)` (breakeven + fees)
- **TP1_HIT → TRAILING:** First call to `update_trail()` after TP1
- **TRAILING → TP2_RESTING:** `mark_price > tp2` (long) or `< tp2` (short) → cancel trailing stop, place resting limit at `tp2`
- **Any state → closed:** Stop fills or TP2 fills → `_close_position()`, archive `TradeStats`

### Stop Distance by Regime

| Regime | Stop Mult | Trail Mult |
|--------|-----------|------------|
| Low Volatility | 1.5× ATR | 2.0× ATR |
| Normal Volatility | 1.5× ATR | 2.0× ATR |
| High Volatility | 2.0× ATR | 2.5× ATR |

### update_trail()

Called every 10s from `main.py`. Ratchets trailing stop in the favorable direction only. Stop trigger fires an aggressive limit (not market) at `mark_price ± (mark_price × MAX_SLIPPAGE_PCT)`.

---

## RiskManager

Logic unchanged from `RiskEngine`. Rename only. Key formula:

```
risk_dollars = equity × 0.01
stop_distance = atr_14 × regime.stop_mult
raw_contracts = floor(risk_dollars × mark_price / (stop_distance × contract_value))
contracts = max(1, min(raw_contracts, floor(equity × MAX_LEVERAGE / contract_value)))
```

Rejects if: supervisor halted, open position exists, stop distance ≤ 0, leverage > MAX_LEVERAGE, insufficient margin.

---

## PortfolioMonitor

Updated from `PortfolioSupervisor`. Holds a `PerformanceTracker` instance. Logs full performance snapshot to `metrics_queue` every 5 minutes.

### Circuit Breakers (unchanged)

| Breaker | Threshold | Action |
|---------|-----------|--------|
| Daily drawdown | ≥ 2% | Halt + emergency log |
| Margin usage | ≥ 90% | Halt |
| Consecutive losses | ≥ 3 | Halt |
| Heartbeat timeout | ≥ 15s since last heartbeat | Halt |
| Latency | ≥ 2000ms roundtrip | Halt |

Circuit breakers read `gateway.last_heartbeat_ts` and `gateway.last_roundtrip_ms` directly (not cached copies).

---

## PerformanceTracker

New `performance.py` module. Fed via `record_trade(stats: TradeStats)`.

**Tracked metrics:**

- Win rate (`winning_trades / total_trades`)
- Profit factor (`gross_profit / gross_loss`)
- Expectancy (`mean(pnl_per_trade)`)
- Sharpe ratio (annualized, daily PnL series, `mean / std × sqrt(365)`)
- Sortino ratio (downside deviation only: `mean / downside_std × sqrt(365)`)
- Max drawdown (peak-to-trough on cumulative PnL curve)
- Average winner / average loser
- Average hold time (seconds)
- Execution slippage (mean `slippage_bps` across all trades)
- Maker vs taker ratio (fills flagged `is_maker=True/False` in `PaperOrder`)

All metrics return `None` / `0.0` until minimum sample threshold (5 trades).

---

## Models

### Updated FeatureSnapshot Fields (additions)

```python
vwap: float                   # session VWAP
poc_price: float              # point of control from volume profile
```

### New PaperOrder Dataclass

Defined in `models.py`. See ExecutionEngine section above.

### Updated MarketSnapshot

`funding_rate` field retained (sourced from the `ticker` channel; Coinbase includes perpetual funding details in ticker events for perpetual products). `open_interest` sourced from the same `ticker` event. `equity` is the current paper portfolio balance maintained by `PortfolioMonitor` (starts at `PAPER_BALANCE`, adjusted by simulated PnL after each trade closes). `MarketDataEngine` reads `equity` from `PortfolioMonitor` when assembling each `MarketSnapshot`.

---

## Config

### New Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CDP_KEY_NAME` | required | CDP API key name (`organizations/xxx/apiKeys/yyy`) |
| `CDP_PRIVATE_KEY` | required | EC private key PEM (newlines as `\n`) |
| `SYMBOL` | `BTC-PERP-INTX` | Product ID |
| `PAPER_BALANCE` | `10000.0` | Starting paper USDC balance |

### Removed Variables

`DERIBIT_CLIENT_ID`, `DERIBIT_CLIENT_SECRET`, `DERIBIT_TESTNET`

### Unchanged Variables

All other config fields remain: `MAX_LEVERAGE`, `LIQ_SAFETY_RATIO`, `MAX_FUNDING_LONG`, `MAX_FUNDING_SHORT`, `MAX_SPREAD_BPS`, `MIN_BOOK_DEPTH_USD`, `MIN_VOLUME_PERCENTILE`, `MAX_BOOK_IMBALANCE`, `MIN_TRADE_INTERVAL_S`, `MAX_QUEUE_SECS`, `URGENCY_CROSS_THRESHOLD`, `MAX_SLIPPAGE_PCT`, `DAILY_DRAWDOWN_LIMIT`, `MARGIN_USAGE_LIMIT`, `MAX_CONSECUTIVE_LOSSES`, `HEARTBEAT_TIMEOUT_S`, `LATENCY_HALT_MS`, `LOG_DIR`, `LOG_RETAIN_DAYS`

---

## Pipeline (main.py)

Queue topology unchanged. Task names updated to reflect new class names:

```
gateway.raw_queue → demux_task → market_queue → market_data_task → feature_queue
                                              → user_changes_queue
feature_queue → feature_task (FeatureEngine) → research_queue
research_queue → research_task (ResearchEngine) → signal_queue
signal_queue → signal_task (SignalEngine + RiskManager) → sized_queue
sized_queue → exec_task (ExecutionEngine + TradeManager)
10s ticker → trail_task (TradeManager.update_trail)
300s ticker → perf_task (PortfolioMonitor logs performance snapshot)
always → metrics_task (MetricsLogger)
```

Startup sequence:
1. Load config, create `CoinbaseGateway`
2. Wait for `gateway.connected`
3. `GET /api/v3/brokerage/products/BTC-PERP-INTX` — fetch contract specs
4. Subscribe all channels
5. Launch all tasks

---

## Logging

Every structured log event includes:

```json
{
    "ts": 1751234567.89,
    "event": "signal_generated",
    "score": 87.3,
    "regime": "Normal",
    "weighted_ofi": 142.5,
    "spread_bps": 2.1,
    "atr": 215.0,
    "stop": 98540.0,
    "pnl": 0.0,
    "latency_ms": 12.4,
    "vwap": 99120.0,
    "poc_price": 99000.0
}
```

Performance snapshot logged every 5 minutes to `metrics_queue` with all `PerformanceTracker` fields.

---

## Testing

- Existing tests for `FeatureEngine`, `ResearchEngine`, `SignalEngine`, `RiskManager`, `PortfolioMonitor`, `MetricsLogger` kept and updated for renamed classes/fields
- New tests: `OrderBookEngine` (snapshot apply, delta apply, gap detection), `CoinbaseGateway` (JWT construction, subscribe message format, reconnect), `ExecutionEngine` (fill simulation — maker fill, crossing fill, timeout), `TradeManager` (all 4 FSM transitions), `PerformanceTracker` (all metric calculations)
- `tests/replay.py` updated to consume Coinbase WebSocket JSONL format

---

## File Structure

```
deribit_bot/
├── config.py              # Updated — CDP keys
├── execution.py           # Full rewrite — paper fill simulation
├── feature_store.py       # Updated — VWAP, volume profile
├── gateway.py             # Full rewrite — CoinbaseGateway
├── main.py                # Updated — new wiring
├── market_data.py         # Updated — channel remapping
├── metrics.py             # Unchanged
├── models.py              # Updated — PaperOrder, VWAP fields
├── order_book.py          # New — OrderBookEngine
├── performance.py         # New — PerformanceTracker
├── portfolio.py           # Updated — PortfolioMonitor + PerformanceTracker
├── research.py            # Updated — scoring weights
├── risk.py                # Rename only — RiskManager
├── signal_engine.py       # Minor import update
├── trade_manager.py       # New — FSM, exit management
├── tests/
│   ├── test_config.py
│   ├── test_execution.py  # Rewrite — paper fill tests
│   ├── test_feature_store.py  # Updated
│   ├── test_gateway.py    # Rewrite — JWT, subscribe
│   ├── test_market_data.py    # Updated
│   ├── test_order_book.py # New
│   ├── test_performance.py # New
│   ├── test_portfolio.py  # Updated
│   ├── test_research.py   # Updated weights
│   ├── test_risk.py       # Updated class name
│   ├── test_signal_engine.py  # Updated
│   ├── test_trade_manager.py  # New
│   └── replay.py          # Updated — Coinbase JSONL format
├── docs/superpowers/specs/
│   └── 2026-07-01-coinbase-advanced-trade-perp-design.md
└── .env.example           # Updated — CDP vars
```

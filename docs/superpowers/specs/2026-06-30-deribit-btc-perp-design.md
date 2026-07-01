# Deribit BTC_USDC-PERPETUAL Quantitative Trading System — Design Spec
**Date:** 2026-06-30
**Status:** Approved

---

## Overview

A single-process, fully asynchronous Python trading system for BTC_USDC-PERPETUAL on the Deribit JSON-RPC 2.0 API. The strategy identifies volatility expansion events after periods of market compression (Bollinger Band squeeze) and enters with institutional-grade order flow confirmation. All components communicate via `asyncio.Queue`. No market orders. No pseudocode.

**Target account:** $500 isolated margin (testnet first, promote to production after validation)
**Instrument:** BTC_USDC-PERPETUAL
**API:** Deribit JSON-RPC 2.0 WebSocket
**Testnet:** `wss://test.deribit.com/ws/api/v2`
**Production:** `wss://www.deribit.com/ws/api/v2`
**ML filter:** Deferred to a later phase

---

## Architecture

Single-process asyncio. All services are isolated classes communicating via `asyncio.Queue`. `PortfolioSupervisor` and `MetricsLogger` run as parallel coroutines alongside the main pipeline.

### Pipeline (strict linear data flow)

```
Gateway
  ↓ raw JSON-RPC messages
MarketDataEngine   [stale detection, sequence validation, snapshot recovery]
  ↓ MarketSnapshot
FeatureStore       [OFI, ATR, Bollinger Bands, bandwidth percentile, trade aggression]
  ↓ FeatureSnapshot
ResearchEngine     [regime A/B/C classification, signal score 0–100, compression detection]
  ↓ ResearchResult
SignalEngine       [funding filter, liquidity filter, score threshold gate]
  ↓ Signal
RiskEngine         [1% position sizing, stop/TP levels, pre-trade safety checks]
  ↓ SizedSignal
ExecutionEngine    [adaptive passive entry, exit FSM states 0–3]

PortfolioSupervisor  [parallel — monitors all layers, fires circuit breaker]
MetricsLogger        [parallel — structured JSON from all layers]
```

### File Structure

```
deribit_bot/
├── main.py           # Entry point — wires pipeline, manages event loop, graceful shutdown
├── config.py         # All parameters from .env — no hardcoded values anywhere
├── models.py         # All dataclasses: MarketSnapshot, FeatureSnapshot, ResearchResult,
│                     # Signal, SizedSignal, Order, Position, TradeStats, Regime
├── gateway.py        # ExchangeGateway
├── market_data.py    # MarketDataEngine
├── feature_store.py  # FeatureStore
├── research.py       # ResearchEngine
├── signal.py         # SignalEngine
├── risk.py           # RiskEngine
├── execution.py      # ExecutionEngine
├── portfolio.py      # PortfolioSupervisor
├── metrics.py        # MetricsLogger
├── requirements.txt
├── .env.example
├── .gitignore
└── tests/
    ├── __init__.py
    ├── test_features.py
    ├── test_research.py
    ├── test_signal.py
    ├── test_risk.py
    └── replay.py     # Tick-level replay engine for offline validation
```

---

## Section 1: Exchange Gateway (`gateway.py`)

### Responsibility
Single WebSocket connection to Deribit. All other components talk to Deribit exclusively through the gateway. Pure transport layer — no trading logic.

### Connection
- URL from `config.WS_URL` (testnet or production, never hardcoded)
- Auth via `public/auth` with `grant_type=client_credentials`, `client_id`, `client_secret` from `.env`
- Access token stored in memory; refresh at 800s (tokens expire at 900s)

### Request/Response Model
```python
# Every outbound message is JSON-RPC 2.0:
{
    "jsonrpc": "2.0",
    "id": <int>,       # auto-incrementing, unique per request
    "method": "<method>",
    "params": {...}
}

# Pending request map: {id: asyncio.Future}
# Callers: response = await gateway.send(method, params)
```

### Subscriptions
```python
await gateway.subscribe([
    "book.BTC_USDC-PERPETUAL.100ms",
    "trades.BTC_USDC-PERPETUAL.100ms",
    "quote.BTC_USDC-PERPETUAL",
    "ticker.BTC_USDC-PERPETUAL.100ms",
    "perpetual.BTC_USDC-PERPETUAL.100ms",
    "chart.trades.BTC_USDC-PERPETUAL.3",
    "user.changes.BTC_USDC-PERPETUAL.raw",
    "user.portfolio.BTC",
])
# All subscription messages route to gateway.raw_queue (asyncio.Queue[dict])
# Subscriptions are re-registered automatically after every reconnect
```

### Heartbeat
- Send `public/test` every 10s
- Respond to `heartbeat` and `test_request` notifications immediately
- `last_heartbeat_ts` updated on every valid response
- PortfolioSupervisor monitors heartbeat age (circuit breaker at >15s)

### Reconnection
- Exponential backoff: 1s → 2s → 4s → 8s → 16s → 30s cap
- On reconnect: re-authenticate → re-subscribe all active channels
- Log each disconnect/reconnect event to metrics queue

### Interface
```python
class ExchangeGateway:
    raw_queue: asyncio.Queue[dict]
    last_heartbeat_ts: float
    last_roundtrip_ms: float
    connected: bool

    async def connect() -> None
    async def send(method: str, params: dict) -> dict
    async def subscribe(channels: list[str]) -> None
    async def run() -> None   # main receive loop
```

---

## Section 2: Market Data Engine (`market_data.py`)

### Responsibility
Consumes `gateway.raw_queue`. Maintains the canonical `MarketSnapshot`. Detects stale data and sequence gaps. Published to `feature_queue` every time a meaningful update arrives.

### MarketSnapshot Dataclass
```python
@dataclass
class MarketSnapshot:
    timestamp: float                        # exchange timestamp (ms)
    received_at: float                      # local monotonic time
    best_bid: float
    best_ask: float
    mid_price: float
    mark_price: float
    index_price: float
    funding_rate: float
    next_funding_ts: int
    open_interest: float
    open_interest_change: float             # vs previous snapshot
    bids: list[tuple[float, float]]         # top 20 (price, size) sorted descending
    asks: list[tuple[float, float]]         # top 20 (price, size) sorted ascending
    last_trades: deque                      # rolling 500 trades (price, size, direction)
    candles_3m: deque                       # rolling 500 completed 3-min OHLCV candles
    equity: float
    margin_used: float
    unrealized_pnl: float
    realized_pnl_today: float
    is_stale: bool
```

### Stale Detection
- If no snapshot update within 5s: set `is_stale = True`
- `SignalEngine` checks `is_stale` before every evaluation — no signals on stale data
- On reconnect: request fresh L2 snapshot via `public/get_order_book` before clearing stale flag

### Sequence Validation
- Track `change_id` on every `book.*` update
- Any gap (expected `change_id` ≠ received): trigger snapshot recovery
- Snapshot recovery: call `public/get_order_book`, rebuild full L2 from response

### Interface
```python
class MarketDataEngine:
    snapshot: MarketSnapshot               # current state, updated in place

    async def run(raw_queue: Queue, feature_queue: Queue) -> None
```

---

## Section 3: Feature Store (`feature_store.py`)

### Responsibility
Consumes `MarketSnapshot`. Computes all tradeable features. Outputs `FeatureSnapshot`. No side effects — pure computation on rolling windows. All rolling windows: `collections.deque(maxlen=500)`.

### Order Flow Imbalance (top-5 levels)
```
raw_OFI         = Σ bid_size[i] - Σ ask_size[i]                         (i=0..4)
weighted_OFI    = Σ bid_size[i]×(1/rank_i) - Σ ask_size[i]×(1/rank_i)  (rank_i = i+1)
queue_imbalance = (bid_vol - ask_vol) / (bid_vol + ask_vol)
book_pressure   = weighted_OFI / total_top5_depth
bid_ask_ratio   = bid_vol / ask_vol
```

### Trade Aggression (rolling 100-trade window)
```
buyer_vol          = Σ size where direction == 'buy'
seller_vol         = Σ size where direction == 'sell'
delta_vol          = buyer_vol - seller_vol
aggressive_buy_pct = buyer_vol / (buyer_vol + seller_vol)
aggressive_sell_pct= 1 - aggressive_buy_pct
```

### Volatility Features (rolling 500 3-min candles)
```
BB_mid, BB_upper, BB_lower = 20-period Bollinger Bands on close prices
bandwidth           = (BB_upper - BB_lower) / BB_mid
bandwidth_percentile= percentile_rank(bandwidth, history_500)
ATR_14              = 14-period Wilder ATR (1/14 smoothing)
realized_vol_20     = std(log_returns[-20:]) × √(105120)   # annualized, 3-min bars
ATR_percentile      = percentile_rank(ATR_14, history_500)
volume_percentile   = percentile_rank(candle.volume, history_500)
```

### Spread Quality
```
spread_bps = (best_ask - best_bid) / mid_price × 10000
```

### FeatureSnapshot Dataclass
```python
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
```

---

## Section 4: Research Engine (`research.py`)

### Responsibility
Consumes `FeatureSnapshot`. Classifies market regime. Detects volatility compression. Computes directional signal scores (0–100). Outputs `ResearchResult`.

### Regime Classification
```python
@dataclass
class Regime:
    label: str         # 'A' | 'B' | 'C'
    stop_mult: float   # ATR multiplier for initial stop
    trail_mult: float  # ATR multiplier for trailing stop
    score_threshold: float   # minimum score to pass SignalEngine
    urgency_mult: float      # execution urgency scaling

# Rules:
Regime A (Low Vol):   atr_percentile < 33 AND bandwidth_percentile < 33
                      stop=1.0× trail=1.5× threshold=90 urgency=0.5
Regime C (High Vol):  atr_percentile > 66 OR  bandwidth_percentile > 66
                      stop=2.0× trail=2.5× threshold=80 urgency=1.5
Regime B (Normal):    everything else
                      stop=1.5× trail=2.0× threshold=85 urgency=1.0
```

### Compression Detection
```
squeeze_active = bandwidth_percentile < 5.0
```

### Signal Scoring (0–100, weighted sum)
Each component is normalized to 0–100 before weighting:

| Component | Weight | Normalization |
|---|---|---|
| weighted_OFI | 25% | tanh(weighted_ofi / σ_ofi_100) × 50 + 50 |
| trade_aggression | 20% | aggressive_buy/sell_pct × 100 |
| compression | 15% | 100 if squeeze_active else 0 |
| funding_alignment | 10% | 100 if funding favors direction else 0 |
| volume_expansion | 10% | volume_percentile |
| book_pressure | 10% | tanh(book_pressure / σ_bp_100) × 50 + 50 |
| regime | 5% | A=50, B=75, C=100 |
| spread_quality | 5% | max(0, 100 - spread_bps × 10) |
| OI_confirmation | 5% | 100 if OI increasing in signal direction else 0 |

Long score uses buyer-side OFI/aggression; short score uses seller-side.

### ResearchResult Dataclass
```python
@dataclass
class ResearchResult:
    timestamp: float
    regime: Regime
    squeeze_active: bool
    long_score: float
    short_score: float
    features: FeatureSnapshot
```

---

## Section 5: Signal Engine (`signal.py`)

### Responsibility
Final entry gate. Applies all filters. Emits `Signal` only when every condition passes. Logs rejection reason for every dropped result.

### Entry Conditions (ALL must pass)

**Score gate (regime-adaptive):**
```
long:  long_score  ≥ regime.score_threshold
short: short_score ≥ regime.score_threshold
```

**Order flow direction:**
```
Long:  weighted_ofi > 0 AND delta_vol > 0 AND aggressive_buy_pct > 0.55
Short: weighted_ofi < 0 AND delta_vol < 0 AND aggressive_sell_pct > 0.55
```

**Squeeze required:**
```
squeeze_active == True
```

**Funding filter:**
```
Long:  funding_rate < config.MAX_FUNDING_LONG    # default +0.0001 (1 bps per 8h)
Short: funding_rate > -config.MAX_FUNDING_SHORT  # default -0.0001
```

**Liquidity filter:**
```
spread_bps         < config.MAX_SPREAD_BPS           # default 10
top5_bid_depth_usd > config.MIN_BOOK_DEPTH_USD       # default 5000
top5_ask_depth_usd > config.MIN_BOOK_DEPTH_USD
volume_percentile  > config.MIN_VOLUME_PERCENTILE    # default 20
queue_imbalance    < config.MAX_BOOK_IMBALANCE       # default 0.80
```

**Cooldown:**
```
now - last_trade_ts > config.MIN_TRADE_INTERVAL_S    # default 300s
```

**No existing position:**
```
portfolio.open_position is None
```

### Signal Dataclass
```python
@dataclass
class Signal:
    timestamp: float
    direction: str              # 'long' | 'short'
    score: float
    regime: Regime
    features: FeatureSnapshot
    research: ResearchResult
    rejection_reason: str | None  # None = valid signal
```

---

## Section 6: Risk Engine (`risk.py`)

### Responsibility
Sizes the position. Computes stop and take-profit levels. Performs pre-trade safety checks. Emits `SizedSignal` or rejects.

### Position Sizing
```python
risk_dollars   = equity × 0.01                          # exactly 1%
stop_distance  = atr_14 × regime.stop_mult              # ATR-based, regime-adapted
contracts      = max(1, floor(risk_dollars / stop_distance))

# BTC_USDC-PERPETUAL: contract value = $1 per contract
# (verify via public/get_instrument on startup)
notional       = contracts
max_contracts  = floor((equity × config.MAX_LEVERAGE) / 1)   # 3× default
contracts      = min(contracts, max_contracts)
```

### Stop & Take-Profit Levels
```python
# Long:
initial_stop = entry - (atr_14 × regime.stop_mult)
tp1          = entry + (atr_14 × 1.5)
tp2          = entry + (atr_14 × 3.0)

# Short:
initial_stop = entry + (atr_14 × regime.stop_mult)
tp1          = entry - (atr_14 × 1.5)
tp2          = entry - (atr_14 × 3.0)
```

### Liquidation Safety Check
```python
# Estimated liquidation distance ≈ (1 / leverage) × mark_price
# Stop must be within (1 - LIQ_SAFETY_RATIO) of liquidation distance
# config.LIQ_SAFETY_RATIO = 0.30  (stop must be ≥30% away from liq price)
liq_distance   = mark_price / leverage
stop_distance_actual = abs(entry - initial_stop)
assert stop_distance_actual < liq_distance × (1 - config.LIQ_SAFETY_RATIO)
```

### Pre-Trade Checks (any failure → reject with reason)
1. `portfolio.daily_drawdown > -0.02` — circuit breaker not tripped
2. `portfolio.open_position is None` — no existing position
3. `margin_available > required_margin × 1.20` — 20% margin buffer
4. `contracts ≥ 1` — minimum viable size
5. Stop is outside liquidation safety buffer
6. `portfolio_supervisor.halt is False`

### SizedSignal Dataclass
```python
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
```

---

## Section 7: Execution Engine (`execution.py`)

### Responsibility
Adaptive passive entry using post-only limit orders. Manages the full trade lifecycle via a 4-state FSM. Maximum slippage: 0.10%.

### Adaptive Passive Entry
```python
# Post-only limit at inside quote
entry_price = best_bid if direction == 'long' else best_ask
order = await gateway.send('private/buy' | 'private/sell', {
    'instrument_name': config.SYMBOL,
    'amount': contracts,
    'type': 'limit',
    'price': entry_price,
    'post_only': True,
    'reduce_only': False,
})

# Queue monitoring loop (every 100ms):
# - Filled: advance FSM → State 0
# - Book moved away > 1 tick: cancel + repost at new inside price
# - Urgency exceeded: repost as aggressive limit (cross spread)
# - Time in queue > config.MAX_QUEUE_SECS (30s): cancel, discard signal

urgency = base_urgency × regime.urgency_mult × (1 + time_in_queue_s / 30.0)
# urgency > config.URGENCY_CROSS_THRESHOLD → post at best_ask/bid (still limit)
```

### Exit FSM

**State 0 — ENTERED**
- Position confirmed via `user.changes` fill notification
- Place reduce-only stop at `initial_stop` (limit with 0.1% offset beyond stop for fill certainty)
- Place resting reduce-only TP1 limit at `tp1` for `contracts // 2`
- Monitor `mark_price` each snapshot

**State 1 — TP1_HIT**
- Trigger: `mark_price ≥ tp1` (long) or `mark_price ≤ tp1` (short)
- TP1 limit already resting — confirm fill via `user.changes`
- Cancel initial stop order
- Place new reduce-only stop at `entry_price` (breakeven) + fee buffer (0.02%)
- Activate trailing stop logic → advance to State 2

**State 2 — TRAILING**
- Trail distance = `atr_14 × regime.trail_mult`
- On every snapshot, compute candidate stop:
  ```
  long:  candidate = mark_price - trail_distance
  short: candidate = mark_price + trail_distance
  ```
- Update only if `candidate` improves current stop (ratchet — never moves against position):
  ```
  long:  if candidate > current_stop: cancel old stop, post new reduce-only limit
  short: if candidate < current_stop: cancel old stop, post new reduce-only limit
  ```
- Simultaneously maintain resting TP2 order → State 3

**State 3 — TP2_RESTING**
- Resting reduce-only limit at `tp2` for remaining contracts
- On TP2 fill: cancel all orders, archive `TradeStats`, reset FSM → idle
- On stop hit: cancel TP2, archive `TradeStats`, reset FSM → idle

### Slippage Enforcement
- Track expected vs actual fill prices for every order
- If `|actual - expected| / expected > 0.001`: log as execution anomaly
- Include in `TradeStats.slippage_bps` for performance attribution

---

## Section 8: Portfolio Supervisor (`portfolio.py`)

### Responsibility
Parallel coroutine — monitors system health every 1s. Owns the global `halt` flag. Fires circuit breaker on any critical condition.

### Monitored Metrics
```python
daily_pnl           = realized_pnl_today + unrealized_pnl
daily_drawdown_pct  = daily_pnl / starting_equity_today
margin_usage_pct    = margin_used / equity
consecutive_losses  = count of sequential stop-outs without a winner
latency_ms          = gateway.last_roundtrip_ms
heartbeat_age_s     = now - gateway.last_heartbeat_ts
```

### Circuit Breaker Triggers (any → halt)
```
daily_drawdown_pct  < -0.02     # 2% daily loss cap
margin_usage_pct    > 0.90      # 90% margin consumed
consecutive_losses  ≥ 3         # 3 sequential losses
heartbeat_age_s     > 15        # exchange connectivity lost
latency_ms          > 2000      # severe latency spike
```

### Circuit Breaker Sequence
```
1. halt = True
2. private/cancel_all_by_instrument (instrument_name=config.SYMBOL)
3. private/close_position (instrument_name=config.SYMBOL, type='market')
4. Flush metrics queue to disk
5. Log structured shutdown event with full state snapshot
6. Raise SystemExit — main.py catches, cancels all tasks, exits cleanly
```

### Graceful Shutdown (SIGINT / SIGTERM)
Same sequence as circuit breaker. `main.py` installs signal handlers that call `portfolio.shutdown()`.

---

## Section 9: Metrics Logger (`metrics.py`)

### Responsibility
Consumes `metrics_queue` asynchronously. Writes structured JSON (one event per line) to stdout and a rotating daily file. Never blocks the hot path.

### Log Event Schema
```json
{
  "ts": 1751234567.891,
  "event": "signal_generated|signal_rejected|order_placed|fill|fsm_transition|circuit_breaker|heartbeat",
  "regime": "B",
  "squeeze": true,
  "long_score": 91.4,
  "short_score": 23.1,
  "weighted_ofi": 0.34,
  "delta_vol": 12450.0,
  "aggressive_buy_pct": 0.62,
  "funding_rate": 0.00012,
  "spread_bps": 3.2,
  "contracts": 4,
  "notional_usd": 428.0,
  "margin_used_pct": 0.28,
  "initial_stop": 106340.0,
  "tp1": 107650.0,
  "tp2": 108960.0,
  "atr": 420.0,
  "bandwidth_pct": 2.1,
  "fsm_state": 0,
  "realized_pnl": 0.0,
  "unrealized_pnl": 0.0,
  "daily_drawdown_pct": 0.0,
  "signal_latency_ms": 4.2,
  "exec_latency_ms": 12.8,
  "ack_latency_ms": 87.3,
  "fill_latency_ms": 143.0,
  "queue_position": 3,
  "rejection_reason": null
}
```

### File Rotation
- Output: `logs/deribit_bot_YYYYMMDD.jsonl`
- Rotate daily at midnight UTC
- Retain 30 days of logs
- All lines valid JSON — parseable by pandas, DuckDB, ClickHouse

---

## Configuration (`.env.example`)

```bash
# Deribit credentials
DERIBIT_CLIENT_ID=your_client_id
DERIBIT_CLIENT_SECRET=your_client_secret

# Environment
DERIBIT_TESTNET=true          # true = testnet, false = production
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

---

## Key Risks & Notes

1. **$500 capital:** 1% risk = $5/trade. Circuit breaker fires after ~2 stop-outs (2% = $10). Expect frequent halts during drawdown periods. Scale to $5k+ for meaningful operation.

2. **BTC_USDC-PERPETUAL contract size:** verify via `public/get_instrument` on startup — contract multiplier must match sizing math exactly.

3. **Testnet liquidity:** Deribit testnet may have thin order books. Passive execution may queue indefinitely. Set `MAX_QUEUE_SECS=15` for testnet vs 30 for production.

4. **Bandwidth percentile cold start:** the 500-bar rolling window (≈25 hours of 3-min bars) requires warm-up. Bot should not trade until `len(candles_3m) ≥ 100` minimum.

5. **ML filter slot:** `ResearchEngine` → `SignalEngine` interface is designed to accommodate an ML probability score alongside the rule-based score. Adding LightGBM later requires no architectural changes.

---

## Out of Scope (Current Phase)

- ML filter (LightGBM/XGBoost)
- Walk-forward testing framework
- Monte Carlo simulation
- Parameter optimization
- Performance attribution reports (Sharpe, Sortino, Calmar)
- Multi-instrument support
- Block trading
- Position transfer between subaccounts

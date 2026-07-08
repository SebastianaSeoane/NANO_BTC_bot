# Startup Warmup — Historical Preload + Checkpoint Design

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** Eliminate the ~63-minute startup warmup by preloading historical candles from the Coinbase REST API and introducing a short-lived checkpoint for near-instant recovery after recent restarts.

**Architecture:** Single candle processing pipeline — historical and live candles flow through the identical code path (`_apply_candle()`). No duplicate initialization logic. A checkpoint provides near-instant recovery when valid; the REST preload is the canonical fallback.

**Tech Stack:** Python asyncio, httpx (already in use), json stdlib, hashlib stdlib.

---

## Global Constraints

- DO NOT modify: signal_engine.py, research.py, risk.py, exit_manager.py, portfolio.py, performance.py, order_book.py, shadow_trader.py
- Strategy logic is frozen — no changes to indicator math, regime classification, or signal scoring
- All candle processing must go through the existing `_apply_candle()` method in `market_data.py` — no alternate initialization path
- Checkpoint is a performance optimization only; it must never affect signal output when valid
- Pre-existing test baseline: 315 passed, 3 pre-existing failures — do not regress
- `STRATEGY_VERSION = "1.0"` constant defined in `main.py`

---

## Startup Sequence (Runtime)

```
START
  │
  ├─► 1. Load config, validate instrument (existing)
  │
  ├─► 2. Check checkpoint: logs/startup_checkpoint.json
  │       All of the following must pass:
  │       • written_at age < 300 seconds
  │       • active_contract == current contract
  │       • strategy_version == STRATEGY_VERSION
  │       • config_hash == sha256(MAX_LEVERAGE|DAILY_DRAWDOWN_LIMIT|MAX_CONSECUTIVE_LOSSES)
  │       • serialization version == 1
  │       • no JSON decode error, no missing keys
  │       • checksum field matches payload SHA-256
  │       If valid → restore state → subscribe live → READY (~0.1s)
  │       If invalid → log reason → fall through
  │
  ├─► 3. REST historical preload
  │       GET /products/{symbol}/candles?granularity=ONE_MINUTE&start={now-70min}&end={now}
  │       Format each candle as WebSocket candle message
  │       Inject into gateway.raw_queue BEFORE live subscribe
  │       Pipeline tasks process them identically to live candles
  │       Poll until len(snapshot.candles_3m) >= 21
  │       → READY (~2–4s)
  │
  └─► 4. Fallback (REST failed or 0 candles returned)
          Subscribe live, accumulate candles naturally
          Dashboard shows progress counter
          → READY (~63min)

On clean shutdown (SIGINT / SIGTERM):
  Write checkpoint to logs/startup_checkpoint.json
```

---

## File Map

| File | Action | Responsibility |
|------|--------|----------------|
| `startup_manager.py` | CREATE | Orchestrates the three-path startup sequence |
| `checkpoint.py` | CREATE | write / read / validate checkpoint |
| `main.py` | MODIFY | Add STRATEGY_VERSION; call StartupManager; write checkpoint on shutdown |
| `feature_store.py` | MODIFY | Add get_state() / restore_state() |
| `market_data.py` | MODIFY | Add get_state() / restore_state() |
| `dashboard.py` | MODIFY | Add startup progress panel |
| `gateway.py` | MODIFY | Add get_historical_candles(symbol, limit) REST method |
| `tests/test_startup_warmup.py` | CREATE | Integration tests |

---

## Checkpoint Format

File: `logs/startup_checkpoint.json`

```json
{
  "version": 1,
  "strategy_version": "1.0",
  "config_hash": "sha256:a3f4b...",
  "written_at": 1720476123.4,
  "active_contract": "BIT-31JUL26-CDE",
  "market_data": {
    "candles_3m": [
      {"ts": 1720476000, "open": 62100.0, "high": 62200.0,
       "low": 62050.0, "close": 62150.0, "volume": 1.23}
    ],
    "min1_buffer": {
      "1720476060": {"ts": 1720476060, "open": 62150.0, "high": 62180.0,
                     "low": 62140.0, "close": 62170.0, "volume": 0.41}
    }
  },
  "feature_state": {
    "atr_value": 182.4,
    "bandwidth_history": [0.021, 0.019],
    "volume_history": [1.2, 0.8],
    "atr_history": [180.1, 181.3],
    "last_candle_ts": 1720476000
  },
  "checksum": "sha256:9c2d..."
}
```

**Checksum:** SHA-256 of the JSON string of all fields except `"checksum"` itself.

---

## Invalidation Rules

Any single failure discards the checkpoint and logs the reason:

| Rule | Log message |
|------|-------------|
| age > 300s | `checkpoint stale: age={age:.0f}s > 300s` |
| wrong contract | `checkpoint contract mismatch: saved={saved} current={current}` |
| wrong strategy version | `checkpoint strategy_version mismatch: saved={saved} current={current}` |
| wrong config hash | `checkpoint config_hash mismatch` |
| wrong serialization version | `checkpoint version mismatch: expected=1 got={got}` |
| JSON decode error | `checkpoint corrupt: {error}` |
| missing key | `checkpoint missing key: {key}` |
| checksum fail | `checkpoint integrity failure` |

On any failure: log at WARNING level, delete the checkpoint file, fall through to REST preload. Never ask the operator.

---

## New Module: `startup_manager.py`

```python
WARMUP_MIN_BARS = 21
PRELOAD_CANDLES = 70  # 70 one-minute bars → ~23 three-minute bars

class StartupResult:
    source: str       # "checkpoint", "preload", "live"
    bars_loaded: int
    init_time_s: float
    checkpoint_age_s: float | None  # only for "checkpoint" source

class StartupManager:
    def __init__(self, gateway, market_data, feature_engine,
                 contract_manager, config, checkpoint_path)
    
    async def run(self) -> StartupResult:
        # 1. try checkpoint
        # 2. try REST preload
        # 3. return result (live fallback implicit — pipeline already running)
    
    async def _try_checkpoint(self) -> bool:
        # read → validate → restore → return True if successful
    
    async def _preload(self) -> bool:
        # fetch candles → inject into raw_queue → poll until ready
    
    async def _wait_for_warmup(self, timeout_s: float = 30.0) -> bool:
        # poll snapshot.candles_3m until >= 21, with timeout
```

---

## New Module: `checkpoint.py`

```python
CHECKPOINT_VERSION = 1
MAX_AGE_S = 300.0

class CheckpointManager:
    def __init__(self, path: str)
    
    def write(self, market_data_engine, feature_engine,
              active_contract: str, strategy_version: str,
              config_hash: str) -> None
    
    def read(self) -> dict | None
        # returns None on any read/decode/integrity error
    
    def validate(self, data: dict, active_contract: str,
                 strategy_version: str, config_hash: str) -> tuple[bool, str]
        # returns (is_valid, reason)
    
    def delete(self) -> None
```

---

## New Method: `gateway.get_historical_candles(symbol, limit=70)`

```python
async def get_historical_candles(self, symbol: str, limit: int = 70) -> list[dict]:
    """Fetch recent 1-minute candles from the REST API.
    
    Returns list of candle dicts with keys: start, open, high, low, close, volume.
    Returns empty list on any error (caller falls back to live warmup).
    """
    now = int(time.time())
    start = now - limit * 60
    data = await self._get(
        f"/products/{symbol}/candles"
        f"?granularity=ONE_MINUTE&start={start}&end={now}&limit={limit}"
    )
    return data.get("candles", [])
```

---

## Feature Store State Interface

```python
# feature_store.py additions

def get_state(self) -> dict:
    return {
        "atr_value": self._atr_value,
        "bandwidth_history": list(self._bandwidth_history),
        "volume_history": list(self._volume_history),
        "atr_history": list(self._atr_history),
        "last_candle_ts": self._last_candle_ts,
    }

def restore_state(self, state: dict) -> None:
    self._atr_value = state["atr_value"]
    self._bandwidth_history = deque(state["bandwidth_history"],
                                    maxlen=self._bandwidth_history.maxlen)
    self._volume_history = deque(state["volume_history"],
                                 maxlen=self._volume_history.maxlen)
    self._atr_history = deque(state["atr_history"],
                              maxlen=self._atr_history.maxlen)
    self._last_candle_ts = state["last_candle_ts"]
```

---

## Market Data State Interface

```python
# market_data.py additions

def get_state(self) -> dict:
    return {
        "candles_3m": [
            {"ts": c.ts, "open": c.open, "high": c.high,
             "low": c.low, "close": c.close, "volume": c.volume}
            for c in self.snapshot.candles_3m
        ],
        "min1_buffer": {
            str(ts): {"ts": c.ts, "open": c.open, "high": c.high,
                      "low": c.low, "close": c.close, "volume": c.volume}
            for ts, c in self._min1_buffer.items()
        },
    }

def restore_state(self, state: dict) -> None:
    self.snapshot.candles_3m = deque(
        [Candle(**c) for c in state["candles_3m"]],
        maxlen=self.snapshot.candles_3m.maxlen,
    )
    self._min1_buffer = {
        int(ts): Candle(**c)
        for ts, c in state["min1_buffer"].items()
    }
```

---

## `main.py` Changes

```python
STRATEGY_VERSION = "1.0"

def _config_hash(config) -> str:
    raw = f"{config.MAX_LEVERAGE}|{config.DAILY_DRAWDOWN_LIMIT}|{config.MAX_CONSECUTIVE_LOSSES}"
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:16]

# In main(), after gateway connects and contract is resolved,
# BEFORE gateway.subscribe(CHANNELS):

startup_mgr = StartupManager(
    gateway, market_data, feature_engine,
    contract_manager, config,
    checkpoint_path=os.path.join(config.LOG_DIR, "startup_checkpoint.json"),
)

# Start pipeline tasks FIRST (so injected candles are processed)
tasks = [asyncio.create_task(t) for t in pipeline_coroutines]

startup_result = await startup_mgr.run()
dashboard.set_startup_result(startup_result)

# NOW subscribe to live feed
await gateway.subscribe(CHANNELS)

# On shutdown (SIGTERM/SIGINT handler):
checkpoint_mgr.write(market_data, feature_engine,
                     contract_manager.active_symbol,
                     STRATEGY_VERSION, _config_hash(config))
```

---

## Dashboard Startup Panel

Added above the existing signal diagnostics row. Updates every 5 seconds during startup, then freezes once `strategy_active = True`.

**Historical preload:**
```
STARTUP
  ✓ Configuration loaded
  ✓ Instrument validated — BIT-31JUL26-CDE
  ✓ Historical preload — 69 candles downloaded
  ✓ Indicators initialized — 23 bars ready
  ✓ Live feed synchronized
  ✓ Strategy active

  Source: Historical Preload  |  Candles loaded: 69  |  Init time: 2.4s
```

**Checkpoint restore:**
```
STARTUP
  ✓ Configuration loaded
  ✓ Instrument validated — BIT-31JUL26-CDE
  ✓ Checkpoint restored — age 2m 14s
  ✓ Live feed synchronized
  ✓ Strategy active

  Source: Checkpoint  |  Age: 2m 14s  |  Init time: 0.1s
```

**Live fallback (REST failed):**
```
STARTUP
  ✓ Configuration loaded
  ✓ Instrument validated — BIT-31JUL26-CDE
  ⚠ Preload unavailable — accumulating live candles
  ◌ Warming up: 8 / 21 bars  (~39 min remaining)
```

---

## Tests: `tests/test_startup_warmup.py`

| Test | What it verifies |
|------|-----------------|
| `test_preload_injects_candles_via_raw_queue` | 70 historical candles injected → candles_3m reaches 21 |
| `test_checkpoint_write_read_roundtrip` | Write + read produces identical state dicts |
| `test_checkpoint_invalid_age` | age > 300s → validate() returns False with reason |
| `test_checkpoint_invalid_contract` | contract mismatch → validate() returns False |
| `test_checkpoint_invalid_strategy_version` | version mismatch → validate() returns False |
| `test_checkpoint_checksum_failure` | tampered payload → validate() returns False |
| `test_checkpoint_restore_feature_state` | restore_state() → get_state() round-trips cleanly |
| `test_checkpoint_restore_market_data_state` | candles_3m and min1_buffer round-trip cleanly |
| `test_preload_vs_live_identical_atr` | 21 bars via preload produces same ATR as 21 bars via live feed |
| `test_preload_vs_live_identical_bollinger` | Same BBands |
| `test_preload_vs_live_identical_percentiles` | Same bandwidth/volume/ATR percentile ranks |
| `test_startup_manager_uses_checkpoint_when_valid` | StartupManager.run() returns source="checkpoint" |
| `test_startup_manager_falls_back_to_preload` | Stale checkpoint → falls back, source="preload" |
| `test_startup_manager_falls_back_to_live` | REST fails → source="live" |

**Numerical tolerance:** ATR, Bollinger, and percentile values from preload vs live must match within `abs_tol=1e-9` — they use the same floating-point operations on the same data, so they should be bit-identical. Document in tests if any tolerance is needed.

---

## Performance Targets

| Metric | Before | Target After |
|--------|--------|--------------|
| Time to first evaluation | ~63 min | < 5s (preload) / < 1s (checkpoint) |
| Historical download time | N/A | < 2s |
| Indicator initialization | N/A | < 1s |
| Checkpoint write time | N/A | < 100ms |
| Checkpoint read + restore | N/A | < 100ms |

---

## Remaining Edge Cases

| Case | Handling |
|------|----------|
| Coinbase returns 0 candles for new contract | Fall through to live warmup; log warning |
| REST API returns < 63 candles (gap in data) | Use what we get; warmup may still reduce significantly |
| Checkpoint written mid-trade | Checkpoint does NOT include open position or order state; position is reconciled via existing trade_manager logic on restart |
| SIGKILL (no clean shutdown) | Checkpoint not written; REST preload used on next start |
| Clock skew > 5 min | Checkpoint age check fails; falls through to preload (correct behavior) |
| 3-minute granularity not available from REST | Working around this by fetching 1-minute bars and aggregating via existing `_apply_candle()` |

---

## Institutional Architecture Note

For a production system running unattended 24/7, the additional investment beyond this design would be:

1. **Warm standby instance** — a second bot process receiving the same feed, ready to take over in < 1 second (eliminates checkpoint age limit entirely)
2. **Persistent time-series store** — TimescaleDB or InfluxDB, storing every candle permanently (eliminates dependency on Coinbase REST availability at startup)
3. **State snapshot cadence** — write checkpoint every 60 seconds, not just on shutdown (SIGKILL resilience)
4. **Distributed checkpoint** — checkpoint written to S3/GCS, not local disk (survives machine restart)

None of these are needed for a single-machine paper/live trader. The design above is the correct level of robustness for this deployment context.

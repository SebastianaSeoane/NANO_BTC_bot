# Startup Warmup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate the ~63-minute startup warmup by preloading historical 1-minute candles from Coinbase REST and restoring from a short-lived checkpoint on fast restarts.

**Architecture:** Historical and live candles both flow through the identical `_apply_candle()` pipeline — no duplicate logic. Checkpoint provides near-instant recovery when valid (age < 5 min, same contract/strategy/config). REST preload is the canonical fallback (~3 seconds). Live accumulation is the last resort (~63 min). The 7 core pipeline tasks are started before warmup so injected candles are processed naturally.

**Tech Stack:** Python asyncio, json stdlib, hashlib stdlib, dataclasses stdlib. No new dependencies.

## Global Constraints

- DO NOT modify: `signal_engine.py`, `research.py`, `risk.py`, `exit_manager.py`, `portfolio.py`, `performance.py`, `order_book.py`, `shadow_trader.py`
- All candle processing must go through the existing `_apply_candle()` method — no alternate initialization path
- Checkpoint is a performance optimization only; it must never affect signal output
- Pre-existing test baseline: 315 passed, 3 pre-existing failures — do not regress
- `STRATEGY_VERSION = "1.0"` constant is defined at module level in `main.py`
- Config hash covers exactly: `MAX_LEVERAGE`, `DAILY_DRAWDOWN_LIMIT`, `MAX_CONSECUTIVE_LOSSES`
- Checkpoint file: `logs/startup_checkpoint.json`

---

### Task 1: CheckpointManager

**Files:**
- Create: `checkpoint.py`
- Create: `tests/test_checkpoint.py`

**Interfaces:**
- Produces: `CheckpointManager(path: str)` with `.write(market_data_engine, feature_engine, active_contract, strategy_version, config_hash)`, `.read() -> dict | None`, `.validate(data, active_contract, strategy_version, config_hash) -> tuple[bool, str]`, `.delete() -> None`
- `CHECKPOINT_VERSION = 1`, `MAX_AGE_S = 300.0` exported constants

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_checkpoint.py
import json
import os
import time
import pytest
from checkpoint import CheckpointManager, CHECKPOINT_VERSION, MAX_AGE_S


def _make_fakes():
    class FakeMDE:
        def get_state(self):
            return {
                "candles_3m": [{"ts": 1720476000, "open": 62100.0, "high": 62200.0,
                                 "low": 62050.0, "close": 62150.0, "volume": 1.23}],
                "min1_buffer": {},
            }
    class FakeFE:
        def get_state(self):
            return {
                "atr_value": 182.4,
                "bandwidth_history": [0.021, 0.019],
                "volume_history": [1.2, 0.8],
                "atr_history": [180.1, 181.3],
                "last_candle_ts": 1720476000,
            }
    return FakeMDE(), FakeFE()


def _write(tmp_path, contract="BIT-31JUL26-CDE", sv="1.0", ch="sha256:abc123"):
    path = str(tmp_path / "checkpoint.json")
    mgr = CheckpointManager(path)
    mde, fe = _make_fakes()
    mgr.write(mde, fe, contract, sv, ch)
    return path, mgr


def test_write_read_roundtrip(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    assert data is not None
    assert data["active_contract"] == "BIT-31JUL26-CDE"
    assert data["version"] == CHECKPOINT_VERSION
    assert data["market_data"]["candles_3m"][0]["close"] == 62150.0
    assert data["feature_state"]["atr_value"] == 182.4
    assert "checksum" in data


def test_validate_ok(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert ok, reason


def test_validate_stale(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    data["written_at"] -= (MAX_AGE_S + 1)
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "stale" in reason


def test_validate_contract_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-30AUG26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "contract mismatch" in reason


def test_validate_strategy_version_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "2.0", "sha256:abc123")
    assert not ok
    assert "strategy_version mismatch" in reason


def test_validate_config_hash_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:different")
    assert not ok
    assert "config_hash mismatch" in reason


def test_validate_checksum_failure(tmp_path):
    path, mgr = _write(tmp_path)
    # Read raw file, tamper with a field, write back
    with open(path) as f:
        raw = json.load(f)
    raw["written_at"] = raw["written_at"] - 1  # tamper without changing checksum
    with open(path, "w") as f:
        json.dump(raw, f)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "integrity failure" in reason


def test_validate_missing_key(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    del data["feature_state"]
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "missing key" in reason


def test_read_corrupt_json(tmp_path):
    path = str(tmp_path / "checkpoint.json")
    with open(path, "w") as f:
        f.write("NOT VALID JSON {{{")
    mgr = CheckpointManager(path)
    result = mgr.read()
    assert result is None
    assert not os.path.exists(path)  # auto-deleted on corrupt


def test_read_missing_file(tmp_path):
    path = str(tmp_path / "nonexistent.json")
    assert CheckpointManager(path).read() is None


def test_delete(tmp_path):
    path, mgr = _write(tmp_path)
    assert os.path.exists(path)
    mgr.delete()
    assert not os.path.exists(path)


def test_version_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    data["version"] = 99
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "version mismatch" in reason
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
pytest tests/test_checkpoint.py -v 2>&1 | head -20
```
Expected: `ImportError: No module named 'checkpoint'`

- [ ] **Step 3: Write checkpoint.py**

```python
# checkpoint.py
from __future__ import annotations
import hashlib
import json
import logging
import os
import time

logger = logging.getLogger(__name__)

CHECKPOINT_VERSION = 1
MAX_AGE_S = 300.0


class CheckpointManager:
    def __init__(self, path: str) -> None:
        self._path = path

    def write(
        self,
        market_data_engine,
        feature_engine,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
    ) -> None:
        payload: dict = {
            "version": CHECKPOINT_VERSION,
            "strategy_version": strategy_version,
            "config_hash": config_hash,
            "written_at": time.time(),
            "active_contract": active_contract,
            "market_data": market_data_engine.get_state(),
            "feature_state": feature_engine.get_state(),
        }
        checksum_input = json.dumps(payload, sort_keys=True)
        payload["checksum"] = "sha256:" + hashlib.sha256(checksum_input.encode()).hexdigest()
        try:
            tmp = self._path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, self._path)
        except Exception as exc:
            logger.warning("Checkpoint write failed: %s", exc)

    def read(self) -> dict | None:
        try:
            with open(self._path) as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("checkpoint corrupt: %s", exc)
            self.delete()
            return None

    def validate(
        self,
        data: dict,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
    ) -> tuple[bool, str]:
        required = {
            "version", "strategy_version", "config_hash", "written_at",
            "active_contract", "market_data", "feature_state", "checksum",
        }
        for key in required:
            if key not in data:
                return False, f"checkpoint missing key: {key}"

        if data["version"] != CHECKPOINT_VERSION:
            return False, (
                f"checkpoint version mismatch: expected={CHECKPOINT_VERSION} got={data['version']}"
            )

        age = time.time() - data["written_at"]
        if age > MAX_AGE_S:
            return False, f"checkpoint stale: age={age:.0f}s > {MAX_AGE_S:.0f}s"

        if data["active_contract"] != active_contract:
            return False, (
                f"checkpoint contract mismatch: saved={data['active_contract']} current={active_contract}"
            )

        if data["strategy_version"] != strategy_version:
            return False, (
                f"checkpoint strategy_version mismatch: saved={data['strategy_version']} "
                f"current={strategy_version}"
            )

        if data["config_hash"] != config_hash:
            return False, "checkpoint config_hash mismatch"

        stored = data.get("checksum", "")
        payload_copy = {k: v for k, v in data.items() if k != "checksum"}
        computed = "sha256:" + hashlib.sha256(
            json.dumps(payload_copy, sort_keys=True).encode()
        ).hexdigest()
        if stored != computed:
            return False, "checkpoint integrity failure"

        return True, "ok"

    def delete(self) -> None:
        try:
            os.remove(self._path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.debug("Checkpoint delete failed: %s", exc)
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_checkpoint.py -v
```
Expected: all 12 tests PASS

- [ ] **Step 5: Commit**

```bash
git add checkpoint.py tests/test_checkpoint.py
git commit -m "feat: CheckpointManager — write/read/validate/delete"
```

---

### Task 2: gateway.get_historical_candles()

**Files:**
- Modify: `gateway.py` (add one method after `get_spot_price`)
- Modify: `tests/test_gateway.py` (append two tests)

**Interfaces:**
- Consumes: `gateway._get(path)` (existing)
- Produces: `await gateway.get_historical_candles(symbol: str, limit: int = 70) -> list[dict]`
  - Returns list of candle dicts with keys: `start`, `open`, `high`, `low`, `close`, `volume` (strings, as returned by Coinbase REST)
  - Returns `[]` on any error (never raises)

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_gateway.py`:

```python
import asyncio
from unittest.mock import AsyncMock, patch


@pytest.mark.asyncio
async def test_get_historical_candles_returns_list():
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    fake_candles = [
        {"start": "1720476000", "open": "62000", "high": "62100",
         "low": "61900", "close": "62050", "volume": "1.23"}
    ]
    with patch.object(gw, "_get", new=AsyncMock(return_value={"candles": fake_candles})):
        result = await gw.get_historical_candles("BIT-31JUL26-CDE", limit=1)
    assert result == fake_candles


@pytest.mark.asyncio
async def test_get_historical_candles_returns_empty_on_error():
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    with patch.object(gw, "_get", new=AsyncMock(side_effect=Exception("network error"))):
        result = await gw.get_historical_candles("BIT-31JUL26-CDE")
    assert result == []
```

- [ ] **Step 2: Run to verify they fail**

```bash
pytest tests/test_gateway.py::test_get_historical_candles_returns_list tests/test_gateway.py::test_get_historical_candles_returns_empty_on_error -v
```
Expected: `AttributeError: 'CoinbaseGateway' object has no attribute 'get_historical_candles'`

- [ ] **Step 3: Add method to gateway.py**

In `gateway.py`, after the `get_spot_price` method (after line 166), add:

```python
    async def get_historical_candles(self, symbol: str, limit: int = 70) -> list[dict]:
        """Fetch recent 1-minute candles. Returns [] on any error (caller falls back to live warmup)."""
        try:
            now = int(time.time())
            start = now - limit * 60
            data = await self._get(
                f"/products/{symbol}/candles"
                f"?granularity=ONE_MINUTE&start={start}&end={now}&limit={limit}"
            )
            return data.get("candles", [])
        except Exception as exc:
            logger.warning("get_historical_candles(%s) failed: %s", symbol, exc)
            return []
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_gateway.py -v
```
Expected: all gateway tests PASS (including the two new ones)

- [ ] **Step 5: Commit**

```bash
git add gateway.py tests/test_gateway.py
git commit -m "feat: gateway.get_historical_candles() REST method"
```

---

### Task 3: FeatureEngine.get_state / restore_state

**Files:**
- Modify: `feature_store.py` (append two methods to `FeatureEngine`)
- Modify: `tests/test_features.py` (append tests)

**Interfaces:**
- Produces: `feature_engine.get_state() -> dict` with keys: `atr_value` (maps to `_prev_atr`), `bandwidth_history`, `volume_history`, `atr_history`, `last_candle_ts`
- Produces: `feature_engine.restore_state(state: dict) -> None`

**Note on naming:** The internal field is `_prev_atr`; the JSON key is `"atr_value"` for clarity. `get_state()` exports as `"atr_value"`; `restore_state()` writes to `self._prev_atr`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_features.py`:

```python
def test_feature_engine_get_state_restore_state_roundtrip():
    from feature_store import FeatureEngine
    from collections import deque

    fe = FeatureEngine()
    fe._prev_atr = 182.4
    fe._bandwidth_history = deque([0.021, 0.019], maxlen=500)
    fe._volume_history = deque([1.2, 0.8], maxlen=500)
    fe._atr_history = deque([180.1, 181.3], maxlen=500)
    fe._last_candle_ts = 1720476000

    state = fe.get_state()
    assert state["atr_value"] == 182.4
    assert state["bandwidth_history"] == [0.021, 0.019]
    assert state["last_candle_ts"] == 1720476000

    fe2 = FeatureEngine()
    fe2.restore_state(state)
    assert fe2._prev_atr == 182.4
    assert list(fe2._bandwidth_history) == [0.021, 0.019]
    assert list(fe2._volume_history) == [1.2, 0.8]
    assert list(fe2._atr_history) == [180.1, 181.3]
    assert fe2._last_candle_ts == 1720476000


def test_feature_engine_restore_state_preserves_maxlen():
    from feature_store import FeatureEngine

    fe = FeatureEngine()
    state = {
        "atr_value": None,
        "bandwidth_history": list(range(10)),
        "volume_history": list(range(10)),
        "atr_history": list(range(10)),
        "last_candle_ts": 0,
    }
    fe.restore_state(state)
    assert fe._bandwidth_history.maxlen == 500
    assert fe._volume_history.maxlen == 500
    assert fe._atr_history.maxlen == 500


def test_feature_engine_get_state_returns_lists_not_deques():
    from feature_store import FeatureEngine
    import json

    fe = FeatureEngine()
    fe._prev_atr = 100.0
    state = fe.get_state()
    # Must be JSON-serialisable (list, not deque)
    serialised = json.dumps(state)
    assert serialised  # no TypeError
    assert isinstance(state["bandwidth_history"], list)
```

- [ ] **Step 2: Run to verify they fail**

```bash
pytest tests/test_features.py::test_feature_engine_get_state_restore_state_roundtrip tests/test_features.py::test_feature_engine_restore_state_preserves_maxlen tests/test_features.py::test_feature_engine_get_state_returns_lists_not_deques -v
```
Expected: `AttributeError: 'FeatureEngine' object has no attribute 'get_state'`

- [ ] **Step 3: Add methods to feature_store.py**

In `feature_store.py`, inside `FeatureEngine` class, before the `FeatureStore = FeatureEngine` line at the bottom, add:

```python
    def get_state(self) -> dict:
        return {
            "atr_value": self._prev_atr,
            "bandwidth_history": list(self._bandwidth_history),
            "volume_history": list(self._volume_history),
            "atr_history": list(self._atr_history),
            "last_candle_ts": self._last_candle_ts,
        }

    def restore_state(self, state: dict) -> None:
        self._prev_atr = state["atr_value"]
        self._bandwidth_history = deque(
            state["bandwidth_history"], maxlen=self._bandwidth_history.maxlen
        )
        self._volume_history = deque(
            state["volume_history"], maxlen=self._volume_history.maxlen
        )
        self._atr_history = deque(
            state["atr_history"], maxlen=self._atr_history.maxlen
        )
        self._last_candle_ts = state["last_candle_ts"]
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_features.py -v
```
Expected: all feature tests PASS

- [ ] **Step 5: Commit**

```bash
git add feature_store.py tests/test_features.py
git commit -m "feat: FeatureEngine.get_state / restore_state"
```

---

### Task 4: MarketDataEngine.get_state / restore_state

**Files:**
- Modify: `market_data.py` (append two methods to `MarketDataEngine`)
- Modify: `tests/test_market_data.py` (append tests)

**Interfaces:**
- Produces: `market_data.get_state() -> dict` with keys: `candles_3m` (list of dicts with ts/open/high/low/close/volume), `min1_buffer` (dict str(ts) → same dict format)
- Produces: `market_data.restore_state(state: dict) -> None` — restores `snapshot.candles_3m` as `deque(maxlen=500)` and `_min1_buffer` as `dict[int, Candle]`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_market_data.py`:

```python
def test_market_data_get_state_restore_state_roundtrip():
    from market_data import MarketDataEngine
    from models import Candle
    from collections import deque

    mde = MarketDataEngine()
    c1 = Candle(ts=1720476000, open=62100.0, high=62200.0, low=62050.0, close=62150.0, volume=1.23)
    c2 = Candle(ts=1720476180, open=62150.0, high=62250.0, low=62100.0, close=62200.0, volume=0.87)
    mde.snapshot.candles_3m = deque([c1, c2], maxlen=500)
    mde._min1_buffer = {
        1720476360: Candle(ts=1720476360, open=62200.0, high=62210.0,
                           low=62190.0, close=62205.0, volume=0.41)
    }

    state = mde.get_state()

    mde2 = MarketDataEngine()
    mde2.restore_state(state)

    assert len(mde2.snapshot.candles_3m) == 2
    assert mde2.snapshot.candles_3m[0].ts == 1720476000
    assert mde2.snapshot.candles_3m[0].close == 62150.0
    assert mde2.snapshot.candles_3m[1].close == 62200.0
    assert 1720476360 in mde2._min1_buffer
    assert mde2._min1_buffer[1720476360].volume == 0.41


def test_market_data_restore_state_preserves_maxlen():
    from market_data import MarketDataEngine

    mde = MarketDataEngine()
    mde.restore_state({"candles_3m": [], "min1_buffer": {}})
    assert mde.snapshot.candles_3m.maxlen == 500


def test_market_data_get_state_min1_buffer_keys_are_strings():
    from market_data import MarketDataEngine
    from models import Candle
    import json

    mde = MarketDataEngine()
    mde._min1_buffer = {
        1720476360: Candle(ts=1720476360, open=62200.0, high=62210.0,
                           low=62190.0, close=62205.0, volume=0.41)
    }
    state = mde.get_state()
    # Must be JSON-serialisable; dict keys must be strings
    json.dumps(state)
    assert "1720476360" in state["min1_buffer"]
```

- [ ] **Step 2: Run to verify they fail**

```bash
pytest tests/test_market_data.py::test_market_data_get_state_restore_state_roundtrip tests/test_market_data.py::test_market_data_restore_state_preserves_maxlen tests/test_market_data.py::test_market_data_get_state_min1_buffer_keys_are_strings -v
```
Expected: `AttributeError: 'MarketDataEngine' object has no attribute 'get_state'`

- [ ] **Step 3: Add methods to market_data.py**

In `market_data.py`, inside `MarketDataEngine`, after the `_maybe_mark_stale` method (after line 109), add:

```python
    def get_state(self) -> dict:
        return {
            "candles_3m": [
                {
                    "ts": c.ts, "open": c.open, "high": c.high,
                    "low": c.low, "close": c.close, "volume": c.volume,
                }
                for c in self.snapshot.candles_3m
            ],
            "min1_buffer": {
                str(ts): {
                    "ts": c.ts, "open": c.open, "high": c.high,
                    "low": c.low, "close": c.close, "volume": c.volume,
                }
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

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_market_data.py -v
```
Expected: all market data tests PASS

- [ ] **Step 5: Commit**

```bash
git add market_data.py tests/test_market_data.py
git commit -m "feat: MarketDataEngine.get_state / restore_state"
```

---

### Task 5: StartupManager

**Files:**
- Create: `startup_manager.py`
- Create: `tests/test_startup_manager.py`

**Interfaces:**
- Consumes from Task 1: `CheckpointManager(path)` with `.read()`, `.validate()`, `.delete()`
- Consumes from Task 2: `gateway.get_historical_candles(symbol, limit) -> list[dict]`, `gateway.raw_queue: asyncio.Queue`
- Consumes from Task 3: `feature_engine.restore_state(state)`
- Consumes from Task 4: `market_data.restore_state(state)`, `market_data.snapshot.candles_3m`
- Produces: `StartupResult` dataclass with `.source: str`, `.bars_loaded: int`, `.init_time_s: float`, `.checkpoint_age_s: float | None`
- Produces: `StartupManager(gateway, market_data, feature_engine, active_contract, strategy_version, config_hash, checkpoint_path)` with `async def run() -> StartupResult`

**Pipeline injection mechanism:** Historical candles are formatted as WebSocket `candles` channel messages and placed into `gateway.raw_queue`. The running `demux_task` reads from `gateway.raw_queue` and routes to `market_queue`. The running `market_data_task` processes them via `_apply_candle()` — identical to live candles.

**How 70 candles → 21+ three-minute bars:** `_apply_candle()` buffers 1-min candles in `_min1_buffer`. When buffer size reaches 4, the oldest 3 are emitted as one 3-min bar and deleted. So 70 candles produce `floor((70-1)/3) = 23` three-minute bars — enough to exceed the 21-bar threshold.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_startup_manager.py
import asyncio
import time
import pytest
from collections import deque
from unittest.mock import AsyncMock, MagicMock, patch

from startup_manager import StartupManager, WARMUP_MIN_BARS, PRELOAD_CANDLES


def _make_candles(n: int) -> list[dict]:
    """Build n fake 1-minute REST candle dicts (oldest-first)."""
    return [
        {
            "start": str(1720476000 + i * 60),
            "open": "62000", "high": "62100",
            "low": "61900", "close": "62050", "volume": "1.0",
        }
        for i in range(n)
    ]


def _make_mgr(*, checkpoint_valid=False, rest_candles=None, rest_error=False):
    """Build a StartupManager with stubbed dependencies."""
    market_data = MagicMock()
    market_data.snapshot.candles_3m = deque(maxlen=500)

    gateway = MagicMock()
    gateway.raw_queue = asyncio.Queue()
    if rest_error:
        gateway.get_historical_candles = AsyncMock(return_value=[])
    else:
        gateway.get_historical_candles = AsyncMock(return_value=rest_candles or [])

    feature_engine = MagicMock()

    checkpoint = MagicMock()
    if checkpoint_valid:
        checkpoint.read = MagicMock(return_value={
            "version": 1, "strategy_version": "1.0", "config_hash": "sha256:abc",
            "written_at": time.time() - 30,
            "active_contract": "BIT-31JUL26-CDE",
            "market_data": {"candles_3m": [], "min1_buffer": {}},
            "feature_state": {
                "atr_value": None, "bandwidth_history": [],
                "volume_history": [], "atr_history": [], "last_candle_ts": -1,
            },
            "checksum": "placeholder",
        })
        checkpoint.validate = MagicMock(return_value=(True, "ok"))
    else:
        checkpoint.read = MagicMock(return_value=None)

    mgr = StartupManager(
        gateway=gateway,
        market_data=market_data,
        feature_engine=feature_engine,
        active_contract="BIT-31JUL26-CDE",
        strategy_version="1.0",
        config_hash="sha256:abc",
        checkpoint_path="/tmp/test_ckpt.json",
    )
    mgr._checkpoint = checkpoint
    return mgr, market_data, gateway


@pytest.mark.asyncio
async def test_uses_checkpoint_when_valid():
    mgr, market_data, _ = _make_mgr(checkpoint_valid=True)

    def restore(state):
        from models import Candle
        for i in range(WARMUP_MIN_BARS):
            market_data.snapshot.candles_3m.append(
                Candle(ts=1720476000 + i * 180, open=62000.0, high=62100.0,
                       low=61900.0, close=62050.0, volume=1.0)
            )
    market_data.restore_state = MagicMock(side_effect=restore)

    result = await mgr.run()
    assert result.source == "checkpoint"
    assert result.checkpoint_age_s is not None
    assert result.checkpoint_age_s < 60


@pytest.mark.asyncio
async def test_falls_back_to_live_when_no_checkpoint_and_rest_fails():
    mgr, _, _ = _make_mgr(rest_error=True)
    result = await mgr.run()
    assert result.source == "live"


@pytest.mark.asyncio
async def test_preload_injects_messages_into_raw_queue():
    rest_candles = _make_candles(3)
    mgr, market_data, gateway = _make_mgr(rest_candles=rest_candles)
    # Don't fill candles → _wait_for_warmup times out → _preload returns False
    await mgr._preload()
    # All 3 candles injected as WS-format messages
    assert gateway.raw_queue.qsize() == 3
    msg = await gateway.raw_queue.get()
    assert msg["channel"] == "candles"
    assert "candles" in msg["events"][0]
    assert msg["events"][0]["candles"][0]["start"] == str(1720476000)


@pytest.mark.asyncio
async def test_preload_candles_sorted_oldest_first():
    # REST may return newest-first; confirm we sort before injecting
    rest_candles = _make_candles(5)[::-1]  # reversed (newest-first)
    mgr, market_data, gateway = _make_mgr(rest_candles=rest_candles)
    await mgr._preload()
    msgs = []
    while not gateway.raw_queue.empty():
        msgs.append(await gateway.raw_queue.get())
    starts = [int(m["events"][0]["candles"][0]["start"]) for m in msgs]
    assert starts == sorted(starts)  # oldest first after sorting


@pytest.mark.asyncio
async def test_wait_for_warmup_returns_true_when_bars_ready():
    mgr, market_data, _ = _make_mgr()

    async def fill_bars():
        await asyncio.sleep(0.05)
        from models import Candle
        for i in range(WARMUP_MIN_BARS):
            market_data.snapshot.candles_3m.append(
                Candle(ts=1720476000 + i * 180, open=62000.0, high=62100.0,
                       low=61900.0, close=62050.0, volume=1.0)
            )

    asyncio.create_task(fill_bars())
    ready = await mgr._wait_for_warmup(timeout_s=2.0)
    assert ready is True


@pytest.mark.asyncio
async def test_wait_for_warmup_returns_false_on_timeout():
    mgr, _, _ = _make_mgr()
    ready = await mgr._wait_for_warmup(timeout_s=0.1)
    assert ready is False


@pytest.mark.asyncio
async def test_startup_result_has_init_time():
    mgr, _, _ = _make_mgr(rest_error=True)
    result = await mgr.run()
    assert result.init_time_s >= 0.0


@pytest.mark.asyncio
async def test_preload_returns_false_when_empty_candles():
    mgr, market_data, gateway = _make_mgr(rest_candles=[])
    result = await mgr._preload()
    assert result is False
    assert gateway.raw_queue.empty()
```

- [ ] **Step 2: Run to verify they fail**

```bash
pytest tests/test_startup_manager.py -v 2>&1 | head -20
```
Expected: `ImportError: No module named 'startup_manager'`

- [ ] **Step 3: Write startup_manager.py**

```python
# startup_manager.py
from __future__ import annotations
import asyncio
import logging
import time
from dataclasses import dataclass

from checkpoint import CheckpointManager

logger = logging.getLogger(__name__)

WARMUP_MIN_BARS = 21
PRELOAD_CANDLES = 70


@dataclass
class StartupResult:
    source: str                      # "checkpoint" | "preload" | "live"
    bars_loaded: int
    init_time_s: float
    checkpoint_age_s: float | None = None


class StartupManager:
    def __init__(
        self,
        gateway,
        market_data,
        feature_engine,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
        checkpoint_path: str,
    ) -> None:
        self._gateway = gateway
        self._market_data = market_data
        self._feature_engine = feature_engine
        self._active_contract = active_contract
        self._strategy_version = strategy_version
        self._config_hash = config_hash
        self._checkpoint = CheckpointManager(checkpoint_path)

    async def run(self) -> StartupResult:
        t0 = time.monotonic()

        checkpoint_age = await self._try_checkpoint()
        if checkpoint_age is not None:
            return StartupResult(
                source="checkpoint",
                bars_loaded=len(self._market_data.snapshot.candles_3m),
                init_time_s=time.monotonic() - t0,
                checkpoint_age_s=checkpoint_age,
            )

        preloaded = await self._preload()
        if preloaded:
            return StartupResult(
                source="preload",
                bars_loaded=len(self._market_data.snapshot.candles_3m),
                init_time_s=time.monotonic() - t0,
            )

        logger.warning("Startup: live fallback — warmup will take ~63 minutes")
        return StartupResult(
            source="live",
            bars_loaded=0,
            init_time_s=time.monotonic() - t0,
        )

    async def _try_checkpoint(self) -> float | None:
        data = self._checkpoint.read()
        if data is None:
            return None

        ok, reason = self._checkpoint.validate(
            data,
            active_contract=self._active_contract,
            strategy_version=self._strategy_version,
            config_hash=self._config_hash,
        )
        if not ok:
            logger.warning("Checkpoint discarded: %s", reason)
            self._checkpoint.delete()
            return None

        age = time.time() - data["written_at"]
        try:
            self._market_data.restore_state(data["market_data"])
            self._feature_engine.restore_state(data["feature_state"])
            logger.info(
                "Startup: checkpoint restored (age=%.0fs, bars=%d)",
                age, len(self._market_data.snapshot.candles_3m),
            )
            return age
        except Exception as exc:
            logger.warning("Checkpoint restore failed: %s", exc)
            self._checkpoint.delete()
            return None

    async def _preload(self) -> bool:
        candles = await self._gateway.get_historical_candles(
            self._active_contract, limit=PRELOAD_CANDLES
        )
        if not candles:
            logger.warning("Startup: historical preload returned 0 candles — using live fallback")
            return False

        candles_sorted = sorted(candles, key=lambda c: int(c["start"]))
        logger.info("Startup: injecting %d historical candles", len(candles_sorted))

        for candle in candles_sorted:
            msg = {"channel": "candles", "events": [{"candles": [candle]}]}
            await self._gateway.raw_queue.put(msg)

        ready = await self._wait_for_warmup(timeout_s=30.0)
        if ready:
            logger.info(
                "Startup: preload complete — %d 3m bars ready",
                len(self._market_data.snapshot.candles_3m),
            )
        else:
            logger.warning(
                "Startup: preload timeout — only %d/21 bars after 30s",
                len(self._market_data.snapshot.candles_3m),
            )
        return ready

    async def _wait_for_warmup(self, timeout_s: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if len(self._market_data.snapshot.candles_3m) >= WARMUP_MIN_BARS:
                return True
            await asyncio.sleep(0.1)
        return False
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_startup_manager.py -v
```
Expected: all 8 tests PASS

- [ ] **Step 5: Commit**

```bash
git add startup_manager.py tests/test_startup_manager.py
git commit -m "feat: StartupManager — checkpoint / preload / live fallback"
```

---

### Task 6: main.py Wiring

**Files:**
- Modify: `main.py`

**What changes:**
1. Add `import hashlib` at the top
2. Add `from checkpoint import CheckpointManager` and `from startup_manager import StartupManager` imports
3. Add `STRATEGY_VERSION = "1.0"` constant at module level (after the `CHANNELS` list)
4. Add `_config_hash(config)` helper function at module level
5. Inside `main()`: move `health_monitor`, `market_status_monitor`, `basis_monitor` creation to **before** the warmup
6. Move `_last_features` definition to before the warmup
7. Move the **7 core pipeline closure definitions** (`demux_task`, `market_data_task`, `feature_task`, `research_task`, `signal_task`, `exec_task`, `trail_task`) to before the warmup
8. Create those 7 tasks as `core_tasks` before the warmup
9. Call `startup_mgr.run()` after creating core tasks
10. Move `await gateway.subscribe(CHANNELS)` to **after** `startup_mgr.run()`
11. After subscribe: define and create the remaining tasks (`rollover_task`, `health_task`, `market_status_task`, `basis_task`, `perf_task`, `metrics_task`, `diag_drain_task`, `shadow_task`, `dashboard_task`, `portfolio_monitor.run(...)`)
12. In `dashboard_task`: add `stats["startup"]` from `_startup_result`
13. In `finally` block: write checkpoint before existing shutdown logic

**Interfaces:**
- Consumes from Task 1: `CheckpointManager(path)` with `.write(mde, fe, contract, sv, ch)`
- Consumes from Task 5: `StartupManager(...)` with `async def run() -> StartupResult`, `StartupResult.source`, `.bars_loaded`, `.init_time_s`, `.checkpoint_age_s`

- [ ] **Step 1: Add imports and module-level constants**

At the top of `main.py`, add `import hashlib` after the existing `import os` line.

After the existing imports block (after `from trade_manager import TradeManager`), add:

```python
from checkpoint import CheckpointManager
from startup_manager import StartupManager
```

After the `CHANNELS` list (around line 42), add:

```python
STRATEGY_VERSION = "1.0"


def _config_hash(config) -> str:
    raw = f"{config.MAX_LEVERAGE}|{config.DAILY_DRAWDOWN_LIMIT}|{config.MAX_CONSECUTIVE_LOSSES}"
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:16]
```

- [ ] **Step 2: Run existing tests to confirm no regressions so far**

```bash
pytest tests/test_main_imports.py -v
```
Expected: PASS

- [ ] **Step 3: Restructure main() — move monitors and closures before warmup**

The current `main()` structure at lines 115–461:
- Lines 116–118: gateway start + wait for connection
- Lines 120–153: instrument validate + contract resolve
- Line 154: `await gateway.subscribe(CHANNELS)`  ← **move this AFTER warmup**
- Lines 156–161: `health_monitor`, `market_status_monitor`, `basis_monitor` created ← **move before warmup**
- Lines 163–169: signal handlers ← **move before warmup**
- Line 171: `_last_features` ← **move before warmup**
- Lines 175–451: closure definitions + task list

Replace the section from line 154 through the task list with the following structure (replace **only** the content from `await gateway.subscribe(CHANNELS)` down to and including the `tasks = [...]` list, keeping everything before and after intact):

```python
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

    _last_features: list[object] = [None]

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
                _last_features[0] = features
                await research_queue.put(features)

    async def research_task() -> None:
        while True:
            features = await research_queue.get()
            result = research_engine.analyse(features)
            research_queue.task_done()
            await signal_queue.put(result)

    _last_closed_count = 0

    async def signal_task() -> None:
        nonlocal _last_closed_count
        while True:
            result = await signal_queue.get()
            signal_queue.task_done()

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
                        signal_engine.mark_accepted()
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
        asyncio.create_task(research_task()),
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

    # ── Subscribe to live feed (AFTER warmup) ─────────────────────────────────
    await gateway.subscribe(CHANNELS)

    # ── Remaining tasks ───────────────────────────────────────────────────────

    async def rollover_task() -> None:
        """Check hourly whether the active contract needs rolling."""
        while True:
            await asyncio.sleep(3600.0)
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
                if execution_engine.open_position is None:
                    trade_manager.open_position = None
                structured_log.log_rollover(
                    old_contract=old_contract_symbol,
                    new_contract=gateway.active_product_id,
                )
                trade_manager._active_contract = gateway.active_product_id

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
                }
                for t in performance_tracker.trades[-50:]
            ][::-1]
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
```

- [ ] **Step 4: Add checkpoint write to the finally block**

In the `finally:` block (after the `await asyncio.gather` and the existing cancel loop), add checkpoint write BEFORE the existing "Auto-close open position" block:

```python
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
```

- [ ] **Step 5: Run the full test suite**

```bash
pytest --tb=short -q
```
Expected: 315+ passed, same 3 pre-existing failures, 0 new failures

- [ ] **Step 6: Commit**

```bash
git add main.py
git commit -m "feat: wire StartupManager into main — warmup before subscribe, checkpoint on shutdown"
```

---

### Task 7: Dashboard Startup Panel

**Files:**
- Modify: `dashboard.py` (add `set_startup_result()` method + startup section in HTML)
- Modify: `tests/test_dashboard_instrument.py` (append startup panel test)

**Interfaces:**
- Consumes: `stats["startup"]` dict with keys `source`, `bars_loaded`, `init_time_s`, `checkpoint_age_s` (float|None), `warmup_bars_now`
- Produces: `DashboardServer.set_startup_result(result: StartupResult)` (convenience method for immediate pre-task-tick display)

The startup panel is rendered by JavaScript from `stats.startup` — no server-side HTML template changes needed beyond adding the `<div id="startupPanel">` container and the JS rendering code.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_dashboard_instrument.py`:

```python
def test_dashboard_startup_stats_in_api_response():
    import threading
    import urllib.request
    import json
    from dashboard import DashboardServer

    srv = DashboardServer(port=0)  # port 0 = OS assigns free port
    # Instead of starting the server (needs a free port), test the stats merge directly
    srv._stats = {
        "startup": {
            "source": "preload",
            "bars_loaded": 23,
            "init_time_s": 2.41,
            "checkpoint_age_s": None,
            "warmup_bars_now": 23,
        }
    }
    stats = srv.get_stats()
    assert stats["startup"]["source"] == "preload"
    assert stats["startup"]["bars_loaded"] == 23


def test_dashboard_set_startup_result():
    from dashboard import DashboardServer
    from startup_manager import StartupResult

    srv = DashboardServer(port=0)
    result = StartupResult(source="checkpoint", bars_loaded=21, init_time_s=0.08, checkpoint_age_s=42.3)
    srv.set_startup_result(result)
    stats = srv.get_stats()
    assert stats["startup"]["source"] == "checkpoint"
    assert stats["startup"]["checkpoint_age_s"] == 42.3
```

- [ ] **Step 2: Run to verify they fail**

```bash
pytest tests/test_dashboard_instrument.py::test_dashboard_startup_stats_in_api_response tests/test_dashboard_instrument.py::test_dashboard_set_startup_result -v
```
Expected: `AttributeError: 'DashboardServer' object has no attribute 'set_startup_result'` (or similar)

- [ ] **Step 3: Add set_startup_result() to DashboardServer**

In `dashboard.py`, inside `DashboardServer`, after the `start()` method:

```python
    def set_startup_result(self, result) -> None:
        """Immediately publish startup result to stats (before first dashboard_task tick)."""
        with self._lock:
            self._stats["startup"] = {
                "source":           result.source,
                "bars_loaded":      result.bars_loaded,
                "init_time_s":      round(result.init_time_s, 2),
                "checkpoint_age_s": round(result.checkpoint_age_s, 1)
                                    if result.checkpoint_age_s is not None else None,
                "warmup_bars_now":  result.bars_loaded,
            }
```

- [ ] **Step 4: Add startup panel HTML + JS**

In `dashboard.py`, in the `_HTML` string:

After the closing `</div>` of `<div id="header">` (around line 126), add the startup panel div:

```html
<div id="startupPanel" class="cards" style="padding-bottom:0;display:none">
  <div class="card" style="min-width:320px">
    <div class="lbl">Startup</div>
    <div id="startupSource" class="val" style="font-size:13px">—</div>
    <div id="startupDetail" style="font-size:10px;color:#8b949e;margin-top:2px"></div>
  </div>
</div>
```

In the `<script>` section, inside the `tick()` function (find the existing function that calls `/api/stats` and updates the DOM), add after the existing stat updates:

```javascript
      // Startup panel
      const su = d.startup;
      if (su) {
        const panel = document.getElementById('startupPanel');
        panel.style.display = '';
        const src = su.source;
        const srcEl = document.getElementById('startupSource');
        if (src === 'checkpoint') {
          srcEl.textContent = '✓ Checkpoint  (' + (su.checkpoint_age_s != null ? su.checkpoint_age_s.toFixed(0) + 's ago' : '') + ')';
          srcEl.style.color = '#56d364';
        } else if (src === 'preload') {
          srcEl.textContent = '✓ Preload  (' + su.bars_loaded + ' bars)';
          srcEl.style.color = '#58a6ff';
        } else {
          const need = 21, have = su.warmup_bars_now || 0;
          const eta = have > 0 ? Math.round((need - have) * 3) : '?';
          srcEl.textContent = '◌ Live warmup  ' + have + '/21 bars  (~' + eta + ' min)';
          srcEl.style.color = '#d29922';
        }
        document.getElementById('startupDetail').textContent =
          'Init: ' + su.init_time_s + 's';
      }
```

- [ ] **Step 5: Run tests to verify they pass**

```bash
pytest tests/test_dashboard_instrument.py -v
```
Expected: all dashboard tests PASS

- [ ] **Step 6: Run full suite**

```bash
pytest --tb=short -q
```
Expected: 315+ passed, same 3 pre-existing failures

- [ ] **Step 7: Commit**

```bash
git add dashboard.py tests/test_dashboard_instrument.py
git commit -m "feat: dashboard startup panel — source, bars, init time"
```

---

### Task 8: Integration Validation Tests

**Files:**
- Create: `tests/test_startup_warmup.py`

**What these tests verify:**
1. The full pipeline processes injected historical candles identically to live candles (same `_apply_candle()` path)
2. `get_state()` → `restore_state()` produces bit-identical feature outputs after one more candle
3. ATR, Bollinger, and percentile values match within `1e-9` after checkpoint restore

- [ ] **Step 1: Write the tests**

```python
# tests/test_startup_warmup.py
"""
Integration tests validating that the warmup architecture produces
identical market data and feature states across all three paths.
"""
import asyncio
import math
import time
import pytest
from collections import deque

from models import Candle
from market_data import MarketDataEngine
from feature_store import FeatureEngine


def _make_candle(i: int, base_price: float = 62000.0) -> Candle:
    """Generate a synthetic 3-minute candle."""
    noise = (i % 7 - 3) * 50.0
    p = base_price + noise
    return Candle(
        ts=1720476000 + i * 180,
        open=p,
        high=p + 80.0,
        low=p - 60.0,
        close=p + 20.0,
        volume=1.0 + (i % 5) * 0.3,
    )


def _make_1m_candle(i: int, base_price: float = 62000.0) -> dict:
    """Generate a synthetic 1-minute REST candle dict."""
    noise = (i % 7 - 3) * 20.0
    p = base_price + noise
    return {
        "start": str(1720476000 + i * 60),
        "open": str(p), "high": str(p + 30.0),
        "low": str(p - 25.0), "close": str(p + 5.0),
        "volume": str(0.5 + (i % 5) * 0.1),
    }


def _feed_direct(n_candles: int = 70) -> tuple[MarketDataEngine, FeatureEngine]:
    """Feed n_candles 1-minute candles directly through _apply_candle."""
    mde = MarketDataEngine()
    fe = FeatureEngine()
    for i in range(n_candles):
        mde._apply_candle(_make_1m_candle(i))
    return mde, fe


def _compute_features(mde: MarketDataEngine, fe: FeatureEngine):
    """Call feature_engine.compute() with the current snapshot."""
    snap = mde.snapshot
    snap.bids = [(62100.0, 0.5), (62090.0, 1.0)]
    snap.asks = [(62110.0, 0.5), (62120.0, 1.0)]
    snap.best_bid = 62100.0
    snap.best_ask = 62110.0
    snap.mid_price = 62105.0
    snap.mark_price = 62105.0
    snap.equity = 10000.0
    return fe.compute(snap)


def test_get_state_restore_state_produces_identical_features():
    """After checkpoint restore, feature outputs must be bit-identical to the original."""
    mde_a, fe_a = _feed_direct(70)
    feats_a = _compute_features(mde_a, fe_a)
    assert feats_a is not None, "Expected features after 70 candles"

    # Save state
    md_state = mde_a.get_state()
    fe_state = fe_a.get_state()

    # Restore onto fresh instances
    mde_b = MarketDataEngine()
    fe_b = FeatureEngine()
    mde_b.restore_state(md_state)
    fe_b.restore_state(fe_state)

    # Feed one more candle to both and compare
    next_candle = _make_1m_candle(70)
    mde_a._apply_candle(next_candle)
    mde_b._apply_candle(next_candle)

    feats_b = _compute_features(mde_b, fe_b)
    assert feats_b is not None

    assert abs(feats_a.atr_14 - feats_b.atr_14) < 1e-9, (
        f"ATR mismatch: {feats_a.atr_14} vs {feats_b.atr_14}"
    )
    assert abs(feats_a.bb_upper - feats_b.bb_upper) < 1e-9, (
        f"BB upper mismatch: {feats_a.bb_upper} vs {feats_b.bb_upper}"
    )
    assert abs(feats_a.bb_lower - feats_b.bb_lower) < 1e-9, (
        f"BB lower mismatch: {feats_a.bb_lower} vs {feats_b.bb_lower}"
    )
    assert abs(feats_a.bandwidth_percentile - feats_b.bandwidth_percentile) < 1e-9, (
        f"Bandwidth percentile mismatch: {feats_a.bandwidth_percentile} vs {feats_b.bandwidth_percentile}"
    )
    assert abs(feats_a.atr_percentile - feats_b.atr_percentile) < 1e-9, (
        f"ATR percentile mismatch: {feats_a.atr_percentile} vs {feats_b.atr_percentile}"
    )
    assert abs(feats_a.volume_percentile - feats_b.volume_percentile) < 1e-9, (
        f"Volume percentile mismatch: {feats_a.volume_percentile} vs {feats_b.volume_percentile}"
    )


def test_70_one_minute_candles_produce_at_least_21_three_minute_bars():
    """Verify the 1m→3m aggregation math: 70 candles must produce >= 21 bars."""
    mde, _ = _feed_direct(70)
    assert len(mde.snapshot.candles_3m) >= 21, (
        f"Expected >= 21 3m bars, got {len(mde.snapshot.candles_3m)}"
    )


def test_features_computed_after_preload_are_not_none():
    """After feeding 70 candles, feature_engine.compute() must return a result."""
    mde, fe = _feed_direct(70)
    feats = _compute_features(mde, fe)
    assert feats is not None


def test_preload_candle_pipeline_via_raw_queue():
    """Inject candles through raw_queue → demux → market_queue → _apply_candle path."""
    raw_queue: asyncio.Queue = asyncio.Queue()
    market_queue: asyncio.Queue = asyncio.Queue()
    feature_queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    mde = MarketDataEngine()

    candles_1m = [_make_1m_candle(i) for i in range(70)]

    async def run():
        # Inject into raw_queue as WS messages
        for c in candles_1m:
            msg = {"channel": "candles", "events": [{"candles": [c]}]}
            await raw_queue.put(msg)

        # Run demux (drain raw_queue → market_queue)
        while not raw_queue.empty():
            msg = await raw_queue.get()
            await market_queue.put(msg)

        # Run market_data processing (drain market_queue)
        while not market_queue.empty():
            msg = await market_queue.get()
            mde._route(msg)
            if len(mde.snapshot.candles_3m) >= 21:
                # simulate feature_queue.put (just verify we reach this point)
                break

    asyncio.get_event_loop().run_until_complete(run())
    assert len(mde.snapshot.candles_3m) >= 21, (
        f"Pipeline injection produced only {len(mde.snapshot.candles_3m)} bars"
    )


def test_get_state_is_json_serialisable():
    """Checkpoint state must be round-trippable through json.dumps/loads."""
    import json
    mde, fe = _feed_direct(70)
    md_state = mde.get_state()
    fe_state = fe.get_state()
    # Must not raise
    md_json = json.dumps(md_state)
    fe_json = json.dumps(fe_state)
    md_loaded = json.loads(md_json)
    fe_loaded = json.loads(fe_json)
    assert md_loaded["candles_3m"][-1]["ts"] == md_state["candles_3m"][-1]["ts"]
    assert fe_loaded["atr_value"] == fe_state["atr_value"]


def test_restore_state_does_not_affect_future_bars_if_no_new_data():
    """Restoring state and computing immediately (without new candles) must not crash."""
    mde_a, fe_a = _feed_direct(70)
    mde_b = MarketDataEngine()
    fe_b = FeatureEngine()
    mde_b.restore_state(mde_a.get_state())
    fe_b.restore_state(fe_a.get_state())
    feats = _compute_features(mde_b, fe_b)
    assert feats is not None
```

- [ ] **Step 2: Run to verify they pass**

```bash
pytest tests/test_startup_warmup.py -v
```
Expected: all 7 tests PASS

- [ ] **Step 3: Run full test suite**

```bash
pytest --tb=short -q
```
Expected: 322+ passed (315 existing + 7 new), same 3 pre-existing failures

- [ ] **Step 4: Commit**

```bash
git add tests/test_startup_warmup.py
git commit -m "test: startup warmup integration validation — ATR/Bollinger/percentile equivalence"
```

---

## Self-Review

**Spec coverage check:**

| Spec requirement | Task |
|---|---|
| Checkpoint write on shutdown | Task 6 (finally block) |
| Checkpoint validate: age, contract, strategy_version, config_hash, version, checksum, missing keys | Task 1 |
| REST preload via `get_historical_candles()` | Task 2 |
| Inject into `gateway.raw_queue` as WS messages | Task 5 |
| Single pipeline principle — all candles through `_apply_candle()` | Task 8 (verified) |
| `feature_store.get_state / restore_state` | Task 3 |
| `market_data.get_state / restore_state` | Task 4 |
| Pipeline tasks started before warmup | Task 6 |
| Dashboard startup panel | Task 7 |
| `STRATEGY_VERSION = "1.0"` in main.py | Task 6 |
| Config hash covers `MAX_LEVERAGE`, `DAILY_DRAWDOWN_LIMIT`, `MAX_CONSECUTIVE_LOSSES` | Task 6 |
| ATR/Bollinger/percentile equivalence after restore | Task 8 |
| Log reason on checkpoint discard | Task 5 (_try_checkpoint) |
| Delete corrupt checkpoint file automatically | Task 1 (read()) |

All spec requirements have a corresponding task. No gaps.

**Placeholder scan:** No TBDs, TODOs, or vague steps. Every step has complete code.

**Type consistency:**
- `StartupResult` is a `@dataclass` — fields used in Task 6 (`_startup_result.source`, `.bars_loaded`, `.init_time_s`, `.checkpoint_age_s`) match the definition in Task 5
- `CheckpointManager.write(market_data_engine, feature_engine, ...)` — called in Task 6 with `(market_data, feature_engine, ...)` — matches Task 1 signature
- `get_state()` / `restore_state(state)` — defined in Tasks 3 and 4, consumed in Tasks 1 and 5 — consistent
- `FeatureEngine._prev_atr` → JSON key `"atr_value"` — consistent across Tasks 3 and 5
- `gateway.raw_queue: asyncio.Queue` — consumed in Task 5 (injection) and Task 8 — correct

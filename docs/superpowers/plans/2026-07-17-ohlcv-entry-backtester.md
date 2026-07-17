# OHLCV Entry-Direction Backtester Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Test whether entering with the 4-hour trend beats entering against it, under the same volatility/volume conditions the live strategy already gates on, using real historical OHLCV price simulation instead of MFE/MAE approximation.

**Architecture:** Fetch and cache ~26 days of real 1-minute OHLCV via paginated REST, aggregate to 3-minute bars using an extracted-and-shared version of the live pipeline's exact bucketing logic, replay the bars through a real `FeatureEngine` instance with no look-ahead, find candidate bars using `trend_continuation.py`'s real imported gate thresholds, and simulate both a trend-aligned and a counter-trend entry per candidate against the real subsequent price path.

**Tech Stack:** Python 3, existing project modules only (`models.py`, `feature_store.py`, `gateway.py`, `config.py`, `trend_continuation.py`) — no new dependencies.

## Global Constraints

- Never duplicate a threshold or formula that already exists elsewhere in the codebase — import it. Specifically: `_MIN_BANDWIDTH_PCT`, `_MIN_ATR_PCT`, `_MIN_VOLUME_PCT` from `trend_continuation.py`; `contract_size`/`fee_taker_pct` conceptually match `instrument.BIT_INSTRUMENT` (0.01, 0.0002) but this tool defines its own small local constants since it does not import `instrument.py` — see Task 5.
- Stop distance = `atr_14 × 1.0` (matches `TREND_REGIME.stop_mult` in `trend_continuation.py`). Target distance = `stop_distance × 0.75` (matches the live `tp1_atr_mult` in `trend_continuation.py`). These are the only two exit levels this tool models — no TP2, no breakeven, no trail.
- No look-ahead: at simulated bar `i`, only bars `0..i` may ever be visible to feature computation or candidate detection. Outcome simulation for a candidate at bar `i` only ever inspects bars `i+1` onward.
- If both the stop and the target would be touched within the same subsequent bar, the stop wins (conservative convention already used elsewhere in this project).
- A candidate whose outcome is never resolved before the data runs out is excluded from results, not force-closed at a fabricated price.
- This tool reports outcome distributions per candidate bar, not a compounding equity curve — candidates may overlap in time and there is no "one position at a time" constraint.
- No live network calls in any test. All HTTP-touching tests mock `CoinbaseGateway._get`.
- Full existing test suite must remain green.

---

### Task 1: Extract shared 3-minute bar aggregation

**Files:**
- Modify: `market_data.py` (add `_combine_3m_bars` and `aggregate_1m_to_3m`; change `MarketDataEngine._apply_candle` to call `_combine_3m_bars`)
- Test: `tests/test_market_data.py`

**Interfaces:**
- Produces: `_combine_3m_bars(three: list[Candle]) -> Candle` (module-level function, not a method) — combines exactly 3 consecutive 1-minute `Candle` objects into one 3-minute `Candle`.
- Produces: `aggregate_1m_to_3m(bars: list[Candle]) -> list[Candle]` (module-level function) — batch version used by the backtester in later tasks: sorts and deduplicates by `ts`, groups into consecutive non-overlapping triples, drops any trailing 1 or 2 bars that don't complete a group of 3.

- [ ] **Step 1: Read the current implementation to confirm exact behavior**

Run: `sed -n '75,106p' market_data.py`

Confirm it matches:
```python
def _apply_candle(self, candle: dict) -> None:
    bar = Candle(
        ts=int(candle["start"]),
        open=float(candle["open"]),
        high=float(candle["high"]),
        low=float(candle["low"]),
        close=float(candle["close"]),
        volume=float(candle["volume"]),
    )
    # Use dict to deduplicate by start timestamp (Coinbase sends updates to in-progress candle)
    self._min1_buffer[bar.ts] = bar
    if len(self._min1_buffer) >= 4:
        # Wait for 4 entries so the oldest 3 are confirmed complete (4th proves they closed)
        sorted_bars = sorted(self._min1_buffer.values(), key=lambda c: c.ts)
        three = sorted_bars[:3]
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
        # Remove the 3 emitted bars from the buffer
        for b in three:
            del self._min1_buffer[b.ts]
```

- [ ] **Step 2: Write the failing tests for the new module-level functions**

Add to `tests/test_market_data.py` (check the existing imports at the top of that file first — it already imports `Candle` and `MarketDataEngine` from `models`/`market_data`; add `_combine_3m_bars, aggregate_1m_to_3m` to the `market_data` import):

```python
def test_combine_3m_bars_aggregates_ohlcv_correctly():
    from market_data import _combine_3m_bars
    three = [
        Candle(ts=100, open=10.0, high=12.0, low=9.0,  close=11.0, volume=1.0),
        Candle(ts=160, open=11.0, high=15.0, low=10.5, close=14.0, volume=2.0),
        Candle(ts=220, open=14.0, high=14.5, low=8.0,  close=13.0, volume=3.0),
    ]
    result = _combine_3m_bars(three)
    assert result.ts == 100          # first bar's ts
    assert result.open == 10.0       # first bar's open
    assert result.high == 15.0       # max across the three
    assert result.low == 8.0         # min across the three
    assert result.close == 13.0      # last bar's close
    assert result.volume == 6.0      # sum across the three


def test_aggregate_1m_to_3m_groups_consecutive_triples():
    from market_data import aggregate_1m_to_3m
    bars = [Candle(ts=i * 60, open=float(i), high=float(i) + 1,
                    low=float(i) - 1, close=float(i) + 0.5, volume=1.0)
            for i in range(9)]  # 9 bars -> exactly 3 groups of 3
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 3
    assert result[0].ts == 0
    assert result[1].ts == 180   # first bar of the 2nd group of 3 (i=3 -> ts=180)
    assert result[2].ts == 360


def test_aggregate_1m_to_3m_drops_incomplete_trailing_group():
    from market_data import aggregate_1m_to_3m
    bars = [Candle(ts=i * 60, open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0)
            for i in range(8)]  # 8 bars -> 2 complete groups, 2 leftover dropped
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 2


def test_aggregate_1m_to_3m_dedupes_by_ts_keeping_last():
    from market_data import aggregate_1m_to_3m
    bars = [
        Candle(ts=0,   open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=60,  open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=120, open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=60,  open=9.0, high=9.0, low=9.0, close=9.0, volume=9.0),  # resend of ts=60
    ]
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 1
    assert result[0].volume == 1.0 + 9.0 + 1.0  # ts=0, ts=60(resent), ts=120 — sorted by ts


def test_apply_candle_still_emits_identical_3m_bars_after_extraction():
    """Regression guard: live streaming behavior must be byte-identical to
    before the _combine_3m_bars extraction."""
    from market_data import MarketDataEngine
    engine = MarketDataEngine()
    for i in range(4):
        engine._apply_candle({
            "start": str(i * 60), "open": str(i), "high": str(i + 1),
            "low": str(i - 1), "close": str(i + 0.5), "volume": "1.0",
        })
    assert len(engine.snapshot.candles_3m) == 1
    bar = engine.snapshot.candles_3m[0]
    assert bar.ts == 0
    assert bar.open == 0.0
    assert bar.high == 3.0    # max(1,2,3) from bars i=0,1,2
    assert bar.low == -1.0    # min(-1,0,1) from bars i=0,1,2
    assert bar.close == 2.5   # i=2 -> close = 2 + 0.5
    assert bar.volume == 3.0  # 1.0 * 3
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_market_data.py -k "combine_3m or aggregate_1m_to_3m" -v`
Expected: FAIL with `ImportError` or `AttributeError` (`_combine_3m_bars`/`aggregate_1m_to_3m` don't exist yet)

- [ ] **Step 4: Implement the extraction**

In `market_data.py`, add these two module-level functions above the `MarketDataEngine` class (after the imports, before `class MarketDataEngine:`):

```python
def _combine_3m_bars(three: list[Candle]) -> Candle:
    """Combine exactly 3 consecutive 1-minute Candle objects into one 3-minute Candle."""
    return Candle(
        ts=three[0].ts,
        open=three[0].open,
        high=max(c.high for c in three),
        low=min(c.low for c in three),
        close=three[2].close,
        volume=sum(c.volume for c in three),
    )


def aggregate_1m_to_3m(bars: list[Candle]) -> list[Candle]:
    """Group 1-minute candles into non-overlapping 3-minute candles (batch mode).

    Input need not be pre-sorted or de-duplicated by ts — Coinbase resends
    updates to in-progress candles under the same ts, same convention as the
    live streaming buffer in MarketDataEngine._apply_candle. Trailing bars
    that don't fill a complete group of 3 are dropped (incomplete).
    """
    dedup: dict[int, Candle] = {}
    for b in bars:
        dedup[b.ts] = b
    sorted_bars = sorted(dedup.values(), key=lambda c: c.ts)
    result: list[Candle] = []
    for i in range(0, len(sorted_bars) - 2, 3):
        result.append(_combine_3m_bars(sorted_bars[i:i + 3]))
    return result
```

Then replace the body of `_apply_candle` (the inline `bar_3m = Candle(...)` construction) with a call to `_combine_3m_bars`:

```python
    def _apply_candle(self, candle: dict) -> None:
        bar = Candle(
            ts=int(candle["start"]),
            open=float(candle["open"]),
            high=float(candle["high"]),
            low=float(candle["low"]),
            close=float(candle["close"]),
            volume=float(candle["volume"]),
        )
        # Use dict to deduplicate by start timestamp (Coinbase sends updates to in-progress candle)
        self._min1_buffer[bar.ts] = bar
        if len(self._min1_buffer) >= 4:
            # Wait for 4 entries so the oldest 3 are confirmed complete (4th proves they closed)
            sorted_bars = sorted(self._min1_buffer.values(), key=lambda c: c.ts)
            three = sorted_bars[:3]
            bar_3m = _combine_3m_bars(three)
            self.snapshot.candles_3m.append(bar_3m)
            self.snapshot.open_interest_change = (
                self.snapshot.open_interest - self._prev_candle_oi
            )
            self._prev_candle_oi = self.snapshot.open_interest
            # Remove the 3 emitted bars from the buffer
            for b in three:
                del self._min1_buffer[b.ts]
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_market_data.py -v`
Expected: all PASS, including the 5 new tests and every pre-existing test in the file (the regression guard).

- [ ] **Step 6: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus the baseline (2 pre-existing, unrelated failures in `test_pnl_regression.py`/`test_shadow_pyramiding.py` caused by the live bot's growing `logs/trades.jsonl` are expected and not something this task touches).

- [ ] **Step 7: Commit**

```bash
git add market_data.py tests/test_market_data.py
git commit -m "refactor: extract shared 3-min bar aggregation for backtester reuse

_combine_3m_bars and aggregate_1m_to_3m let the upcoming OHLCV backtester
reuse the exact same bucketing math the live pipeline uses, instead of a
second hand-written copy. _apply_candle's live behavior is unchanged —
verified by a byte-identical regression test."
```

---

### Task 2: Fetch and cache historical OHLCV

**Files:**
- Create: `tools/historical_data.py`
- Test: `tests/test_historical_data.py`

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: `fetch_and_cache_candles(symbol: str, gateway, cache_path: str) -> int` (async function; `gateway` is any object exposing an async `_get(path: str) -> dict` method — in production this is a real `CoinbaseGateway`, in tests it's a mock). Returns the count of unique candles written.
- Produces: `load_cached_candles(cache_path: str) -> list[Candle]` — later tasks (3, 5) call this to get the sorted, deduplicated candle series to feed into `aggregate_1m_to_3m`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_historical_data.py`:

```python
from __future__ import annotations
import asyncio
import json
import sys
import os
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.historical_data import fetch_and_cache_candles, load_cached_candles


def _candle(ts: int, price: float = 100.0) -> dict:
    return {
        "start": str(ts), "low": str(price - 1), "high": str(price + 1),
        "open": str(price), "close": str(price + 0.5), "volume": "10.0",
    }


def test_fetch_and_cache_writes_all_candles_then_stops_after_3_empty(tmp_path):
    gw = AsyncMock()
    batch1 = {"candles": [_candle(220), _candle(160), _candle(100)]}
    batch2 = {"candles": [_candle(40), _candle(-20)]}
    empty = {"candles": []}
    gw._get.side_effect = [batch1, batch2, empty, empty, empty]

    cache_path = str(tmp_path / "test_cache.jsonl")
    n = asyncio.run(fetch_and_cache_candles("TEST-SYM", gw, cache_path))

    assert n == 5
    assert gw._get.call_count == 5   # loop must stop after 3 consecutive empty responses


def test_fetch_and_cache_stops_immediately_if_first_3_are_empty(tmp_path):
    gw = AsyncMock()
    empty = {"candles": []}
    gw._get.side_effect = [empty, empty, empty]

    cache_path = str(tmp_path / "test_cache.jsonl")
    n = asyncio.run(fetch_and_cache_candles("TEST-SYM", gw, cache_path))

    assert n == 0
    assert gw._get.call_count == 3
    assert os.path.exists(cache_path)   # still writes an (empty) cache file


def test_load_cached_candles_sorted_and_deduped_keeping_last_write(tmp_path):
    cache_path = tmp_path / "test_cache.jsonl"
    lines = [_candle(200, price=1.0), _candle(100, price=2.0), _candle(200, price=3.0)]
    with open(cache_path, "w") as f:
        for c in lines:
            f.write(json.dumps(c) + "\n")

    candles = load_cached_candles(str(cache_path))

    assert [c.ts for c in candles] == [100, 200]
    assert candles[1].open == 3.0   # last line for ts=200 wins
    assert candles[0].open == 2.0


def test_load_cached_candles_skips_blank_lines(tmp_path):
    cache_path = tmp_path / "test_cache.jsonl"
    with open(cache_path, "w") as f:
        f.write(json.dumps(_candle(100)) + "\n")
        f.write("\n")
        f.write(json.dumps(_candle(160)) + "\n")

    candles = load_cached_candles(str(cache_path))
    assert len(candles) == 2
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_historical_data.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'tools.historical_data'`

- [ ] **Step 3: Implement**

Create `tools/historical_data.py`:

```python
"""tools/historical_data.py — fetch and cache real historical OHLCV for backtesting.

One-time fetch, cached to disk. Run directly: `python3 tools/historical_data.py [SYMBOL]`.
Read-only research tool — does not touch any production trading path.
"""
from __future__ import annotations
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle

_CACHE_DIR = "data"
_CHUNK_SECONDS = 300 * 60   # 300 one-minute candles per request (Coinbase's per-request max)


def _default_cache_path(symbol: str) -> str:
    return os.path.join(_CACHE_DIR, f"historical_candles_{symbol}.jsonl")


async def fetch_and_cache_candles(symbol: str, gateway, cache_path: str) -> int:
    """Walk backward from now in 300-candle windows until 3 consecutive empty
    responses (data exhausted), writing raw 1-minute candle dicts to a JSONL
    cache. Returns the number of unique candles written.

    `gateway` must expose an async `_get(path: str) -> dict` method — a real
    CoinbaseGateway in production, a mock in tests.
    """
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)

    now = int(time.time())
    end = now
    empty_streak = 0
    all_candles: dict[int, dict] = {}

    while empty_streak < 3:
        start = end - _CHUNK_SECONDS
        data = await gateway._get(
            f"/products/{symbol}/candles"
            f"?granularity=ONE_MINUTE&start={start}&end={end}&limit=300"
        )
        candles = data.get("candles", [])
        if not candles:
            empty_streak += 1
        else:
            empty_streak = 0
            for c in candles:
                all_candles[int(c["start"])] = c
        end = start

    with open(cache_path, "w") as f:
        for ts in sorted(all_candles.keys()):
            f.write(json.dumps(all_candles[ts]) + "\n")

    return len(all_candles)


def load_cached_candles(cache_path: str) -> list[Candle]:
    """Read the cache back as sorted, deduplicated Candle objects."""
    dedup: dict[int, Candle] = {}
    with open(cache_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            c = json.loads(line)
            ts = int(c["start"])
            dedup[ts] = Candle(
                ts=ts,
                open=float(c["open"]),
                high=float(c["high"]),
                low=float(c["low"]),
                close=float(c["close"]),
                volume=float(c["volume"]),
            )
    return sorted(dedup.values(), key=lambda c: c.ts)


if __name__ == "__main__":
    from gateway import CoinbaseGateway
    from config import load_config

    async def _main() -> None:
        config = load_config()
        gateway = CoinbaseGateway(config, asyncio.Queue())
        symbol = sys.argv[1] if len(sys.argv) > 1 else "BIT-31JUL26-CDE"
        cache_path = _default_cache_path(symbol)
        n = await fetch_and_cache_candles(symbol, gateway, cache_path)
        print(f"Cached {n} candles for {symbol} -> {cache_path}")

    asyncio.run(_main())
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_historical_data.py -v`
Expected: all 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add tools/historical_data.py tests/test_historical_data.py
git commit -m "feat(tools): fetch and cache real historical OHLCV via paginated REST

Walks backward from now in 300-candle windows until 3 consecutive empty
responses, caching raw 1-min candles to data/historical_candles_<symbol>.jsonl.
One-time fetch, not part of any live/scheduled path — read-only research tool."
```

---

### Task 3: Feature replay and candidate detection

**Files:**
- Create: `tools/ohlcv_backtest.py`
- Test: `tests/test_ohlcv_backtest.py`

**Interfaces:**
- Consumes: `Candle` from `models.py`; `aggregate_1m_to_3m` from `market_data.py` (Task 1, not called directly by this task's functions but used by whoever assembles the final bar series — see Task 5); `FeatureEngine` from `feature_store.py`; `_MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT` from `trend_continuation.py`.
- Produces: `build_snapshot_for_bars(bars: list[Candle]) -> MarketSnapshot`.
- Produces: `replay_features(bars: list[Candle]) -> list`  (list of `FeatureSnapshot | None`, one per input bar, in order — later tasks (4, 5) index into this list by bar index).
- Produces: `find_candidates(features: list) -> list[int]` — indices into the `bars`/`features` lists.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_ohlcv_backtest.py`:

```python
from __future__ import annotations
import sys
import os
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle
from tools.ohlcv_backtest import build_snapshot_for_bars, replay_features, find_candidates


def _flat_bars(n: int, price: float = 100.0) -> list[Candle]:
    return [Candle(ts=i * 180, open=price, high=price + 0.1, low=price - 0.1,
                    close=price, volume=1.0) for i in range(n)]


def _volatile_bars(n: int, start_price: float = 100.0) -> list[Candle]:
    """Bars with expanding range and rising volume — should eventually clear
    the bandwidth/ATR/volume gates."""
    bars = []
    price = start_price
    for i in range(n):
        rng = 1.0 + i * 0.5
        vol = 1.0 + i * 0.3
        bars.append(Candle(ts=i * 180, open=price, high=price + rng,
                            low=price - rng, close=price + (rng * 0.3), volume=vol))
        price += rng * 0.1
    return bars


def test_build_snapshot_for_bars_uses_empty_book_and_trades():
    bars = _flat_bars(25)
    snap = build_snapshot_for_bars(bars)
    assert snap.bids == []
    assert snap.asks == []
    assert len(snap.last_trades) == 0
    assert snap.candles_3m[-1].close == bars[-1].close


def test_build_snapshot_for_bars_windows_to_last_500():
    bars = _flat_bars(600)
    snap = build_snapshot_for_bars(bars)
    assert len(snap.candles_3m) == 500
    assert snap.candles_3m[-1].ts == bars[-1].ts


def test_replay_features_returns_none_before_warmup():
    bars = _flat_bars(15)   # FeatureEngine needs >= 20 bars
    features = replay_features(bars)
    assert len(features) == 15
    assert all(f is None for f in features)


def test_replay_features_no_lookahead():
    """Feature at index i must be identical whether or not later bars exist —
    proves step i never sees bars after i."""
    bars = _volatile_bars(40)
    features_full = replay_features(bars)
    features_truncated = replay_features(bars[:25])
    assert features_full[24].bandwidth_percentile == features_truncated[24].bandwidth_percentile
    assert features_full[24].trend_ema == features_truncated[24].trend_ema


def test_find_candidates_returns_only_qualifying_indices():
    bars = _flat_bars(25)                       # never qualifies: flat, low ATR/volume
    features = replay_features(bars)
    assert find_candidates(features) == []


def test_find_candidates_skips_none_entries():
    bars = _flat_bars(10)   # all None (below warmup)
    features = replay_features(bars)
    assert find_candidates(features) == []
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'tools.ohlcv_backtest'`

- [ ] **Step 3: Implement**

Create `tools/ohlcv_backtest.py`:

```python
"""tools/ohlcv_backtest.py — OHLCV entry-direction backtester.

Tests whether entering with the 4-hour trend (trend_ema) beats entering
against it, under the same volatility/volume conditions trend_continuation.py
already gates on, using real historical price simulation. Does NOT replay
trend_continuation's exact entry formula — weighted_ofi and aggression
require order-book/trade-tape data with zero historical availability on any
public API (see docs/superpowers/specs/2026-07-17-ohlcv-entry-backtester-design.md).
Read-only research tool — does not touch any production trading path.
"""
from __future__ import annotations
import os
import sys
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle, MarketSnapshot
from feature_store import FeatureEngine
from trend_continuation import _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT


def build_snapshot_for_bars(bars: list[Candle]) -> MarketSnapshot:
    """Build a synthetic MarketSnapshot from a rolling window of 3-min bars.

    bids/asks/last_trades are intentionally empty. Every OFI/aggression/VWAP
    field FeatureEngine computes from these has a guarded zero/neutral
    fallback (see feature_store.py's division guards) and none of those
    fields are read by this tool's candidate/direction logic.
    """
    last_close = bars[-1].close if bars else 0.0
    window = deque(bars[-500:], maxlen=500)
    return MarketSnapshot(
        timestamp=float(bars[-1].ts) if bars else 0.0,
        received_at=0.0,
        best_bid=last_close, best_ask=last_close, mid_price=last_close,
        mark_price=last_close, index_price=last_close,
        funding_rate=0.0, next_funding_ts=0,
        open_interest=0.0, open_interest_change=0.0,
        bids=[], asks=[],
        last_trades=deque(maxlen=500),
        candles_3m=window,
        equity=0.0, margin_used=0.0,
        unrealized_pnl=0.0, realized_pnl_today=0.0,
        is_stale=False,
    )


def replay_features(bars: list[Candle]) -> list:
    """Feed 3-min bars through one persistent FeatureEngine, one bar at a
    time, with no look-ahead: step i only ever sees bars[0..i].

    Returns a list of FeatureSnapshot | None, same length and order as bars.
    """
    engine = FeatureEngine()
    results: list = []
    for i in range(len(bars)):
        snap = build_snapshot_for_bars(bars[: i + 1])
        results.append(engine.compute(snap))
    return results


def find_candidates(features: list) -> list[int]:
    """Bar indices where the OHLCV-computable subset of trend_continuation's
    gates passes. Skips bars with no feature snapshot (warm-up, <20 bars)."""
    out: list[int] = []
    for i, f in enumerate(features):
        if f is None:
            continue
        if (f.bandwidth_percentile >= _MIN_BANDWIDTH_PCT
                and f.atr_percentile >= _MIN_ATR_PCT
                and f.volume_percentile >= _MIN_VOLUME_PCT):
            out.append(i)
    return out
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -v`
Expected: all 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add tools/ohlcv_backtest.py tests/test_ohlcv_backtest.py
git commit -m "feat(tools): OHLCV backtest feature replay and candidate detection

Feeds historical 3-min bars through the real FeatureEngine one bar at a
time (no look-ahead — verified by a dedicated test comparing truncated vs
full replay), then finds candidate bars using trend_continuation.py's real
imported gate thresholds, never a duplicated copy."
```

---

### Task 4: Outcome simulation

**Files:**
- Modify: `tools/ohlcv_backtest.py` (append)
- Test: `tests/test_ohlcv_backtest.py` (append)

**Interfaces:**
- Consumes: `Candle` from `models.py`.
- Produces: `SimResult` dataclass with fields `entry_idx: int, direction: str, entry_price: float, exit_price: float, exit_idx: int, outcome: str, r_multiple: float` — Task 5 consumes this exact shape (reads `.entry_idx`, `.r_multiple`, `.entry_price`, `.exit_price` for fee/PnL conversion).
- Produces: `simulate_from_bar(bars: list[Candle], entry_idx: int, direction: str, entry_price: float, stop_dist: float, target_dist: float) -> SimResult | None`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_ohlcv_backtest.py` (add `from dataclasses import ...` is not needed; add this import at the top of the file alongside the existing ones: `from tools.ohlcv_backtest import (build_snapshot_for_bars, replay_features, find_candidates, simulate_from_bar, SimResult)`):

```python
def _candle(ts, o, h, l, c, v=1.0):
    return Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v)


def test_simulate_from_bar_long_target_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 104, 98, 103),   # high=104 >= target(103.75); low=98 > stop(95)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "target"
    assert result.exit_idx == 1
    assert result.r_multiple == pytest.approx(0.75)


def test_simulate_from_bar_long_stop_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101, 94, 96),    # low=94 <= stop(95); high=101 < target(103.75)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"
    assert result.r_multiple == -1.0


def test_simulate_from_bar_same_bar_tie_stop_wins():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 110, 90, 95),    # both stop(95) and target(103.75) touched
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"


def test_simulate_from_bar_never_resolved_returns_none():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101, 99, 100),   # neither stop nor target touched
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="long",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is None


def test_simulate_from_bar_short_target_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 101.5, 96, 97),  # low=96 <= target(96.25); high=101.5 < stop(105)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="short",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "target"


def test_simulate_from_bar_short_stop_hit_first():
    bars = [
        _candle(0, 100, 101, 99, 100),
        _candle(1, 100, 106, 98, 105),   # high=106 >= stop(105); low=98 > target(96.25)
    ]
    result = simulate_from_bar(bars, entry_idx=0, direction="short",
                                entry_price=100.0, stop_dist=5.0, target_dist=3.75)
    assert result is not None
    assert result.outcome == "stop"
```

Add `import pytest` at the top of `tests/test_ohlcv_backtest.py` if not already present (it's used by `pytest.approx` above).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -k simulate_from_bar -v`
Expected: FAIL with `ImportError` (`simulate_from_bar`, `SimResult` don't exist yet)

- [ ] **Step 3: Implement**

Append to `tools/ohlcv_backtest.py`:

```python
from dataclasses import dataclass


@dataclass
class SimResult:
    entry_idx:   int
    direction:   str      # "long" | "short"
    entry_price: float
    exit_price:  float
    exit_idx:    int
    outcome:     str      # "stop" | "target"
    r_multiple:  float


def simulate_from_bar(
    bars: list[Candle],
    entry_idx: int,
    direction: str,
    entry_price: float,
    stop_dist: float,
    target_dist: float,
) -> SimResult | None:
    """Walk forward from entry_idx+1 through real subsequent bars to find
    which level is hit first. If both the stop and the target would be
    touched within the same bar, the stop wins (conservative — matches this
    project's existing exit-priority convention). Returns None if neither
    level is hit before the data runs out (still open — the caller must
    exclude this from results, never force-close at a fabricated price).
    """
    if direction == "long":
        stop_price = entry_price - stop_dist
        target_price = entry_price + target_dist
    else:
        stop_price = entry_price + stop_dist
        target_price = entry_price - target_dist

    for i in range(entry_idx + 1, len(bars)):
        bar = bars[i]
        if direction == "long":
            stop_hit = bar.low <= stop_price
            target_hit = bar.high >= target_price
        else:
            stop_hit = bar.high >= stop_price
            target_hit = bar.low <= target_price

        if stop_hit:
            return SimResult(
                entry_idx=entry_idx, direction=direction, entry_price=entry_price,
                exit_price=stop_price, exit_idx=i, outcome="stop", r_multiple=-1.0,
            )
        if target_hit:
            r = target_dist / stop_dist if stop_dist > 0 else 0.0
            return SimResult(
                entry_idx=entry_idx, direction=direction, entry_price=entry_price,
                exit_price=target_price, exit_idx=i, outcome="target", r_multiple=r,
            )
    return None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -v`
Expected: all tests PASS (12 total: 6 from Task 3 + 6 from this task)

- [ ] **Step 5: Commit**

```bash
git add tools/ohlcv_backtest.py tests/test_ohlcv_backtest.py
git commit -m "feat(tools): outcome simulation for OHLCV backtest candidates

simulate_from_bar walks forward through real subsequent bars to find
whether the stop or the target is hit first, with the stop winning same-bar
ties. Unresolved candidates return None rather than a fabricated exit."
```

---

### Task 5: Full backtest run, fees, and report

**Files:**
- Modify: `tools/ohlcv_backtest.py` (append)
- Test: `tests/test_ohlcv_backtest.py` (append)

**Interfaces:**
- Consumes: `SimResult`, `simulate_from_bar`, `replay_features`, `find_candidates` from Tasks 3-4; `aggregate_1m_to_3m` from `market_data.py` (Task 1); `load_cached_candles` from `tools/historical_data.py` (Task 2) — used only in the `__main__` block.
- Produces: `BucketStats` dataclass (`n, win_rate, avg_r, total_pnl, unresolved`); `run_backtest(bars: list[Candle]) -> dict` returning `{"n_candidates": int, "aligned": BucketStats, "counter_trend": BucketStats}`; `print_report(result: dict) -> None`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_ohlcv_backtest.py` (add `run_backtest, BucketStats` to the existing `tools.ohlcv_backtest` import):

```python
def test_run_backtest_on_flat_history_finds_no_candidates():
    bars = _flat_bars(60)
    result = run_backtest(bars)
    assert result["n_candidates"] == 0
    assert result["aligned"].n == 0
    assert result["aligned"].win_rate is None
    assert result["counter_trend"].n == 0


def test_run_backtest_smoke_on_volatile_synthetic_history():
    """Full-pipeline smoke test: must complete and return well-formed stats
    for both buckets on data that actually clears the gates somewhere."""
    bars = _volatile_bars(300)
    result = run_backtest(bars)
    assert isinstance(result["n_candidates"], int)
    assert result["n_candidates"] >= 0
    for bucket_key in ("aligned", "counter_trend"):
        stats = result[bucket_key]
        assert isinstance(stats, BucketStats)
        assert stats.n >= 0
        assert stats.unresolved >= 0
        if stats.n > 0:
            assert stats.win_rate is not None
            assert 0.0 <= stats.win_rate <= 100.0


def test_bucket_stats_empty_bucket_has_none_win_rate():
    from tools.ohlcv_backtest import _bucket_stats
    stats = _bucket_stats([], [], unresolved=0)
    assert stats.n == 0
    assert stats.win_rate is None
    assert stats.total_pnl == 0.0


def test_sim_result_to_pnl_subtracts_fees():
    from tools.ohlcv_backtest import sim_result_to_pnl, SimResult
    win = SimResult(entry_idx=0, direction="long", entry_price=100.0,
                     exit_price=103.75, exit_idx=1, outcome="target", r_multiple=0.75)
    pnl = sim_result_to_pnl(win, stop_dist=5.0, risk_usd=50.0)
    gross = 0.75 * 50.0
    assert pnl < gross    # fees must reduce the gross reference-risk PnL
    assert pnl > 0        # this win is large enough to survive fees at this size
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -k "run_backtest or bucket_stats or sim_result_to_pnl" -v`
Expected: FAIL with `ImportError` (`run_backtest`, `BucketStats`, `_bucket_stats`, `sim_result_to_pnl` don't exist yet)

- [ ] **Step 3: Implement**

Append to `tools/ohlcv_backtest.py`:

```python
_CV = 0.01                  # BTC per contract (matches instrument.BIT_INSTRUMENT.contract_size)
_FEE_PCT = 0.0002            # taker fee (matches instrument.BIT_INSTRUMENT.fee_taker_pct)
_REFERENCE_RISK_USD = 50.0   # fixed per-trade risk for comparable R-to-$ conversion —
                             # this tool reports outcome distributions, not a compounding
                             # equity simulation (see design spec's "explicitly out of scope")


def _round_trip_fee(entry: float, exit_: float, contracts: int) -> float:
    return (entry + exit_) * contracts * _CV * _FEE_PCT


def _contracts_for_risk(stop_dist: float, risk_usd: float) -> int:
    if stop_dist <= 0:
        return 0
    return max(1, int(risk_usd / (stop_dist * _CV)))


def sim_result_to_pnl(result: SimResult, stop_dist: float, risk_usd: float = _REFERENCE_RISK_USD) -> float:
    """Fee-adjusted USD PnL for one simulated result, using a fixed reference
    risk per trade (see _REFERENCE_RISK_USD)."""
    contracts = _contracts_for_risk(stop_dist, risk_usd)
    gross = result.r_multiple * risk_usd
    fee = _round_trip_fee(result.entry_price, result.exit_price, contracts)
    return gross - fee


@dataclass
class BucketStats:
    n:          int
    win_rate:   float | None
    avg_r:      float
    total_pnl:  float
    unresolved: int


def _bucket_stats(results: list[SimResult], stop_dists: list[float], unresolved: int) -> BucketStats:
    if not results:
        return BucketStats(n=0, win_rate=None, avg_r=0.0, total_pnl=0.0, unresolved=unresolved)
    wins = sum(1 for r in results if r.r_multiple > 0)
    total_r = sum(r.r_multiple for r in results)
    pnls = [sim_result_to_pnl(r, sd) for r, sd in zip(results, stop_dists)]
    return BucketStats(
        n=len(results),
        win_rate=round(wins / len(results) * 100, 1),
        avg_r=round(total_r / len(results), 3),
        total_pnl=round(sum(pnls), 2),
        unresolved=unresolved,
    )


def run_backtest(bars: list[Candle]) -> dict:
    """Run the full entry-direction backtest over an already-3min-aggregated
    bar series. Returns {"n_candidates": int, "aligned": BucketStats, "counter_trend": BucketStats}."""
    features = replay_features(bars)
    candidates = find_candidates(features)

    aligned_results: list[SimResult] = []
    counter_results: list[SimResult] = []
    unresolved_aligned = 0
    unresolved_counter = 0

    for idx in candidates:
        f = features[idx]
        bar = bars[idx]
        stop_dist = f.atr_14 * 1.0        # stop_mult=1.0, matches TREND_REGIME
        target_dist = stop_dist * 0.75    # matches live tp1_atr_mult

        aligned_dir = "long" if bar.close > f.trend_ema else "short"
        counter_dir = "short" if aligned_dir == "long" else "long"

        r_aligned = simulate_from_bar(bars, idx, aligned_dir, bar.close, stop_dist, target_dist)
        r_counter = simulate_from_bar(bars, idx, counter_dir, bar.close, stop_dist, target_dist)

        if r_aligned is None:
            unresolved_aligned += 1
        else:
            aligned_results.append(r_aligned)

        if r_counter is None:
            unresolved_counter += 1
        else:
            counter_results.append(r_counter)

    aligned_stop_dists = [features[r.entry_idx].atr_14 * 1.0 for r in aligned_results]
    counter_stop_dists = [features[r.entry_idx].atr_14 * 1.0 for r in counter_results]

    return {
        "n_candidates": len(candidates),
        "aligned": _bucket_stats(aligned_results, aligned_stop_dists, unresolved_aligned),
        "counter_trend": _bucket_stats(counter_results, counter_stop_dists, unresolved_counter),
    }


def print_report(result: dict) -> None:
    print("\n" + "=" * 70)
    print("OHLCV ENTRY-DIRECTION BACKTEST — trend-aligned vs. counter-trend")
    print("=" * 70)
    print(f"Candidate bars (bandwidth/ATR/volume gates passed): {result['n_candidates']}")
    for label, key in (("Trend-aligned", "aligned"), ("Counter-trend", "counter_trend")):
        s = result[key]
        wr = f"{s.win_rate:.1f}%" if s.win_rate is not None else "n/a"
        print(f"\n{label}:")
        print(f"  n={s.n}  win_rate={wr}  avg_r={s.avg_r:+.3f}  "
              f"total_pnl=${s.total_pnl:+.2f}  unresolved={s.unresolved}")
    print()


if __name__ == "__main__":
    from market_data import aggregate_1m_to_3m
    from tools.historical_data import load_cached_candles, _default_cache_path

    symbol = sys.argv[1] if len(sys.argv) > 1 else "BIT-31JUL26-CDE"
    cache_path = _default_cache_path(symbol)
    candles_1m = load_cached_candles(cache_path)
    bars_3m = aggregate_1m_to_3m(candles_1m)
    print(f"Loaded {len(candles_1m)} 1-min candles -> {len(bars_3m)} 3-min bars")
    result = run_backtest(bars_3m)
    print_report(result)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_ohlcv_backtest.py -v`
Expected: all tests PASS (16 total: 6 + 6 + 4)

- [ ] **Step 5: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (same 2 pre-existing, unrelated failures noted in Task 1's Step 6).

- [ ] **Step 6: Commit**

```bash
git add tools/ohlcv_backtest.py tests/test_ohlcv_backtest.py
git commit -m "feat(tools): OHLCV backtest fee model, aggregation, and report

run_backtest ties feature replay, candidate detection, and outcome
simulation together, comparing trend-aligned vs counter-trend entries on
the same candidate bars with real round-trip fees applied. Uses a fixed
\$50 reference risk per trade for comparable R-to-\$ conversion — this
reports outcome distributions, not a compounding equity simulation (see
design spec). CLI entry point loads the cached historical data from Task 2
and prints the comparison."
```

---

## Final step (not a task — run after Task 5 is committed)

Fetch the real historical data and run the actual backtest:

```bash
python3 tools/historical_data.py BIT-31JUL26-CDE
python3 tools/ohlcv_backtest.py BIT-31JUL26-CDE
```

This produces the real answer to "does trend-aligned entry beat counter-trend, on ~26 days of actual price history" — report the printed output back to the user directly; do not round it up to a stronger conclusion than the numbers support, and state the candidate count so the sample-size context is visible alongside the result.

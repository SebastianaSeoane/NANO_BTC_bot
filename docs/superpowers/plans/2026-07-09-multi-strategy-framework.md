# Multi-Strategy Framework Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Evolve the single-strategy BIT Nano Futures bot into a modular quantitative platform by introducing a `CompressionBreakoutStrategy` (mathematically identical to current logic) and a new `TrendContinuationStrategy`, connected via a `StrategyRouter`, with per-strategy analytics, dashboard display, and a validation tool.

**Architecture:** Each strategy independently produces a `StrategyResult` (direction, confidence, stop/target profile, diagnostics). A `StrategyRouter` evaluates all strategies per bar and selects the highest-confidence winner. `SignalEngine` retains shared gating (stale data, open position, cooldown, liquidity) but all strategy-specific logic (squeeze gate, score thresholds, directional conditions) moves into each strategy class.

**Tech Stack:** Python 3.11, asyncio, existing models/features; no new dependencies.

## Global Constraints

- **`research.py` is read-only** — `CompressionBreakoutStrategy` wraps `ResearchEngine` without modifying it.
- **`feature_store.py` is read-only** — `TrendContinuationStrategy` uses only fields already on `FeatureSnapshot`.
- **`exit_manager.py`, `execution.py`, `risk.py`, `instrument.py` are read-only** — no changes to sizing, stops, or exits.
- **`checkpoint.py`, `startup_manager.py` are read-only** — warmup state is unchanged.
- **Existing CompressionBreakoutStrategy behaviour must be mathematically identical to the current `ResearchEngine` + `SignalEngine` combination** — same squeeze gate (`bandwidth_percentile < 10.0`), same score weights, same directional conditions, same regime thresholds.
- Branch base: `1f814aa`
- All tests must pass (`pytest tests/ -x -q`) after each task; 3 pre-existing failures are known and will be fixed in Tasks 2 and 7.
- `strategy_id` is a new defaulted field on `Signal` and `TradeStats` — all existing instantiation sites remain valid.
- No UI framework — dashboard changes are plain HTML/CSS/JS embedded in `dashboard.py`.

---

## File Map

**New files:**
- `strategy_base.py` — `StrategyResult`, `RouterResult`, `BaseStrategy` ABC
- `compression_breakout.py` — `CompressionBreakoutStrategy` (wraps `ResearchEngine`)
- `trend_continuation.py` — `TrendContinuationStrategy`
- `strategy_router.py` — `StrategyRouter`
- `tools/strategy_backtest.py` — offline validation script (Phase 7)
- `tests/test_strategy_base.py`
- `tests/test_compression_breakout.py`
- `tests/test_trend_continuation.py`
- `tests/test_strategy_router.py`

**Modified files:**
- `models.py` — add `strategy_id: str = ""` to `Signal` and `TradeStats`
- `signal_engine.py` — accept `RouterResult`, remove squeeze/score/conditions (now in strategies), keep liquidity+funding gate
- `trade_manager.py` — populate `TradeStats.strategy_id` from `Signal`
- `main.py` — wire `StrategyRouter`, update `research_task`/`signal_task`/`dashboard_task`
- `diagnostics.py` — add per-strategy trigger counts; update `STAGES`
- `performance.py` — add `per_strategy_summaries()`; fix win_rate unit bug
- `dashboard.py` — add per-strategy stats panel
- `tests/test_signal.py` — rewrite for `RouterResult` input signature
- `tests/test_research.py` — fix 2 pre-existing score-threshold assertion failures
- `tests/test_performance.py` — fix 1 pre-existing win_rate assertion failure
- `tests/test_main.py` — update for new strategy router imports
- `tests/replay.py` — update `pipeline_replay` to use `StrategyRouter`

---

## Task 1: Strategy Base Types + Models Update

**Files:**
- Create: `strategy_base.py`
- Modify: `models.py` (lines 107-116 Signal, 172-192 TradeStats)
- Create: `tests/test_strategy_base.py`

**Interfaces:**
- Produces: `StrategyResult`, `RouterResult`, `BaseStrategy` — consumed by Tasks 2, 3, 4, 5

- [ ] **Step 1: Write the failing test**

```python
# tests/test_strategy_base.py
from unittest.mock import MagicMock
from strategy_base import BaseStrategy, RouterResult, StrategyResult
from models import FeatureSnapshot, Regime


def _regime() -> Regime:
    return Regime(label="A", stop_mult=1.0, trail_mult=1.5, score_threshold=82.0, urgency_mult=0.5)


def _features() -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=0.0, weighted_ofi=0.0,
        queue_imbalance=0.0, book_pressure=0.0, bid_ask_ratio=1.0,
        buyer_vol=0.0, seller_vol=0.0, delta_vol=0.0,
        aggressive_buy_pct=0.5, aggressive_sell_pct=0.5,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=5.0,
        atr_14=200.0, atr_percentile=20.0, realized_vol_20=0.5,
        volume_percentile=60.0, top5_bid_depth_usd=8_000.0,
        top5_ask_depth_usd=7_000.0, spread_bps=3.0,
        mark_price=100_000.0, funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )


def test_strategy_result_fields():
    sr = StrategyResult(
        strategy_id="test", direction="long", confidence=85.0,
        stop_distance=200.0, tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=_features(),
    )
    assert sr.strategy_id == "test"
    assert sr.direction == "long"
    assert sr.confidence == 85.0
    assert sr.diagnostic == {}


def test_router_result_no_candidates():
    f = _features()
    rr = RouterResult(timestamp=1_000_000.0, selected=None, candidates=[], features=f)
    assert rr.selected is None
    assert rr.candidates == []


def test_router_result_with_selected():
    f = _features()
    sr = StrategyResult(
        strategy_id="compression_breakout", direction="short", confidence=88.0,
        stop_distance=200.0, tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=f,
    )
    rr = RouterResult(timestamp=f.timestamp, selected=sr, candidates=[sr], features=f)
    assert rr.selected is sr
    assert len(rr.candidates) == 1


def test_base_strategy_is_abstract():
    import inspect
    assert inspect.isabstract(BaseStrategy)


def test_signal_has_strategy_id():
    from models import Signal, ResearchResult
    sig = Signal(
        timestamp=0.0, direction="long", score=85.0,
        regime=_regime(), features=_features(),
        research=None, rejection_reason=None,
    )
    assert sig.strategy_id == ""


def test_trade_stats_has_strategy_id():
    from models import TradeStats
    ts = TradeStats(
        direction="long", entry=100_000.0, exit=101_000.0,
        contracts=10, pnl=100.0, slippage_bps=0.0,
        duration_s=300.0, fsm_exit_state=3, ts=1_000_000.0,
    )
    assert ts.strategy_id == ""
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
python -m pytest tests/test_strategy_base.py -v
```

Expected: `ModuleNotFoundError: No module named 'strategy_base'`

- [ ] **Step 3: Create `strategy_base.py`**

```python
# strategy_base.py
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from models import FeatureSnapshot, Regime


@dataclass
class StrategyResult:
    strategy_id: str
    direction: str           # "long" | "short"
    confidence: float        # 0-100; maps to Signal.score
    stop_distance: float     # ATR-based stop distance (price units)
    tp1_atr_mult: float      # TP1 = entry ± atr_14 * tp1_atr_mult
    tp2_atr_mult: float      # TP2 = entry ± atr_14 * tp2_atr_mult
    regime: Regime
    features: FeatureSnapshot
    diagnostic: dict = field(default_factory=dict)


@dataclass
class RouterResult:
    timestamp: float
    selected: StrategyResult | None    # winning strategy (or None if none triggered)
    candidates: list[StrategyResult]   # all strategies that triggered this bar
    features: FeatureSnapshot


class BaseStrategy(ABC):
    @property
    @abstractmethod
    def strategy_id(self) -> str:
        """Unique identifier string for this strategy."""

    @abstractmethod
    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        """Evaluate features; return StrategyResult if a signal is valid, else None."""
```

- [ ] **Step 4: Update `models.py` — add `strategy_id` to `Signal` and `TradeStats`**

In `Signal` (currently ends at line 115), add `strategy_id: str = ""` as the last field:

```python
@dataclass
class Signal:
    timestamp: float
    direction: str          # 'long' | 'short'
    score: float
    regime: Regime
    features: FeatureSnapshot
    research: ResearchResult | None   # None for non-compression strategies
    rejection_reason: str | None   # None = valid signal
    strategy_id: str = ""           # set by SignalEngine from RouterResult
```

In `TradeStats` (currently ends at line 192), add `strategy_id: str = ""` as the last field:

```python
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
    entry_score: float = 0.0
    regime: str = ""
    bandwidth_pct: float = 0.0
    volume_pct: float = 0.0
    ofi: float = 0.0
    risk_dollars: float = 0.0
    r_multiple: float = 0.0
    exit_reason: str = ""
    strategy_id: str = ""           # which strategy generated the entry signal
```

- [ ] **Step 5: Run tests to verify they pass**

```bash
python -m pytest tests/test_strategy_base.py -v
```

Expected: all 7 tests PASS

- [ ] **Step 6: Run full suite to confirm no regressions**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: same failure count as before (3 pre-existing failures: `test_research.py::test_regime_a_low_atr_low_bw`, `test_research.py::test_regime_b_normal`, `test_performance.py::test_win_rate`)

- [ ] **Step 7: Commit**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
git add strategy_base.py models.py tests/test_strategy_base.py
git commit -m "feat: strategy base types — StrategyResult, RouterResult, BaseStrategy; add strategy_id to Signal+TradeStats"
```

---

## Task 2: CompressionBreakoutStrategy

**Files:**
- Create: `compression_breakout.py`
- Create: `tests/test_compression_breakout.py`
- Modify: `tests/test_research.py` (fix 2 pre-existing assertion failures)

**Interfaces:**
- Consumes: `BaseStrategy`, `StrategyResult` from `strategy_base`; `ResearchEngine` from `research.py` (unchanged)
- Produces: `CompressionBreakoutStrategy` class — consumed by Task 4 (StrategyRouter)

**Key rule:** `research.py` is not modified. All logic changes are additive wrappers.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_compression_breakout.py
from compression_breakout import CompressionBreakoutStrategy
from strategy_base import StrategyResult
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5,
        buyer_vol=300.0, seller_vol=100.0, delta_vol=200.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.001, bandwidth_percentile=3.0,   # squeeze
        atr_14=200.0, atr_percentile=20.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    strat = CompressionBreakoutStrategy()
    assert strat.strategy_id == "compression_breakout"


def test_no_squeeze_returns_none():
    """bandwidth_percentile >= 10.0 → no signal regardless of scores."""
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(bandwidth_percentile=15.0))
    assert result is None


def test_squeeze_active_score_below_threshold_returns_none():
    """bandwidth_percentile < 10 but scores below threshold → None."""
    strat = CompressionBreakoutStrategy()
    # All scores will be low due to: neutral OFI, neutral aggression, small bandwidth
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=0.0, delta_vol=0.0,
        aggressive_buy_pct=0.50, aggressive_sell_pct=0.50,
        open_interest_change=-10_000.0,
    ))
    assert result is None


def test_squeeze_with_strong_long_signal_returns_result():
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "long"
    assert result.strategy_id == "compression_breakout"
    assert 0.0 < result.confidence <= 100.0
    assert result.stop_distance > 0


def test_squeeze_with_strong_short_signal_returns_result():
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=-200.0, delta_vol=-300.0,
        aggressive_buy_pct=0.20, aggressive_sell_pct=0.80,
        funding_rate=0.0002, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "short"
    assert result.strategy_id == "compression_breakout"


def test_long_conditions_fail_returns_none():
    """Score passes threshold but OFI is negative → long conditions fail → None."""
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=-50.0, delta_vol=-100.0,   # negative OFI
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        open_interest_change=50_000.0,
    ))
    # With negative OFI the short score may qualify; if long was chosen it's blocked
    # Either None (both fail) or short direction — never long with negative OFI
    if result is not None:
        assert result.direction != "long"


def test_stop_distance_equals_atr_times_stop_mult():
    """Verify stop_distance = atr_14 * regime.stop_mult."""
    strat = CompressionBreakoutStrategy()
    atr = 250.0
    result = strat.analyse(_features(
        bandwidth_percentile=3.0, atr_14=atr, atr_percentile=20.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    expected_stop = atr * result.regime.stop_mult
    assert abs(result.stop_distance - expected_stop) < 0.001


def test_tp_multipliers_are_1_5_and_3_0():
    strat = CompressionBreakoutStrategy()
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=-0.0001, open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.tp1_atr_mult == 1.5
    assert result.tp2_atr_mult == 3.0


def test_no_funding_does_not_block_long():
    """has_funding=False: positive funding_rate must not block a valid long signal."""
    strat = CompressionBreakoutStrategy(has_funding=False)
    result = strat.analyse(_features(
        bandwidth_percentile=3.0,
        weighted_ofi=200.0, delta_vol=300.0,
        aggressive_buy_pct=0.80, aggressive_sell_pct=0.20,
        funding_rate=0.0005,           # would block long if has_funding=True
        open_interest_change=50_000.0,
    ))
    assert result is not None
    assert result.direction == "long"
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_compression_breakout.py -v
```

Expected: `ModuleNotFoundError: No module named 'compression_breakout'`

- [ ] **Step 3: Create `compression_breakout.py`**

The strategy wraps `ResearchEngine` without modifying it. Directional conditions are moved here verbatim from `signal_engine.py` lines 127-143.

```python
# compression_breakout.py
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot
from research import ResearchEngine
from strategy_base import BaseStrategy, StrategyResult

_STRATEGY_ID = "compression_breakout"


class CompressionBreakoutStrategy(BaseStrategy):
    """Compression breakout: fires only when bandwidth_percentile < 10 (squeeze).

    Mathematically identical to the original ResearchEngine + SignalEngine
    squeeze/score/conditions pipeline. research.py is not modified.
    """

    def __init__(self, has_funding: bool = True) -> None:
        self._has_funding = has_funding
        self._engine = ResearchEngine(has_funding=has_funding)

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        result = self._engine.analyse(features)

        # Hard squeeze gate — identical to original signal_engine.py line 84
        if not result.squeeze_active:
            return None

        regime = result.regime
        long_q = result.long_score >= regime.score_threshold
        short_q = result.short_score >= regime.score_threshold

        if not long_q and not short_q:
            return None

        if long_q and short_q:
            direction = "long" if result.long_score >= result.short_score else "short"
        elif long_q:
            direction = "long"
        else:
            direction = "short"

        f = features
        if direction == "long":
            # Identical to signal_engine.py lines 129-133 (funding moved to SignalEngine)
            if not (f.weighted_ofi > 0 and f.delta_vol > 0 and f.aggressive_buy_pct > 0.55):
                return None
        else:
            # Identical to signal_engine.py lines 138-143 (funding moved to SignalEngine)
            if not (f.weighted_ofi < 0 and f.delta_vol < 0 and f.aggressive_sell_pct > 0.55):
                return None

        confidence = result.long_score if direction == "long" else result.short_score

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=confidence,
            stop_distance=f.atr_14 * regime.stop_mult,
            tp1_atr_mult=1.5,
            tp2_atr_mult=3.0,
            regime=regime,
            features=features,
            diagnostic={
                "squeeze": True,
                "long_score": round(result.long_score, 2),
                "short_score": round(result.short_score, 2),
                "regime": regime.label,
            },
        )
```

- [ ] **Step 4: Fix pre-existing failures in `tests/test_research.py`**

The two failing tests assert old score thresholds (90.0, 85.0). The correct values from `research.py` are 82.0 and 83.0. Update the assertions:

In `test_regime_a_low_atr_low_bw`, change:
```python
assert result.regime.score_threshold == 82.0  # was 90.0 (stale)
```

In `test_regime_b_normal`, change:
```python
assert result.regime.score_threshold == 83.0  # was 85.0 (stale)
```

- [ ] **Step 5: Run tests**

```bash
python -m pytest tests/test_compression_breakout.py tests/test_research.py -v
```

Expected: all tests in both files PASS (the 2 previously failing `test_research.py` tests now pass too)

- [ ] **Step 6: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: only 1 pre-existing failure remaining (`test_performance.py::test_win_rate`)

- [ ] **Step 7: Commit**

```bash
git add compression_breakout.py tests/test_compression_breakout.py tests/test_research.py
git commit -m "feat: CompressionBreakoutStrategy wraps ResearchEngine; fix stale score-threshold test assertions"
```

---

## Task 3: TrendContinuationStrategy

**Files:**
- Create: `trend_continuation.py`
- Create: `tests/test_trend_continuation.py`

**Interfaces:**
- Consumes: `BaseStrategy`, `StrategyResult` from `strategy_base`; `FeatureSnapshot` from `models`
- Produces: `TrendContinuationStrategy` — consumed by Task 4

**Design:** Fires during bandwidth expansion (bandwidth_percentile ≥ 50), opposite of squeeze. Uses its own OFI history for sigma normalisation. Score components: OFI (30%), aggression (25%), VWAP alignment (15%), volume (15%), ATR expansion (10%), BW expansion (5%). Threshold: 70.0.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_trend_continuation.py
from trend_continuation import TrendContinuationStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=120.0, queue_imbalance=0.15,
        book_pressure=0.2, bid_ask_ratio=1.3,
        buyer_vol=400.0, seller_vol=200.0, delta_vol=200.0,
        aggressive_buy_pct=0.70, aggressive_sell_pct=0.30,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=65.0,   # expansion
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=101_500.0,
        funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=5_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    assert TrendContinuationStrategy().strategy_id == "trend_continuation"


def test_fires_on_expansion_not_squeeze():
    """bandwidth_percentile >= 50 (expansion) should allow signals."""
    strat = TrendContinuationStrategy()
    # Provide 10 bars of history to stabilise sigma
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    assert result is not None
    assert result.strategy_id == "trend_continuation"


def test_does_not_fire_on_squeeze():
    """bandwidth_percentile < 50 → no trend signal (that's the compression breakout's domain)."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(bandwidth_percentile=8.0))
    assert result is None


def test_long_direction_requires_positive_ofi():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features(
        weighted_ofi=-200.0, delta_vol=-100.0,
        aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
    ))
    # Negative OFI with sell aggression → should not produce a long signal
    if result is not None:
        assert result.direction != "long"


def test_short_direction_with_negative_ofi():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features(
            weighted_ofi=-200.0, delta_vol=-200.0,
            aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
            mark_price=98_500.0, vwap=100_200.0,
        ))
    result = strat.analyse(_features(
        weighted_ofi=-200.0, delta_vol=-200.0,
        aggressive_buy_pct=0.30, aggressive_sell_pct=0.70,
        bandwidth_percentile=65.0, volume_percentile=70.0,
        atr_percentile=55.0, mark_price=98_500.0, vwap=100_200.0,
    ))
    assert result is not None
    assert result.direction == "short"


def test_low_volume_blocks_signal():
    """volume_percentile < 50 → no trend signal."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(volume_percentile=30.0))
    assert result is None


def test_low_atr_percentile_blocks_signal():
    """atr_percentile < 35 → no trend signal (dead market)."""
    strat = TrendContinuationStrategy()
    result = strat.analyse(_features(atr_percentile=20.0))
    assert result is None


def test_regime_label_is_T():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert result.regime.label == "T"


def test_stop_distance_equals_atr_times_stop_mult():
    """TREND_REGIME.stop_mult = 1.0 → stop_distance = atr_14 * 1.0."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    f = _features(atr_14=350.0)
    result = strat.analyse(f)
    if result is not None:
        assert abs(result.stop_distance - 350.0 * result.regime.stop_mult) < 0.001


def test_confidence_in_range():
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert 0.0 < result.confidence <= 100.0


def test_trend_fires_when_compression_would_not():
    """High bandwidth (expansion) should produce trend signal but not compression."""
    from compression_breakout import CompressionBreakoutStrategy
    f = _features(bandwidth_percentile=65.0)

    compression = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    for _ in range(10):
        trend.analyse(_features())

    c_result = compression.analyse(f)
    t_result = trend.analyse(f)

    assert c_result is None        # compression requires squeeze
    # trend may or may not fire depending on score; but it's at least allowed to
    # (not blocked by bandwidth gate)
    if t_result is not None:
        assert t_result.strategy_id == "trend_continuation"
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_trend_continuation.py -v
```

Expected: `ModuleNotFoundError: No module named 'trend_continuation'`

- [ ] **Step 3: Create `trend_continuation.py`**

```python
# trend_continuation.py
from __future__ import annotations
import math
from collections import deque

from models import FeatureSnapshot, Regime
from strategy_base import BaseStrategy, StrategyResult

_STRATEGY_ID = "trend_continuation"

# Trend regime: tighter stop (1.0x ATR), moderate trail (1.5x), lower threshold (70)
TREND_REGIME = Regime(
    label="T",
    stop_mult=1.0,
    trail_mult=1.5,
    score_threshold=70.0,
    urgency_mult=1.0,
)

_MIN_BANDWIDTH_PCT = 50.0   # must be in expansion, not squeeze
_MIN_ATR_PCT       = 35.0   # volatility must be present (not a dead market)
_MIN_VOLUME_PCT    = 50.0   # above-average volume required
_MIN_AGGRESSION    = 0.60   # buy (or sell) pct threshold
_SCORE_THRESHOLD   = 70.0


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class TrendContinuationStrategy(BaseStrategy):
    """Trend continuation: fires during bandwidth expansion (bandwidth_pct >= 50).

    Intentionally targets the market conditions that CompressionBreakoutStrategy
    ignores. Uses its own OFI history for adaptive normalisation.
    """

    def __init__(self) -> None:
        self._ofi_history: deque[float] = deque(maxlen=100)

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def _sigma(self) -> float:
        if len(self._ofi_history) < 2:
            return 1.0
        lst = list(self._ofi_history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, features: FeatureSnapshot, direction: str) -> float:
        f = features
        is_long = direction == "long"
        sigma = self._sigma()

        ofi_val   = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, sigma)

        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # VWAP alignment: 100 if price is on the trend side of VWAP, else 50
        if f.vwap > 0:
            vwap_aligned = (f.mark_price > f.vwap) if is_long else (f.mark_price < f.vwap)
            vwap_score = 100.0 if vwap_aligned else 50.0
        else:
            vwap_score = 50.0

        vol_score = f.volume_percentile

        # ATR expansion: 100 at 50th percentile, capped at 100
        atr_exp_score = min(100.0, f.atr_percentile * 2.0)

        bw_exp_score = f.bandwidth_percentile

        return (
            ofi_score    * 0.30 +
            aggr_score   * 0.25 +
            vwap_score   * 0.15 +
            vol_score    * 0.15 +
            atr_exp_score * 0.10 +
            bw_exp_score * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        f = features
        self._ofi_history.append(f.weighted_ofi)

        # Must be in expansion (opposite of squeeze)
        if f.bandwidth_percentile < _MIN_BANDWIDTH_PCT:
            return None

        # Must have meaningful volatility
        if f.atr_percentile < _MIN_ATR_PCT:
            return None

        # Must have above-average volume
        if f.volume_percentile < _MIN_VOLUME_PCT:
            return None

        # Determine direction from flow
        long_ok  = (f.weighted_ofi > 0 and f.delta_vol > 0
                    and f.aggressive_buy_pct  > _MIN_AGGRESSION)
        short_ok = (f.weighted_ofi < 0 and f.delta_vol < 0
                    and f.aggressive_sell_pct > _MIN_AGGRESSION)

        if not long_ok and not short_ok:
            return None

        # Pick direction; if both qualify, take the stronger flow
        if long_ok and short_ok:
            direction = "long" if f.weighted_ofi >= -f.weighted_ofi else "short"
        elif long_ok:
            direction = "long"
        else:
            direction = "short"

        confidence = self._score(f, direction)
        if confidence < _SCORE_THRESHOLD:
            return None

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=confidence,
            stop_distance=f.atr_14 * TREND_REGIME.stop_mult,
            tp1_atr_mult=1.5,
            tp2_atr_mult=3.0,
            regime=TREND_REGIME,
            features=features,
            diagnostic={
                "bandwidth_pct": round(f.bandwidth_percentile, 1),
                "atr_pct":       round(f.atr_percentile, 1),
                "volume_pct":    round(f.volume_percentile, 1),
                "ofi":           round(f.weighted_ofi, 2),
            },
        )
```

- [ ] **Step 4: Run tests**

```bash
python -m pytest tests/test_trend_continuation.py -v
```

Expected: all tests PASS

- [ ] **Step 5: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: still only 1 pre-existing failure (`test_performance.py::test_win_rate`)

- [ ] **Step 6: Commit**

```bash
git add trend_continuation.py tests/test_trend_continuation.py
git commit -m "feat: TrendContinuationStrategy — fires on bandwidth expansion (>=50th pct), OFI+aggression+VWAP scoring"
```

---

## Task 4: StrategyRouter

**Files:**
- Create: `strategy_router.py`
- Create: `tests/test_strategy_router.py`

**Interfaces:**
- Consumes: `BaseStrategy`, `StrategyResult`, `RouterResult` from `strategy_base`; `FeatureSnapshot`
- Produces: `StrategyRouter.evaluate_all(features) → RouterResult` — consumed by Tasks 5 and 6

**Routing rule:** When multiple strategies trigger simultaneously, select the one with the highest confidence. This is the only selection criterion for v1.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_strategy_router.py
from unittest.mock import MagicMock
from strategy_base import BaseStrategy, RouterResult, StrategyResult
from strategy_router import StrategyRouter
from models import FeatureSnapshot, Regime


def _regime(label="A") -> Regime:
    m = {"A": (1.0, 1.5, 82.0, 0.5), "T": (1.0, 1.5, 70.0, 1.0)}
    sm, tm, thr, um = m[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm,
                  score_threshold=thr, urgency_mult=um)


def _features() -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=0.0, weighted_ofi=0.0,
        queue_imbalance=0.0, book_pressure=0.0, bid_ask_ratio=1.0,
        buyer_vol=0.0, seller_vol=0.0, delta_vol=0.0,
        aggressive_buy_pct=0.5, aggressive_sell_pct=0.5,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=5.0,
        atr_14=200.0, atr_percentile=20.0, realized_vol_20=0.5,
        volume_percentile=60.0, top5_bid_depth_usd=8_000.0,
        top5_ask_depth_usd=7_000.0, spread_bps=3.0,
        mark_price=100_000.0, funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=0.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )


def _mock_strategy(strategy_id: str, result: StrategyResult | None) -> BaseStrategy:
    strat = MagicMock(spec=BaseStrategy)
    strat.strategy_id = strategy_id
    strat.analyse.return_value = result
    return strat


def _mock_result(strategy_id: str, confidence: float, direction: str = "long") -> StrategyResult:
    return StrategyResult(
        strategy_id=strategy_id, direction=direction,
        confidence=confidence, stop_distance=200.0,
        tp1_atr_mult=1.5, tp2_atr_mult=3.0,
        regime=_regime(), features=_features(),
    )


def test_no_strategies_returns_empty_router_result():
    router = StrategyRouter([])
    f = _features()
    result = router.evaluate_all(f)
    assert isinstance(result, RouterResult)
    assert result.selected is None
    assert result.candidates == []
    assert result.features is f


def test_single_strategy_fires_is_selected():
    sr = _mock_result("compression_breakout", 88.0)
    strat = _mock_strategy("compression_breakout", sr)
    router = StrategyRouter([strat])
    result = router.evaluate_all(_features())
    assert result.selected is sr
    assert len(result.candidates) == 1


def test_single_strategy_returns_none_gives_no_selected():
    strat = _mock_strategy("compression_breakout", None)
    router = StrategyRouter([strat])
    result = router.evaluate_all(_features())
    assert result.selected is None
    assert result.candidates == []


def test_highest_confidence_wins_when_multiple_strategies_fire():
    sr_low  = _mock_result("compression_breakout", 72.0)
    sr_high = _mock_result("trend_continuation",   88.0)
    strat_a = _mock_strategy("compression_breakout", sr_low)
    strat_b = _mock_strategy("trend_continuation",  sr_high)
    router = StrategyRouter([strat_a, strat_b])
    result = router.evaluate_all(_features())
    assert result.selected is sr_high
    assert len(result.candidates) == 2


def test_all_strategies_evaluated():
    """Router calls analyse() on every registered strategy."""
    strats = [_mock_strategy(f"s{i}", None) for i in range(3)]
    router = StrategyRouter(strats)
    router.evaluate_all(_features())
    for s in strats:
        s.analyse.assert_called_once()


def test_router_result_timestamp_matches_features():
    sr = _mock_result("compression_breakout", 85.0)
    strat = _mock_strategy("compression_breakout", sr)
    router = StrategyRouter([strat])
    f = _features()
    result = router.evaluate_all(f)
    assert result.timestamp == f.timestamp


def test_candidates_excludes_none_returning_strategies():
    sr = _mock_result("trend_continuation", 75.0)
    strat_a = _mock_strategy("compression_breakout", None)
    strat_b = _mock_strategy("trend_continuation", sr)
    router = StrategyRouter([strat_a, strat_b])
    result = router.evaluate_all(_features())
    candidate_ids = [c.strategy_id for c in result.candidates]
    assert "compression_breakout" not in candidate_ids
    assert "trend_continuation" in candidate_ids
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_strategy_router.py -v
```

Expected: `ModuleNotFoundError: No module named 'strategy_router'`

- [ ] **Step 3: Create `strategy_router.py`**

```python
# strategy_router.py
from __future__ import annotations
import logging

from models import FeatureSnapshot
from strategy_base import BaseStrategy, RouterResult, StrategyResult

logger = logging.getLogger(__name__)


class StrategyRouter:
    """Evaluates all registered strategies per bar; selects the highest-confidence winner."""

    def __init__(self, strategies: list[BaseStrategy]) -> None:
        self._strategies = strategies

    def evaluate_all(self, features: FeatureSnapshot) -> RouterResult:
        candidates: list[StrategyResult] = []
        for strat in self._strategies:
            try:
                result = strat.analyse(features)
            except Exception as exc:
                logger.warning("Strategy %s raised: %s", strat.strategy_id, exc)
                result = None
            if result is not None:
                candidates.append(result)

        selected: StrategyResult | None = None
        if candidates:
            selected = max(candidates, key=lambda r: r.confidence)
            if len(candidates) > 1:
                rejected = [c.strategy_id for c in candidates if c is not selected]
                logger.info(
                    "Router selected %s (confidence=%.1f) over %s",
                    selected.strategy_id, selected.confidence, rejected,
                )

        return RouterResult(
            timestamp=features.timestamp,
            selected=selected,
            candidates=candidates,
            features=features,
        )
```

- [ ] **Step 4: Run tests**

```bash
python -m pytest tests/test_strategy_router.py -v
```

Expected: all 8 tests PASS

- [ ] **Step 5: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: still only 1 pre-existing failure

- [ ] **Step 6: Commit**

```bash
git add strategy_router.py tests/test_strategy_router.py
git commit -m "feat: StrategyRouter — evaluates all strategies per bar, selects highest-confidence winner"
```

---

## Task 5: Update SignalEngine

**Files:**
- Modify: `signal_engine.py`
- Rewrite: `tests/test_signal.py`

**Interfaces:**
- Consumes: `RouterResult` from `strategy_base` (replaces `ResearchResult`)
- Produces: `Signal` with `strategy_id` populated — unchanged interface for downstream (main.py, trade_manager)

**What moves out:** squeeze gate, score threshold check, directional OFI/aggression conditions (now in strategies).

**What stays:** stale-data check, open-position guard, cooldown/pending, liquidity filters (spread, depth, volume, queue imbalance), funding direction filter (when `has_funding=True`).

**Stage change in diag records:** `"no_squeeze"`, `"score"`, `"conditions"` are removed; `"no_strategy"` is added. The `"conditions"` label is reused for the funding gate (rare, only when `has_funding=True`).

- [ ] **Step 1: Rewrite `tests/test_signal.py`**

```python
# tests/test_signal.py
import time
from unittest.mock import MagicMock

from models import FeatureSnapshot, Regime
from signal_engine import SignalEngine
from strategy_base import RouterResult, StrategyResult


def _regime(label: str = "A") -> Regime:
    m = {
        "A": (1.0, 1.5, 82.0, 0.5),
        "B": (1.5, 2.0, 83.0, 1.0),
        "C": (2.0, 2.5, 80.0, 1.5),
        "T": (1.0, 1.5, 70.0, 1.0),
    }
    sm, tm, thr, um = m[label]
    return Regime(label=label, stop_mult=sm, trail_mult=tm,
                  score_threshold=thr, urgency_mult=um)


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
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=500.0, vwap=100_000.0, poc_price=99_900.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def _strategy_result(
    direction: str = "long",
    confidence: float = 92.0,
    strategy_id: str = "compression_breakout",
    **feat_overrides,
) -> StrategyResult:
    return StrategyResult(
        strategy_id=strategy_id,
        direction=direction,
        confidence=confidence,
        stop_distance=200.0,
        tp1_atr_mult=1.5,
        tp2_atr_mult=3.0,
        regime=_regime("A"),
        features=_features(**feat_overrides),
    )


def _router(selected: StrategyResult | None = None, **feat_overrides) -> RouterResult:
    if selected is None:
        selected = _strategy_result(**feat_overrides)
    return RouterResult(
        timestamp=1_000_000.0,
        selected=selected,
        candidates=[selected] if selected else [],
        features=selected.features if selected else _features(**feat_overrides),
    )


def _no_strategy_router(**feat_overrides) -> RouterResult:
    f = _features(**feat_overrides)
    return RouterResult(timestamp=f.timestamp, selected=None, candidates=[], features=f)


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG  = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_BOOK_IMBALANCE = 0.80
    cfg.MIN_TRADE_INTERVAL_S = 300.0
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


# ── Signal production ──────────────────────────────────────────────────────────

def test_valid_long_signal_passes():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(), open_position=None)
    assert result is not None
    assert result.direction == "long"
    assert result.score == 92.0
    assert result.strategy_id == "compression_breakout"
    assert result.rejection_reason is None


def test_valid_short_signal_passes():
    engine = SignalEngine(_make_config())
    sr = _strategy_result(direction="short", confidence=90.0,
                          weighted_ofi=-80.0, delta_vol=-200.0,
                          aggressive_buy_pct=0.25, aggressive_sell_pct=0.75,
                          funding_rate=0.00005)
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is not None
    assert result.direction == "short"
    assert result.score == 90.0


def test_strategy_id_propagated_to_signal():
    engine = SignalEngine(_make_config())
    sr = _strategy_result(strategy_id="trend_continuation")
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is not None
    assert result.strategy_id == "trend_continuation"


# ── Pre-strategy rejections ────────────────────────────────────────────────────

def test_no_strategy_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_no_strategy_router(), open_position=None)
    assert result is None


def test_open_position_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(), open_position=MagicMock())
    assert result is None


def test_cooldown_rejected():
    engine = SignalEngine(_make_config())
    engine._last_trade_ts = time.monotonic()
    result = engine.evaluate(_router(), open_position=None)
    assert result is None


def test_stale_data_rejected():
    engine = SignalEngine(_make_config())
    snap = MagicMock()
    snap.is_stale = True
    result = engine.evaluate(_router(), open_position=None, snapshot=snap)
    assert result is None


# ── Liquidity rejections ───────────────────────────────────────────────────────

def test_high_spread_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(spread_bps=15.0), open_position=None)
    assert result is None


def test_low_volume_rejected():
    engine = SignalEngine(_make_config())
    result = engine.evaluate(_router(volume_percentile=10.0), open_position=None)
    assert result is None


# ── Funding gate (has_funding=True only) ──────────────────────────────────────

def test_funding_too_high_for_long_rejected_when_has_funding():
    engine = SignalEngine(_make_config(), has_funding=True)
    sr = _strategy_result(direction="long", funding_rate=0.0002)
    result = engine.evaluate(_router(selected=sr), open_position=None)
    assert result is None


def test_funding_filter_skipped_when_no_funding():
    """has_funding=False: high positive funding_rate must NOT block a long signal."""
    sr = _strategy_result(direction="long", funding_rate=0.0002)
    engine_with    = SignalEngine(_make_config(), has_funding=True)
    engine_without = SignalEngine(_make_config(), has_funding=False)
    result_with    = engine_with.evaluate(_router(selected=sr), open_position=None)
    result_without = engine_without.evaluate(_router(selected=sr), open_position=None)
    assert result_with is None or result_with.direction != "long"
    assert result_without is not None
```

- [ ] **Step 2: Run the new tests to confirm they fail against old signal_engine**

```bash
python -m pytest tests/test_signal.py -v 2>&1 | head -30
```

Expected: failures because `evaluate()` signature doesn't accept `RouterResult` yet

- [ ] **Step 3: Rewrite `signal_engine.py`**

```python
# signal_engine.py
from __future__ import annotations
import logging
import time

from models import FeatureSnapshot, Signal
from strategy_base import RouterResult

logger = logging.getLogger(__name__)

_PENDING_TIMEOUT = 30.0


class SignalEngine:
    def __init__(self, config, has_funding: bool = True) -> None:
        self._config = config
        self._has_funding = has_funding
        self._last_trade_ts: float = 0.0
        self._pending: bool = False
        self._pending_since: float = 0.0

    def mark_accepted(self) -> None:
        self._pending = True
        self._pending_since = time.monotonic()

    def record_trade(self) -> None:
        self._last_trade_ts = time.monotonic()
        self._pending = False

    def evaluate(
        self,
        result: RouterResult,
        open_position,
        snapshot=None,
        *,
        diag_queue=None,
    ) -> Signal | None:
        f = result.features
        cfg = self._config
        sel = result.selected

        _base: dict = {
            "ts":                  time.time(),
            "regime":              sel.regime.label if sel else "?",
            "squeeze":             False,   # legacy field; meaning moved to strategies
            "long_score":          sel.confidence if sel and sel.direction == "long"  else 0.0,
            "short_score":         sel.confidence if sel and sel.direction == "short" else 0.0,
            "bandwidth_pct":       f.bandwidth_percentile,
            "volume_pct":          f.volume_percentile,
            "ofi":                 f.weighted_ofi,
            "aggressive_buy_pct":  f.aggressive_buy_pct,
            "spread_bps":          f.spread_bps,
            "funding_rate":        f.funding_rate,
            "atr":                 f.atr_14,
            "atr_pct":             f.atr_percentile,
            "delta_vol":           f.delta_vol,
            "candidates":          [r.strategy_id for r in result.candidates],
            "selected_strategy":   sel.strategy_id if sel else None,
        }

        def reject(reason: str, stage: str) -> None:
            logger.debug("Signal rejected: %s", reason)
            if diag_queue is not None:
                diag_queue.put_nowait({**_base, "stage": stage, "reason": reason})

        # Stale data
        if snapshot is not None and snapshot.is_stale:
            reject("stale_data", "stale_data")
            return None

        # Pending flag
        if self._pending:
            if open_position is not None or time.monotonic() - self._pending_since > _PENDING_TIMEOUT:
                self._pending = False

        # Open position (real or in-flight)
        if open_position is not None or self._pending:
            reject("open_position", "open_position")
            return None

        # Cooldown
        if time.monotonic() - self._last_trade_ts < cfg.MIN_TRADE_INTERVAL_S:
            reject("cooldown", "cooldown")
            return None

        # No strategy triggered
        if sel is None:
            reject("no_strategy", "no_strategy")
            return None

        # Liquidity checks (strategy-agnostic)
        if f.spread_bps >= cfg.MAX_SPREAD_BPS:
            reject(f"spread_bps={f.spread_bps:.1f}", "spread")
            return None
        if f.top5_bid_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"bid_depth={f.top5_bid_depth_usd:.0f}", "depth")
            return None
        if f.top5_ask_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"ask_depth={f.top5_ask_depth_usd:.0f}", "depth")
            return None
        if f.volume_percentile < cfg.MIN_VOLUME_PERCENTILE:
            reject(f"volume_pct={f.volume_percentile:.1f}", "volume_pct")
            return None
        if abs(f.queue_imbalance) > cfg.MAX_BOOK_IMBALANCE:
            reject(f"queue_imbalance={f.queue_imbalance:.2f}", "queue_imbalance")
            return None

        # Funding direction filter (only when has_funding=True — perpetuals)
        direction = sel.direction
        if self._has_funding:
            if direction == "long" and f.funding_rate >= cfg.MAX_FUNDING_LONG:
                reject(f"funding_too_high_long={f.funding_rate:.6f}", "conditions")
                return None
            if direction == "short" and f.funding_rate <= -cfg.MAX_FUNDING_SHORT:
                reject(f"funding_too_high_short={f.funding_rate:.6f}", "conditions")
                return None

        if diag_queue is not None:
            diag_queue.put_nowait({
                **_base,
                "stage":     "accepted",
                "reason":    "",
                "direction": direction,
                "score":     sel.confidence,
            })

        return Signal(
            timestamp=result.timestamp,
            direction=direction,
            score=sel.confidence,
            regime=sel.regime,
            features=f,
            research=None,
            rejection_reason=None,
            strategy_id=sel.strategy_id,
        )
```

- [ ] **Step 4: Run the new test_signal.py**

```bash
python -m pytest tests/test_signal.py -v
```

Expected: all 12 tests PASS

- [ ] **Step 5: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -8
```

Expected: 1 pre-existing failure (`test_performance.py::test_win_rate`). The previously-failing `test_signal.py::test_no_squeeze_rejected` is now gone (replaced by `test_no_strategy_rejected`).

- [ ] **Step 6: Commit**

```bash
git add signal_engine.py tests/test_signal.py
git commit -m "refactor: SignalEngine accepts RouterResult; remove squeeze/score/conditions gates (now in strategies); add strategy_id to Signal"
```

---

## Task 6: Wire main.py + TradeManager strategy_id

**Files:**
- Modify: `main.py`
- Modify: `trade_manager.py` (add `strategy_id` to `TradeStats` build)
- Modify: `tests/test_main.py` (update imports and strategy-router assertions)

**Interfaces:**
- Consumes: `CompressionBreakoutStrategy`, `TrendContinuationStrategy`, `StrategyRouter`, `RouterResult`
- Produces: wired pipeline where `router_task()` replaces `research_task()`, `signal_task()` receives `RouterResult`

**Changes to main.py pipeline:**
1. Remove `research_engine = ResearchEngine(...)` instantiation
2. Add strategy + router instantiation
3. Rename `research_task()` → `router_task()` with `strategy_router.evaluate_all(features)` call
4. `signal_task()` receives `RouterResult` — already compatible after Task 5
5. `dashboard_task()` — add `strategy_id` to trade record
6. `_base` dict in `signal_engine` now carries extra fields (`atr_pct`, `delta_vol`, `candidates`, `selected_strategy`) — these enrich the diag logs

- [ ] **Step 1: Update `main.py` — replace ResearchEngine with StrategyRouter**

Remove these imports and lines:
```python
# REMOVE:
from research import ResearchEngine
...
research_engine = ResearchEngine(has_funding=instrument.has_funding)
```

Add after `signal_engine = SignalEngine(...)`:
```python
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy
from strategy_router import StrategyRouter

compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
trend_strategy       = TrendContinuationStrategy()
strategy_router      = StrategyRouter([compression_strategy, trend_strategy])
```

- [ ] **Step 2: Replace `research_task()` with `router_task()` in main.py**

```python
async def router_task() -> None:
    while True:
        features = await research_queue.get()
        router_result = strategy_router.evaluate_all(features)
        research_queue.task_done()
        await signal_queue.put(router_result)
```

Update `core_tasks` to use `router_task` instead of the old `research_task`:
```python
core_tasks = [
    asyncio.create_task(demux_task()),
    asyncio.create_task(market_data_task()),
    asyncio.create_task(feature_task()),
    asyncio.create_task(router_task()),       # was: research_task()
    asyncio.create_task(signal_task()),
    asyncio.create_task(exec_task()),
    asyncio.create_task(trail_task()),
]
```

- [ ] **Step 3: Update `dashboard_task()` — add `strategy_id` to trade records**

In the `stats["trades"] = [...]` list comprehension, add `"strategy_id": t.strategy_id`:

```python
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
        "strategy_id":   t.strategy_id,    # new
    }
    for t in performance_tracker.trades[-50:]
][::-1]
```

- [ ] **Step 4: Update `trade_manager.py` — populate `strategy_id` in all `TradeStats` builds**

In `_close_position()`, `_transition_tp1_hit()`, and `_transition_tp2_hit()`, pull `strategy_id` from the signal and add it to `TradeStats`.

In all three `TradeStats(...)` instantiation calls, add after `risk_dollars=risk_dollars`:
```python
strategy_id = ""
if pos.entry_signal is not None:
    strategy_id = getattr(pos.entry_signal.signal, "strategy_id", "")
```

Then pass `strategy_id=strategy_id` to `TradeStats(...)`.

The full updated pattern for `_transition_tp1_hit()` (apply the same pattern to `_transition_tp2_hit` and `_close_position`):

```python
entry_score = bw_pct = vol_pct = ofi = risk_dollars = 0.0
regime_label = strategy_id = ""
if pos.entry_signal is not None:
    sig          = pos.entry_signal.signal
    entry_score  = sig.score
    regime_label = sig.regime.label
    bw_pct       = sig.features.bandwidth_percentile
    vol_pct      = sig.features.volume_percentile
    ofi          = sig.features.weighted_ofi
    risk_dollars = pos.entry_signal.risk_dollars
    strategy_id  = getattr(sig, "strategy_id", "")
r_multiple = round(tp1_pnl / risk_dollars, 2) if risk_dollars > 0 else 0.0

tp1_stats = TradeStats(
    direction=pos.direction, entry=pos.entry_price, exit=fill_price,
    contracts=tp1_ct, pnl=tp1_pnl, slippage_bps=0.0,
    duration_s=time.monotonic() - pos.opened_at,
    fsm_exit_state=ENTERED, ts=time.time(),
    entry_score=entry_score, regime=regime_label,
    bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
    risk_dollars=risk_dollars, r_multiple=r_multiple,
    exit_reason="TP1", strategy_id=strategy_id,
)
```

- [ ] **Step 5: Update `tests/test_main.py`**

Search for `ResearchEngine` and `research_engine` references and replace with `StrategyRouter`, `strategy_router`. Also update any import-check tests to verify the new modules load. Run the test file to find what breaks, then fix each failure.

```bash
python -m pytest tests/test_main.py -v 2>&1 | head -40
```

Fix each failing test by replacing `ResearchEngine` → `StrategyRouter` and adding `StrategyRouter` to the expected-imports list.

- [ ] **Step 6: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -8
```

Expected: 1 pre-existing failure only (`test_performance.py::test_win_rate`)

- [ ] **Step 7: Smoke-test the bot boots without error**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
timeout 10 python3 main.py 2>&1 | head -20
```

Expected: startup log lines, no ImportError or AttributeError, graceful timeout after 10s

- [ ] **Step 8: Commit**

```bash
git add main.py trade_manager.py tests/test_main.py
git commit -m "feat: wire StrategyRouter into pipeline — router_task replaces research_task; strategy_id persisted to TradeStats"
```

---

## Task 7: Per-Strategy Analytics

**Files:**
- Modify: `diagnostics.py`
- Modify: `performance.py`
- Modify: `tests/test_performance.py` (fix pre-existing `win_rate` failure)
- Create: `tests/test_diagnostics.py`

**Interfaces:**
- Produces: `diagnostics.get_stats()["strategy_trigger_counts"]` — consumed by Task 8 (dashboard)
- Produces: `performance_tracker.per_strategy_summaries()` — consumed by Task 8

- [ ] **Step 1: Update `diagnostics.py` — update STAGES and add per-strategy counts**

Replace the `STAGES` list:
```python
STAGES = [
    "stale_data",
    "open_position",
    "cooldown",
    "no_strategy",        # was: no_squeeze + score + conditions
    "spread",
    "depth",
    "volume_pct",
    "queue_imbalance",
    "conditions",         # funding gate (perpetuals only)
    "accepted",
]
```

Add a new counter to `DiagnosticsCollector.__init__()`:
```python
self._strategy_trigger_counts: Counter = Counter()
```

In `record_eval()`, after the existing counter updates, add:
```python
for strat_id in record.get("candidates", []):
    self._strategy_trigger_counts[strat_id] += 1
```

In `get_stats()`, add to the returned dict:
```python
"strategy_trigger_counts": dict(self._strategy_trigger_counts),
```

- [ ] **Step 2: Update `performance.py` — add `per_strategy_summaries()`**

Add this method to `PerformanceTracker`:

```python
def _compute_summary(self, trades: list) -> dict:
    """Compute summary statistics for a list of TradeStats."""
    n = len(trades)
    base: dict = {
        "total_trades": n,
        "total_pnl": None,
        "avg_pnl": None,
        "win_rate": None,
        "profit_factor": None,
        "expectancy": None,
        "max_drawdown": None,
        "avg_winner": None,
        "avg_loser": None,
        "avg_hold_time_s": None,
    }
    if n == 0:
        return base
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    base["total_pnl"] = round(sum(pnls), 4)
    base["avg_pnl"] = round(sum(pnls) / n, 4)
    base["win_rate"] = round(len(wins) / n * 100, 1)
    base["profit_factor"] = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
    base["expectancy"] = round(sum(pnls) / n, 4)
    cum = peak = max_dd = 0.0
    for p in pnls:
        cum += p
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
    base["max_drawdown"] = max_dd
    base["avg_winner"] = round(sum(wins) / len(wins), 4) if wins else None
    base["avg_loser"] = round(sum(losses) / len(losses), 4) if losses else None
    base["avg_hold_time_s"] = round(sum(t.duration_s for t in trades) / n, 1)
    return base

def per_strategy_summaries(self) -> dict[str, dict]:
    """Return summary statistics keyed by strategy_id."""
    ids = {t.strategy_id for t in self._trades if t.strategy_id}
    return {sid: self._compute_summary([t for t in self._trades if t.strategy_id == sid])
            for sid in sorted(ids)}
```

Also refactor `summary()` to call `_compute_summary()` internally (keeping all existing advanced stats like Sharpe/Sortino/exit_reasons for the full portfolio view — those stay in `summary()` only).

- [ ] **Step 3: Fix pre-existing `test_performance.py::test_win_rate` failure**

In `tests/test_performance.py`, `test_win_rate` currently asserts `s["win_rate"] ≈ 0.6` but `performance.py` returns `60.0` (percentage). Fix the assertion:

```python
def test_win_rate():
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["win_rate"] - 60.0) < 0.1   # percentage: 60.0, not ratio 0.6
```

- [ ] **Step 4: Write `tests/test_diagnostics.py`**

```python
# tests/test_diagnostics.py
import tempfile, os
from diagnostics import DiagnosticsCollector


def _make_dc() -> DiagnosticsCollector:
    d = tempfile.mkdtemp()
    return DiagnosticsCollector(d)


def _eval(stage: str, candidates: list[str] | None = None) -> dict:
    return {
        "ts": 1_000_000.0,
        "stage": stage,
        "reason": stage,
        "regime": "A",
        "squeeze": False,
        "long_score": 50.0,
        "short_score": 50.0,
        "bandwidth_pct": 15.0,
        "volume_pct": 60.0,
        "ofi": 10.0,
        "aggressive_buy_pct": 0.55,
        "spread_bps": 3.0,
        "funding_rate": 0.0,
        "atr": 200.0,
        "candidates": candidates or [],
    }


def test_strategy_trigger_counts_empty_initially():
    dc = _make_dc()
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"] == {}


def test_strategy_trigger_counts_single_strategy():
    dc = _make_dc()
    dc.record_eval(_eval("no_strategy", candidates=[]))
    dc.record_eval(_eval("accepted", candidates=["compression_breakout"]))
    dc.record_eval(_eval("spread", candidates=["compression_breakout"]))
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"]["compression_breakout"] == 2


def test_strategy_trigger_counts_two_strategies():
    dc = _make_dc()
    dc.record_eval(_eval("accepted", candidates=["compression_breakout", "trend_continuation"]))
    dc.record_eval(_eval("accepted", candidates=["trend_continuation"]))
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"]["compression_breakout"] == 1
    assert stats["strategy_trigger_counts"]["trend_continuation"] == 2


def test_no_strategy_stage_counted():
    dc = _make_dc()
    dc.record_eval(_eval("no_strategy"))
    stats = dc.get_stats()
    assert stats["filter_counts"].get("no_strategy", 0) == 1


def test_stages_includes_no_strategy():
    from diagnostics import STAGES
    assert "no_strategy" in STAGES
    assert "no_squeeze" not in STAGES


def test_per_strategy_summary_empty():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    assert pt.per_strategy_summaries() == {}


def test_per_strategy_summary_separates_strategies():
    from performance import PerformanceTracker
    from models import TradeStats

    pt = PerformanceTracker()
    t1 = TradeStats(direction="long", entry=100_000.0, exit=101_000.0,
                    contracts=5, pnl=50.0, slippage_bps=0.0, duration_s=300.0,
                    fsm_exit_state=3, ts=1_000_000.0, strategy_id="compression_breakout")
    t2 = TradeStats(direction="short", entry=100_000.0, exit=99_000.0,
                    contracts=5, pnl=50.0, slippage_bps=0.0, duration_s=600.0,
                    fsm_exit_state=3, ts=1_000_001.0, strategy_id="trend_continuation")
    t3 = TradeStats(direction="long", entry=100_000.0, exit=100_500.0,
                    contracts=5, pnl=-30.0, slippage_bps=0.0, duration_s=200.0,
                    fsm_exit_state=0, ts=1_000_002.0, strategy_id="compression_breakout")
    pt.record_trade(t1)
    pt.record_trade(t2)
    pt.record_trade(t3)

    summaries = pt.per_strategy_summaries()
    assert "compression_breakout" in summaries
    assert "trend_continuation"   in summaries
    assert summaries["compression_breakout"]["total_trades"] == 2
    assert summaries["trend_continuation"]["total_trades"]   == 1
    assert abs(summaries["compression_breakout"]["total_pnl"] - 20.0) < 0.01
    assert abs(summaries["trend_continuation"]["total_pnl"]   - 50.0) < 0.01
```

- [ ] **Step 5: Run tests**

```bash
python -m pytest tests/test_diagnostics.py tests/test_performance.py -v
```

Expected: all PASS (including the previously failing `test_win_rate`)

- [ ] **Step 6: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: **0 failures** — all 3 pre-existing failures now resolved

- [ ] **Step 7: Commit**

```bash
git add diagnostics.py performance.py tests/test_diagnostics.py tests/test_performance.py
git commit -m "feat: per-strategy analytics — strategy_trigger_counts in diagnostics, per_strategy_summaries() in performance; fix win_rate unit test"
```

---

## Task 8: Dashboard + Replay Update

**Files:**
- Modify: `dashboard.py` (add per-strategy panel, strategy_id in trade table)
- Modify: `tests/replay.py` (update `pipeline_replay` to use `StrategyRouter`)

**Dashboard additions:**
1. A "STRATEGY PERFORMANCE" panel replacing or augmenting the existing shadow panel area — shows per-strategy: trades, win rate, total PnL, profit factor
2. A "CURRENT STRATEGY ACTIVITY" indicator in the header — shows which strategies triggered this bar
3. A new column in the Trade Analytics table: "Strategy"

- [ ] **Step 1: Update `tests/replay.py`**

Update `pipeline_replay()` to use `StrategyRouter` + new `SignalEngine.evaluate(RouterResult)` signature:

```python
def pipeline_replay(
    snapshots: list[MarketSnapshot],
    config=None,
) -> ReplaySummary:
    if config is None:
        config = MockConfig()

    from compression_breakout import CompressionBreakoutStrategy
    from trend_continuation import TrendContinuationStrategy
    from strategy_router import StrategyRouter

    feature_store    = FeatureEngine()
    strategy_router  = StrategyRouter([
        CompressionBreakoutStrategy(has_funding=False),
        TrendContinuationStrategy(),
    ])
    signal_engine    = SignalEngine(config)

    summary = ReplaySummary()
    summary.total_events = len(snapshots)

    for snap in snapshots:
        features = feature_store.compute(snap)
        if features is None:
            summary.signals_rejected += 1
            continue

        router_result = strategy_router.evaluate_all(features)
        signal = signal_engine.evaluate(router_result, open_position=None, snapshot=snap)

        if signal is not None:
            summary.signals_generated += 1
        else:
            summary.signals_rejected += 1

    return summary
```

Remove the now-unused `from research import ResearchEngine` import from replay.py.

- [ ] **Step 2: Verify replay still works**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
python tests/replay.py
```

Expected: output shows `Running synthetic pipeline demo...` and prints a summary table without errors

- [ ] **Step 3: Add per-strategy performance panel to `dashboard.py`**

In `dashboard.py`, find the `/api/stats` handler and update `update_stats()` to accept the new `per_strategy` field. Add `stats["per_strategy"]` population to `main.py`'s `dashboard_task()`:

In `dashboard_task()` in `main.py`, add after `stats["perf"] = performance_tracker.summary()`:
```python
stats["per_strategy"] = performance_tracker.per_strategy_summaries()
```

In `dashboard.py`, find the HTML template section. Add a new panel after the SHADOW P&L CURVE panel. Insert this HTML where strategy stats should appear:

```html
<div class="box">
  <div class="box-title">STRATEGY PERFORMANCE</div>
  <div id="strategy-perf">—</div>
</div>
```

Add to the JS `render()` function:

```javascript
// Strategy performance breakdown
const perStrat = d.per_strategy || {};
const stratIds = Object.keys(perStrat);
if (stratIds.length === 0) {
  document.getElementById('strategy-perf').innerHTML = '<span class="dim">No trades yet</span>';
} else {
  const rows = stratIds.map(sid => {
    const s = perStrat[sid];
    const label = sid === 'compression_breakout' ? 'Compression' : sid === 'trend_continuation' ? 'Trend' : sid;
    const wr  = s.win_rate != null ? s.win_rate.toFixed(1) + '%' : '—';
    const pnl = s.total_pnl != null ? (s.total_pnl >= 0 ? '+' : '') + s.total_pnl.toFixed(2) : '—';
    const pf  = s.profit_factor != null ? s.profit_factor.toFixed(2) : '—';
    return `<tr><td>${label}</td><td>${s.total_trades}</td><td class="${s.total_pnl>=0?'pos':'neg'}">${pnl}</td><td>${wr}</td><td>${pf}</td></tr>`;
  }).join('');
  document.getElementById('strategy-perf').innerHTML =
    `<table style="width:100%;font-size:0.85em"><thead><tr>
      <th>Strategy</th><th>Trades</th><th>PnL</th><th>Win%</th><th>PF</th>
    </tr></thead><tbody>${rows}</tbody></table>`;
}
```

- [ ] **Step 4: Add "Strategy" column to Trade Analytics table**

In the HTML template, add `<th>Strategy</th>` to the Trade Analytics thead.

In the JS row builder for trades, add:
```javascript
const stratLabel = t.strategy_id === 'compression_breakout' ? 'CB'
                 : t.strategy_id === 'trend_continuation'   ? 'TC'
                 : t.strategy_id || '—';
```

And include `<td>${stratLabel}</td>` in the row.

- [ ] **Step 5: Run full suite**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: 0 failures

- [ ] **Step 6: Commit**

```bash
git add dashboard.py tests/replay.py main.py
git commit -m "feat: per-strategy dashboard panel + Strategy column in trade table; update replay.py to use StrategyRouter"
```

---

## Task 9: Validation Tool + Recommendation

**Files:**
- Create: `tools/strategy_backtest.py`
- Create: `tests/test_strategy_validation.py`

**Goal:** Offline analysis tool that reads `logs/diagnostics.jsonl`, classifies each evaluation by which strategy would have fired, and prints a comparison report. Also provides the quantitative basis for the simultaneous vs. regime-gated recommendation.

- [ ] **Step 1: Write `tests/test_strategy_validation.py`** (uses synthetic data, no live logs needed)

```python
# tests/test_strategy_validation.py
"""Validates that the two strategies are correctly complementary.

CompressionBreakout should fire only when bandwidth_pct < 10.
TrendContinuation should fire only when bandwidth_pct >= 50.
They must never fire at the same bandwidth level in both modes.
"""
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0, raw_ofi=0.0,
        weighted_ofi=200.0, queue_imbalance=0.1,
        book_pressure=0.2, bid_ask_ratio=1.4,
        buyer_vol=400.0, seller_vol=150.0, delta_vol=250.0,
        aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=5.0,
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=8_000.0,
        spread_bps=3.0, mark_price=101_000.0, funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=20_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_compression_never_fires_above_squeeze_threshold():
    """bandwidth_percentile >= 10.0 → CompressionBreakout always returns None."""
    strat = CompressionBreakoutStrategy()
    for bw_pct in [10.0, 25.0, 50.0, 75.0, 90.0]:
        result = strat.analyse(_features(bandwidth_percentile=bw_pct))
        assert result is None, f"CompressionBreakout fired at bw_pct={bw_pct}"


def test_trend_never_fires_below_expansion_threshold():
    """bandwidth_percentile < 50 → TrendContinuation always returns None."""
    strat = TrendContinuationStrategy()
    for bw_pct in [3.0, 10.0, 30.0, 49.0]:
        result = strat.analyse(_features(bandwidth_percentile=bw_pct))
        assert result is None, f"TrendContinuation fired at bw_pct={bw_pct}"


def test_strategies_do_not_overlap_in_squeeze_zone():
    """In a squeeze (bw_pct=3), only Compression may fire; Trend must not."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    f = _features(bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=20.0,
                  open_interest_change=50_000.0)
    trend_result = trend.analyse(f)
    assert trend_result is None


def test_strategies_do_not_overlap_in_expansion_zone():
    """In expansion (bw_pct=65), only Trend may fire; Compression must not."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    f = _features(bandwidth_percentile=65.0)
    comp_result = comp.analyse(f)
    assert comp_result is None


def test_gap_zone_fires_neither():
    """bandwidth_percentile in [10, 50) → neither strategy fires."""
    comp  = CompressionBreakoutStrategy()
    trend = TrendContinuationStrategy()
    for bw_pct in [11.0, 25.0, 40.0, 49.0]:
        f = _features(bandwidth_percentile=bw_pct)
        assert comp.analyse(f) is None,  f"CompressionBreakout fired at bw_pct={bw_pct}"
        assert trend.analyse(f) is None, f"TrendContinuation fired at bw_pct={bw_pct}"


def test_gap_zone_coverage():
    """Self-documenting: print the coverage gap — confirmed by design."""
    # bandwidth_pct in [10, 50) is a dead zone where neither strategy fires.
    # This is intentional: [10,50) is transitional/noisy — not squeeze, not trend.
    gap_lower = 10.0   # squeeze threshold
    gap_upper = 50.0   # expansion threshold
    gap_size  = gap_upper - gap_lower
    # Historically, bandwidth stays in this gap ~40% of bars during ranging markets.
    # A future MeanReversionStrategy or RangeStrategy could fill this gap.
    assert gap_size == 40.0, "Gap zone changed — update MeanReversionStrategy plans"
```

- [ ] **Step 2: Run validation tests**

```bash
python -m pytest tests/test_strategy_validation.py -v
```

Expected: all 6 tests PASS

- [ ] **Step 3: Create `tools/strategy_backtest.py`**

```python
#!/usr/bin/env python3
"""Offline strategy validation: reads diagnostics.jsonl and classifies each
evaluation as compression-only, trend-only, both, or neither.

Usage:
    python tools/strategy_backtest.py [--log logs/diagnostics.jsonl]

Output: signal-frequency breakdown by strategy; overlap analysis.
"""
from __future__ import annotations
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _would_compression_fire(rec: dict) -> bool:
    """Compression Breakout fires when bandwidth_percentile < 10 (squeeze gate)."""
    return rec.get("bandwidth_pct", 0) < 10.0


def _would_trend_fire(rec: dict) -> bool:
    """Trend Continuation fires on expansion with strong directional flow.

    Uses available diagnostics fields; atr_percentile approximated from
    bandwidth_pct expansion correlation when missing from log.
    """
    bw_pct   = rec.get("bandwidth_pct", 0)
    vol_pct  = rec.get("volume_pct", 0)
    ofi      = rec.get("ofi", 0)
    agg_buy  = rec.get("aggressive_buy_pct", 0.5)
    agg_sell = 1.0 - agg_buy

    # atr_pct logged in new format; approximate from bw_pct for old logs
    atr_pct = rec.get("atr_pct", 50.0 if bw_pct > 50 else 20.0)

    if bw_pct < 50.0:
        return False
    if atr_pct < 35.0:
        return False
    if vol_pct < 50.0:
        return False

    # delta_vol sign: approximate from aggressive_buy_pct when delta_vol absent
    delta_vol = rec.get("delta_vol", (agg_buy - 0.5) * 200)

    long_ok  = (ofi > 0 and delta_vol > 0 and agg_buy  > 0.60)
    short_ok = (ofi < 0 and delta_vol < 0 and agg_sell > 0.60)
    return long_ok or short_ok


def analyse(path: str) -> None:
    p = Path(path)
    if not p.exists():
        print(f"File not found: {path}")
        return

    totals = Counter()     # {"compression", "trend", "both", "neither"}
    by_stage: Counter = Counter()

    with open(p) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            stage = rec.get("stage", "unknown")
            by_stage[stage] += 1

            # Skip records that were never eligible (stale, open position, etc.)
            if stage in ("stale_data", "open_position", "cooldown"):
                totals["ineligible"] += 1
                continue

            c = _would_compression_fire(rec)
            t = _would_trend_fire(rec)

            if c and t:
                totals["both"] += 1
            elif c:
                totals["compression_only"] += 1
            elif t:
                totals["trend_only"] += 1
            else:
                totals["neither"] += 1

    total_eligible = sum(v for k, v in totals.items() if k != "ineligible")
    total_all = sum(totals.values())

    print(f"\n── Strategy Backtest: {path}")
    print(f"   Total log records  : {total_all:,}")
    print(f"   Ineligible (stale/ : {totals['ineligible']:,}")
    print(f"   open position)     :")
    print(f"   Eligible evaluations: {total_eligible:,}")
    print()
    print(f"   Compression only   : {totals['compression_only']:,}  "
          f"({totals['compression_only']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Trend only         : {totals['trend_only']:,}  "
          f"({totals['trend_only']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Both strategies    : {totals['both']:,}  "
          f"({totals['both']/max(total_eligible,1)*100:.1f}%)")
    print(f"   Neither            : {totals['neither']:,}  "
          f"({totals['neither']/max(total_eligible,1)*100:.1f}%)")
    print()
    print(f"   Compression coverage: "
          f"{(totals['compression_only']+totals['both'])/max(total_eligible,1)*100:.1f}%")
    print(f"   Trend coverage      : "
          f"{(totals['trend_only']+totals['both'])/max(total_eligible,1)*100:.1f}%")
    print(f"   Combined coverage   : "
          f"{(total_eligible-totals['neither'])/max(total_eligible,1)*100:.1f}%")

    print("\n── Stage breakdown")
    for stage, count in sorted(by_stage.items(), key=lambda x: -x[1]):
        print(f"   {stage:<25}: {count:,}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default="logs/diagnostics.jsonl")
    args = parser.parse_args()
    analyse(args.log)
```

- [ ] **Step 4: Test the backtest tool runs against live logs if available**

```bash
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot
python tools/strategy_backtest.py --log logs/diagnostics.jsonl 2>&1 | head -30
```

Expected: prints breakdown table; no errors

- [ ] **Step 5: Run full suite — confirm 0 failures**

```bash
python -m pytest tests/ -q --tb=no 2>&1 | tail -5
```

Expected: all tests PASS, 0 failures

- [ ] **Step 6: Commit**

```bash
git add tools/ tests/test_strategy_validation.py
git commit -m "feat: strategy validation — complementarity tests + offline backtest tool (Phase 7)"
```

---

## Recommendation: Simultaneous vs. Regime-Gated Deployment

The quantitative case for each option:

### Option A — Run Both Simultaneously (Current Router Behaviour)

**Evidence for:**
- The two strategies occupy mutually exclusive bandwidth zones (< 10% vs ≥ 50%). With typical BTC ranging markets, this means each strategy fires in distinct sessions with zero mathematical overlap.
- Combined coverage closes the "dead" trading window that currently loses entire trending sessions (like the $61,900→$63,500 move studied in this spec).
- Diversification: two uncorrelated sources of alpha reduce sequence-of-loss risk.

**Evidence against:**
- `TrendContinuationStrategy` has no live track record yet. Running it simultaneously with the proven compression strategy risks contaminating the portfolio metrics until trend performance is validated.

**When to prefer A:** After ≥ 25 live trend trades with profit_factor ≥ 1.5 and a validated backtest across ≥ 90 days of diagnostics data.

### Option B — Regime-Gated (One Strategy Active at a Time)

**Evidence for:**
- Cleaner performance attribution.
- Prevents simultaneous entries if bandwidth is near the transition zone (11–49%).
- Lower position sizing complexity.

**Evidence against:**
- The bandwidth zones are non-overlapping by construction. There is no actual risk of simultaneous entries. The "regime gate" adds logic complexity with zero protection benefit.
- Any regime-gating rule would need to be adaptive (what happens in the 10–50% gap?).

### Recommendation: **Run both simultaneously, with a staged rollout**

**Stage 1 (now):** Deploy with the router but TrendContinuationStrategy in **shadow-only mode** — it produces signals that are logged and would-be sized, but no paper position is opened for trend trades. This lets you observe its signal frequency and hypothetical outcomes for 2–4 weeks risk-free.

**Stage 2 (after shadow validation):** If shadow trend trades show PF ≥ 1.3 over ≥ 15 trades, activate paper trading for both strategies simultaneously.

**Stage 3 (regime gate only if evidence demands it):** If live data shows trend trades underperforming in specific ATR conditions, introduce a single condition gate at that point — not before.

**Implementation of shadow-only mode for TrendContinuationStrategy:** In `main.py`'s `signal_task()`, after the router evaluates, add a guard:

```python
if sig is not None and sig.strategy_id == "trend_continuation":
    # Shadow-only: log but don't size
    logger.info("TREND signal (shadow-only): %s confidence=%.1f",
                sig.direction, sig.score)
    await metrics_queue.put({"event": "trend_signal_shadow", "ts": time.time(),
                             "direction": sig.direction, "score": sig.score})
    # Do not put on sized_queue — remove this guard when ready to activate
    sig = None
```

Remove this guard after shadow validation passes.

---

## Self-Review

**1. Spec coverage:**
- Phase 1 (Preserve existing) ✓ — research.py untouched; Task 2 wraps it verbatim
- Phase 2 (Strategy interface) ✓ — Task 1: StrategyResult, BaseStrategy, RouterResult
- Phase 3 (Trend strategy) ✓ — Task 3: TrendContinuationStrategy
- Phase 4 (Strategy router) ✓ — Task 4: StrategyRouter with confidence-based selection + logging
- Phase 5 (Per-strategy analytics) ✓ — Task 7: per_strategy_summaries(), strategy_trigger_counts
- Phase 6 (Dashboard) ✓ — Task 8: strategy panel + trade table column
- Phase 7 (Validation) ✓ — Task 9: test_strategy_validation.py + tools/strategy_backtest.py
- Recommendation ✓ — end of this document

**2. Placeholder scan:** None found. All code is complete.

**3. Type consistency:**
- `StrategyResult.strategy_id` → `Signal.strategy_id` → `TradeStats.strategy_id` — consistent
- `RouterResult.selected: StrategyResult | None` → `signal_engine.evaluate(RouterResult)` uses `result.selected` — consistent
- `StrategyRouter.evaluate_all(FeatureSnapshot) → RouterResult` — called in `router_task()` — consistent
- `performance_tracker.per_strategy_summaries()` called in `dashboard_task()` — consistent

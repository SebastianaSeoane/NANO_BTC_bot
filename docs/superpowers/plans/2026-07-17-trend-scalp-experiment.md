# Trend-Scalp Experiment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deploy the backtested wide-stop/quick-target hypothesis (stop=18x ATR, tp1_atr_mult=3.24) as a new, isolated strategy so real forward paper-trading data can validate or refute it, without touching the existing, separately-validated `trend_continuation.py`.

**Architecture:** A new `BaseStrategy` subclass (`trend_scalp.py`) gated on the same three real OHLCV-derivable thresholds `trend_continuation.py` uses (imported, never duplicated), with direction from `trend_ema` sign and fixed exit multipliers from the backtest sweep. A small, strategy_id-scoped override in `trade_manager.py` forces 100%-at-single-target position sizing for this strategy only, since the shared momentum-scaling config can't express that without affecting other strategies. Registered in `main.py`'s existing multi-strategy router.

**Tech Stack:** Python 3, existing project modules only (`strategy_base.py`, `models.py`, `trend_continuation.py`, `exit_manager.py`, `trade_manager.py`, `main.py`) — no new dependencies.

## Global Constraints

- `trend_continuation.py` and `compression_breakout.py` are NOT modified anywhere in this plan.
- Gate thresholds (`_MIN_BANDWIDTH_PCT=50.0`, `_MIN_ATR_PCT=35.0`, `_MIN_VOLUME_PCT=50.0`) must be imported from `trend_continuation.py`, never redefined as a second copy.
- `strategy_id = "trend_scalp"` exactly — this string is matched literally in the `trade_manager.py` override; a typo silently breaks the override with no error.
- `stop_distance = features.atr_14 * 18.0`; `tp1_atr_mult = 3.24`; `tp2_atr_mult = 3.24` (kept equal to TP1 — irrelevant once the trade_manager override sets `tp2_pct=0.0`, but must never be smaller than TP1, which would be confusing if ever inspected independent of the override). `confidence = 70.0` fixed.
- Direction: `"long" if features.mark_price > features.trend_ema else "short"`. If `features.trend_ema == 0.0` (not yet warmed up), return `None` — never guess a direction.
- No OFI or trade-aggression gate on this strategy (unavailable historically — matches the backtester's own data constraint, not a new limitation introduced here).
- The `trade_manager.py` override must be strictly additive: any `strategy_id` other than `"trend_scalp"` must continue through the existing `compute_scale()`/`momentum_score()` path completely unchanged. This is the single most important regression guard in this plan.
- Full existing test suite must remain green after every task.

---

### Task 1: `trend_scalp.py` strategy

**Files:**
- Create: `trend_scalp.py`
- Test: `tests/test_trend_scalp.py`

**Interfaces:**
- Consumes: `_MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT` from `trend_continuation.py` (already exist, unchanged); `FeatureSnapshot`, `Regime` from `models.py`; `BaseStrategy, StrategyResult` from `strategy_base.py`.
- Produces: `TrendScalpStrategy` class with `.strategy_id` property returning `"trend_scalp"` and `.analyse(features: FeatureSnapshot) -> StrategyResult | None`. Task 3 imports and instantiates this class.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_trend_scalp.py`:

```python
# tests/test_trend_scalp.py
from trend_scalp import TrendScalpStrategy
from models import FeatureSnapshot


def _features(**overrides) -> FeatureSnapshot:
    defaults = dict(
        timestamp=1_000_000.0,
        raw_ofi=100.0, weighted_ofi=120.0, queue_imbalance=0.15,
        book_pressure=0.2, bid_ask_ratio=1.3,
        buyer_vol=400.0, seller_vol=200.0, delta_vol=200.0,
        aggressive_buy_pct=0.70, aggressive_sell_pct=0.30,
        bb_upper=102_000.0, bb_mid=100_000.0, bb_lower=98_000.0,
        bandwidth=0.04, bandwidth_percentile=65.0,
        atr_14=300.0, atr_percentile=55.0,
        realized_vol_20=0.8, volume_percentile=70.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=101_500.0,
        funding_rate=0.0,
        open_interest=5_000_000.0, open_interest_change=5_000.0,
        equity=500.0, vwap=100_200.0, poc_price=100_000.0,
        trend_ema=100_000.0,
    )
    defaults.update(overrides)
    return FeatureSnapshot(**defaults)


def test_strategy_id():
    assert TrendScalpStrategy().strategy_id == "trend_scalp"


def test_fires_when_all_gates_pass_and_trend_ema_warmed_up():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert result.strategy_id == "trend_scalp"


def test_low_bandwidth_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(bandwidth_percentile=8.0))
    assert result is None


def test_low_atr_percentile_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(atr_percentile=20.0))
    assert result is None


def test_low_volume_blocks_signal():
    result = TrendScalpStrategy().analyse(_features(volume_percentile=30.0))
    assert result is None


def test_zero_trend_ema_blocks_signal():
    """trend_ema == 0.0 means the field isn't warmed up yet -- must not guess
    a direction from it."""
    result = TrendScalpStrategy().analyse(_features(trend_ema=0.0))
    assert result is None


def test_long_direction_when_price_above_trend_ema():
    result = TrendScalpStrategy().analyse(_features(mark_price=101_500.0, trend_ema=100_000.0))
    assert result is not None
    assert result.direction == "long"


def test_short_direction_when_price_below_trend_ema():
    result = TrendScalpStrategy().analyse(_features(mark_price=98_500.0, trend_ema=100_000.0))
    assert result is not None
    assert result.direction == "short"


def test_stop_distance_is_atr_times_18():
    result = TrendScalpStrategy().analyse(_features(atr_14=300.0))
    assert result is not None
    assert abs(result.stop_distance - 300.0 * 18.0) < 0.001


def test_tp1_and_tp2_atr_mult_are_3_24():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert abs(result.tp1_atr_mult - 3.24) < 0.001
    assert abs(result.tp2_atr_mult - 3.24) < 0.001


def test_confidence_is_fixed_at_70():
    result = TrendScalpStrategy().analyse(_features())
    assert result is not None
    assert result.confidence == 70.0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m pytest tests/test_trend_scalp.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'trend_scalp'`

- [ ] **Step 3: Write the implementation**

Create `trend_scalp.py`:

```python
# trend_scalp.py
from __future__ import annotations

from models import FeatureSnapshot, Regime
from strategy_base import BaseStrategy, StrategyResult
from trend_continuation import _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT

_STRATEGY_ID = "trend_scalp"

# Wide-stop, quick-target scalp regime. UNPROVEN out-of-sample -- validated
# only in-sample via tools/ohlcv_backtest.py's stop x target sweep against
# 26 days of real historical OHLCV (no true holdout was possible at these
# stop distances given the data available). See
# docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md.
# stop_mult=18.0 matches the sweep's stop_mult=18; tp1_atr_mult=3.24 is
# stop_mult(18.0) x the sweep's target_mult(0.18) -- NOT 0.18 directly, since
# the sweep's target_mult was relative to the swept stop distance, not raw ATR.
SCALP_REGIME = Regime(
    label="S",
    stop_mult=18.0,
    trail_mult=18.0,   # unused: this strategy's positions never reach RUNNER
                       # state (trade_manager.py forces tp1_pct=1.0/tp2_pct=0.0
                       # for strategy_id=="trend_scalp") -- set equal to
                       # stop_mult only so this is never a confusing smaller value.
    score_threshold=0.0,   # unused: no graduated score gate on this strategy,
                           # only the three binary gates below plus fixed confidence
    urgency_mult=1.0,
)

_STOP_MULT      = 18.0
_TP1_ATR_MULT   = 3.24    # = stop_mult(18.0) * target_mult(0.18) from the sweep
_TP2_ATR_MULT   = 3.24    # same as TP1 -- irrelevant once trade_manager.py forces
                          # tp2_pct=0.0 for this strategy_id; kept equal to TP1
                          # only so it's never a smaller, confusing value if inspected.
_CONFIDENCE     = 70.0    # fixed; below trend_continuation's typical 80-95 so
                          # routing ties (same bar, multiple strategies fire) go
                          # to the more-scored existing strategy


class TrendScalpStrategy(BaseStrategy):
    """Wide-stop, quick-target scalp: trades WITH the higher-timeframe trend,
    using a much wider stop than trend_continuation but a proportionally
    much smaller target. UNPROVEN out-of-sample; monitored experiment only
    -- see the design spec for the full mechanism and honesty caveats.
    """

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        f = features

        if f.bandwidth_percentile < _MIN_BANDWIDTH_PCT:
            return None
        if f.atr_percentile < _MIN_ATR_PCT:
            return None
        if f.volume_percentile < _MIN_VOLUME_PCT:
            return None
        if f.trend_ema == 0.0:
            return None   # not yet warmed up -- direction cannot be determined safely

        direction = "long" if f.mark_price > f.trend_ema else "short"

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=_CONFIDENCE,
            stop_distance=f.atr_14 * _STOP_MULT,
            tp1_atr_mult=_TP1_ATR_MULT,
            tp2_atr_mult=_TP2_ATR_MULT,
            regime=SCALP_REGIME,
            features=features,
            diagnostic={
                "bandwidth_pct": round(f.bandwidth_percentile, 1),
                "atr_pct":       round(f.atr_percentile, 1),
                "volume_pct":    round(f.volume_percentile, 1),
                "trend_ema":     round(f.trend_ema, 2),
            },
        )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m pytest tests/test_trend_scalp.py -v`
Expected: all 11 tests PASS

- [ ] **Step 5: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures in `test_pnl_regression.py`/`test_shadow_pyramiding.py` caused by the live bot's growing `logs/trades.jsonl` are expected).

- [ ] **Step 6: Commit**

```bash
git add trend_scalp.py tests/test_trend_scalp.py
git commit -m "feat: add trend_scalp strategy (wide-stop, quick-target experiment)

New, isolated BaseStrategy subclass reproducing exactly the geometry
validated by tools/ohlcv_backtest.py's stop x target sweep: stop=18x ATR,
tp1_atr_mult=3.24. Gates on the same three OHLCV-derivable thresholds
trend_continuation.py uses (imported, not duplicated); direction from
trend_ema sign. Not yet wired into the router or trade_manager.py's
position-sizing override -- those come in later tasks.

UNPROVEN out-of-sample -- see docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md."
```

---

### Task 2: `trade_manager.py` position-sizing override

**Files:**
- Modify: `trade_manager.py:106-137` (inside `on_entry`)
- Test: `tests/test_trade_manager.py`

**Interfaces:**
- Consumes: `sized.signal.strategy_id` (already exists on every `Signal`/`SizedSignal` — `sized.signal` is the same object trade_manager.py already reads via `sized.signal.features` at line 119).
- Produces: no new public interface — this is a behavioral change inside `on_entry()`. Task 3 does not depend on anything from this task directly (it only registers the new strategy in the router), but this task is what makes `trend_scalp` positions behave correctly once real signals reach `trade_manager.py`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_trade_manager.py`. First check the file's existing helpers near the top (`_feature()`, `_regime()`, `_sized()`) — reuse them. Add these tests (place near the other `on_entry`-related tests, or at the end of the file):

```python
def test_trend_scalp_entry_forces_full_tp1_no_tp2_no_runner():
    """strategy_id=='trend_scalp' must get 100% of contracts at TP1, 0% at
    TP2, 0% runner -- bypassing the momentum-score lookup entirely, since
    the shared MomentumScalingConfig cannot express this without affecting
    trend_continuation/compression_breakout too."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=70.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_scalp")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts == 10
    assert pos.tp2_contracts == 0
    assert pos.runner_contracts == 0


def test_non_trend_scalp_entry_uses_existing_momentum_lookup_unchanged():
    """Regression guard: any OTHER strategy_id must be completely
    unaffected by the trend_scalp override -- still uses the existing
    ExitManager.compute_scale()/momentum_score() path."""
    from trade_manager import TradeManager, ENTERED
    from exit_manager import ExitManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_exit_manager(ExitManager())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=92.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # Must NOT be forced to 10/0/0 -- must come from the real momentum-score
    # scale computation (invariant: the three always sum to total contracts).
    assert pos.tp1_contracts + pos.tp2_contracts + pos.runner_contracts == 10
    assert not (pos.tp1_contracts == 10 and pos.tp2_contracts == 0 and pos.runner_contracts == 0)
```

**Before writing these tests, check** `tests/test_trade_manager.py`'s existing imports at the top of the file for `Signal`, `SizedSignal`, `Position`, `asyncio`, `_make_exec`, `_feature`, `_regime` — these almost certainly already exist (they're used throughout the file's existing tests). Add any that are missing to the import block rather than re-importing inline.

**Also check:** does `Signal` (the dataclass, likely in `models.py` or `signal_engine.py`) already have a `strategy_id` field? Search `grep -n "class Signal" models.py signal_engine.py` and `grep -n "strategy_id" models.py` before writing the test — if `Signal` doesn't have `strategy_id` directly and it's only on `StrategyResult`/nested elsewhere, adjust the test's `Signal(...)` construction to match however `sig.strategy_id` is actually reached in the codebase (this exact access path, `sig.strategy_id`, is already used at `trade_manager.py:230` in the existing `strategy_id = sig.strategy_id` line inside `_transition_tp1_hit` — copy that access pattern exactly, don't guess a different one).

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m pytest tests/test_trade_manager.py -k "trend_scalp or non_trend_scalp" -v`
Expected: FAIL — `test_trend_scalp_entry_forces_full_tp1_no_tp2_no_runner` fails because `pos.tp1_contracts` isn't forced to 10 yet (it goes through the existing legacy-or-momentum path); `test_non_trend_scalp_entry_uses_existing_momentum_lookup_unchanged` should already PASS (it's a regression guard for behavior that already exists) — if it doesn't pass yet, that's a signal something about the test setup is wrong, fix the test before proceeding.

- [ ] **Step 3: Implement the override**

In `trade_manager.py`, modify the block starting at line 123 (`# Determine scale: adaptive (ExitManager) or legacy 50/50`):

```python
        # Determine scale: trend_scalp override (100% TP1, no TP2/runner --
        # see docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md
        # for why the shared MomentumScalingConfig can't express this per-strategy),
        # else adaptive (ExitManager), else legacy 50/50.
        if sized.signal.strategy_id == "trend_scalp":
            tp1_ct, tp2_ct, runner_ct = pos.contracts, 0, 0
            pos.momentum_score_at_entry = 0.0
        elif self._exit_mgr is not None:
            tp1_ct, tp2_ct, runner_ct = self._exit_mgr.compute_scale(
                pos.contracts, features, direction
            )
            pos.momentum_score_at_entry = self._exit_mgr.momentum_score(features, direction)
        else:
            half      = max(1, pos.contracts // 2)
            tp1_ct    = half
            tp2_ct    = max(1, pos.contracts - half)
            runner_ct = 0
```

This replaces the existing `if self._exit_mgr is not None: ... else: ...` block. The rest of `on_entry()` (lines 135 onward: `pos.tp1_contracts = tp1_ct`, etc.) is unchanged — it already consumes whatever `tp1_ct`/`tp2_ct`/`runner_ct` were set to, regardless of which branch set them.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m pytest tests/test_trade_manager.py -v`
Expected: all tests in the file PASS, including both new ones.

- [ ] **Step 5: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (same 2 pre-existing, unrelated failures as before).

- [ ] **Step 6: Commit**

```bash
git add trade_manager.py tests/test_trade_manager.py
git commit -m "feat: force 100%-at-target sizing for trend_scalp positions

trend_scalp's backtest only ever validated one stop, one target, no TP2,
no runner. The shared MomentumScalingConfig can't express that per-strategy
without also changing trend_continuation/compression_breakout's behavior,
so this adds a small, strategy_id-scoped override in on_entry(): when
strategy_id=='trend_scalp', skip the momentum-score lookup and force
tp1_contracts=all, tp2_contracts=0, runner_contracts=0. Every other
strategy_id is unaffected -- verified by an explicit regression test."
```

---

### Task 3: Register `TrendScalpStrategy` in the router

**Files:**
- Modify: `main.py` (near the existing `compression_strategy`/`trend_strategy` instantiation and `StrategyRouter([...])` construction)
- Test: `tests/test_main.py`

**Interfaces:**
- Consumes: `TrendScalpStrategy` from `trend_scalp.py` (Task 1).
- Produces: nothing further consumed by other tasks — this is the final wiring step.

- [ ] **Step 1: Find the exact current registration code**

Run: `grep -n "TrendContinuationStrategy\|CompressionBreakoutStrategy\|StrategyRouter(" main.py`
Expected output includes lines matching:
```python
from compression_breakout import CompressionBreakoutStrategy
from trend_continuation import TrendContinuationStrategy
...
    compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
    trend_strategy       = TrendContinuationStrategy()
    strategy_router      = StrategyRouter([compression_strategy, trend_strategy])
```

- [ ] **Step 2: Write the failing test**

Add to `tests/test_main.py` (use the file's existing `_import_main()`/`_get_main_source()` helpers already used throughout this file):

```python
def test_trend_scalp_strategy_registered_in_router():
    """TrendScalpStrategy must be imported and passed into StrategyRouter
    alongside the existing two strategies."""
    src = _get_main_source()
    assert "from trend_scalp import TrendScalpStrategy" in src
    assert "TrendScalpStrategy()" in src
    assert "trend_scalp_strategy" in src
    # The router construction line itself must include all three strategy variables
    router_line = [l for l in src.splitlines() if "StrategyRouter([" in l]
    assert len(router_line) == 1
    assert "compression_strategy" in router_line[0]
    assert "trend_strategy" in router_line[0]
    assert "trend_scalp_strategy" in router_line[0]
```

- [ ] **Step 3: Run test to verify it fails**

Run: `python3 -m pytest tests/test_main.py -k trend_scalp_strategy_registered -v`
Expected: FAIL (assertions on `from trend_scalp import...`/`trend_scalp_strategy` not found)

- [ ] **Step 4: Implement the registration**

In `main.py`, add the import alongside the existing two:

```python
from trend_scalp import TrendScalpStrategy
```

Then change:
```python
    compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
    trend_strategy       = TrendContinuationStrategy()
    strategy_router      = StrategyRouter([compression_strategy, trend_strategy])
```
to:
```python
    compression_strategy = CompressionBreakoutStrategy(has_funding=instrument.has_funding)
    trend_strategy       = TrendContinuationStrategy()
    trend_scalp_strategy = TrendScalpStrategy()
    strategy_router      = StrategyRouter([compression_strategy, trend_strategy, trend_scalp_strategy])
```

- [ ] **Step 5: Run test to verify it passes**

Run: `python3 -m pytest tests/test_main.py -v`
Expected: all tests in the file PASS, including the new one.

- [ ] **Step 6: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (same 2 pre-existing, unrelated failures as before).

- [ ] **Step 7: Commit**

```bash
git add main.py tests/test_main.py
git commit -m "feat: register trend_scalp strategy in the live router

Wires TrendScalpStrategy alongside the existing compression_breakout and
trend_continuation strategies. The router's existing max-confidence
selection (unchanged) means trend_scalp mostly engages on bars where the
higher-scored trend_continuation doesn't already fire.

This completes the trend-scalp experiment deployment -- see
docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md.
Live behavior is now ready to generate real forward data for the first
time; the bot must be restarted for this to take effect."
```

---

## Final step (not a task — do after Task 3 is committed)

Restart the live bot (graceful SIGTERM, confirm no open position first, relaunch) so `trend_scalp` actually starts evaluating live bars. Confirm via the dashboard's `/api/stats` that `per_strategy` (or the equivalent per-strategy breakdown) is ready to show a `trend_scalp` entry once the first trade closes — no new dashboard code should be needed since `performance_tracker.per_strategy_summaries()` already groups by `strategy_id` generically.

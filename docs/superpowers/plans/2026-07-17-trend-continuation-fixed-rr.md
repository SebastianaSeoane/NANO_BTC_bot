# Trend-Continuation Fixed 2:1 R:R Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `trend_continuation.py`'s momentum-adaptive exit structure with a fixed 1.0R/1.5R/2.0R, 35/35/30 split, full-close-at-TP3, 10-minute-post-win-cooldown structure, without affecting `trend_scalp` or `compression_breakout`.

**Architecture:** A new `TP3_RESTING` FSM state extends the existing `TP1_HIT → TRAILING → TP2_RESTING → RUNNER` chain with a third fixed-target leg for `trend_continuation` only; every other strategy's path through this shared code is completely unchanged. A new post-win cooldown mirrors the existing post-stop cooldown structurally.

**Tech Stack:** Python 3, existing project modules only (`trend_continuation.py`, `models.py`, `trade_manager.py`, `signal_engine.py`, `main.py`) — no new dependencies.

## Global Constraints

- This applies ONLY to `strategy_id == "trend_continuation"`. Every other strategy_id's behavior in every touched file must be provably unchanged — verified by explicit regression tests, not assumed.
- R = stop distance. Fixed levels: TP1 = 1.0R (`tp1_atr_mult=1.0`), TP2 = 1.5R (`tp2_atr_mult=1.5`), TP3 = 2.0R (computed directly in `trade_manager.py` as `stop_distance * 2.0`, no new `StrategyResult` field).
- Position split: 35% TP1, 35% TP2, 30% TP3 (TP3 computed as the remainder after TP1+TP2, matching the existing safe-allocation pattern in `exit_manager.py`'s `compute_scale` — never independently rounded in a way that could push the sum above `total_contracts`).
- TP3 fully closes the position — no runner, no open-ended trailing after TP3.
- Post-win cooldown: 10 minutes, triggered by `exit_reason == "TP3"` and `pnl > 0`, tracked completely independently from the existing 25-minute post-stop cooldown (distinct rejection reason string: `post_win_cooldown`, never conflated with `post_stop_cooldown`).
- No changes to breakeven (`BreakevenConfig`) or adaptive trail (`AdaptiveTrailConfig`) logic itself — both are reused as-is.
- Full existing test suite must remain green after every task — `trade_manager.py` and `signal_engine.py` are shared production code also governing `trend_scalp` (deployed today) and `compression_breakout`.

---

### Task 1: `trend_continuation.py` fixed R:R values

**Files:**
- Modify: `trend_continuation.py:135-139` (the `tp1_atr_mult`/`tp2_atr_mult` fields in `analyse()`'s returned `StrategyResult`)
- Test: `tests/test_trend_continuation.py`

**Interfaces:**
- Produces: no new interface — `trend_continuation.py`'s `analyse()` still returns a `StrategyResult` with the same field names, just new values (`tp1_atr_mult=1.0`, `tp2_atr_mult=1.5` instead of `0.75`/`3.0`). Later tasks in `trade_manager.py` read `stop_distance` from `sized.initial_stop`/`pos.entry_price` directly, not from these fields, so this task has no downstream interface dependency.

- [ ] **Step 1: Find the exact current code**

Run: `sed -n '130,142p' trend_continuation.py`
Expected output includes:
```python
            stop_distance=f.atr_14 * TREND_REGIME.stop_mult,
            tp1_atr_mult=0.75,  # was 1.5 (last committed value) — exit sim Exp B, re-validated
                                # 2026-07-16 with fee-awareness and corrected position grouping (N=35):
                                # still +1.046R vs baseline, unchanged by fees (same fee_r applies to both
                                # baseline and experiment). See exit_sim/exit_simulator.py
                                # print_fee_comparison().
            tp2_atr_mult=3.0,
```

- [ ] **Step 2: Check the existing test file for values that will need updating**

Run: `grep -n "tp1_atr_mult\|tp2_atr_mult\|0\.75\|3\.0" tests/test_trend_continuation.py`
If any test asserts the old `0.75`/`3.0` values directly, note the exact line(s) — you'll update them in Step 4. If no test currently checks these specific values, you'll add one.

- [ ] **Step 3: Write/update the failing test**

Add to `tests/test_trend_continuation.py` (if a similar test already exists asserting the old values, update it in place instead of adding a duplicate):

```python
def test_tp1_and_tp2_atr_mult_are_fixed_2to1_rr_values():
    """Fixed 2:1 R:R restructure (2026-07-17): TP1=1.0R, TP2=1.5R (both
    ATR multiples, since TREND_REGIME.stop_mult=1.0 makes R == raw ATR).
    TP3 (2.0R) is computed directly in trade_manager.py, not a
    StrategyResult field -- see
    docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."""
    strat = TrendContinuationStrategy()
    for _ in range(10):
        strat.analyse(_features())
    result = strat.analyse(_features())
    if result is not None:
        assert abs(result.tp1_atr_mult - 1.0) < 0.001
        assert abs(result.tp2_atr_mult - 1.5) < 0.001
```

- [ ] **Step 4: Run the test to verify it fails**

Run: `python3 -m pytest tests/test_trend_continuation.py -k fixed_2to1 -v`
Expected: FAIL (current values are 0.75/3.0, not 1.0/1.5)

- [ ] **Step 5: Implement**

In `trend_continuation.py`, replace:
```python
            tp1_atr_mult=0.75,  # was 1.5 (last committed value) — exit sim Exp B, re-validated
                                # 2026-07-16 with fee-awareness and corrected position grouping (N=35):
                                # still +1.046R vs baseline, unchanged by fees (same fee_r applies to both
                                # baseline and experiment). See exit_sim/exit_simulator.py
                                # print_fee_comparison().
            tp2_atr_mult=3.0,
```
with:
```python
            # Fixed 2:1 R:R restructure (2026-07-17): the prior momentum-adaptive
            # structure's TP1 (0.75R) required a ~57.1% win rate to break even
            # against this strategy's actual ~46% win rate -- a core driver of
            # negative expectancy all session. TP1=1.0R, TP2=1.5R here; the
            # third level (TP3=2.0R, full close, 35/35/30 split, no runner) is
            # computed directly in trade_manager.py's strategy_id-scoped
            # override, not a StrategyResult field. See
            # docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md.
            tp1_atr_mult=1.0,
            tp2_atr_mult=1.5,
```

- [ ] **Step 6: Run the test to verify it passes**

Run: `python3 -m pytest tests/test_trend_continuation.py -v`
Expected: all tests PASS, including the new/updated one. If any OTHER pre-existing test in this file depended on the old 0.75/3.0 values and is now failing, update its expected values too — read the failure message to see what changed.

- [ ] **Step 7: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures in `test_pnl_regression.py`/`test_shadow_pyramiding.py`, caused by the live bot's growing `logs/trades.jsonl`, are expected).

- [ ] **Step 8: Commit**

```bash
git add trend_continuation.py tests/test_trend_continuation.py
git commit -m "feat: trend_continuation TP1/TP2 to fixed 1.0R/1.5R (2:1 R:R restructure)

Old TP1 (0.75R) required ~57.1% win rate to break even against this
strategy's actual ~46% win rate -- a core driver of negative expectancy
all session. A fixed 2:1 target (this change plus the new TP3=2.0R
level coming in a later task) only needs ~33.3%.

See docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."
```

---

### Task 2: `models.py` new Position fields

**Files:**
- Modify: `models.py` (the `Position` dataclass)
- Test: none dedicated — these are plain dataclass field additions with defaults, exercised through Task 3/4's `trade_manager.py` tests, matching how `trend_ema`/`position_id` were added earlier today without isolated model-level tests.

**Interfaces:**
- Produces: `Position.tp3: float = 0.0`, `Position.tp3_order_id: str | None = None`, `Position.tp3_contracts: int = 0`, `Position.tp3_resting_since: float = 0.0`. Tasks 3 and 4 read/write all four.

- [ ] **Step 1: Find the exact fields to mirror**

Run: `grep -n "tp2:\|tp2_order_id\|tp2_contracts\|tp2_resting_since" models.py`
Expected output (all inside the `Position` dataclass):
```python
    tp2: float
    tp2_order_id: str | None = None
    tp2_contracts: int = 0                # planned close count at TP2
    tp2_resting_since: float = 0.0
```

- [ ] **Step 2: Add the new fields immediately after each existing tp2 counterpart**

In `models.py`, find `tp2_order_id: str | None = None` (near the other `*_order_id` fields) and add directly after it:
```python
    tp3_order_id: str | None = None
```

Find `tp2_contracts: int = 0                # planned close count at TP2` and add directly after it:
```python
    tp3_contracts: int = 0                # planned close count at TP3 (trend_continuation's fixed 2:1 R:R only)
```

Find `tp2_resting_since: float = 0.0` and add directly after it:
```python
    tp3_resting_since: float = 0.0
```

Find the non-default `tp2: float` field (near `tp1: float`) and add directly after it:
```python
    tp3: float = 0.0
```
Note: `tp3` needs a default (`0.0`) since not every `Position` construction site will pass it — unlike `tp1`/`tp2` which are required positional-or-keyword fields today. Since dataclass fields with defaults must come after fields without defaults, if `tp3: float = 0.0` cannot be placed immediately after `tp2: float` (no default) without violating that ordering, place it instead among the OTHER already-defaulted fields further down the class (e.g. right next to where you added `tp3_order_id`) — check the class's actual field ordering with `grep -n "class Position" -A 40 models.py` before deciding exactly where it fits, since fields without defaults must all precede fields with defaults in a dataclass.

- [ ] **Step 3: Verify the dataclass is still valid**

Run: `python3 -c "from models import Position; import inspect; print([f for f in inspect.signature(Position).parameters])"`
Expected: no error, and the printed parameter list includes `tp3`, `tp3_order_id`, `tp3_contracts`, `tp3_resting_since` somewhere after the existing tp2-related fields.

- [ ] **Step 4: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures expected, same as always this session).

- [ ] **Step 5: Commit**

```bash
git add models.py
git commit -m "feat: add Position.tp3/tp3_order_id/tp3_contracts/tp3_resting_since

Purely additive -- new fields for trend_continuation's upcoming fixed
2:1 R:R restructure. Never repurposes runner_contracts, which still
means \"open-ended trail\" for compression_breakout, untouched by this
change.

See docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."
```

---

### Task 3: `trade_manager.py` — FSM state, labels, and on_entry sizing

**Files:**
- Modify: `trade_manager.py:11-26` (FSM constants, `_EXIT_LABELS`), `trade_manager.py:106-179` (`on_entry`)
- Modify: `main.py:72` (`_FSM_LABELS`)
- Test: `tests/test_trade_manager.py`

**Interfaces:**
- Consumes: `Position.tp3`/`tp3_contracts` from Task 2.
- Produces: `TP3_RESTING = 5` constant (Task 4 uses this for the fill-routing and timeout-guard work). `on_entry` sets `pos.tp1_contracts`/`tp2_contracts`/`tp3_contracts`/`runner_contracts`/`tp3` correctly for `strategy_id=="trend_continuation"`; Task 4 consumes these values when the position actually progresses through fills.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_trade_manager.py` (reuse the file's existing `_feature()`, `_regime()`, `_make_exec()` helpers):

```python
def test_trend_continuation_entry_computes_35_35_30_split_and_tp3_long():
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # stop_distance = |100000 - 98000| = 2000; tp3 = entry + 2000*2.0 = 104000 (long)
    assert pos.tp3 == pytest.approx(104_000.0)
    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 20
    assert pos.runner_contracts == 0
    assert pos.tp1_contracts >= 1 and pos.tp2_contracts >= 1 and pos.tp3_contracts >= 1
    # roughly 35/35/30 of 20 -> 7/7/6
    assert pos.tp1_contracts == 7
    assert pos.tp2_contracts == 7
    assert pos.tp3_contracts == 6


def test_trend_continuation_entry_computes_tp3_short():
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="short", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=102_000.0, tp1=99_000.0, tp2=98_500.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="short", contracts=20, entry_price=100_000.0,
                   stop=102_000.0, tp1=99_000.0, tp2=98_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # stop_distance = |100000 - 102000| = 2000; tp3 = entry - 2000*2.0 = 96000 (short)
    assert pos.tp3 == pytest.approx(96_000.0)
    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 20


def test_trend_continuation_entry_small_position_never_exceeds_total_contracts():
    """Edge case guard: for very small contract counts, tp1+tp2+tp3 must
    never exceed total_contracts even after max(1,...) flooring -- mirrors
    the safety pattern already used in exit_manager.py's compute_scale."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=2, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=2_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 2
    assert pos.tp1_contracts >= 0 and pos.tp2_contracts >= 0 and pos.tp3_contracts >= 0


def test_non_trend_continuation_entry_unaffected_by_new_override():
    """Regression guard: trend_scalp and the default momentum-score path
    must be completely unaffected by the new trend_continuation branch."""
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
    assert pos.tp3_contracts == 0   # unaffected -- must stay at the Position default
    assert pos.tp3 == 0.0           # unaffected -- must stay at the Position default
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_trade_manager.py -k trend_continuation_entry -v`
Expected: FAIL (`pos.tp3`/`pos.tp3_contracts` stay at their Task 2 defaults, 0.0/0, since no code sets them yet — `test_non_trend_continuation_entry_unaffected_by_new_override` should already PASS, since it's a regression guard for behavior that already exists; if it doesn't pass yet, something in the test setup is wrong, fix that first).

- [ ] **Step 3: Add the FSM constant and labels**

In `trade_manager.py`, change:
```python
ENTERED     = 0
TP1_HIT     = 1
TRAILING    = 2
TP2_RESTING = 3
RUNNER      = 4   # runner portion continues trailing after TP2
```
to:
```python
ENTERED     = 0
TP1_HIT     = 1
TRAILING    = 2
TP2_RESTING = 3
RUNNER      = 4   # runner portion continues trailing after TP2
TP3_RESTING = 5   # trend_continuation's fixed 2:1 R:R third level (no runner after this)
```

Change:
```python
_EXIT_LABELS = {
    ENTERED:     "Stop",
    TP1_HIT:     "BE Stop",
    TRAILING:    "Trail Stop",
    TP2_RESTING: "TP2",
    RUNNER:      "Runner Stop",
}
```
to:
```python
_EXIT_LABELS = {
    ENTERED:     "Stop",
    TP1_HIT:     "BE Stop",
    TRAILING:    "Trail Stop",
    TP2_RESTING: "TP2",
    RUNNER:      "Runner Stop",
    TP3_RESTING: "TP3",
}
```

In `main.py`, change:
```python
_FSM_LABELS = {0: "ENTERED", 1: "TP1_HIT", 2: "TRAILING", 3: "TP2_RESTING", 4: "RUNNER"}
```
to:
```python
_FSM_LABELS = {0: "ENTERED", 1: "TP1_HIT", 2: "TRAILING", 3: "TP2_RESTING", 4: "RUNNER", 5: "TP3_RESTING"}
```

- [ ] **Step 4: Add the on_entry override**

In `trade_manager.py`, change:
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

        pos.tp1_contracts    = tp1_ct
        pos.tp2_contracts    = tp2_ct
        pos.runner_contracts = runner_ct
```
to:
```python
        # Determine scale: trend_continuation override (fixed 35/35/30 R:R
        # structure, TP3 fully closes -- see
        # docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md),
        # trend_scalp override (100% TP1, no TP2/runner --
        # see docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md
        # for why the shared MomentumScalingConfig can't express this per-strategy),
        # else adaptive (ExitManager), else legacy 50/50.
        tp3_ct = 0
        if sized.signal.strategy_id == "trend_continuation":
            stop_distance = abs(pos.entry_price - sized.initial_stop)
            tp1_ct = max(1, round(pos.contracts * 0.35))
            tp2_ct = max(1, round(pos.contracts * 0.35))
            if tp1_ct + tp2_ct >= pos.contracts:
                # Edge case: too few contracts to fit tp1+tp2 at their
                # rounded sizes AND still leave at least 1 for tp3.
                # Mirrors exit_manager.py's compute_scale safety pattern.
                tp1_ct = max(1, (pos.contracts - 1) // 2)
                tp2_ct = max(1, pos.contracts - 1 - tp1_ct)
            tp3_ct = pos.contracts - tp1_ct - tp2_ct   # always >= 0 by construction
            runner_ct = 0
            pos.tp3 = (pos.entry_price + stop_distance * 2.0 if direction == "long"
                       else pos.entry_price - stop_distance * 2.0)
            pos.momentum_score_at_entry = 0.0
        elif sized.signal.strategy_id == "trend_scalp":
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

        pos.tp1_contracts    = tp1_ct
        pos.tp2_contracts    = tp2_ct
        pos.runner_contracts = runner_ct
        pos.tp3_contracts    = tp3_ct
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_trade_manager.py -v`
Expected: all tests PASS, including the 4 new ones.

- [ ] **Step 6: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures expected).

- [ ] **Step 7: Commit**

```bash
git add trade_manager.py main.py tests/test_trade_manager.py
git commit -m "feat: TP3_RESTING FSM state + trend_continuation 35/35/30 on_entry sizing

Adds the FSM state trend_continuation's fixed 2:1 R:R structure needs
(no slot existed for a third fixed target -- TP2_RESTING currently only
hands off to the open-ended RUNNER). on_entry now computes a 35/35/30
contract split and pos.tp3 = entry +/- stop_distance*2.0 for
strategy_id=='trend_continuation' only, using the same safe rounding
pattern as exit_manager.py's compute_scale (never lets the sum exceed
total_contracts). Every other strategy_id's on_entry path is unchanged
-- verified by an explicit regression test.

This task only wires up entry-time sizing; the actual TP2->TP3 fill
transition, timeout guard, and fill routing come in the next task.

See docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."
```

---

### Task 4: `trade_manager.py` — TP2→TP3 transition, fill routing, timeout guard, slippage fix

**Files:**
- Modify: `trade_manager.py` (the TP2-crossing check in `update_trail`, the `on_fill` dispatch, a new `_transition_tp2_hit_to_tp3` method, a new `_check_tp3_resting_timeout` method, `update_trail`'s state dispatch, `_close_position`'s slippage reference-price line)
- Test: `tests/test_trade_manager.py`

**Interfaces:**
- Consumes: `TP3_RESTING`, `Position.tp3`/`tp3_contracts`/`tp3_order_id`/`tp3_resting_since` from Tasks 2-3.
- Produces: a fully working `trend_continuation` position lifecycle (`ENTERED → TP1_HIT → TRAILING → TP2_RESTING → TP3_RESTING → closed`). No later task depends on new interfaces from this one — Task 5 (cooldown) only depends on the `"TP3"` exit_reason string, which already exists via `_EXIT_LABELS[TP3_RESTING]` from Task 3.

**Two real gaps found during design that this task must fix (not just the "obvious" new-state wiring):**
1. The existing TP2-crossing check computes `close_ct = pos.tp2_contracts if pos.runner_contracts > 0 else pos.contracts` — for `trend_continuation`, `runner_contracts` is always `0` (there's no runner; the remainder goes to `tp3_contracts` instead), so unmodified this would incorrectly close 100% of the position at TP2 instead of the intended 35%. Must become `close_ct = pos.tp2_contracts if (pos.runner_contracts > 0 or pos.tp3_contracts > 0) else pos.contracts`.
2. `_close_position`'s slippage reference-price line (`expected = pos.tp2 if exit_state == TP2_RESTING else pos.stop`) would silently measure a TP3 close's slippage against `pos.stop` instead of `pos.tp3`, since `TP3_RESTING != TP2_RESTING` falls through to the `else` branch. Must become a three-way check.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_trade_manager.py`:

```python
def test_trend_continuation_full_lifecycle_tp1_tp2_tp3_closes_cleanly():
    """Full lifecycle: on_entry -> TP1 fill -> price crosses TP2 -> TP2 fill
    -> price never needs to cross TP3 explicitly since the TP2 fill itself
    places the TP3 limit order -> TP3 fill. Must end with exactly one final
    close (exit_reason='TP3'), no phantom remainder, no lingering position."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    ledger = MagicMock()
    ledger.record_entry = MagicMock(return_value=99001)
    tm.set_research_ledger(ledger)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    # stop_distance = |100000 - 98000| = 2000 (1R). tp1=1.0R=102000, tp2=1.5R=103000,
    # tp3 (computed fresh by on_entry, not passed in) = 2.0R = 104000 -- all
    # internally consistent with the same 2000-point R used throughout.
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp1_contracts == 7 and pos.tp2_contracts == 7 and pos.tp3_contracts == 6
    assert pos.tp3 == pytest.approx(104_000.0)

    # TP1 fills.
    asyncio.run(tm.on_fill(pos.tp1_order_id, 102_000.0))
    assert pos.fsm_state == 1  # TP1_HIT

    # Price crosses TP2 -- TP2 limit order gets placed (simulated via update_trail).
    asyncio.run(tm.update_trail(103_200.0, features=f))
    assert pos.tp2_order_id is not None
    assert pos.fsm_state == 3  # TP2_RESTING

    # TP2 fills -- must place the TP3 order and move to TP3_RESTING, not RUNNER.
    asyncio.run(tm.on_fill(pos.tp2_order_id, 103_000.0))
    assert pos.fsm_state == 5  # TP3_RESTING
    assert pos.tp3_order_id is not None
    assert pos.contracts == 6  # only the tp3 remainder is left open

    # TP3 fills -- full close.
    asyncio.run(tm.on_fill(pos.tp3_order_id, 104_000.0))

    assert tm.open_position is None
    assert exec_eng.open_position is None
    # 3 TradeStats records total: TP1 partial, TP2 partial, TP3 final close.
    assert pt.record_trade.call_count == 3
    final_stats = pt.record_trade.call_args_list[-1][0][0]
    assert final_stats.exit_reason == "TP3"
    ledger.record_exit.assert_called_once()
    assert ledger.record_exit.call_args.kwargs["exit_reason"] == "TP3"


def test_compression_breakout_tp2_to_runner_unaffected():
    """Regression guard: a compression_breakout-shaped position (no
    strategy_id override applies -- goes through the plain ExitManager or
    legacy path) must still transition TP2_RESTING -> RUNNER exactly as
    before, with tp3_contracts staying 0 and TP3_RESTING never entered."""
    from trade_manager import TradeManager, ENTERED, RUNNER
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=92.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="compression_breakout")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_300.0, tp2=100_600.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp3_contracts == 0   # no trend_continuation override applies

    asyncio.run(tm.on_fill(pos.tp1_order_id, 100_300.0))
    asyncio.run(tm.update_trail(100_700.0, features=f))
    assert pos.fsm_state == 3  # TP2_RESTING
    asyncio.run(tm.on_fill(pos.tp2_order_id, 100_600.0))

    assert pos.fsm_state == RUNNER   # NOT TP3_RESTING
    assert pos.tp3_order_id is None


def test_tp3_resting_timeout_places_protective_stop():
    """Mirrors the existing TP2_RESTING timeout test exactly: if the TP3
    limit order sits unfilled >30s, cancel it and place a protective stop
    for the full remaining position."""
    from trade_manager import TradeManager, TP3_RESTING
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    pos = Position(direction="long", contracts=6, entry_price=100_000.0,
                   stop=101_500.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=TP3_RESTING, opened_at=0.0)
    pos.tp3 = 104_000.0
    pos.tp3_order_id = "tp3-id"
    pos.tp3_resting_since = time.monotonic() - 31.0   # 31s ago -- over the 30s threshold
    tm.open_position = pos

    asyncio.run(tm.update_trail(101_800.0))

    exec_eng.cancel.assert_any_call("tp3-id")
    assert pos.tp3_order_id is None
    assert pos.stop_order_id is not None
    assert exec_eng.place_limit.call_args.args[2] == 6  # stop covers all remaining contracts
```

Check the top of `tests/test_trade_manager.py` for an `import time` — add it if missing (needed for `time.monotonic()` in the timeout test).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_trade_manager.py -k "full_lifecycle or compression_breakout_tp2_to_runner or tp3_resting_timeout" -v`
Expected: FAIL — the lifecycle test fails because TP2 fill still routes to `RUNNER`/closes early (the `close_ct` bug means TP2 currently closes 100% of the position); `_check_tp3_resting_timeout` doesn't exist yet; `test_compression_breakout_tp2_to_runner_unaffected` should already PASS (it's a regression guard for existing behavior) — if it doesn't, fix the test setup before proceeding.

- [ ] **Step 3: Fix the close_ct calculation in the TP2-crossing check**

In `trade_manager.py`, inside `update_trail`, find:
```python
                close_ct = pos.tp2_contracts if pos.runner_contracts > 0 else pos.contracts
```
Change to:
```python
                close_ct = (pos.tp2_contracts if (pos.runner_contracts > 0 or pos.tp3_contracts > 0)
                            else pos.contracts)
```

- [ ] **Step 4: Add the new `_transition_tp2_hit_to_tp3` method**

Add this method to `trade_manager.py` immediately after the existing `_transition_tp2_hit` method (find it with `grep -n "async def _transition_tp2_hit" trade_manager.py` and insert right after that method's closing `logger.info(...)` call and blank line, before the `# ── Trail / breakeven loop` section comment):

```python
    # ── TP2 partial → TP3_RESTING (trend_continuation's fixed 2:1 R:R only) ────

    async def _transition_tp2_hit_to_tp3(self, pos: Position, fill_price: float) -> None:
        """Close tp2_contracts at TP2; place a resting limit order for the
        remaining tp3_contracts at pos.tp3 and enter TP3_RESTING (a fixed
        final target, not an open-ended runner). Only reached when
        pos.tp3_contracts > 0 (currently only trend_continuation's fixed
        2:1 R:R structure) -- every other strategy's TP2 fill continues
        through the unmodified _transition_tp2_hit -> RUNNER path.
        """
        if pos.direction == "long":
            if fill_price > pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()
        else:
            if fill_price < pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()

        tp2_ct   = pos.tp2_contracts
        pnl_per  = (fill_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - fill_price)
        tp2_fees = self._round_trip_fees(pos.entry_price, fill_price, tp2_ct)
        tp2_pnl  = pnl_per * tp2_ct * self._cv - tp2_fees
        pos.cumulative_realized_pnl += tp2_pnl

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = trend_ema = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            trend_ema    = sig.features.trend_ema
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        actual_risk = self._actual_risk(pos)
        r_multiple  = round(tp2_pnl / actual_risk, 2) if actual_risk > 0 else 0.0

        tp2_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp2_ct, pnl=tp2_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=TP2_RESTING, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP2",
            strategy_id=strategy_id, fees=tp2_fees, position_id=pos.position_id,
            trend_ema=trend_ema,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp2_stats)

        tp3_ct                = pos.tp3_contracts
        pos.contracts         = tp3_ct
        pos.tp3_contracts     = 0
        pos.tp2_contracts     = 0
        pos.tp2_order_id      = None
        pos.fsm_state         = TP3_RESTING
        pos.tp3_resting_since = time.monotonic()

        close_dir = "short" if pos.direction == "long" else "long"
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)
            pos.stop_order_id = None

        tp3_id = await self._exec.place_limit(
            close_dir, pos.tp3, tp3_ct,
            reduce_only=True, post_only=True,
        )
        pos.tp3_order_id = tp3_id

        await self._metrics.put({
            "event": "tp2_partial_close_to_tp3", "fsm_state": TP3_RESTING, "ts": time.time(),
            "pnl": tp2_pnl, "contracts_closed": tp2_ct, "tp3_remaining": tp3_ct,
        })
        logger.info(
            "TP2 partial (trend_continuation): %d contracts at %.2f  P&L=%.4f  tp3_remaining=%d resting",
            tp2_ct, fill_price, tp2_pnl, tp3_ct,
        )
```

- [ ] **Step 5: Update the on_fill dispatch**

In `trade_manager.py`, find:
```python
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            if pos.runner_contracts > 0:
                await self._transition_tp2_hit(pos, fill_price)
            else:
                await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)
```
Change to:
```python
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            if pos.tp3_contracts > 0:
                await self._transition_tp2_hit_to_tp3(pos, fill_price)
            elif pos.runner_contracts > 0:
                await self._transition_tp2_hit(pos, fill_price)
            else:
                await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.tp3_order_id and pos.fsm_state == TP3_RESTING:
            await self._close_position(pos, fill_price, TP3_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)
```

- [ ] **Step 6: Add the TP3_RESTING timeout guard**

Add this method to `trade_manager.py` immediately after the existing `_check_tp2_resting_timeout` method:

```python
    async def _check_tp3_resting_timeout(self, pos: Position) -> None:
        """Place a protective stop for ALL remaining contracts when TP3 fill
        is overdue. Mirrors _check_tp2_resting_timeout exactly (30s
        threshold) -- only reached by positions with a genuine fixed TP3
        target (trend_continuation's fixed 2:1 R:R structure), never by
        strategies still using the open-ended RUNNER phase.
        """
        elapsed = time.monotonic() - pos.tp3_resting_since
        if elapsed <= 30.0:
            return
        if pos.stop_order_id is not None:
            return   # stop already placed by a previous timeout cycle — nothing to do
        if pos.tp3_order_id:
            await self._exec.cancel(pos.tp3_order_id)
            pos.tp3_order_id = None
        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        logger.warning(
            "[TP3_RESTING] timeout after %.0fs — TP3 cancelled, stop placed at %.0f for %d contracts",
            elapsed, pos.stop, pos.contracts,
        )
```

- [ ] **Step 7: Wire the timeout guard into update_trail's dispatch**

In `trade_manager.py`, find:
```python
        if pos.fsm_state not in (TRAILING, RUNNER):
            if pos.fsm_state == TP2_RESTING:
                await self._check_tp2_resting_timeout(pos)
            return
```
Change to:
```python
        if pos.fsm_state not in (TRAILING, RUNNER):
            if pos.fsm_state == TP2_RESTING:
                await self._check_tp2_resting_timeout(pos)
            elif pos.fsm_state == TP3_RESTING:
                await self._check_tp3_resting_timeout(pos)
            return
```

- [ ] **Step 8: Fix the slippage reference-price gap in _close_position**

In `trade_manager.py`, find:
```python
            expected = pos.tp2 if exit_state == TP2_RESTING else pos.stop
```
Change to:
```python
            expected = (pos.tp2 if exit_state == TP2_RESTING
                        else pos.tp3 if exit_state == TP3_RESTING
                        else pos.stop)
```

- [ ] **Step 9: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_trade_manager.py -v`
Expected: all tests PASS, including the 3 new ones from this task.

- [ ] **Step 10: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures expected).

- [ ] **Step 11: Commit**

```bash
git add trade_manager.py tests/test_trade_manager.py
git commit -m "feat: TP2->TP3 transition, fill routing, timeout guard for trend_continuation

Completes the fixed 2:1 R:R lifecycle: a TP2 fill on a position with
tp3_contracts > 0 now places a third limit order at pos.tp3 and enters
TP3_RESTING (mirrors TP2_RESTING's timeout-guard pattern exactly)
instead of handing off to the open-ended RUNNER. A TP3 fill fully
closes the position via the existing _close_position path (same
full-close mechanism already proven correct for trend_scalp's deploy
today).

Also fixes two real gaps found during design, not just the new-state
wiring: (1) the existing TP2-crossing close_ct calculation defaulted to
100% of the position when runner_contracts==0, which is trend_continuation's
normal case now (the remainder goes to tp3_contracts, not runner_contracts)
-- would have silently closed the whole position at TP2 instead of 35%.
(2) _close_position's slippage reference price fell through to pos.stop
for a TP3 exit instead of pos.tp3.

Every other strategy_id's path through this shared code is unchanged --
verified by an explicit compression_breakout regression test proving
TP2_RESTING -> RUNNER still works exactly as before.

See docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."
```

---

### Task 5: Post-win cooldown (`signal_engine.py` + `main.py`)

**Files:**
- Modify: `signal_engine.py` (new `_win_cooldown_until`, `record_full_win()`, and a gate check in `evaluate()`)
- Modify: `main.py` (new `_is_full_win()` helper, called alongside the existing `_is_full_stop()` check)
- Test: `tests/test_signal.py`, `tests/test_main.py`

**Interfaces:**
- Consumes: `TradeStats.exit_reason == "TP3"` (produced by Task 4's `_close_position` calls via `_EXIT_LABELS[TP3_RESTING]`).
- Produces: no interface other tasks depend on — this is the final task in the plan.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_signal.py` (check the file's existing `_make_config()`/`_router()` helpers and reuse them):

```python
def test_post_win_cooldown_rejects_and_is_distinct_from_post_stop_cooldown():
    engine = SignalEngine(_make_config())
    engine.record_full_win()

    diag_queue = MagicMock()
    engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)

    logged = diag_queue.put_nowait.call_args[0][0]
    assert logged["stage"] == "post_win_cooldown"
    assert "post_win_cooldown" in logged["reason"]
    assert "post_stop_cooldown" not in logged["reason"]


def test_post_win_cooldown_does_not_trigger_post_stop_cooldown_state():
    """The two cooldowns must be tracked completely independently -- setting
    one must never affect the other's deadline."""
    engine = SignalEngine(_make_config())
    engine.record_full_win()
    assert engine._stop_cooldown_until == 0.0   # untouched by record_full_win()


def test_post_stop_cooldown_does_not_trigger_post_win_cooldown_state():
    engine = SignalEngine(_make_config())
    engine.record_stop_loss()
    assert engine._win_cooldown_until == 0.0   # untouched by record_stop_loss()


def test_post_win_cooldown_expires_after_10_minutes():
    import time as time_module
    engine = SignalEngine(_make_config())
    engine.record_full_win()
    # Simulate the deadline having already passed.
    engine._win_cooldown_until = time_module.monotonic() - 1.0

    diag_queue = MagicMock()
    result = engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)
    # Should NOT be rejected for post_win_cooldown once expired (may still
    # be None/rejected for an unrelated reason depending on _router()'s
    # default features -- only assert the specific cooldown reason is gone).
    if diag_queue.put_nowait.called:
        logged = diag_queue.put_nowait.call_args[0][0]
        assert logged.get("stage") != "post_win_cooldown"
```

Add to `tests/test_main.py` (reuse the existing `_import_main()` helper and the `_trade()` helper already used by `test_full_stop_triggers_cooldown` etc.):

```python
def test_full_win_triggers_cooldown():
    """A full TP3 close (exit_reason='TP3', positive pnl) qualifies."""
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP3", 45.0)) is True


def test_tp1_partial_does_not_trigger_win_cooldown():
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP1", 30.0)) is False


def test_negative_pnl_tp3_does_not_trigger_win_cooldown():
    """Defensive: TP3 is a profit target, but guard against a hypothetical
    negative-pnl TP3 record (e.g. from a data anomaly) still not
    triggering a WIN cooldown -- belt and suspenders, mirrors _is_full_stop's
    own defensive pnl-sign check."""
    m = _import_main()
    assert m._is_full_win(_trade(0, "TP3", -5.0)) is False


def test_full_stop_does_not_trigger_win_cooldown():
    m = _import_main()
    assert m._is_full_win(_trade(0, "Stop", -52.0)) is False
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m pytest tests/test_signal.py -k post_win_cooldown -v tests/test_main.py -k full_win`
Expected: FAIL — `record_full_win`, `_win_cooldown_until`, `_is_full_win` don't exist yet.

- [ ] **Step 3: Implement in signal_engine.py**

Find:
```python
_POST_STOP_COOLDOWN_S  = 25 * 60   # 25 minutes after a full -1R stop (fsm_exit_state=ENTERED)
```
Add directly after it:
```python
_POST_WIN_COOLDOWN_S   = 10 * 60   # 10 minutes after a full TP3 win (trend_continuation's fixed 2:1 R:R close)
```

Find the `__init__` line `self._stop_cooldown_until: float = 0.0   # monotonic deadline for post-stop cooldown` and add directly after it:
```python
        self._win_cooldown_until: float = 0.0    # monotonic deadline for post-win cooldown
```

Find the `record_stop_loss` method and add a new method directly after it:
```python
    def record_full_win(self) -> None:
        """Start 10-minute cooldown after a full TP3 win (trend_continuation's
        fixed 2:1 R:R structure closing the entire position at its final
        target). Tracked completely independently from the post-stop
        cooldown -- a win and a loss mean very different things
        operationally and must never be conflated in diagnostics.
        """
        self._win_cooldown_until = time.monotonic() + _POST_WIN_COOLDOWN_S
        logger.info("[COOLDOWN] Post-win cooldown active for %dm", _POST_WIN_COOLDOWN_S // 60)
```

Find:
```python
        # Post-stop cooldown: 25 minutes after a full -1R stop
        if time.monotonic() < self._stop_cooldown_until:
            remaining_m = (self._stop_cooldown_until - time.monotonic()) / 60
            reject(f"post_stop_cooldown_{remaining_m:.0f}m", "post_stop_cooldown")
            return None
```
Add directly after it:
```python

        # Post-win cooldown: 10 minutes after a full TP3 win
        if time.monotonic() < self._win_cooldown_until:
            remaining_m = (self._win_cooldown_until - time.monotonic()) / 60
            reject(f"post_win_cooldown_{remaining_m:.0f}m", "post_win_cooldown")
            return None
```

- [ ] **Step 4: Implement in main.py**

Find the `_is_full_stop` function and add a new function directly after it:
```python
def _is_full_win(trade) -> bool:
    """True only for a full TP3 close (trend_continuation's fixed 2:1 R:R
    structure) -- triggers the post-win cooldown. No strategy_id check
    needed: only trend_continuation positions ever produce a "TP3"
    exit_reason, the same way _is_full_stop needs no strategy check today.
    """
    return (
        getattr(trade, "exit_reason", "") == "TP3"
        and getattr(trade, "pnl", 0.0) > 0.0
    )
```

Find:
```python
                    if _is_full_stop(latest):
                        signal_engine.record_stop_loss()
```
Add directly after it:
```python
                    if _is_full_win(latest):
                        signal_engine.record_full_win()
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m pytest tests/test_signal.py tests/test_main.py -v`
Expected: all tests PASS, including the new ones.

- [ ] **Step 6: Run the full test suite**

Run: `python3 -m pytest -q`
Expected: no new failures versus baseline (2 pre-existing, unrelated failures expected).

- [ ] **Step 7: Commit**

```bash
git add signal_engine.py main.py tests/test_signal.py tests/test_main.py
git commit -m "feat: add 10-minute post-win cooldown after a full TP3 close

Mirrors the existing 25-minute post-stop cooldown structurally exactly
(_win_cooldown_until, record_full_win(), a gate in evaluate()) but
triggered by exit_reason=='TP3' && pnl>0 instead of a full stop-loss.
Tracked completely independently -- a distinct post_win_cooldown
rejection reason, never conflated with post_stop_cooldown in
diagnostics, verified by explicit tests that setting one cooldown does
not touch the other's deadline.

This completes the trend_continuation fixed 2:1 R:R restructure -- see
docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md."
```

---

## Final step (not a task — do after Task 5 is committed)

Restart the live bot (graceful SIGTERM, confirm no open position first, relaunch) so the new fixed 2:1 R:R structure takes effect for `trend_continuation`'s next entry. Confirm via the dashboard that the bot starts cleanly and that `trend_continuation` positions now show `tp3_contracts > 0` and a real `tp3` price once a position opens.

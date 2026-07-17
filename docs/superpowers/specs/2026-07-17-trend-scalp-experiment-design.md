# Trend-Scalp Experiment (Wide-Stop, Quick-Target) — Design

**Date:** 2026-07-17
**Status:** Approved for implementation planning

## Context

`tools/ohlcv_backtest.py`'s stop×target grid sweep (this session) found a
configuration with genuinely positive fee-adjusted PnL on 26 days of real
historical OHLCV: a stop distance of ~17-19× ATR (much wider than
`trend_continuation.py`'s current 1.0×), paired with a target ~0.17-0.19×
of that new stop. Under the most conservative validation run (tail-exclusion
large enough that unresolved trades ≈ 0), results were: win rate 88-94%,
avg R +0.06 to +0.10 (gross), total fee-adjusted PnL +$1,600 to +$2,530 on
n≈590-972 — the first backtested-profitable configuration found in this
project, and one that held up (strengthened, in fact) under progressively
stricter methodology.

**Two real accounting bugs were found and fixed during the sweep** (both
committed): fee/risk mismatch from integer-floored contracts diverging from
the fixed $50 reference risk assumed by gross PnL; differential survivorship
bias between stop distances (wider stops silently lose more late-dataset
candidates to "never resolved," making different sweep rows non-comparable)
— fixed with a uniform `tail_exclusion_bars` parameter.

**The result is not out-of-sample validated, and cannot be with the data
available.** ~150+ (stop_mult, target_mult) combinations were searched
against the same 26-day window with no true holdout — confirmed not
achievable, since resolving a trade at these stop distances needs
2,500-3,800 bars of runway out of only 6,318 total. This is a promising,
mechanistically-explained hypothesis, not a proven edge. It must be treated
that way in how it's deployed.

**Unit translation correction:** the sweep's `target_mult` was relative to
the *swept* stop distance, not raw ATR. Production's `tp1_atr_mult` is a
direct ATR multiple, independent of `stop_mult`. The correct translation of
stop_mult≈18, target_mult≈0.18 is **stop_mult=18.0, tp1_atr_mult≈3.24**
(18 × 0.18) — not 0.18.

## Goal

Deploy this hypothesis to live paper trading as an explicit, isolated,
honestly-labeled experiment — not a claimed fix — so real forward data
(which the search never touched) can validate or refute it.

## Why a new strategy, not a change to `trend_continuation.py`

1. `trend_continuation.py`'s existing tuning (TP1@0.75× ATR, `_SCORE_THRESHOLD=80`,
   etc.) is itself separately validated work; mutating it in place would
   destroy the ability to reason about either configuration independently.
2. The backtest only ever tested **one stop, one target, nothing else** —
   no TP2, no breakeven, no momentum-based partial scaling (explicitly out
   of scope in the backtester's own design spec). Deploying this geometry
   through the existing multi-stage exit machinery would introduce a second,
   *also untested* assumption (that TP2/runner scale proportionally) on top
   of the one already being forward-tested. A new strategy lets live
   behavior match exactly what was validated.
3. `performance_tracker` already groups by `strategy_id` — a new,
   distinctly-named strategy gets a clean, unambiguous forward read for
   free, with zero new monitoring code.

## Components

### `trend_scalp.py` (new)
Mirrors `trend_continuation.py`'s structure. Entry logic:
```
_STOP_MULT      = 18.0    # x ATR -- from the sweep's validated neighborhood
_TP1_ATR_MULT   = 3.24    # = stop_mult(18.0) * target_mult(0.18) from the sweep
_TP2_ATR_MULT   = 3.24    # same as TP1 -- irrelevant once trade_manager forces
                          # tp2_pct=0.0 for this strategy_id (see below); set
                          # equal to TP1 only so the field is never a smaller,
                          # confusing "TP2 before TP1" value if ever inspected.
_CONFIDENCE     = 70.0    # fixed; below trend_continuation's typical 80-95 so
                          # routing ties go to the more-scored existing strategy
```
Gates: `_MIN_BANDWIDTH_PCT`, `_MIN_ATR_PCT`, `_MIN_VOLUME_PCT` imported
directly from `trend_continuation.py` — never a second copy. Direction:
`"long" if features.mark_price > features.trend_ema else "short"`. No OFI
or aggression gate (the backtest never had this data either — see the
original backtester design spec's data-availability findings).

`strategy_id = "trend_scalp"`.

### `trade_manager.py` (small, targeted modification)
Wherever `momentum_score`/scaling percentages are currently looked up from
`MomentumScalingConfig` for a newly-entered position, add: if
`sig.strategy_id == "trend_scalp"`, set `tp1_pct = 1.0`, `tp2_pct = 0.0`
directly, skipping the momentum-score-based lookup entirely. This is the
only way live behavior reproduces "100% of the position exits at the single
backtested target" — the shared `MomentumScalingConfig` cannot express this
per-strategy without either modifying it (which would also change
`trend_continuation`'s behavior) or leaving an unbounded, untested runner on
this strategy's positions.

Breakeven and adaptive trail need no changes: at this geometry, breakeven's
0.30R trigger (5.4× ATR) sits further out than the target (3.24× ATR), so
it mechanically never activates for `trend_scalp` positions — verified by
direct calculation, not assumed.

### `main.py` (registration)
```python
from trend_scalp import TrendScalpStrategy
...
trend_scalp_strategy = TrendScalpStrategy()
strategy_router      = StrategyRouter([compression_strategy, trend_strategy, trend_scalp_strategy])
```

## Data flow

```
FeatureSnapshot (bandwidth_pct, atr_pct, volume_pct, atr_14, trend_ema, mark_price)
  --> TrendScalpStrategy.analyse()
        gates pass? --> direction from trend_ema sign --> StrategyResult
                        (strategy_id="trend_scalp", stop_distance=atr*18,
                         tp1_atr_mult=3.24, tp2_atr_mult=3.24, confidence=70.0)
  --> StrategyRouter (existing, unchanged): picks max-confidence candidate
      when multiple strategies fire the same bar
  --> TradeManager.on_entry(): strategy_id=="trend_scalp" --> tp1_pct=1.0, tp2_pct=0.0
  --> existing exit machinery (stop/TP1 orders, fee accounting, position
      tracking) -- entirely unchanged, strategy-agnostic
  --> performance_tracker.per_strategy_summaries() -- already groups by
      strategy_id, no new monitoring code needed
```

## Explicitly out of scope

- Any change to `trend_continuation.py`, `compression_breakout.py`, or
  `MomentumScalingConfig`'s existing bands.
- OFI/aggression gates for `trend_scalp` (unavailable historically, matches
  the original backtester's own constraint — not introduced here).
- Claiming this is validated. Code comments, commit messages, and any
  future report on this strategy's performance must describe it as an
  unproven, monitored hypothesis until real forward data says otherwise.
- Real capital. Paper trading only, per existing project constraints.

## Error handling

- `TrendScalpStrategy.analyse()` returns `None` (no signal) if gates fail —
  identical failure-mode convention to every existing strategy.
- If `trend_ema` is `0.0` (feature not yet warmed up — see
  `feature_store.py`'s seeding), direction cannot be determined safely;
  treat as gate failure (return `None`) rather than defaulting to an
  arbitrary direction.
- The `trade_manager.py` strategy_id check must have a safe default (any
  other/unknown `strategy_id` continues using the existing momentum-score
  lookup, unchanged) — this is an additive special case, not a replacement
  of the existing path.

## Testing

- `trend_scalp.py`: unit tests mirroring `trend_continuation.py`'s existing
  test structure — gate-failure cases (each of the three gates individually
  failing), direction assignment for both long and short (`mark_price` above
  vs. below `trend_ema`), the zero-`trend_ema` safe-default case, confirmed
  `stop_distance`/`tp1_atr_mult`/`tp2_atr_mult`/`confidence` values on a
  passing signal.
- `trade_manager.py`: a test confirming a `trend_scalp` entry gets
  `tp1_pct=1.0`/`tp2_pct=0.0` regardless of computed momentum score, and a
  regression test confirming `trend_continuation`/`compression_breakout`
  entries are completely unaffected (still use the existing momentum-score
  lookup) — this is the most important regression guard in this whole plan,
  since a mistake here would silently change existing, already-validated
  strategy behavior.
- `main.py`: confirm `TrendScalpStrategy` is constructed and passed to
  `StrategyRouter` alongside the existing two (a lightweight wiring check,
  not a new behavioral test — the router itself is unchanged and separately
  tested).
- Full existing test suite must remain green — this is the actual
  regression bar, given `trade_manager.py`'s entry path is genuinely shared
  production code.

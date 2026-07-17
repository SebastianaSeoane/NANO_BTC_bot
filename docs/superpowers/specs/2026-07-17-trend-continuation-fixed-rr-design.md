# Trend-Continuation Fixed 2:1 R:R Restructure — Design

**Date:** 2026-07-17
**Status:** Approved for implementation planning

## Context

`trend_continuation.py`'s current exit structure is momentum-adaptive:
`tp1_atr_mult=0.75`, `tp2_atr_mult=3.0`, with `MomentumScalingConfig` splitting
the position into TP1/TP2/runner percentages based on a computed momentum
score (weak: 50/30/20, medium: 30/30/40, strong: 20/20/60), and the runner
portion trailing indefinitely with no fixed target.

This session found that structure's TP1 (0.75R) requires a ~57.1% win rate
to break even, against the strategy's actual ~46% win rate — a real,
identified driver of the strategy's negative expectancy all session. A
disciplined 2:1 reward:risk target only requires ~33.3% win rate to break
even, comfortably below what's already being achieved.

**Decided design** (after discussion): replace the current structure with
three FIXED price levels at 1.0R, 1.5R, and 2.0R (R = stop distance),
splitting the position 35%/35%/30% across them, with the 2.0R level (TP3)
fully closing the position — no runner, no open-ended trailing — followed
by a 10-minute cooldown before new signals are considered. This applies
ONLY to `trend_continuation.py`; `trend_scalp.py` (deployed earlier today,
its own distinct single-target design) and `compression_breakout.py` are
untouched.

**Why remove the runner entirely, not just tighten it:** there is zero
evidence in this project's data (live trades, the OHLCV backtest, the
trend_ema signal) that this strategy's edge includes a fat-tail /
runaway-trend component. Every signal found has been small and consistent,
not "occasionally huge." The runner mechanism bets on an upside pattern
never actually observed. `exit_manager.py` already tracks `pnl_given_back`
(peak-to-final drawdown) as a metric — evidence this was already a
recognized pain point, not a new concern being invented here. If real
forward data eventually shows genuine fat-tail behavior for certain setups,
that's the moment to reintroduce a small, evidence-backed runner — not
before.

## Goal

Replace `trend_continuation`'s exit structure with the fixed 1.0R/1.5R/2.0R,
35/35/30, full-close-at-TP3, 10-minute-cooldown design described above,
touching only what's needed and leaving `trend_scalp`/`compression_breakout`
completely unaffected.

## Components

### `trend_continuation.py` (values changed, structure unchanged)
`tp1_atr_mult`: 0.75 → 1.0. `tp2_atr_mult`: 3.0 → 1.5. Since
`TREND_REGIME.stop_mult = 1.0`, stop_distance = raw ATR, so these ATR
multiples equal 1.0R and 1.5R directly. No third field is added here (see
`trade_manager.py` below for why TP3 doesn't need a `StrategyResult` field).
Comment updated to explain this is a fixed 2:1 R:R structure, not a
momentum-adaptive one, and to reference this spec.

### `models.py` (new Position fields, purely additive)
```python
tp3: float = 0.0
tp3_order_id: str | None = None
tp3_contracts: int = 0
```
Not repurposing `runner_contracts` — that field still means "open-ended
trail, no fixed target" for `compression_breakout`, which is untouched.
`tp3_contracts > 0` is the signal (checked in `trade_manager.py`) that a
position has a real third level, vs. `tp3_contracts == 0` for every other
strategy meaning "no TP3, use existing runner behavior."

### `trade_manager.py` (the bulk of the work)

**New FSM state:** `TP3_RESTING = 5`, added to `_FSM_LABELS` as
`5: "TP3_RESTING"` and to the exit-reason mapping as `TP3_RESTING: "TP3"`
(mirrors the existing `TP2_RESTING: "TP2"` entry exactly).

**`on_entry` override** (strategy_id-scoped, same pattern as today's
`trend_scalp` override): when `sized.signal.strategy_id ==
"trend_continuation"`, compute the 35/35/30 contract split directly
(bypassing `compute_scale()`/`momentum_score()` for this strategy only —
every other strategy_id's path is completely unchanged), and set
`pos.tp3 = pos.entry_price + stop_distance * 2.0` (long) or `- stop_distance
* 2.0` (short), where `stop_distance = abs(pos.entry_price -
sized.initial_stop)` — computed directly, no new `StrategyResult` field
needed, keeping this change contained to `trade_manager.py` exactly like
the `trend_scalp` override was.

**TP2-crossing check extended** (currently in `update_trail`, the block
that fires when `mark_price` crosses `pos.tp2` while `TRAILING`): after
placing the TP2 limit order and transitioning to `TP2_RESTING` as today,
if `pos.tp3_contracts > 0`, the eventual TP2 fill (`_transition_tp2_hit`)
must place a THIRD limit order at `pos.tp3` for the remaining contracts and
transition to `TP3_RESTING`, instead of the current unconditional handoff
to `RUNNER`. If `pos.tp3_contracts == 0` (every other strategy), the
existing RUNNER handoff is completely unchanged.

**`TP3_RESTING` timeout guard**: a new `_check_tp3_resting_timeout`,
structurally identical to the existing `_check_tp2_resting_timeout` (same
30-second threshold, same "place a protective stop for all remaining
contracts if the limit order hasn't filled" behavior) — called from the
same place in `update_trail` that already dispatches the TP2 one.

**`on_fill` handling**: a new branch, `elif order_id == pos.tp3_order_id
and pos.fsm_state == TP3_RESTING`, closing via `await
self._close_position(pos, fill_price, TP3_RESTING)` — no
`exit_reason_override` needed, since `_EXIT_LABELS[TP3_RESTING] = "TP3"`
handles that automatically, exactly like the existing TP2 fill branch.

**Breakeven and adaptive trail: no code changes.** Verified by direct
calculation, not assumed: breakeven's 0.30R trigger fires *before* the new
TP1 (1.0R) on most winning trades now — this is complementary downside
protection stacking on top of the fixed targets, not a conflicting
mechanism. The adaptive trail between TP1→TP2 and (new) TP2→TP3 is
unchanged — it's pure stop-ratcheting protection between fixed levels, not
the open-ended speculative runner phase being removed. Only the phase
*after* the last fixed target (previously unbounded RUNNER, now nothing —
the position is fully closed at TP3) is what's being eliminated.

### `signal_engine.py` + `main.py` (new post-win cooldown)
Structurally identical to the existing 25-minute post-stop cooldown:
- `signal_engine.py`: `_win_cooldown_until: float = 0.0`, a
  `record_full_win()` method (mirrors `record_stop_loss()` exactly, using a
  10-minute deadline instead of 25), and a gate check in `evaluate()`
  parallel to the existing `post_stop_cooldown` rejection (a new
  `post_win_cooldown` stage/reason string, distinct from
  `post_stop_cooldown` so the funnel/diagnostics can tell them apart).
- `main.py`: a new `_is_full_win(trade)` helper mirroring `_is_full_stop`
  exactly (checks `exit_reason == "TP3"` and `pnl > 0` — no `strategy_id`
  check needed, since only `trend_continuation` positions will ever produce
  a `"TP3"` exit_reason, the same way `_is_full_stop` needs no strategy
  check today), called from the same `signal_task()` block that already
  calls `_is_full_stop`.

## Explicitly out of scope

- Any change to `trend_scalp.py` or `compression_breakout.py`.
- Any change to `MomentumScalingConfig`'s existing bands (still used by
  `compression_breakout`, untouched).
- Any change to breakeven or adaptive-trail logic itself — both are reused
  as-is, verified compatible by direct calculation, not modified.
- Re-tuning the 35/35/30 split or the 1.0/1.5/2.0 R levels based on
  backtested optimization — these are the user's explicitly decided values,
  not a search target. (Unlike the `trend_scalp` deployment, this is not
  framed as an unproven backtested hypothesis — it's a structural fix to a
  previously-identified, well-understood mathematical problem: the old
  structure required a higher win rate than the strategy achieves. Real
  forward data is still what ultimately validates it, but the reasoning
  behind it doesn't rest on an in-sample parameter search the way
  `trend_scalp` did.)

## Data flow

```
TrendContinuationStrategy.analyse() -- tp1_atr_mult=1.0, tp2_atr_mult=1.5 (unchanged structure)
  --> TradeManager.on_entry(): strategy_id=="trend_continuation"
        --> 35/35/30 contract split (bypasses compute_scale/momentum_score)
        --> pos.tp3 = entry +/- stop_distance*2.0
  --> price crosses tp1 (existing) --> TP1_HIT --> TRAILING (existing, unchanged)
  --> price crosses tp2 (existing check, extended) --> places TP2 limit --> TP2_RESTING
  --> TP2 fills --> _transition_tp2_hit: pos.tp3_contracts > 0
        --> places TP3 limit order --> TP3_RESTING (NEW, instead of RUNNER)
  --> TP3 fills --> _close_position(pos, fill_price, TP3_RESTING)
        --> exit_reason="TP3" (via _EXIT_LABELS) --> full close, one PnL record,
            one ledger exit row (reusing the exact _close_position path
            proven correct for trend_scalp's full-close fix today)
  --> main.py's signal_task() detects the closed trade, _is_full_win() true
        --> signal_engine.record_full_win() --> 10-min post_win_cooldown gate
```

## Error handling

- `TP3_RESTING` timeout guard mirrors `TP2_RESTING`'s exactly: if the TP3
  limit order sits unfilled >30s, cancel it and place a protective stop for
  all remaining contracts, same as today's TP2 behavior.
- If `pos.tp3_contracts == 0` (every strategy except `trend_continuation`),
  every new branch (`TP3_RESTING` transition, timeout guard, on_fill
  handling) is simply never reached — this must be verified by an explicit
  regression test, not assumed, the same way the `trend_scalp` override's
  regression test proved `trend_continuation`/`compression_breakout` were
  unaffected.
- The new `post_win_cooldown` gate must be a genuinely separate reason
  string from `post_stop_cooldown` in signal_engine's rejection funnel, so
  diagnostics can distinguish "just won, cooling down" from "just got
  stopped out, cooling down" — these mean very different things
  operationally and must not be conflated in the data.

## Testing

- `trend_continuation.py`: update the existing `tp1_atr_mult`/`tp2_atr_mult`
  assertions in `tests/test_trend_continuation.py` to the new values (1.0,
  1.5); confirm no other test in that file depends on the old values.
- `models.py`: no dedicated test needed beyond what exercises the new
  fields through `trade_manager.py`'s tests (dataclass field additions with
  defaults don't need isolated tests per this project's existing
  conventions — e.g. `trend_ema`/`position_id` were added the same way
  earlier today without dedicated model-level tests).
- `trade_manager.py` (the real test surface, mirroring the rigor applied to
  `trend_scalp` today):
  - `on_entry` with a `trend_continuation` signal produces the 35/35/30
    split and a correctly-computed `pos.tp3` price for both long and short.
  - Full lifecycle test: `on_entry` → simulate TP1 fill → simulate TP2 fill
    → simulate TP3 fill, asserting: exactly one `record_trade` call (for
    the whole position, not per-leg double-counting — though note TP1 and
    TP2 DO each get their own partial `TradeStats` record today, same as
    the existing TP1/TP2 behavior for other strategies; only TP3's final
    close must avoid double-recording, matching how `trend_scalp`'s fix
    prevented double-recording on ITS single-target full close), correct
    `exit_reason="TP3"` on the final record, `tm.open_position is None`
    after TP3 fills, no phantom remainder (reuse the exact
    `raw_remaining <= 0` pattern already proven for `trend_scalp` — TP3
    consuming 100% of what's left after TP1+TP2 is structurally the same
    "this fill closed everything" case).
  - Regression test: a `compression_breakout`-strategy_id position must be
    completely unaffected — still transitions `TP2_RESTING → RUNNER` with
    open-ended trailing, `pos.tp3_contracts` stays 0, no `TP3_RESTING`
    state ever entered. This is the single most important regression guard
    in this plan, exactly as it was for `trend_scalp`.
  - `TP3_RESTING` timeout guard test, mirroring the existing
    `test_...tp2_resting_timeout...`-style test already in the suite.
- `signal_engine.py`: `record_full_win()` sets a 10-minute deadline;
  `evaluate()` rejects with a distinct `post_win_cooldown` reason (not
  `post_stop_cooldown`) while the deadline hasn't passed; a test confirming
  `post_win_cooldown` and `post_stop_cooldown` are independently trackable
  (e.g. one active doesn't clear or get confused with the other).
- `main.py`: `_is_full_win()` returns `True` only for `exit_reason=="TP3"`
  and `pnl > 0`, mirroring the existing `_is_full_stop` test style exactly
  (including a check that a losing TP3-adjacent exit, if that's even
  possible given TP3 is a profit target, does NOT trigger it — belt and
  suspenders).
- Full existing test suite must remain green throughout — `trade_manager.py`
  and `signal_engine.py` are shared, already-live production code governing
  `trend_scalp` and `compression_breakout` too.

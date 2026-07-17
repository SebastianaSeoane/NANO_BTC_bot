# Threshold-Sweep Backtester (Phase 1) — Design

**Date:** 2026-07-16
**Status:** Approved for implementation planning

## Context

Today's session found that `trend_continuation`'s entry logic is the primary
lever on outcome — 100% of positions that reach TP1 win, 100% that never
reach it lose — and that the strategy overall is unprofitable
(-$1,003 / 35 positions / 22.9% win rate, fee-adjusted). Separately, a
review of freqtrade surfaced that mature trading platforms treat a real
historical backtester as foundational, not optional — something this
project doesn't have. `exit_sim/exit_simulator.py` can only test alternate
*exit* rules on trades that already happened; it has no way to test whether
a different *entry* threshold would have changed anything.

Investigation for this spec found:
- No raw historical candle series is persisted anywhere in this system —
  only an ephemeral in-memory rolling window, checkpointed on shutdown (and
  no checkpoint currently exists on disk).
- `logs/diagnostics.jsonl` (13M+ records, spanning weeks) logs the computed
  feature values (bandwidth/ATR/volume percentile, OFI, aggression) for
  every single evaluation, accepted or rejected — but does NOT log
  `mark_price`, so no forward price path can be reconstructed for any
  already-logged rejected bar.
- `tools/strategy_backtest.py` already exists, already reads
  `diagnostics.jsonl`, and already has `trend_continuation`'s gate logic
  reimplemented — but with hardcoded threshold constants and no sweep
  capability (it only checks the CURRENT thresholds, once).

Given this, a true freqtrade-style backtester (fetch raw OHLCV, recompute
every indicator, simulate full outcomes) is not achievable today without a
large new data-fetching subsystem, of uncertain value given BIT's limited
history as a monthly-rolled dated future. A much smaller, immediately
achievable tool answers a real question with data that already exists.

## Goal (Phase 1 — this spec)

1. Generalize `tools/strategy_backtest.py so `trend_continuation`'s entry
   thresholds are parameters, not hardcoded constants, sourced from
   `trend_continuation.py` itself (never duplicated — see the
   `_SCORE_THRESHOLD` incident from earlier today, where an unsynced
   duplicate threshold value caused confusion).
2. Add a threshold-sweep mode: for one parameter at a time, hold all others
   at production values, recompute acceptance across all logged history at
   each candidate value, and report the frequency delta.
3. Add `mark_price` to what `signal_engine.py` logs per evaluation — a
   pure logging addition (one more field recorded; changes nothing about
   which trades are taken) — so outcome simulation (Phase 2, NOT built
   here) becomes possible once enough new data accumulates under it.

## Explicitly out of scope for Phase 1

- Simulating the outcome (PnL, stop/TP1/TP2 result) of a hypothetically-
  accepted rejected bar. This requires `mark_price` history that doesn't
  exist yet for any already-logged record. Phase 2, once data exists.
- `compression_breakout` — suspended, no reason to threshold-sweep a
  disabled strategy.
- Fetching raw OHLCV from Coinbase, or any new data-fetching subsystem.
- Any change to production entry/exit decision logic. `signal_engine.py`'s
  change is additive-only to a logging dict; it does not alter control
  flow, does not change any accept/reject decision, and is not a strategy
  change.

## Components

### `signal_engine.py`
Add one key to the existing `_base` dict built in `evaluate()`:
`"mark_price": f.mark_price`. `FeatureSnapshot.mark_price` already exists
on every feature snapshot; this only adds it to what gets logged. No other
line in this file changes.

### `tools/strategy_backtest.py`
- `_would_trend_fire(rec: dict, thresholds: dict) -> bool` — same logic,
  now reads gate values from a `thresholds` dict instead of inline
  literals. Default thresholds are imported directly from
  `trend_continuation.py` (`_MIN_BANDWIDTH_PCT`, `_MIN_ATR_PCT`,
  `_MIN_VOLUME_PCT`, `_MIN_AGGRESSION`, `_SCORE_THRESHOLD`) so the tool can
  never silently drift out of sync with production values again.
- `sweep_threshold(param_name: str, candidate_values: list[float], records: list[dict]) -> dict`
  — for each candidate value, recomputes acceptance across all eligible
  records (same eligibility filter the tool already uses: excludes
  `stale_data`/`open_position`/`cooldown`/`post_stop_cooldown` stages),
  holding every other threshold at its current production value. Returns
  `{candidate_value: {"accepted": int, "total_eligible": int, "rate_pct": float}}`.
- New CLI flag: `--sweep PARAM VALUES` where `PARAM` is exactly one of the
  five `thresholds` dict keys — `min_bandwidth_pct`, `min_atr_pct`,
  `min_volume_pct`, `min_aggression`, `score_threshold` — and `VALUES` is a
  comma-separated list, e.g.
  `python tools/strategy_backtest.py --sweep min_bandwidth_pct 30,35,40,45,50`.
  `PARAM` must exactly match a `thresholds` dict key (no separate CLI-name
  mapping layer) so there is only one name for each threshold anywhere in
  the tool. Without `--sweep`, the tool's existing default behavior
  (current-threshold coverage report) is unchanged.
- Output: a comparison table — current threshold's acceptance rate, then
  each candidate's rate and the delta, printed in the same plain-text style
  the tool already uses.

## Data flow

```
logs/diagnostics.jsonl (13M+ records, growing)
  --> filter to eligible records (existing stage-exclusion logic, unchanged)
  --> for each candidate value of the swept parameter:
        recompute _would_trend_fire(rec, thresholds={param: candidate, rest: current})
        count accepted / total_eligible
  --> print comparison table: current rate vs. each candidate's rate + delta
```

`mark_price` logging is an independent stream: it starts accumulating the
moment `signal_engine.py`'s change deploys, is not read by anything in
Phase 1, and is not connected to the sweep tool's output in any way.

## Error handling

- Malformed/partial JSON lines: skip silently — matches the tool's
  existing `except json.JSONDecodeError: continue`, unchanged.
- Records predating `atr_pct` in the log: keep the tool's existing
  fallback heuristic (`bw_pct > 50 else 20.0`) verbatim — not part of this
  change, don't touch it.
- Records predating `mark_price`: `rec.get("mark_price")` returns `None`.
  Not read anywhere in Phase 1. Note for whoever builds Phase 2: filter
  these out explicitly rather than assume the field exists.

## Testing

- `_would_trend_fire` with an explicit `thresholds` override: a record
  that fails at the current bandwidth threshold must pass when a looser
  candidate value is substituted, and vice versa.
- `sweep_threshold` against a small synthetic record set (3-5 hand-built
  records with known feature values) with hand-computed expected
  accept counts at 2-3 candidate values, confirming the sweep's counting
  logic is exactly right, not just directionally plausible.
- Default (no `--sweep`) behavior is unchanged: existing coverage-report
  output must be byte-identical to before this change, for the same input
  file — this is a regression guard on the tool's original purpose.
- `signal_engine.py`: one test confirming the logged record's `mark_price`
  key matches `features.mark_price` exactly. Check whether any existing
  test asserts an exact key-set on the logged dict; if so, update it rather
  than working around it.
- Full existing test suite must remain green (no production entry/exit
  test should be affected, since no decision logic changes).

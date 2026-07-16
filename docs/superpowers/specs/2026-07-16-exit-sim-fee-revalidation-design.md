# Exit-Sim Fee Re-Validation & Conditional TP1 Distance Change — Design

**Date:** 2026-07-16
**Status:** Approved for implementation planning

## Context

A full-history analysis of `logs/trades.jsonl` (45 leg records, 35 reconstructed
positions) done earlier today found the strategy is decisively unprofitable once
fees and correct position-grouping are applied: -$1,002.96 total, 22.9% win rate,
0.294 profit factor. The single sharpest finding: **every position that ever
touched TP1 (8/35) ended net-positive; every position that never reached TP1
(27/35) ended net-negative.** TP1 hit rate is the dominant lever on outcome.

Separately, `exit_sim/exit_simulator.py` (a research tool that replays historical
positions under alternative exit rules) had already tested tightening TP1 from
1.0x ATR to 0.75x ATR for `trend_continuation` and found it the single best
lever tested (+1.046R, vs. +0.347R for the 1.0x change that IS currently
deployed). That 0.75x finding was never applied to production.

However, `exit_sim` does not model fees, and its position-reconstruction
(`_POSITION_GROUPS`) is a hardcoded manifest written for the original 17-37
trades — it is stale and does not correctly group the newer trades (this is
the documented cause of 3 currently-failing tests in `test_exit_simulator.py`).
Given today's experience (two production incidents from acting on unverified
assumptions about live data), we will not deploy the 0.75x change without first
making the tool that validated it honest.

## Goal

1. Make `exit_sim` fee-aware and give it a general (non-hardcoded) position
   reconstruction covering all 45 current legs.
2. Re-run baseline (1.0x ATR TP1) vs. the 0.75x ATR experiment against the
   corrected, fee-aware, full dataset.
3. Deploy `tp1_atr_mult=0.75` to `trend_continuation.py` **only if** the
   improvement holds up under honest re-validation. If not, stop and report —
   no searching for a different parameter to make the number work.

Explicitly out of scope for this pass: entry score threshold changes, a general
historical backtester, pyramiding/scaling changes, and any change to
`compression_breakout` (suspended, untouched).

## Components

### `exit_sim/exit_simulator.py`
- Add a fee deduction to every simulated exit, mirroring
  `trade_manager._round_trip_fees()`: `(entry + exit) × contracts ×
  BIT_INSTRUMENT.contract_size × BIT_INSTRUMENT.fee_taker_pct`, subtracted from
  simulated PnL for both the baseline and each experiment.
- Replace `_POSITION_GROUPS` (hardcoded index manifest) with the general
  reconstruction algorithm proven in today's `performance.py` fix: iterate
  trades in chronological order; consecutive records sharing the same
  `direction` and `entry` price belong to the same logical position (valid
  because only one position is ever open at a time in this bot — enforced by
  `risk.py` rejecting new signals while `open_position is not None`).
- Re-run `simulate_baseline` vs. the 0.75x-ATR experiment (Exp B equivalent)
  against the resulting 35 positions.

### `trend_continuation.py`
- Conditional change: `tp1_atr_mult` from `1.0` to `0.75`, comment updated to
  cite this re-validation. Applied ONLY if step above shows a real improvement
  net of fees on the full current dataset.

### `tests/test_exit_simulator.py`
- Root-cause fix for the 3 currently-failing tests: they assert hardcoded
  counts/values against `logs/trades.jsonl`, which is a live, growing file.
  Freeze a fixture copy of the current 45-leg dataset at
  `tests/fixtures/trades_snapshot_45.jsonl` and point these tests at the
  frozen copy instead of the live log, so they stop breaking every time a new
  trade is appended.
- Add a regression test asserting fee deduction measurably reduces simulated
  total R relative to a fee-blind run on the same dataset (prevents this exact
  blind spot from silently regressing).

## Data flow

```
logs/trades.jsonl (45 legs, live)
  --copy at implementation time-->
tests/fixtures/trades_snapshot_45.jsonl (frozen)
  --> general position reconstruction (35 positions)
  --> simulate_baseline() [1.0x ATR, fee-aware]
  --> simulate_exp_b() [0.75x ATR, fee-aware]
  --> compare total R, total $, win rate
  --> decision: deploy trend_continuation.py change, or stop and report
```

## Error handling / honesty guardrails

- Small-sample caveat (35 positions) stated explicitly in any output/report —
  not rounded up to a confident conclusion.
- If the 0.75x improvement is within the range noise alone could produce at
  this sample size, report as inconclusive, not "works."
- If it does not hold up: stop, report the honest result, do not test
  additional nearby multipliers in search of a positive result.

## Testing

- Fix the 3 broken `test_exit_simulator.py` tests (frozen fixture).
- New regression test: fee-aware simulation produces lower total R than a
  fee-blind simulation on the same fixture (magnitude check, not just sign).
- Full test suite (`python3 -m pytest`) must be green (0 unexpected failures)
  before this is considered done.
- No production trading-path files touched except `trend_continuation.py`
  (single-line parameter + comment), and only conditionally.

# OHLCV Entry-Direction Backtester — Design

**Date:** 2026-07-17
**Status:** Approved for implementation planning

## Context

Today's session found the strategy unprofitable (-$710/39 positions live paper), that
exit-side fixes recover at most ~45% of the deficit, and that the unsolved problem is
entry quality: `entry_score`, `bandwidth_pct`, and `weighted_ofi` all show ~zero
correlation with outcome (r≈-0.03, n=39). A `trend_ema` field was shipped as
logging-only, on the assumption that no historical price series existed to test it
against — forward data collection over 1-2 weeks was believed to be the only path.

That assumption was wrong. Direct API probing (this session) confirms Coinbase's
`/products/{id}/candles` endpoint serves real 1-minute OHLCV history for the current
contract (BIT-31JUL26-CDE) back to ~2026-06-21 — **26 days, ~12,259 one-minute
candles** — via paginated REST calls, independent of anything persisted by the live
process. This makes the `trend_ema` hypothesis testable now, against real historical
price, instead of waiting weeks.

**Hard data constraint discovered in the same investigation:** `weighted_ofi` (30% of
`trend_continuation`'s entry score, plus a hard direction gate) requires live
order-book depth, which Coinbase's `/product_book` endpoint only ever serves for the
current moment — no historical query capability exists, on any exchange's public API.
`aggressive_buy_pct`/`delta_vol` (25% of the score, also a hard gate) require
trade-tape data; Coinbase's `/ticker` trades endpoint only returns the most recent
~100 trades (~40 minutes), not a queryable historical range. **55% of the entry
score's weight, and both binary direction gates, can never be reconstructed
historically.** Replaying the exact live entry formula against history is not
possible — not a code limitation, a data-existence one.

Given that, this backtester does not attempt to replay `trend_continuation`'s exact
formula. It tests a new, self-contained hypothesis that only needs data we actually
have: **does entering with the 4-hour trend beat entering against it, under the same
volatility/volume conditions the live strategy already gates on?**

## Goal

1. Fetch and cache ~26 days of real 1-minute OHLCV for the active contract.
2. Aggregate into 3-minute bars using the exact same logic the live pipeline uses
   (extracted into a shared, tested, pure function — not reimplemented).
3. Feed the resulting bar series through the real `FeatureEngine` (feature_store.py),
   bar-by-bar, with no look-ahead, to get real `bandwidth_percentile`,
   `atr_percentile`, `volume_percentile`, and `trend_ema` at every point in time.
4. At every bar where the OHLCV-computable subset of `trend_continuation`'s gates
   passes (`bandwidth_pct≥50, atr_pct≥35, volume_pct≥50` — the real constants,
   imported, never duplicated), simulate **both** a trend-aligned entry (direction =
   sign of close vs. `trend_ema`) and a counter-trend entry (opposite direction) from
   that same bar, using the live stop/target distances (`atr_14 × stop_mult`,
   `stop_distance × 0.75` for the target — the real, currently-deployed values).
5. Walk forward through the real subsequent bars to determine which level (stop or
   target) is actually hit first — not MFE/MAE approximation. Report win rate, R, and
   fee-adjusted PnL for the aligned side vs. the counter-trend side, on the same set
   of candidate bars.

## Explicitly out of scope

- Replaying `trend_continuation`'s exact entry formula (impossible per the data
  constraint above) or its OFI/aggression gates.
- TP2, breakeven, adaptive trail, or momentum-based position scaling. This tool uses
  one fixed stop and one fixed target per simulated trade — it answers the
  entry-direction question, not the exit-architecture question (already tested
  separately via `exit_sim/exit_simulator.py`).
- Portfolio/equity-curve simulation. Candidate bars are evaluated independently and
  are allowed to overlap in time (no "one position at a time" constraint) — this
  tool reports outcome *distributions* per setup type, not a compounding account
  balance. Stated here explicitly so results aren't misread as a backtested equity
  curve.
- Any change to production entry/exit decision logic, or to `trend_continuation.py`
  itself. Purely a research tool, same as `exit_sim` and `tools/strategy_backtest.py`.
- Re-fetching data live/on a schedule. One cached historical set, fetched once,
  reused across iterations of this analysis.

## Components

### `market_data.py` (small extraction, not new logic)
Extract the existing 3-minute bucketing in `_apply_candle` (group confirmed 1-minute
bars in threes: `ts`/`open` from the first, `high`/`low` as max/min across the three,
`close` from the third, `volume` summed) into a standalone pure function,
`aggregate_1m_to_3m(bars: list[Candle]) -> list[Candle]`, callable with a plain list
(not the live streaming buffer). `_apply_candle` calls it internally so live behavior
is provably unchanged — existing `test_market_data.py` coverage is the regression
guard for that. This is the one piece of production code touched, and only to remove
duplication before the backtester needs the same aggregation a second time.

### `tools/historical_data.py` (new)
- `fetch_and_cache_candles(symbol: str, cache_path: str) -> list[dict]` — walks
  backward from now in 300-candle windows (the same pagination shape already proven
  against the live API today) until the API returns empty, writing raw 1-minute
  candles to a local JSONL cache (`data/historical_candles_<symbol>.jsonl`).
- `load_cached_candles(cache_path: str) -> list[Candle]` — reads the cache back,
  sorted by timestamp, deduplicated by `ts` (Coinbase resends in-progress candles).
- Fetch is a one-time, explicit CLI action (`python tools/historical_data.py`), not
  something the backtester triggers automatically — keeps iteration on the analysis
  itself fast and avoids hammering the API on every run.

### `tools/ohlcv_backtest.py` (new)
- Loads cached 1-minute candles, aggregates via `aggregate_1m_to_3m`.
- Replays bars through a real `FeatureEngine` instance one at a time, building a
  `MarketSnapshot` per step whose `candles_3m` is the rolling window up to and
  including the current bar (no future bars visible) and whose `bids`/`asks`/
  `last_trades` are empty (safe: every OFI/aggression/VWAP field the engine computes
  from these already has a guarded zero/neutral fallback — verified by reading
  `feature_store.py`'s division guards — and none of those fields are read by this
  tool's candidate/direction logic anyway).
- `find_candidates(features_by_bar) -> list[int]` — bar indices where
  `bandwidth_pct/atr_pct/volume_pct` gates pass, importing the real thresholds from
  `trend_continuation.py` (`_MIN_BANDWIDTH_PCT` etc.) exactly as
  `tools/strategy_backtest.py` already does — never a second hardcoded copy.
- `simulate_from_bar(bars, entry_idx, direction, stop_dist, target_dist) -> SimResult`
  — from `entry_idx + 1` onward, checks each subsequent bar's high/low against the
  stop and target; if both would be touched in the same bar, stop wins (conservative,
  matches this project's existing exit-priority convention). Returns None
  ("still open") if history runs out before either is hit — excluded from results,
  never force-closed with a fabricated price.
- Fee model: same round-trip formula used everywhere else this session
  (`(entry+exit) × contracts × contract_size × fee_taker_pct`).
- `run_backtest() -> dict` — ties the above together, reports for aligned vs.
  counter-trend: n, win rate, avg R, total fee-adjusted PnL (fixed $50 reference risk
  per trade for comparable R-to-$ conversion — stated explicitly as a simplifying
  assumption, not a real sized/compounding simulation).

## Data flow

```
Coinbase REST /candles (paginated, one-time fetch)
  --> data/historical_candles_BIT-31JUL26-CDE.jsonl (cached 1-min bars)
  --> aggregate_1m_to_3m() --> 3-min bar series (~4,000 bars over 26 days)
  --> FeatureEngine.compute() per bar, sequential, no look-ahead
  --> find_candidates() --> candidate bar indices (the 3.5-4.6% acceptance rate
      already measured on 10M+ live diagnostics records was across all FOUR gates
      including aggression, which this tool drops — so the real rate here is at
      least that, likely higher; even at the lower bound this is ~140+ candidates,
      several times the entire 39-position live trade history)
  --> for each candidate: simulate_from_bar() x2 (aligned, counter-trend)
  --> aggregate stats, print comparison report
```

## Error handling

- API pagination: reuse the already-proven pattern (empty response after 3
  consecutive empty windows = data exhausted, stop walking back).
- Duplicate/overlapping candles from Coinbase's in-progress-candle resends:
  deduplicate by `ts`, keep the last-seen value per timestamp (matches
  `_apply_candle`'s existing `dict`-keyed-by-`ts` approach).
- Bars with fewer than 20 preceding bars (below `FeatureEngine`'s own minimum):
  `compute()` already returns `None` for these — skip, don't pad or estimate.
- Candidates within the last `max(stop_dist-implied bars)` of the dataset that never
  resolve: excluded from results (see `simulate_from_bar`), counted and reported
  separately so the sample size caveat is visible, not silently dropped.

## Testing

- `aggregate_1m_to_3m`: unit test with a hand-built 9-bar input verifying the exact
  three-bar grouping and OHLCV aggregation math; a regression test confirming
  `_apply_candle`'s live behavior is byte-identical before/after the extraction
  (reuse/extend existing `test_market_data.py` coverage).
- `historical_data.py`: test cache round-trip (write then load returns the same
  candles, deduplicated, sorted); test pagination stops on the empty-response
  condition (mocked HTTP client, no live network calls in tests).
- `find_candidates`: hand-built feature series with known values crossing/missing
  each threshold, asserting exactly the expected indices are returned.
- `simulate_from_bar`: hand-built bar series where the outcome is known by
  construction — stop hit first, target hit first, both in the same bar (stop must
  win), never resolved (returns None) — one test per case.
- Full run: smoke-test `run_backtest()` against a small synthetic multi-day series
  (not the live cache) asserting it completes and returns well-formed stats for both
  aligned and counter-trend buckets.
- No production trading-path test should be affected except the `_apply_candle`
  regression guard above. Full existing suite must stay green.

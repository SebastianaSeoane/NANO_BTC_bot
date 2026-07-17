# Threshold-Sweep Backtester (Phase 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Generalize the existing `tools/strategy_backtest.py` so `trend_continuation`'s entry-gate thresholds can be swept against all logged history in `diagnostics.jsonl`, and add `mark_price` to the live diagnostics log so a future outcome-simulation phase becomes possible once enough new data accumulates.

**Architecture:** `_would_trend_fire()` currently hardcodes 4 gate values inline; it becomes parameterized, with defaults imported directly from `trend_continuation.py`'s real constants (never duplicated). A new `sweep_threshold()` function reuses it to test candidate values one parameter at a time. `signal_engine.py` gets one additive field in its diagnostics log. No production entry/exit decision logic changes anywhere in this plan.

**Tech Stack:** Python 3, pytest, no new dependencies.

## Global Constraints

- The tool's existing default behavior (no `--sweep` flag) must produce byte-identical output to today's, for the same input file.
- `signal_engine.py`'s change must not alter any accept/reject decision — it only adds one key to a dict that gets logged, nothing else.
- Only 4 of the 5 thresholds named in the design spec are in scope:
  `min_bandwidth_pct`, `min_atr_pct`, `min_volume_pct`, `min_aggression`.
  **`score_threshold` is explicitly excluded from this plan** — see the
  note at the end of Task 2's Step 3. This is a deliberate deviation from
  the approved spec, discovered during planning: `_would_trend_fire()`
  never computed a confidence score in the first place (only gate checks),
  and computing one accurately requires `vwap`, which is not logged and is
  out of this plan's approved scope to add. Flag this to the user before
  starting implementation.
- `tools/strategy_backtest.py`'s existing ineligible-stage filter
  (`"stale_data", "open_position", "cooldown"`) must be reused exactly as-is
  in any new function — do not add `"post_stop_cooldown"` to it, even
  though it looks like an omission; that's out of scope for this plan and
  changing it would violate the byte-identical-default-output constraint
  for the existing report path if the two paths ever cross-reference counts.

---

### Task 1: Add `mark_price` to the diagnostics log

**Files:**
- Modify: `signal_engine.py:57-74` (the `_base` dict in `evaluate()`)
- Test: `tests/test_signal.py`

**Interfaces:**
- Produces: every dict `signal_engine.py` puts on `diag_queue` (via `reject()` or the `accepted` branch) now includes a `"mark_price"` key equal to `features.mark_price`. No other task depends on this directly — it's an independent, standalone data-collection change.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_signal.py` (this file already has `_router`, `_features`, `_make_config` helpers defined near the top — reuse them, don't redefine):

```python
def test_evaluate_logs_mark_price_to_diag_queue():
    """diag_queue records must include mark_price so a future backtester
    phase can reconstruct what price was doing when a bar was evaluated —
    needed to eventually simulate outcomes for rejected bars, which today's
    diagnostics.jsonl cannot do (no price is currently logged)."""
    engine = SignalEngine(_make_config())
    diag_queue = MagicMock()
    engine.evaluate(_router(), open_position=None, diag_queue=diag_queue)
    diag_queue.put_nowait.assert_called_once()
    logged = diag_queue.put_nowait.call_args[0][0]
    assert logged["mark_price"] == 100_000.0  # from _features() default
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python3 -m pytest tests/test_signal.py::test_evaluate_logs_mark_price_to_diag_queue -v
```

Expected: FAIL with `KeyError: 'mark_price'`.

- [ ] **Step 3: Add the field**

In `signal_engine.py`, the `_base` dict currently reads:

```python
        _base: dict = {
            "ts":                  time.time(),
            "regime":              regime.label,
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
```

Add one line (`"mark_price"`) right after `"delta_vol"`:

```python
        _base: dict = {
            "ts":                  time.time(),
            "regime":              regime.label,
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
            "mark_price":          f.mark_price,
            "candidates":          [r.strategy_id for r in result.candidates],
            "selected_strategy":   sel.strategy_id if sel else None,
        }
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python3 -m pytest tests/test_signal.py::test_evaluate_logs_mark_price_to_diag_queue -v
```

Expected: PASS.

- [ ] **Step 5: Run the full signal test file to confirm no regression**

```bash
python3 -m pytest tests/test_signal.py -v
```

Expected: all pass (this is a pure dict-key addition; nothing reads or asserts an exact key-set on `_base` elsewhere in this file — confirmed by inspection before writing this plan).

- [ ] **Step 6: Commit**

```bash
git add signal_engine.py tests/test_signal.py
git commit -m "feat(diagnostics): log mark_price on every signal evaluation

Purely additive — one more field recorded, no change to any accept/reject
decision. Needed so a future backtester phase can reconstruct price
context for rejected bars; today's diagnostics.jsonl has no price field
at all, so no outcome can ever be simulated for historical rejected
signals. New data collected from this point forward will have it."
```

---

### Task 2: Parameterize `_would_trend_fire()` with a regression-tested default path

**Files:**
- Modify: `tools/strategy_backtest.py:10-49` (imports + `_would_trend_fire`)
- Create: `tests/test_strategy_backtest.py` (no test file exists for this tool yet)

**Interfaces:**
- Produces: `DEFAULT_THRESHOLDS: dict[str, float]` (keys: `min_bandwidth_pct`, `min_atr_pct`, `min_volume_pct`, `min_aggression`) and `_would_trend_fire(rec: dict, thresholds: dict | None = None) -> bool` — used by Task 3's `sweep_threshold()`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_strategy_backtest.py`:

```python
"""Tests for tools/strategy_backtest.py — the diagnostics.jsonl replay tool."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

from strategy_backtest import DEFAULT_THRESHOLDS, _would_trend_fire


def _rec(**overrides) -> dict:
    """A record that passes every trend_continuation gate at default thresholds."""
    base = {
        "stage": "accepted",
        "bandwidth_pct": 60.0,
        "atr_pct": 40.0,
        "volume_pct": 55.0,
        "ofi": 100.0,
        "delta_vol": 50.0,
        "aggressive_buy_pct": 0.70,
    }
    base.update(overrides)
    return base


def test_default_thresholds_match_trend_continuation_constants():
    """DEFAULT_THRESHOLDS must be sourced from trend_continuation.py's real
    constants, not a hand-copied duplicate — this is the whole point of
    this change (today's _SCORE_THRESHOLD incident happened because a
    duplicated value drifted out of sync with production)."""
    from trend_continuation import (
        _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT, _MIN_AGGRESSION,
    )
    assert DEFAULT_THRESHOLDS["min_bandwidth_pct"] == _MIN_BANDWIDTH_PCT
    assert DEFAULT_THRESHOLDS["min_atr_pct"] == _MIN_ATR_PCT
    assert DEFAULT_THRESHOLDS["min_volume_pct"] == _MIN_VOLUME_PCT
    assert DEFAULT_THRESHOLDS["min_aggression"] == _MIN_AGGRESSION


def test_would_trend_fire_uses_defaults_when_no_thresholds_passed():
    """Existing single-argument call sites (inside analyse()) must keep
    working unchanged — this is the byte-identical-default-output guarantee."""
    assert _would_trend_fire(_rec()) is True


def test_would_trend_fire_rejects_below_default_bandwidth():
    rec = _rec(bandwidth_pct=13.3)  # matches the live example seen 2026-07-16
    assert _would_trend_fire(rec) is False


def test_would_trend_fire_override_loosens_bandwidth_gate():
    """A record that fails at the default bandwidth threshold must pass when
    a looser candidate value is substituted via the thresholds override."""
    rec = _rec(bandwidth_pct=40.0)
    assert _would_trend_fire(rec) is False  # fails default (50.0)
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 35.0}) is True


def test_would_trend_fire_override_tightens_gate_to_reject():
    """The reverse direction: a record that passes today must be rejectable
    under a stricter candidate value."""
    rec = _rec(bandwidth_pct=55.0)
    assert _would_trend_fire(rec) is True  # passes default (50.0)
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 60.0}) is False


def test_would_trend_fire_override_only_affects_named_parameter():
    """Passing a thresholds override for ONE parameter must not affect the
    other three — they stay at production defaults."""
    rec = _rec(atr_pct=20.0)  # fails default min_atr_pct=35.0
    # Loosening bandwidth doesn't help; atr_pct is still the blocker
    assert _would_trend_fire(rec, {"min_bandwidth_pct": 10.0}) is False
    # Loosening atr_pct directly does help
    assert _would_trend_fire(rec, {"min_atr_pct": 15.0}) is True
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
python3 -m pytest tests/test_strategy_backtest.py -v
```

Expected: `ImportError: cannot import name 'DEFAULT_THRESHOLDS'` (doesn't exist yet).

- [ ] **Step 3: Parameterize `_would_trend_fire`**

In `tools/strategy_backtest.py`, the imports currently read:

```python
from __future__ import annotations
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
```

Add an import of `trend_continuation`'s real constants right after the `sys.path.insert` line (the path insert must happen first, since `trend_continuation` lives at the project root, one level up from `tools/`):

```python
from __future__ import annotations
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from trend_continuation import (
    _MIN_BANDWIDTH_PCT, _MIN_ATR_PCT, _MIN_VOLUME_PCT, _MIN_AGGRESSION,
)

DEFAULT_THRESHOLDS: dict[str, float] = {
    "min_bandwidth_pct": _MIN_BANDWIDTH_PCT,
    "min_atr_pct":       _MIN_ATR_PCT,
    "min_volume_pct":    _MIN_VOLUME_PCT,
    "min_aggression":    _MIN_AGGRESSION,
}
```

Then replace the existing `_would_trend_fire` function:

```python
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
```

with:

```python
def _would_trend_fire(rec: dict, thresholds: dict | None = None) -> bool:
    """Trend Continuation fires on expansion with strong directional flow.

    Uses available diagnostics fields; atr_percentile approximated from
    bandwidth_pct expansion correlation when missing from log.

    thresholds optionally overrides one or more of DEFAULT_THRESHOLDS's
    keys (used by sweep_threshold() to test candidate values). Defaults to
    the real production values imported from trend_continuation.py, so
    this can never silently drift out of sync with the live strategy.

    NOTE: this does not model trend_continuation's confidence-score
    threshold (_SCORE_THRESHOLD) at all — it never has. Computing that
    score requires vwap, which is not in the diagnostics log. Only the
    four gate checks below are modeled.
    """
    t = {**DEFAULT_THRESHOLDS, **(thresholds or {})}

    bw_pct   = rec.get("bandwidth_pct", 0)
    vol_pct  = rec.get("volume_pct", 0)
    ofi      = rec.get("ofi", 0)
    agg_buy  = rec.get("aggressive_buy_pct", 0.5)
    agg_sell = 1.0 - agg_buy

    # atr_pct logged in new format; approximate from bw_pct for old logs
    atr_pct = rec.get("atr_pct", 50.0 if bw_pct > 50 else 20.0)

    if bw_pct < t["min_bandwidth_pct"]:
        return False
    if atr_pct < t["min_atr_pct"]:
        return False
    if vol_pct < t["min_volume_pct"]:
        return False

    # delta_vol sign: approximate from aggressive_buy_pct when delta_vol absent
    delta_vol = rec.get("delta_vol", (agg_buy - 0.5) * 200)

    long_ok  = (ofi > 0 and delta_vol > 0 and agg_buy  > t["min_aggression"])
    short_ok = (ofi < 0 and delta_vol < 0 and agg_sell > t["min_aggression"])
    return long_ok or short_ok
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
python3 -m pytest tests/test_strategy_backtest.py -v
```

Expected: 6 passed.

- [ ] **Step 5: Verify the tool's default (no-args) output is unchanged**

```bash
python3 tools/strategy_backtest.py --log logs/diagnostics.jsonl > /tmp/backtest_after.txt 2>&1
```

This should run to completion without errors (it will take a while against 13M+ records — that's expected and matches today's baseline runtime, not a regression). Visually confirm the output format matches what you saw before this task's changes (same section headers, same percentage calculations) — `analyse()` itself was not modified in this task, so this is a smoke check, not a byte-diff.

- [ ] **Step 6: Commit**

```bash
git add tools/strategy_backtest.py tests/test_strategy_backtest.py
git commit -m "refactor(tools): parameterize trend_continuation gate thresholds

_would_trend_fire() now takes an optional thresholds override instead of
four hardcoded literals. Defaults are imported directly from
trend_continuation.py's real constants (_MIN_BANDWIDTH_PCT, _MIN_ATR_PCT,
_MIN_VOLUME_PCT, _MIN_AGGRESSION) so this tool can never silently drift
out of sync with production values again -- exactly what happened with
the undisclosed _SCORE_THRESHOLD change found earlier today.

Existing single-argument call sites are unchanged (thresholds defaults to
None -> DEFAULT_THRESHOLDS), so the tool's default report output is
unaffected. This does NOT model _SCORE_THRESHOLD -- the tool never
computed a confidence score in the first place, and doing so accurately
requires vwap, which isn't in the diagnostics log."
```

---

### Task 3: `sweep_threshold()` function

**Files:**
- Modify: `tools/strategy_backtest.py` (add function after `_would_trend_fire`)
- Test: `tests/test_strategy_backtest.py`

**Interfaces:**
- Consumes: `DEFAULT_THRESHOLDS: dict[str, float]` and `_would_trend_fire(rec: dict, thresholds: dict | None = None) -> bool` from Task 2.
- Produces: `sweep_threshold(param_name: str, candidate_values: list[float], records: list[dict]) -> dict[float, dict]` — used by Task 4's CLI wiring.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_strategy_backtest.py`:

```python
from strategy_backtest import sweep_threshold


def _records_for_sweep() -> list[dict]:
    """5 hand-built records: 2 ineligible, 1 passes at default, 2 need a
    looser bandwidth threshold to pass. Expected counts are computed by
    hand below, not just asserted directionally."""
    return [
        {"stage": "stale_data", "bandwidth_pct": 90.0, "atr_pct": 90.0,
         "volume_pct": 90.0, "ofi": 100.0, "delta_vol": 50.0, "aggressive_buy_pct": 0.9},
        {"stage": "cooldown", "bandwidth_pct": 90.0, "atr_pct": 90.0,
         "volume_pct": 90.0, "ofi": 100.0, "delta_vol": 50.0, "aggressive_buy_pct": 0.9},
        _rec(bandwidth_pct=60.0),  # passes at default (50.0) and at 40.0
        _rec(bandwidth_pct=45.0),  # fails at default (50.0), passes at 40.0
        _rec(bandwidth_pct=42.0),  # fails at default (50.0), passes at 40.0
    ]


def test_sweep_threshold_rejects_unknown_param():
    import pytest
    with pytest.raises(ValueError, match="min_bandwidth_pct"):
        sweep_threshold("not_a_real_param", [10.0], _records_for_sweep())


def test_sweep_threshold_excludes_ineligible_stages():
    """The 2 stale_data/cooldown records must never count toward total_eligible."""
    result = sweep_threshold("min_bandwidth_pct", [50.0], _records_for_sweep())
    assert result[50.0]["total_eligible"] == 3


def test_sweep_threshold_counts_match_hand_computed_values():
    result = sweep_threshold("min_bandwidth_pct", [50.0, 40.0], _records_for_sweep())
    # At the default (50.0): only the bandwidth_pct=60.0 record passes
    assert result[50.0]["accepted"] == 1
    assert result[50.0]["total_eligible"] == 3
    assert result[50.0]["rate_pct"] == round(1 / 3 * 100, 3)
    # At 40.0: all three eligible records pass (60.0, 45.0, 42.0 all >= 40.0)
    assert result[40.0]["accepted"] == 3
    assert result[40.0]["total_eligible"] == 3
    assert result[40.0]["rate_pct"] == 100.0


def test_sweep_threshold_does_not_mutate_default_thresholds():
    """Sweeping one parameter must never leak into DEFAULT_THRESHOLDS itself
    (a shared mutable dict bug would silently corrupt every later call)."""
    before = dict(DEFAULT_THRESHOLDS)
    sweep_threshold("min_bandwidth_pct", [999.0], _records_for_sweep())
    assert DEFAULT_THRESHOLDS == before
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
python3 -m pytest tests/test_strategy_backtest.py -k sweep_threshold -v
```

Expected: `ImportError: cannot import name 'sweep_threshold'`.

- [ ] **Step 3: Implement `sweep_threshold`**

Add this function in `tools/strategy_backtest.py`, directly after `_would_trend_fire`:

```python
def sweep_threshold(
    param_name: str,
    candidate_values: list[float],
    records: list[dict],
) -> dict[float, dict]:
    """For one trend_continuation threshold, hold every other threshold at
    its production default and recompute acceptance across all eligible
    records at each candidate value.

    param_name must be one of DEFAULT_THRESHOLDS's keys. Ineligible records
    (stale_data/open_position/cooldown stages) are excluded, matching the
    same filter analyse() already uses for its default report -- this is
    intentionally NOT extended to also exclude post_stop_cooldown, even
    though that stage exists in the log; changing the existing filter is
    out of scope here.

    Returns {candidate_value: {"accepted": int, "total_eligible": int, "rate_pct": float}}.
    """
    if param_name not in DEFAULT_THRESHOLDS:
        raise ValueError(
            f"Unknown sweep parameter {param_name!r}. Must be one of: "
            f"{sorted(DEFAULT_THRESHOLDS)}"
        )

    eligible = [
        r for r in records
        if r.get("stage") not in ("stale_data", "open_position", "cooldown")
    ]
    total = len(eligible)

    results: dict[float, dict] = {}
    for value in candidate_values:
        thresholds = {**DEFAULT_THRESHOLDS, param_name: value}
        accepted = sum(1 for r in eligible if _would_trend_fire(r, thresholds))
        results[value] = {
            "accepted": accepted,
            "total_eligible": total,
            "rate_pct": round(accepted / total * 100, 3) if total else 0.0,
        }
    return results
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
python3 -m pytest tests/test_strategy_backtest.py -v
```

Expected: all pass (11 total: 6 from Task 2 + 5 new).

- [ ] **Step 5: Commit**

```bash
git add tools/strategy_backtest.py tests/test_strategy_backtest.py
git commit -m "feat(tools): add sweep_threshold() for threshold-sweep analysis

For one trend_continuation gate threshold at a time, holds the other
three at production defaults and recomputes acceptance across all
eligible records in a diagnostics.jsonl replay at each candidate value.
Reuses the exact same ineligible-stage filter as the tool's existing
default report (stale_data/open_position/cooldown) for consistency
between the two report modes."
```

---

### Task 4: `--sweep` CLI flag and final verification

**Files:**
- Modify: `tools/strategy_backtest.py` (main block + a new print function)
- Test: `tests/test_strategy_backtest.py`

**Interfaces:**
- Consumes: `sweep_threshold(param_name, candidate_values, records) -> dict[float, dict]` from Task 3.
- Produces: CLI behavior only — no new importable interface for other code to depend on.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_strategy_backtest.py`:

```python
def test_parse_sweep_values_parses_comma_separated_floats():
    from strategy_backtest import _parse_sweep_values
    assert _parse_sweep_values("30,35,40,45,50") == [30.0, 35.0, 40.0, 45.0, 50.0]


def test_parse_sweep_values_rejects_non_numeric():
    import pytest
    from strategy_backtest import _parse_sweep_values
    with pytest.raises(ValueError):
        _parse_sweep_values("30,abc,50")
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python3 -m pytest tests/test_strategy_backtest.py -k parse_sweep_values -v
```

Expected: `ImportError: cannot import name '_parse_sweep_values'`.

- [ ] **Step 3: Implement the CLI wiring**

In `tools/strategy_backtest.py`, add this helper function directly after `sweep_threshold`:

```python
def _parse_sweep_values(raw: str) -> list[float]:
    """Parse a comma-separated CLI argument like '30,35,40' into floats.
    Raises ValueError with the offending token on any non-numeric entry."""
    return [float(v.strip()) for v in raw.split(",")]


def _load_records(path: str) -> list[dict]:
    """Load and parse every valid JSON line from a diagnostics.jsonl-style file."""
    records: list[dict] = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def print_sweep_report(param_name: str, results: dict[float, dict]) -> None:
    print(f"\n── Threshold Sweep: {param_name}")
    print(f"   Production default: {DEFAULT_THRESHOLDS[param_name]}")
    print()
    header = f"   {'Value':>10} {'Accepted':>10} {'Eligible':>10} {'Rate':>8}"
    print(header)
    print("   " + "─" * (len(header) - 3))
    for value, stats in sorted(results.items()):
        marker = " *" if value == DEFAULT_THRESHOLDS[param_name] else ""
        print(f"   {value:>10} {stats['accepted']:>10,} {stats['total_eligible']:>10,} "
              f"{stats['rate_pct']:>7.3f}%{marker}")
    print("\n   (* = production default value)")
```

Then find the existing `if __name__ == "__main__":` block:

```python
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default="logs/diagnostics.jsonl")
    args = parser.parse_args()
    analyse(args.log)
```

Replace it with:

```python
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default="logs/diagnostics.jsonl")
    parser.add_argument(
        "--sweep", nargs=2, metavar=("PARAM", "VALUES"), default=None,
        help=(
            "Sweep one threshold across candidate values, e.g. "
            "--sweep min_bandwidth_pct 30,35,40,45,50. PARAM must be one "
            f"of: {sorted(DEFAULT_THRESHOLDS)}"
        ),
    )
    args = parser.parse_args()

    if args.sweep is None:
        analyse(args.log)
    else:
        param_name, raw_values = args.sweep
        candidate_values = _parse_sweep_values(raw_values)
        records = _load_records(args.log)
        results = sweep_threshold(param_name, candidate_values, records)
        print_sweep_report(param_name, results)
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python3 -m pytest tests/test_strategy_backtest.py -v
```

Expected: all pass (13 total).

- [ ] **Step 5: Verify the default path is genuinely unaffected**

```bash
python3 tools/strategy_backtest.py --log logs/diagnostics.jsonl 2>&1 | tail -20
```

Expected: same report format/sections as Task 2 Step 5's run (this confirms the `if args.sweep is None` branch reaches the untouched `analyse()` exactly as before).

- [ ] **Step 6: Run a real sweep against live history**

```bash
python3 tools/strategy_backtest.py --log logs/diagnostics.jsonl --sweep min_bandwidth_pct 30,35,40,45,50
```

Expected: a table showing accepted/eligible/rate for each candidate value, with the production default (50.0) marked with `*`. This is the first real answer to today's original question — whether a looser bandwidth gate would have caught more of the kind of move that prompted this whole backtester conversation. Read the output; don't act on it (no strategy change is in scope here).

- [ ] **Step 7: Run the full test suite**

```bash
python3 -m pytest -q
```

Expected: all pass except the same pre-existing, out-of-scope failure that's been present all session (`tests/test_shadow_pyramiding.py::test_all_trades_have_price_path`).

- [ ] **Step 8: Commit**

```bash
git add tools/strategy_backtest.py tests/test_strategy_backtest.py
git commit -m "feat(tools): add --sweep CLI flag to strategy_backtest.py

python tools/strategy_backtest.py --sweep min_bandwidth_pct 30,35,40,45,50
prints an accepted/eligible/rate comparison table across candidate values,
with the production default marked. Without --sweep, behavior is
unchanged (verified: same report path, same analyse() call, untouched by
this task)."
```

---

## Self-Review Notes (for whoever executes this plan)

- **Spec coverage:** `mark_price` logging (Task 1), parameterized thresholds sourced from production constants (Task 2), sweep function (Task 3), CLI flag (Task 4) — all four non-`score_threshold` spec requirements are covered. `score_threshold` is explicitly out of scope; see the Global Constraints section and Task 2's docstring note. This was a discovery made during planning, not an oversight — flag it to the user before starting.
- **Type consistency check:** `_would_trend_fire(rec, thresholds=None)` (Task 2) is called with the same signature by `sweep_threshold` (Task 3) and never called with a third argument anywhere. `sweep_threshold`'s return type (`dict[float, dict]`) matches what `print_sweep_report` (Task 4) expects and iterates over. `DEFAULT_THRESHOLDS` is read (never mutated) by both `_would_trend_fire` and `sweep_threshold` — Task 3's test explicitly guards against accidental mutation.

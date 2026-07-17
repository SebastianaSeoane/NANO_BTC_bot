"""Tests for research/exit_simulator.py — validates reconstruction accuracy."""
import os
import sys
import pytest

# Add project root to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "exit_sim"))

from exit_simulator import (
    load_positions, simulate_baseline, simulate_exp_a,
    simulate_exp_c, simulate_exp_d, compute_stats, _leg_fee, _FEE_PCT,
)

_TRADES_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "trades_snapshot_45.jsonl")

pytestmark = pytest.mark.skipif(
    not os.path.exists(_TRADES_PATH),
    reason="tests/fixtures/trades_snapshot_45.jsonl not present",
)


@pytest.fixture(scope="module")
def positions():
    return load_positions(_TRADES_PATH)


def test_position_count(positions):
    """35 positions reconstructed from the frozen 45-record fixture
    (tests/fixtures/trades_snapshot_45.jsonl, captured 2026-07-16).

    This fixture is frozen — it will NOT change as new trades accumulate in
    the live logs/trades.jsonl. If this ever needs to represent a larger
    sample, re-freeze the fixture deliberately and update this count.
    """
    assert len(positions) == 35


def test_exit_type_counts(positions):
    """8 BE stops, 18 full stops, 9 TP hits (frozen fixture, 2026-07-16)."""
    be  = sum(1 for p in positions if p.exit_type == "BE_STOP")
    fs  = sum(1 for p in positions if p.exit_type == "FULL_STOP")
    tp  = sum(1 for p in positions if p.exit_type == "TP_HIT")
    assert be == 8
    assert fs == 18
    assert tp == 9


def test_baseline_total_r(positions):
    """Baseline (gross, no fees) total R on the frozen 45-record fixture.

    This is simulate_baseline()'s output — unchanged by the fee-awareness
    added in this same batch of work (fee_r is a separate, additive field;
    see test_fee_adjusted_totals_are_lower_than_gross for the fee-adjusted
    figure).
    """
    r_list = simulate_baseline(positions)
    total_r = sum(r_list)
    assert abs(total_r - (-8.340)) < 0.01, f"Expected ~-8.340, got {total_r:.3f}"


def test_full_stop_corrected_r(positions):
    """All full-stop positions have corrected R = -1.000."""
    for p in positions:
        if p.exit_type == "FULL_STOP":
            assert abs(p.corrected_r - (-1.0)) < 0.005, \
                f"{p.pos_id} full stop corrected_r={p.corrected_r:.3f}, expected -1.0"


def test_p09_reconstruction(positions):
    """P09 (T09+T10+T11 TP group) reconstructed at +2.032R."""
    p09 = next(p for p in positions if p.pos_id == "P09")
    assert p09.exit_type == "TP_HIT"
    assert abs(p09.corrected_r - 2.032) < 0.01
    assert abs(p09.stop_dist - 132.6) < 1.0


def test_p12_reconstruction(positions):
    """P12 (T14+T15 TP group) reconstructed at +0.583R."""
    p12 = next(p for p in positions if p.pos_id == "P12")
    assert p12.exit_type == "TP_HIT"
    assert abs(p12.corrected_r - 0.583) < 0.01


def test_p04_mfe_reconstruction(positions):
    """P04 corrected MFE = 1.107R (validated against Phase 6 exit-efficiency analysis)."""
    p04 = next(p for p in positions if p.pos_id == "P04")
    assert p04.mfe_available is True
    assert abs(p04.mfe_r - 1.107) < 0.01


def test_exp_a_improves_p04_p08(positions):
    """Exp A (TP1 at 1.0R) converts P04 and P08 from BE stops to partial TP hits."""
    results = simulate_exp_a(positions, new_tp1_atr_mult=1.0)
    result_map = {r.pos_id: r for r in results}
    # P04: mfe_r=1.107 ≥ 1.0 → should change
    assert result_map["P04"].changed is True
    assert result_map["P04"].simulated_r > result_map["P04"].baseline_r
    # P08: mfe_r=1.010 ≥ 1.0 → should change
    assert result_map["P08"].changed is True
    assert result_map["P08"].simulated_r > result_map["P08"].baseline_r
    # P07: mfe_r=0.999 < 1.0 → should NOT change
    assert result_map["P07"].changed is False


def test_exp_b_converts_5_positions(positions):
    """Exp B (TP1 at 0.75R) converts P04, P06, P07, P08 (BE stops) and P13 (full stop)."""
    results = simulate_exp_a(positions, new_tp1_atr_mult=0.75)
    changed = [r.pos_id for r in results if r.changed]
    assert "P04" in changed
    assert "P06" in changed
    assert "P07" in changed
    assert "P08" in changed
    assert "P13" in changed


def test_exp_c_destroys_value(positions):
    """Exp C (no BE) converts all BE stops to full stops — severely worse than baseline."""
    results = simulate_exp_c(positions)
    stats = compute_stats([r.simulated_r for r in results], "C")
    baseline_r = sum(simulate_baseline(positions))
    # Should be far worse than baseline
    assert stats["total_r"] < baseline_r - 5.0, \
        f"Exp C should be ≥5R worse than baseline. Got {stats['total_r']:.3f} vs baseline {baseline_r:.3f}"
    # All TP_HIT positions are unchanged; all BE_STOP become -1R
    be_count = sum(1 for p in positions if p.exit_type == "BE_STOP")
    assert be_count > 0, "Need at least one BE_STOP for Exp C to have any effect"


def test_exp_d_time_exits_3_full_stops(positions):
    """Exp D (60-min time exit) converts P10, P11, P13 from -1R to 0R."""
    results = simulate_exp_d(positions, time_limit_min=60.0)
    result_map = {r.pos_id: r for r in results}
    # P10: 174 min FULL_STOP → 0R
    assert result_map["P10"].changed is True
    assert result_map["P10"].simulated_r == 0.0
    # P11: 83 min FULL_STOP → 0R
    assert result_map["P11"].changed is True
    assert result_map["P11"].simulated_r == 0.0
    # P13: 102 min FULL_STOP → 0R
    assert result_map["P13"].changed is True
    assert result_map["P13"].simulated_r == 0.0
    # P05: 10.6 min FULL_STOP → unchanged (within time limit)
    assert result_map["P05"].changed is False


def test_exp_b_improves_total_r_most(positions):
    """Exp B (TP1@0.75x ATR) achieves the largest total R improvement over
    all experiments -- ranking updated 2026-07-17 after correcting
    fee_taker_pct (0.0002 -> 0.00122). The old, too-low fee understated
    _BE_OFFSET_PTS (the runner's simulated exit level after a BE-stop event),
    which had inflated Exp D's (60-min time exit) apparent advantage; Exp D
    was the best performer under the old, wrong fee and is now second-best.
    This is a real re-ranking caused by more honest costs, not a test-only
    change: baseline=-8.340, Exp A(1.0)=-6.644, Exp B(0.75)=-4.693,
    Exp C=-17.372, Exp D(60min)=-6.105."""
    baseline   = sum(simulate_baseline(positions))
    exp_a_r    = sum(r.simulated_r for r in simulate_exp_a(positions, 1.0))
    exp_b_r    = sum(r.simulated_r for r in simulate_exp_a(positions, 0.75))
    exp_c_r    = sum(r.simulated_r for r in simulate_exp_c(positions))
    exp_d_r    = sum(r.simulated_r for r in simulate_exp_d(positions, 60.0))
    assert exp_b_r > exp_a_r
    assert exp_b_r > exp_d_r
    assert exp_b_r > exp_c_r
    assert exp_b_r > baseline


def test_exp_d_still_negative_at_n35_with_corrected_grouping():
    """Exp D (60-min time exit) does NOT reach positive expectancy once
    reconstruction correctly groups all 35 positions.

    An earlier version of this test (against a stale hardcoded 37-position
    manifest that mis-grouped several trades) claimed Exp D crossed into
    positive territory (+1.9R). That was an artifact of the stale manifest,
    not a real result. With correct grouping, Exp D remains solidly negative
    (-6.105R) — it is still the best-performing experiment tested (see
    test_exp_d_improves_total_r_most), but "best" is not the same as
    "profitable." Do not treat this as evidence the strategy works.
    """
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    exp_d_r = sum(r.simulated_r for r in simulate_exp_d(positions, 60.0))
    assert exp_d_r < 0, (
        f"Expected Exp D still negative (-6.105R) at N=35 with corrected "
        f"grouping, got {exp_d_r:.3f}R — if this is now positive, verify "
        f"the grouping fix didn't introduce a bug before trusting it."
    )
    assert abs(exp_d_r - (-6.105)) < 0.01


def test_leg_fee_uses_logged_fees_field_when_present():
    """A record written after fee modeling was added carries its own 'fees'
    field — use it directly rather than recomputing (it may reflect a
    different fee_taker_pct at write time)."""
    record = {"entry": 100_000.0, "exit": 99_700.0, "contracts": 5, "fees": 12.34}
    assert _leg_fee(record) == 12.34


def test_leg_fee_reconstructs_when_fees_field_absent():
    """Legacy records (pre-fee-modeling) have no 'fees' key — reconstruct the
    round-trip fee using the same formula production uses: (entry+exit) ×
    contracts × 0.01 × fee_taker_pct (read live from BIT_INSTRUMENT, not a
    hardcoded copy)."""
    record = {"entry": 100_000.0, "exit": 99_700.0, "contracts": 5}
    expected = (100_000.0 + 99_700.0) * 5 * 0.01 * _FEE_PCT
    assert abs(_leg_fee(record) - expected) < 1e-9


def test_position_fee_r_is_positive_and_reduces_r():
    """Every position must carry a positive fee_r (fees always cost something),
    and corrected_r minus fee_r must be less than corrected_r."""
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    for p in positions:
        assert p.total_fee_usd > 0, f"{p.pos_id} has non-positive total_fee_usd"
        assert p.fee_r > 0, f"{p.pos_id} has non-positive fee_r"
        assert (p.corrected_r - p.fee_r) < p.corrected_r


def test_general_grouping_produces_35_positions_from_45_legs():
    """The frozen fixture has 45 leg records; general same-direction/
    same-entry grouping must reconstruct exactly 35 logical positions."""
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    assert len(positions) == 35


def test_general_grouping_still_merges_p09_and_p12_correctly():
    """Regression: the old hardcoded _POSITION_GROUPS manifest merged
    T09+T10+T11 into P09 and T14+T15 into P12. General grouping must
    reproduce the exact same merges for these positions."""
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    pos_map = {p.pos_id: p for p in positions}
    p09 = pos_map["P09"]
    assert p09.exit_type == "TP_HIT"
    assert abs(p09.corrected_r - 2.032) < 0.01
    assert abs(p09.stop_dist - 132.6) < 1.0
    p12 = pos_map["P12"]
    assert p12.exit_type == "TP_HIT"
    assert abs(p12.corrected_r - 0.583) < 0.01


def test_fee_adjusted_totals_are_lower_than_gross():
    """Fee-adjusted baseline and Exp B totals must both be lower (more
    negative) than their gross counterparts — this is the core sanity check
    that fee-awareness actually does something."""
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    baseline_r = simulate_baseline(positions)
    baseline_r_fee_adj = [p.corrected_r - p.fee_r for p in positions]
    assert sum(baseline_r_fee_adj) < sum(baseline_r)
    # Updated 2026-07-17: fee_taker_pct corrected 0.0002 -> 0.00122 (verified
    # against a live Coinbase order form; the old rate was 6.1x too low).
    assert abs(sum(baseline_r_fee_adj) - (-42.1322)) < 0.01

    exp_b_result = simulate_exp_a(positions, new_tp1_atr_mult=0.75)
    exp_b_r = [r.simulated_r for r in exp_b_result]
    exp_b_r_fee_adj = [r.simulated_r - p.fee_r for r, p in zip(exp_b_result, positions)]
    assert sum(exp_b_r_fee_adj) < sum(exp_b_r)
    assert abs(sum(exp_b_r_fee_adj) - (-38.4852)) < 0.01


def test_exp_b_improvement_over_baseline_is_unchanged_by_fees():
    """The whole point of this re-validation: does the previously-found
    TP1@0.75x-ATR improvement survive once fees are counted? It does,
    because the SAME fee_r is subtracted from both the baseline and the
    experiment for each position — fees don't depend on which R-level an
    exit clips at, only on contracts and roughly similar price levels, so
    the relative comparison is fee-invariant. Note: subtracting the SAME
    per-position fee_r from both baseline_r and simulated_r makes the delta
    fee-invariant by simple algebra (a - c) - (b - c) == a - b for any c —
    this holds for ANY dataset, not just this one. What IS dataset-specific
    is whether the underlying improvement itself is real/robust (see the
    "THIN" verdict in print_fee_comparison) — that part legitimately
    depends on this sample. (Delta updated 2026-07-17 twice: first from
    +1.046R to +1.279R after correcting _BE_OFFSET_PTS for the round-trip
    fee fix, then to +3.647R after correcting fee_taker_pct itself from
    0.0002/0.02% to 0.00122/0.122% — the fee-invariance property itself is
    unaffected by either correction.)
    """
    positions = load_positions("tests/fixtures/trades_snapshot_45.jsonl")
    baseline_r = simulate_baseline(positions)
    baseline_r_fee_adj = [p.corrected_r - p.fee_r for p in positions]

    exp_b_result = simulate_exp_a(positions, new_tp1_atr_mult=0.75)
    exp_b_r = [r.simulated_r for r in exp_b_result]
    exp_b_r_fee_adj = [r.simulated_r - p.fee_r for r, p in zip(exp_b_result, positions)]

    delta_gross = sum(exp_b_r) - sum(baseline_r)
    delta_fee_adj = sum(exp_b_r_fee_adj) - sum(baseline_r_fee_adj)

    assert abs(delta_gross - 3.647) < 0.01
    assert abs(delta_fee_adj - 3.647) < 0.01
    assert delta_fee_adj > 0, (
        "VERDICT: if this fails, the TP1-at-0.75x-ATR improvement does NOT "
        "hold after fees — do not deploy the tp1_atr_mult change in "
        "trend_continuation.py. Report this finding instead."
    )

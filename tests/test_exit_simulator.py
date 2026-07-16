"""Tests for research/exit_simulator.py — validates reconstruction accuracy."""
import os
import sys
import pytest

# Add project root to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "exit_sim"))

from exit_simulator import (
    load_positions, simulate_baseline, simulate_exp_a,
    simulate_exp_c, simulate_exp_d, compute_stats, _leg_fee,
)

_TRADES_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs", "trades.jsonl")

pytestmark = pytest.mark.skipif(
    not os.path.exists(_TRADES_PATH),
    reason="logs/trades.jsonl not present",
)


@pytest.fixture(scope="module")
def positions():
    return load_positions(_TRADES_PATH)


def test_position_count(positions):
    """37 positions reconstructed from trades.jsonl (snapshot Jul 2026).

    NOTE: This test is a data snapshot — update the expected count as trades accumulate.
    The exit_simulator treats each trade record as a separate position for records
    beyond the P09/P12 groups. TP1/TP2/Runner partial-close records each count as
    one 'position'; this is a known limitation of the research tool.
    """
    assert len(positions) == 37


def test_exit_type_counts(positions):
    """8 BE stops, 15 full stops, 14 TP hits (snapshot Jul 2026).

    NOTE: Update as trades accumulate. TP_HIT includes TP1/TP2/Runner-Stop partial
    close records because exit_simulator classifies by exit_reason keywords.
    """
    be  = sum(1 for p in positions if p.exit_type == "BE_STOP")
    fs  = sum(1 for p in positions if p.exit_type == "FULL_STOP")
    tp  = sum(1 for p in positions if p.exit_type == "TP_HIT")
    assert be == 8
    assert fs == 15
    assert tp == 14


def test_baseline_total_r(positions):
    """Baseline total R at N=37 (snapshot Jul 2026, ~-0.532R ± 0.02 for rounding).

    NOTE: Update expected value as trades accumulate. Significant improvement from
    N=17 (-4.445R) driven by better trade quality in Jul 14–15 2026.
    """
    r_list = simulate_baseline(positions)
    total_r = sum(r_list)
    assert abs(total_r - (-0.532)) < 0.025, f"Expected ~-0.532, got {total_r:.3f}"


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


def test_exp_d_improves_total_r_most(positions):
    """Exp D (60-min) achieves the largest total R improvement over all experiments."""
    baseline   = sum(simulate_baseline(positions))
    exp_a_r    = sum(r.simulated_r for r in simulate_exp_a(positions, 1.0))
    exp_b_r    = sum(r.simulated_r for r in simulate_exp_a(positions, 0.75))
    exp_c_r    = sum(r.simulated_r for r in simulate_exp_c(positions))
    exp_d_r    = sum(r.simulated_r for r in simulate_exp_d(positions, 60.0))
    assert exp_d_r > exp_a_r
    assert exp_d_r > exp_b_r
    assert exp_d_r > exp_c_r
    assert exp_d_r > baseline


def test_exp_d_achieves_positive_expectancy(positions):
    """Exp D (60-min time exit) reaches positive total R at N=37.

    At N=17 this was still negative (-2.014R). By N=37 the strategy has improved enough
    that the 60-min time-exit experiment crosses into positive territory (+1.9R).
    This validates the exit simulation showing time exits are the highest-leverage fix.
    """
    exp_d_r = sum(r.simulated_r for r in simulate_exp_d(positions, 60.0))
    assert exp_d_r > 0, f"Exp D should be positive at N=37, got {exp_d_r:.3f}R"


def test_leg_fee_uses_logged_fees_field_when_present():
    """A record written after fee modeling was added carries its own 'fees'
    field — use it directly rather than recomputing (it may reflect a
    different fee_taker_pct at write time)."""
    record = {"entry": 100_000.0, "exit": 99_700.0, "contracts": 5, "fees": 12.34}
    assert _leg_fee(record) == 12.34


def test_leg_fee_reconstructs_when_fees_field_absent():
    """Legacy records (pre-fee-modeling) have no 'fees' key — reconstruct the
    round-trip fee using the same formula production uses: (entry+exit) ×
    contracts × 0.01 × 0.0002."""
    record = {"entry": 100_000.0, "exit": 99_700.0, "contracts": 5}
    expected = (100_000.0 + 99_700.0) * 5 * 0.01 * 0.0002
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

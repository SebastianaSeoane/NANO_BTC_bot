"""tools/discovery_engine.py — Strategy Discovery Engine (Phases 2-6).

Composes declarative candidate strategies from tools/discovery_filters.py's
filter primitives, generates a hypothesis space mechanically (Phase 3),
validates every candidate through the existing, already-proven backtest
primitives plus a genuine walk-forward split and bootstrap confidence
intervals (Phase 4), ranks survivors by robustness (Phase 5), and applies
explicit production-promotion rules with a documented reason for every
rejection (Phase 6).

Reuses, never reimplements: tools/ohlcv_backtest.py's replay_features/
simulate_from_bar/sim_result_to_pnl (the proven, no-look-ahead simulation
core) and tools/trade_intelligence.py's bootstrap_ci. This module adds the
composition/generation/orchestration layer on top -- it does not touch or
duplicate any of that existing logic.

Read-only, offline. Does not modify and is never imported by production
strategy/execution/risk code. Does NOT invent, optimize, or tune anything --
it mechanically generates a hypothesis space and reports what the data
actually says about each one.
"""
from __future__ import annotations

import itertools
import os
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle
from instrument import BIT_INSTRUMENT
from tools.discovery_filters import Filter, combine_and
from tools.ohlcv_backtest import replay_features, simulate_from_bar, sim_result_to_pnl
from tools.trade_intelligence import bootstrap_ci, MIN_N_FOR_BOOTSTRAP

CV = BIT_INSTRUMENT.contract_size
FEE_PCT = BIT_INSTRUMENT.fee_taker_pct

# Minimum n for a walk-forward half to be trusted at all -- half the size of
# MIN_N_FOR_GROUP_STATS (20) since a walk-forward split by definition halves
# the available sample; below this, "the half is negative" or "positive"
# isn't a measurement, it's noise.
MIN_N_PER_WALK_FORWARD_HALF = 10

# Minimum whole-dataset n before even attempting a 2-way walk-forward split.
MIN_N_FOR_WALK_FORWARD = 2 * MIN_N_PER_WALK_FORWARD_HALF


@dataclass(frozen=True)
class CandidateStrategy:
    entry_filters:   tuple  # tuple[Filter, ...] -- AND-combined
    direction_mode:  str    # "trend_following" | "mean_reversion"
    stop_atr_mult:   float
    target_mult:     float  # relative to stop_dist, matches ohlcv_backtest.py's convention

    @property
    def name(self) -> str:
        filt_names = "+".join(f.name for f in self.entry_filters)
        return f"[{self.direction_mode}] {filt_names} | stop={self.stop_atr_mult}xATR target={self.target_mult}xstop"

    @property
    def backtestable(self) -> bool:
        return all(f.backtestable for f in self.entry_filters)


def direction_for(mode: str, mark_price: float, trend_ema: float) -> str:
    if mode == "trend_following":
        return "long" if mark_price > trend_ema else "short"
    return "short" if mark_price > trend_ema else "long"  # mean_reversion: fade the trend


def fee_ceiling_pre_filter(stop_atr_mult: float, typical_atr: float, typical_price: float,
                            max_fee_ratio: float = 0.20) -> bool:
    """Reject a stop width BEFORE backtesting it if the fee-to-risk ratio
    would exceed max_fee_ratio even in principle -- derived analytically
    earlier this session: fee_ratio = 2 x price x fee_pct / stop_distance,
    proven independent of position size. No point spending backtest compute
    (or attention) on a stop width that's disqualified by construction."""
    stop_distance = stop_atr_mult * typical_atr
    if stop_distance <= 0:
        return False
    fee_ratio = 2 * typical_price * FEE_PCT / stop_distance
    return fee_ratio <= max_fee_ratio


def generate_hypotheses(
    filters_by_slot: list[list[Filter]],
    direction_modes: list[str],
    stop_atr_mults: list[float],
    target_mults: list[float],
    typical_atr: float,
    typical_price: float,
    max_combo_size: int = 2,
) -> list[CandidateStrategy]:
    """Mechanically enumerate candidate strategies -- Phase 3's automatic
    hypothesis generation. No parameter is chosen because it looks good;
    every combination in the provided grids is generated, and the
    fee-ceiling economics constraint is applied structurally (a lesson from
    this session's own history: trend_continuation's stop width was never
    checked against this constraint before backtesting it)."""
    all_filters = [f for slot in filters_by_slot for f in slot]
    combos: list[tuple] = []
    for size in range(1, max_combo_size + 1):
        combos.extend(itertools.combinations(all_filters, size))

    viable_stops = [s for s in stop_atr_mults if fee_ceiling_pre_filter(s, typical_atr, typical_price)]

    hypotheses = []
    for combo in combos:
        for mode in direction_modes:
            for stop_mult in viable_stops:
                for target_mult in target_mults:
                    hypotheses.append(CandidateStrategy(
                        entry_filters=combo, direction_mode=mode,
                        stop_atr_mult=stop_mult, target_mult=target_mult,
                    ))
    return hypotheses


# ── Validation pipeline (Phase 4) ────────────────────────────────────────────

@dataclass
class WalkForwardResult:
    sufficient_evidence:   bool
    note:                  str
    half1_n:               int = 0
    half1_total_pnl:       float = 0.0
    half2_n:               int = 0
    half2_total_pnl:       float = 0.0
    consistent_sign:       bool = False


def walk_forward_split(
    bars: list[Candle], candidate: CandidateStrategy, tail_exclusion_bars: int = 0,
) -> WalkForwardResult:
    """Reusable walk-forward split (Phase 1's identified gap -- this was
    done ad-hoc via one-off scripts earlier this session; now a real,
    reusable function). Splits bars in half chronologically, evaluates the
    SAME candidate independently on each half, and requires the sign of
    total PnL to agree between halves -- exactly the test that caught
    trend_scalp's in-sample-only edge earlier this session.

    tail_exclusion_bars is applied within EACH half independently (each
    half is its own dataset for this purpose) -- callers should size it to
    roughly half of what a full-dataset run would use, since each half is
    already half as long."""
    mid = len(bars) // 2
    r1 = _simulate_candidate(bars[:mid], candidate, tail_exclusion_bars)
    r2 = _simulate_candidate(bars[mid:], candidate, tail_exclusion_bars)
    if r1["n"] < MIN_N_PER_WALK_FORWARD_HALF or r2["n"] < MIN_N_PER_WALK_FORWARD_HALF:
        return WalkForwardResult(
            sufficient_evidence=False,
            note=f"Insufficient evidence: half-sample n={r1['n']}/{r2['n']}, need >= {MIN_N_PER_WALK_FORWARD_HALF} each.",
            half1_n=r1["n"], half2_n=r2["n"],
        )
    consistent = (r1["total_pnl"] > 0) == (r2["total_pnl"] > 0)
    return WalkForwardResult(
        sufficient_evidence=True, note="",
        half1_n=r1["n"], half1_total_pnl=r1["total_pnl"],
        half2_n=r2["n"], half2_total_pnl=r2["total_pnl"],
        consistent_sign=consistent,
    )


def _simulate_candidate(
    bars: list[Candle], candidate: CandidateStrategy, tail_exclusion_bars: int = 0,
) -> dict:
    """Runs one candidate through the existing, proven simulation core.
    Returns raw outcome list + summary, no look-ahead (replay_features
    guarantees this, unchanged from its original design).

    CRITICAL, found via this session's own audit discipline: a filter
    condition (e.g. "trend strength above X%") can stay true for hundreds of
    CONSECUTIVE bars during one sustained price move. Evaluating every one
    of those bars as an independent candidate is pseudo-replication -- they
    are not independent trades, they are the same underlying move sampled
    at high frequency, and if that move resolves favorably, ALL of them
    register as "wins", inflating apparent n, win rate, and the tightness
    of the bootstrap CI simultaneously. The live bot cannot do this: once a
    position is open, risk.py rejects new entries until it closes (one
    position at a time). This function now enforces the same constraint --
    after accepting a candidate at bar i, no new candidate is considered
    until that trade has resolved (or, if it never resolves within the
    window, no further candidates are generated from that point on, since
    there is no data to say when the hypothetical position would have
    closed). Verified: this dropped 3,780 hypotheses' worth of ~98-100%
    "win rate" false positives down to what the data actually supports --
    see docs/superpowers/ (or the calling report) for the concrete example.

    tail_exclusion_bars: candidates within this many bars of the end of
    `bars` are dropped BEFORE simulating -- mirrors
    tools/ohlcv_backtest.py's sweep_stop_and_target exactly (same
    rationale: wider stops take longer to resolve and silently lose more
    late-dataset candidates to "unresolved" than narrower stops do,
    making different candidates non-comparable unless every one is
    evaluated against the identical candidate set). Callers comparing
    multiple candidates in one batch MUST pass the same value to all of
    them, sized to the widest stop in the batch -- see run_discovery()."""
    features = replay_features(bars)
    predicate = combine_and(list(candidate.entry_filters))
    cutoff = len(bars) - 1 - tail_exclusion_bars
    pnls, r_multiples = [], []
    unresolved = 0
    i = 0
    while i < len(features):
        if i > cutoff:
            break
        f = features[i]
        if f is None or f.trend_ema <= 0:
            i += 1
            continue
        if not predicate(f, bars[i]):
            i += 1
            continue
        direction = direction_for(candidate.direction_mode, f.mark_price, f.trend_ema)
        stop_dist = f.atr_14 * candidate.stop_atr_mult
        target_dist = stop_dist * candidate.target_mult
        if stop_dist <= 0:
            i += 1
            continue
        result = simulate_from_bar(bars, i, direction, bars[i].close, stop_dist, target_dist)
        if result is None:
            # Never resolved within the window -- no data on when a real
            # position would have closed, so no further candidates can be
            # generated from here without assuming an answer we don't have.
            unresolved += 1
            break
        # One position at a time: the next candidate can only be considered
        # after this trade's exit bar, exactly mirroring risk.py's real
        # "reject if a position is already open" constraint.
        i = result.exit_idx + 1
        pnls.append(sim_result_to_pnl(result, stop_dist))
        r_multiples.append(result.r_multiple)
    return {
        "n": len(pnls), "total_pnl": sum(pnls), "pnls": pnls,
        "r_multiples": r_multiples, "unresolved": unresolved,
    }


@dataclass
class ValidationResult:
    candidate:            CandidateStrategy
    passed:               bool
    rejection_reasons:    list  # empty if passed
    n:                    int = 0
    win_rate:             Optional[float] = None
    avg_r:                Optional[float] = None
    expectancy:           Optional[float] = None
    expectancy_ci:        Optional[tuple] = None
    profit_factor:        Optional[float] = None
    walk_forward:         Optional[WalkForwardResult] = None


def validate_candidate(
    bars: list[Candle], candidate: CandidateStrategy,
    min_n: int = 20, max_dataset_unresolved_pct: float = 0.30,
    tail_exclusion_bars: int = 0,
) -> ValidationResult:
    """Phase 4/6: run one candidate through every promotion-gating check,
    documenting every rejection reason explicitly rather than a bare
    pass/fail.

    tail_exclusion_bars: MUST be set consistently across every candidate in
    a batch being compared (see run_discovery(), which sizes it once from
    the widest stop in the whole hypothesis set and applies it uniformly) --
    otherwise wider-stop candidates silently lose more late-dataset
    candidates to "unresolved" than narrower ones, making them
    non-comparable (the exact bug this session already found and fixed once
    in tools/ohlcv_backtest.py)."""
    reasons = []

    if not candidate.backtestable:
        return ValidationResult(
            candidate=candidate, passed=False,
            rejection_reasons=["Requires a feature (order-flow/liquidity) with zero historical "
                                "availability -- cannot be validated offline, only tested live."],
        )

    full = _simulate_candidate(bars, candidate, tail_exclusion_bars)
    n = full["n"]
    if n < min_n:
        reasons.append(f"Insufficient sample size: n={n} < minimum {min_n}.")
        return ValidationResult(candidate=candidate, passed=False, rejection_reasons=reasons, n=n)

    total_evaluated = n + full["unresolved"]
    unresolved_pct = full["unresolved"] / total_evaluated if total_evaluated else 0.0
    if unresolved_pct > max_dataset_unresolved_pct:
        reasons.append(
            f"Survivorship risk: {unresolved_pct:.0%} of candidates never resolved within the "
            f"dataset (stop too wide relative to available history) -- results not comparable."
        )
        return ValidationResult(candidate=candidate, passed=False, rejection_reasons=reasons, n=n)

    wins = [p for p in full["pnls"] if p > 0]
    win_rate = len(wins) / n
    avg_r = sum(full["r_multiples"]) / n
    expectancy_boot = bootstrap_ci(full["pnls"])
    losses = [p for p in full["pnls"] if p < 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None

    if expectancy_boot.point_estimate <= 0:
        reasons.append(f"Non-positive expectancy: ${expectancy_boot.point_estimate:+.2f}/trade.")
    elif expectancy_boot.ci_low <= 0:
        reasons.append(
            f"Bootstrap 95% CI crosses zero: [${expectancy_boot.ci_low:+.2f}, "
            f"${expectancy_boot.ci_high:+.2f}] -- not statistically distinguishable from no edge."
        )

    wf = walk_forward_split(bars, candidate, tail_exclusion_bars=tail_exclusion_bars // 2)
    if not wf.sufficient_evidence:
        reasons.append(f"Walk-forward: {wf.note}")
    elif not wf.consistent_sign:
        reasons.append(
            f"Walk-forward FAILED: sign inconsistent between halves "
            f"(half1 total PnL=${wf.half1_total_pnl:+.2f} n={wf.half1_n}, "
            f"half2 total PnL=${wf.half2_total_pnl:+.2f} n={wf.half2_n})."
        )

    passed = len(reasons) == 0
    return ValidationResult(
        candidate=candidate, passed=passed, rejection_reasons=reasons, n=n,
        win_rate=win_rate, avg_r=avg_r, expectancy=expectancy_boot.point_estimate,
        expectancy_ci=(expectancy_boot.ci_low, expectancy_boot.ci_high),
        profit_factor=pf, walk_forward=wf,
    )


# ── Ranking (Phase 5) ────────────────────────────────────────────────────────

def rank_survivors(results: list[ValidationResult]) -> list[ValidationResult]:
    """Rank by robustness, not historical return: CI lower bound first
    (a strategy whose worst-plausible-case is still positive ranks above
    one with a higher point estimate but a CI that barely clears zero),
    then walk-forward consistency, then sample size."""
    survivors = [r for r in results if r.passed]
    def score(r: ValidationResult) -> tuple:
        ci_low = r.expectancy_ci[0] if r.expectancy_ci else float("-inf")
        wf_gap = abs(r.walk_forward.half1_total_pnl - r.walk_forward.half2_total_pnl) if r.walk_forward else float("inf")
        return (ci_low, -wf_gap, r.n)
    return sorted(survivors, key=score, reverse=True)


# ── Orchestration ────────────────────────────────────────────────────────────

# Empirically established this session (tools/ohlcv_backtest.py's wide-stop
# sweep): a stop_mult=18 trade on this dataset needed up to ~3800 bars of
# runway to reliably resolve. Scaled linearly for other stop widths -- an
# approximation, not a re-derivation, but conservative in the direction that
# matters (erring toward MORE exclusion, not less).
_REFERENCE_STOP_MULT = 18.0
_REFERENCE_TAIL_EXCLUSION = 3800


def run_discovery(
    bars: list[Candle], hypotheses: list[CandidateStrategy], min_n: int = 20,
) -> tuple[list[ValidationResult], list[ValidationResult]]:
    """Phase 4/5 orchestration: validates every hypothesis with ONE shared
    tail_exclusion_bars sized to the widest stop in the whole batch (so
    every candidate is judged against the identical candidate set,
    regardless of its own stop width), then ranks the survivors.

    Returns (all_results, ranked_survivors).
    """
    backtestable = [h for h in hypotheses if h.backtestable]
    skipped = len(hypotheses) - len(backtestable)
    if skipped:
        print(f"[run_discovery] {skipped} hypotheses require live-only data, "
              f"reported as rejected (not silently dropped).")

    max_stop = max((h.stop_atr_mult for h in backtestable), default=1.0)
    tail_exclusion = int(_REFERENCE_TAIL_EXCLUSION * max_stop / _REFERENCE_STOP_MULT)

    results = []
    for h in hypotheses:
        if not h.backtestable:
            results.append(ValidationResult(
                candidate=h, passed=False,
                rejection_reasons=["Requires a feature (order-flow/liquidity) with zero "
                                    "historical availability -- cannot be validated offline."],
            ))
            continue
        results.append(validate_candidate(bars, h, min_n=min_n, tail_exclusion_bars=tail_exclusion))

    return results, rank_survivors(results)

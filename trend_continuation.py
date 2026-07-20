# trend_continuation.py
from __future__ import annotations
import math
from collections import deque
from dataclasses import dataclass

from models import FeatureSnapshot, Regime
from strategy_base import BaseStrategy, StrategyResult

_STRATEGY_ID = "trend_continuation"

# ── TrendContinuation V2 research modules ────────────────────────────────────
# Three independently-flagged additions to the V1 entry hypothesis, approved
# 2026-07-20 as a simplified subset of the original six-module V2 design (HTF
# filter, pullback+reclaim, and market structure confirmation were deferred as
# redundant/unproven -- see the complexity-audit review). Every flag defaults
# to False; with all three False, analyse() is required to behave identically
# to the pre-V2 code (see test_v2_default_construction_matches_v1_diagnostic_keys_exactly).
#
# All numeric thresholds below are marked TIER 2 PLACEHOLDER: they exist only
# so this code is runnable and testable. They are explicitly NOT validated,
# tuned, or optimized values -- per the approved research process, the
# algorithm is fixed here; the numbers are a pending research question.

_OFI_PERSISTENCE_BARS       = 5      # TIER 2 PLACEHOLDER -- consecutive aligned bars required
_COMPRESSION_LOOKBACK       = 20     # TIER 2 PLACEHOLDER -- bars examined for prior compression
_COMPRESSION_MIN_BARS       = 5      # TIER 2 PLACEHOLDER -- how many of those must show compression
_COMPRESSION_CEILING        = 30.0   # TIER 2 PLACEHOLDER -- bandwidth_percentile counted as "compressed"
_EXPANSION_ATR_CEILING      = 90.0   # TIER 2 PLACEHOLDER -- atr_percentile above this = already-extreme, blocked
_FEE_GATE_PROJECTION_MULT   = 1.0    # reuses the strategy's own tp1_atr_mult, not a new invented number
_FEE_GATE_MIN_RATIO         = 1.0    # TIER 2 PLACEHOLDER -- move-to-fee-cost ratio required to "pass" (observation only)


@dataclass
class TrendContinuationV2Config:
    """Independent, no-interaction feature flags for the V2 research modules.
    Every flag defaults off. Disabling a flag must be a true no-op -- no
    partial computation, no diagnostic keys added -- not merely 'computed
    and ignored'."""
    ofi_persistence_enabled:       bool = False
    compression_transition_enabled: bool = False
    fee_gate_enabled:              bool = False

# Trend regime: tighter stop (1.0x ATR), moderate trail (1.5x), lower threshold (70)
TREND_REGIME = Regime(
    label="T",
    stop_mult=1.0,
    trail_mult=1.5,
    score_threshold=70.0,
    urgency_mult=1.0,
)

_MIN_BANDWIDTH_PCT = 50.0   # must be in expansion, not squeeze
_MIN_ATR_PCT       = 35.0   # volatility must be present (not a dead market)
_MIN_VOLUME_PCT    = 50.0   # above-average volume required
_MIN_AGGRESSION    = 0.60   # buy (or sell) pct threshold
_SCORE_THRESHOLD   = 80.0   # raised from 70: 70-80 bucket was -3.06R on 12 trades
# Independently re-verified 2026-07-17 against the current 39-position dataset:
# score 70-80 (11 trades) = -$304.57 net, confirming the original claim. But
# score >= 80 (13 trades) is STILL -$305.46 net (46% win rate) — raising the
# floor removed the worst bucket without making the survivors profitable.
# entry_score has ~zero linear correlation with outcome (r=-0.03, n=39).
# Conclusion: this threshold is a real, justified exclusion — not sufficient
# on its own. The score components measure "is momentum happening now", not
# "will it follow through" — a higher-timeframe trend-alignment filter is
# under evaluation as a complementary signal (see project analysis notes).


def _tanh_norm(value: float, sigma: float) -> float:
    if sigma <= 0:
        return 50.0
    return math.tanh(value / sigma) * 50 + 50


class TrendContinuationStrategy(BaseStrategy):
    """Trend continuation: fires during bandwidth expansion (bandwidth_pct >= 50).

    Intentionally targets the market conditions that CompressionBreakoutStrategy
    ignores. Uses its own OFI history for adaptive normalisation.
    """

    def __init__(
        self,
        instrument: object | None = None,
        v2_config: TrendContinuationV2Config | None = None,
    ) -> None:
        self._ofi_history: deque[float] = deque(maxlen=100)
        self._v2 = v2_config or TrendContinuationV2Config()
        self._instrument = instrument
        if self._v2.fee_gate_enabled and self._instrument is None:
            raise ValueError(
                "TrendContinuationV2Config.fee_gate_enabled=True requires an "
                "`instrument` to be passed to TrendContinuationStrategy() -- "
                "the fee gate needs contract_size/fee_taker_pct and must "
                "never silently skip its computation."
            )
        # V2 rolling state -- maintained unconditionally every bar (see
        # analyse()), independent of which flags are enabled, so a flag
        # flipped mid-session has real history immediately, not an empty buffer.
        self._long_ofi_streak = 0
        self._short_ofi_streak = 0
        self._bandwidth_history: deque[float] = deque(maxlen=_COMPRESSION_LOOKBACK)

    @property
    def strategy_id(self) -> str:
        return _STRATEGY_ID

    def _sigma(self) -> float:
        if len(self._ofi_history) < 2:
            return 1.0
        lst = list(self._ofi_history)
        mean = sum(lst) / len(lst)
        return math.sqrt(sum((v - mean) ** 2 for v in lst) / len(lst)) or 1.0

    def _score(self, features: FeatureSnapshot, direction: str) -> float:
        f = features
        is_long = direction == "long"
        sigma = self._sigma()

        ofi_val   = f.weighted_ofi if is_long else -f.weighted_ofi
        ofi_score = _tanh_norm(ofi_val, sigma)

        aggr_score = (f.aggressive_buy_pct if is_long else f.aggressive_sell_pct) * 100

        # VWAP alignment: 100 if price is on the trend side of VWAP, else 50
        if f.vwap > 0:
            vwap_aligned = (f.mark_price > f.vwap) if is_long else (f.mark_price < f.vwap)
            vwap_score = 100.0 if vwap_aligned else 50.0
        else:
            vwap_score = 50.0

        vol_score = f.volume_percentile

        # ATR expansion: 100 at 50th percentile, capped at 100
        atr_exp_score = min(100.0, f.atr_percentile * 2.0)

        bw_exp_score = f.bandwidth_percentile

        return (
            ofi_score    * 0.30 +
            aggr_score   * 0.25 +
            vwap_score   * 0.15 +
            vol_score    * 0.15 +
            atr_exp_score * 0.10 +
            bw_exp_score * 0.05
        )

    def analyse(self, features: FeatureSnapshot) -> StrategyResult | None:
        f = features
        self._ofi_history.append(f.weighted_ofi)

        # V2 rolling state -- unconditional every bar (mirrors the existing
        # _ofi_history.append() line above), so persistence streaks and the
        # compression-history buffer stay accurate even on bars V1's own
        # gates below would reject. `prior_bandwidth_history` captures the
        # window as it stood BEFORE this bar, matching the approved
        # definition ("lookback window immediately preceding the current bar").
        prior_bandwidth_history = list(self._bandwidth_history)
        self._bandwidth_history.append(f.bandwidth_percentile)

        long_aligned_this_bar  = (f.weighted_ofi > 0 and f.aggressive_buy_pct  > _MIN_AGGRESSION)
        short_aligned_this_bar = (f.weighted_ofi < 0 and f.aggressive_sell_pct > _MIN_AGGRESSION)
        self._long_ofi_streak  = self._long_ofi_streak + 1 if long_aligned_this_bar else 0
        self._short_ofi_streak = self._short_ofi_streak + 1 if short_aligned_this_bar else 0

        # Must be in expansion (opposite of squeeze)
        if f.bandwidth_percentile < _MIN_BANDWIDTH_PCT:
            return None

        # Must have meaningful volatility
        if f.atr_percentile < _MIN_ATR_PCT:
            return None

        # Must have above-average volume
        if f.volume_percentile < _MIN_VOLUME_PCT:
            return None

        # Determine direction from flow
        long_ok  = (f.weighted_ofi > 0 and f.delta_vol > 0
                    and f.aggressive_buy_pct  > _MIN_AGGRESSION)
        short_ok = (f.weighted_ofi < 0 and f.delta_vol < 0
                    and f.aggressive_sell_pct > _MIN_AGGRESSION)

        if not long_ok and not short_ok:
            return None

        if long_ok:
            direction = "long"
        else:
            direction = "short"

        # V2: multi-bar order-flow persistence. Replaces nothing -- this is
        # an ADDITIONAL requirement layered on top of V1's own single-bar
        # long_ok/short_ok check above (unchanged), only ever active when
        # explicitly enabled.
        if self._v2.ofi_persistence_enabled:
            streak = self._long_ofi_streak if direction == "long" else self._short_ofi_streak
            if streak < _OFI_PERSISTENCE_BARS:
                return None

        # V2: compression -> expansion transition. Same additive relationship
        # to V1's existing bandwidth/ATR gates above.
        if self._v2.compression_transition_enabled:
            if not self._compression_transition_valid(prior_bandwidth_history, f):
                return None

        confidence = self._score(f, direction)
        if confidence < _SCORE_THRESHOLD:
            return None

        diagnostic = {
            "bandwidth_pct": round(f.bandwidth_percentile, 1),
            "atr_pct":       round(f.atr_percentile, 1),
            "volume_pct":    round(f.volume_percentile, 1),
            "ofi":           round(f.weighted_ofi, 2),
        }
        # V2 telemetry on the winning-signal path only, using the diagnostic
        # dict's existing, unmodified pass-through to research_ledger.jsonl
        # (research_ledger.py logs sig.diagnostic verbatim -- no new logging
        # infrastructure). Rejections from these two gates are NOT separately
        # logged: doing so would require touching signal_engine.py's shared
        # rejection-funnel, which is out of scope for this change.
        if self._v2.ofi_persistence_enabled:
            diagnostic["ofi_persistence_streak"] = (
                self._long_ofi_streak if direction == "long" else self._short_ofi_streak
            )
        if self._v2.compression_transition_enabled:
            diagnostic["compression_transition_active"] = True
        # V2: fee-aware gate, OBSERVATION MODE ONLY. Computed and logged here,
        # never consulted above to decide whether to return None -- there is
        # no code path in this file where fee_gate_would_reject can affect
        # execution. See _fee_gate_diagnostics()'s docstring.
        if self._v2.fee_gate_enabled:
            diagnostic.update(self._fee_gate_diagnostics(f))

        return StrategyResult(
            strategy_id=_STRATEGY_ID,
            direction=direction,
            confidence=confidence,
            stop_distance=f.atr_14 * TREND_REGIME.stop_mult,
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
            regime=TREND_REGIME,
            features=features,
            diagnostic=diagnostic,
        )

    def _compression_transition_valid(
        self, prior_bandwidth_history: list[float], f: FeatureSnapshot,
    ) -> bool:
        """TIER 2 PLACEHOLDER thresholds -- algorithm fixed, numbers pending
        validation (see module-level constants). Valid iff (a) a genuine
        prior compression phase is present in the lookback window, AND
        (b) the current bar is expanding but not yet in the extreme ATR
        tail -- the exact condition this session's forensic reviews
        identified as where losses concentrate."""
        compressed_bars = sum(1 for bw in prior_bandwidth_history if bw < _COMPRESSION_CEILING)
        had_compression = compressed_bars >= _COMPRESSION_MIN_BARS
        current_expanding_not_extreme = (
            f.bandwidth_percentile >= _MIN_BANDWIDTH_PCT
            and f.atr_percentile < _EXPANSION_ATR_CEILING
        )
        return had_compression and current_expanding_not_extreme

    def _fee_gate_diagnostics(self, f: FeatureSnapshot) -> dict:
        """OBSERVATION MODE ONLY. Computes and returns diagnostic values for
        logging -- the return value is never read by analyse() to decide
        whether to reject a signal. Reuses risk.py's exact round-trip-fee
        sub-term (2 * mark_price * fee_taker_pct), isolated from the
        stop-distance term risk.py combines it with, since this gate's
        question is specifically 'does the projected move clear fees',
        not the full sizing-risk calculation."""
        contract_size = self._instrument.contract_size
        fee_taker_pct = self._instrument.fee_taker_pct
        projected_move = f.atr_14 * _FEE_GATE_PROJECTION_MULT
        projected_gross_per_contract = projected_move * contract_size
        fee_cost_per_contract = 2 * f.mark_price * fee_taker_pct * contract_size
        ratio = (projected_gross_per_contract / fee_cost_per_contract
                 if fee_cost_per_contract > 0 else 0.0)
        return {
            "fee_gate_projected_move":     round(projected_move, 2),
            "fee_gate_projected_cost":     round(fee_cost_per_contract, 6),
            "fee_gate_move_to_cost_ratio": round(ratio, 3),
            "fee_gate_would_reject":       ratio < _FEE_GATE_MIN_RATIO,
        }

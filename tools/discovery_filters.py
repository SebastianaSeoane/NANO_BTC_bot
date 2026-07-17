"""tools/discovery_filters.py — Reusable filter primitives for the Strategy
Discovery Engine (Phase 2 of the Strategy Discovery Platform).

A Filter is a named, tagged predicate over a FeatureSnapshot. Strategies are
composed by AND-combining filters, rather than hardcoding entry logic per
strategy file (see discovery_engine.py). Filters are explicitly tagged
`backtestable` -- some features this platform computes live (weighted_ofi,
aggression, book_pressure, spread_bps, top5 depth) have zero historical
availability (tools/ohlcv_backtest.py's synthetic MarketSnapshot leaves
bids/asks/last_trades empty, so these fields are neutral/zero fallbacks in
replay, not real values -- documented there since this session's earlier
backtester build). A filter that requires one of these fields is defined
here (so future live-only strategies can still be expressed declaratively)
but is marked backtestable=False and the discovery engine must refuse to
backtest it rather than silently evaluate it against fake data.

Read-only. Does not modify and is not imported by any production strategy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from models import Candle, FeatureSnapshot

# Fields FeatureSnapshot only has REAL values for when computed by
# tools/ohlcv_backtest.py's replay_features() (synthetic snapshot, empty
# book/trade data) -- everything else is a neutral/zero fallback in replay.
OHLCV_DERIVABLE_FIELDS = frozenset({
    "atr_14", "atr_percentile", "bandwidth", "bandwidth_percentile",
    "volume_percentile", "trend_ema", "mark_price", "bb_upper", "bb_mid", "bb_lower",
})


@dataclass(frozen=True)
class Filter:
    name:          str
    category:      str    # "volatility" | "trend" | "momentum" | "mean_reversion" | "breakout" | "volume" | "order_flow" | "liquidity"
    requires:      frozenset  # FeatureSnapshot field names this filter reads
    predicate:     Callable[[FeatureSnapshot, Candle], bool]
    description:   str = ""

    @property
    def backtestable(self) -> bool:
        return self.requires.issubset(OHLCV_DERIVABLE_FIELDS)


def combine_and(filters: list[Filter]) -> Callable[[FeatureSnapshot, Candle], bool]:
    """AND-combine a list of filter predicates into one."""
    def combined(f: FeatureSnapshot, bar: Candle) -> bool:
        return all(flt.predicate(f, bar) for flt in filters)
    return combined


# ── Volatility filters (backtestable: atr_percentile is OHLCV-derivable) ────

def atr_percentile_above(threshold: float) -> Filter:
    return Filter(
        name=f"atr_pct>{threshold:.0f}", category="volatility",
        requires=frozenset({"atr_percentile"}),
        predicate=lambda f, b: f.atr_percentile > threshold,
        description=f"ATR percentile above {threshold:.0f} (expanding/high volatility regime)",
    )


def atr_percentile_below(threshold: float) -> Filter:
    return Filter(
        name=f"atr_pct<{threshold:.0f}", category="volatility",
        requires=frozenset({"atr_percentile"}),
        predicate=lambda f, b: f.atr_percentile < threshold,
        description=f"ATR percentile below {threshold:.0f} (contracting/low volatility regime)",
    )


# ── Breakout / mean-reversion filters (bandwidth = Bollinger %B width) ──────

def bandwidth_percentile_above(threshold: float) -> Filter:
    return Filter(
        name=f"bandwidth_pct>{threshold:.0f}", category="breakout",
        requires=frozenset({"bandwidth_percentile"}),
        predicate=lambda f, b: f.bandwidth_percentile > threshold,
        description=f"Bandwidth percentile above {threshold:.0f} (expansion -- bands already wide)",
    )


def bandwidth_percentile_below(threshold: float) -> Filter:
    return Filter(
        name=f"bandwidth_pct<{threshold:.0f}", category="mean_reversion",
        requires=frozenset({"bandwidth_percentile"}),
        predicate=lambda f, b: f.bandwidth_percentile < threshold,
        description=f"Bandwidth percentile below {threshold:.0f} (compression/squeeze setup)",
    )


# ── Volume filters ───────────────────────────────────────────────────────────

def volume_percentile_above(threshold: float) -> Filter:
    return Filter(
        name=f"volume_pct>{threshold:.0f}", category="volume",
        requires=frozenset({"volume_percentile"}),
        predicate=lambda f, b: f.volume_percentile > threshold,
        description=f"Volume percentile above {threshold:.0f} (participation confirms the move)",
    )


# ── Trend filters (direction is handled separately by DirectionRule, these
# filters only gate WHETHER to consider an entry, not which side) ──────────

def trend_strength_above(threshold_pct: float) -> Filter:
    """abs(mark_price - trend_ema) / trend_ema > threshold_pct -- a real,
    OHLCV-derivable measure of how far price has moved from the 4h trend
    proxy, independent of direction."""
    return Filter(
        name=f"trend_strength>{threshold_pct:.2%}", category="trend",
        requires=frozenset({"mark_price", "trend_ema"}),
        predicate=lambda f, b: (
            f.trend_ema > 0 and abs(f.mark_price - f.trend_ema) / f.trend_ema > threshold_pct
        ),
        description=f"Price displaced from trend_ema by more than {threshold_pct:.2%}",
    )


# ── Order-flow / liquidity filters — DEFINED for framework completeness and
# future live use, explicitly marked NOT backtestable with data available
# today. The discovery engine must refuse to backtest these, not silently
# evaluate them against neutral/zero fallback values. ───────────────────────

def weighted_ofi_aligned(direction: str) -> Filter:
    return Filter(
        name=f"weighted_ofi_aligned_{direction}", category="order_flow",
        requires=frozenset({"weighted_ofi"}),
        predicate=lambda f, b: (f.weighted_ofi > 0) == (direction == "long"),
        description="Order-book imbalance favors this direction (NOT backtestable offline -- "
                     "requires historical order-book snapshots, zero public availability, see "
                     "tools/ohlcv_backtest.py's module docstring)",
    )


def spread_below(threshold_bps: float) -> Filter:
    return Filter(
        name=f"spread_bps<{threshold_bps:.1f}", category="liquidity",
        requires=frozenset({"spread_bps"}),
        predicate=lambda f, b: f.spread_bps < threshold_bps,
        description="Tight spread / liquid conditions (NOT backtestable offline -- requires "
                     "historical bid/ask, not just OHLCV)",
    )


def aggression_aligned(direction: str) -> Filter:
    return Filter(
        name=f"aggression_aligned_{direction}", category="order_flow",
        requires=frozenset({"aggressive_buy_pct", "aggressive_sell_pct"}),
        predicate=lambda f, b: (
            (f.aggressive_buy_pct > 0.5) if direction == "long" else (f.aggressive_sell_pct > 0.5)
        ),
        description="Trade-tape aggression favors this direction (NOT backtestable offline -- "
                     "requires historical trade-tape side data, not just OHLCV)",
    )


# Full registry -- used by discovery_engine.py's hypothesis generator.
BACKTESTABLE_FILTER_FACTORIES: dict = {
    "atr_percentile_above": atr_percentile_above,
    "atr_percentile_below": atr_percentile_below,
    "bandwidth_percentile_above": bandwidth_percentile_above,
    "bandwidth_percentile_below": bandwidth_percentile_below,
    "volume_percentile_above": volume_percentile_above,
    "trend_strength_above": trend_strength_above,
}

LIVE_ONLY_FILTER_FACTORIES: dict = {
    "weighted_ofi_aligned": weighted_ofi_aligned,
    "spread_below": spread_below,
    "aggression_aligned": aggression_aligned,
}

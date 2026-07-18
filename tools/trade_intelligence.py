"""tools/trade_intelligence.py — Trade Intelligence Engine.

Turns every completed trade into one labeled research observation and runs
statistically-honest analysis on top: feature importance (logistic
regression, gradient boosting, permutation importance, SHAP), regime/strategy
expectancy breakdowns with bootstrap confidence intervals, unsupervised
regime discovery (clustering), and probability calibration.

Read-only, offline research tool. Never imported by production code.
Reuses PerformanceTracker._group_by_position (the existing, already-reviewed
definition of "one logical trade") rather than reimplementing that grouping.

STATISTICAL HONESTY IS THE POINT OF THIS MODULE, NOT A CAVEAT ON TOP OF IT.
Every analysis is gated behind an explicit minimum-sample-size threshold
(documented next to each constant, with its rationale) and returns an
explicit "insufficient evidence" result — never a silently-overfit answer —
when the threshold isn't met. As of 2026-07-17 the real trade log has far
fewer trades than any of these thresholds require; every analysis below is
expected to report insufficient evidence today. That is correct behavior,
not a bug: this module is infrastructure for the dataset this platform will
accumulate going forward, not a generator of confident-sounding numbers from
a dataset too small to support them.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import warnings
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from models import TradeStats
from performance import PerformanceTracker

logger = logging.getLogger(__name__)

_DEFAULT_TRADES_PATH = Path("logs/trades.jsonl")
_DEFAULT_LEDGER_PATH = Path("logs/research_ledger.jsonl")

# ── Minimum-sample thresholds ────────────────────────────────────────────────
# Each threshold has a stated rationale. These are not tuned to make today's
# data pass -- today's data is expected to fail nearly all of them.

MIN_N_FOR_GROUP_STATS = 20
# Rule of thumb: a win-rate estimate from fewer than ~20 trades has a
# binomial standard error too wide to distinguish from a coin flip in most
# realistic cases (e.g. at p=0.5, n=20 gives a ~11-point-wide 95% CI half-width).

MIN_EVENTS_PER_FEATURE = 10
# Standard "events per variable" floor for logistic regression (Peduzzi et al.
# 1996 and follow-ups): fewer than ~10 events of the minority class per
# predictor produces unstable, overfit coefficients.

MIN_N_FOR_CLUSTERING = 30
# k-means with k clusters needs enough points that each cluster can contain
# more than a handful of observations; below this, "clusters" are just noise
# partitions of a small sample.

MIN_N_FOR_BOOTSTRAP = 10
# Bootstrap resampling from fewer than ~10 original observations just
# reproduces the same handful of values in every resample -- the CI it
# produces is an artifact of the resampling, not a real interval.


# ── Observation schema ───────────────────────────────────────────────────────

@dataclass
class Observation:
    """One completed, closed trade (partial legs already grouped into one
    logical position via PerformanceTracker._group_by_position) -- one
    labeled research observation."""
    ts:                  float
    strategy_id:         str
    direction:           str
    entry_price:         float
    exit_price:          float
    contracts:           int
    regime:              str
    exit_reason:         str
    duration_s:          float
    net_r:               float
    net_pnl:             float
    fees:                float
    slippage_bps:        float
    mfe_r:               float
    mae_r:               float
    is_maker:            bool
    win:                 bool
    # Entry parameters (from trades.jsonl only)
    entry_score:         float
    bandwidth_pct:       float
    volume_pct:          float
    ofi:                 float
    risk_dollars:        float
    trend_ema:           float
    # Feature-vector enrichment from research_ledger.jsonl's richer entry
    # snapshot, matched best-effort (see _match_ledger_entry). None where no
    # match was found -- never silently fabricated.
    enriched:            bool
    atr:                 Optional[float] = None
    atr_pct:             Optional[float] = None
    weighted_ofi:        Optional[float] = None
    book_pressure:       Optional[float] = None
    queue_imbalance:     Optional[float] = None
    aggressive_buy_pct:  Optional[float] = None
    spread_bps:          Optional[float] = None
    funding_rate:        Optional[float] = None
    vwap:                Optional[float] = None
    open_interest:       Optional[float] = None
    tp1_atr_mult:        Optional[float] = None
    tp2_atr_mult:        Optional[float] = None
    score:               Optional[float] = None


# Known, currently-unfillable gaps -- documented rather than silently absent.
# top5_bid_depth_usd / top5_ask_depth_usd ("liquidity" / "order book state" as
# literally requested) are computed live in feature_store.py but are not
# persisted to either logs/trades.jsonl or logs/research_ledger.jsonl. They
# cannot be reconstructed retroactively. Recommend adding them to
# ResearchLedger.record_entry in a future, separately-reviewed change --
# not done here, since this session's mandate freezes production files.
UNRECOVERABLE_FIELDS = ["top5_bid_depth_usd", "top5_ask_depth_usd"]


# ── Loading & building observations ──────────────────────────────────────────

def _load_trade_stats(path: Path) -> list[TradeStats]:
    stats: list[TradeStats] = []
    if not path.exists():
        return stats
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                stats.append(TradeStats(**json.loads(line)))
            except Exception:
                logger.exception("trade_intelligence: skipping malformed row in %s", path)
    return stats


def _load_ledger_entries(path: Path) -> list[dict]:
    """Load only 'entry' events from the research ledger, for enrichment
    matching. Orphaned entries (see module docstring -- manual_controller.py
    does not call ledger.record_exit) are harmless here: we are matching
    FROM trades.jsonl exits back TO ledger entries, an orphan entry with no
    real trades.jsonl counterpart just never gets matched."""
    entries: list[dict] = []
    if not path.exists():
        return entries
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("event") == "entry":
                entries.append(d)
    return entries


def _match_ledger_entry(
    trade: TradeStats, ledger_entries: list[dict], used: set[int], tolerance_s: float = 5.0
) -> Optional[dict]:
    """Best-effort match of a grouped trade back to its research_ledger entry
    snapshot, by (strategy_id family, direction, entry price, contracts) and
    a timestamp within tolerance_s of the trade's ts minus its duration.
    `used` tracks already-claimed ledger record indices so two different
    trades never match the same entry snapshot."""
    approx_entry_ts = trade.ts - trade.duration_s
    # strategy_id in trades.jsonl can be "manual(x)" for manual closes, or the
    # bare strategy name for algo-driven ones -- match on the algo name.
    strat = trade.strategy_id
    if strat.startswith("manual(") and strat.endswith(")"):
        strat = strat[len("manual("):-1]
    best_idx, best_dt = None, tolerance_s
    for i, e in enumerate(ledger_entries):
        if i in used:
            continue
        if e.get("strategy_id") != strat:
            continue
        if e.get("direction") != trade.direction:
            continue
        if abs(e.get("entry_price", -1e18) - trade.entry) > 1e-6:
            continue
        dt = abs(e.get("ts", 0.0) - approx_entry_ts)
        if dt < best_dt:
            best_idx, best_dt = i, dt
    if best_idx is not None:
        used.add(best_idx)
        return ledger_entries[best_idx]
    return None


def build_observations(
    trades_path: Path = _DEFAULT_TRADES_PATH,
    ledger_path: Path = _DEFAULT_LEDGER_PATH,
) -> list[Observation]:
    """Build the labeled-observation dataset from real logs.

    Grouping partial-fill legs (TP1/TP2/runner-or-stop) into one logical
    trade reuses PerformanceTracker._group_by_position exactly -- the same
    definition already used for win-rate/profit-factor reporting elsewhere
    in this codebase -- rather than redefining "one trade" differently here.
    """
    raw = _load_trade_stats(trades_path)
    grouped = PerformanceTracker()._group_by_position(raw)
    # _group_by_position sums pnl/fees across a position's legs but leaves
    # r_multiple as the LAST leg's own partial r, not the position's total --
    # same fix already applied in tools/institutional_audit.py's
    # reprocess_and_group; keeping both tools' r_multiple semantics identical.
    grouped = [
        replace(t, r_multiple=round(t.pnl / t.risk_dollars, 4) if t.risk_dollars > 0 else 0.0)
        for t in grouped
    ]
    ledger_entries = _load_ledger_entries(ledger_path)
    used: set[int] = set()

    observations: list[Observation] = []
    for t in grouped:
        match = _match_ledger_entry(t, ledger_entries, used)
        obs = Observation(
            ts=t.ts, strategy_id=t.strategy_id, direction=t.direction,
            entry_price=t.entry, exit_price=t.exit, contracts=t.contracts,
            regime=t.regime, exit_reason=t.exit_reason, duration_s=t.duration_s,
            net_r=t.r_multiple, net_pnl=t.pnl, fees=t.fees,
            slippage_bps=t.slippage_bps, mfe_r=t.mfe_r, mae_r=t.mae_r,
            is_maker=t.is_maker, win=t.pnl > 0,
            entry_score=t.entry_score, bandwidth_pct=t.bandwidth_pct,
            volume_pct=t.volume_pct, ofi=t.ofi, risk_dollars=t.risk_dollars,
            trend_ema=t.trend_ema,
            enriched=match is not None,
        )
        if match is not None:
            obs.atr = match.get("atr")
            obs.atr_pct = match.get("atr_pct")
            obs.weighted_ofi = match.get("weighted_ofi")
            obs.book_pressure = match.get("book_pressure")
            obs.queue_imbalance = match.get("queue_imbalance")
            obs.aggressive_buy_pct = match.get("aggressive_buy_pct")
            obs.spread_bps = match.get("spread_bps")
            obs.funding_rate = match.get("funding_rate")
            obs.vwap = match.get("vwap")
            obs.open_interest = match.get("open_interest")
            obs.tp1_atr_mult = match.get("tp1_atr_mult")
            obs.tp2_atr_mult = match.get("tp2_atr_mult")
            obs.score = match.get("score")
        observations.append(obs)
    return observations


# ── Bootstrap confidence intervals ───────────────────────────────────────────

@dataclass
class BootstrapResult:
    point_estimate: float
    ci_low: float
    ci_high: float
    n: int
    n_resamples: int
    confidence: float
    sufficient_evidence: bool
    note: str


def bootstrap_ci(
    values: list[float],
    statistic: Callable[[np.ndarray], float] = np.mean,
    n_resamples: int = 2000,
    confidence: float = 0.95,
    seed: int = 42,
) -> BootstrapResult:
    """Percentile bootstrap confidence interval for an arbitrary statistic.
    Pure numpy -- no dependency on any specific ML library."""
    n = len(values)
    if n < MIN_N_FOR_BOOTSTRAP:
        return BootstrapResult(
            point_estimate=float(statistic(np.array(values))) if n > 0 else float("nan"),
            ci_low=float("nan"), ci_high=float("nan"), n=n, n_resamples=n_resamples,
            confidence=confidence, sufficient_evidence=False,
            note=f"Insufficient evidence: n={n} < minimum {MIN_N_FOR_BOOTSTRAP} required for a bootstrap CI to mean anything.",
        )
    arr = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    resampled_stats = np.empty(n_resamples)
    for i in range(n_resamples):
        sample = rng.choice(arr, size=n, replace=True)
        resampled_stats[i] = statistic(sample)
    alpha = 1.0 - confidence
    lo, hi = np.percentile(resampled_stats, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return BootstrapResult(
        point_estimate=float(statistic(arr)), ci_low=float(lo), ci_high=float(hi),
        n=n, n_resamples=n_resamples, confidence=confidence,
        sufficient_evidence=True, note="",
    )


# ── Expectancy by group (strategy, regime, strategy×regime, etc.) ───────────

@dataclass
class GroupStats:
    key:                  Any
    n:                    int
    win_rate:             Optional[float]
    win_rate_ci:          Optional[tuple]
    expectancy:           Optional[float]
    expectancy_ci:        Optional[tuple]
    profit_factor:        Optional[float]
    sufficient_evidence:  bool
    note:                 str


def expectancy_by_group(
    observations: list[Observation], key_fn: Callable[[Observation], Any]
) -> dict[Any, GroupStats]:
    groups: dict[Any, list[Observation]] = {}
    for o in observations:
        groups.setdefault(key_fn(o), []).append(o)

    out: dict[Any, GroupStats] = {}
    for key, obs in groups.items():
        n = len(obs)
        pnls = [o.net_pnl for o in obs]
        sufficient = n >= MIN_N_FOR_GROUP_STATS
        if not sufficient:
            out[key] = GroupStats(
                key=key, n=n, win_rate=None, win_rate_ci=None,
                expectancy=None, expectancy_ci=None, profit_factor=None,
                sufficient_evidence=False,
                note=f"Insufficient evidence: n={n} < minimum {MIN_N_FOR_GROUP_STATS} for a usable group estimate.",
            )
            continue
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        wr_boot = bootstrap_ci([1.0 if p > 0 else 0.0 for p in pnls])
        exp_boot = bootstrap_ci(pnls)
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        pf = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
        out[key] = GroupStats(
            key=key, n=n,
            win_rate=len(wins) / n, win_rate_ci=(wr_boot.ci_low, wr_boot.ci_high),
            expectancy=exp_boot.point_estimate, expectancy_ci=(exp_boot.ci_low, exp_boot.ci_high),
            profit_factor=pf, sufficient_evidence=True, note="",
        )
    return out


# ── Feature importance (logistic regression, gradient boosting, permutation, SHAP) ──

@dataclass
class FeatureImportanceResult:
    sufficient_evidence:            bool
    note:                            str
    n_used:                         int
    n_wins:                         int
    n_losses:                       int
    features_used:                  list
    logistic_coefficients:          Optional[dict] = None
    permutation_importance:         Optional[dict] = None
    gradient_boosting_importance:   Optional[dict] = None
    shap_summary:                   Optional[dict] = None


def feature_importance(
    observations: list[Observation], feature_names: list[str]
) -> FeatureImportanceResult:
    """Trains a logistic regression + gradient boosting classifier predicting
    win/loss from the given features, then reports permutation importance
    and (if the shap package is available) SHAP values. Every step is gated
    on MIN_EVENTS_PER_FEATURE events of the MINORITY class -- if that isn't
    met, returns an explicit insufficient-evidence result rather than fitting
    a model on too little data."""
    rows = []
    for o in observations:
        vals = [getattr(o, f, None) for f in feature_names]
        if any(v is None for v in vals):
            continue
        rows.append((vals, 1 if o.win else 0))

    n = len(rows)
    n_wins = sum(y for _, y in rows)
    n_losses = n - n_wins
    minority = min(n_wins, n_losses)
    required = MIN_EVENTS_PER_FEATURE * max(1, len(feature_names))

    if minority < required:
        return FeatureImportanceResult(
            sufficient_evidence=False,
            note=(
                f"Insufficient evidence: {minority} events in the minority class "
                f"(wins={n_wins}, losses={n_losses}) across {len(feature_names)} "
                f"features, need >= {required} (={MIN_EVENTS_PER_FEATURE} x features, "
                "the standard events-per-variable floor for logistic regression)."
            ),
            n_used=n, n_wins=n_wins, n_losses=n_losses, features_used=feature_names,
        )

    from sklearn.linear_model import LogisticRegression
    from sklearn.ensemble import GradientBoostingClassifier
    from sklearn.inspection import permutation_importance
    from sklearn.preprocessing import StandardScaler

    X = np.array([r[0] for r in rows], dtype=float)
    y = np.array([r[1] for r in rows], dtype=int)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    logit = LogisticRegression(max_iter=1000)
    logit.fit(X_scaled, y)
    logistic_coefficients = dict(zip(feature_names, logit.coef_[0].tolist()))

    gbc = GradientBoostingClassifier(random_state=42)
    gbc.fit(X, y)
    gb_importance = dict(zip(feature_names, gbc.feature_importances_.tolist()))

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        perm = permutation_importance(gbc, X, y, n_repeats=30, random_state=42)
    perm_importance = dict(zip(feature_names, perm.importances_mean.tolist()))

    shap_summary = None
    try:
        import shap
        explainer = shap.TreeExplainer(gbc)
        shap_values = explainer.shap_values(X)
        shap_summary = dict(zip(
            feature_names, np.abs(shap_values).mean(axis=0).tolist()
        ))
    except ImportError:
        shap_summary = None  # shap not installed -- reported via .note by the caller

    return FeatureImportanceResult(
        sufficient_evidence=True, note="",
        n_used=n, n_wins=n_wins, n_losses=n_losses, features_used=feature_names,
        logistic_coefficients=logistic_coefficients,
        permutation_importance=perm_importance,
        gradient_boosting_importance=gb_importance,
        shap_summary=shap_summary,
    )


# ── Regime discovery via clustering ─────────────────────────────────────────

@dataclass
class RegimeDiscoveryResult:
    sufficient_evidence:  bool
    note:                  str
    n_clusters:            Optional[int] = None
    cluster_stats:         Optional[dict] = None


def discover_regimes(
    observations: list[Observation], feature_names: list[str], k: int = 3
) -> RegimeDiscoveryResult:
    """Unsupervised regime discovery via k-means on the given feature set.
    Distinct from the existing rule-based regime labels (research.py's
    classify_regime) -- this asks whether the DATA groups itself
    differently than the hand-designed labels do."""
    rows = []
    for o in observations:
        vals = [getattr(o, f, None) for f in feature_names]
        if any(v is None for v in vals):
            continue
        rows.append((vals, o))

    n = len(rows)
    required = max(MIN_N_FOR_CLUSTERING, k * 10)
    if n < required:
        return RegimeDiscoveryResult(
            sufficient_evidence=False,
            note=f"Insufficient evidence: n={n} < minimum {required} needed to cluster into {k} groups meaningfully.",
        )

    from sklearn.cluster import KMeans
    from sklearn.preprocessing import StandardScaler

    X = np.array([r[0] for r in rows], dtype=float)
    obs_list = [r[1] for r in rows]
    X_scaled = StandardScaler().fit_transform(X)
    km = KMeans(n_clusters=k, random_state=42, n_init=10)
    labels = km.fit_predict(X_scaled)

    cluster_stats = {}
    for c in range(k):
        members = [obs_list[i] for i in range(n) if labels[i] == c]
        cluster_stats[c] = {
            "n": len(members),
            "expectancy": expectancy_by_group(members, lambda _o: "all").get(
                "all", GroupStats("all", len(members), None, None, None, None, None, False,
                                  f"Insufficient evidence: n={len(members)} < {MIN_N_FOR_GROUP_STATS}")
            ),
        }
    return RegimeDiscoveryResult(
        sufficient_evidence=True, note="", n_clusters=k, cluster_stats=cluster_stats,
    )


# ── Probability calibration ─────────────────────────────────────────────────

@dataclass
class CalibrationResult:
    sufficient_evidence:  bool
    note:                  str
    bins:                  Optional[list] = None


def probability_calibration(
    observations: list[Observation], feature_names: list[str], n_bins: int = 5
) -> CalibrationResult:
    fi = feature_importance(observations, feature_names)
    if not fi.sufficient_evidence:
        return CalibrationResult(sufficient_evidence=False, note=fi.note)

    from sklearn.ensemble import GradientBoostingClassifier
    from sklearn.calibration import calibration_curve

    rows = []
    for o in observations:
        vals = [getattr(o, f, None) for f in feature_names]
        if any(v is None for v in vals):
            continue
        rows.append((vals, 1 if o.win else 0))
    X = np.array([r[0] for r in rows], dtype=float)
    y = np.array([r[1] for r in rows], dtype=int)

    gbc = GradientBoostingClassifier(random_state=42)
    gbc.fit(X, y)
    probs = gbc.predict_proba(X)[:, 1]
    frac_pos, mean_pred = calibration_curve(y, probs, n_bins=n_bins, strategy="quantile")
    return CalibrationResult(
        sufficient_evidence=True, note="",
        bins=list(zip(mean_pred.tolist(), frac_pos.tolist())),
    )


# ── Report generator ─────────────────────────────────────────────────────────

def generate_report(
    trades_path: Path = _DEFAULT_TRADES_PATH,
    ledger_path: Path = _DEFAULT_LEDGER_PATH,
) -> str:
    observations = build_observations(trades_path, ledger_path)
    n_total = len(observations)
    n_enriched = sum(1 for o in observations if o.enriched)

    lines = []
    lines.append("=" * 78)
    lines.append("TRADE INTELLIGENCE ENGINE — RESEARCH REPORT")
    lines.append("=" * 78)
    lines.append(f"Total labeled observations: {n_total}")
    lines.append(f"Enriched with full feature vector (matched to research_ledger): {n_enriched}/{n_total}")
    lines.append(f"Known unrecoverable fields (never persisted historically): {UNRECOVERABLE_FIELDS}")
    lines.append("")

    lines.append("-- Expectancy by strategy " + "-" * 50)
    by_strategy = expectancy_by_group(observations, lambda o: o.strategy_id)
    for key, gs in sorted(by_strategy.items(), key=lambda kv: str(kv[0])):
        if gs.sufficient_evidence:
            lines.append(
                f"  {key:30s} n={gs.n:4d} win_rate={gs.win_rate*100:5.1f}% "
                f"(95% CI [{gs.win_rate_ci[0]*100:.1f}%, {gs.win_rate_ci[1]*100:.1f}%])  "
                f"expectancy=${gs.expectancy:+.2f} (95% CI [${gs.expectancy_ci[0]:+.2f}, ${gs.expectancy_ci[1]:+.2f}])"
            )
        else:
            lines.append(f"  {key:30s} {gs.note}")
    lines.append("")

    lines.append("-- Expectancy by (strategy, regime) " + "-" * 40)
    by_strat_regime = expectancy_by_group(observations, lambda o: (o.strategy_id, o.regime))
    for key, gs in sorted(by_strat_regime.items(), key=lambda kv: str(kv[0])):
        label = f"{key[0]}/{key[1]}"
        if gs.sufficient_evidence:
            lines.append(f"  {label:30s} n={gs.n:4d} expectancy=${gs.expectancy:+.2f}")
        else:
            lines.append(f"  {label:30s} {gs.note}")
    lines.append("")

    feature_names = ["bandwidth_pct", "volume_pct", "ofi", "entry_score"]
    lines.append(f"-- Feature importance (logistic + gradient boosting + permutation + SHAP), features={feature_names} " + "-" * 5)
    fi = feature_importance(observations, feature_names)
    if fi.sufficient_evidence:
        lines.append(f"  n={fi.n_used} wins={fi.n_wins} losses={fi.n_losses}")
        lines.append(f"  logistic coefficients: {fi.logistic_coefficients}")
        lines.append(f"  gradient boosting importance: {fi.gradient_boosting_importance}")
        lines.append(f"  permutation importance: {fi.permutation_importance}")
        lines.append(f"  SHAP mean |value|: {fi.shap_summary if fi.shap_summary is not None else '(shap not installed)'}")
    else:
        lines.append(f"  {fi.note}")
    lines.append("")

    lines.append(f"-- Regime discovery (k-means clustering), features={feature_names} " + "-" * 10)
    rd = discover_regimes(observations, feature_names, k=3)
    if rd.sufficient_evidence:
        for c, stats in rd.cluster_stats.items():
            gs = stats["expectancy"]
            if gs.sufficient_evidence:
                lines.append(
                    f"  cluster {c}: n={stats['n']} win_rate={gs.win_rate*100:.1f}% expectancy=${gs.expectancy:+.2f}"
                )
            else:
                lines.append(f"  cluster {c}: n={stats['n']}  {gs.note}")
    else:
        lines.append(f"  {rd.note}")
    lines.append("")

    lines.append("-- Probability calibration " + "-" * 50)
    cal = probability_calibration(observations, feature_names)
    if cal.sufficient_evidence:
        lines.append(f"  bins (predicted, actual): {cal.bins}")
    else:
        lines.append(f"  {cal.note}")
    lines.append("")

    lines.append("=" * 78)
    return "\n".join(lines)


if __name__ == "__main__":
    print(generate_report())

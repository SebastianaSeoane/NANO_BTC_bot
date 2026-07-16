"""research_ledger.py — Immutable entry/exit snapshot log.

Appends one JSON line per trade to logs/research_ledger.jsonl.  Each record
contains a full feature snapshot at entry (for backtesting signal quality) and
exit metrics (for forward walk analysis), keyed by a monotonic trade_id.

The ledger is write-only at runtime; reading is done in research notebooks.
"""
from __future__ import annotations
import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_PATH = Path("logs/research_ledger.jsonl")


class ResearchLedger:
    def __init__(self, path: str | Path = _DEFAULT_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._trade_id = 0

    # ── Public API ─────────────────────────────────────────────────────────────

    def record_entry(self, pos, sized_signal) -> int:
        """Snapshot the entry context.  Returns a trade_id for the exit record."""
        self._trade_id += 1
        tid = self._trade_id

        sig = sized_signal.signal
        f   = sig.features

        record = {
            "trade_id":          tid,
            "event":             "entry",
            "ts":                time.time(),
            # Position basics
            "direction":         pos.direction,
            "entry_price":       pos.entry_price,
            "contracts":         pos.contracts,
            "initial_stop":      sized_signal.initial_stop,
            "tp1":               pos.tp1,
            "tp2":               pos.tp2,
            "stop_distance":     abs(pos.entry_price - sized_signal.initial_stop),
            "actual_risk_usd":   abs(pos.entry_price - sized_signal.initial_stop)
                                 * pos.contracts
                                 * sized_signal.signal.features.equity * 0,  # overridden below
            # Signal provenance
            "strategy_id":       sig.strategy_id,
            "score":             sig.score,
            "regime":            sig.regime.label,
            "tp1_atr_mult":      sig.tp1_atr_mult,
            "tp2_atr_mult":      sig.tp2_atr_mult,
            "diagnostic":        sig.diagnostic,
            # Feature snapshot
            "atr":               f.atr_14,
            "atr_pct":           f.atr_percentile,
            "bandwidth_pct":     f.bandwidth_percentile,
            "volume_pct":        f.volume_percentile,
            "weighted_ofi":      f.weighted_ofi,
            "book_pressure":     f.book_pressure,
            "aggressive_buy_pct":  f.aggressive_buy_pct,
            "aggressive_sell_pct": f.aggressive_sell_pct,
            "spread_bps":        f.spread_bps,
            "queue_imbalance":   f.queue_imbalance,
            "open_interest":     f.open_interest,
            "open_interest_change": f.open_interest_change,
            "funding_rate":      f.funding_rate,
            "delta_vol":         f.delta_vol,
            "mark_price":        f.mark_price,
            "vwap":              f.vwap,
            "equity":            f.equity,
            # Sizing
            "risk_dollars_intended": sized_signal.risk_dollars,
            "notional_usd":      sized_signal.notional_usd,
            "leverage":          sized_signal.leverage,
        }

        # Fix the actual_risk_usd — can't reference cv easily here, hardcode BIT
        record["actual_risk_usd"] = (
            record["stop_distance"] * pos.contracts * 0.01  # 0.01 BTC/contract
        )

        self._append(record)
        return tid

    def record_exit(
        self,
        trade_id:     int,
        pos,
        exit_price:   float,
        exit_reason:  str,
        r_multiple:   float,
        pnl:          float,
        mfe_r:        float,
        mae_r:        float,
        mfe_time_s:   float,
        duration_s:   float,
        stop_dist:    float,
    ) -> None:
        """Snapshot the exit metrics alongside the final feature context."""
        f = pos.last_features

        feature_context: dict = {}
        if f is not None:
            feature_context = {
                "exit_weighted_ofi":       f.weighted_ofi,
                "exit_book_pressure":      f.book_pressure,
                "exit_aggressive_buy_pct": f.aggressive_buy_pct,
                "exit_volume_pct":         f.volume_percentile,
                "exit_atr":                f.atr_14,
                "exit_spread_bps":         f.spread_bps,
                "exit_mark_price":         f.mark_price,
            }

        record = {
            "trade_id":    trade_id,
            "event":       "exit",
            "ts":          time.time(),
            "exit_price":  exit_price,
            "exit_reason": exit_reason,
            "r_multiple":  r_multiple,
            "pnl":         pnl,
            "mfe_r":       mfe_r,
            "mae_r":       mae_r,
            "mfe_time_s":  mfe_time_s,
            "duration_s":  duration_s,
            "stop_dist":   stop_dist,
            "fsm_exit_state": pos.fsm_state,
            "be_activated": pos.breakeven_activated,
            "be_trigger_r": pos.be_trigger_r,
            # MFE / MAE prices for cross-verification
            "mfe_price":   pos.mfe_price,
            "mae_price":   pos.mae_price,
            **feature_context,
        }

        self._append(record)

    # ── Internal ───────────────────────────────────────────────────────────────

    def _append(self, record: dict) -> None:
        try:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except OSError:
            logger.exception("ResearchLedger: failed to write %s", self._path)

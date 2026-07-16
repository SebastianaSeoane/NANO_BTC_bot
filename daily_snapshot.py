"""daily_snapshot.py — Daily market + strategy research snapshot.

Appends one JSON line per calendar day to logs/daily_snapshots.jsonl.
Written at midnight UTC (via main.py scheduler) and on clean shutdown.

Schema
------
date          : "YYYY-MM-DD"
market        : BTC price, ATR, realized_vol, regime, volume_percentile,
                bandwidth_percentile, funding_rate, open_interest
signals       : total generated, taken (entries placed), avg entry score,
                avg OFI at signal, avg bandwidth at signal
session       : wins, losses, daily_r, daily_pnl, cumulative_r
per_strategy  : {strategy_id: {wins, losses, avg_r, total_pnl}}
"""
from __future__ import annotations
import json
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, UTC
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_PATH = Path("logs/daily_snapshots.jsonl")


class DailySnapshot:
    def __init__(
        self,
        path: str | Path = _DEFAULT_PATH,
        cumulative_r_start: float = 0.0,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._date = datetime.now(UTC).strftime("%Y-%m-%d")
        self._cum_r = cumulative_r_start

        # Signal-level accumulators (reset each day)
        self._signals_generated = 0
        self._signals_taken = 0
        self._signal_scores: list[float] = []
        self._signal_ofis: list[float] = []
        self._signal_bws: list[float] = []

        # Trade-level accumulators
        self._trades: list[dict] = []           # {strategy, pnl, r, direction}

        # Market snapshot (last seen each day)
        self._last_market: dict = {}

    # ── Public API ─────────────────────────────────────────────────────────────

    def record_signal_generated(self, score: float, ofi: float, bandwidth_pct: float) -> None:
        self._maybe_roll()
        self._signals_generated += 1
        self._signal_scores.append(score)
        self._signal_ofis.append(ofi)
        self._signal_bws.append(bandwidth_pct)

    def record_signal_taken(self) -> None:
        """Called when a signal passes risk sizing and is submitted."""
        self._signals_taken += 1

    def record_trade(
        self,
        strategy_id: str,
        direction: str,
        pnl: float,
        r_multiple: float,
    ) -> None:
        self._maybe_roll()
        self._trades.append({"strategy": strategy_id, "direction": direction,
                             "pnl": pnl, "r": r_multiple})

    def record_market(self, features) -> None:
        """Snapshot the most-recent market features (called on each trail tick)."""
        self._maybe_roll()
        self._last_market = {
            "btc_price":           round(features.mark_price, 2),
            "atr":                 round(features.atr_14, 2),
            "atr_pct":             round(features.atr_percentile, 1),
            "realized_vol_20":     round(features.realized_vol_20, 6),
            "bandwidth_pct":       round(features.bandwidth_percentile, 1),
            "volume_pct":          round(features.volume_percentile, 1),
            "funding_rate":        features.funding_rate,
            "open_interest":       features.open_interest,
            "open_interest_change": features.open_interest_change,
            "spread_bps":          round(features.spread_bps, 2),
        }

    def flush(self) -> None:
        """Write today's record immediately (call at shutdown or midnight)."""
        self._write_today()

    # ── Internal ───────────────────────────────────────────────────────────────

    def _maybe_roll(self) -> None:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._date:
            self._write_today()
            self._date = today
            self._signals_generated = 0
            self._signals_taken = 0
            self._signal_scores = []
            self._signal_ofis = []
            self._signal_bws = []
            self._trades = []

    def _write_today(self) -> None:
        wins   = [tr for tr in self._trades if tr["r"] > 0]
        losses = [tr for tr in self._trades if tr["r"] <= 0]
        day_r  = sum(tr["r"] for tr in self._trades)
        day_pnl = sum(tr["pnl"] for tr in self._trades)
        self._cum_r += day_r

        per_strategy: dict = defaultdict(lambda: {"wins": 0, "losses": 0,
                                                   "avg_r": 0.0, "total_pnl": 0.0,
                                                   "r_list": []})
        for tr in self._trades:
            s = per_strategy[tr["strategy"]]
            if tr["r"] > 0: s["wins"] += 1
            else:            s["losses"] += 1
            s["total_pnl"] += tr["pnl"]
            s["r_list"].append(tr["r"])
        # Flatten
        flat_strat = {}
        for sid, s in per_strategy.items():
            flat_strat[sid] = {
                "wins": s["wins"], "losses": s["losses"],
                "avg_r": round(sum(s["r_list"]) / len(s["r_list"]), 3) if s["r_list"] else 0.0,
                "total_pnl": round(s["total_pnl"], 4),
            }

        record = {
            "date":    self._date,
            "ts":      time.time(),
            "market":  self._last_market,
            "signals": {
                "generated":        self._signals_generated,
                "taken":            self._signals_taken,
                "avg_entry_score":  round(sum(self._signal_scores) / len(self._signal_scores), 2)
                                    if self._signal_scores else 0.0,
                "avg_ofi_at_signal": round(sum(self._signal_ofis) / len(self._signal_ofis), 2)
                                     if self._signal_ofis else 0.0,
                "avg_bandwidth_at_signal": round(sum(self._signal_bws) / len(self._signal_bws), 2)
                                           if self._signal_bws else 0.0,
            },
            "session": {
                "trades":         len(self._trades),
                "wins":           len(wins),
                "losses":         len(losses),
                "win_rate":       round(len(wins) / len(self._trades), 3) if self._trades else 0.0,
                "daily_r":        round(day_r, 3),
                "daily_pnl":      round(day_pnl, 4),
                "cumulative_r":   round(self._cum_r, 3),
            },
            "per_strategy": flat_strat,
        }

        try:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
            logger.debug("Daily snapshot written for %s", self._date)
        except OSError:
            logger.exception("DailySnapshot: write failed for %s", self._path)

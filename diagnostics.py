from __future__ import annotations
import json
import logging
import os
import time
from collections import Counter, deque

logger = logging.getLogger(__name__)

# Canonical stage keys for the filter funnel (in evaluation order)
STAGES = [
    "stale_data",
    "open_position",
    "cooldown",
    "no_strategy",        # was: no_squeeze + score + conditions
    "spread",
    "depth",
    "volume_pct",
    "queue_imbalance",
    "conditions",         # funding gate (perpetuals only)
    "accepted",
]


def _hist(values: deque, bins: int, lo: float, hi: float) -> list[int]:
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in values:
        idx = int((v - lo) / width) if width > 0 else 0
        counts[max(0, min(bins - 1, idx))] += 1
    return counts


class DiagnosticsCollector:
    def __init__(self, log_dir: str) -> None:
        self._start_ts = time.time()
        self._filter_counts: Counter = Counter()
        self._regime_counts: Counter = Counter()
        self._strategy_trigger_counts: Counter = Counter()

        # Feature / score history (0-100 scale for all)
        self._long_scores: deque[float] = deque(maxlen=5000)
        self._short_scores: deque[float] = deque(maxlen=5000)
        self._bandwidth_pcts: deque[float] = deque(maxlen=5000)
        self._volume_pcts: deque[float] = deque(maxlen=5000)
        self._buy_agg: deque[float] = deque(maxlen=5000)

        self._recent_evals: deque[dict] = deque(maxlen=200)

        # Shadow trade book
        self._shadow_closed: list[dict] = []
        self._shadow_open_count: int = 0

        os.makedirs(log_dir, exist_ok=True)
        self._log_fh = open(os.path.join(log_dir, "diagnostics.jsonl"), "a", buffering=1)
        self._shadow_log_path = os.path.join(log_dir, "shadow_trades.jsonl")
        self._shadow_log_fh = open(self._shadow_log_path, "a", buffering=1)
        self._load_shadow_history()

    def _load_shadow_history(self) -> None:
        if not os.path.exists(self._shadow_log_path):
            return
        try:
            with open(self._shadow_log_path) as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self._shadow_closed.append(json.loads(line))
                    except Exception:
                        pass
        except Exception:
            pass

    # ── ingest ────────────────────────────────────────────────────────────────

    def record_eval(self, record: dict) -> None:
        stage = record.get("stage", "accepted")
        self._filter_counts[stage] += 1
        self._regime_counts[record.get("regime", "?")] += 1
        for strat_id in record.get("candidates", []):
            self._strategy_trigger_counts[strat_id] += 1

        self._long_scores.append(record.get("long_score", 0.0))
        self._short_scores.append(record.get("short_score", 0.0))
        self._bandwidth_pcts.append(record.get("bandwidth_pct", 0.0))
        self._volume_pcts.append(record.get("volume_pct", 0.0))
        self._buy_agg.append(record.get("aggressive_buy_pct", 0.5) * 100.0)

        self._recent_evals.append({
            "ts":           record.get("ts", 0),
            "stage":        stage,
            "reason":       record.get("reason", ""),
            "regime":       record.get("regime", "?"),
            "squeeze":      record.get("squeeze", False),
            "long_score":   round(record.get("long_score", 0.0), 1),
            "short_score":  round(record.get("short_score", 0.0), 1),
            "direction":    record.get("direction"),
        })

        self._log_fh.write(json.dumps(record) + "\n")

    def record_shadow_open(self) -> None:
        self._shadow_open_count += 1

    def record_shadow_close(self, trade: dict) -> None:
        self._shadow_closed.append(trade)
        self._shadow_open_count = max(0, self._shadow_open_count - 1)
        self._shadow_log_fh.write(json.dumps(trade) + "\n")

    # ── query ─────────────────────────────────────────────────────────────────

    def get_stats(self) -> dict:
        total = sum(self._filter_counts.values())

        # Funnel: how many setups reached each stage
        funnel_vals: list[int] = []
        remaining = total
        for stage in STAGES:
            funnel_vals.append(remaining)
            remaining -= self._filter_counts.get(stage, 0)

        # Shadow P&L curve
        running = 0.0
        pnl_curve = [0.0]
        for t in self._shadow_closed:
            running += t.get("pnl", 0.0)
            pnl_curve.append(round(running, 2))

        shadow_stats: dict = {}
        if self._shadow_closed:
            pnls = [t.get("pnl", 0.0) for t in self._shadow_closed]
            wins = sum(1 for p in pnls if p > 0)
            gross_w = sum(p for p in pnls if p > 0)
            gross_l = abs(sum(p for p in pnls if p < 0))
            shadow_stats = {
                "total":         len(pnls),
                "open":          self._shadow_open_count,
                "wins":          wins,
                "losses":        len(pnls) - wins,
                "win_rate":      round(wins / len(pnls) * 100, 1),
                "profit_factor": round(gross_w / gross_l, 2) if gross_l > 0 else 0.0,
                "total_pnl":     round(running, 2),
                "avg_pnl":       round(running / len(pnls), 2),
                "recent":        [
                    {"dir": t.get("direction", "?"),
                     "pnl": round(t.get("pnl", 0), 2),
                     "via": t.get("exit_reason", "?")}
                    for t in self._shadow_closed[-10:]
                ],
            }

        return {
            "uptime_s":       int(time.time() - self._start_ts),
            "total_evals":    total,
            "filter_counts":  dict(self._filter_counts),
            "regime_counts":  dict(self._regime_counts),
            "funnel_labels":  STAGES,
            "funnel_values":  funnel_vals,
            "score_long":     _hist(self._long_scores, 20, 0.0, 100.0),
            "score_short":    _hist(self._short_scores, 20, 0.0, 100.0),
            "bw_hist":        _hist(self._bandwidth_pcts, 20, 0.0, 100.0),
            "vol_hist":       _hist(self._volume_pcts, 20, 0.0, 100.0),
            "agg_hist":       _hist(self._buy_agg, 20, 0.0, 100.0),
            "recent_evals":   list(self._recent_evals)[-30:][::-1],
            "pnl_curve":      pnl_curve,
            "shadow_stats":              shadow_stats,
            "strategy_trigger_counts":   dict(self._strategy_trigger_counts),
        }

    def close(self) -> None:
        for fh in (self._log_fh, self._shadow_log_fh):
            try:
                fh.close()
            except Exception:
                pass

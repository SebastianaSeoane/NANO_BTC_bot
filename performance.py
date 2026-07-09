from __future__ import annotations
import dataclasses
import json
import math
import os

from models import TradeStats

_MIN_TRADES_ADVANCED = 5  # minimum for Sharpe/Sortino (need variance)
_TRADES_FILE = "trades.jsonl"


class PerformanceTracker:
    def __init__(self, log_dir: str | None = None) -> None:
        self._trades: list[TradeStats] = []
        self._log_path = os.path.join(log_dir, _TRADES_FILE) if log_dir else None
        if self._log_path and os.path.exists(self._log_path):
            self._load_history()

    def _load_history(self) -> None:
        try:
            with open(self._log_path) as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        self._trades.append(TradeStats(**d))
                    except Exception:
                        pass
        except Exception:
            pass

    @property
    def trades(self) -> list[TradeStats]:
        return self._trades

    def record_trade(self, stats: TradeStats) -> None:
        self._trades.append(stats)
        if self._log_path:
            try:
                with open(self._log_path, "a") as fh:
                    fh.write(json.dumps(dataclasses.asdict(stats)) + "\n")
            except Exception:
                pass

    def _compute_summary(self, trades: list) -> dict:
        """Compute summary statistics for a list of TradeStats."""
        n = len(trades)
        base: dict = {
            "total_trades": n,
            "total_pnl": None,
            "avg_pnl": None,
            "win_rate": None,
            "profit_factor": None,
            "expectancy": None,
            "max_drawdown": None,
            "avg_winner": None,
            "avg_loser": None,
            "avg_hold_time_s": None,
        }
        if n == 0:
            return base
        pnls = [t.pnl for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        base["total_pnl"] = round(sum(pnls), 4)
        base["avg_pnl"] = round(sum(pnls) / n, 4)
        base["win_rate"] = round(len(wins) / n * 100, 1)
        base["profit_factor"] = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
        base["expectancy"] = round(sum(pnls) / n, 4)
        cum = peak = max_dd = 0.0
        for p in pnls:
            cum += p
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > max_dd:
                max_dd = dd
        base["max_drawdown"] = max_dd
        base["avg_winner"] = round(sum(wins) / len(wins), 4) if wins else None
        base["avg_loser"] = round(sum(losses) / len(losses), 4) if losses else None
        base["avg_hold_time_s"] = round(sum(t.duration_s for t in trades) / n, 1)
        return base

    def per_strategy_summaries(self) -> dict[str, dict]:
        """Return summary statistics keyed by strategy_id."""
        ids = {t.strategy_id for t in self._trades if t.strategy_id}
        return {sid: self._compute_summary([t for t in self._trades if t.strategy_id == sid])
                for sid in sorted(ids)}

    def summary(self) -> dict[str, float | int | None]:
        trades = self._trades
        n = len(trades)
        base: dict = {
            "total_trades": n,
            "total_pnl": None,
            "avg_pnl": None,
            "win_rate": None,
            "profit_factor": None,
            "expectancy": None,
            "sharpe": None,
            "sortino": None,
            "max_drawdown": None,
            "avg_winner": None,
            "avg_loser": None,
            "avg_hold_time_s": None,
            "avg_slippage_bps": None,
            "maker_ratio": None,
        }
        if n == 0:
            return base

        pnls = [t.pnl for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))

        base["total_pnl"] = round(sum(pnls), 4)
        base["avg_pnl"] = round(sum(pnls) / n, 4)
        base["win_rate"] = round(len(wins) / n * 100, 1)
        base["profit_factor"] = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
        base["expectancy"] = round(sum(pnls) / n, 4)

        # Sharpe / Sortino — annualized by actual trade frequency, not calendar days.
        # Using sqrt(365) treats each trade as a day, wildly inflating stats for intraday bots.
        if n >= _MIN_TRADES_ADVANCED:
            mean_pnl = sum(pnls) / n
            variance = sum((p - mean_pnl) ** 2 for p in pnls) / n
            std_pnl = math.sqrt(variance) if variance > 0 else 0.0
            avg_hold_s = sum(t.duration_s for t in trades) / n
            trades_per_year = (365 * 24 * 3600) / avg_hold_s if avg_hold_s > 0 else 365
            ann = math.sqrt(trades_per_year)
            base["sharpe"] = (mean_pnl / std_pnl * ann) if std_pnl > 0 else None
            neg_sq = [p ** 2 for p in pnls if p < 0]
            down_std = math.sqrt(sum(neg_sq) / len(neg_sq)) if neg_sq else 0.0
            base["sortino"] = (mean_pnl / down_std * ann) if down_std > 0 else None

        # Max drawdown
        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for p in pnls:
            cum += p
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > max_dd:
                max_dd = dd
        base["max_drawdown"] = max_dd

        base["avg_winner"] = sum(wins) / len(wins) if wins else None
        base["avg_loser"] = sum(losses) / len(losses) if losses else None
        base["avg_hold_time_s"] = sum(t.duration_s for t in trades) / n
        base["avg_slippage_bps"] = sum(t.slippage_bps for t in trades) / n
        base["maker_ratio"] = sum(1 for t in trades if t.is_maker) / n

        # Exit-reason breakdown
        by_reason: dict[str, list[float]] = {}
        for t in trades:
            by_reason.setdefault(t.exit_reason, []).append(t.pnl)
        base["exit_reasons"] = {
            reason: {
                "count": len(pnls),
                "total_pnl": round(sum(pnls), 4),
                "avg_pnl": round(sum(pnls) / len(pnls), 4),
            }
            for reason, pnls in by_reason.items()
        }

        return base

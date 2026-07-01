from __future__ import annotations
import math

from models import TradeStats

_MIN_TRADES = 5


class PerformanceTracker:
    def __init__(self) -> None:
        self._trades: list[TradeStats] = []

    def record_trade(self, stats: TradeStats) -> None:
        self._trades.append(stats)

    def summary(self) -> dict[str, float | int | None]:
        trades = self._trades
        n = len(trades)
        base: dict = {
            "total_trades": n,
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

        base["win_rate"] = len(wins) / n if n >= _MIN_TRADES else None
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        base["profit_factor"] = (
            gross_profit / gross_loss if gross_loss > 0 and n >= _MIN_TRADES else None
        )
        base["expectancy"] = sum(pnls) / n if n >= _MIN_TRADES else None

        # Sharpe / Sortino (daily PnL series, annualized)
        if n >= _MIN_TRADES:
            mean_pnl = sum(pnls) / n
            variance = sum((p - mean_pnl) ** 2 for p in pnls) / n
            std_pnl = math.sqrt(variance) if variance > 0 else 0.0
            base["sharpe"] = (mean_pnl / std_pnl * math.sqrt(365)) if std_pnl > 0 else None
            neg_sq = [p ** 2 for p in pnls if p < 0]
            down_std = math.sqrt(sum(neg_sq) / len(neg_sq)) if neg_sq else 0.0
            base["sortino"] = (mean_pnl / down_std * math.sqrt(365)) if down_std > 0 else None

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

        return base

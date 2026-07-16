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

    def _group_by_position(self, trades: list[TradeStats]) -> list[TradeStats]:
        """Collapse TP1/TP2/runner-or-stop legs of the same position into one net
        trade for win-rate/profit-factor/drawdown purposes.

        Counting each partial leg as an independent trade inflates the apparent
        win rate: a TP1 win followed by a breakeven-stop loss on the runner shows
        as "1 win + 1 loss" instead of one net-positive trade. Rows with
        position_id==0 (legacy data predating this field, or a standalone
        single-leg close) are each counted independently — never grouped together,
        since 0 is a shared default, not a real position identity.

        Per-leg detail (e.g. "how often does TP1 fire") is intentionally NOT lost —
        callers that need it should read self._trades directly; this grouping only
        feeds aggregate stats where "one trade" should mean "one position".
        """
        groups: dict[int, list[TradeStats]] = {}
        standalone: list[TradeStats] = []
        for t in trades:
            pid = getattr(t, "position_id", 0)
            if pid == 0:
                standalone.append(t)
            else:
                groups.setdefault(pid, []).append(t)

        merged = list(standalone)
        for legs in groups.values():
            legs_sorted = sorted(legs, key=lambda t: t.ts)
            total_pnl = sum(t.pnl for t in legs_sorted)
            total_fees = sum(t.fees for t in legs_sorted)
            last = legs_sorted[-1]   # duration_s/exit_reason/fsm_exit_state reflect
                                     # how the position ultimately ended
            merged.append(dataclasses.replace(last, pnl=total_pnl, fees=total_fees))
        merged.sort(key=lambda t: t.ts)   # restore chronological order for drawdown
        return merged

    def record_trade(self, stats: TradeStats) -> None:
        self._trades.append(stats)
        if self._log_path:
            try:
                with open(self._log_path, "a") as fh:
                    fh.write(json.dumps(dataclasses.asdict(stats)) + "\n")
            except Exception:
                pass

    def _compute_summary(self, trades: list) -> dict:
        """Compute summary statistics for a list of TradeStats.

        Operates on positions (see _group_by_position), not raw fill legs, so a
        winning TP1 followed by a losing runner stop nets to one trade instead of
        inflating both the win count and the loss count.
        """
        trades = self._group_by_position(trades)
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
        # Grouped by position (see _group_by_position) — sharpe/sortino/slippage/
        # maker_ratio below are position-level stats and must use the same trade
        # count as win_rate/profit_factor from _compute_summary, or "n" would mean
        # two different things in the same summary dict.
        trades = self._group_by_position(self._trades)
        n = len(trades)

        # Shared stats via _compute_summary (eliminates duplicate computation)
        base = self._compute_summary(self._trades)

        # Portfolio-level-only defaults (not computed by _compute_summary)
        base["sharpe"] = None
        base["sortino"] = None
        base["avg_slippage_bps"] = None
        base["maker_ratio"] = None

        if n == 0:
            return base

        pnls = [t.pnl for t in trades]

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

        base["avg_slippage_bps"] = sum(t.slippage_bps for t in trades) / n
        base["maker_ratio"] = sum(1 for t in trades if t.is_maker) / n

        # Exit-reason breakdown — deliberately per-LEG (self._trades, not the
        # grouped `trades`): "how often does TP1 fire" is a leg-level question,
        # and collapsing to one row per position would hide every partial exit
        # except the last.
        by_reason: dict[str, list[float]] = {}
        for t in self._trades:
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

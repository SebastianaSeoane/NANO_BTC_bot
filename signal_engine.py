# signal_engine.py
from __future__ import annotations
import logging
import time

from models import Signal
from strategy_base import RouterResult

logger = logging.getLogger(__name__)

_PENDING_TIMEOUT = 30.0


class SignalEngine:
    def __init__(self, config, has_funding: bool = True) -> None:
        self._config = config
        self._has_funding = has_funding
        self._last_trade_ts: float = 0.0
        self._pending: bool = False
        self._pending_since: float = 0.0

    def mark_accepted(self) -> None:
        self._pending = True
        self._pending_since = time.monotonic()

    def record_trade(self) -> None:
        self._last_trade_ts = time.monotonic()
        self._pending = False

    @staticmethod
    def _regime_label(atr_pct: float, bw_pct: float) -> str:
        if atr_pct < 33 and bw_pct < 33:
            return "A"
        if atr_pct > 66 or bw_pct > 66:
            return "C"
        return "B"

    def evaluate(
        self,
        result: RouterResult,
        open_position,
        snapshot=None,
        *,
        diag_queue=None,
    ) -> Signal | None:
        f = result.features
        cfg = self._config
        sel = result.selected

        _base: dict = {
            "ts":                  time.time(),
            "regime":              sel.regime.label if sel else self._regime_label(f.atr_percentile, f.bandwidth_percentile),
            "squeeze":             False,   # legacy field; meaning moved to strategies
            "long_score":          sel.confidence if sel and sel.direction == "long"  else 0.0,
            "short_score":         sel.confidence if sel and sel.direction == "short" else 0.0,
            "bandwidth_pct":       f.bandwidth_percentile,
            "volume_pct":          f.volume_percentile,
            "ofi":                 f.weighted_ofi,
            "aggressive_buy_pct":  f.aggressive_buy_pct,
            "spread_bps":          f.spread_bps,
            "funding_rate":        f.funding_rate,
            "atr":                 f.atr_14,
            "atr_pct":             f.atr_percentile,
            "delta_vol":           f.delta_vol,
            "candidates":          [r.strategy_id for r in result.candidates],
            "selected_strategy":   sel.strategy_id if sel else None,
        }

        def reject(reason: str, stage: str) -> None:
            logger.debug("Signal rejected: %s", reason)
            if diag_queue is not None:
                diag_queue.put_nowait({**_base, "stage": stage, "reason": reason})

        # Stale data
        if snapshot is not None and snapshot.is_stale:
            reject("stale_data", "stale_data")
            return None

        # Pending flag
        if self._pending:
            if open_position is not None or time.monotonic() - self._pending_since > _PENDING_TIMEOUT:
                self._pending = False

        # Open position (real or in-flight)
        if open_position is not None or self._pending:
            reject("open_position", "open_position")
            return None

        # Cooldown
        if time.monotonic() - self._last_trade_ts < cfg.MIN_TRADE_INTERVAL_S:
            reject("cooldown", "cooldown")
            return None

        # No strategy triggered
        if sel is None:
            reject("no_strategy", "no_strategy")
            return None

        # Liquidity checks (strategy-agnostic)
        if f.spread_bps >= cfg.MAX_SPREAD_BPS:
            reject(f"spread_bps={f.spread_bps:.1f}", "spread")
            return None
        if f.top5_bid_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"bid_depth={f.top5_bid_depth_usd:.0f}", "depth")
            return None
        if f.top5_ask_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"ask_depth={f.top5_ask_depth_usd:.0f}", "depth")
            return None
        if f.volume_percentile < cfg.MIN_VOLUME_PERCENTILE:
            reject(f"volume_pct={f.volume_percentile:.1f}", "volume_pct")
            return None
        if abs(f.queue_imbalance) > cfg.MAX_BOOK_IMBALANCE:
            reject(f"queue_imbalance={f.queue_imbalance:.2f}", "queue_imbalance")
            return None

        # Funding direction filter (only when has_funding=True — perpetuals)
        direction = sel.direction
        if self._has_funding:
            if direction == "long" and f.funding_rate >= cfg.MAX_FUNDING_LONG:
                reject(f"funding_too_high_long={f.funding_rate:.6f}", "conditions")
                return None
            if direction == "short" and f.funding_rate <= -cfg.MAX_FUNDING_SHORT:
                reject(f"funding_too_high_short={f.funding_rate:.6f}", "conditions")
                return None

        if diag_queue is not None:
            diag_queue.put_nowait({
                **_base,
                "stage":     "accepted",
                "reason":    "",
                "direction": direction,
                "score":     sel.confidence,
            })

        return Signal(
            timestamp=result.timestamp,
            direction=direction,
            score=sel.confidence,
            regime=sel.regime,
            features=f,
            research=None,
            rejection_reason=None,
            strategy_id=sel.strategy_id,
        )

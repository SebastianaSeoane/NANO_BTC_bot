# signal_engine.py
from __future__ import annotations
import logging
import time

from models import Signal
from regime import classify_regime   # single source of truth (Phase 3)
from strategy_base import RouterResult

logger = logging.getLogger(__name__)

_PENDING_TIMEOUT       = 30.0
_POST_STOP_COOLDOWN_S  = 25 * 60   # 25 minutes after a full -1R stop (fsm_exit_state=ENTERED)
_POST_WIN_COOLDOWN_S   = 10 * 60   # 10 minutes after a full TP3 win (trend_continuation's fixed 2:1 R:R close)


class SignalEngine:
    def __init__(self, config, has_funding: bool = True) -> None:
        self._config = config
        self._has_funding = has_funding
        self._last_trade_ts: float = 0.0
        self._pending: bool = False
        self._pending_since: float = 0.0
        self._stop_cooldown_until: float = 0.0   # monotonic deadline for post-stop cooldown
        self._win_cooldown_until: float = 0.0    # monotonic deadline for post-win cooldown

    def mark_accepted(self) -> None:
        self._pending = True
        self._pending_since = time.monotonic()

    def record_trade(self) -> None:
        self._last_trade_ts = time.monotonic()
        self._pending = False

    def record_stop_loss(self) -> None:
        """Start 25-minute cooldown after a full stop (fsm_exit_state=ENTERED, exit_reason='Stop').

        Prevents same or opposite direction reentry into a market that just invalidated
        the signal. Every whipsaw and same-direction reentry in 20-trade history occurred
        within 20 minutes of a full stop.
        """
        self._stop_cooldown_until = time.monotonic() + _POST_STOP_COOLDOWN_S
        logger.info("[COOLDOWN] Post-stop cooldown active for %dm", _POST_STOP_COOLDOWN_S // 60)

    def record_full_win(self) -> None:
        """Start 10-minute cooldown after a full TP3 win (trend_continuation's
        fixed 2:1 R:R structure closing the entire position at its final
        target). Tracked completely independently from the post-stop
        cooldown -- a win and a loss mean very different things
        operationally and must never be conflated in diagnostics.
        """
        self._win_cooldown_until = time.monotonic() + _POST_WIN_COOLDOWN_S
        logger.info("[COOLDOWN] Post-win cooldown active for %dm", _POST_WIN_COOLDOWN_S // 60)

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

        regime = (sel.regime if sel else classify_regime(f))

        _base: dict = {
            "ts":                  time.time(),
            "regime":              regime.label,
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
            "mark_price":          f.mark_price,
            "trend_ema":           f.trend_ema,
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

        # Inter-trade cooldown
        if time.monotonic() - self._last_trade_ts < cfg.MIN_TRADE_INTERVAL_S:
            reject("cooldown", "cooldown")
            return None

        # Post-stop cooldown: 25 minutes after a full -1R stop
        if time.monotonic() < self._stop_cooldown_until:
            remaining_m = (self._stop_cooldown_until - time.monotonic()) / 60
            reject(f"post_stop_cooldown_{remaining_m:.0f}m", "post_stop_cooldown")
            return None

        # Post-win cooldown: 10 minutes after a full TP3 win
        if time.monotonic() < self._win_cooldown_until:
            remaining_m = (self._win_cooldown_until - time.monotonic()) / 60
            reject(f"post_win_cooldown_{remaining_m:.0f}m", "post_win_cooldown")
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
            # Phase 4: propagate TP multipliers from StrategyResult so RiskManager
            # can use strategy-defined targets instead of hardcoded constants.
            tp1_atr_mult=sel.tp1_atr_mult,
            tp2_atr_mult=sel.tp2_atr_mult,
            # Phase 5: carry strategy diagnostic for research ledger logging
            diagnostic=sel.diagnostic,
        )

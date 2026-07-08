from __future__ import annotations
import logging
import time

from models import FeatureSnapshot, ResearchResult, Signal

logger = logging.getLogger(__name__)


_PENDING_TIMEOUT = 30.0   # seconds before we assume exec_task failed and unlock


class SignalEngine:
    def __init__(self, config, has_funding: bool = True) -> None:
        self._config = config
        self._has_funding = has_funding
        self._last_trade_ts: float = 0.0
        self._pending: bool = False       # True between accept and exec_task confirming open
        self._pending_since: float = 0.0

    def mark_accepted(self) -> None:
        """Call immediately after a signal is sized and queued — blocks duplicates."""
        self._pending = True
        self._pending_since = time.monotonic()

    def record_trade(self) -> None:
        """Call when a position closes — resets cooldown and clears pending flag."""
        self._last_trade_ts = time.monotonic()
        self._pending = False

    def evaluate(
        self,
        result: ResearchResult,
        open_position,
        snapshot=None,
        *,
        diag_queue=None,
    ) -> Signal | None:
        f = result.features
        cfg = self._config

        # Base record emitted for every evaluation regardless of outcome
        _base: dict = {
            "ts":                 time.time(),
            "regime":             result.regime.label,
            "squeeze":            result.squeeze_active,
            "long_score":         result.long_score,
            "short_score":        result.short_score,
            "bandwidth_pct":      f.bandwidth_percentile,
            "volume_pct":         f.volume_percentile,
            "ofi":                f.weighted_ofi,
            "aggressive_buy_pct": f.aggressive_buy_pct,
            "spread_bps":         f.spread_bps,
            "funding_rate":       f.funding_rate,
            "atr":                f.atr_14,
        }

        def reject(reason: str, stage: str) -> None:
            logger.debug("Signal rejected: %s", reason)
            if diag_queue is not None:
                diag_queue.put_nowait({**_base, "stage": stage, "reason": reason})

        # Stale data
        if snapshot is not None and snapshot.is_stale:
            reject("stale_data", "stale_data")
            return None

        # Pending flag: clear once exec_task confirms open, or after timeout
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

        # Squeeze required
        if not result.squeeze_active:
            reject("no_squeeze", "no_squeeze")
            return None

        # Liquidity checks (shared)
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

        # Determine which direction(s) clear the score threshold
        long_qualifies = result.long_score >= result.regime.score_threshold
        short_qualifies = result.short_score >= result.regime.score_threshold

        if not long_qualifies and not short_qualifies:
            reject(
                f"no_direction long={result.long_score:.1f} short={result.short_score:.1f}",
                "score",
            )
            return None

        # Pick higher-scoring direction if both qualify, otherwise the one that qualifies
        if long_qualifies and short_qualifies:
            direction = "long" if result.long_score >= result.short_score else "short"
        elif long_qualifies:
            direction = "long"
        else:
            direction = "short"

        score = result.long_score if direction == "long" else result.short_score

        # Apply directional condition checks for the chosen direction
        if direction == "long":
            if not (
                f.weighted_ofi > 0
                and f.delta_vol > 0
                and f.aggressive_buy_pct > 0.55
                and (not self._has_funding or f.funding_rate < cfg.MAX_FUNDING_LONG)
            ):
                reject(f"long_conditions_failed long={result.long_score:.1f}", "conditions")
                return None
        else:
            if not (
                f.weighted_ofi < 0
                and f.delta_vol < 0
                and f.aggressive_sell_pct > 0.55
                and (not self._has_funding or f.funding_rate > -cfg.MAX_FUNDING_SHORT)
            ):
                reject(f"short_conditions_failed short={result.short_score:.1f}", "conditions")
                return None

        if diag_queue is not None:
            diag_queue.put_nowait({
                **_base,
                "stage":     "accepted",
                "reason":    "",
                "direction": direction,
                "score":     score,
            })

        return Signal(
            timestamp=result.timestamp,
            direction=direction,
            score=score,
            regime=result.regime,
            features=f,
            research=result,
            rejection_reason=None,
        )

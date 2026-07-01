from __future__ import annotations
import logging
import time

from models import FeatureSnapshot, ResearchResult, Signal

logger = logging.getLogger(__name__)


class SignalEngine:
    def __init__(self, config) -> None:
        self._config = config
        self._last_trade_ts: float = 0.0

    def record_trade(self) -> None:
        self._last_trade_ts = time.monotonic()

    def evaluate(
        self,
        result: ResearchResult,
        open_position,
        snapshot=None,
    ) -> Signal | None:
        f = result.features
        cfg = self._config

        def reject(reason: str) -> None:
            logger.debug("Signal rejected: %s", reason)

        # Stale data
        if snapshot is not None and snapshot.is_stale:
            reject("stale_data")
            return None

        # Open position
        if open_position is not None:
            reject("open_position")
            return None

        # Cooldown
        if time.monotonic() - self._last_trade_ts < cfg.MIN_TRADE_INTERVAL_S:
            reject("cooldown")
            return None

        # Squeeze required
        if not result.squeeze_active:
            reject("no_squeeze")
            return None

        # Liquidity checks (shared)
        if f.spread_bps >= cfg.MAX_SPREAD_BPS:
            reject(f"spread_bps={f.spread_bps:.1f}")
            return None
        if f.top5_bid_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"bid_depth={f.top5_bid_depth_usd:.0f}")
            return None
        if f.top5_ask_depth_usd < cfg.MIN_BOOK_DEPTH_USD:
            reject(f"ask_depth={f.top5_ask_depth_usd:.0f}")
            return None
        if f.volume_percentile < cfg.MIN_VOLUME_PERCENTILE:
            reject(f"volume_pct={f.volume_percentile:.1f}")
            return None
        if abs(f.queue_imbalance) > cfg.MAX_BOOK_IMBALANCE:
            reject(f"queue_imbalance={f.queue_imbalance:.2f}")
            return None

        # Determine which direction(s) clear the score threshold
        long_qualifies = result.long_score >= result.regime.score_threshold
        short_qualifies = result.short_score >= result.regime.score_threshold

        if not long_qualifies and not short_qualifies:
            reject(f"no_direction long={result.long_score:.1f} short={result.short_score:.1f}")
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
                and f.funding_rate < cfg.MAX_FUNDING_LONG
            ):
                reject(f"long_conditions_failed long={result.long_score:.1f}")
                return None
        else:
            if not (
                f.weighted_ofi < 0
                and f.delta_vol < 0
                and f.aggressive_sell_pct > 0.55
                and f.funding_rate > -cfg.MAX_FUNDING_SHORT
            ):
                reject(f"short_conditions_failed short={result.short_score:.1f}")
                return None

        return Signal(
            timestamp=result.timestamp,
            direction=direction,
            score=score,
            regime=result.regime,
            features=f,
            research=result,
            rejection_reason=None,
        )

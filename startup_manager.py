from __future__ import annotations
import asyncio
import logging
import time
from dataclasses import dataclass

from checkpoint import CheckpointManager

logger = logging.getLogger(__name__)

WARMUP_MIN_BARS = 21
PRELOAD_CANDLES = 70


@dataclass
class StartupResult:
    source: str                      # "checkpoint" | "preload" | "live"
    bars_loaded: int
    init_time_s: float
    checkpoint_age_s: float | None = None


class StartupManager:
    def __init__(
        self,
        gateway,
        market_data,
        feature_engine,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
        checkpoint_path: str,
    ) -> None:
        self._gateway = gateway
        self._market_data = market_data
        self._feature_engine = feature_engine
        self._active_contract = active_contract
        self._strategy_version = strategy_version
        self._config_hash = config_hash
        self._checkpoint = CheckpointManager(checkpoint_path)

    async def run(self) -> StartupResult:
        t0 = time.monotonic()

        checkpoint_age = await self._try_checkpoint()
        if checkpoint_age is not None:
            return StartupResult(
                source="checkpoint",
                bars_loaded=len(self._market_data.snapshot.candles_3m),
                init_time_s=time.monotonic() - t0,
                checkpoint_age_s=checkpoint_age,
            )

        preloaded = await self._preload()
        if preloaded:
            return StartupResult(
                source="preload",
                bars_loaded=len(self._market_data.snapshot.candles_3m),
                init_time_s=time.monotonic() - t0,
            )

        logger.warning("Startup: live fallback — warmup will take ~63 minutes")
        return StartupResult(
            source="live",
            bars_loaded=0,
            init_time_s=time.monotonic() - t0,
        )

    async def _try_checkpoint(self) -> float | None:
        data = self._checkpoint.read()
        if data is None:
            return None

        ok, reason = self._checkpoint.validate(
            data,
            active_contract=self._active_contract,
            strategy_version=self._strategy_version,
            config_hash=self._config_hash,
        )
        if not ok:
            logger.warning("Checkpoint discarded: %s", reason)
            self._checkpoint.delete()
            return None

        age = time.time() - data["written_at"]
        try:
            self._market_data.restore_state(data["market_data"])
            self._feature_engine.restore_state(data["feature_state"])
            logger.info(
                "Startup: checkpoint restored (age=%.0fs, bars=%d)",
                age, len(self._market_data.snapshot.candles_3m),
            )
            return age
        except Exception as exc:
            logger.warning("Checkpoint restore failed: %s", exc)
            self._checkpoint.delete()
            return None

    async def _preload(self) -> bool:
        candles = await self._gateway.get_historical_candles(
            self._active_contract, limit=PRELOAD_CANDLES
        )
        if not candles:
            logger.warning("Startup: historical preload returned 0 candles — using live fallback")
            return False

        candles_sorted = sorted(candles, key=lambda c: int(c["start"]))
        logger.info("Startup: injecting %d historical candles", len(candles_sorted))

        for candle in candles_sorted:
            msg = {"channel": "candles", "events": [{"candles": [candle]}]}
            await self._gateway.raw_queue.put(msg)

        ready = await self._wait_for_warmup(timeout_s=30.0)
        if ready:
            logger.info(
                "Startup: preload complete — %d 3m bars ready",
                len(self._market_data.snapshot.candles_3m),
            )
        else:
            logger.warning(
                "Startup: preload timeout — only %d/21 bars after 30s",
                len(self._market_data.snapshot.candles_3m),
            )
        return ready

    async def _wait_for_warmup(self, timeout_s: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if len(self._market_data.snapshot.candles_3m) >= WARMUP_MIN_BARS:
                return True
            await asyncio.sleep(0.1)
        return False

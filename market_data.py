from __future__ import annotations
import asyncio
import logging
import time
from collections import deque
from datetime import datetime
from typing import Callable

from models import Candle, MarketSnapshot, Trade
from order_book import OrderBookEngine

logger = logging.getLogger(__name__)
_STALE_TIMEOUT_S = 5.0


def _combine_3m_bars(three: list[Candle]) -> Candle:
    """Combine exactly 3 consecutive 1-minute Candle objects into one 3-minute Candle."""
    return Candle(
        ts=three[0].ts,
        open=three[0].open,
        high=max(c.high for c in three),
        low=min(c.low for c in three),
        close=three[2].close,
        volume=sum(c.volume for c in three),
    )


def aggregate_1m_to_3m(bars: list[Candle]) -> list[Candle]:
    """Group 1-minute candles into non-overlapping 3-minute candles (batch mode).

    Input need not be pre-sorted or de-duplicated by ts — Coinbase resends
    updates to in-progress candles under the same ts, same convention as the
    live streaming buffer in MarketDataEngine._apply_candle. Trailing bars
    that don't fill a complete group of 3 are dropped (incomplete).
    """
    dedup: dict[int, Candle] = {}
    for b in bars:
        dedup[b.ts] = b
    sorted_bars = sorted(dedup.values(), key=lambda c: c.ts)
    result: list[Candle] = []
    for i in range(0, len(sorted_bars) - 2, 3):
        result.append(_combine_3m_bars(sorted_bars[i:i + 3]))
    return result


class MarketDataEngine:
    def __init__(self) -> None:
        self._book = OrderBookEngine()
        self._min1_buffer: dict[int, Candle] = {}
        self._prev_candle_oi: float = 0.0
        self._last_update_ts: float = 0.0
        self._get_equity: Callable[[], float] = lambda: 0.0

        self.snapshot: MarketSnapshot = MarketSnapshot(
            timestamp=0.0, received_at=0.0,
            best_bid=0.0, best_ask=0.0, mid_price=0.0,
            mark_price=0.0, index_price=0.0,
            funding_rate=0.0, next_funding_ts=0,
            open_interest=0.0, open_interest_change=0.0,
            bids=[], asks=[],
            last_trades=deque(maxlen=500),
            candles_3m=deque(maxlen=500),
            equity=0.0, margin_used=0.0,
            unrealized_pnl=0.0, realized_pnl_today=0.0,
            is_stale=True,
        )

    def set_equity_source(self, fn: Callable[[], float]) -> None:
        self._get_equity = fn

    def _apply_l2(self, msg: dict) -> None:
        self._book.apply(msg)
        snap = self.snapshot
        snap.bids = self._book.bids
        snap.asks = self._book.asks
        snap.best_bid = self._book.best_bid
        snap.best_ask = self._book.best_ask
        snap.mid_price = self._book.mid_price

    def _apply_trades(self, trades: list[dict]) -> None:
        for t in trades:
            self.snapshot.last_trades.append(Trade(
                price=float(t["price"]),
                size=float(t["size"]),
                direction="buy" if t["side"].upper() == "BUY" else "sell",
                ts=int(datetime.fromisoformat(
                    t["time"].replace("Z", "+00:00")).timestamp() * 1000),
            ))
            self.snapshot.trades_total += 1

    def _apply_ticker(self, ticker: dict) -> None:
        snap = self.snapshot
        price = float(ticker.get("price", snap.mark_price))
        snap.mark_price = float(ticker.get("mark_price", price))
        snap.index_price = float(ticker.get("index_price", snap.index_price))
        snap.open_interest = float(ticker.get("open_interest", snap.open_interest))
        if "funding_rate" in ticker:
            snap.funding_rate = float(ticker["funding_rate"])
        if "best_bid" in ticker:
            snap.best_bid = float(ticker["best_bid"])
        if "best_ask" in ticker:
            snap.best_ask = float(ticker["best_ask"])
            snap.mid_price = (snap.best_bid + snap.best_ask) / 2.0

    def _apply_candle(self, candle: dict) -> None:
        bar = Candle(
            ts=int(candle["start"]),
            open=float(candle["open"]),
            high=float(candle["high"]),
            low=float(candle["low"]),
            close=float(candle["close"]),
            volume=float(candle["volume"]),
        )
        # Use dict to deduplicate by start timestamp (Coinbase sends updates to in-progress candle)
        self._min1_buffer[bar.ts] = bar
        if len(self._min1_buffer) >= 4:
            # Wait for 4 entries so the oldest 3 are confirmed complete (4th proves they closed)
            sorted_bars = sorted(self._min1_buffer.values(), key=lambda c: c.ts)
            three = sorted_bars[:3]
            bar_3m = _combine_3m_bars(three)
            self.snapshot.candles_3m.append(bar_3m)
            self.snapshot.open_interest_change = (
                self.snapshot.open_interest - self._prev_candle_oi
            )
            self._prev_candle_oi = self.snapshot.open_interest
            # Remove the 3 emitted bars from the buffer
            for b in three:
                del self._min1_buffer[b.ts]

    def _maybe_mark_stale(self) -> None:
        if time.monotonic() - self._last_update_ts > _STALE_TIMEOUT_S:
            self.snapshot.is_stale = True

    def get_state(self) -> dict:
        return {
            "candles_3m": [
                {
                    "ts": c.ts, "open": c.open, "high": c.high,
                    "low": c.low, "close": c.close, "volume": c.volume,
                }
                for c in self.snapshot.candles_3m
            ],
            "min1_buffer": {
                str(ts): {
                    "ts": c.ts, "open": c.open, "high": c.high,
                    "low": c.low, "close": c.close, "volume": c.volume,
                }
                for ts, c in self._min1_buffer.items()
            },
        }

    def restore_state(self, state: dict) -> None:
        self.snapshot.candles_3m = deque(
            [Candle(**c) for c in state["candles_3m"]],
            maxlen=self.snapshot.candles_3m.maxlen,
        )
        self._min1_buffer = {
            int(ts): Candle(**c)
            for ts, c in state["min1_buffer"].items()
        }

    def _route(self, msg: dict) -> bool:
        channel = msg.get("channel", "")
        events = msg.get("events", [])

        if channel == "l2_data":
            self._apply_l2(msg)
        elif channel == "market_trades":
            for event in events:
                self._apply_trades(event.get("trades", []))
        elif channel == "ticker":
            for event in events:
                for ticker in event.get("tickers", []):
                    self._apply_ticker(ticker)
        elif channel == "candles":
            for event in events:
                for candle in event.get("candles", []):
                    self._apply_candle(candle)
        elif channel in ("user", "subscriptions"):
            return False
        else:
            return False

        self.snapshot.equity = self._get_equity()
        _now = time.monotonic()
        self.snapshot.received_at = _now
        # timestamp was never assigned anywhere else, so it stayed 0.0 for the
        # life of the process — this flows into FeatureSnapshot.timestamp and
        # Signal.timestamp (used by ExecutionAnalytics as signal_ts).
        self.snapshot.timestamp = time.time()
        self.snapshot.is_stale = False
        self._last_update_ts = _now
        return True

    async def run(
        self,
        raw_queue: asyncio.Queue,
        feature_queue: asyncio.Queue,
        gateway,
    ) -> None:
        while True:
            try:
                msg = await asyncio.wait_for(raw_queue.get(), timeout=_STALE_TIMEOUT_S)
                published = self._route(msg)
                raw_queue.task_done()
                if published and len(self.snapshot.candles_3m) >= 21:
                    snap_copy = self.snapshot
                    await feature_queue.put(snap_copy)
            except asyncio.TimeoutError:
                self._maybe_mark_stale()
                if self.snapshot.is_stale:
                    logger.warning("MarketSnapshot is stale")

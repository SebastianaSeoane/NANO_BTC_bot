from __future__ import annotations
import asyncio
import logging
import time
from collections import deque

from models import Candle, MarketSnapshot, Trade

logger = logging.getLogger(__name__)

_STALE_TIMEOUT_S = 5.0


class MarketDataEngine:
    def __init__(self) -> None:
        self.snapshot: MarketSnapshot = MarketSnapshot(
            timestamp=0.0,
            received_at=0.0,
            best_bid=0.0,
            best_ask=0.0,
            mid_price=0.0,
            mark_price=0.0,
            index_price=0.0,
            funding_rate=0.0,
            next_funding_ts=0,
            open_interest=0.0,
            open_interest_change=0.0,
            bids=[],
            asks=[],
            last_trades=deque(maxlen=500),
            candles_3m=deque(maxlen=500),
            equity=0.0,
            margin_used=0.0,
            unrealized_pnl=0.0,
            realized_pnl_today=0.0,
            is_stale=True,
        )
        self._expected_change_id: int | None = None
        self._last_update_ts: float = 0.0
        self._prev_candle_oi: float = 0.0

    def _apply_book(self, data: dict) -> None:
        snap = self.snapshot
        if data.get("type") == "snapshot":
            snap.bids = sorted([(p, s) for p, s in data["bids"]], key=lambda x: -x[0])[:20]
            snap.asks = sorted([(p, s) for p, s in data["asks"]], key=lambda x: x[0])[:20]
            self._expected_change_id = data.get("change_id")
        else:
            change_id = data.get("change_id")
            prev_id = data.get("prev_change_id")
            if self._expected_change_id is not None and prev_id != self._expected_change_id:
                logger.warning(
                    "Book sequence gap: expected %s got prev %s",
                    self._expected_change_id,
                    prev_id,
                )
            self._expected_change_id = change_id
            bid_map = {p: s for p, s in snap.bids}
            ask_map = {p: s for p, s in snap.asks}
            for p, s in data.get("bids", []):
                if s == 0:
                    bid_map.pop(p, None)
                else:
                    bid_map[p] = s
            for p, s in data.get("asks", []):
                if s == 0:
                    ask_map.pop(p, None)
                else:
                    ask_map[p] = s
            snap.bids = sorted(bid_map.items(), key=lambda x: -x[0])[:20]
            snap.asks = sorted(ask_map.items(), key=lambda x: x[0])[:20]

        if snap.bids and snap.asks:
            snap.best_bid = snap.bids[0][0]
            snap.best_ask = snap.asks[0][0]
            snap.mid_price = (snap.best_bid + snap.best_ask) / 2

    def _apply_trades(self, data: list[dict]) -> None:
        for t in data:
            self.snapshot.last_trades.append(
                Trade(
                    price=t["price"],
                    size=t["amount"],
                    direction=t["direction"],
                    ts=t["timestamp"],
                )
            )

    def _apply_ticker(self, data: dict) -> None:
        snap = self.snapshot
        snap.mark_price = data.get("mark_price", snap.mark_price)
        snap.index_price = data.get("index_price", snap.index_price)
        snap.open_interest = data.get("open_interest", snap.open_interest)
        snap.timestamp = float(data.get("timestamp", snap.timestamp))

    def _apply_perpetual(self, data: dict) -> None:
        self.snapshot.funding_rate = data.get("interest", self.snapshot.funding_rate)
        self.snapshot.next_funding_ts = data.get("timestamp", self.snapshot.next_funding_ts)

    def _apply_candle(self, data: dict) -> None:
        if data.get("status") != "closed":
            return
        candle = Candle(
            ts=data["tick"],
            open=data["open"],
            high=data["high"],
            low=data["low"],
            close=data["close"],
            volume=data["volume"],
        )
        self.snapshot.candles_3m.append(candle)
        self.snapshot.open_interest_change = self.snapshot.open_interest - self._prev_candle_oi
        self._prev_candle_oi = self.snapshot.open_interest

    def _apply_portfolio(self, data: dict) -> None:
        snap = self.snapshot
        snap.equity = data.get("equity", snap.equity)
        snap.margin_used = data.get("maintenance_margin", snap.margin_used)
        snap.unrealized_pnl = data.get("session_upl", snap.unrealized_pnl)
        snap.realized_pnl_today = data.get("session_rpl", snap.realized_pnl_today)

    def _route(self, params: dict) -> bool:
        channel = params.get("channel", "")
        data = params.get("data", {})

        if channel.startswith("book."):
            self._apply_book(data)
        elif channel.startswith("trades."):
            self._apply_trades(data)
        elif channel.startswith("ticker."):
            self._apply_ticker(data)
        elif channel.startswith("perpetual."):
            self._apply_perpetual(data)
        elif channel.startswith("chart.trades."):
            self._apply_candle(data)
        elif channel.startswith("user.portfolio."):
            self._apply_portfolio(data)
        elif channel.startswith("user.changes."):
            return False  # execution engine handles these
        else:
            return False

        ts = time.monotonic()
        self.snapshot.received_at = ts
        self.snapshot.is_stale = False
        self._last_update_ts = ts
        return True

    async def run(
        self,
        raw_queue: asyncio.Queue,
        feature_queue: asyncio.Queue,
        gateway,
    ) -> None:
        while True:
            try:
                params = await asyncio.wait_for(raw_queue.get(), timeout=_STALE_TIMEOUT_S)
                published = self._route(params)
                raw_queue.task_done()
                if published and len(self.snapshot.candles_3m) >= 100:
                    await feature_queue.put(self.snapshot)
            except asyncio.TimeoutError:
                if time.monotonic() - self._last_update_ts > _STALE_TIMEOUT_S:
                    self.snapshot.is_stale = True
                    logger.warning("MarketSnapshot is stale")

from __future__ import annotations
import logging

logger = logging.getLogger(__name__)


class OrderBookEngine:
    def __init__(self) -> None:
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self._sequence: int | None = None

    @property
    def bids(self) -> list[tuple[float, float]]:
        return sorted(self._bids.items(), key=lambda x: -x[0])[:20]

    @property
    def asks(self) -> list[tuple[float, float]]:
        return sorted(self._asks.items(), key=lambda x: x[0])[:20]

    @property
    def best_bid(self) -> float:
        return max(self._bids.keys(), default=0.0)

    @property
    def best_ask(self) -> float:
        return min(self._asks.keys(), default=0.0)

    @property
    def mid_price(self) -> float:
        bb, ba = self.best_bid, self.best_ask
        return (bb + ba) / 2.0 if bb > 0 and ba > 0 else 0.0

    @property
    def spread_bps(self) -> float:
        bb, ba = self.best_bid, self.best_ask
        mid = (bb + ba) / 2.0 if bb > 0 and ba > 0 else 0.0
        if mid <= 0:
            return 0.0
        return (ba - bb) / mid * 10_000.0

    def top_n_bids(self, n: int) -> list[tuple[float, float]]:
        return self.bids[:n]

    def top_n_asks(self, n: int) -> list[tuple[float, float]]:
        return self.asks[:n]

    def apply(self, msg: dict) -> None:
        sequence = msg.get("sequence_num")
        for event in msg.get("events", []):
            if event["type"] == "snapshot":
                self._bids.clear()
                self._asks.clear()
                for upd in event.get("updates", []):
                    price = float(upd["price_level"])
                    qty = float(upd["new_quantity"])
                    if upd["side"] == "bid" and qty > 0:
                        self._bids[price] = qty
                    elif upd["side"] == "offer" and qty > 0:
                        self._asks[price] = qty
                self._sequence = sequence
            elif event["type"] == "update":
                if self._sequence is not None and sequence is not None:
                    if sequence != self._sequence + 1:
                        logger.warning(
                            "Book sequence gap: expected %d got %d",
                            self._sequence + 1, sequence,
                        )
                self._sequence = sequence
                for upd in event.get("updates", []):
                    price = float(upd["price_level"])
                    qty = float(upd["new_quantity"])
                    if upd["side"] == "bid":
                        if qty == 0.0:
                            self._bids.pop(price, None)
                        else:
                            self._bids[price] = qty
                    else:
                        if qty == 0.0:
                            self._asks.pop(price, None)
                        else:
                            self._asks[price] = qty

import logging
from order_book import OrderBookEngine


def _snap_msg(bids: list, asks: list, seq: int = 0) -> dict:
    updates = []
    for p, s in bids:
        updates.append({"side": "bid", "price_level": str(p), "new_quantity": str(s), "event_time": "t"})
    for p, s in asks:
        updates.append({"side": "offer", "price_level": str(p), "new_quantity": str(s), "event_time": "t"})
    return {"channel": "l2_data", "sequence_num": seq,
            "events": [{"type": "snapshot", "product_id": "BTC-PERP-INTX", "updates": updates}]}


def _update_msg(side: str, price: float, qty: float, seq: int) -> dict:
    return {"channel": "l2_data", "sequence_num": seq,
            "events": [{"type": "update", "product_id": "BTC-PERP-INTX",
                        "updates": [{"side": side, "price_level": str(price),
                                     "new_quantity": str(qty), "event_time": "t"}]}]}


def test_snapshot_sets_best_bid_ask():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0), (49999.0, 2.0)], [(50001.0, 0.5)]))
    assert book.best_bid == 50000.0
    assert book.best_ask == 50001.0


def test_mid_price():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50002.0, 1.0)]))
    assert book.mid_price == 50001.0


def test_spread_bps():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50010.0, 1.0)]))
    # spread = 10, mid = 50005, spread_bps = 10/50005*10000 ≈ 2.0
    assert abs(book.spread_bps - 2.0) < 0.01


def test_update_adds_new_level():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 49998.0, 3.0, seq=1))
    prices = [p for p, _ in book.bids]
    assert 49998.0 in prices


def test_update_removes_level_on_zero_qty():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0), (49999.0, 2.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 50000.0, 0, seq=1))
    assert book.best_bid == 49999.0


def test_update_modifies_existing_level():
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)]))
    book.apply(_update_msg("bid", 50000.0, 5.0, seq=1))
    sizes = {p: s for p, s in book.bids}
    assert sizes[50000.0] == 5.0


def test_gap_logged(caplog):
    book = OrderBookEngine()
    book.apply(_snap_msg([(50000.0, 1.0)], [(50001.0, 0.5)], seq=0))
    with caplog.at_level(logging.DEBUG):
        book.apply(_update_msg("bid", 49998.0, 1.0, seq=5))  # gap: expected 1, got 5
    assert "gap" in caplog.text.lower()


def test_empty_book_returns_zero():
    book = OrderBookEngine()
    assert book.best_bid == 0.0
    assert book.best_ask == 0.0
    assert book.mid_price == 0.0


def test_top_n_bids():
    book = OrderBookEngine()
    bids = [(50000.0 - i, 1.0) for i in range(10)]
    book.apply(_snap_msg(bids, [(50010.0, 1.0)]))
    assert len(book.top_n_bids(5)) == 5
    assert book.top_n_bids(5)[0][0] == 50000.0


def test_top_n_asks():
    book = OrderBookEngine()
    asks = [(50010.0 + i, 1.0) for i in range(10)]
    book.apply(_snap_msg([(50000.0, 1.0)], asks))
    assert len(book.top_n_asks(5)) == 5
    assert book.top_n_asks(5)[0][0] == 50010.0


# NOTE: a needs_resync flag + forced-reconnect-on-gap mechanism was added and then
# reverted here. sequence_num appears to be a single counter shared across the
# WHOLE connection (all subscribed channels), not scoped to level2 alone — the
# flag fired constantly on normal multi-channel traffic and forced a reconnect
# roughly every 10s in production with no real desync present. See git history /
# memory for the incident. Do not re-add without first validating whether
# sequence_num is per-channel or connection-global against real API behavior.

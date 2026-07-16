import asyncio
import contextlib

from market_data import MarketDataEngine


def test_l2_data_updates_best_bid_ask():
    md = MarketDataEngine()
    msg = {"channel": "l2_data", "sequence_num": 0, "events": [
        {"type": "snapshot", "product_id": "BTC-PERP-INTX", "updates": [
            {"side": "bid", "price_level": "50000.0", "new_quantity": "1.0", "event_time": "t"},
            {"side": "offer", "price_level": "50010.0", "new_quantity": "0.5", "event_time": "t"},
        ]}
    ]}
    md._route(msg)
    assert md.snapshot.best_bid == 50000.0
    assert md.snapshot.best_ask == 50010.0


def test_market_trades_appended():
    md = MarketDataEngine()
    msg = {"channel": "market_trades", "sequence_num": 1, "events": [
        {"type": "update", "trades": [
            {"trade_id": "1", "product_id": "BTC-PERP-INTX",
             "price": "50005.0", "size": "0.1", "side": "BUY",
             "time": "2026-01-01T00:00:00Z"}
        ]}
    ]}
    md._route(msg)
    assert len(md.snapshot.last_trades) == 1
    assert md.snapshot.last_trades[0].price == 50005.0
    assert md.snapshot.last_trades[0].direction == "buy"


def test_ticker_updates_mark_price():
    md = MarketDataEngine()
    msg = {"channel": "ticker", "sequence_num": 2, "events": [
        {"type": "update", "tickers": [
            {"type": "ticker", "product_id": "BTC-PERP-INTX",
             "price": "50100.0", "best_bid": "50099.0", "best_ask": "50101.0",
             "volume_24_h": "1000.0"}
        ]}
    ]}
    md._route(msg)
    assert md.snapshot.mark_price == 50100.0


def test_four_1m_candles_emits_3m_bar():
    # 4th candle proves the first 3 are complete; emit triggers on 4th arrival
    md = MarketDataEngine()
    for i in range(4):
        msg = {"channel": "candles", "sequence_num": i, "events": [
            {"type": "update", "candles": [
                {"start": str(1_700_000_000 + i * 60),
                 "open": "50000", "high": "50100", "low": "49900",
                 "close": "50050", "volume": "1.0",
                 "product_id": "BTC-PERP-INTX"}
            ]}
        ]}
        md._route(msg)
    assert len(md.snapshot.candles_3m) == 1
    bar = md.snapshot.candles_3m[0]
    assert bar.high == 50100.0
    assert bar.low == 49900.0
    assert bar.volume == 3.0
    assert bar.open == 50000.0
    assert bar.close == 50050.0


def test_three_1m_candles_does_not_emit_3m_bar():
    # 3 entries means the last is still in-progress; must wait for 4th
    md = MarketDataEngine()
    for i in range(3):
        msg = {"channel": "candles", "sequence_num": i, "events": [
            {"type": "update", "candles": [
                {"start": str(1_700_000_000 + i * 60),
                 "open": "50000", "high": "50100", "low": "49900",
                 "close": "50050", "volume": "1.0",
                 "product_id": "BTC-PERP-INTX"}
            ]}
        ]}
        md._route(msg)
    assert len(md.snapshot.candles_3m) == 0


def test_seven_1m_candles_emits_two_3m_bars():
    md = MarketDataEngine()
    for i in range(7):
        msg = {"channel": "candles", "sequence_num": i, "events": [
            {"type": "update", "candles": [
                {"start": str(1_700_000_000 + i * 60),
                 "open": "50000", "high": "50000", "low": "50000",
                 "close": "50000", "volume": "1.0",
                 "product_id": "BTC-PERP-INTX"}
            ]}
        ]}
        md._route(msg)
    assert len(md.snapshot.candles_3m) == 2


def test_stale_flag_set_on_timeout():
    import time
    md = MarketDataEngine()
    md._last_update_ts = time.monotonic() - 10.0
    md._maybe_mark_stale()
    assert md.snapshot.is_stale is True


def test_equity_source_injected():
    md = MarketDataEngine()
    md.set_equity_source(lambda: 12345.0)
    md._route({"channel": "ticker", "sequence_num": 0, "events": [
        {"type": "update", "tickers": [
            {"type": "ticker", "product_id": "BTC-PERP-INTX",
             "price": "50000.0", "best_bid": "50000.0", "best_ask": "50001.0",
             "volume_24_h": "100.0"}
        ]}
    ]})
    assert md.snapshot.equity == 12345.0


def test_market_data_get_state_restore_state_roundtrip():
    from market_data import MarketDataEngine
    from models import Candle
    from collections import deque

    mde = MarketDataEngine()
    c1 = Candle(ts=1720476000, open=62100.0, high=62200.0, low=62050.0, close=62150.0, volume=1.23)
    c2 = Candle(ts=1720476180, open=62150.0, high=62250.0, low=62100.0, close=62200.0, volume=0.87)
    mde.snapshot.candles_3m = deque([c1, c2], maxlen=500)
    mde._min1_buffer = {
        1720476360: Candle(ts=1720476360, open=62200.0, high=62210.0,
                           low=62190.0, close=62205.0, volume=0.41)
    }

    state = mde.get_state()

    mde2 = MarketDataEngine()
    mde2.restore_state(state)

    assert len(mde2.snapshot.candles_3m) == 2
    assert mde2.snapshot.candles_3m[0].ts == 1720476000
    assert mde2.snapshot.candles_3m[0].close == 62150.0
    assert mde2.snapshot.candles_3m[1].close == 62200.0
    assert 1720476360 in mde2._min1_buffer
    assert mde2._min1_buffer[1720476360].volume == 0.41


def test_market_data_restore_state_preserves_maxlen():
    from market_data import MarketDataEngine

    mde = MarketDataEngine()
    mde.restore_state({"candles_3m": [], "min1_buffer": {}})
    assert mde.snapshot.candles_3m.maxlen == 500


def test_market_data_get_state_min1_buffer_keys_are_strings():
    from market_data import MarketDataEngine
    from models import Candle
    import json

    mde = MarketDataEngine()
    mde._min1_buffer = {
        1720476360: Candle(ts=1720476360, open=62200.0, high=62210.0,
                           low=62190.0, close=62205.0, volume=0.41)
    }
    state = mde.get_state()
    # Must be JSON-serialisable; dict keys must be strings
    json.dumps(state)
    assert "1720476360" in state["min1_buffer"]


# ── snapshot.timestamp (regression: never assigned, always stayed 0.0) ────────

def test_route_sets_snapshot_timestamp():
    import time
    from market_data import MarketDataEngine
    mde = MarketDataEngine()
    before = time.time()
    mde._route({
        "channel": "ticker",
        "events": [{"tickers": [{"price": "100000.0"}]}],
    })
    after = time.time()
    assert before <= mde.snapshot.timestamp <= after


# NOTE: an order-book resync trigger (force_reconnect on sequence gap) was added
# and then reverted here. sequence_num appears to be a connection-wide counter
# shared across all subscribed channels, not scoped to level2 alone, so the gap
# detector false-positived on normal multi-channel traffic and forced a
# reconnect roughly every 10s in production. See git history / memory for the
# incident; do not re-add without validating the sequencing semantics first.


# NOTE: a contiguity guard (rejecting non-60s-spaced 1m bars before aggregating
# into a 3m candle) was added and then reverted here. In production, candles
# from get_historical_candles() during preload arrived 300s apart, not 60s —
# the assumption that consecutive bars are always exactly 60s apart was wrong,
# and the guard permanently blocked 3m bar construction on every startup. See
# git history / memory for the incident; do not re-add a rigid ts-delta check
# without validating actual candle spacing against the live API first.

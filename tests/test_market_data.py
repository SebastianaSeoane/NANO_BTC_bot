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


def test_combine_3m_bars_aggregates_ohlcv_correctly():
    from market_data import _combine_3m_bars
    from models import Candle
    three = [
        Candle(ts=100, open=10.0, high=12.0, low=9.0,  close=11.0, volume=1.0),
        Candle(ts=160, open=11.0, high=15.0, low=10.5, close=14.0, volume=2.0),
        Candle(ts=220, open=14.0, high=14.5, low=8.0,  close=13.0, volume=3.0),
    ]
    result = _combine_3m_bars(three)
    assert result.ts == 100          # first bar's ts
    assert result.open == 10.0       # first bar's open
    assert result.high == 15.0       # max across the three
    assert result.low == 8.0         # min across the three
    assert result.close == 13.0      # last bar's close
    assert result.volume == 6.0      # sum across the three


def test_aggregate_1m_to_3m_groups_consecutive_triples():
    from market_data import aggregate_1m_to_3m
    from models import Candle
    bars = [Candle(ts=i * 60, open=float(i), high=float(i) + 1,
                    low=float(i) - 1, close=float(i) + 0.5, volume=1.0)
            for i in range(9)]  # 9 bars -> exactly 3 groups of 3
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 3
    assert result[0].ts == 0
    assert result[1].ts == 180   # first bar of the 2nd group of 3 (i=3 -> ts=180)
    assert result[2].ts == 360


def test_aggregate_1m_to_3m_drops_incomplete_trailing_group():
    from market_data import aggregate_1m_to_3m
    from models import Candle
    bars = [Candle(ts=i * 60, open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0)
            for i in range(8)]  # 8 bars -> 2 complete groups, 2 leftover dropped
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 2


def test_aggregate_1m_to_3m_dedupes_by_ts_keeping_last():
    from market_data import aggregate_1m_to_3m
    from models import Candle
    bars = [
        Candle(ts=0,   open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=60,  open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=120, open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0),
        Candle(ts=60,  open=9.0, high=9.0, low=9.0, close=9.0, volume=9.0),  # resend of ts=60
    ]
    result = aggregate_1m_to_3m(bars)
    assert len(result) == 1
    assert result[0].volume == 1.0 + 9.0 + 1.0  # ts=0, ts=60(resent), ts=120 — sorted by ts


def test_apply_candle_still_emits_identical_3m_bars_after_extraction():
    """Regression guard: live streaming behavior must be byte-identical to
    before the _combine_3m_bars extraction."""
    from market_data import MarketDataEngine
    engine = MarketDataEngine()
    for i in range(4):
        engine._apply_candle({
            "start": str(i * 60), "open": str(i), "high": str(i + 1),
            "low": str(i - 1), "close": str(i + 0.5), "volume": "1.0",
        })
    assert len(engine.snapshot.candles_3m) == 1
    bar = engine.snapshot.candles_3m[0]
    assert bar.ts == 0
    assert bar.open == 0.0
    assert bar.high == 3.0    # max(1,2,3) from bars i=0,1,2
    assert bar.low == -1.0    # min(-1,0,1) from bars i=0,1,2
    assert bar.close == 2.5   # i=2 -> close = 2 + 0.5
    assert bar.volume == 3.0  # 1.0 * 3

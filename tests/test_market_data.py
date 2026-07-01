import pytest
from collections import deque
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


def test_three_1m_candles_emits_3m_bar():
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
    assert len(md.snapshot.candles_3m) == 1
    bar = md.snapshot.candles_3m[0]
    assert bar.high == 50100.0
    assert bar.low == 49900.0
    assert bar.volume == 3.0
    assert bar.open == 50000.0
    assert bar.close == 50050.0


def test_six_1m_candles_emits_two_3m_bars():
    md = MarketDataEngine()
    for i in range(6):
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

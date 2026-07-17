from __future__ import annotations
import asyncio
import json
import sys
import os
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.historical_data import fetch_and_cache_candles, load_cached_candles


def _candle(ts: int, price: float = 100.0) -> dict:
    return {
        "start": str(ts), "low": str(price - 1), "high": str(price + 1),
        "open": str(price), "close": str(price + 0.5), "volume": "10.0",
    }


def test_fetch_and_cache_writes_all_candles_then_stops_after_3_empty(tmp_path):
    gw = AsyncMock()
    batch1 = {"candles": [_candle(220), _candle(160), _candle(100)]}
    batch2 = {"candles": [_candle(40), _candle(-20)]}
    empty = {"candles": []}
    gw._get.side_effect = [batch1, batch2, empty, empty, empty]

    cache_path = str(tmp_path / "test_cache.jsonl")
    n = asyncio.run(fetch_and_cache_candles("TEST-SYM", gw, cache_path))

    assert n == 5
    assert gw._get.call_count == 5   # loop must stop after 3 consecutive empty responses


def test_fetch_and_cache_stops_immediately_if_first_3_are_empty(tmp_path):
    gw = AsyncMock()
    empty = {"candles": []}
    gw._get.side_effect = [empty, empty, empty]

    cache_path = str(tmp_path / "test_cache.jsonl")
    n = asyncio.run(fetch_and_cache_candles("TEST-SYM", gw, cache_path))

    assert n == 0
    assert gw._get.call_count == 3
    assert os.path.exists(cache_path)   # still writes an (empty) cache file


def test_load_cached_candles_sorted_and_deduped_keeping_last_write(tmp_path):
    cache_path = tmp_path / "test_cache.jsonl"
    lines = [_candle(200, price=1.0), _candle(100, price=2.0), _candle(200, price=3.0)]
    with open(cache_path, "w") as f:
        for c in lines:
            f.write(json.dumps(c) + "\n")

    candles = load_cached_candles(str(cache_path))

    assert [c.ts for c in candles] == [100, 200]
    assert candles[1].open == 3.0   # last line for ts=200 wins
    assert candles[0].open == 2.0


def test_load_cached_candles_skips_blank_lines(tmp_path):
    cache_path = tmp_path / "test_cache.jsonl"
    with open(cache_path, "w") as f:
        f.write(json.dumps(_candle(100)) + "\n")
        f.write("\n")
        f.write(json.dumps(_candle(160)) + "\n")

    candles = load_cached_candles(str(cache_path))
    assert len(candles) == 2

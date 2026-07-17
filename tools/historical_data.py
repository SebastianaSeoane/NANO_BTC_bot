"""tools/historical_data.py — fetch and cache real historical OHLCV for backtesting.

One-time fetch, cached to disk. Run directly: `python3 tools/historical_data.py [SYMBOL]`.
Read-only research tool — does not touch any production trading path.
"""
from __future__ import annotations
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import Candle

_CACHE_DIR = "data"
_CHUNK_SECONDS = 300 * 60   # 300 one-minute candles per request (Coinbase's per-request max)


def _default_cache_path(symbol: str) -> str:
    return os.path.join(_CACHE_DIR, f"historical_candles_{symbol}.jsonl")


async def fetch_and_cache_candles(symbol: str, gateway, cache_path: str) -> int:
    """Walk backward from now in 300-candle windows until 3 consecutive empty
    responses (data exhausted), writing raw 1-minute candle dicts to a JSONL
    cache. Returns the number of unique candles written.

    `gateway` must expose an async `_get(path: str) -> dict` method — a real
    CoinbaseGateway in production, a mock in tests.
    """
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)

    now = int(time.time())
    end = now
    empty_streak = 0
    all_candles: dict[int, dict] = {}

    while empty_streak < 3:
        start = end - _CHUNK_SECONDS
        data = await gateway._get(
            f"/products/{symbol}/candles"
            f"?granularity=ONE_MINUTE&start={start}&end={end}&limit=300"
        )
        candles = data.get("candles", [])
        if not candles:
            empty_streak += 1
        else:
            empty_streak = 0
            for c in candles:
                all_candles[int(c["start"])] = c
        end = start

    with open(cache_path, "w") as f:
        for ts in sorted(all_candles.keys()):
            f.write(json.dumps(all_candles[ts]) + "\n")

    return len(all_candles)


def load_cached_candles(cache_path: str) -> list[Candle]:
    """Read the cache back as sorted, deduplicated Candle objects."""
    dedup: dict[int, Candle] = {}
    with open(cache_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            c = json.loads(line)
            ts = int(c["start"])
            dedup[ts] = Candle(
                ts=ts,
                open=float(c["open"]),
                high=float(c["high"]),
                low=float(c["low"]),
                close=float(c["close"]),
                volume=float(c["volume"]),
            )
    return sorted(dedup.values(), key=lambda c: c.ts)


if __name__ == "__main__":
    from gateway import CoinbaseGateway
    from config import load_config

    async def _main() -> None:
        config = load_config()
        gateway = CoinbaseGateway(config, asyncio.Queue())
        symbol = sys.argv[1] if len(sys.argv) > 1 else "BIT-31JUL26-CDE"
        cache_path = _default_cache_path(symbol)
        n = await fetch_and_cache_candles(symbol, gateway, cache_path)
        print(f"Cached {n} candles for {symbol} -> {cache_path}")

    asyncio.run(_main())

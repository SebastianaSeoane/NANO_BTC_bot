import asyncio
import time
import pytest
from collections import deque
from unittest.mock import AsyncMock, MagicMock, patch

from startup_manager import StartupManager, WARMUP_MIN_BARS, PRELOAD_CANDLES


def _make_candles(n: int) -> list[dict]:
    """Build n fake 1-minute REST candle dicts (oldest-first)."""
    return [
        {
            "start": str(1720476000 + i * 60),
            "open": "62000", "high": "62100",
            "low": "61900", "close": "62050", "volume": "1.0",
        }
        for i in range(n)
    ]


def _make_mgr(*, checkpoint_valid=False, rest_candles=None, rest_error=False):
    """Build a StartupManager with stubbed dependencies."""
    market_data = MagicMock()
    market_data.snapshot.candles_3m = deque(maxlen=500)

    gateway = MagicMock()
    gateway.raw_queue = asyncio.Queue()
    if rest_error:
        gateway.get_historical_candles = AsyncMock(return_value=[])
    else:
        gateway.get_historical_candles = AsyncMock(return_value=rest_candles or [])

    feature_engine = MagicMock()

    checkpoint = MagicMock()
    if checkpoint_valid:
        checkpoint.read = MagicMock(return_value={
            "version": 1, "strategy_version": "1.0", "config_hash": "sha256:abc",
            "written_at": time.time() - 30,
            "active_contract": "BIT-31JUL26-CDE",
            "market_data": {"candles_3m": [], "min1_buffer": {}},
            "feature_state": {
                "atr_value": None, "bandwidth_history": [],
                "volume_history": [], "atr_history": [], "last_candle_ts": -1,
            },
            "checksum": "placeholder",
        })
        checkpoint.validate = MagicMock(return_value=(True, "ok"))
    else:
        checkpoint.read = MagicMock(return_value=None)

    mgr = StartupManager(
        gateway=gateway,
        market_data=market_data,
        feature_engine=feature_engine,
        active_contract="BIT-31JUL26-CDE",
        strategy_version="1.0",
        config_hash="sha256:abc",
        checkpoint_path="/tmp/test_ckpt.json",
    )
    mgr._checkpoint = checkpoint
    return mgr, market_data, gateway


@pytest.mark.asyncio
async def test_uses_checkpoint_when_valid():
    mgr, market_data, _ = _make_mgr(checkpoint_valid=True)

    def restore(state):
        from models import Candle
        for i in range(WARMUP_MIN_BARS):
            market_data.snapshot.candles_3m.append(
                Candle(ts=1720476000 + i * 180, open=62000.0, high=62100.0,
                       low=61900.0, close=62050.0, volume=1.0)
            )
    market_data.restore_state = MagicMock(side_effect=restore)

    result = await mgr.run()
    assert result.source == "checkpoint"
    assert result.checkpoint_age_s is not None
    assert result.checkpoint_age_s < 60


@pytest.mark.asyncio
async def test_falls_back_to_live_when_no_checkpoint_and_rest_fails():
    mgr, _, _ = _make_mgr(rest_error=True)
    result = await mgr.run()
    assert result.source == "live"


@pytest.mark.asyncio
async def test_preload_injects_messages_into_raw_queue():
    rest_candles = _make_candles(3)
    mgr, market_data, gateway = _make_mgr(rest_candles=rest_candles)
    # Don't fill candles → _wait_for_warmup times out → _preload returns False
    with patch.object(mgr, "_wait_for_warmup", new=AsyncMock(return_value=False)):
        await mgr._preload()
    # All 3 candles injected as WS-format messages
    assert gateway.raw_queue.qsize() == 3
    msg = await gateway.raw_queue.get()
    assert msg["channel"] == "candles"
    assert "candles" in msg["events"][0]
    assert msg["events"][0]["candles"][0]["start"] == str(1720476000)


@pytest.mark.asyncio
async def test_preload_candles_sorted_oldest_first():
    # REST may return newest-first; confirm we sort before injecting
    rest_candles = _make_candles(5)[::-1]  # reversed (newest-first)
    mgr, market_data, gateway = _make_mgr(rest_candles=rest_candles)
    with patch.object(mgr, "_wait_for_warmup", new=AsyncMock(return_value=False)):
        await mgr._preload()
    msgs = []
    while not gateway.raw_queue.empty():
        msgs.append(await gateway.raw_queue.get())
    starts = [int(m["events"][0]["candles"][0]["start"]) for m in msgs]
    assert starts == sorted(starts)  # oldest first after sorting


@pytest.mark.asyncio
async def test_wait_for_warmup_returns_true_when_bars_ready():
    mgr, market_data, _ = _make_mgr()

    async def fill_bars():
        await asyncio.sleep(0.05)
        from models import Candle
        for i in range(WARMUP_MIN_BARS):
            market_data.snapshot.candles_3m.append(
                Candle(ts=1720476000 + i * 180, open=62000.0, high=62100.0,
                       low=61900.0, close=62050.0, volume=1.0)
            )

    asyncio.create_task(fill_bars())
    ready = await mgr._wait_for_warmup(timeout_s=2.0)
    assert ready is True


@pytest.mark.asyncio
async def test_wait_for_warmup_returns_false_on_timeout():
    mgr, _, _ = _make_mgr()
    ready = await mgr._wait_for_warmup(timeout_s=0.1)
    assert ready is False


@pytest.mark.asyncio
async def test_startup_result_has_init_time():
    mgr, _, _ = _make_mgr(rest_error=True)
    result = await mgr.run()
    assert result.init_time_s >= 0.0


@pytest.mark.asyncio
async def test_preload_returns_false_when_empty_candles():
    mgr, market_data, gateway = _make_mgr(rest_candles=[])
    result = await mgr._preload()
    assert result is False
    assert gateway.raw_queue.empty()

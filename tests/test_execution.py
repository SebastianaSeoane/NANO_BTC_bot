import asyncio, pytest, time
from unittest.mock import MagicMock, AsyncMock
from models import PaperOrder, Trade


def _config():
    cfg = MagicMock()
    cfg.MAX_QUEUE_SECS = 5.0
    cfg.URGENCY_CROSS_THRESHOLD = 1.8
    cfg.MAX_SLIPPAGE_PCT = 0.001
    cfg.SYMBOL = "BTC-PERP-INTX"
    return cfg


def test_place_limit_creates_paper_order():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())
    order_id = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    assert order_id in eng.paper_orders
    assert eng.paper_orders[order_id].status == "open"
    assert eng.paper_orders[order_id].post_only is True


def test_cancel_sets_cancelled():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    asyncio.run(eng.cancel(oid))
    assert eng.paper_orders[oid].status == "cancelled"


def test_maker_buy_fills_when_trade_at_or_below_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=49999.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled
    assert eng.paper_orders[oid].status == "filled"


def test_maker_sell_fills_when_trade_at_or_above_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("short", 50000.0, 1, reduce_only=True, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled


def test_buy_does_not_fill_when_trade_above_limit():
    from execution import ExecutionEngine
    from models import Trade
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert not filled


def test_cancel_all_cancels_open_orders():
    from execution import ExecutionEngine
    eng = ExecutionEngine(_config(), asyncio.Queue())

    async def _run():
        oid1 = await eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
        oid2 = await eng.place_limit("short", 51000.0, 1, reduce_only=True, post_only=True)
        await eng.cancel_all()
        return oid1, oid2

    oid1, oid2 = asyncio.run(_run())
    assert eng.paper_orders[oid1].status == "cancelled"
    assert eng.paper_orders[oid2].status == "cancelled"

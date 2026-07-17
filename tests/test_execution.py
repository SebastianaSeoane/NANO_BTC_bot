import asyncio, pytest, time
from unittest.mock import MagicMock, AsyncMock
from models import PaperOrder, Trade
from execution import ExecutionEngine


def _config():
    cfg = MagicMock()
    cfg.MAX_QUEUE_SECS = 5.0
    cfg.URGENCY_CROSS_THRESHOLD = 1.8
    cfg.MAX_SLIPPAGE_PCT = 0.001
    cfg.SYMBOL = "BTC-PERP-INTX"
    return cfg


def test_place_limit_creates_paper_order():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    order_id = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    assert order_id in eng.paper_orders
    assert eng.paper_orders[order_id].status == "open"
    assert eng.paper_orders[order_id].post_only is True


def test_cancel_sets_cancelled():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    asyncio.run(eng.cancel(oid))
    assert eng.paper_orders[oid].status == "cancelled"


def test_maker_buy_fills_when_trade_at_or_below_limit():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=49999.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled
    assert eng.paper_orders[oid].status == "filled"


def test_maker_sell_fills_when_trade_at_or_above_limit():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("short", 50000.0, 1, reduce_only=True, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 50000.0) in filled


def test_buy_does_not_fill_when_trade_above_limit():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(
        eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
    )
    trades = [Trade(price=50001.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert not filled


def test_stop_loss_short_fills_when_price_falls_to_stop():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    # Long position stop: direction="short", reduce_only=True, post_only=False
    oid = asyncio.run(eng.place_limit("short", 99700.0, 1, reduce_only=True, post_only=False))
    # Trade at 99700 (price fell to stop) should fill
    trades = [Trade(price=99700.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 99700.0) in filled


def test_stop_loss_does_not_fill_when_price_above_stop():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    # Long position stop at 99700: should NOT fill when price is 100000
    oid = asyncio.run(eng.place_limit("short", 99700.0, 1, reduce_only=True, post_only=False))
    trades = [Trade(price=100000.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert not filled


def test_stop_loss_long_fills_when_price_rises_to_stop():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    # Short position stop: direction="long", reduce_only=True, post_only=False
    oid = asyncio.run(eng.place_limit("long", 100300.0, 1, reduce_only=True, post_only=False))
    trades = [Trade(price=100300.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 100300.0) in filled


def test_stop_loss_long_does_not_fill_when_price_below_stop():
    eng = ExecutionEngine(_config(), asyncio.Queue())
    # Short position stop at 100300: should NOT fill when price is 99000
    oid = asyncio.run(eng.place_limit("long", 100300.0, 1, reduce_only=True, post_only=False))
    trades = [Trade(price=99000.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert not filled


def test_stop_loss_long_fills_at_gapped_trade_price_not_stop_price():
    """A long position's stop (order.direction='short') must fill at the
    actual trade print when the market has already gapped through the stop
    level, not at the nominal stop price -- a real stop-loss can't guarantee
    execution at its trigger price during a fast move."""
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(eng.place_limit("short", 99700.0, 1, reduce_only=True, post_only=False))
    # Price gapped down through the stop -- trade prints well below 99700.
    trades = [Trade(price=99400.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 99400.0) in filled
    assert eng.paper_orders[oid].fill_price == 99400.0


def test_stop_loss_short_fills_at_gapped_trade_price_not_stop_price():
    """A short position's stop (order.direction='long') must fill at the
    actual trade print when the market has already gapped through the stop
    level (upward), not at the nominal stop price."""
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(eng.place_limit("long", 100300.0, 1, reduce_only=True, post_only=False))
    trades = [Trade(price=100600.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 100600.0) in filled
    assert eng.paper_orders[oid].fill_price == 100600.0


def test_stop_loss_fills_at_exact_price_when_no_gap():
    """No gap: the stop still fills at exactly the trade print, which here
    equals the stop price -- behavior for the common non-gapped case is
    unchanged."""
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(eng.place_limit("short", 99700.0, 1, reduce_only=True, post_only=False))
    trades = [Trade(price=99700.0, size=0.1, direction="sell", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 99700.0) in filled
    assert eng.paper_orders[oid].fill_price == 99700.0


def test_take_profit_limit_still_fills_at_limit_price_not_trade_price():
    """A resting TP/entry limit order (not a stop) must keep filling at its
    own limit price -- it was resting in the book at that price, so it is
    not subject to the same gap/slippage risk as a stop-triggered order."""
    eng = ExecutionEngine(_config(), asyncio.Queue())
    oid = asyncio.run(eng.place_limit("short", 51000.0, 1, reduce_only=True, post_only=True))
    trades = [Trade(price=51500.0, size=0.1, direction="buy", ts=1)]
    filled = eng.check_fills(trades)
    assert (oid, 51000.0) in filled
    assert eng.paper_orders[oid].fill_price == 51000.0


def test_cancel_all_cancels_open_orders():
    eng = ExecutionEngine(_config(), asyncio.Queue())

    async def _run():
        oid1 = await eng.place_limit("long", 50000.0, 1, reduce_only=False, post_only=True)
        oid2 = await eng.place_limit("short", 51000.0, 1, reduce_only=True, post_only=True)
        await eng.cancel_all()
        return oid1, oid2

    oid1, oid2 = asyncio.run(_run())
    assert eng.paper_orders[oid1].status == "cancelled"
    assert eng.paper_orders[oid2].status == "cancelled"

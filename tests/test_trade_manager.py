import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock
from models import Position, SizedSignal, Signal, Regime, FeatureSnapshot, ResearchResult


def _regime():
    return Regime(label="B", stop_mult=1.5, trail_mult=2.0,
                  score_threshold=85.0, urgency_mult=1.0)


def _feature():
    return FeatureSnapshot(
        timestamp=0.0, raw_ofi=1.0, weighted_ofi=1.0, queue_imbalance=0.1,
        book_pressure=0.1, bid_ask_ratio=1.1, buyer_vol=100.0, seller_vol=50.0,
        delta_vol=50.0, aggressive_buy_pct=0.67, aggressive_sell_pct=0.33,
        bb_upper=101000.0, bb_mid=100000.0, bb_lower=99000.0,
        bandwidth=0.02, bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=25.0,
        realized_vol_20=0.5, volume_percentile=55.0,
        top5_bid_depth_usd=8000.0, top5_ask_depth_usd=7000.0,
        spread_bps=3.0, mark_price=100000.0, funding_rate=-0.00002,
        open_interest=5000000.0, open_interest_change=5000.0, equity=500.0,
        vwap=100000.0, poc_price=99900.0,
    )


def _sized(direction="long"):
    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction=direction, score=92.0, regime=r,
                 features=f, research=ResearchResult(0.0, r, True, 92.0, 10.0, f),
                 rejection_reason=None)
    return SizedSignal(signal=sig, contracts=2, entry_price=100000.0,
                       initial_stop=99700.0, tp1=100300.0, tp2=100600.0,
                       risk_dollars=5.0, notional_usd=200000.0, leverage=2.0)


def _make_exec():
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(side_effect=["stop-id", "tp1-id", "tp2-id",
                                                   "stop2-id", "stop3-id", "stop4-id",
                                                   "stop5-id"])
    exec_eng.cancel = AsyncMock()
    exec_eng.open_position = None
    return exec_eng


def test_on_entry_places_stop_and_tp1():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=0, opened_at=0.0)
    asyncio.run(tm.on_entry(_sized(), pos))
    assert exec_eng.place_limit.call_count == 2
    assert pos.stop_order_id == "stop-id"
    assert pos.tp1_order_id == "tp1-id"
    assert pos.fsm_state == 0


def test_tp1_fill_moves_stop_to_breakeven():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=0, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    tm.open_position = pos
    asyncio.run(tm.on_fill("tp1-id", 100300.0))
    assert pos.fsm_state == 1   # TP1_HIT
    assert pos.stop >= pos.entry_price  # breakeven + fees
    assert pos.contracts == 1   # 50% closed


def test_update_trail_transitions_tp1_hit_to_trailing():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100020.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=1, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.run(tm.update_trail(100400.0))   # features=None → fallback atr=200
    assert pos.fsm_state == 2   # TRAILING


def test_update_trail_ratchets_stop_upward():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100020.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=2, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.run(tm.update_trail(100500.0))   # features=None, no exit_mgr → 2×atr=400
    # trail distance = 200*2 = 400; candidate = 100500 - 400 = 100100 > 100020
    assert pos.stop == 100100.0


def test_trailing_to_tp2_resting_when_price_crosses_tp2():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100000.0,
                   stop=100400.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=2, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    asyncio.run(tm.update_trail(100700.0))   # features=None → fallback atr
    assert pos.fsm_state == 3   # TP2_RESTING
    assert pos.tp2_order_id is not None


def test_stop_fill_closes_position():
    from trade_manager import TradeManager, ENTERED
    from models import Position
    exec_eng = _make_exec()
    metrics_q = asyncio.get_event_loop().new_event_loop() if False else asyncio.Queue()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    pos.tp2_order_id = None
    tm.open_position = pos
    exec_eng.open_position = pos
    asyncio.run(tm.on_fill("stop-id", 99_700.0))
    assert tm.open_position is None
    assert exec_eng.open_position is None
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.direction == "long"
    assert stats.exit == 99_700.0
    # PnL = (99700 - 100000) * 2 * 0.01 = -6.0
    assert abs(stats.pnl - (-6.0)) < 1e-9


def test_tp2_fill_closes_position():
    from trade_manager import TradeManager, TP2_RESTING
    from models import Position
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    pos = Position(direction="long", contracts=1, entry_price=100_000.0,
                   stop=100_020.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=TP2_RESTING, opened_at=0.0)
    pos.stop_order_id = None
    pos.tp1_order_id = None
    pos.tp2_order_id = "tp2-id"
    tm.open_position = pos
    exec_eng.open_position = pos
    asyncio.run(tm.on_fill("tp2-id", 100_600.0))
    assert tm.open_position is None
    assert exec_eng.open_position is None
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    # PnL = (100600 - 100000) * 1 * 0.01 = 6.0
    assert stats.pnl == pytest.approx(6.0)
    assert stats.fsm_exit_state == TP2_RESTING


def test_instrument_cv_used_in_pnl():
    """When instrument is injected, contract_size comes from it, not the fallback."""
    from trade_manager import TradeManager, ENTERED
    from instrument import Instrument, BIT_INSTRUMENT
    from models import Position

    exec_eng = _make_exec()
    # Use BIT_INSTRUMENT (contract_size=0.01) explicitly
    tm = TradeManager(object(), exec_eng, asyncio.Queue(), instrument=BIT_INSTRUMENT)
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    pos.tp2_order_id = None
    tm.open_position = pos
    exec_eng.open_position = pos
    asyncio.run(tm.on_fill("stop-id", 99_700.0))
    stats = pt.record_trade.call_args[0][0]
    # PnL = (99700 - 100000) * 2 * 0.01 = -6.0
    assert abs(stats.pnl - (-6.0)) < 1e-9


def test_instrument_large_cv_changes_pnl():
    """A bigger contract_size produces proportionally larger PnL."""
    from trade_manager import TradeManager, ENTERED
    from instrument import Instrument
    from models import Position

    large_instr = Instrument(
        symbol_base="FAKE", exchange="Test", contract_size=1.0,
        tick_size=1.0, tick_value=1.0, settlement="Cash",
        quote_currency="USD", base_asset="BTC",
        has_funding=False, has_expiry=True, fee_taker_pct=0.0002,
    )
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue(), instrument=large_instr)
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    pos.tp2_order_id = None
    tm.open_position = pos
    exec_eng.open_position = pos
    asyncio.run(tm.on_fill("stop-id", 99_700.0))
    stats = pt.record_trade.call_args[0][0]
    # PnL = (99700 - 100000) * 2 * 1.0 = -600.0  (100× larger than the nano case)
    assert abs(stats.pnl - (-600.0)) < 1e-9

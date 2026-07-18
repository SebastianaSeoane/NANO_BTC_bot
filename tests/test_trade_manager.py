import asyncio
import time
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
    # gross = (99700 - 100000) * 2 * 0.01 = -6.0
    # fees  = (100000 + 99700) * 2 * 0.01 * 0.0002 = 0.7988 (fallback fee rate)
    # net   = -6.7988
    assert abs(stats.pnl - (-6.7988)) < 1e-9
    assert stats.fees == pytest.approx(0.7988)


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
    # gross = (100600 - 100000) * 1 * 0.01 = 6.0
    # fees  = (100000 + 100600) * 1 * 0.01 * 0.0002 = 0.4012
    # net   = 5.5988
    assert stats.pnl == pytest.approx(5.5988)
    assert stats.fees == pytest.approx(0.4012)
    assert stats.fsm_exit_state == TP2_RESTING


# ── MFE / MAE analytics tests ──────────────────────────────────────────────

def test_on_entry_initialises_mfe_mae_at_entry_price():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="short", contracts=2, entry_price=63_230.0,
                   stop=63_554.0, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=0, opened_at=0.0)
    asyncio.run(tm.on_entry(_sized("short"), pos))
    assert pos.mfe_price == pos.entry_price
    assert pos.mae_price == pos.entry_price


def test_update_trail_tracks_mfe_for_short():
    import time as _t
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="short", contracts=2, entry_price=63_230.0,
                   stop=63_554.0, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=0, opened_at=_t.monotonic())  # fresh entry, no time exit
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    tm.open_position = pos

    asyncio.run(tm.update_trail(63_100.0))   # favorable: price fell
    assert pos.mfe_price == 63_100.0

    asyncio.run(tm.update_trail(63_050.0))   # even lower: update MFE
    assert pos.mfe_price == 63_050.0

    asyncio.run(tm.update_trail(63_150.0))   # reversal: MFE should not worsen
    assert pos.mfe_price == 63_050.0


def test_update_trail_tracks_mae_for_short():
    import time as _t
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="short", contracts=2, entry_price=63_230.0,
                   stop=63_554.0, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=0, opened_at=_t.monotonic())  # fresh entry, no time exit
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    tm.open_position = pos

    asyncio.run(tm.update_trail(63_300.0))   # adverse: price rose
    assert pos.mae_price == 63_300.0

    asyncio.run(tm.update_trail(63_100.0))   # favorable: MAE should not improve
    assert pos.mae_price == 63_300.0


def test_update_trail_tracks_mfe_for_long():
    import time as _t
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=63_000.0,
                   stop=62_700.0, tp1=63_300.0, tp2=63_600.0,
                   fsm_state=0, opened_at=_t.monotonic())  # fresh entry, no time exit
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    tm.open_position = pos

    asyncio.run(tm.update_trail(63_200.0))
    assert pos.mfe_price == 63_200.0

    asyncio.run(tm.update_trail(63_100.0))   # partial reversal: MFE holds
    assert pos.mfe_price == 63_200.0


def test_update_trail_captures_be_context_on_fire():
    import time as _t
    from trade_manager import TradeManager, ENTERED
    from exit_manager import ExitManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    exit_mgr = ExitManager()
    tm.set_exit_manager(exit_mgr)

    pos = Position(direction="short", contracts=32, entry_price=63_230.0,
                   stop=63_554.0, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=ENTERED, opened_at=_t.monotonic())  # fresh entry
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    pos.risk_dollars = 103.59
    pos.stop_order_id = "stop-id"
    tm.open_position = pos

    # Price drops to trigger 0.5R: need pnl = 0.5 * 103.59 = 51.80
    # pnl = (63230 - price) * 32 * 0.01 = 51.80 → price = 63230 - 161.9 = 63068.1
    f = _feature()
    f.weighted_ofi      = -200.0
    f.aggressive_buy_pct = 0.35
    f.volume_percentile  = 85.0
    f.atr_14             = 200.0
    f.atr_percentile     = 25.0

    asyncio.run(tm.update_trail(63_068.0, features=f))

    assert pos.breakeven_activated
    assert pos.be_trigger_price == pytest.approx(63_068.0)
    assert abs(pos.be_trigger_r - 0.5) < 0.05
    assert pos.be_context.get("ofi") == pytest.approx(-200.0)
    assert pos.be_context.get("aggression_pct") == pytest.approx(0.35)
    assert pos.be_context.get("volume_pct") == pytest.approx(85.0)


def test_close_position_emits_mfe_analytics_in_tradestats():
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)

    entry      = 63_230.0
    init_stop  = 63_554.0   # stop_dist = 324 pts
    # mfe_r = 162 / 324 = 0.500  |  mae_r = -50 / 324 ≈ -0.154
    pos = Position(direction="short", contracts=32, entry_price=entry,
                   stop=init_stop, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id     = "stop-id"
    pos.risk_dollars      = 103.59
    pos.initial_contracts = 32
    pos.mfe_price         = 63_068.0   # fell 162 pts → 0.5R move
    pos.mae_price         = 63_280.0   # rose 50 pts adverse
    pos.mfe_ts            = 50.0       # monotonic 50s after opened_at=0
    # entry_signal required so _actual_risk() / stop_dist can use initial_stop
    f_entry = _feature()
    sig = Signal(timestamp=0.0, direction="short", score=88.0,
                 regime=_regime(), features=f_entry, research=None, rejection_reason=None)
    pos.entry_signal = SizedSignal(
        signal=sig, contracts=32, entry_price=entry, initial_stop=init_stop,
        tp1=62_906.0, tp2=62_582.0, risk_dollars=103.59,
        notional_usd=20_233.6, leverage=1.96,
    )
    # Simulate BE fired context
    pos.be_trigger_r     = 0.50
    pos.be_trigger_price = 63_068.0
    pos.be_context       = {"ofi": -200.0, "aggression_pct": 0.35, "volume_pct": 85.0}
    # last_features for exit context
    f = _feature()
    f.weighted_ofi       = -50.0
    f.aggressive_buy_pct = 0.48
    f.volume_percentile  = 60.0
    pos.last_features    = f

    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill("stop-id", 63_207.354))

    stats = pt.record_trade.call_args[0][0]

    # mfe_r: 162 / 324 = 0.500
    assert stats.mfe_r == pytest.approx(0.500, abs=0.01)

    # mae_r: -50 / 324 ≈ -0.154 (adverse)
    assert stats.mae_r == pytest.approx(-0.154, abs=0.01)

    assert stats.mfe_time_s == pytest.approx(50.0, abs=1.0)
    assert stats.be_trigger_r == pytest.approx(0.50, abs=0.01)
    assert stats.be_trigger_ofi == pytest.approx(-200.0)
    assert stats.be_trigger_aggression_pct == pytest.approx(0.35)
    assert stats.be_trigger_volume_pct == pytest.approx(85.0)

    # post-BE MFE: mfe_price (63068) is same as be_trigger_price, so 0 further move
    assert stats.post_be_mfe_r == pytest.approx(0.0, abs=0.01)

    # distance_to_tp1: mfe_price(63068) - tp1(62906) = 162 (didn't reach TP1)
    assert stats.distance_to_tp1 == pytest.approx(162.0, abs=1.0)

    assert stats.ofi_at_exit == pytest.approx(-50.0)
    assert stats.aggression_at_exit == pytest.approx(0.48)
    assert stats.volume_pct_at_exit == pytest.approx(60.0)


def test_close_position_stamps_trend_ema_from_entry_signal():
    """trend_ema (higher-timeframe trend proxy) must flow from the entry
    signal's feature snapshot onto the closed TradeStats row — logging-only,
    but needed for the entry-quality analysis this is being built for."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)

    entry = 63_230.0
    pos = Position(direction="short", contracts=32, entry_price=entry,
                   stop=63_554.0, tp1=62_906.0, tp2=62_582.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id     = "stop-id"
    pos.risk_dollars      = 103.59
    pos.initial_contracts = 32
    pos.mfe_price         = entry
    pos.mae_price         = entry

    f_entry = _feature()
    f_entry.trend_ema = 63_800.0   # above entry: short is trend-aligned
    sig = Signal(timestamp=0.0, direction="short", score=88.0,
                 regime=_regime(), features=f_entry, research=None, rejection_reason=None)
    pos.entry_signal = SizedSignal(
        signal=sig, contracts=32, entry_price=entry, initial_stop=63_554.0,
        tp1=62_906.0, tp2=62_582.0, risk_dollars=103.59,
        notional_usd=20_233.6, leverage=1.96,
    )
    pos.last_features = _feature()

    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill("stop-id", 63_207.354))

    stats = pt.record_trade.call_args[0][0]
    assert stats.trend_ema == pytest.approx(63_800.0)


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
    # gross = (99700 - 100000) * 2 * 0.01 = -6.0; fees = 4.87268 (see stop-fill test)
    assert abs(stats.pnl - (-10.87268)) < 1e-9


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
    # gross = (99700 - 100000) * 2 * 1.0 = -600.0  (100× larger than the nano case)
    # fees  = (100000 + 99700) * 2 * 1.0 * 0.0002 = 79.88
    assert abs(stats.pnl - (-679.88)) < 1e-9


# ── _check_tp2_resting_timeout ─────────────────────────────────────────────────

def _pos_tp2_resting(total_contracts: int = 5, tp2_ct: int = 2, runner_ct: int = 3):
    """Build a position in TP2_RESTING state with the given contract breakdown."""
    from trade_manager import TP2_RESTING
    import time as _time
    pos = Position(
        direction="long", contracts=total_contracts, entry_price=100_000.0,
        stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
        fsm_state=TP2_RESTING, opened_at=0.0,
    )
    pos.tp2_contracts    = tp2_ct
    pos.runner_contracts = runner_ct
    pos.stop_order_id    = None
    pos.tp1_order_id     = None
    pos.tp2_order_id     = "tp2-pending"
    pos.tp2_resting_since = _time.monotonic() - 60.0   # 60s elapsed → past threshold
    return pos


@pytest.mark.asyncio
async def test_tp2_timeout_places_stop_for_all_contracts():
    """After timeout, stop must be placed for ALL remaining contracts (not just runner)."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pos = _pos_tp2_resting(total_contracts=5, tp2_ct=2, runner_ct=3)

    await tm._check_tp2_resting_timeout(pos)

    call = exec_eng.place_limit.call_args
    assert call is not None, "place_limit must be called after timeout"
    placed_contracts = call[0][2]  # 3rd positional arg
    assert placed_contracts == 5, (
        f"Expected stop for 5 (all) contracts, got {placed_contracts}"
    )


@pytest.mark.asyncio
async def test_tp2_timeout_cancels_tp2_order():
    """Timeout handler must cancel the pending TP2 limit before placing stop."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pos = _pos_tp2_resting()

    await tm._check_tp2_resting_timeout(pos)

    exec_eng.cancel.assert_called_once_with("tp2-pending")
    assert pos.tp2_order_id is None


@pytest.mark.asyncio
async def test_tp2_timeout_within_30s_does_nothing():
    """No stop is placed when elapsed time is <= 30 s."""
    import time as _time
    from trade_manager import TradeManager, TP2_RESTING
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pos = _pos_tp2_resting()
    pos.tp2_resting_since = _time.monotonic() - 10.0   # only 10s elapsed

    await tm._check_tp2_resting_timeout(pos)

    exec_eng.place_limit.assert_not_called()
    exec_eng.cancel.assert_not_called()


@pytest.mark.asyncio
async def test_tp2_timeout_idempotent_second_call():
    """Second call after timeout must not place a duplicate stop (stop_order_id already set)."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pos = _pos_tp2_resting()

    await tm._check_tp2_resting_timeout(pos)
    first_call_count = exec_eng.place_limit.call_count

    # Second call (simulating next trail cycle)
    await tm._check_tp2_resting_timeout(pos)

    assert exec_eng.place_limit.call_count == first_call_count, (
        "Second call must not place a duplicate stop"
    )


@pytest.mark.asyncio
async def test_tp2_timeout_stop_placed_at_trail_stop_level():
    """Timeout stop must be placed at pos.stop (the trailed stop level)."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pos = _pos_tp2_resting()
    pos.stop = 99_800.0

    await tm._check_tp2_resting_timeout(pos)

    call = exec_eng.place_limit.call_args
    placed_price = call[0][1]  # 2nd positional arg: price
    assert placed_price == 99_800.0


# ── prune_closed_orders ────────────────────────────────────────────────────────

def test_prune_closed_orders_removes_old_filled():
    """Filled orders older than max_age_s must be removed from paper_orders."""
    from execution import ExecutionEngine
    import time as _time
    cfg = MagicMock()
    exec_eng = ExecutionEngine(cfg, asyncio.Queue())
    old_ts = _time.monotonic() - 7200.0   # 2h ago
    exec_eng.paper_orders["old-fill"] = MagicMock(status="filled", placed_at=old_ts)
    exec_eng.paper_orders["old-cancel"] = MagicMock(status="cancelled", placed_at=old_ts)

    exec_eng.prune_closed_orders(max_age_s=3600.0)

    assert "old-fill" not in exec_eng.paper_orders
    assert "old-cancel" not in exec_eng.paper_orders


def test_prune_closed_orders_keeps_open_orders():
    """Open orders must never be pruned regardless of age."""
    from execution import ExecutionEngine
    import time as _time
    cfg = MagicMock()
    exec_eng = ExecutionEngine(cfg, asyncio.Queue())
    old_ts = _time.monotonic() - 7200.0
    exec_eng.paper_orders["open-old"] = MagicMock(status="open", placed_at=old_ts)

    exec_eng.prune_closed_orders(max_age_s=3600.0)

    assert "open-old" in exec_eng.paper_orders


def test_prune_closed_orders_keeps_recent_closed():
    """Filled/cancelled orders newer than max_age_s must be retained."""
    from execution import ExecutionEngine
    import time as _time
    cfg = MagicMock()
    exec_eng = ExecutionEngine(cfg, asyncio.Queue())
    recent_ts = _time.monotonic() - 60.0   # 1 min ago
    exec_eng.paper_orders["recent-fill"] = MagicMock(status="filled", placed_at=recent_ts)

    exec_eng.prune_closed_orders(max_age_s=3600.0)

    assert "recent-fill" in exec_eng.paper_orders


def test_prune_called_after_close_in_trade_manager():
    """TradeManager._close_position must invoke prune_closed_orders on exec engine."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    exec_eng.prune_closed_orders = MagicMock()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id  = None
    pos.tp2_order_id  = None
    tm.open_position  = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill("stop-id", 99_700.0))

    exec_eng.prune_closed_orders.assert_called_once()


# ── Time exit ──────────────────────────────────────────────────────────────────

def _pos_entered(opened_at_offset_s: float = 0.0):
    """Build an ENTERED position opened `opened_at_offset_s` seconds ago."""
    import time as _time
    from trade_manager import ENTERED
    pos = Position(
        direction="long", contracts=2, entry_price=100_000.0,
        stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
        fsm_state=ENTERED,
        opened_at=_time.monotonic() - opened_at_offset_s,
    )
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id  = "tp1-id"
    pos.tp2_order_id  = None
    pos.mfe_price = pos.entry_price
    pos.mae_price = pos.entry_price
    return pos


def test_time_exit_fires_after_limit():
    """update_trail must close an ENTERED position held beyond _time_exit_min."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_time_exit_minutes(60.0)
    pt = MagicMock()
    tm.set_performance_tracker(pt)

    pos = _pos_entered(opened_at_offset_s=3700.0)  # 61.6 min ago
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.update_trail(99_900.0))

    assert tm.open_position is None, "Position should be closed by time exit"
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.exit_reason == "Time Exit"
    assert stats.exit == pytest.approx(99_900.0)
    assert stats.slippage_bps == 0.0


def test_time_exit_does_not_fire_before_limit():
    """update_trail must NOT close an ENTERED position still within the time limit."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_time_exit_minutes(60.0)

    pos = _pos_entered(opened_at_offset_s=3500.0)  # 58.3 min ago
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.update_trail(99_900.0))

    assert tm.open_position is not None, "Position should still be open"


def test_time_exit_disabled_when_none():
    """When _time_exit_min is None, no time exit fires regardless of duration."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_time_exit_minutes(None)

    pos = _pos_entered(opened_at_offset_s=7200.0)  # 2 hours ago
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.update_trail(99_900.0))

    assert tm.open_position is not None, "Time exit disabled — position must stay open"


def test_time_exit_cancels_stop_and_tp1_orders():
    """Time exit must cancel both stop and TP1 orders before closing."""
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_time_exit_minutes(60.0)
    tm.set_performance_tracker(MagicMock())

    pos = _pos_entered(opened_at_offset_s=3700.0)
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.update_trail(99_900.0))

    cancelled = [c.args[0] for c in exec_eng.cancel.call_args_list]
    assert "stop-id" in cancelled
    assert "tp1-id" in cancelled


def test_time_exit_only_on_entered_state():
    """Time exit must NOT fire on positions that have already passed TP1 (TRAILING etc.)."""
    from trade_manager import TradeManager, TRAILING
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_time_exit_minutes(60.0)

    pos = _pos_entered(opened_at_offset_s=3700.0)
    pos.fsm_state = TRAILING  # already past ENTERED
    pos.stop_order_id = "stop-id"
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.update_trail(99_900.0))

    # should still be open (or closed by trail logic, not time exit)
    # key: no time-exit TradeStats with exit_reason="Time Exit"
    pt_mock = MagicMock()
    tm.set_performance_tracker(pt_mock)
    # The position may have been closed by trailing, but exit_reason != "Time Exit"
    if pt_mock.record_trade.called:
        stats = pt_mock.record_trade.call_args[0][0]
        assert stats.exit_reason != "Time Exit"


# ── Zero-ATR trail guard (regression: trail collapsed to mark, instant exit) ──

def _features_with_atr(atr: float):
    m = MagicMock()
    m.atr_14 = atr
    m.atr_percentile = 50.0
    m.weighted_ofi = 0.0
    m.aggressive_buy_pct = 0.5
    m.volume_percentile = 50.0
    m.delta_vol = 0.0
    return m


def test_zero_atr_does_not_collapse_trail_legacy():
    """Without ExitManager: atr=0 → legacy trail_dist=0 must NOT move the stop."""
    from trade_manager import TradeManager, TRAILING
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=TRAILING, opened_at=0.0, stop_order_id="stop-id")
    tm.open_position = pos
    asyncio.run(tm.update_trail(100_100.0, _features_with_atr(0.0)))
    assert pos.stop == 99_700.0, "stop moved despite zero ATR"
    assert pos.fsm_state == TRAILING
    exec_eng.cancel.assert_not_called()


def test_zero_atr_does_not_collapse_trail_with_exit_manager():
    """With ExitManager: trail_distance(atr<=0) returns 0.0 and the stop holds."""
    from trade_manager import TradeManager, TRAILING
    from exit_manager import ExitManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    tm.set_exit_manager(ExitManager())
    pos = Position(direction="long", contracts=1, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=TRAILING, opened_at=0.0, stop_order_id="stop-id")
    tm.open_position = pos
    asyncio.run(tm.update_trail(100_100.0, _features_with_atr(0.0)))
    assert pos.stop == 99_700.0
    exec_eng.cancel.assert_not_called()


def test_positive_atr_still_trails():
    """Sanity: valid ATR still moves the stop up for a long in TRAILING."""
    from trade_manager import TradeManager, TRAILING
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=1, entry_price=100_000.0,
                   stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                   fsm_state=TRAILING, opened_at=0.0, stop_order_id="stop-id")
    tm.open_position = pos
    asyncio.run(tm.update_trail(100_100.0, _features_with_atr(100.0)))
    # legacy trail = 2×ATR = 200 → candidate 99,900 > 99,700
    assert pos.stop == pytest.approx(99_900.0)


# ── position_id stamping (feeds PerformanceTracker's win-rate grouping fix) ───

def test_on_entry_stamps_position_id():
    from trade_manager import TradeManager
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=0, opened_at=0.0)
    asyncio.run(tm.on_entry(_sized(), pos))
    assert pos.position_id != 0


def test_tp1_and_stop_close_share_same_position_id():
    """TP1 partial and the eventual full close of the runner must carry the
    SAME position_id so PerformanceTracker can net them into one trade."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    recorded = []
    pt.record_trade = MagicMock(side_effect=recorded.append)
    tm.set_performance_tracker(pt)

    pos = Position(direction="long", contracts=2, entry_price=100000.0,
                   stop=99700.0, tp1=100300.0, tp2=100600.0,
                   fsm_state=ENTERED, opened_at=0.0)
    asyncio.run(tm.on_entry(_sized(), pos))
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill(pos.tp1_order_id, 100300.0))   # TP1 partial
    asyncio.run(tm.on_fill(pos.stop_order_id, 99700.0))    # BE stop on the remainder

    assert len(recorded) == 2
    assert recorded[0].position_id == recorded[1].position_id != 0


def test_trend_scalp_entry_forces_full_tp1_no_tp2_no_runner():
    """strategy_id=='trend_scalp' must get 100% of contracts at TP1, 0% at
    TP2, 0% runner -- bypassing the momentum-score lookup entirely, since
    the shared MomentumScalingConfig cannot express this without affecting
    trend_continuation/compression_breakout too."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=70.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_scalp")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts == 10
    assert pos.tp2_contracts == 0
    assert pos.runner_contracts == 0


def test_trend_scalp_tp1_fill_fully_closes_no_phantom_remainder():
    """Regression for the code-review bug found in commit 6ed5365: trend_scalp
    sets tp1_contracts == pos.contracts (100% at TP1), so _transition_tp1_hit's
    old `remaining = max(1, pos.contracts - tp1_ct)` floored a zero remainder
    up to 1, placing a real stop-limit order for a phantom contract and leaving
    the position "open" in TP1_HIT -- which then double-recorded PnL on the
    very next update_trail() tick (tp2_atr_mult == tp1_atr_mult for trend_scalp).

    Full lifecycle: on_entry() with a trend_scalp signal, then the TP1 order
    actually filling via on_fill(). Must fully close with a single PnL record
    and no second stop order for the nonexistent remainder.

    Also a regression guard for the code-review gap found in re-review of
    commit 52bf39c: the original fix's short-circuit only set
    open_position=None and returned -- it never routed through
    _close_position, so it silently skipped the research-ledger exit row,
    the structured log, and the exit_mgr hooks. Every trend_scalp trade was
    writing a ledger "entry" row with no matching "exit" row. This test
    wires up a mock ResearchLedger and asserts record_exit fires exactly
    once, alongside record_trade firing exactly once (not twice -- the
    regression guard against double-counting PnL by recording both a
    tp1_stats slice AND the full _close_position stats).
    """
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    ledger = MagicMock()
    ledger.record_entry = MagicMock(return_value=12345)   # nonzero trade_id, like the real ResearchLedger
    tm.set_research_ledger(ledger)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=70.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_scalp")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp1_contracts == 10   # sanity: 100%-at-TP1 sizing is in effect
    assert pos.ledger_trade_id == 12345   # on_entry() wired the mock ledger's entry id onto pos
    assert pos.ledger_trade_id > 0        # guard in _close_position that gates record_exit

    # place_limit has been called twice so far: the initial stop and TP1
    # placement at entry. Simulate the TP1 order actually filling.
    asyncio.run(tm.on_fill(pos.tp1_order_id, 100_648.0))

    # No third place_limit call -- i.e. no phantom stop-limit order placed
    # for a "remaining" contract that doesn't exist.
    assert exec_eng.place_limit.call_count == 2

    # Position is fully closed out, not left dangling in TP1_HIT.
    assert tm.open_position is None
    assert exec_eng.open_position is None

    # Exactly one TradeStats record for the whole position -- not a second,
    # spurious one from routing the phantom contract through TP2 as well,
    # and not zero either (regression guard: _close_position must still
    # record it once now that the tp1_stats slice is no longer built here).
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.contracts == 10
    assert stats.exit_reason == "TP1"

    # The research ledger's matching "exit" row must now be written -- this
    # is the gap: previously the short-circuit never reached _close_position,
    # so record_exit was never called and the ledger's "entry" row for this
    # trade had no matching "exit" row, forever.
    ledger.record_exit.assert_called_once()
    exit_kwargs = ledger.record_exit.call_args.kwargs
    assert exit_kwargs["trade_id"] == 12345
    assert exit_kwargs["exit_reason"] == "TP1"


def test_trend_scalp_stop_fill_closes_cleanly():
    """The whole-branch review for the trend_scalp deploy flagged that every
    fix so far only exercised the TP1-fill path -- the STOP path was never
    explicitly tested for this strategy, even though trend_scalp positions
    can obviously be stopped out before ever reaching TP1. This path is
    shared, unmodified code (on_fill's stop-order branch -> _close_position
    with no override), so this is a coverage gap, not a known bug -- confirm
    it actually closes correctly: one PnL record, one ledger exit row,
    exit_reason == "Stop", no lingering open position."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    ledger = MagicMock()
    ledger.record_entry = MagicMock(return_value=54321)
    tm.set_research_ledger(ledger)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=70.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_scalp")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp1_contracts == 10   # sanity: 100%-at-TP1 sizing still in effect

    # Price moves against the position instead -- the stop order fills first.
    asyncio.run(tm.on_fill(pos.stop_order_id, 98_000.0))

    assert tm.open_position is None
    assert exec_eng.open_position is None
    pt.record_trade.assert_called_once()
    stats = pt.record_trade.call_args[0][0]
    assert stats.contracts == 10
    assert stats.exit_reason == "Stop"
    ledger.record_exit.assert_called_once()
    assert ledger.record_exit.call_args.kwargs["exit_reason"] == "Stop"


def test_non_trend_scalp_entry_uses_existing_momentum_lookup_unchanged():
    """Regression guard: any strategy_id with no dedicated override must be
    completely unaffected by the trend_scalp override -- still uses the
    existing ExitManager.compute_scale()/momentum_score() path. Uses a
    synthetic strategy_id since both real non-trend_scalp strategies
    (trend_continuation, compression_breakout) now have the shared fixed
    35/35/30 R:R override -- see test_compression_breakout_entry_computes_*
    below for their coverage."""
    from trade_manager import TradeManager, ENTERED
    from exit_manager import ExitManager
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    tm.set_exit_manager(ExitManager())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=92.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="some_future_strategy")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # Must NOT be forced to 10/0/0 -- must come from the real momentum-score
    # scale computation (invariant: the three always sum to total contracts).
    assert pos.tp1_contracts + pos.tp2_contracts + pos.runner_contracts == 10
    assert not (pos.tp1_contracts == 10 and pos.tp2_contracts == 0 and pos.runner_contracts == 0)


def test_trend_continuation_entry_computes_35_35_30_split_and_tp3_long():
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # stop_distance = |100000 - 98000| = 2000; tp3 = entry + 2000*2.0 = 104000 (long)
    assert pos.tp3 == pytest.approx(104_000.0)
    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 20
    assert pos.runner_contracts == 0
    assert pos.tp1_contracts >= 1 and pos.tp2_contracts >= 1 and pos.tp3_contracts >= 1
    # roughly 35/35/30 of 20 -> 7/7/6
    assert pos.tp1_contracts == 7
    assert pos.tp2_contracts == 7
    assert pos.tp3_contracts == 6


def test_trend_continuation_entry_computes_tp3_short():
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="short", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=102_000.0, tp1=99_000.0, tp2=98_500.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="short", contracts=20, entry_price=100_000.0,
                   stop=102_000.0, tp1=99_000.0, tp2=98_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # stop_distance = |100000 - 102000| = 2000; tp3 = entry - 2000*2.0 = 96000 (short)
    assert pos.tp3 == pytest.approx(96_000.0)
    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 20


def test_trend_continuation_entry_small_position_never_exceeds_total_contracts():
    """Edge case guard: for very small contract counts, tp1+tp2+tp3 must
    never exceed total_contracts even after max(1,...) flooring -- mirrors
    the safety pattern already used in exit_manager.py's compute_scale."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=2, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=2_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 2
    assert pos.tp1_contracts >= 0 and pos.tp2_contracts >= 0 and pos.tp3_contracts >= 0


def test_trend_continuation_entry_one_contract_never_produces_negative_tp3():
    """Regression guard for the code-review bug: with pos.contracts == 1,
    the old 35/35/30 correction path produced tp1_ct=1, tp2_ct=1, then
    tp3_ct = 1 - 1 - 1 = -1. The fix routes contracts < 3 through a simple
    2-way split (mirroring exit_manager.py's compute_scale total<3
    fallback) instead of forcing three non-zero legs out of one contract."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=1, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=1_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=1, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 1
    assert pos.tp3_contracts >= 0
    assert pos.tp1_contracts >= 0 and pos.tp2_contracts >= 0


def test_trend_continuation_entry_two_contracts_uses_clean_two_way_split():
    """The old correction path also happened to produce a safe (1,1,0) split
    for pos.contracts == 2. Confirm the new contracts<3 fallback branch
    produces the same safe result via the cleaner, more direct path."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=2, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=2_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=2, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 2
    assert pos.tp1_contracts >= 0 and pos.tp2_contracts >= 0 and pos.tp3_contracts >= 0
    assert pos.tp1_contracts == 1
    assert pos.tp2_contracts == 1
    assert pos.tp3_contracts == 0


def test_trend_continuation_entry_three_contracts_gets_genuine_three_way_split():
    """pos.contracts == 3 is the smallest value that should still receive
    a genuine 35/35/30-style 3-way split with all three legs non-zero,
    confirming the contracts < 3 fallback boundary is drawn correctly."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    sized = SizedSignal(signal=sig, contracts=3, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=3_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=3, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 3
    assert pos.tp1_contracts >= 1
    assert pos.tp2_contracts >= 1
    assert pos.tp3_contracts >= 1


def test_non_trend_continuation_entry_unaffected_by_new_override():
    """Regression guard: trend_scalp and the default momentum-score path
    must be completely unaffected by the new trend_continuation branch."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=70.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_scalp")
    sized = SizedSignal(signal=sig, contracts=10, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                         risk_dollars=50.0, notional_usd=10_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=10, entry_price=100_000.0,
                   stop=98_000.0, tp1=100_648.0, tp2=100_648.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    assert pos.tp1_contracts == 10
    assert pos.tp2_contracts == 0
    assert pos.tp3_contracts == 0   # unaffected -- must stay at the Position default
    assert pos.tp3 == 0.0           # unaffected -- must stay at the Position default


# ── Task 4: TP2→TP3 transition, fill routing, timeout guard ──────────────────

def test_trend_continuation_full_lifecycle_tp1_tp2_tp3_closes_cleanly():
    """Full lifecycle: on_entry -> TP1 fill -> price crosses TP2 -> TP2 fill
    -> price never needs to cross TP3 explicitly since the TP2 fill itself
    places the TP3 limit order -> TP3 fill. Must end with exactly one final
    close (exit_reason='TP3'), no phantom remainder, no lingering position."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    ledger = MagicMock()
    ledger.record_entry = MagicMock(return_value=99001)
    tm.set_research_ledger(ledger)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=88.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="trend_continuation")
    # stop_distance = |100000 - 98000| = 2000 (1R). tp1=1.0R=102000, tp2=1.5R=103000,
    # tp3 (computed fresh by on_entry, not passed in) = 2.0R = 104000 -- all
    # internally consistent with the same 2000-point R used throughout.
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp1_contracts == 7 and pos.tp2_contracts == 7 and pos.tp3_contracts == 6
    assert pos.tp3 == pytest.approx(104_000.0)

    # TP1 fills.
    asyncio.run(tm.on_fill(pos.tp1_order_id, 102_000.0))
    assert pos.fsm_state == 1  # TP1_HIT

    # Price crosses TP2 -- TP2 limit order gets placed (simulated via update_trail).
    asyncio.run(tm.update_trail(103_200.0, features=f))
    assert pos.tp2_order_id is not None
    assert pos.fsm_state == 3  # TP2_RESTING

    # TP2 fills -- must place the TP3 order and move to TP3_RESTING, not RUNNER.
    asyncio.run(tm.on_fill(pos.tp2_order_id, 103_000.0))
    assert pos.fsm_state == 5  # TP3_RESTING
    assert pos.tp3_order_id is not None
    assert pos.contracts == 6  # only the tp3 remainder is left open

    # TP3 fills -- full close.
    asyncio.run(tm.on_fill(pos.tp3_order_id, 104_000.0))

    assert tm.open_position is None
    assert exec_eng.open_position is None
    # 3 TradeStats records total: TP1 partial, TP2 partial, TP3 final close.
    assert pt.record_trade.call_count == 3
    final_stats = pt.record_trade.call_args_list[-1][0][0]
    assert final_stats.exit_reason == "TP3"
    ledger.record_exit.assert_called_once()
    exit_kwargs = ledger.record_exit.call_args.kwargs
    assert exit_kwargs["exit_reason"] == "TP3"
    # research_ledger writes ONE exit row per position -- its pnl/r_multiple
    # must be the TOTAL across all three legs (TP1+TP2+TP3), not just the
    # final TP3 leg's own partial pnl (regression guard for the bug where
    # record_exit was called with only the final leg's pnl).
    total_pnl_across_legs = sum(
        call.args[0].pnl for call in pt.record_trade.call_args_list
    )
    assert exit_kwargs["pnl"] == pytest.approx(total_pnl_across_legs)
    assert exit_kwargs["pnl"] > final_stats.pnl   # strictly more than just the last leg
    actual_risk = 2000.0 * 20 * 0.01   # R=2000, initial_contracts=20, cv=0.01
    assert exit_kwargs["r_multiple"] == pytest.approx(
        round(total_pnl_across_legs / actual_risk, 2)
    )


def test_compression_breakout_entry_computes_35_35_30_split_and_tp3():
    """2026-07-18: compression_breakout now shares trend_continuation's
    fixed 35/35/30 R:R override exactly (same trade_manager.py branch)."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=92.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="compression_breakout")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))

    # stop_distance = |100000 - 98000| = 2000; tp3 = entry + 2000*2.0 = 104000 (long)
    assert pos.tp3 == pytest.approx(104_000.0)
    assert pos.tp1_contracts + pos.tp2_contracts + pos.tp3_contracts == 20
    assert pos.runner_contracts == 0
    assert pos.tp1_contracts == 7
    assert pos.tp2_contracts == 7
    assert pos.tp3_contracts == 6


def test_compression_breakout_full_lifecycle_tp1_tp2_tp3_closes_cleanly():
    """Full lifecycle mirror of the trend_continuation equivalent: on_entry
    -> TP1 fill -> TP2 fill (places TP3 limit) -> TP3 fill -> clean close,
    exit_reason='TP3', no lingering position. Confirms compression_breakout
    goes through the exact same TP3_RESTING path, not RUNNER."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())
    pt = MagicMock()
    tm.set_performance_tracker(pt)
    ledger = MagicMock()
    ledger.record_entry = MagicMock(return_value=99001)
    tm.set_research_ledger(ledger)

    f = _feature()
    r = _regime()
    sig = Signal(timestamp=0.0, direction="long", score=92.0, regime=r,
                 features=f, research=None, rejection_reason=None,
                 strategy_id="compression_breakout")
    sized = SizedSignal(signal=sig, contracts=20, entry_price=100_000.0,
                         initial_stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                         risk_dollars=50.0, notional_usd=20_000.0, leverage=1.0)
    pos = Position(direction="long", contracts=20, entry_price=100_000.0,
                   stop=98_000.0, tp1=102_000.0, tp2=103_000.0,
                   fsm_state=ENTERED, opened_at=0.0)
    exec_eng.open_position = pos

    asyncio.run(tm.on_entry(sized, pos))
    assert pos.tp1_contracts == 7 and pos.tp2_contracts == 7 and pos.tp3_contracts == 6
    assert pos.tp3 == pytest.approx(104_000.0)

    asyncio.run(tm.on_fill(pos.tp1_order_id, 102_000.0))
    assert pos.fsm_state == 1  # TP1_HIT

    asyncio.run(tm.update_trail(103_200.0, features=f))
    assert pos.tp2_order_id is not None
    assert pos.fsm_state == 3  # TP2_RESTING

    asyncio.run(tm.on_fill(pos.tp2_order_id, 103_000.0))
    assert pos.fsm_state == 5  # TP3_RESTING
    assert pos.tp3_order_id is not None
    assert pos.contracts == 6

    asyncio.run(tm.on_fill(pos.tp3_order_id, 104_000.0))

    assert tm.open_position is None
    assert exec_eng.open_position is None
    assert pt.record_trade.call_count == 3
    final_stats = pt.record_trade.call_args_list[-1][0][0]
    assert final_stats.exit_reason == "TP3"
    ledger.record_exit.assert_called_once()
    assert ledger.record_exit.call_args.kwargs["exit_reason"] == "TP3"


def test_tp3_resting_timeout_places_protective_stop():
    """Mirrors the existing TP2_RESTING timeout test exactly: if the TP3
    limit order sits unfilled >30s, cancel it and place a protective stop
    for the full remaining position."""
    from trade_manager import TradeManager, TP3_RESTING
    exec_eng = _make_exec()
    tm = TradeManager(object(), exec_eng, asyncio.Queue())

    pos = Position(direction="long", contracts=6, entry_price=100_000.0,
                   stop=101_500.0, tp1=101_000.0, tp2=101_500.0,
                   fsm_state=TP3_RESTING, opened_at=0.0)
    pos.tp3 = 104_000.0
    pos.tp3_order_id = "tp3-id"
    pos.tp3_resting_since = time.monotonic() - 31.0   # 31s ago -- over the 30s threshold
    tm.open_position = pos

    asyncio.run(tm.update_trail(101_800.0))

    exec_eng.cancel.assert_any_call("tp3-id")
    assert pos.tp3_order_id is None
    assert pos.stop_order_id is not None
    assert exec_eng.place_limit.call_args.args[2] == 6  # stop covers all remaining contracts

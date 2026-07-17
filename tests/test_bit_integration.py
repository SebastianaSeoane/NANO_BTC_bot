"""End-to-end regression tests for BIT instrument migration.

These tests verify that:
1. PnL math is unchanged (contract_size=0.01 is the same for BIT and PERP)
2. Funding filter is skipped for BIT
3. Risk sizing uses BIT_INSTRUMENT.contract_size
4. TradeManager PnL uses instrument.contract_size
5. ContractManager blocks entry when near expiry
6. ShadowTrader uses BIT_INSTRUMENT.contract_size
7. Gateway active_product_id flows through to subscribe messages
"""
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock
from instrument import BIT_INSTRUMENT, Instrument
from contract_manager import ContractManager
from risk import RiskEngine
from models import FeatureSnapshot, Regime, ResearchResult, Signal, Position, SizedSignal


def _feature(funding_rate: float = 0.0, equity: float = 500.0) -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5, buyer_vol=300.0, seller_vol=100.0,
        delta_vol=200.0, aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=30.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=funding_rate,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=equity, vwap=100_000.0, poc_price=99_900.0,
    )


def _signal(direction: str = "long", funding_rate: float = 0.0) -> Signal:
    f = _feature(funding_rate=funding_rate)
    r = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=83.0, urgency_mult=1.0)
    res = ResearchResult(1_000_000.0, r, True, 92.0, 10.0, f)
    return Signal(1_000_000.0, direction=direction, score=92.0, regime=r,
                  features=f, research=res, rejection_reason=None)


def _config():
    c = MagicMock()
    c.MAX_LEVERAGE = 3.0
    c.LIQ_SAFETY_RATIO = 0.30
    c.RISK_PCT = 0.01
    return c


def _supervisor():
    s = MagicMock()
    s.halt = False
    s.open_position = None
    return s


# ── PnL math is unchanged ───────────────────────────────────────────────────

def test_pnl_math_unchanged_for_bit():
    """PnL = price_change × contracts × 0.01 — same for BIT as for PERP."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(return_value="order-1")
    exec_eng.cancel = AsyncMock()
    exec_eng.open_position = None
    pt = MagicMock()

    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue(), BIT_INSTRUMENT)
    tm.set_performance_tracker(pt)

    pos = Position(
        direction="long", contracts=2, entry_price=100_000.0,
        stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
        fsm_state=ENTERED, opened_at=0.0,
    )
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill("stop-id", 99_700.0))
    stats = pt.record_trade.call_args[0][0]
    # gross = (99700 - 100000) × 2 × 0.01 = -6.0 — unchanged from pre-migration
    # fees  = (100000 + 99700) × 2 × 0.01 × 0.00122 = 4.87268
    assert abs(stats.pnl - (-10.87268)) < 1e-9


# ── Risk sizing uses Instrument ──────────────────────────────────────────────

def test_risk_sizing_with_bit_instrument():
    """RiskEngine uses BIT_INSTRUMENT.contract_size (0.01) — same as legacy."""
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0, supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    # risk_dollars = equity × 0.01 = 500 × 0.01 = 5.0
    assert abs(result.risk_dollars - 5.0) < 1e-9


# ── Funding filter is bypassed for BIT ──────────────────────────────────────

def test_bit_funding_filter_bypassed():
    """A signal with high funding_rate is NOT blocked when has_funding=False."""
    from signal_engine import SignalEngine
    from strategy_base import RouterResult, StrategyResult
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0
    cfg.MAX_BOOK_IMBALANCE = 0.80
    cfg.MIN_TRADE_INTERVAL_S = 0.0

    # Positive funding rate that would block a long with has_funding=True
    sig_engine = SignalEngine(cfg, has_funding=False)

    from research import ResearchEngine
    res_engine = ResearchEngine(has_funding=False)
    res_result = res_engine.analyse(_feature(funding_rate=0.001))  # very high positive funding

    # fund_score=50.0 (neutral) — verify long_score is positive and unaffected
    assert res_result.long_score > 0, "long_score must be positive with neutral funding"

    # With has_funding=False, funding gate is bypassed.
    # The feature set has OFI=80, delta_vol=200, aggressive_buy_pct=0.75 — strong long
    # but funding_rate=0.001 > MAX_FUNDING_LONG=0.0001, which would block a long
    # when has_funding=True. With has_funding=False the gate is skipped.
    # SignalEngine now accepts RouterResult — wrap the strategy selection.
    f = _feature(funding_rate=0.001)
    strategy_result = StrategyResult(
        strategy_id="compression_breakout",
        direction="long",
        confidence=res_result.long_score,
        stop_distance=200.0,
        tp1_atr_mult=1.5,
        tp2_atr_mult=3.0,
        regime=res_result.regime,
        features=f,
    )
    router_result = RouterResult(
        timestamp=f.timestamp,
        selected=strategy_result,
        candidates=[strategy_result],
        features=f,
    )
    sig = sig_engine.evaluate(router_result, open_position=None)
    assert sig is not None, (
        "Long signal must not be blocked by funding_rate=0.001 when has_funding=False"
    )
    assert sig.direction == "long", "Bullish feature set should produce long signal"


# ── ContractManager blocks entry near expiry ─────────────────────────────────

def test_near_expiry_blocks_no_entry():
    """ContractManager.is_near_expiry=True should be checked in main.py to block entries."""
    import datetime as dt_mod
    from datetime import timezone, datetime
    cm = ContractManager(BIT_INSTRUMENT)
    # Simulate 1 day to expiry
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=1)
    assert cm.is_near_expiry is True
    assert cm.needs_rollover is False  # not yet expired, just near


def test_on_expiry_day_needs_rollover():
    """On or after expiry, needs_rollover must be True."""
    import datetime as dt_mod
    from datetime import timezone, datetime
    cm = ContractManager(BIT_INSTRUMENT)
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(hours=1)
    assert cm.needs_rollover is True


# ── Instrument tick_size flows to breakeven ───────────────────────────────────

def test_bit_breakeven_uses_5_dollar_tick():
    """BreakevenConfig with BIT tick_size=5.0 produces a $10 buffer (2 ticks)."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True, trigger_r=0.5,
            offset_ticks=2, tick_size=BIT_INSTRUMENT.tick_size,
            include_fees=False, fee_pct=0.0,
        )
    )
    be = mgr.breakeven_stop(60_000.0, "long")
    assert abs(be - 60_010.0) < 1e-9  # 2 × $5 = $10 buffer


# ── ContractManager symbol format ────────────────────────────────────────────

def test_contract_manager_symbol_format():
    """ContractManager._parse_expiry('BIT-25JUL25') returns a valid datetime."""
    cm = ContractManager(BIT_INSTRUMENT)
    dt = cm._parse_expiry("BIT-25JUL25")
    assert dt is not None
    assert dt.year == 2025
    assert dt.month == 7
    assert dt.day == 25


# ── ShadowTrader uses BIT contract size ──────────────────────────────────────

def test_shadow_trader_uses_bit_contract_size():
    """ShadowTrader with BIT_INSTRUMENT uses contract_size=0.01 for PnL math."""
    from shadow_trader import ShadowTrader

    diag = MagicMock()
    diag.record_shadow_open = MagicMock()
    diag.record_shadow_close = MagicMock()

    st = ShadowTrader(diag, BIT_INSTRUMENT)

    f = _feature()
    r = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=83.0, urgency_mult=1.0)
    res = ResearchResult(1_000_000.0, r, True, 92.0, 10.0, f)
    sig = Signal(1_000_000.0, direction="long", score=92.0, regime=r,
                 features=f, research=res, rejection_reason=None)
    sized = SizedSignal(signal=sig, contracts=2, entry_price=100_000.0,
                        initial_stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
                        risk_dollars=5.0, notional_usd=200_000.0, leverage=2.0)

    st.enter(sized, 100_000.0)
    st.update(99_700.0)  # trigger stop

    result = diag.record_shadow_close.call_args[0][0]
    # gross = (99700 - 100000) × 2 × 0.01 = -6.0; fees = 4.87268 (rounded to 4dp)
    assert abs(result["pnl"] - (-10.8727)) < 1e-9


# ── Gateway active_product_id updated by ContractManager ─────────────────────

def test_gateway_active_product_id_updated_by_contract_manager():
    """_build_subscribe_msg uses active_product_id when ContractManager overrides it."""
    from gateway import CoinbaseGateway

    cfg = MagicMock()
    cfg.CDP_KEY_NAME = "organizations/o/apiKeys/k"
    cfg.CDP_PRIVATE_KEY = (
        "-----BEGIN EC PRIVATE KEY-----\n"
        "MHcCAQEEIH5PwyTCbSQb8yCXURgJamXoNxwoRDTpAZBiCOwC32WPoAoGCCqGSM49\n"
        "AwEHoUQDQgAENbsMkx7JbBvwA3xOB3+WFod2pnTr42ckJJ54kV1aP7Do44GtJEqo\n"
        "nJ/rJJTfYp4vy0mhzXhhVDt/un2KGiikWQ==\n"
        "-----END EC PRIVATE KEY-----"
    )
    cfg.SYMBOL = "BIT-25JUL25"
    gw = CoinbaseGateway(cfg, asyncio.Queue())

    # ContractManager sets this on rollover
    gw.active_product_id = "BIT-29AUG25"

    msg = gw._build_subscribe_msg("level2")
    assert msg["product_ids"] == ["BIT-29AUG25"]

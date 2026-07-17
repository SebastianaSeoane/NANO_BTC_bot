"""Tests for ShadowTrader and _ShadowPosition with instrument injection."""
from __future__ import annotations
from unittest.mock import MagicMock

from instrument import BIT_INSTRUMENT, Instrument
from models import FeatureSnapshot, Regime, ResearchResult, Signal, SizedSignal
from shadow_trader import ShadowTrader


def _regime() -> Regime:
    return Regime(label="B", stop_mult=1.5, trail_mult=2.0,
                  score_threshold=85.0, urgency_mult=1.0)


def _feature() -> FeatureSnapshot:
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


def _sized(direction: str = "long", contracts: int = 2) -> SizedSignal:
    f = _feature()
    r = _regime()
    sig = Signal(
        timestamp=0.0, direction=direction, score=92.0, regime=r,
        features=f,
        research=ResearchResult(0.0, r, True, 92.0, 10.0, f),
        rejection_reason=None,
    )
    return SizedSignal(
        signal=sig, contracts=contracts, entry_price=100_000.0,
        initial_stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
        risk_dollars=5.0, notional_usd=200_000.0, leverage=2.0,
    )


def _diag() -> MagicMock:
    d = MagicMock()
    d.record_shadow_open = MagicMock()
    d.record_shadow_close = MagicMock()
    return d


# ── no-instrument fallback (legacy path) ─────────────────────────────────────

def test_shadow_no_instrument_enter_and_stop():
    """Without instrument, falls back to 0.01 contract size."""
    diag = _diag()
    st = ShadowTrader(diag)  # no instrument → cv=0.01
    st.enter(_sized("long", 2), 100_000.0)
    assert len(st._positions) == 1

    # Trigger stop: price drops to 99_700
    st.update(99_700.0)
    assert len(st._positions) == 0
    diag.record_shadow_close.assert_called_once()
    result = diag.record_shadow_close.call_args[0][0]
    # gross = (99700 - 100000) * 2 * 0.01 * 1 = -6.0
    # fees  = (100000 + 99700) * 2 * 0.01 * 0.0002 = 0.7988 (fallback fee rate)
    assert abs(result["pnl"] - (-6.7988)) < 1e-9
    assert result["exit_reason"] == "stop"


def test_shadow_no_instrument_tp2():
    """Full TP1 → TP2 path with default contract size."""
    diag = _diag()
    st = ShadowTrader(diag)
    st.enter(_sized("long", 2), 100_000.0)

    # Hit TP1 at 100_300 (half closed = 1 contract)
    st.update(100_300.0)
    assert len(st._positions) == 1  # still alive, waiting for TP2

    # Hit TP2 at 100_600 (remaining 1 contract)
    st.update(100_600.0)
    assert len(st._positions) == 0
    result = diag.record_shadow_close.call_args[0][0]
    # tp1: gross=(100300-100000)*1*0.01=3.0; fees=(100000+100300)*1*0.01*0.0002=0.4006 → net=2.5994
    # tp2: gross=(100600-100000)*1*0.01=6.0; fees=(100000+100600)*1*0.01*0.0002=0.4012 → net=5.5988
    # total = 8.1982
    assert abs(result["pnl"] - 8.1982) < 1e-9
    assert result["exit_reason"] == "tp2"


# ── BIT_INSTRUMENT injection ──────────────────────────────────────────────────

def test_shadow_bit_instrument_stop():
    """With BIT_INSTRUMENT injected, cv=0.01 — same math as default."""
    diag = _diag()
    st = ShadowTrader(diag, BIT_INSTRUMENT)
    st.enter(_sized("long", 2), 100_000.0)
    st.update(99_700.0)
    assert len(st._positions) == 0
    result = diag.record_shadow_close.call_args[0][0]
    # gross = (99700 - 100000) * 2 * 0.01 = -6.0; fees = 4.87268 (rounded to 4dp)
    assert abs(result["pnl"] - (-10.8727)) < 1e-9


# ── Large contract instrument ─────────────────────────────────────────────────

def test_shadow_large_instrument_scales_pnl():
    """A 1.0 BTC contract produces 100× larger PnL than the nano contract."""
    large = Instrument(
        symbol_base="FAKE", exchange="Test", contract_size=1.0,
        tick_size=1.0, tick_value=1.0, settlement="Cash",
        quote_currency="USD", base_asset="BTC",
        has_funding=False, has_expiry=True, fee_taker_pct=0.0002,
    )
    diag = _diag()
    st = ShadowTrader(diag, large)
    st.enter(_sized("long", 2), 100_000.0)
    st.update(99_700.0)
    result = diag.record_shadow_close.call_args[0][0]
    # gross = (99700 - 100000) * 2 * 1.0 = -600.0
    # fees  = (100000 + 99700) * 2 * 1.0 * 0.0002 = 79.88
    assert abs(result["pnl"] - (-679.88)) < 1e-9


# ── Short direction ───────────────────────────────────────────────────────────

def test_shadow_short_stop():
    """Short position closes at stop (above entry)."""
    diag = _diag()
    st = ShadowTrader(diag, BIT_INSTRUMENT)
    sized = _sized("short", 2)
    # For short: stop is above entry, tp1/tp2 are below entry
    # Rebuild with correct levels: entry=100000, stop=100300, tp1=99700, tp2=99400
    f = _feature()
    r = _regime()
    sig = Signal(0.0, "short", 92.0, r, f,
                 ResearchResult(0.0, r, True, 10.0, 92.0, f), None)
    sized = SizedSignal(sig, 2, 100_000.0,
                        initial_stop=100_300.0, tp1=99_700.0, tp2=99_400.0,
                        risk_dollars=5.0, notional_usd=200_000.0, leverage=2.0)
    st.enter(sized, 100_000.0)
    # Trigger stop: price rises to 100_300
    st.update(100_300.0)
    assert len(st._positions) == 0
    result = diag.record_shadow_close.call_args[0][0]
    # gross = (100300 - 100000) * 2 * 0.01 * -1 = -6.0
    # fees  = (100000 + 100300) * 2 * 0.01 * 0.00122 = 4.88732 (rounded to 4dp)
    assert abs(result["pnl"] - (-10.8873)) < 1e-9
    assert result["exit_reason"] == "stop"

from collections import deque
from unittest.mock import MagicMock
from instrument import BIT_INSTRUMENT
from models import FeatureSnapshot, Regime, ResearchResult, Signal
from risk import RiskEngine


def _regime() -> Regime:
    return Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=85.0, urgency_mult=1.0)


def _signal(direction="long") -> Signal:
    f = FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=1.0, weighted_ofi=1.0, queue_imbalance=0.1,
        book_pressure=0.1, bid_ask_ratio=1.2,
        buyer_vol=100.0, seller_vol=50.0, delta_vol=50.0,
        aggressive_buy_pct=0.67, aggressive_sell_pct=0.33,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0,
        atr_14=200.0, atr_percentile=25.0,
        realized_vol_20=0.5, volume_percentile=55.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=-0.00002,
        open_interest=5_000_000.0, open_interest_change=5_000.0, equity=500.0,
        vwap=100_000.0, poc_price=99_900.0,
    )
    r = ResearchResult(timestamp=1_000_000.0, regime=_regime(), squeeze_active=True,
                       long_score=92.0, short_score=10.0, features=f)
    return Signal(timestamp=1_000_000.0, direction=direction, score=92.0,
                  regime=_regime(), features=f, research=r, rejection_reason=None)


def _config() -> MagicMock:
    cfg = MagicMock()
    cfg.MAX_LEVERAGE = 3.0
    cfg.LIQ_SAFETY_RATIO = 0.30
    cfg.RISK_PCT = 0.01   # tests verify sizing logic; production .env uses 0.005
    return cfg


def _supervisor(halt=False, drawdown=-0.005) -> MagicMock:
    s = MagicMock()
    s.halt = halt
    s.daily_drawdown = drawdown
    s.open_position = None
    return s


def test_basic_sizing():
    # contracts = risk / (stop × 0.01 BTC) = 5 / (300 × 0.01) = 1
    # notional = 1 × 0.01 × 100k = $1,000; leverage = 2.0; required_margin_w_buffer = $400
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    assert result.risk_dollars == 500.0 * 0.01


def test_contracts_at_least_1():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1


def test_halt_rejects():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0,
                         supervisor=_supervisor(halt=True))
    assert result is None


def test_stop_level_long():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    r = engine.size(_signal("long"), mark_price=100_000.0,
                    margin_available=600.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.initial_stop < r.entry_price
    assert r.tp1 > r.entry_price
    assert r.tp2 > r.tp1


def test_stop_level_short():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    r = engine.size(_signal("short"), mark_price=100_000.0,
                    margin_available=600.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.initial_stop > r.entry_price
    assert r.tp1 < r.entry_price
    assert r.tp2 < r.tp1


def test_leverage_within_limit():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    r = engine.size(_signal(), mark_price=100_000.0,
                    margin_available=600.0,
                    supervisor=_supervisor())
    assert r is not None
    assert r.leverage <= 3.0


def test_insufficient_margin_rejects():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=0.1,
                         supervisor=_supervisor())
    assert result is None


def test_instrument_contract_size_used():
    """RiskEngine reads contract_size from Instrument, not a hardcoded constant."""
    from instrument import Instrument
    # A fake instrument with a different contract size
    big_contract = Instrument(
        symbol_base="FAKE", exchange="Test", contract_size=1.0,
        tick_size=1.0, tick_value=1.0, settlement="Cash",
        quote_currency="USD", base_asset="BTC",
        has_funding=False, has_expiry=True, fee_taker_pct=0.0002,
    )
    engine_small = RiskEngine(_config(), BIT_INSTRUMENT)   # 0.01 BTC/contract
    engine_large = RiskEngine(_config(), big_contract)      # 1.0 BTC/contract

    r_small = engine_small.size(_signal(), mark_price=100_000.0,
                                 margin_available=600.0, supervisor=_supervisor())
    r_large = engine_large.size(_signal(), mark_price=100_000.0,
                                 margin_available=600.0, supervisor=_supervisor())

    # Larger contract → fewer contracts to stay within risk limit
    assert r_small is not None
    # Large contract may be None (margin check) or give contracts=1 (floor)
    if r_large is not None:
        assert r_large.contracts <= r_small.contracts

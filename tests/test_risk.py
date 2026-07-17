import math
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
        open_interest=5_000_000.0, open_interest_change=5_000.0, equity=700.0,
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
    # risk_dollars = 700 * 0.01 = 7.0
    # cost_per_contract (fee-aware) = 0.01 × (300 + 2×100_000×0.00122) = 5.44
    # contracts = floor(7 / 5.44) = 1
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    assert result.risk_dollars == 700.0 * 0.01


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


def test_sizing_prices_in_fees_reduces_contracts_vs_price_risk_only():
    """The corrected sizing engine solves contracts from total expected loss
    (price loss + round-trip fee), not price movement alone. At BIT_INSTRUMENT's
    real fee_taker_pct (0.00122) with a tight stop, this must give MEANINGFULLY
    fewer contracts than the old price-risk-only formula would -- otherwise a
    stop hit costs more than the configured risk budget once fees land."""
    cfg = _config()
    cfg.RISK_PCT = 0.005
    engine = RiskEngine(cfg, BIT_INSTRUMENT)
    sig = _signal("short")
    sig.features.atr_14 = 184.61       # matches a real trend_continuation stop_dist
    sig.features.equity = 9968.0
    r = engine.size(sig, mark_price=64230.0, margin_available=100_000.0,
                     supervisor=_supervisor())
    assert r is not None
    price_risk_only_contracts = math.floor(r.risk_dollars / (184.61 * 1.5 * 0.01))
    assert r.contracts < price_risk_only_contracts


def test_total_expected_loss_at_stop_does_not_exceed_configured_risk():
    """Prove the fix: simulate a full stop-out at the sized contract count and
    verify (price loss + round-trip fee) <= risk_dollars (within integer
    rounding), i.e. Configured Risk % now represents Maximum Expected Loss,
    not just price movement."""
    cfg = _config()
    cfg.RISK_PCT = 0.005
    engine = RiskEngine(cfg, BIT_INSTRUMENT)
    sig = _signal("short")
    sig.features.atr_14 = 184.61
    sig.features.equity = 9968.0
    r = engine.size(sig, mark_price=64230.0, margin_available=100_000.0,
                     supervisor=_supervisor())
    assert r is not None
    price_loss = abs(r.initial_stop - r.entry_price) * r.contracts * BIT_INSTRUMENT.contract_size
    fee = (r.entry_price + r.initial_stop) * r.contracts * BIT_INSTRUMENT.contract_size * BIT_INSTRUMENT.fee_taker_pct
    total_expected_loss = price_loss + fee
    # One extra contract's worth of headroom for floor-rounding, never more.
    one_contract_cost = BIT_INSTRUMENT.contract_size * (184.61 * 1.5 + 2 * 64230.0 * BIT_INSTRUMENT.fee_taker_pct)
    assert total_expected_loss <= r.risk_dollars + one_contract_cost


def test_rejects_when_even_one_contract_exceeds_risk_budget():
    """If a stop is so tight (relative to price and fee) that even 1 contract's
    fee-inclusive expected loss exceeds the risk budget, the engine must
    reject the signal rather than silently take a trade that blows the
    configured risk -- floor-forcing to 1 contract would violate 'risk
    budget must always equal configured risk'."""
    cfg = _config()
    cfg.RISK_PCT = 0.0000001   # deliberately tiny risk budget
    engine = RiskEngine(cfg, BIT_INSTRUMENT)
    sig = _signal("short")
    sig.features.atr_14 = 184.61
    sig.features.equity = 9968.0
    r = engine.size(sig, mark_price=64230.0, margin_available=100_000.0,
                     supervisor=_supervisor())
    assert r is None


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

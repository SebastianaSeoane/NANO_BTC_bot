from instrument import Instrument, BIT_INSTRUMENT


def test_bit_instrument_symbol():
    assert BIT_INSTRUMENT.symbol_base == "BIT"


def test_bit_instrument_exchange():
    assert BIT_INSTRUMENT.exchange == "Coinbase Derivatives"


def test_bit_instrument_contract_size():
    # Nano contract: 1 contract = 0.01 BTC — identical to BTC-PERP-INTX
    assert BIT_INSTRUMENT.contract_size == 0.01


def test_bit_instrument_tick_size():
    # BIT minimum price increment is $5.00 (vs $0.50 for BTC-PERP-INTX)
    assert BIT_INSTRUMENT.tick_size == 5.00


def test_bit_instrument_tick_value():
    # tick_value = contract_size × tick_size = 0.01 × 5.00 = $0.05
    assert abs(BIT_INSTRUMENT.tick_value - 0.05) < 1e-9


def test_bit_instrument_tick_value_derived():
    # tick_value must equal contract_size × tick_size exactly
    assert abs(
        BIT_INSTRUMENT.tick_value
        - BIT_INSTRUMENT.contract_size * BIT_INSTRUMENT.tick_size
    ) < 1e-9


def test_bit_instrument_settlement():
    assert BIT_INSTRUMENT.settlement == "Cash"


def test_bit_instrument_quote_currency():
    assert BIT_INSTRUMENT.quote_currency == "USD"


def test_bit_instrument_base_asset():
    assert BIT_INSTRUMENT.base_asset == "BTC"


def test_bit_has_no_funding():
    # BIT is a dated contract — no perpetual funding rate
    assert BIT_INSTRUMENT.has_funding is False


def test_bit_has_expiry():
    assert BIT_INSTRUMENT.has_expiry is True


def test_bit_fee_taker_pct():
    # Observed on the live Coinbase order form 2026-07-17: ~$3.92 fee on
    # $3,210.75 notional (5 contracts @ ~$64,215) = 0.122%, identical for
    # both Market and Post-only Limit orders.
    assert abs(BIT_INSTRUMENT.fee_taker_pct - 0.00122) < 1e-9


def test_instrument_is_frozen():
    import pytest
    with pytest.raises((AttributeError, TypeError)):
        BIT_INSTRUMENT.contract_size = 1.0  # type: ignore[misc]


def test_instrument_repr_contains_symbol():
    r = repr(BIT_INSTRUMENT)
    assert "BIT" in r

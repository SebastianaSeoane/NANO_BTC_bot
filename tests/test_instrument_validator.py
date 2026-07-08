from __future__ import annotations
from unittest.mock import patch, AsyncMock, MagicMock
from datetime import datetime, timezone
from instrument import BIT_INSTRUMENT


def _make_gateway(products=None):
    gw = MagicMock()
    gw.connected = True
    if products is None:
        products = [{
            "product_id": "BIT-25JUL25",
            "product_type": "FUTURE",
            "status": "online",
            "trading_disabled": False,
            "cancel_only": False,
            "is_disabled": False,
            "future_product_details": {
                "contract_size": "0.01",
                "contract_expiry": "2025-07-25T16:00:00Z",
            },
        }]
    gw.get_bit_contracts = AsyncMock(return_value=products)
    return gw


def test_validation_passes_with_valid_contract():
    import asyncio
    from instrument_validator import InstrumentValidator, ValidationResult
    gw = _make_gateway()
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    frozen_now = datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    with patch('instrument_validator.datetime') as mock_dt:
        mock_dt.now.return_value = frozen_now
        mock_dt.fromisoformat = datetime.fromisoformat  # keep parsing working
        result: ValidationResult = asyncio.run(v.validate())
    assert result.passed is True
    assert "PASS" in result.report
    assert "BIT-" in result.report


def test_validation_fails_when_contract_expired():
    import asyncio
    from instrument_validator import InstrumentValidator
    products = [{
        "product_id": "BIT-25JAN25",
        "product_type": "FUTURE",
        "status": "online",
        "trading_disabled": False,
        "cancel_only": False,
        "is_disabled": False,
        "future_product_details": {
            "contract_size": "0.01",
            "contract_expiry": "2025-01-31T16:00:00Z",
        },
    }]
    gw = _make_gateway(products=products)
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    result = asyncio.run(v.validate())
    assert result.passed is False


def test_validation_fails_when_no_contracts_available():
    import asyncio
    from instrument_validator import InstrumentValidator
    gw = _make_gateway(products=[])
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    result = asyncio.run(v.validate())
    assert result.passed is False
    assert "FAIL" in result.report


def test_validation_fails_when_gateway_not_connected():
    import asyncio
    from instrument_validator import InstrumentValidator
    gw = _make_gateway()
    gw.connected = False
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    result = asyncio.run(v.validate())
    assert result.passed is False
    assert "connectivity" in result.report.lower()


def test_validation_report_contains_key_fields():
    import asyncio
    from instrument_validator import InstrumentValidator
    gw = _make_gateway()
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    frozen_now = datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    with patch('instrument_validator.datetime') as mock_dt:
        mock_dt.now.return_value = frozen_now
        mock_dt.fromisoformat = datetime.fromisoformat
        result = asyncio.run(v.validate())
    assert "Contract Size" in result.report
    assert "Tick Size" in result.report
    assert "Tick Value" in result.report
    assert "Expiration" in result.report


def test_validation_fails_when_trading_disabled():
    import asyncio
    from instrument_validator import InstrumentValidator
    products = [{
        "product_id": "BIT-25JUL25",
        "product_type": "FUTURE",
        "status": "online",
        "trading_disabled": True,
        "cancel_only": False,
        "is_disabled": False,
        "future_product_details": {
            "contract_size": "0.01",
            "contract_expiry": "2025-07-25T16:00:00Z",
        },
    }]
    gw = _make_gateway(products=products)
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    result = asyncio.run(v.validate())
    assert result.passed is False
    assert "trading" in result.report.lower() or "disabled" in result.report.lower()


def test_validation_fails_on_api_error():
    import asyncio
    from instrument_validator import InstrumentValidator
    gw = _make_gateway()
    gw.get_bit_contracts = AsyncMock(side_effect=RuntimeError("timeout"))
    v = InstrumentValidator(BIT_INSTRUMENT, gw)
    result = asyncio.run(v.validate())
    assert result.passed is False

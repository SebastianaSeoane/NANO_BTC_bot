import time, json, pytest
from unittest.mock import MagicMock, patch


def _make_config(key_name: str = "organizations/o/apiKeys/k") -> MagicMock:
    cfg = MagicMock()
    cfg.CDP_KEY_NAME = key_name
    # Minimal valid EC key (P-256) — generated offline for tests only
    # Minimal valid P-256 EC key generated offline for tests only.
    # The key supplied in the task brief was truncated (ASN.1 "short data" on
    # cryptography>=49); this is a freshly-generated equivalent.
    cfg.CDP_PRIVATE_KEY = (
        "-----BEGIN EC PRIVATE KEY-----\n"
        "MHcCAQEEIH5PwyTCbSQb8yCXURgJamXoNxwoRDTpAZBiCOwC32WPoAoGCCqGSM49\n"
        "AwEHoUQDQgAENbsMkx7JbBvwA3xOB3+WFod2pnTr42ckJJ54kV1aP7Do44GtJEqo\n"
        "nJ/rJJTfYp4vy0mhzXhhVDt/un2KGiikWQ==\n"
        "-----END EC PRIVATE KEY-----"
    )
    cfg.SYMBOL = "BTC-PERP-INTX"
    return cfg


def test_build_jwt_returns_string():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    token = gw._build_jwt()
    assert isinstance(token, str)
    assert len(token) > 50


def test_build_jwt_contains_key_name():
    import asyncio, jwt as pyjwt
    from gateway import CoinbaseGateway
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    cfg = _make_config()
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    token = gw._build_jwt()
    pubkey = load_pem_private_key(cfg.CDP_PRIVATE_KEY.encode(), password=None).public_key()
    payload = pyjwt.decode(token, pubkey, algorithms=["ES256"])
    assert payload["sub"] == "organizations/o/apiKeys/k"
    assert payload["iss"] == "cdp"
    assert payload["exp"] > int(time.time())


def test_subscribe_message_format():
    import asyncio
    from gateway import CoinbaseGateway
    cfg = _make_config()
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    msg = gw._build_subscribe_msg("level2")
    assert msg["type"] == "subscribe"
    assert msg["channel"] == "level2"
    assert msg["product_ids"] == ["BTC-PERP-INTX"]
    assert "jwt" in msg
    assert isinstance(msg["jwt"], str)
    assert len(msg["jwt"]) > 50


def test_subscribe_candles_includes_granularity():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    msg = gw._build_subscribe_msg("candles")
    assert msg.get("granularity") == "ONE_MINUTE"


def test_heartbeat_updates_ts():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    before = gw.last_heartbeat_ts
    gw._dispatch({"channel": "heartbeats", "events": []})
    assert gw.last_heartbeat_ts > before


def test_non_heartbeat_goes_to_raw_queue():
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    gw._dispatch({"channel": "ticker", "events": [{"tickers": []}]})
    assert not gw.raw_queue.empty()


def test_gateway_has_active_product_id():
    """active_product_id defaults to config.SYMBOL and can be overridden."""
    import asyncio
    from gateway import CoinbaseGateway
    cfg = _make_config()
    cfg.SYMBOL = "BIT-25JUL25"
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    assert gw.active_product_id == "BIT-25JUL25"
    # Can be overridden by ContractManager on rollover
    gw.active_product_id = "BIT-29AUG25"
    assert gw.active_product_id == "BIT-29AUG25"


def test_subscribe_uses_active_product_id():
    """_build_subscribe_msg uses active_product_id, not config.SYMBOL."""
    import asyncio
    from gateway import CoinbaseGateway
    cfg = _make_config()
    cfg.SYMBOL = "BIT-25JUL25"
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    gw.active_product_id = "BIT-29AUG25"  # override
    msg = gw._build_subscribe_msg("ticker")
    assert msg["product_ids"] == ["BIT-29AUG25"]


@pytest.mark.asyncio
async def test_get_bit_contracts_returns_filtered_list():
    """get_bit_contracts() returns only BIT products from the futures endpoint."""
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    fake_products = [
        {"product_id": "BIT-25JUL25", "product_type": "FUTURE"},
        {"product_id": "BIT-29AUG25", "product_type": "FUTURE"},
        {"product_id": "ETH-25JUL25", "product_type": "FUTURE"},
    ]
    gw._get = AsyncMock(return_value={"products": fake_products})
    result = await gw.get_bit_contracts()
    assert len(result) == 2
    assert all(p["product_id"].startswith("BIT") for p in result)
    gw._get.assert_called_once_with("/products?product_type=FUTURE")


@pytest.mark.asyncio
async def test_get_bit_contracts_returns_empty_on_error():
    """get_bit_contracts() returns [] when the REST call fails."""
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    gw._get = AsyncMock(side_effect=Exception("network error"))
    result = await gw.get_bit_contracts()
    assert result == []


@pytest.mark.asyncio
async def test_get_futures_position_returns_position():
    """get_futures_position() returns the position dict from the endpoint."""
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    fake_position = {"symbol": "BIT-25JUL25", "qty": "1", "side": "LONG"}
    gw._get = AsyncMock(return_value={"position": fake_position})
    result = await gw.get_futures_position("BIT-25JUL25")
    assert result == fake_position
    gw._get.assert_called_once_with("/futures/positions/BIT-25JUL25")


@pytest.mark.asyncio
async def test_get_futures_position_returns_none_on_error():
    """get_futures_position() returns None when the REST call fails."""
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    gw._get = AsyncMock(side_effect=Exception("timeout"))
    result = await gw.get_futures_position("BIT-25JUL25")
    assert result is None


@pytest.mark.asyncio
async def test_get_historical_candles_returns_list():
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    fake_candles = [
        {"start": "1720476000", "open": "62000", "high": "62100",
         "low": "61900", "close": "62050", "volume": "1.23"}
    ]
    with patch.object(gw, "_get", new=AsyncMock(return_value={"candles": fake_candles})):
        result = await gw.get_historical_candles("BIT-31JUL26-CDE", limit=1)
    assert result == fake_candles


@pytest.mark.asyncio
async def test_get_historical_candles_returns_empty_on_error():
    import asyncio
    from unittest.mock import AsyncMock
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    with patch.object(gw, "_get", new=AsyncMock(side_effect=Exception("network error"))):
        result = await gw.get_historical_candles("BIT-31JUL26-CDE")
    assert result == []


# ── force_reconnect (regression: in-place resubscribe caused a resync storm) ──

@pytest.mark.asyncio
async def test_force_reconnect_closes_existing_websocket():
    import asyncio
    from gateway import CoinbaseGateway
    from unittest.mock import AsyncMock
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    ws = MagicMock()
    ws.close = AsyncMock()
    gw._ws = ws
    await gw.force_reconnect()
    ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_reconnect_is_noop_without_a_connection():
    """Must not raise when called before any connection was ever established."""
    import asyncio
    from gateway import CoinbaseGateway
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    gw._ws = None
    await gw.force_reconnect()   # must not raise


@pytest.mark.asyncio
async def test_force_reconnect_swallows_close_errors():
    """A close() that raises (already-closed socket, etc.) must not propagate."""
    import asyncio
    from gateway import CoinbaseGateway
    from unittest.mock import AsyncMock
    gw = CoinbaseGateway(_make_config(), asyncio.Queue())
    ws = MagicMock()
    ws.close = AsyncMock(side_effect=RuntimeError("already closed"))
    gw._ws = ws
    await gw.force_reconnect()   # must not raise

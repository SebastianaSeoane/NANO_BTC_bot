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

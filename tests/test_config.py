import os
import pytest
from unittest.mock import patch


def test_config_loads_cdp_keys():
    env = {
        "CDP_KEY_NAME": "organizations/abc/apiKeys/xyz",
        "CDP_PRIVATE_KEY": "-----BEGIN EC PRIVATE KEY-----\\nfake\\n-----END EC PRIVATE KEY-----",
        "SYMBOL": "BTC-PERP-INTX",
        "PAPER_BALANCE": "10000.0",
        "MAX_LEVERAGE": "3.0",
        "LIQ_SAFETY_RATIO": "0.30",
        "MAX_FUNDING_LONG": "0.0001",
        "MAX_FUNDING_SHORT": "0.0001",
        "MAX_SPREAD_BPS": "10",
        "MIN_BOOK_DEPTH_USD": "5000",
        "MIN_VOLUME_PERCENTILE": "20",
        "MAX_BOOK_IMBALANCE": "0.80",
        "MIN_TRADE_INTERVAL_S": "300",
        "MAX_QUEUE_SECS": "30",
        "URGENCY_CROSS_THRESHOLD": "1.8",
        "MAX_SLIPPAGE_PCT": "0.001",
        "DAILY_DRAWDOWN_LIMIT": "0.02",
        "MARGIN_USAGE_LIMIT": "0.90",
        "MAX_CONSECUTIVE_LOSSES": "3",
        "HEARTBEAT_TIMEOUT_S": "15",
        "LATENCY_HALT_MS": "2000",
        "LOG_DIR": "logs",
        "LOG_RETAIN_DAYS": "30",
    }
    with patch.dict(os.environ, env, clear=True):
        import importlib, config as cfg_mod
        importlib.reload(cfg_mod)
        cfg = cfg_mod.load_config()
    assert cfg.CDP_KEY_NAME == "organizations/abc/apiKeys/xyz"
    assert cfg.PAPER_BALANCE == 10000.0
    assert cfg.SYMBOL == "BTC-PERP-INTX"
    assert cfg.MAX_LEVERAGE == 3.0


def test_config_missing_key_raises():
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, {}, clear=True), _patch("dotenv.load_dotenv"):
        import importlib
        import config as cfg_mod
        importlib.reload(cfg_mod)
        with pytest.raises(KeyError):
            cfg_mod.load_config()


def test_paper_order_defaults():
    from models import PaperOrder
    o = PaperOrder(id="1", direction="long", price=50000.0,
                   contracts=1, order_type="limit", reduce_only=False,
                   post_only=True, status="open", placed_at=1.0)
    assert o.fill_price is None
    assert o.is_maker is True


def test_feature_snapshot_has_vwap_and_poc():
    from models import FeatureSnapshot
    fields = {f.name for f in FeatureSnapshot.__dataclass_fields__.values()}
    assert "vwap" in fields
    assert "poc_price" in fields


_BASE_ENV = {
    "CDP_KEY_NAME": "organizations/abc/apiKeys/xyz",
    "CDP_PRIVATE_KEY": "-----BEGIN EC PRIVATE KEY-----\\nfake\\n-----END EC PRIVATE KEY-----",
}


def test_v2_flags_default_off_when_unset():
    """TrendContinuation V2 feature flags must default to disabled -- the
    'all flags off reproduces V1' invariant depends on this."""
    with patch.dict(os.environ, _BASE_ENV, clear=True):
        import importlib, config as cfg_mod
        importlib.reload(cfg_mod)
        cfg = cfg_mod.load_config()
    assert cfg.TC_V2_OFI_PERSISTENCE_ENABLED is False
    assert cfg.TC_V2_COMPRESSION_TRANSITION_ENABLED is False
    assert cfg.TC_V2_FEE_GATE_ENABLED is False


def test_v2_flags_independently_settable():
    env = dict(_BASE_ENV, TC_V2_FEE_GATE_ENABLED="true")
    with patch.dict(os.environ, env, clear=True):
        import importlib, config as cfg_mod
        importlib.reload(cfg_mod)
        cfg = cfg_mod.load_config()
    assert cfg.TC_V2_FEE_GATE_ENABLED is True
    assert cfg.TC_V2_OFI_PERSISTENCE_ENABLED is False
    assert cfg.TC_V2_COMPRESSION_TRANSITION_ENABLED is False

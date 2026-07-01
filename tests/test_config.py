import os
import pytest
from unittest.mock import patch


def test_config_loads_cdp_keys():
    env = {
        "CDP_KEY_NAME": "organizations/abc/apiKeys/xyz",
        "CDP_PRIVATE_KEY": "-----BEGIN EC PRIVATE KEY-----\\nfake\\n-----END EC PRIVATE KEY-----",
    }
    with patch.dict(os.environ, env, clear=False):
        from config import load_config
        cfg = load_config()
    assert cfg.CDP_KEY_NAME == "organizations/abc/apiKeys/xyz"
    assert cfg.PAPER_BALANCE == 10000.0
    assert cfg.SYMBOL == "BTC-PERP-INTX"
    assert cfg.MAX_LEVERAGE == 3.0


def test_config_missing_key_raises():
    with patch.dict(os.environ, {}, clear=True):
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
    import inspect
    fields = {f.name for f in FeatureSnapshot.__dataclass_fields__.values()}
    assert "vwap" in fields
    assert "poc_price" in fields

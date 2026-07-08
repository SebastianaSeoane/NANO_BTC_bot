import json
import os
import time
import pytest
from checkpoint import CheckpointManager, CHECKPOINT_VERSION, MAX_AGE_S


def _make_fakes():
    class FakeMDE:
        def get_state(self):
            return {
                "candles_3m": [{"ts": 1720476000, "open": 62100.0, "high": 62200.0,
                                 "low": 62050.0, "close": 62150.0, "volume": 1.23}],
                "min1_buffer": {},
            }
    class FakeFE:
        def get_state(self):
            return {
                "atr_value": 182.4,
                "bandwidth_history": [0.021, 0.019],
                "volume_history": [1.2, 0.8],
                "atr_history": [180.1, 181.3],
                "last_candle_ts": 1720476000,
            }
    return FakeMDE(), FakeFE()


def _write(tmp_path, contract="BIT-31JUL26-CDE", sv="1.0", ch="sha256:abc123"):
    path = str(tmp_path / "checkpoint.json")
    mgr = CheckpointManager(path)
    mde, fe = _make_fakes()
    mgr.write(mde, fe, contract, sv, ch)
    return path, mgr


def test_write_read_roundtrip(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    assert data is not None
    assert data["active_contract"] == "BIT-31JUL26-CDE"
    assert data["version"] == CHECKPOINT_VERSION
    assert data["market_data"]["candles_3m"][0]["close"] == 62150.0
    assert data["feature_state"]["atr_value"] == 182.4
    assert "checksum" in data


def test_validate_ok(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert ok, reason


def test_validate_stale(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    data["written_at"] -= (MAX_AGE_S + 1)
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "stale" in reason


def test_validate_contract_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-30AUG26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "contract mismatch" in reason


def test_validate_strategy_version_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "2.0", "sha256:abc123")
    assert not ok
    assert "strategy_version mismatch" in reason


def test_validate_config_hash_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:different")
    assert not ok
    assert "config_hash mismatch" in reason


def test_validate_checksum_failure(tmp_path):
    path, mgr = _write(tmp_path)
    # Read raw file, tamper with a field, write back
    with open(path) as f:
        raw = json.load(f)
    raw["written_at"] = raw["written_at"] - 1  # tamper without changing checksum
    with open(path, "w") as f:
        json.dump(raw, f)
    data = mgr.read()
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "integrity failure" in reason


def test_validate_missing_key(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    del data["feature_state"]
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "missing key" in reason


def test_read_corrupt_json(tmp_path):
    path = str(tmp_path / "checkpoint.json")
    with open(path, "w") as f:
        f.write("NOT VALID JSON {{{")
    mgr = CheckpointManager(path)
    result = mgr.read()
    assert result is None
    assert not os.path.exists(path)  # auto-deleted on corrupt


def test_read_missing_file(tmp_path):
    path = str(tmp_path / "nonexistent.json")
    assert CheckpointManager(path).read() is None


def test_delete(tmp_path):
    path, mgr = _write(tmp_path)
    assert os.path.exists(path)
    mgr.delete()
    assert not os.path.exists(path)


def test_version_mismatch(tmp_path):
    path, mgr = _write(tmp_path)
    data = mgr.read()
    data["version"] = 99
    ok, reason = mgr.validate(data, "BIT-31JUL26-CDE", "1.0", "sha256:abc123")
    assert not ok
    assert "version mismatch" in reason

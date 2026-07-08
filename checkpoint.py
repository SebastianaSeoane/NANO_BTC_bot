from __future__ import annotations
import hashlib
import json
import logging
import os
import time

logger = logging.getLogger(__name__)

CHECKPOINT_VERSION = 1
MAX_AGE_S = 300.0


class CheckpointManager:
    def __init__(self, path: str) -> None:
        self._path = path

    def write(
        self,
        market_data_engine,
        feature_engine,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
    ) -> None:
        payload: dict = {
            "version": CHECKPOINT_VERSION,
            "strategy_version": strategy_version,
            "config_hash": config_hash,
            "written_at": time.time(),
            "active_contract": active_contract,
            "market_data": market_data_engine.get_state(),
            "feature_state": feature_engine.get_state(),
        }
        checksum_input = json.dumps(payload, sort_keys=True)
        payload["checksum"] = "sha256:" + hashlib.sha256(checksum_input.encode()).hexdigest()
        try:
            tmp = self._path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, self._path)
        except Exception as exc:
            logger.warning("Checkpoint write failed: %s", exc)

    def read(self) -> dict | None:
        try:
            with open(self._path) as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("checkpoint corrupt: %s", exc)
            self.delete()
            return None

    def validate(
        self,
        data: dict,
        active_contract: str,
        strategy_version: str,
        config_hash: str,
    ) -> tuple[bool, str]:
        required = {
            "version", "strategy_version", "config_hash", "written_at",
            "active_contract", "market_data", "feature_state", "checksum",
        }
        for key in required:
            if key not in data:
                return False, f"checkpoint missing key: {key}"

        if data["version"] != CHECKPOINT_VERSION:
            return False, (
                f"checkpoint version mismatch: expected={CHECKPOINT_VERSION} got={data['version']}"
            )

        age = time.time() - data["written_at"]
        if age > MAX_AGE_S:
            return False, f"checkpoint stale: age={age:.0f}s > {MAX_AGE_S:.0f}s"

        if data["active_contract"] != active_contract:
            return False, (
                f"checkpoint contract mismatch: saved={data['active_contract']} current={active_contract}"
            )

        if data["strategy_version"] != strategy_version:
            return False, (
                f"checkpoint strategy_version mismatch: saved={data['strategy_version']} "
                f"current={strategy_version}"
            )

        if data["config_hash"] != config_hash:
            return False, "checkpoint config_hash mismatch"

        stored = data.get("checksum", "")
        payload_copy = {k: v for k, v in data.items() if k != "checksum"}
        computed = "sha256:" + hashlib.sha256(
            json.dumps(payload_copy, sort_keys=True).encode()
        ).hexdigest()
        if stored != computed:
            return False, "checkpoint integrity failure"

        return True, "ok"

    def delete(self) -> None:
        try:
            os.remove(self._path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.debug("Checkpoint delete failed: %s", exc)

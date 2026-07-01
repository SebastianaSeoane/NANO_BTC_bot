from __future__ import annotations
import asyncio
import json
import logging
import time
from uuid import uuid4

import base64
import httpx
import jwt
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from websockets.exceptions import ConnectionClosed

from config import Config, REST_URL, WS_URL

logger = logging.getLogger(__name__)


class CoinbaseGateway:
    def __init__(self, config: Config, metrics_queue: asyncio.Queue[dict]) -> None:
        self.raw_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.last_heartbeat_ts: float = time.monotonic()
        self.last_roundtrip_ms: float = 0.0
        self.connected: bool = False

        self._config = config
        self._metrics_queue = metrics_queue
        self._channels: list[str] = []
        self._ws = None
        self._backoff = [1, 2, 4, 8, 16, 30, 60]

    def _build_jwt(self) -> str:
        raw = self._config.CDP_PRIVATE_KEY.strip()
        if raw.startswith("-----"):
            private_key = load_pem_private_key(raw.encode(), password=None)
            algorithm = "ES256"
        else:
            # CDP Ed25519 key — base64-encoded, first 32 bytes are the seed
            key_seed = base64.b64decode(raw)[:32]
            private_key = Ed25519PrivateKey.from_private_bytes(key_seed)
            algorithm = "EdDSA"
        now = int(time.time())
        payload = {
            "sub": self._config.CDP_KEY_NAME,
            "iss": "cdp",
            "nbf": now,
            "exp": now + 120,
        }
        return jwt.encode(
            payload,
            private_key,
            algorithm=algorithm,
            headers={"kid": self._config.CDP_KEY_NAME, "nonce": str(uuid4())},
        )

    def _build_subscribe_msg(self, channel: str) -> dict:
        msg: dict = {
            "type": "subscribe",
            "product_ids": [self._config.SYMBOL],
            "channel": channel,
            "jwt": self._build_jwt(),
        }
        if channel == "candles":
            msg["granularity"] = "ONE_MINUTE"
        return msg

    async def subscribe(self, channels: list[str]) -> None:
        self._channels = list(channels)
        if self.connected and self._ws is not None:
            for ch in channels:
                await self._ws.send(json.dumps(self._build_subscribe_msg(ch)))

    async def get_product(self) -> dict:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{REST_URL}/products/{self._config.SYMBOL}",
                headers={"Authorization": f"Bearer {self._build_jwt()}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            return resp.json()

    def _dispatch(self, msg: dict) -> None:
        if msg.get("channel") == "heartbeats":
            self.last_heartbeat_ts = time.monotonic()
        else:
            self.raw_queue.put_nowait(msg)

    async def _connect(self) -> None:
        self._ws = await websockets.connect(
            WS_URL, ping_interval=None, max_size=2 ** 20,
        )
        self.connected = True
        self.last_heartbeat_ts = time.monotonic()
        for ch in self._channels:
            await self._ws.send(json.dumps(self._build_subscribe_msg(ch)))

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                await self._connect()
                attempt = 0
                async for raw in self._ws:
                    self._dispatch(json.loads(raw))
            except Exception as exc:
                self.connected = False
                delay = self._backoff[min(attempt, len(self._backoff) - 1)]
                logger.warning("Disconnected (%s). Reconnect in %ds", exc, delay)
                await self._metrics_queue.put({
                    "event": "disconnect", "ts": time.time(),
                    "attempt": attempt, "reason": str(exc),
                })
                await asyncio.sleep(delay)
                attempt += 1


# Backward-compat alias for tests
ExchangeGateway = CoinbaseGateway

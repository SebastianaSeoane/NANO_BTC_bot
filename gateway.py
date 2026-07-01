from __future__ import annotations
import asyncio
import json
import logging
import time
from itertools import count

import websockets
from websockets.exceptions import ConnectionClosed

from config import Config

logger = logging.getLogger(__name__)


class GatewayError(Exception):
    pass


class ExchangeGateway:
    def __init__(self, config: Config, metrics_queue: asyncio.Queue) -> None:
        self.raw_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.last_heartbeat_ts: float = time.monotonic()
        self.last_roundtrip_ms: float = 0.0
        self.connected: bool = False

        self._config = config
        self._metrics_queue = metrics_queue
        self._pending: dict[int, asyncio.Future] = {}
        self._id_gen = count(1)
        self._channels: list[str] = []
        self._access_token: str = ""
        self._ws = None
        self._backoff = [1, 2, 4, 8, 16, 30]

    async def connect(self) -> None:
        self._ws = await websockets.connect(
            self._config.WS_URL,
            ping_interval=None,
            max_size=2 ** 20,
        )
        result = await self._send_raw("public/auth", {
            "grant_type": "client_credentials",
            "client_id": self._config.CLIENT_ID,
            "client_secret": self._config.CLIENT_SECRET,
        })
        self._access_token = result["access_token"]
        self.connected = True
        self.last_heartbeat_ts = time.monotonic()
        if self._channels:
            await self._resubscribe()

    async def _send_raw(self, method: str, params: dict) -> dict:
        msg_id = next(self._id_gen)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[msg_id] = fut
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "method": method,
            "params": params,
        })
        t0 = time.monotonic()
        await self._ws.send(payload)
        result = await asyncio.wait_for(fut, timeout=10.0)
        self.last_roundtrip_ms = (time.monotonic() - t0) * 1000
        return result

    async def send(self, method: str, params: dict) -> dict:
        return await self._send_raw(method, params)

    async def subscribe(self, channels: list[str]) -> None:
        self._channels = list(channels)
        await self._resubscribe()

    async def _resubscribe(self) -> None:
        await self._send_raw("public/subscribe", {"channels": self._channels})

    async def _token_refresh_loop(self) -> None:
        await asyncio.sleep(800)
        while True:
            try:
                result = await self._send_raw("public/auth", {
                    "grant_type": "client_credentials",
                    "client_id": self._config.CLIENT_ID,
                    "client_secret": self._config.CLIENT_SECRET,
                })
                self._access_token = result["access_token"]
            except Exception as exc:
                logger.warning("Token refresh failed: %s", exc)
            await asyncio.sleep(800)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self._send_raw("public/test", {})
                self.last_heartbeat_ts = time.monotonic()
            except Exception as exc:
                logger.warning("Heartbeat failed: %s", exc)

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg and msg["id"] in self._pending:
            fut = self._pending.pop(msg["id"])
            if not fut.done():
                if "error" in msg:
                    fut.set_exception(GatewayError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result", {}))
        elif msg.get("method") == "subscription":
            params = msg.get("params", {})
            self.raw_queue.put_nowait(params)
        elif msg.get("method") in ("heartbeat", "test_request"):
            self.last_heartbeat_ts = time.monotonic()

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                await self.connect()
                attempt = 0
                asyncio.create_task(self._heartbeat_loop())
                asyncio.create_task(self._token_refresh_loop())
                async for raw in self._ws:
                    msg = json.loads(raw)
                    self._dispatch(msg)
            except (ConnectionClosed, OSError, Exception) as exc:
                self.connected = False
                delay = self._backoff[min(attempt, len(self._backoff) - 1)]
                logger.warning("Disconnected (%s). Reconnect in %ds", exc, delay)
                await self._metrics_queue.put({
                    "event": "disconnect",
                    "ts": time.time(),
                    "attempt": attempt,
                    "reason": str(exc),
                })
                await asyncio.sleep(delay)
                attempt += 1

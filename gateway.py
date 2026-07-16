from __future__ import annotations
import asyncio
import contextlib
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
        self.active_product_id: str = config.SYMBOL  # ContractManager sets this on rollover

        self._config = config
        self._metrics_queue = metrics_queue
        self._channels: list[str] = []
        self._ws = None
        self._backoff = [1, 2, 4, 8, 16, 30, 60]

    def _load_private_key(self):
        raw = self._config.CDP_PRIVATE_KEY.strip()
        if raw.startswith("-----"):
            return load_pem_private_key(raw.encode(), password=None), "ES256"
        key_seed = base64.b64decode(raw)[:32]
        return Ed25519PrivateKey.from_private_bytes(key_seed), "EdDSA"

    def _build_jwt(self, uri: str | None = None) -> str:
        private_key, algorithm = self._load_private_key()
        now = int(time.time())
        payload: dict = {
            "sub": self._config.CDP_KEY_NAME,
            "iss": "cdp",
            "nbf": now,
            "exp": now + 120,
        }
        if uri is not None:
            payload["uri"] = uri
        return jwt.encode(
            payload,
            private_key,
            algorithm=algorithm,
            headers={"kid": self._config.CDP_KEY_NAME, "nonce": str(uuid4())},
        )

    def _build_subscribe_msg(self, channel: str) -> dict:
        msg: dict = {
            "type": "subscribe",
            "product_ids": [self.active_product_id],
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

    async def force_reconnect(self) -> None:
        """Tear down the current connection so run()'s reconnect loop rebuilds it.

        Sending a fresh "subscribe" for a channel we're ALREADY subscribed to on a
        live connection does not reliably resync it: the original stream keeps
        delivering updates while a second one starts, and their sequence numbers
        never reconcile — this caused a non-stop resubscribe storm in production
        (every mismatch triggered another resubscribe, which caused another
        mismatch). A full reconnect is the only mechanism that guarantees exactly
        one clean subscription per channel.
        """
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()

    async def _get(self, path: str) -> dict:
        uri = f"GET api.coinbase.com/api/v3/brokerage{path.split('?')[0]}"
        t0 = time.monotonic()
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{REST_URL}{path}",
                headers={"Authorization": f"Bearer {self._build_jwt(uri=uri)}"},
                timeout=10.0,
            )
            self.last_roundtrip_ms = (time.monotonic() - t0) * 1000
            resp.raise_for_status()
            return resp.json()

    async def get_product(self) -> dict:
        return await self._get(f"/products/{self._config.SYMBOL}")

    async def get_intx_portfolio_uuid(self) -> str | None:
        """Return the INTX portfolio UUID, or None if not found."""
        try:
            data = await self._get("/portfolios")
            for p in data.get("portfolios", []):
                if p.get("type") == "INTX":
                    return p["uuid"]
        except Exception as exc:
            logger.warning("get_intx_portfolio_uuid failed: %s", exc)
        return None

    async def get_perpetuals_position(self, portfolio_uuid: str, symbol: str) -> dict | None:
        """Fetch live position data from Coinbase. Returns None on any error."""
        try:
            data = await self._get(f"/intx/positions/{portfolio_uuid}/{symbol}")
            return data.get("position")
        except Exception as exc:
            logger.debug("get_perpetuals_position failed: %s", exc)
        return None

    async def get_bit_contracts(self) -> list[dict]:
        """Return available BIT futures products from Coinbase.

        Calls the products endpoint filtered to FUTURE type and returns only
        products whose symbol starts with "BIT". Used by ContractManager to
        discover the front-month contract for rollover.
        Returns an empty list on any error.
        """
        try:
            data = await self._get("/products?product_type=FUTURE")
            products = data.get("products", [])
            return [p for p in products if p.get("product_id", "").startswith("BIT")]
        except Exception as exc:
            logger.debug("get_bit_contracts failed: %s", exc)
        return []

    async def get_futures_position(self, symbol: str) -> dict | None:
        """Fetch live futures position from Coinbase Derivatives.

        Uses the Coinbase Advanced Trade futures positions endpoint.
        Returns None on any error (paper trading continues without live position data).
        """
        try:
            data = await self._get(f"/futures/positions/{symbol}")
            return data.get("position")
        except Exception as exc:
            logger.debug("get_futures_position failed: %s", exc)
        return None

    async def get_product_status(self, symbol: str) -> dict | None:
        """Fetch live product status from Coinbase.

        Returns the product dict with keys: product_id, status,
        trading_disabled, cancel_only, is_disabled.
        Returns None on any error.
        """
        try:
            data = await self._get(f"/products/{symbol}")
            return data.get("product") or data  # API may return flat dict
        except Exception as exc:
            logger.debug("get_product_status(%s) failed: %s", symbol, exc)
        return None

    async def get_spot_price(self) -> float | None:
        """Fetch the BTC-USD spot price via the product ticker endpoint.

        Used by BasisMonitor for diagnostics only. Returns None on error.
        """
        try:
            data = await self._get("/products/BTC-USD/ticker")
            trades = data.get("trades", [])
            if trades:
                return float(trades[0]["price"])
        except Exception as exc:
            logger.debug("get_spot_price failed: %s", exc)
        return None

    async def get_historical_candles(self, symbol: str, limit: int = 70) -> list[dict]:
        """Fetch recent 1-minute candles. Returns [] on any error (caller falls back to live warmup)."""
        try:
            now = int(time.time())
            start = now - limit * 60
            data = await self._get(
                f"/products/{symbol}/candles"
                f"?granularity=ONE_MINUTE&start={start}&end={now}&limit={limit}"
            )
            return data.get("candles", [])
        except Exception as exc:
            logger.warning("get_historical_candles(%s) failed: %s", symbol, exc)
            return []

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

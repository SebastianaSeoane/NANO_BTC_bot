from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    CLIENT_ID: str
    CLIENT_SECRET: str
    TESTNET: bool
    SYMBOL: str
    MAX_LEVERAGE: float
    LIQ_SAFETY_RATIO: float
    MAX_FUNDING_LONG: float
    MAX_FUNDING_SHORT: float
    MAX_SPREAD_BPS: float
    MIN_BOOK_DEPTH_USD: float
    MIN_VOLUME_PERCENTILE: float
    MAX_BOOK_IMBALANCE: float
    MIN_TRADE_INTERVAL_S: float
    MAX_QUEUE_SECS: float
    URGENCY_CROSS_THRESHOLD: float
    MAX_SLIPPAGE_PCT: float
    DAILY_DRAWDOWN_LIMIT: float
    MARGIN_USAGE_LIMIT: float
    MAX_CONSECUTIVE_LOSSES: int
    HEARTBEAT_TIMEOUT_S: float
    LATENCY_HALT_MS: float
    LOG_DIR: str
    LOG_RETAIN_DAYS: int

    @property
    def WS_URL(self) -> str:
        if self.TESTNET:
            return "wss://test.deribit.com/ws/api/v2"
        return "wss://www.deribit.com/ws/api/v2"


def load_config() -> Config:
    return Config(
        CLIENT_ID=os.environ["DERIBIT_CLIENT_ID"],
        CLIENT_SECRET=os.environ["DERIBIT_CLIENT_SECRET"],
        TESTNET=os.environ.get("DERIBIT_TESTNET", "true").lower() == "true",
        SYMBOL=os.environ.get("SYMBOL", "BTC_USDC-PERPETUAL"),
        MAX_LEVERAGE=float(os.environ.get("MAX_LEVERAGE", "3.0")),
        LIQ_SAFETY_RATIO=float(os.environ.get("LIQ_SAFETY_RATIO", "0.30")),
        MAX_FUNDING_LONG=float(os.environ.get("MAX_FUNDING_LONG", "0.0001")),
        MAX_FUNDING_SHORT=float(os.environ.get("MAX_FUNDING_SHORT", "0.0001")),
        MAX_SPREAD_BPS=float(os.environ.get("MAX_SPREAD_BPS", "10")),
        MIN_BOOK_DEPTH_USD=float(os.environ.get("MIN_BOOK_DEPTH_USD", "5000")),
        MIN_VOLUME_PERCENTILE=float(os.environ.get("MIN_VOLUME_PERCENTILE", "20")),
        MAX_BOOK_IMBALANCE=float(os.environ.get("MAX_BOOK_IMBALANCE", "0.80")),
        MIN_TRADE_INTERVAL_S=float(os.environ.get("MIN_TRADE_INTERVAL_S", "300")),
        MAX_QUEUE_SECS=float(os.environ.get("MAX_QUEUE_SECS", "30")),
        URGENCY_CROSS_THRESHOLD=float(os.environ.get("URGENCY_CROSS_THRESHOLD", "1.8")),
        MAX_SLIPPAGE_PCT=float(os.environ.get("MAX_SLIPPAGE_PCT", "0.001")),
        DAILY_DRAWDOWN_LIMIT=float(os.environ.get("DAILY_DRAWDOWN_LIMIT", "0.02")),
        MARGIN_USAGE_LIMIT=float(os.environ.get("MARGIN_USAGE_LIMIT", "0.90")),
        MAX_CONSECUTIVE_LOSSES=int(os.environ.get("MAX_CONSECUTIVE_LOSSES", "3")),
        HEARTBEAT_TIMEOUT_S=float(os.environ.get("HEARTBEAT_TIMEOUT_S", "15")),
        LATENCY_HALT_MS=float(os.environ.get("LATENCY_HALT_MS", "2000")),
        LOG_DIR=os.environ.get("LOG_DIR", "logs"),
        LOG_RETAIN_DAYS=int(os.environ.get("LOG_RETAIN_DAYS", "30")),
    )

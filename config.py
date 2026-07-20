from __future__ import annotations
import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

WS_URL = "wss://advanced-trade-ws.coinbase.com"
REST_URL = "https://api.coinbase.com/api/v3/brokerage"


@dataclass(frozen=True)
class Config:
    CDP_KEY_NAME: str
    CDP_PRIVATE_KEY: str
    SYMBOL: str
    PAPER_BALANCE: float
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
    RISK_PCT: float
    DAILY_DRAWDOWN_LIMIT: float
    MARGIN_USAGE_LIMIT: float
    MAX_CONSECUTIVE_LOSSES: int
    HEARTBEAT_TIMEOUT_S: float
    LATENCY_HALT_MS: float
    LOG_DIR: str
    LOG_RETAIN_DAYS: int
    DASHBOARD_HOST: str
    DASHBOARD_PORT: int
    # TrendContinuation V2 research modules (2026-07-20 approved subset --
    # HTF filter, pullback+reclaim, market structure confirmation deferred).
    # All default off; TC_V2_FEE_GATE_ENABLED runs in OBSERVATION MODE ONLY
    # -- see trend_continuation.py's _fee_gate_diagnostics() docstring. No
    # flag here can cause a trade rejection on its own for the fee gate.
    TC_V2_OFI_PERSISTENCE_ENABLED: bool
    TC_V2_COMPRESSION_TRANSITION_ENABLED: bool
    TC_V2_FEE_GATE_ENABLED: bool


def load_config() -> Config:
    return Config(
        CDP_KEY_NAME=os.environ["CDP_KEY_NAME"],
        CDP_PRIVATE_KEY=os.environ["CDP_PRIVATE_KEY"].replace("\\n", "\n"),
        SYMBOL=os.environ.get("SYMBOL", "BIT"),
        PAPER_BALANCE=float(os.environ.get("PAPER_BALANCE", "10000.0")),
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
        RISK_PCT=float(os.environ.get("RISK_PCT", "0.005")),
        DAILY_DRAWDOWN_LIMIT=float(os.environ.get("DAILY_DRAWDOWN_LIMIT", "0.01")),
        MARGIN_USAGE_LIMIT=float(os.environ.get("MARGIN_USAGE_LIMIT", "0.90")),
        MAX_CONSECUTIVE_LOSSES=int(os.environ.get("MAX_CONSECUTIVE_LOSSES", "3")),
        HEARTBEAT_TIMEOUT_S=float(os.environ.get("HEARTBEAT_TIMEOUT_S", "15")),
        LATENCY_HALT_MS=float(os.environ.get("LATENCY_HALT_MS", "2000")),
        LOG_DIR=os.environ.get("LOG_DIR", "logs"),
        LOG_RETAIN_DAYS=int(os.environ.get("LOG_RETAIN_DAYS", "30")),
        # "127.0.0.1" = loopback only (safe default — the dashboard has an
        # unauthenticated close-position endpoint). Set "" to bind all interfaces.
        DASHBOARD_HOST=os.environ.get("DASHBOARD_HOST", "127.0.0.1"),
        DASHBOARD_PORT=int(os.environ.get("DASHBOARD_PORT", "8080")),
        TC_V2_OFI_PERSISTENCE_ENABLED=os.environ.get("TC_V2_OFI_PERSISTENCE_ENABLED", "false").lower() == "true",
        TC_V2_COMPRESSION_TRANSITION_ENABLED=os.environ.get("TC_V2_COMPRESSION_TRANSITION_ENABLED", "false").lower() == "true",
        TC_V2_FEE_GATE_ENABLED=os.environ.get("TC_V2_FEE_GATE_ENABLED", "false").lower() == "true",
    )

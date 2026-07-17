from __future__ import annotations
from dataclasses import dataclass, field
from collections import deque
from typing import Any


@dataclass
class Candle:
    ts: int        # open timestamp ms
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Trade:
    price: float
    size: float
    direction: str   # 'buy' | 'sell'
    ts: int


@dataclass
class MarketSnapshot:
    timestamp: float                         # exchange timestamp (ms)
    received_at: float                       # local monotonic time
    best_bid: float
    best_ask: float
    mid_price: float
    mark_price: float
    index_price: float
    funding_rate: float
    next_funding_ts: int
    open_interest: float
    open_interest_change: float              # vs previous snapshot
    bids: list[tuple[float, float]]          # top 20 (price, size) descending
    asks: list[tuple[float, float]]          # top 20 (price, size) ascending
    last_trades: deque                       # rolling 500 Trade objects
    candles_3m: deque                        # rolling 500 completed Candle objects
    equity: float
    margin_used: float
    unrealized_pnl: float
    realized_pnl_today: float
    is_stale: bool
    # Monotonic count of trades ever appended to last_trades. The deque evicts old
    # entries once full, so len() saturates at maxlen and cannot detect new trades.
    trades_total: int = 0


@dataclass
class FeatureSnapshot:
    timestamp: float
    # OFI
    raw_ofi: float
    weighted_ofi: float
    queue_imbalance: float
    book_pressure: float
    bid_ask_ratio: float
    # Trade aggression
    buyer_vol: float
    seller_vol: float
    delta_vol: float
    aggressive_buy_pct: float
    aggressive_sell_pct: float
    # Volatility
    bb_upper: float
    bb_mid: float
    bb_lower: float
    bandwidth: float
    bandwidth_percentile: float
    atr_14: float
    atr_percentile: float
    realized_vol_20: float
    volume_percentile: float
    # Depth (USD notional, top-5 levels)
    top5_bid_depth_usd: float
    top5_ask_depth_usd: float
    # Spread
    spread_bps: float
    # Raw refs
    mark_price: float
    funding_rate: float
    open_interest: float
    open_interest_change: float
    equity: float
    vwap: float
    poc_price: float
    # Higher-timeframe trend proxy: slow EMA (80 bars x 3min = 4h) on candles_3m.
    # Logging-only signal — not yet used to gate any entry/exit decision.
    trend_ema: float = 0.0


@dataclass
class Regime:
    label: str            # 'A' | 'B' | 'C'
    stop_mult: float
    trail_mult: float
    score_threshold: float
    urgency_mult: float


@dataclass
class ResearchResult:
    timestamp: float
    regime: Regime
    squeeze_active: bool
    long_score: float
    short_score: float
    features: FeatureSnapshot


@dataclass
class Signal:
    timestamp: float
    direction: str          # 'long' | 'short'
    score: float
    regime: Regime
    features: FeatureSnapshot
    research: ResearchResult | None   # None for non-compression strategies
    rejection_reason: str | None   # None = valid signal
    strategy_id: str = ""           # set by SignalEngine from RouterResult
    # TP multipliers — consumed by RiskManager to compute TP1/TP2 prices.
    # Defaults match the original hardcoded values so no existing tests break.
    tp1_atr_mult: float = 1.5
    tp2_atr_mult: float = 3.0
    # Strategy diagnostic context (score breakdown, filter values, etc.)
    # Populated from StrategyResult.diagnostic; empty dict when unavailable.
    diagnostic: dict = field(default_factory=dict)


@dataclass
class SizedSignal:
    signal: Signal
    contracts: int
    entry_price: float
    initial_stop: float
    tp1: float
    tp2: float
    risk_dollars: float
    notional_usd: float
    leverage: float


@dataclass
class PaperOrder:
    id: str
    direction: str           # 'long' | 'short'
    price: float
    contracts: int
    order_type: str          # 'limit'
    reduce_only: bool
    post_only: bool
    status: str              # 'open' | 'filled' | 'cancelled'
    placed_at: float
    fill_price: float | None = None
    is_maker: bool = True



@dataclass
class Position:
    direction: str
    contracts: int
    entry_price: float
    stop: float
    tp1: float
    tp2: float
    fsm_state: int       # 0=ENTERED 1=TP1_HIT 2=TRAILING 3=TP2_RESTING 4=RUNNER
    opened_at: float
    stop_order_id: str | None = None
    tp1_order_id: str | None = None
    tp2_order_id: str | None = None
    tp3_order_id: str | None = None
    tp3: float = 0.0
    entry_signal: object | None = None   # SizedSignal — carried for trade analytics
    ledger_trade_id: int = 0              # research_ledger.py trade_id for linking entry/exit rows
    # Exit management state (populated by TradeManager / ExitManager)
    risk_dollars: float = 0.0              # intended risk = equity×0.01 (used for BE trigger)
    initial_contracts: int = 0             # contracts at entry — pos.contracts shrinks after partial closes
    breakeven_activated: bool = False      # True once stop is at breakeven or better
    peak_total_pnl: float = 0.0           # highest (realised + unrealised) seen
    cumulative_realized_pnl: float = 0.0  # TP1 + TP2 partial close P&L
    tp1_contracts: int = 0                # planned close count at TP1
    tp2_contracts: int = 0                # planned close count at TP2
    tp3_contracts: int = 0                # planned close count at TP3 (trend_continuation's fixed 2:1 R:R only)
    runner_contracts: int = 0             # contracts held after TP2 as runner
    momentum_score_at_entry: float = 0.0  # momentum score used for scaling decision
    # MFE / MAE analytics — initialized in on_entry, updated each update_trail tick
    mfe_price: float = 0.0        # most favorable price (lowest for short / highest for long)
    mae_price: float = 0.0        # most adverse price (highest for short / lowest for long)
    mfe_ts: float = 0.0           # monotonic timestamp when mfe_price was last updated
    # BE trigger context — captured once when breakeven fires
    be_trigger_r: float = 0.0     # R multiple when BE fired
    be_trigger_price: float = 0.0 # mark_price at BE trigger
    be_context: dict = field(default_factory=dict)  # feature snapshot at BE trigger
    # Most-recent feature snapshot from update_trail
    last_features: object = None
    # Monotonic timestamp when TP2_RESTING was entered; used for timeout guard
    tp2_resting_since: float = 0.0
    tp3_resting_since: float = 0.0
    # True when FSM was forced to RUNNER by a manual partial close (not by natural TP2 fill).
    # Used by the dashboard to show "CANCELLED" instead of "FILLED" for TP1/TP2.
    manual_partial_close: bool = False
    # Stamped once in on_entry(); carried onto every TradeStats row this position
    # produces (TP1/TP2/close) so PerformanceTracker can group partials back into
    # one logical trade for win-rate/profit-factor purposes.
    position_id: int = 0


@dataclass
class TradeStats:
    direction: str
    entry: float
    exit: float
    contracts: int
    pnl: float               # NET of fees (gross = pnl + fees)
    slippage_bps: float
    duration_s: float
    fsm_exit_state: int
    ts: float
    is_maker: bool = True
    # Signal context at entry
    entry_score: float = 0.0
    regime: str = ""
    bandwidth_pct: float = 0.0
    volume_pct: float = 0.0
    ofi: float = 0.0
    risk_dollars: float = 0.0
    r_multiple: float = 0.0
    exit_reason: str = ""
    # Round-trip fees for this chunk: (entry + exit) notional × fee rate.
    # 0.0 on records written before fee modeling was added.
    fees: float = 0.0
    strategy_id: str = ""           # which strategy generated the entry signal
    # MFE / MAE analytics (all default 0.0 so old log entries load without error)
    mfe_r: float = 0.0             # peak unrealized gain / risk_dollars
    mae_r: float = 0.0             # peak unrealized loss / risk_dollars (≤ 0)
    mfe_time_s: float = 0.0        # seconds from entry to peak favorable price
    post_be_mfe_r: float = 0.0     # additional R gained after BE fired
    distance_to_tp1: float = 0.0   # price pts from MFE to TP1 (+ = didn't reach TP1)
    # Signal context at BE trigger (zero when BE never fired)
    be_trigger_r: float = 0.0
    be_trigger_ofi: float = 0.0
    be_trigger_aggression_pct: float = 0.0
    be_trigger_volume_pct: float = 0.0
    # Signal context nearest to exit
    ofi_at_exit: float = 0.0
    aggression_at_exit: float = 0.0
    volume_pct_at_exit: float = 0.0
    # Groups TP1/TP2/runner-or-stop legs of the SAME position for win-rate/
    # profit-factor purposes (see PerformanceTracker._group_by_position).
    # 0 = ungrouped (legacy rows written before this field existed, or a
    # standalone single-leg close) — each such row counts as its own trade.
    position_id: int = 0
    # Higher-timeframe trend EMA at entry (logging-only, see FeatureSnapshot.trend_ema).
    # Alignment can be derived post-hoc as (entry > trend_ema) == (direction == "long").
    trend_ema: float = 0.0


@dataclass
class ExecutionRecord:
    """Per-fill execution quality record for post-trade analysis."""
    signal_ts:      float   # signal generation timestamp (unix)
    submit_ts:      float   # order submission timestamp (unix)
    fill_ts:        float   # fill confirmation timestamp (unix)
    expected_price: float   # target price from SizedSignal
    fill_price:     float   # actual fill price
    slippage_ticks: float   # positive = paid more (adverse); direction-adjusted
    latency_ms:     float   # submit→fill milliseconds
    is_maker:       bool    # True = limit order rested; False = taker/cross
    direction:      str     # 'long' | 'short'
    contracts:      int

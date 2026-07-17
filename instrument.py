# instrument.py
from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class Instrument:
    """Immutable contract specification.

    A single instance per instrument is created at startup and injected
    everywhere. All contract-specific constants come from here — never
    hardcoded in strategy or execution code.
    """
    symbol_base:      str    # Base symbol, e.g. "BIT" (ContractManager adds the month suffix)
    exchange:         str    # "Coinbase Derivatives"
    contract_size:    float  # BTC per contract (0.01 = nano)
    tick_size:        float  # Minimum price increment in USD
    tick_value:       float  # USD value of one tick per contract = contract_size × tick_size
    settlement:       str    # "Cash" | "Physical"
    quote_currency:   str    # "USD"
    base_asset:       str    # "BTC"
    has_funding:      bool   # False for dated futures; True for perpetuals
    has_expiry:       bool   # True for dated futures; False for perpetuals
    fee_taker_pct:    float  # Fee as a fraction (0.00122 = 0.122%)


# ── Coinbase Nano Bitcoin Futures (BIT) ───────────────────────────────────────
# Official spec: https://www.coinbase.com/derivatives/futures/BTC
# Contract size:  0.01 BTC per contract  (nano contract — same as BTC-PERP-INTX)
# Tick size:      $5.00                  (10× larger than BTC-PERP-INTX $0.50)
# Tick value:     $0.05                  (0.01 BTC × $5.00)
# Settlement:     Cash, last Friday of each calendar month
# Available in:   All US states including New York (CFTC regulated)
BIT_INSTRUMENT = Instrument(
    symbol_base    = "BIT",
    exchange       = "Coinbase Derivatives",
    contract_size  = 0.01,   # BTC per contract
    tick_size      = 5.00,   # USD minimum price increment
    tick_value     = 0.05,   # USD per tick per contract (0.01 × 5.00)
    settlement     = "Cash",
    quote_currency = "USD",
    base_asset     = "BTC",
    has_funding    = False,  # dated contract — no perpetual funding
    has_expiry     = True,   # expires last Friday of each month
    # 0.122% (~$3.92 fee on $3,210.75 notional, 5 contracts @ ~$64,215) --
    # observed directly on the live Coinbase order form 2026-07-17, both
    # Market and Post-only Limit tabs showed the identical fee, i.e. this
    # account/product has no maker/taker fee differentiation. Previous
    # value (0.0002 / 0.02%) was 6.1x too low and never verified against
    # a real order form.
    fee_taker_pct  = 0.00122,
)

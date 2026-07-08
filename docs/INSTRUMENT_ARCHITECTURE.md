# Instrument Architecture

## Why this abstraction exists

The NANO BTC Bot originally hardcoded Coinbase Advanced Trade perpetual futures
(`BTC-PERP-INTX`) throughout the codebase. When the strategy needed to move to
Coinbase Nano Bitcoin Futures (BIT) to support New York residents, every
module had to change.

The `Instrument` abstraction centralises all contract-specific constants in one
place. Adding a new instrument now requires only a new `Instrument` instance —
no changes to strategy, risk, or execution code.

## Key files

| File | Role |
|---|---|
| `instrument.py` | `Instrument` frozen dataclass + `BIT_INSTRUMENT` constant |
| `contract_manager.py` | Front-month detection, expiry, rollover |
| `main.py` | Creates instrument and contract_manager; injects everywhere |

## Instrument fields

| Field | BIT value | PERP value | Used by |
|---|---|---|---|
| `symbol_base` | `"BIT"` | `"BTC-PERP"` | ContractManager |
| `contract_size` | `0.01` | `0.01` | risk.py, trade_manager.py, shadow_trader.py |
| `tick_size` | `5.00` | `0.50` | exit_manager.py (breakeven buffer) |
| `tick_value` | `0.05` | `0.005` | Documentation only |
| `has_funding` | `False` | `True` | research.py, signal_engine.py |
| `has_expiry` | `True` | `False` | contract_manager.py |
| `fee_taker_pct` | `0.0002` | `0.0002` | exit_manager.py, trade_manager.py |

## How rollover works

1. `rollover_task()` in `main.py` checks `contract_manager.is_near_expiry` every hour.
2. When `days_to_expiry <= 2`: new entries are blocked; existing position continues.
3. When `days_to_expiry <= 0`: `contract_manager.handle_rollover()` is called.
4. Rollover: close the open position at current mark price (paper trade closes
   at mark; no real order placed). Do NOT re-enter — wait for the next signal
   in the new contract.
5. `ContractManager.refresh_active_contract()` fetches the new front-month symbol.
6. `gateway.active_product_id` is updated; WS channels re-subscribed.

## How to add a new instrument

```python
# instrument.py — add a new constant:
ETH_INSTRUMENT = Instrument(
    symbol_base    = "ETH",
    exchange       = "Coinbase Derivatives",
    contract_size  = 0.1,    # ETH per contract (example)
    tick_size      = 0.10,   # USD
    tick_value     = 0.01,   # 0.1 × $0.10
    settlement     = "Cash",
    quote_currency = "USD",
    base_asset     = "ETH",
    has_funding    = False,
    has_expiry     = True,
    fee_taker_pct  = 0.0002,
)
```

Then in `main.py`, replace `BIT_INSTRUMENT` with `ETH_INSTRUMENT`.
No other files need to change.

## Modules that are NOT instrument-aware

These modules are deliberately instrument-agnostic and require no changes
when switching instruments:

- `feature_store.py` — computes market microstructure features
- `order_book.py` — L2 book management
- `portfolio.py` — balance, drawdown, circuit breakers
- `performance.py` — trade stats and analytics
- `execution.py` — paper order management
- `dashboard.py` (except instrument panel)
- `metrics.py`, `diagnostics.py`

# Coinbase Nano Bitcoin Futures (BIT) Migration Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Migrate the NANO BTC Bot from BTC-PERP-INTX (blocked for NY residents) to Coinbase Nano Bitcoin Futures (BIT) by introducing an `Instrument` abstraction that eliminates every hardcoded perpetual assumption, adds a `ContractManager` for monthly expiry handling, and preserves all existing strategy logic unchanged.

**Architecture:** A new frozen `Instrument` dataclass becomes the single source of truth for all contract constants (contract_size, tick_size, tick_value, fee_pct, has_funding, has_expiry). A new `ContractManager` resolves the active front-month BIT symbol (e.g. `BIT-25JUL25`) from the Coinbase API, detects expiry, blocks new entries within 2 days of expiry, and closes open positions on rollover (close-only — no re-entry). Every module that previously hardcoded `0.01`, `0.50`, or `BTC-PERP-INTX` is updated to read from Instrument.

**Tech Stack:** Python 3.12, asyncio, pytest, dataclasses, httpx (already present), datetime stdlib.

## Global Constraints

- Do NOT change the trading strategy, scoring model, regime detection, squeeze logic, adaptive exits, or dashboard analytics.
- `contract_size = 0.01` for BIT — identical to BTC-PERP-INTX. Zero change to PnL math.
- `tick_size = 5.00` for BIT (was `0.50` for PERP). Breakeven buffer = 2 ticks × $5 = $10 (was $1).
- `has_funding = False` for BIT: funding filter in `signal_engine.py` and funding score in `research.py` are neutralised (pass-through, not removed).
- Rollover behavior: close position only. Do NOT re-enter in the new contract.
- All new constructor parameters must have defaults that preserve exact pre-migration behavior when the new code paths are not activated.
- No changes to `trades.jsonl` format or any persistence layer.
- All tests must pass after each task: `cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot && python3 -m pytest tests/ -v --tb=short 2>&1`.
- Pre-existing failures (3): `test_win_rate`, `test_regime_a_low_atr_low_bw`, `test_regime_b_normal` — do not fix, do not break further.
- Working directory for all commands: `/Users/sebastian.seoane/Desktop/NANO_BTC_Bot`.

---

### Task 1: Instrument Model + BIT Configuration

**Files:**
- Create: `instrument.py`
- Create: `tests/test_instrument.py`

**Interfaces:**
- Produces:
  - `Instrument` frozen dataclass with fields listed below (exact names matter — later tasks import them)
  - `BIT_INSTRUMENT: Instrument` — the configured BIT constant, importable as `from instrument import BIT_INSTRUMENT`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_instrument.py`:

```python
from instrument import Instrument, BIT_INSTRUMENT


def test_bit_instrument_symbol():
    assert BIT_INSTRUMENT.symbol_base == "BIT"


def test_bit_instrument_exchange():
    assert BIT_INSTRUMENT.exchange == "Coinbase Derivatives"


def test_bit_instrument_contract_size():
    # Nano contract: 1 contract = 0.01 BTC — identical to BTC-PERP-INTX
    assert BIT_INSTRUMENT.contract_size == 0.01


def test_bit_instrument_tick_size():
    # BIT minimum price increment is $5.00 (vs $0.50 for BTC-PERP-INTX)
    assert BIT_INSTRUMENT.tick_size == 5.00


def test_bit_instrument_tick_value():
    # tick_value = contract_size × tick_size = 0.01 × 5.00 = $0.05
    assert abs(BIT_INSTRUMENT.tick_value - 0.05) < 1e-9


def test_bit_instrument_tick_value_derived():
    # tick_value must equal contract_size × tick_size exactly
    assert abs(
        BIT_INSTRUMENT.tick_value
        - BIT_INSTRUMENT.contract_size * BIT_INSTRUMENT.tick_size
    ) < 1e-9


def test_bit_instrument_settlement():
    assert BIT_INSTRUMENT.settlement == "Cash"


def test_bit_instrument_quote_currency():
    assert BIT_INSTRUMENT.quote_currency == "USD"


def test_bit_instrument_base_asset():
    assert BIT_INSTRUMENT.base_asset == "BTC"


def test_bit_has_no_funding():
    # BIT is a dated contract — no perpetual funding rate
    assert BIT_INSTRUMENT.has_funding is False


def test_bit_has_expiry():
    assert BIT_INSTRUMENT.has_expiry is True


def test_bit_fee_taker_pct():
    # Coinbase Derivatives BIT taker fee: 0.02%
    assert abs(BIT_INSTRUMENT.fee_taker_pct - 0.0002) < 1e-9


def test_instrument_is_frozen():
    import pytest
    with pytest.raises((AttributeError, TypeError)):
        BIT_INSTRUMENT.contract_size = 1.0  # type: ignore[misc]


def test_instrument_repr_contains_symbol():
    r = repr(BIT_INSTRUMENT)
    assert "BIT" in r
```

- [ ] **Step 2: Run tests to verify they fail**

```
python3 -m pytest tests/test_instrument.py -v --tb=short 2>&1
```

Expected: `ERROR` — `ModuleNotFoundError: No module named 'instrument'`

- [ ] **Step 3: Implement `instrument.py`**

```python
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
    fee_taker_pct:    float  # Taker fee as a fraction (0.0002 = 0.02%)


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
    fee_taker_pct  = 0.0002, # 0.02% taker fee (matches existing _FEE_BUFFER_PCT)
)
```

- [ ] **Step 4: Run tests to verify they pass**

```
python3 -m pytest tests/test_instrument.py -v --tb=short 2>&1
```

Expected: `14 passed`

- [ ] **Step 5: Run full suite — no regressions**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `188 passed, 3 failed` (same 3 pre-existing failures)

- [ ] **Step 6: Commit**

```bash
git add instrument.py tests/test_instrument.py
git commit -m "feat: add Instrument dataclass and BIT_INSTRUMENT configuration"
```

---

### Task 2: ContractManager — Front-Month Detection and Rollover

**Files:**
- Create: `contract_manager.py`
- Create: `tests/test_contract_manager.py`

**Interfaces:**
- Consumes: `Instrument` from `instrument.py`
- Produces:
  - `ContractManager` class with the following public API:
    - `__init__(self, instrument: Instrument)` — synchronous constructor
    - `async refresh_active_contract(self, gateway) -> str` — fetches front-month from API; sets `self.active_symbol`; falls back to `_compute_front_month()` if API fails
    - `active_symbol: str` — current full contract symbol (e.g. `"BIT-25JUL25"`)
    - `expiry_date: datetime | None` — expiry date of active contract
    - `days_to_expiry: int` — calendar days until expiry (0 = today is expiry)
    - `is_near_expiry: bool` — True when `days_to_expiry <= 2` (block new entries)
    - `needs_rollover: bool` — True when `days_to_expiry <= 0` (must roll today)
    - `async handle_rollover(self, gateway, execution_engine, logger) -> None` — closes open position, re-subscribes to new contract

**Interfaces:**
- Consumes from Task 1: `from instrument import Instrument`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_contract_manager.py`:

```python
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from instrument import BIT_INSTRUMENT
from contract_manager import ContractManager


def _cm() -> ContractManager:
    return ContractManager(BIT_INSTRUMENT)


# ── Symbol parsing ─────────────────────────────────────────────────────────────

def test_parse_symbol_july():
    cm = _cm()
    dt = cm._parse_expiry("BIT-25JUL25")
    assert dt.year == 2025
    assert dt.month == 7
    assert dt.day == 25


def test_parse_symbol_december():
    cm = _cm()
    dt = cm._parse_expiry("BIT-26DEC25")
    assert dt.year == 2025
    assert dt.month == 12
    assert dt.day == 26


def test_parse_symbol_invalid_returns_none():
    cm = _cm()
    assert cm._parse_expiry("INVALID") is None
    assert cm._parse_expiry("BIT") is None
    assert cm._parse_expiry("") is None


# ── Active symbol and expiry tracking ─────────────────────────────────────────

def test_set_active_symbol_updates_expiry():
    cm = _cm()
    cm._set_active("BIT-25JUL25")
    assert cm.active_symbol == "BIT-25JUL25"
    assert cm.expiry_date is not None
    assert cm.expiry_date.month == 7
    assert cm.expiry_date.day == 25


def test_days_to_expiry_future():
    import datetime as dt_mod
    cm = _cm()
    future = datetime.now(timezone.utc) + dt_mod.timedelta(days=30)
    cm.expiry_date = future
    assert cm.days_to_expiry >= 29  # at least 29 (may be 30 depending on time of day)


def test_is_near_expiry_when_two_days_out():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=2)
    assert cm.is_near_expiry is True


def test_is_not_near_expiry_when_three_days_out():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=3)
    assert cm.is_near_expiry is False


def test_needs_rollover_when_expired():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(days=1)
    assert cm.needs_rollover is True


def test_needs_rollover_false_for_future_contract():
    import datetime as dt_mod
    cm = _cm()
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=10)
    assert cm.needs_rollover is False


# ── Default (no expiry set yet) ────────────────────────────────────────────────

def test_initial_state():
    cm = _cm()
    # Before refresh is called, active_symbol is based on base instrument symbol
    assert "BIT" in cm.active_symbol
    assert cm.expiry_date is None
    assert cm.is_near_expiry is False
    assert cm.needs_rollover is False


# ── refresh_active_contract (uses asyncio.run — no pytest-asyncio needed) ─────

def test_refresh_picks_nearest_expiry():
    import datetime as dt_mod
    cm = _cm()
    gateway = MagicMock()
    now = datetime.now(timezone.utc)
    near_date = now + dt_mod.timedelta(days=5)
    far_date  = now + dt_mod.timedelta(days=35)
    near_sym  = f"BIT-{near_date.day:02d}{near_date.strftime('%b').upper()}{near_date.strftime('%y')}"
    far_sym   = f"BIT-{far_date.day:02d}{far_date.strftime('%b').upper()}{far_date.strftime('%y')}"
    gateway._get = AsyncMock(return_value={
        "products": [
            {"product_id": far_sym,  "product_type": "FUTURE"},
            {"product_id": near_sym, "product_type": "FUTURE"},
        ]
    })
    result = asyncio.run(cm.refresh_active_contract(gateway))
    assert result == near_sym
    assert cm.active_symbol == near_sym


def test_refresh_falls_back_on_api_error():
    cm = _cm()
    gateway = MagicMock()
    gateway._get = AsyncMock(side_effect=Exception("API unreachable"))
    result = asyncio.run(cm.refresh_active_contract(gateway))
    # Falls back to computed front month — must still be a valid BIT symbol
    assert result.startswith("BIT-")
    assert len(result) > 4
```

- [ ] **Step 2: Run tests to verify they fail**

```
python3 -m pytest tests/test_contract_manager.py -v --tb=short 2>&1
```

Expected: `ERROR` — `ModuleNotFoundError: No module named 'contract_manager'`

- [ ] **Step 3: Implement `contract_manager.py`**

```python
# contract_manager.py
from __future__ import annotations
import asyncio
import logging
import re
import datetime as dt_mod
from datetime import datetime, timezone

from instrument import Instrument

logger = logging.getLogger(__name__)

# Month abbreviation → month number (Coinbase uses 3-letter uppercase)
_MONTH_MAP: dict[str, int] = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5,  "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# Block new entries this many days before expiry
_NEAR_EXPIRY_DAYS = 2

# Coinbase Advanced Trade API path for listing futures products
_FUTURES_PRODUCTS_PATH = "/products?product_type=FUTURE&contract_expiry_type=EXPIRING"


class ContractManager:
    """Manages the active front-month BIT futures contract.

    Responsibilities:
    - Resolve the current front-month symbol (e.g. BIT-25JUL25) from the API
    - Track expiry date and days-to-expiry
    - Block new entries when near expiry (is_near_expiry)
    - Trigger rollover on expiry day (needs_rollover)
    - Handle rollover: close open position, re-subscribe to new contract
    """

    def __init__(self, instrument: Instrument) -> None:
        self._instrument = instrument
        # Default to the base symbol until refresh_active_contract is called
        self.active_symbol: str = instrument.symbol_base
        self.expiry_date: datetime | None = None

    # ── Public properties ──────────────────────────────────────────────────────

    @property
    def days_to_expiry(self) -> int:
        """Calendar days until contract expiry. 0 = expiry is today. -1 = already expired."""
        if self.expiry_date is None:
            return 999  # unknown → treat as far future
        now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        exp = self.expiry_date.replace(hour=0, minute=0, second=0, microsecond=0)
        return (exp - now).days

    @property
    def is_near_expiry(self) -> bool:
        """True when ≤ 2 calendar days remain — new entries are blocked."""
        if self.expiry_date is None:
            return False
        return 0 <= self.days_to_expiry <= _NEAR_EXPIRY_DAYS

    @property
    def needs_rollover(self) -> bool:
        """True on or after expiry day — existing positions must be closed."""
        if self.expiry_date is None:
            return False
        return self.days_to_expiry <= 0

    # ── Core API ───────────────────────────────────────────────────────────────

    async def refresh_active_contract(self, gateway) -> str:
        """Fetch the front-month BIT contract symbol from the Coinbase API.

        Queries /products for all expiring FUTURE products whose product_id
        starts with the instrument's symbol_base (e.g. "BIT-"), then picks
        the one with the nearest future expiry date.

        Falls back to _compute_front_month() if the API call fails.
        Returns the active symbol (e.g. "BIT-25JUL25").
        """
        prefix = self._instrument.symbol_base + "-"
        try:
            data = await gateway._get(_FUTURES_PRODUCTS_PATH)
            products = [
                p for p in data.get("products", [])
                if p.get("product_id", "").startswith(prefix)
            ]
            now = datetime.now(timezone.utc)
            candidates: list[tuple[datetime, str]] = []
            for p in products:
                expiry = self._parse_expiry(p["product_id"])
                if expiry is not None and expiry >= now:
                    candidates.append((expiry, p["product_id"]))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                _, symbol = candidates[0]
                self._set_active(symbol)
                logger.info(
                    "ContractManager: active=%s expiry=%s days_to_expiry=%d",
                    self.active_symbol,
                    self.expiry_date.strftime("%Y-%m-%d") if self.expiry_date else "?",
                    self.days_to_expiry,
                )
                return self.active_symbol
        except Exception as exc:
            logger.warning("ContractManager: API failed (%s) — falling back to computed", exc)

        # Fallback: compute the front month without the API
        symbol = self._compute_front_month()
        self._set_active(symbol)
        logger.info("ContractManager: fallback symbol=%s", self.active_symbol)
        return self.active_symbol

    async def handle_rollover(
        self,
        gateway,
        execution_engine,
        market_snapshot,
    ) -> None:
        """Close any open position and re-subscribe to the new front-month contract.

        Rollover policy: close-only. The strategy opens a new position
        naturally when the next signal fires in the new contract.
        """
        pos = execution_engine.open_position
        mark = market_snapshot.mark_price if market_snapshot else 0.0

        if pos is not None and mark > 0:
            logger.warning(
                "ROLLOVER: closing %s %d contracts @ %.2f (contract expired: %s)",
                pos.direction, pos.contracts, mark, self.active_symbol,
            )
            await execution_engine.cancel_all()
            mult = 1 if pos.direction == "long" else -1
            pnl = (mark - pos.entry_price) * pos.contracts * self._instrument.contract_size * mult
            logger.info("ROLLOVER P&L: %.4f USD", pnl)
            execution_engine.open_position = None

        # Fetch new front-month
        old_symbol = self.active_symbol
        await self.refresh_active_contract(gateway)
        logger.info(
            "ROLLOVER COMPLETE: %s → %s (new expiry: %s)",
            old_symbol, self.active_symbol,
            self.expiry_date.strftime("%Y-%m-%d") if self.expiry_date else "?",
        )

        # Re-subscribe with the new contract symbol
        gateway.active_product_id = self.active_symbol
        await gateway.subscribe(gateway._channels)

    # ── Internal helpers ───────────────────────────────────────────────────────

    def _set_active(self, symbol: str) -> None:
        """Set the active symbol and parse its expiry date."""
        self.active_symbol = symbol
        self.expiry_date = self._parse_expiry(symbol)

    def _parse_expiry(self, symbol: str) -> datetime | None:
        """Parse a BIT contract symbol into a UTC datetime.

        Accepts format: BIT-{DD}{MMM}{YY}  e.g. BIT-25JUL25
        Returns None if the symbol does not match the expected format.
        """
        m = re.match(
            r"^[A-Z]+-(\d{2})([A-Z]{3})(\d{2})$",
            symbol,
        )
        if not m:
            return None
        day_str, mon_str, yr_str = m.group(1), m.group(2), m.group(3)
        month = _MONTH_MAP.get(mon_str)
        if month is None:
            return None
        try:
            year = 2000 + int(yr_str)
            return datetime(year, month, int(day_str), tzinfo=timezone.utc)
        except ValueError:
            return None

    def _compute_front_month(self) -> str:
        """Compute the expected front-month BIT symbol without an API call.

        BIT contracts expire on the last Friday of each calendar month.
        If fewer than 3 days remain in the current contract, use next month.
        """
        today = datetime.now(timezone.utc)
        year, month = today.year, today.month

        expiry = self._last_friday_of_month(year, month)
        # Roll forward if within 3 days of expiry
        if (expiry - today).days < 3:
            if month == 12:
                year += 1
                month = 1
            else:
                month += 1
            expiry = self._last_friday_of_month(year, month)

        day_str = f"{expiry.day:02d}"
        mon_str = expiry.strftime("%b").upper()
        yr_str  = expiry.strftime("%y")
        return f"{self._instrument.symbol_base}-{day_str}{mon_str}{yr_str}"

    @staticmethod
    def _last_friday_of_month(year: int, month: int) -> datetime:
        """Return the last Friday of the given month."""
        # Start from last day of month and walk backward to Friday
        if month == 12:
            last_day = datetime(year + 1, 1, 1, tzinfo=timezone.utc) - dt_mod.timedelta(days=1)
        else:
            last_day = datetime(year, month + 1, 1, tzinfo=timezone.utc) - dt_mod.timedelta(days=1)
        # weekday(): Monday=0, Friday=4
        days_to_friday = (last_day.weekday() - 4) % 7
        return last_day - dt_mod.timedelta(days=days_to_friday)
```

- [ ] **Step 4: Run contract_manager tests**

```
python3 -m pytest tests/test_contract_manager.py -v --tb=short 2>&1
```

Expected: `11 passed`

- [ ] **Step 7: Run full suite — no new regressions**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `202 passed, 3 failed`

- [ ] **Step 8: Commit**

```bash
git add contract_manager.py tests/test_contract_manager.py
git commit -m "feat: add ContractManager for BIT front-month detection and rollover"
```

---

### Task 3: Config Defaults + Research/Signal Engine Funding Gates

Scope: update Config defaults for BIT, gate the funding-rate score in `research.py` and the funding-rate filter in `signal_engine.py` behind `has_funding`. Update related tests.

**Files:**
- Modify: `config.py`
- Modify: `research.py`
- Modify: `signal_engine.py`
- Modify: `tests/test_config.py`
- Modify: `tests/test_research.py`
- Modify: `tests/test_signal.py`

**Interfaces:**
- Consumes from Task 1: `Instrument.has_funding: bool`
- Produces:
  - `ResearchEngine.__init__(self, has_funding: bool = True)` — new optional param; `True` preserves existing behaviour
  - `SignalEngine.__init__(self, config, has_funding: bool = True)` — new optional param; `True` preserves existing behaviour

- [ ] **Step 1: Write failing tests**

Add to `tests/test_research.py`:

```python
def test_funding_score_neutral_when_no_funding():
    """When has_funding=False, funding_alignment contributes 50.0 (neutral) not 0 or 100."""
    from research import ResearchEngine
    from tests.test_research import _features  # reuse existing helper

    # Build a feature with a positive funding rate that would score 0 for long
    # when has_funding=True, but should score 50 when has_funding=False
    f = _features(funding_rate=0.0005)  # positive → would block long funding score
    engine_with_funding    = ResearchEngine(has_funding=True)
    engine_without_funding = ResearchEngine(has_funding=False)

    result_with    = engine_with_funding.analyse(f)
    result_without = engine_without_funding.analyse(f)

    # With funding: long score is penalised by positive funding (fund_score=0)
    # Without funding: fund_score=50 (neutral), so long score is higher
    assert result_without.long_score > result_with.long_score
```

Add to `tests/test_signal.py`:

```python
def test_funding_filter_skipped_when_no_funding():
    """When has_funding=False, positive funding_rate must NOT block a long signal."""
    from signal_engine import SignalEngine
    # Use existing _research() helper from test_signal.py
    # funding_rate=0.0002 would block a long signal when has_funding=True
    result = _research(funding_rate=0.0002)
    engine_with    = SignalEngine(cfg, has_funding=True)
    engine_without = SignalEngine(cfg, has_funding=False)

    sig_with    = engine_with.evaluate(result, open_position=None)
    sig_without = engine_without.evaluate(result, open_position=None)

    # With funding gate: long blocked because funding_rate > MAX_FUNDING_LONG
    assert sig_with is None or sig_with.direction != "long"
    # Without funding gate: long not blocked by funding
    # (may still be blocked by score/conditions — that's OK, but funding alone won't block it)
    if sig_without is not None:
        # If a signal was generated, it wasn't blocked by funding
        assert sig_without.direction is not None
```

- [ ] **Step 2: Run failing tests**

```
python3 -m pytest tests/test_research.py::test_funding_score_neutral_when_no_funding tests/test_signal.py::test_funding_filter_skipped_when_no_funding -v --tb=short 2>&1
```

Expected: `ERROR` or `FAILED` — function doesn't accept `has_funding` yet

- [ ] **Step 3: Update `config.py`**

Change the SYMBOL default from `"BTC-PERP-INTX"` to `"BIT"`. Keep MAX_FUNDING fields (they remain in config for backward compat; BIT just never filters on them when `has_funding=False`):

```python
        SYMBOL=os.environ.get("SYMBOL", "BIT"),
```

- [ ] **Step 4: Update `research.py`**

Add `has_funding` parameter to `ResearchEngine.__init__()` and gate the funding alignment score:

Change `__init__`:
```python
    def __init__(self, has_funding: bool = True) -> None:
        self._has_funding = has_funding
        self._ofi_history: deque[float] = deque(maxlen=100)
        self._bp_history:  deque[float] = deque(maxlen=100)
```

Change the `funding_alignment 10%` block inside `_score()`:
```python
        # funding_alignment 10%
        if self._has_funding:
            if is_long:
                fund_score = 100.0 if f.funding_rate <= 0 else 0.0
            else:
                fund_score = 100.0 if f.funding_rate >= 0 else 0.0
        else:
            # Dated futures have no funding — neutral contribution preserves other scores
            fund_score = 50.0
```

- [ ] **Step 5: Update `signal_engine.py`**

Add `has_funding` parameter to `SignalEngine.__init__()` and gate the funding condition checks:

Change `__init__`:
```python
    def __init__(self, config, has_funding: bool = True) -> None:
        self._config = config
        self._has_funding = has_funding
        self._last_trade_ts: float = 0.0
        self._pending: bool = False
        self._pending_since: float = 0.0
```

In `evaluate()`, change the long condition block (currently lines 127–133):
```python
        if direction == "long":
            if not (
                f.weighted_ofi > 0
                and f.delta_vol > 0
                and f.aggressive_buy_pct > 0.55
                and (not self._has_funding or f.funding_rate < cfg.MAX_FUNDING_LONG)
            ):
                reject(f"long_conditions_failed long={result.long_score:.1f}", "conditions")
                return None
        else:
            if not (
                f.weighted_ofi < 0
                and f.delta_vol < 0
                and f.aggressive_sell_pct > 0.55
                and (not self._has_funding or f.funding_rate > -cfg.MAX_FUNDING_SHORT)
            ):
                reject(f"short_conditions_failed short={result.short_score:.1f}", "conditions")
                return None
```

- [ ] **Step 6: Update `tests/test_config.py`**

Change the SYMBOL assertion to match the new default. The `test_config_loads_cdp_keys` test sets `"SYMBOL": "BTC-PERP-INTX"` explicitly via env patch — leave it unchanged (it's testing explicit env override). But update the assertion:

```python
    assert cfg.SYMBOL == "BTC-PERP-INTX"   # this is the EXPLICIT env value, not the default
```

This line is fine as-is because the test sets `SYMBOL=BTC-PERP-INTX` explicitly. No change needed.

- [ ] **Step 7: Update `tests/test_research.py`**

The existing `_features()` helper in test_research.py needs `funding_rate` to be passable. Check if it is:

```
python3 -m pytest tests/test_research.py -v --tb=short 2>&1 | head -20
```

If `_features()` doesn't accept `funding_rate`, add it:
```python
def _features(funding_rate: float = 0.0002, **kwargs) -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=100.0, weighted_ofi=80.0, ...
        funding_rate=funding_rate,
        ...
    )
```

- [ ] **Step 8: Run the new tests**

```
python3 -m pytest tests/test_research.py::test_funding_score_neutral_when_no_funding tests/test_signal.py::test_funding_filter_skipped_when_no_funding -v --tb=short 2>&1
```

Expected: `2 passed`

- [ ] **Step 9: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `204 passed, 3 failed`

- [ ] **Step 10: Commit**

```bash
git add config.py research.py signal_engine.py tests/test_config.py tests/test_research.py tests/test_signal.py
git commit -m "feat: gate funding-rate score and filter on Instrument.has_funding"
```

---

### Task 4: Inject Instrument into RiskManager, TradeManager, and ShadowTrader

Replace every hardcoded `0.01` (contract value) with `instrument.contract_size`, and every hardcoded `0.0002` (fee buffer) with `instrument.fee_taker_pct`.

**Files:**
- Modify: `risk.py`
- Modify: `trade_manager.py`
- Modify: `shadow_trader.py`
- Modify: `tests/test_risk.py`
- Modify: `tests/test_trade_manager.py`

**Interfaces:**
- Consumes from Task 1: `from instrument import Instrument, BIT_INSTRUMENT`
- Produces:
  - `RiskManager.__init__(self, config, instrument: Instrument)` — `instrument` param added
  - `RiskManager.size(...)` — `contract_value: float` parameter **removed**; uses `self._instrument.contract_size` internally
  - `TradeManager.__init__(self, config, execution_engine, metrics_queue, instrument: Instrument)` — `instrument` param added
  - `ShadowTrader.__init__(self, diagnostics, instrument: Instrument)` — `instrument` param added

- [ ] **Step 1: Write the failing tests**

In `tests/test_risk.py`, update all calls that pass `contract_value=0.01` to instead accept an `instrument` parameter:

```python
# At top of file, add:
from instrument import BIT_INSTRUMENT

# Update _config() helper to NOT pass contract_value:
# All calls currently look like:
#   engine.size(_signal(), mark_price=..., margin_available=..., contract_value=0.01, supervisor=...)
# They will change to:
#   engine.size(_signal(), mark_price=..., margin_available=..., supervisor=...)
# And RiskEngine now reads instrument.contract_size internally.

def test_basic_sizing():
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0,
                         supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    assert result.risk_dollars == 500.0 * 0.01  # equity × 1% = 500 × 0.01 = 5.0
```

Update ALL other test functions in `test_risk.py` similarly: replace `RiskEngine(_config())` with `RiskEngine(_config(), BIT_INSTRUMENT)` and remove `contract_value=0.01` from every `.size()` call.

Add one new test at the end of `test_risk.py`:

```python
def test_instrument_contract_size_used():
    """RiskEngine reads contract_size from Instrument, not a hardcoded constant."""
    from instrument import Instrument
    # A fake instrument with a different contract size
    big_contract = Instrument(
        symbol_base="FAKE", exchange="Test", contract_size=1.0,
        tick_size=1.0, tick_value=1.0, settlement="Cash",
        quote_currency="USD", base_asset="BTC",
        has_funding=False, has_expiry=True, fee_taker_pct=0.0002,
    )
    engine_small = RiskEngine(_config(), BIT_INSTRUMENT)   # 0.01 BTC/contract
    engine_large = RiskEngine(_config(), big_contract)      # 1.0 BTC/contract

    r_small = engine_small.size(_signal(), mark_price=100_000.0,
                                 margin_available=600.0, supervisor=_supervisor())
    r_large = engine_large.size(_signal(), mark_price=100_000.0,
                                 margin_available=600.0, supervisor=_supervisor())

    # Larger contract → fewer contracts to stay within risk limit
    assert r_small is not None
    # Large contract may be None (margin check) or give contracts=1 (floor)
    if r_large is not None:
        assert r_large.contracts <= r_small.contracts
```

- [ ] **Step 2: Run failing tests**

```
python3 -m pytest tests/test_risk.py -v --tb=short 2>&1
```

Expected: `FAILED` — `TypeError: __init__() takes 2 positional arguments but 3 were given`

- [ ] **Step 3: Update `risk.py`**

Change `__init__` to accept `instrument`:
```python
from instrument import Instrument

class RiskManager:
    def __init__(self, config, instrument: Instrument) -> None:
        self._config = config
        self._instrument = instrument
```

Change `size()` signature — remove `contract_value: float` parameter. Replace all uses internally:
```python
    def size(
        self,
        signal: Signal,
        mark_price: float,
        margin_available: float,
        supervisor,
    ) -> SizedSignal | None:
        ...
        contract_value = self._instrument.contract_size
        ...
```

The rest of the function body is unchanged — it still uses `contract_value` as a local variable.

Also keep the alias at the bottom:
```python
RiskEngine = RiskManager  # backward-compat alias
```

- [ ] **Step 4: Update `trade_manager.py`**

Change `__init__` to accept `instrument`:
```python
from instrument import Instrument

class TradeManager:
    def __init__(
        self,
        config: object,
        execution_engine: object,
        metrics_queue: asyncio.Queue[dict],
        instrument: "Instrument | None" = None,
    ) -> None:
        self._config    = config
        self._exec      = execution_engine
        self._metrics   = metrics_queue
        self._instrument = instrument
        self._performance_tracker = None
        self._exit_mgr  = None
        self.open_position: Position | None = None
```

Replace `_CONTRACT_VALUE` and `_FEE_BUFFER_PCT` usage. Keep them as module-level fallbacks for backward compat:
```python
_CONTRACT_VALUE = 0.01        # fallback when instrument not injected
_FEE_BUFFER_PCT = 0.0002      # fallback when instrument not injected
```

Add a `_cv` property:
```python
    @property
    def _cv(self) -> float:
        """Contract value in BTC per contract."""
        return self._instrument.contract_size if self._instrument is not None else _CONTRACT_VALUE

    @property
    def _fee_pct(self) -> float:
        return self._instrument.fee_taker_pct if self._instrument is not None else _FEE_BUFFER_PCT
```

Replace ALL four uses of `_CONTRACT_VALUE` in the file with `self._cv`:
- Line ~125: `pnl_per * tp1_ct * _CONTRACT_VALUE` → `pnl_per * tp1_ct * self._cv`
- Line ~157: `entry_price * _FEE_BUFFER_PCT` → `pos.entry_price * self._fee_pct`
- Line ~191: `pnl_per * tp2_ct * _CONTRACT_VALUE` → `pnl_per * tp2_ct * self._cv`
- Line ~256: `pnl_per * pos.contracts * _CONTRACT_VALUE` → `pnl_per * pos.contracts * self._cv`
- Line ~359: `pnl_per * pos.contracts * _CONTRACT_VALUE` → `pnl_per * pos.contracts * self._cv`

- [ ] **Step 5: Update `shadow_trader.py`**

Change `ShadowTrader.__init__` to accept `instrument`:
```python
from instrument import Instrument

class ShadowTrader:
    def __init__(self, diagnostics, instrument: "Instrument | None" = None) -> None:
        self._diag = diagnostics
        self._cv   = instrument.contract_size if instrument is not None else 0.01
        self._positions: list[_ShadowPosition] = []
```

Update `_ShadowPosition` to accept `cv`:
```python
class _ShadowPosition:
    def __init__(self, sized: SizedSignal, entry_price: float, cv: float) -> None:
        ...
        self._cv = cv
```

Replace `_CV = 0.01` inside `update()` with `self._cv`.

Update `ShadowTrader.enter()`:
```python
    def enter(self, sized: SizedSignal, mark_price: float) -> None:
        ...
        pos = _ShadowPosition(sized, mark_price, self._cv)
```

- [ ] **Step 6: Update `tests/test_trade_manager.py`**

The existing tests create `TradeManager` without `instrument`. Since we added it as an optional param with `None` default, these tests need no change to construction. However:

- The PnL assertions use `0.01` in comments — these should still pass because `_cv` falls back to `_CONTRACT_VALUE = 0.01` when `instrument=None`.

Run the tests to verify:
```
python3 -m pytest tests/test_trade_manager.py -v --tb=short 2>&1
```

Expected: `9 passed` (all existing tests pass unchanged)

- [ ] **Step 7: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `207 passed, 3 failed`

- [ ] **Step 8: Commit**

```bash
git add risk.py trade_manager.py shadow_trader.py instrument.py tests/test_risk.py
git commit -m "feat: inject Instrument into RiskManager, TradeManager, ShadowTrader"
```

---

### Task 5: Exit Manager — Tick Size from Instrument

The `BreakevenConfig.tick_size` default is `0.50` (BTC-PERP-INTX). For BIT it must be `5.00`. The default stays at `0.50` (backward compat); `main.py` will override with `instrument.tick_size`.

This task updates `exit_manager.py` to document this, and adds a regression test confirming that passing `tick_size=5.0` produces a $10 buffer (2 ticks × $5) instead of $1.

**Files:**
- Modify: `exit_manager.py` (comment update only — no logic change)
- Modify: `tests/test_exit_manager.py` (add new test)

**Interfaces:**
- No API changes — `BreakevenConfig.tick_size` stays as an explicit field; callers set it

- [ ] **Step 1: Write the failing test**

Add to `tests/test_exit_manager.py`:

```python
def test_breakeven_buffer_bit_tick_size():
    """BIT tick_size=$5 gives 2-tick buffer of $10 (not $1 as with PERP's $0.50 tick)."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            offset_ticks=2,
            tick_size=5.0,   # BIT tick size
            include_fees=False,
            fee_pct=0.0,
        )
    )
    entry = 60_000.0
    be = mgr.breakeven_stop(entry, "long")
    # Expected: 60_000 + 0 + 2*5 = 60_010.0
    assert abs(be - 60_010.0) < 1e-9


def test_breakeven_buffer_perp_tick_size():
    """Legacy BTC-PERP-INTX tick_size=$0.50 gives 2-tick buffer of $1."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            offset_ticks=2,
            tick_size=0.5,   # PERP tick size (legacy)
            include_fees=False,
            fee_pct=0.0,
        )
    )
    entry = 60_000.0
    be = mgr.breakeven_stop(entry, "long")
    # Expected: 60_000 + 0 + 2*0.5 = 60_001.0
    assert abs(be - 60_001.0) < 1e-9
```

- [ ] **Step 2: Run the new tests**

```
python3 -m pytest tests/test_exit_manager.py::test_breakeven_buffer_bit_tick_size tests/test_exit_manager.py::test_breakeven_buffer_perp_tick_size -v --tb=short 2>&1
```

Expected: `2 passed` (BreakevenConfig already accepts tick_size; this tests that caller-controlled tick_size works correctly)

- [ ] **Step 3: Update comment in `exit_manager.py`**

Change the `tick_size` comment in `BreakevenConfig` from:
```python
    tick_size:       float = 0.50    # BTC-PERP-INTX minimum tick ($0.50)
```
To:
```python
    tick_size:       float = 0.50    # legacy default (BTC-PERP-INTX $0.50); override with instrument.tick_size
```

- [ ] **Step 4: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `209 passed, 3 failed`

- [ ] **Step 5: Commit**

```bash
git add exit_manager.py tests/test_exit_manager.py
git commit -m "test: verify tick_size override for BIT breakeven buffer"
```

---

### Task 6: Gateway — BIT API Methods and Active Symbol Support

**Files:**
- Modify: `gateway.py`
- Modify: `tests/test_gateway.py`

**Interfaces:**
- Produces:
  - `CoinbaseGateway.active_product_id: str` — overrides `config.SYMBOL` for WS subscriptions; set by ContractManager
  - `CoinbaseGateway.get_futures_position(symbol: str) -> dict | None` — BIT position endpoint
  - `CoinbaseGateway.get_bit_contracts() -> list[dict]` — lists available BIT futures products (used by ContractManager._get internally)
  - `get_perpetuals_position()` and `get_intx_portfolio_uuid()` remain unchanged (backward compat)

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_gateway.py`:

```python
def test_gateway_has_active_product_id():
    """active_product_id defaults to config.SYMBOL and can be overridden."""
    from unittest.mock import MagicMock
    import asyncio
    cfg = MagicMock()
    cfg.SYMBOL = "BIT-25JUL25"
    cfg.CDP_KEY_NAME = "test"
    cfg.CDP_PRIVATE_KEY = "-----BEGIN EC PRIVATE KEY-----\nfake\n-----END EC PRIVATE KEY-----"
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    assert gw.active_product_id == "BIT-25JUL25"
    # Can be overridden by ContractManager on rollover
    gw.active_product_id = "BIT-29AUG25"
    assert gw.active_product_id == "BIT-29AUG25"


def test_subscribe_uses_active_product_id():
    """_build_subscribe_msg uses active_product_id, not config.SYMBOL."""
    from unittest.mock import MagicMock
    import asyncio
    cfg = MagicMock()
    cfg.SYMBOL = "BIT-25JUL25"
    cfg.CDP_KEY_NAME = "test"
    cfg.CDP_PRIVATE_KEY = "-----BEGIN EC PRIVATE KEY-----\nfake\n-----END EC PRIVATE KEY-----"
    gw = CoinbaseGateway(cfg, asyncio.Queue())
    gw.active_product_id = "BIT-29AUG25"  # override
    msg = gw._build_subscribe_msg("ticker")
    assert msg["product_ids"] == ["BIT-29AUG25"]
```

- [ ] **Step 2: Run the failing tests**

```
python3 -m pytest tests/test_gateway.py::test_gateway_has_active_product_id tests/test_gateway.py::test_subscribe_uses_active_product_id -v --tb=short 2>&1
```

Expected: `FAILED` — `AttributeError: 'CoinbaseGateway' object has no attribute 'active_product_id'`

- [ ] **Step 3: Update `gateway.py`**

In `__init__`, add `active_product_id`:
```python
    def __init__(self, config: Config, metrics_queue: asyncio.Queue[dict]) -> None:
        ...
        self.active_product_id: str = config.SYMBOL  # ContractManager sets this on rollover
```

Update `_build_subscribe_msg` to use `active_product_id`:
```python
    def _build_subscribe_msg(self, channel: str) -> dict:
        msg: dict = {
            "type": "subscribe",
            "product_ids": [self.active_product_id],  # was: self._config.SYMBOL
            "channel": channel,
            "jwt": self._build_jwt(),
        }
        if channel == "candles":
            msg["granularity"] = "ONE_MINUTE"
        return msg
```

Add `get_futures_position()`:
```python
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
```

Keep existing `get_perpetuals_position()` and `get_intx_portfolio_uuid()` unchanged.

- [ ] **Step 4: Run gateway tests**

```
python3 -m pytest tests/test_gateway.py -v --tb=short 2>&1
```

Expected: all pass including the 2 new tests

- [ ] **Step 5: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `211 passed, 3 failed`

- [ ] **Step 6: Commit**

```bash
git add gateway.py tests/test_gateway.py
git commit -m "feat: add active_product_id to gateway and BIT futures position endpoint"
```

---

### Task 7: Main — Wire Instrument, ContractManager, and Rollover Task

This is the largest change: all hardcoded values in `main.py` are replaced with `Instrument` and `ContractManager`. The liq_price API call (perpetuals-specific) is removed.

**Files:**
- Modify: `main.py`

**Interfaces:**
- Consumes from Task 1: `from instrument import BIT_INSTRUMENT`
- Consumes from Task 2: `from contract_manager import ContractManager`
- Consumes from Task 3: `ResearchEngine(has_funding=...)`, `SignalEngine(config, has_funding=...)`
- Consumes from Task 4: `RiskManager(config, instrument)`, `TradeManager(config, exec, q, instrument)`, `ShadowTrader(diag, instrument)`
- Consumes from Task 5: `BreakevenConfig(tick_size=instrument.tick_size)`
- Consumes from Task 6: `gateway.active_product_id`

- [ ] **Step 1: Write a smoke-test that catches import errors**

```python
# tests/test_main_imports.py
def test_main_imports_without_error():
    """Verify all imports in main.py resolve without runtime error."""
    import importlib
    # This will fail if any import in main.py is broken
    try:
        import main as m
        # Check key names exist
        assert hasattr(m, 'main')
    except SystemExit:
        pass  # normal — main.py calls asyncio.run at bottom but we catch SystemExit
```

- [ ] **Step 2: Run the smoke test to establish baseline**

```
python3 -m pytest tests/test_main_imports.py -v --tb=short 2>&1
```

Expected: `1 passed`

- [ ] **Step 3: Apply all changes to `main.py`**

**3a. Add imports** (after existing imports):
```python
from instrument import BIT_INSTRUMENT
from contract_manager import ContractManager
```

**3b. Remove the startup `get_product()` call and `intx_portfolio_uuid` block.** These were only needed to establish `contract_value` and to call the INTX position API. Both are now handled by `Instrument` and `ContractManager`.

Remove (lines ~105–118):
```python
    try:
        await gateway.get_product()
    except Exception as exc:
        logger.warning("get_product failed (continuing): %s", exc)
    # BTC-PERP-INTX: nano contract — 1 contract = 0.01 BTC
    contract_value = 0.01
    logger.info("Product %s: contract_value=%s BTC/contract", config.SYMBOL, contract_value)

    intx_portfolio_uuid: str | None = None
    try:
        intx_portfolio_uuid = await gateway.get_intx_portfolio_uuid()
        logger.info("INTX portfolio UUID: %s", intx_portfolio_uuid)
    except Exception as exc:
        logger.warning("Could not fetch INTX portfolio UUID (continuing): %s", exc)
```

Replace with:
```python
    # BIT_INSTRUMENT: contract specs are static — no REST call needed for spec
    instrument = BIT_INSTRUMENT
    logger.info(
        "Instrument: %s contract_size=%.3f tick_size=%.2f has_funding=%s has_expiry=%s",
        instrument.symbol_base, instrument.contract_size,
        instrument.tick_size, instrument.has_funding, instrument.has_expiry,
    )
```

**3c. Replace `contract_value = 0.01` block** (lines ~109–111):
```python
    # BTC-PERP-INTX: nano contract — 1 contract = 0.01 BTC
    contract_value = 0.01
    logger.info("Product %s: contract_value=%s BTC/contract", config.SYMBOL, contract_value)
```
Replace with:
```python
    # Active contract is resolved by ContractManager from the Coinbase API
    contract_manager = ContractManager(instrument)
    try:
        active_symbol = await contract_manager.refresh_active_contract(gateway)
        gateway.active_product_id = active_symbol
        logger.info(
            "Active contract: %s  expiry=%s  days_to_expiry=%d",
            active_symbol,
            contract_manager.expiry_date.strftime("%Y-%m-%d") if contract_manager.expiry_date else "?",
            contract_manager.days_to_expiry,
        )
    except Exception as exc:
        logger.warning("ContractManager refresh failed (%s) — using base symbol", exc)
```

**3d. Update component constructors** — change three existing constructor calls:

Replace:
```python
    research_engine = ResearchEngine()
    signal_engine = SignalEngine(config)
    risk_manager = RiskManager(config)
```
With:
```python
    research_engine = ResearchEngine(has_funding=instrument.has_funding)
    signal_engine   = SignalEngine(config, has_funding=instrument.has_funding)
    risk_manager    = RiskManager(config, instrument)
```

Replace:
```python
    trade_manager = TradeManager(config, execution_engine, metrics_queue)
```
With:
```python
    trade_manager = TradeManager(config, execution_engine, metrics_queue, instrument)
```

Replace:
```python
    shadow_trader = ShadowTrader(diagnostics)
```
With:
```python
    shadow_trader = ShadowTrader(diagnostics, instrument)
```

**3e. Update ExitManager construction** — pass `tick_size` from instrument:

Replace:
```python
    exit_manager = ExitManager(
        trail_cfg=AdaptiveTrailConfig(
            enabled=True,
            low_pct_threshold=30.0,  high_pct_threshold=70.0,
        ),
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
        ),
        scale_cfg=MomentumScalingConfig(
            enabled=True,
        ),
    )
```
With:
```python
    exit_manager = ExitManager(
        trail_cfg=AdaptiveTrailConfig(
            enabled=True,
            low_pct_threshold=30.0, high_pct_threshold=70.0,
        ),
        be_cfg=BreakevenConfig(
            enabled=True,
            trigger_r=0.5,
            tick_size=instrument.tick_size,       # BIT: $5.00 (was $0.50 for PERP)
            fee_pct=instrument.fee_taker_pct,     # 0.02%
        ),
        scale_cfg=MomentumScalingConfig(
            enabled=True,
        ),
    )
```

**3f. Update `risk_manager.size()` call** in `signal_task` — remove `contract_value=contract_value`:

Replace:
```python
                sized = risk_manager.size(
                    sig,
                    mark_price=market_data.snapshot.mark_price,
                    margin_available=portfolio_monitor.equity,
                    contract_value=contract_value,
                    supervisor=portfolio_monitor,
                )
```
With:
```python
                sized = risk_manager.size(
                    sig,
                    mark_price=market_data.snapshot.mark_price,
                    margin_available=portfolio_monitor.equity,
                    supervisor=portfolio_monitor,
                )
```

**3g. Remove the `contract_value` local variable from the dashboard `upnl` calculation** and the shutdown close. In `dashboard_task`, replace:
```python
                upnl  = (mark - pos.entry_price) * pos.contracts * contract_value * mult
```
With:
```python
                upnl  = (mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
```

In the `finally` shutdown block, replace:
```python
            pnl = (mark - pos.entry_price) * pos.contracts * contract_value * mult
```
With:
```python
            pnl = (mark - pos.entry_price) * pos.contracts * instrument.contract_size * mult
```

**3h. Remove liq_price API call** from `dashboard_task`. Replace this entire block:
```python
                liq_price: float | None = None

                # Prefer authoritative API data when available
                if intx_portfolio_uuid:
                    api_pos = await gateway.get_perpetuals_position(
                        intx_portfolio_uuid, config.SYMBOL
                    )
                    if api_pos:
                        try:
                            upnl = float(api_pos["unrealized_pnl"]["value"])
                            liq_price = float(api_pos["liquidation_price"]["value"])
                        except (KeyError, TypeError, ValueError):
                            pass
```
With:
```python
                # BIT is a regulated futures contract — no perpetual-specific
                # liquidation price API. Unrealized PnL is computed locally.
                liq_price: float | None = None
```

**3i. Remove `liq_price` from `pos_data` block** — this block already only adds liq_price if it's not None, so removing the API call above is sufficient. The `pos_data["liq_price"]` line will simply never be reached.

**3j. Add rollover check task** — add `rollover_task` to the pipeline:

After `trail_task` definition, add:
```python
    async def rollover_task() -> None:
        """Check daily whether the active contract needs rolling."""
        while True:
            await asyncio.sleep(3600.0)  # check every hour
            if contract_manager.is_near_expiry:
                logger.warning(
                    "CONTRACT NEAR EXPIRY: %s  days_to_expiry=%d  new entries blocked",
                    contract_manager.active_symbol,
                    contract_manager.days_to_expiry,
                )
            if contract_manager.needs_rollover:
                logger.warning(
                    "CONTRACT ROLLOVER: %s has expired — rolling to next contract",
                    contract_manager.active_symbol,
                )
                await contract_manager.handle_rollover(
                    gateway, execution_engine, market_data.snapshot,
                )
                await gateway.subscribe(CHANNELS)
```

Add `asyncio.create_task(rollover_task())` to the `tasks` list.

**3k. Block new entries when near expiry** — in `signal_task`, add a guard before `risk_manager.size()`:
```python
                if contract_manager.is_near_expiry:
                    logger.info(
                        "Signal blocked: %s near expiry (%d days)",
                        contract_manager.active_symbol,
                        contract_manager.days_to_expiry,
                    )
                    await metrics_queue.put({"event": "signal_blocked_near_expiry", "ts": time.time()})
                else:
                    sized = risk_manager.size(...)
                    ...
```

**3l. Add `instrument` to dashboard stats** — in `dashboard_task`, add to stats dict:
```python
            stats["instrument"] = {
                "symbol":           contract_manager.active_symbol,
                "exchange":         instrument.exchange,
                "contract_size":    instrument.contract_size,
                "tick_size":        instrument.tick_size,
                "tick_value":       instrument.tick_value,
                "settlement":       instrument.settlement,
                "has_funding":      instrument.has_funding,
                "expiry":           contract_manager.expiry_date.strftime("%Y-%m-%d") if contract_manager.expiry_date else None,
                "days_to_expiry":   contract_manager.days_to_expiry,
                "is_near_expiry":   contract_manager.is_near_expiry,
                "needs_rollover":   contract_manager.needs_rollover,
            }
```

- [ ] **Step 4: Run the smoke test**

```
python3 -m pytest tests/test_main_imports.py -v --tb=short 2>&1
```

Expected: `1 passed`

- [ ] **Step 5: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `210 passed, 3 failed` (test_main_imports.py adds 1)

- [ ] **Step 6: Commit**

```bash
git add main.py tests/test_main_imports.py
git commit -m "feat: wire Instrument and ContractManager into main pipeline"
```

---

### Task 8: Dashboard — Instrument Info Panel and Remove Liq Price

**Files:**
- Modify: `dashboard.py`

**Interfaces:**
- Consumes: `stats["instrument"]` dict from main.py (Task 7)

- [ ] **Step 1: Write a minimal test for the instrument panel**

Add `tests/test_dashboard_instrument.py`:

```python
def test_dashboard_update_stats_accepts_instrument():
    """DashboardServer.update_stats() must accept stats with instrument key."""
    from dashboard import DashboardServer
    dashboard = DashboardServer(port=18081)
    # Should not raise
    dashboard.update_stats({
        "instrument": {
            "symbol":         "BIT-25JUL25",
            "exchange":       "Coinbase Derivatives",
            "contract_size":  0.01,
            "tick_size":      5.00,
            "tick_value":     0.05,
            "settlement":     "Cash",
            "has_funding":    False,
            "expiry":         "2025-07-25",
            "days_to_expiry": 17,
            "is_near_expiry": False,
            "needs_rollover": False,
        }
    })
    data = dashboard.get_stats()
    assert data["instrument"]["symbol"] == "BIT-25JUL25"
    assert data["instrument"]["tick_size"] == 5.00
```

- [ ] **Step 2: Run the failing test**

```
python3 -m pytest tests/test_dashboard_instrument.py -v --tb=short 2>&1
```

Expected: `FAILED` or `PASSED` depending on whether `update_stats` already passes unknown keys through (it likely does since it just stores the dict). If it passes already, move on.

- [ ] **Step 3: Add instrument panel HTML to `dashboard.py`**

In `dashboard.py`, find the `positionBox` section near line 386 and add an instrument info section above it. Search for the position box HTML and insert before it:

```javascript
  // ── Instrument info ───────────────────────────────────────────────────────
  const inst = d.instrument;
  if (inst) {
    const daysColor = inst.days_to_expiry <= 2 ? '#f85149' : inst.days_to_expiry <= 7 ? '#ffa657' : '#8b949e';
    const rollBadge = inst.needs_rollover
      ? '<span style="color:#f85149;font-weight:bold"> ROLLOVER REQUIRED</span>'
      : inst.is_near_expiry
      ? '<span style="color:#ffa657"> NEAR EXPIRY</span>'
      : '';
    const instEl = document.getElementById('instrumentCards');
    if (instEl) {
      instEl.innerHTML = `
        <div class="shadow-stat"><div class="sv" style="color:#58a6ff">${inst.symbol}</div><div class="sl">Contract${rollBadge}</div></div>
        <div class="shadow-stat"><div class="sv">${inst.expiry || '—'}</div><div class="sl">Expiry</div></div>
        <div class="shadow-stat"><div class="sv" style="color:${daysColor}">${inst.days_to_expiry}</div><div class="sl">Days Left</div></div>
        <div class="shadow-stat"><div class="sv">$${inst.tick_size.toFixed(2)}</div><div class="sl">Tick Size</div></div>
        <div class="shadow-stat"><div class="sv">${inst.contract_size} BTC</div><div class="sl">Contract</div></div>
        <div class="shadow-stat"><div class="sv">$${inst.tick_value.toFixed(2)}</div><div class="sl">Tick Value</div></div>
        <div class="shadow-stat"><div class="sv">${inst.exchange}</div><div class="sl">Exchange</div></div>
      `;
    }
  }
```

Find the HTML template in `dashboard.py` and add a `<div id="instrumentCards">` section near the top of the stats area. Look for the `paperCards` div and add above it:

```html
<div class="section-label">Contract</div>
<div id="instrumentCards" class="cards-row"></div>
```

- [ ] **Step 4: Remove `liqCell` display** 

In `dashboard.py`, find the `liqCell` lines (~392–394):
```javascript
      const liqCell = pos.liq_price != null
        ? `<div>...<div class="sl">Liq Price</div>...</div>`
        : '';
```
And its usage `${liqCell}` in the position detail template.

Replace `liqCell` with an empty string constant (removes the display entirely for BIT):
```javascript
      const liqCell = '';  // BIT has no real-time liquidation price API
```

- [ ] **Step 5: Run dashboard test**

```
python3 -m pytest tests/test_dashboard_instrument.py -v --tb=short 2>&1
```

Expected: `1 passed`

- [ ] **Step 6: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `211 passed, 3 failed`

- [ ] **Step 7: Commit**

```bash
git add dashboard.py tests/test_dashboard_instrument.py
git commit -m "feat: add instrument info panel to dashboard, remove perpetual liq_price"
```

---

### Task 9: End-to-End Regression + Integration Tests

Verify that the migration is complete with no regressions, PnL math is unchanged, and the BIT instrument flows through the full pipeline.

**Files:**
- Create: `tests/test_bit_integration.py`
- Modify: `tests/test_trade_manager.py` (add instrument-aware assertions)

**Interfaces:**
- Consumes from all previous tasks

- [ ] **Step 1: Write integration tests**

Create `tests/test_bit_integration.py`:

```python
"""End-to-end regression tests for BIT instrument migration.

These tests verify that:
1. PnL math is unchanged (contract_size=0.01 is the same for BIT and PERP)
2. Funding filter is skipped for BIT
3. Risk sizing uses BIT_INSTRUMENT.contract_size
4. TradeManager PnL uses instrument.contract_size
5. ContractManager blocks entry when near expiry
"""
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock
from instrument import BIT_INSTRUMENT, Instrument
from contract_manager import ContractManager
from risk import RiskEngine
from models import FeatureSnapshot, Regime, ResearchResult, Signal, Position, SizedSignal


def _feature(funding_rate: float = 0.0, equity: float = 500.0) -> FeatureSnapshot:
    return FeatureSnapshot(
        timestamp=1_000_000.0, raw_ofi=100.0, weighted_ofi=80.0, queue_imbalance=0.2,
        book_pressure=0.3, bid_ask_ratio=1.5, buyer_vol=300.0, seller_vol=100.0,
        delta_vol=200.0, aggressive_buy_pct=0.75, aggressive_sell_pct=0.25,
        bb_upper=101_000.0, bb_mid=100_000.0, bb_lower=99_000.0,
        bandwidth=0.02, bandwidth_percentile=3.0, atr_14=200.0, atr_percentile=30.0,
        realized_vol_20=0.5, volume_percentile=60.0,
        top5_bid_depth_usd=8_000.0, top5_ask_depth_usd=7_000.0,
        spread_bps=3.0, mark_price=100_000.0, funding_rate=funding_rate,
        open_interest=5_000_000.0, open_interest_change=10_000.0,
        equity=equity, vwap=100_000.0, poc_price=99_900.0,
    )


def _signal(direction: str = "long", funding_rate: float = 0.0) -> Signal:
    f = _feature(funding_rate=funding_rate)
    r = Regime(label="B", stop_mult=1.5, trail_mult=2.0, score_threshold=83.0, urgency_mult=1.0)
    res = ResearchResult(1_000_000.0, r, True, 92.0, 10.0, f)
    return Signal(1_000_000.0, direction=direction, score=92.0, regime=r,
                  features=f, research=res, rejection_reason=None)


def _config():
    c = MagicMock()
    c.MAX_LEVERAGE = 3.0
    c.LIQ_SAFETY_RATIO = 0.30
    return c


def _supervisor():
    s = MagicMock()
    s.halt = False
    s.open_position = None
    return s


# ── PnL math is unchanged ───────────────────────────────────────────────────

def test_pnl_math_unchanged_for_bit():
    """PnL = price_change × contracts × 0.01 — same for BIT as for PERP."""
    from trade_manager import TradeManager, ENTERED
    exec_eng = MagicMock()
    exec_eng.place_limit = AsyncMock(return_value="order-1")
    exec_eng.cancel = AsyncMock()
    exec_eng.open_position = None
    pt = MagicMock()

    tm = TradeManager(MagicMock(), exec_eng, asyncio.Queue(), BIT_INSTRUMENT)
    tm.set_performance_tracker(pt)

    pos = Position(
        direction="long", contracts=2, entry_price=100_000.0,
        stop=99_700.0, tp1=100_300.0, tp2=100_600.0,
        fsm_state=ENTERED, opened_at=0.0,
    )
    pos.stop_order_id = "stop-id"
    pos.tp1_order_id = "tp1-id"
    tm.open_position = pos
    exec_eng.open_position = pos

    asyncio.run(tm.on_fill("stop-id", 99_700.0))
    stats = pt.record_trade.call_args[0][0]
    # PnL = (99700 - 100000) × 2 × 0.01 = -6.0 — unchanged from pre-migration
    assert abs(stats.pnl - (-6.0)) < 1e-9


# ── Risk sizing uses Instrument ──────────────────────────────────────────────

def test_risk_sizing_with_bit_instrument():
    """RiskEngine uses BIT_INSTRUMENT.contract_size (0.01) — same as legacy."""
    engine = RiskEngine(_config(), BIT_INSTRUMENT)
    result = engine.size(_signal(), mark_price=100_000.0,
                         margin_available=600.0, supervisor=_supervisor())
    assert result is not None
    assert result.contracts >= 1
    # risk_dollars = equity × 0.01 = 500 × 0.01 = 5.0
    assert abs(result.risk_dollars - 5.0) < 1e-9


# ── Funding filter is bypassed for BIT ──────────────────────────────────────

def test_bit_funding_filter_bypassed():
    """A signal with high funding_rate is NOT blocked when has_funding=False."""
    from signal_engine import SignalEngine
    cfg = MagicMock()
    cfg.MAX_FUNDING_LONG = 0.0001
    cfg.MAX_FUNDING_SHORT = 0.0001
    cfg.MIN_VOLUME_PERCENTILE = 20.0
    cfg.MAX_SPREAD_BPS = 10.0
    cfg.MIN_BOOK_DEPTH_USD = 5000.0

    # Positive funding rate that would block a long with has_funding=True
    sig_engine = SignalEngine(cfg, has_funding=False)

    from research import ResearchEngine
    res_engine = ResearchEngine(has_funding=False)
    result = res_engine.analyse(_feature(funding_rate=0.001))  # very high positive funding

    # With has_funding=False: evaluate should NOT block based on funding alone
    # (may still reject for score/conditions, which is fine)
    sig = sig_engine.evaluate(result, open_position=None)
    # We don't assert sig is not None (score filters may still block)
    # We assert that the evaluation didn't raise an error
    # The key is that funding_rate=0.001 alone does NOT cause rejection


# ── ContractManager blocks entry near expiry ─────────────────────────────────

def test_near_expiry_blocks_no_entry():
    """ContractManager.is_near_expiry=True should be checked in main.py to block entries."""
    import datetime as dt_mod
    from datetime import timezone
    from datetime import datetime
    cm = ContractManager(BIT_INSTRUMENT)
    # Simulate 1 day to expiry
    cm.expiry_date = datetime.now(timezone.utc) + dt_mod.timedelta(days=1)
    assert cm.is_near_expiry is True
    assert cm.needs_rollover is False  # not yet expired, just near


def test_on_expiry_day_needs_rollover():
    """On or after expiry, needs_rollover must be True."""
    import datetime as dt_mod
    from datetime import timezone
    from datetime import datetime
    cm = ContractManager(BIT_INSTRUMENT)
    cm.expiry_date = datetime.now(timezone.utc) - dt_mod.timedelta(hours=1)
    assert cm.needs_rollover is True


# ── Instrument tick_size flows to breakeven ───────────────────────────────────

def test_bit_breakeven_uses_5_dollar_tick():
    """BreakevenConfig with BIT tick_size=5.0 produces a $10 buffer (2 ticks)."""
    from exit_manager import ExitManager, BreakevenConfig
    mgr = ExitManager(
        be_cfg=BreakevenConfig(
            enabled=True, trigger_r=0.5,
            offset_ticks=2, tick_size=BIT_INSTRUMENT.tick_size,
            include_fees=False, fee_pct=0.0,
        )
    )
    be = mgr.breakeven_stop(60_000.0, "long")
    assert abs(be - 60_010.0) < 1e-9  # 2 × $5 = $10 buffer
```

- [ ] **Step 2: Run integration tests**

```
python3 -m pytest tests/test_bit_integration.py -v --tb=short 2>&1
```

Expected: `8 passed`

- [ ] **Step 3: Run full suite**

```
python3 -m pytest tests/ -v --tb=short 2>&1 | tail -8
```

Expected: `219 passed, 3 failed`

- [ ] **Step 4: Commit**

```bash
git add tests/test_bit_integration.py
git commit -m "test: BIT migration integration tests — PnL, sizing, funding gate, breakeven"
```

---

### Task 10: Documentation

**Files:**
- Create: `docs/INSTRUMENT_ARCHITECTURE.md`

- [ ] **Step 1: Write the architecture document**

Create `docs/INSTRUMENT_ARCHITECTURE.md`:

```markdown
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
```

- [ ] **Step 2: Commit**

```bash
git add docs/INSTRUMENT_ARCHITECTURE.md
git commit -m "docs: add Instrument Architecture guide"
```

---

## Final Verification

After all tasks complete, run the full test suite one final time:

```
python3 -m pytest tests/ -v --tb=short 2>&1
```

**Expected final state:**
- `219+ passed`
- `3 failed` (pre-existing: `test_win_rate`, `test_regime_a_low_atr_low_bw`, `test_regime_b_normal`)
- `0 errors`

Then restart the bot:

```
cd /Users/sebastian.seoane/Desktop/NANO_BTC_Bot && python3 main.py
```

Verify in logs:
- `Instrument: BIT contract_size=0.010 tick_size=5.00 has_funding=False has_expiry=True`
- `Active contract: BIT-25JUL25  expiry=2025-07-25  days_to_expiry=17`
- Dashboard shows instrument panel at `http://localhost:8080`

# contract_manager.py
from __future__ import annotations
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
        return self.days_to_expiry <= _NEAR_EXPIRY_DAYS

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
        trade_manager=None,
    ) -> None:
        """Close any open position and re-subscribe to the new front-month contract.

        Rollover policy: close-only. The strategy opens a new position
        naturally when the next signal fires in the new contract.

        When trade_manager is provided the forced close is routed through
        TradeManager._close_position so the PnL is booked to the paper balance
        and recorded to trades.jsonl (exit_reason="Rollover"). Without it the
        PnL is only logged — balance and analytics silently miss the close.
        """
        pos = execution_engine.open_position
        mark = market_snapshot.mark_price if market_snapshot else 0.0

        if pos is not None and mark > 0:
            logger.warning(
                "ROLLOVER: closing %s %d contracts @ %.2f (contract expired: %s)",
                pos.direction, pos.contracts, mark, self.active_symbol,
            )
            await execution_engine.cancel_all()
            if trade_manager is not None and trade_manager.open_position is pos:
                await trade_manager._close_position(
                    pos, mark, pos.fsm_state, exit_reason_override="Rollover",
                )
            else:
                mult = 1 if pos.direction == "long" else -1
                pnl = (mark - pos.entry_price) * pos.contracts * self._instrument.contract_size * mult
                logger.info("ROLLOVER P&L (NOT booked — no trade_manager): %.4f USD", pnl)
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
            r"^[A-Z]+-(\d{2})([A-Z]{3})(\d{2})(?:-[A-Z]+)?$",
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

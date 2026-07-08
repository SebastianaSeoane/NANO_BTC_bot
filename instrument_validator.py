# instrument_validator.py
from __future__ import annotations
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from instrument import Instrument

logger = logging.getLogger(__name__)

_SEPARATOR = "-" * 56


@dataclass
class ValidationResult:
    passed: bool
    report: str
    active_symbol: str | None = None


class InstrumentValidator:
    """Validates the active BIT futures contract on startup.

    Checks connectivity, contract existence, product status, and that key
    spec fields match the compiled-in Instrument constants. Refuses to trade
    if any check fails.
    """

    def __init__(self, instrument: Instrument, gateway: object) -> None:
        self._instrument = instrument
        self._gateway = gateway

    async def validate(self) -> ValidationResult:
        checks: list[tuple[str, bool, str]] = []  # (name, passed, detail)

        # 1. Exchange connectivity
        connected = getattr(self._gateway, "connected", False)
        checks.append(("connectivity", connected, "WebSocket connected" if connected else "WebSocket not connected"))

        # 2. Contract discovery
        active_product: dict | None = None
        active_symbol: str | None = None
        expiry_str: str | None = None
        trading_enabled = False
        try:
            products: list[dict] = await self._gateway.get_bit_contracts()
            if products:
                # Pick the front-month (earliest expiry)
                def _expiry(p: dict) -> str:
                    return (p.get("future_product_details") or {}).get("contract_expiry", "9999")
                active_product = min(products, key=_expiry)
                active_symbol = active_product.get("product_id")
                checks.append(("active_contract", bool(active_symbol), active_symbol or "not found"))

                # 3. Trading status
                disabled = active_product.get("trading_disabled", False)
                cancel_only = active_product.get("cancel_only", False)
                is_disabled = active_product.get("is_disabled", False)
                trading_enabled = not disabled and not cancel_only and not is_disabled
                status_detail = "YES" if trading_enabled else f"BLOCKED (trading_disabled={disabled} cancel_only={cancel_only})"
                checks.append(("trading_enabled", trading_enabled, status_detail))

                # 4. Expiry date (informational — ContractManager owns front-month selection)
                details = active_product.get("future_product_details") or {}
                expiry_raw = details.get("contract_expiry", "")
                if expiry_raw:
                    try:
                        expiry_dt = datetime.fromisoformat(expiry_raw.replace("Z", "+00:00"))
                        expiry_str = expiry_dt.strftime("%Y-%m-%d")
                        days_left = (expiry_dt - datetime.now(timezone.utc)).days
                        if days_left < 0:
                            logger.warning(
                                "Contract %s expired %d day(s) ago — ContractManager should refresh",
                                active_symbol, -days_left,
                            )
                        # Not added to checks — expiry management is ContractManager's job
                    except ValueError:
                        logger.warning("Unparseable contract_expiry: %s", expiry_raw)

                # 5. Contract size spec check (if returned by API)
                api_size_str = details.get("contract_size", "")
                if api_size_str:
                    try:
                        api_size = float(api_size_str)
                        size_ok = abs(api_size - self._instrument.contract_size) < 1e-9
                        checks.append(("contract_size", size_ok, f"API={api_size} expected={self._instrument.contract_size}"))
                    except ValueError:
                        checks.append(("contract_size", False, f"API returned non-numeric: {api_size_str}"))
                else:
                    # API didn't return size — trust compiled constant
                    checks.append(("contract_size", True, f"{self._instrument.contract_size} BTC (compiled constant)"))
            else:
                checks.append(("active_contract", False, "no BIT contracts returned by API"))
        except Exception as exc:
            checks.append(("active_contract", False, f"API error: {exc}"))

        overall = all(ok for _, ok, _ in checks)

        # Build report
        lines = [
            _SEPARATOR,
            "Instrument Validation",
            _SEPARATOR,
            f"Contract ............ {active_symbol or '?'}",
            f"Exchange ............ {self._instrument.exchange}",
            f"Contract Size ....... {self._instrument.contract_size} BTC",
            f"Tick Size ........... ${self._instrument.tick_size:.2f}",
            f"Tick Value .......... ${self._instrument.tick_value:.4f}",
            f"Expiration .......... {expiry_str or '?'}",
            f"Trading Enabled ..... {'YES' if trading_enabled else 'NO'}",
            "",
        ]
        for name, ok, detail in checks:
            mark = "✓" if ok else "✗"
            lines.append(f"  {mark}  {name}: {detail}")
        lines.append("")
        lines.append(f"Validation .......... {'PASS' if overall else 'FAIL'}")
        lines.append(_SEPARATOR)

        report = "\n".join(lines)
        return ValidationResult(passed=overall, report=report, active_symbol=active_symbol)

from __future__ import annotations
import logging
import math

from models import Signal, SizedSignal

logger = logging.getLogger(__name__)


class RiskManager:
    def __init__(self, config) -> None:
        self._config = config

    def size(
        self,
        signal: Signal,
        mark_price: float,
        margin_available: float,
        contract_value: float,
        supervisor,
    ) -> SizedSignal | None:
        cfg = self._config
        f = signal.features
        regime = signal.regime

        # Pre-trade checks
        if supervisor.halt:
            logger.info("Risk rejected: supervisor halt")
            return None
        if supervisor.open_position is not None:
            logger.info("Risk rejected: open position")
            return None

        equity = f.equity
        atr = f.atr_14

        risk_dollars = equity * 0.01
        stop_distance = atr * regime.stop_mult

        if stop_distance <= 0:
            logger.info("Risk rejected: zero stop distance")
            return None

        raw_contracts = math.floor(risk_dollars * mark_price / (stop_distance * contract_value))
        max_contracts = math.floor((equity * cfg.MAX_LEVERAGE) / contract_value)
        contracts = max(1, min(raw_contracts, max_contracts))

        entry_price = mark_price
        notional_usd = contracts * contract_value
        leverage = notional_usd / equity

        # Stop & TP
        if signal.direction == "long":
            initial_stop = entry_price - stop_distance
            tp1 = entry_price + atr * 1.5
            tp2 = entry_price + atr * 3.0
        else:
            initial_stop = entry_price + stop_distance
            tp1 = entry_price - atr * 1.5
            tp2 = entry_price - atr * 3.0

        # Liquidation safety check
        liq_distance = mark_price / leverage if leverage > 0 else float("inf")
        stop_distance_actual = abs(entry_price - initial_stop)
        if stop_distance_actual >= liq_distance * (1 - cfg.LIQ_SAFETY_RATIO):
            logger.info("Risk rejected: stop too close to liquidation")
            return None

        # Margin buffer (require 20% buffer)
        required_margin = notional_usd / cfg.MAX_LEVERAGE
        if margin_available < required_margin * 1.20:
            logger.info(
                "Risk rejected: insufficient margin (need %.2f, have %.2f)",
                required_margin * 1.20,
                margin_available,
            )
            return None

        return SizedSignal(
            signal=signal,
            contracts=contracts,
            entry_price=entry_price,
            initial_stop=initial_stop,
            tp1=tp1,
            tp2=tp2,
            risk_dollars=risk_dollars,
            notional_usd=notional_usd,
            leverage=leverage,
        )


RiskEngine = RiskManager  # backward-compat alias

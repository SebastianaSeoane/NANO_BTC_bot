from __future__ import annotations
import logging
import math

from instrument import Instrument
from models import Signal, SizedSignal

logger = logging.getLogger(__name__)


class RiskManager:
    def __init__(self, config, instrument: Instrument) -> None:
        self._config = config
        self._instrument = instrument

    def size(
        self,
        signal: Signal,
        mark_price: float,
        margin_available: float,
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

        risk_dollars = equity * cfg.RISK_PCT
        stop_distance = atr * regime.stop_mult

        if stop_distance <= 0:
            logger.info("Risk rejected: zero stop distance")
            return None

        # contract_value = BTC per contract (0.01 for nano contracts)
        # risk = contracts × stop_distance × contract_value
        # → contracts = risk / (stop_distance × contract_value)
        contract_value = self._instrument.contract_size
        raw_contracts  = math.floor(risk_dollars / (stop_distance * contract_value))
        notional_per_c = contract_value * mark_price          # USD value of one contract
        # Cap at leverage limit AND bake in the 20% margin buffer so the check below always passes
        max_contracts  = math.floor((equity * cfg.MAX_LEVERAGE) / (notional_per_c * 1.20))
        contracts      = max(1, min(raw_contracts, max_contracts))

        entry_price  = mark_price
        notional_usd = contracts * notional_per_c
        leverage     = notional_usd / equity

        # Stop & TP — multipliers come from the strategy via Signal (Phase 4)
        tp1_mult = signal.tp1_atr_mult
        tp2_mult = signal.tp2_atr_mult
        if signal.direction == "long":
            initial_stop = entry_price - stop_distance
            tp1 = entry_price + atr * tp1_mult
            tp2 = entry_price + atr * tp2_mult
        else:
            initial_stop = entry_price + stop_distance
            tp1 = entry_price - atr * tp1_mult
            tp2 = entry_price - atr * tp2_mult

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

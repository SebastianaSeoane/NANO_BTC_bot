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
        #
        # Sizing solves for TOTAL EXPECTED LOSS at the stop, not price movement
        # alone: a stop hit costs price_loss (contracts × stop_distance × CV)
        # PLUS the round-trip fee (contracts × 2 × mark_price × CV × fee_pct,
        # entry leg + exit leg). Approximating exit price ≈ mark_price for
        # this sizing step is standard — the actual fee at exit is
        # recomputed exactly from real fill prices in trade_manager.
        #
        #   risk = contracts × CV × (stop_distance + 2 × mark_price × fee_pct)
        #   → contracts = risk / [CV × (stop_distance + 2 × mark_price × fee_pct)]
        #
        # A tight stop relative to price no longer silently produces a
        # position whose real cost (once fees land) exceeds the configured
        # risk — the fee is priced into the position size up front instead
        # of arriving as an uncosted surprise at close.
        contract_value = self._instrument.contract_size
        fee_taker_pct  = self._instrument.fee_taker_pct
        cost_per_contract = contract_value * (stop_distance + 2 * mark_price * fee_taker_pct)
        raw_contracts  = math.floor(risk_dollars / cost_per_contract) if cost_per_contract > 0 else 0
        notional_per_c = contract_value * mark_price          # USD value of one contract
        # Cap at leverage limit AND bake in the 20% margin buffer so the check below always passes
        max_contracts  = math.floor((equity * cfg.MAX_LEVERAGE) / (notional_per_c * 1.20))

        if raw_contracts < 1:
            # Even 1 contract's fee-inclusive expected loss exceeds the risk
            # budget. Floor-forcing to 1 here would silently let the real
            # loss on a stop exceed the configured risk % — reject instead,
            # so "risk budget" always means "maximum expected loss", not a
            # best-effort approximation.
            logger.info(
                "Risk rejected: fee-inclusive cost per contract (%.4f) exceeds risk budget (%.4f)",
                cost_per_contract, risk_dollars,
            )
            return None

        contracts = max(1, min(raw_contracts, max_contracts))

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

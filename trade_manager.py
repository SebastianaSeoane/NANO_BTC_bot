from __future__ import annotations
import asyncio
import logging
import time

from instrument import Instrument
from models import Position, SizedSignal, TradeStats

logger = logging.getLogger(__name__)

ENTERED     = 0
TP1_HIT     = 1
TRAILING    = 2
TP2_RESTING = 3
RUNNER      = 4   # runner portion continues trailing after TP2

_CONTRACT_VALUE = 0.01        # BTC per nano contract
_FEE_BUFFER_PCT = 0.0002      # fallback breakeven fee buffer when ExitManager is absent

_EXIT_LABELS = {
    ENTERED:     "Stop",
    TP1_HIT:     "BE Stop",
    TRAILING:    "Trail Stop",
    TP2_RESTING: "TP2",
    RUNNER:      "Runner Stop",
}


class TradeManager:
    def __init__(
        self,
        config: object,
        execution_engine: object,
        metrics_queue: asyncio.Queue[dict],
        instrument: "Instrument | None" = None,
    ) -> None:
        self._config = config
        self._exec   = execution_engine
        self._metrics: asyncio.Queue[dict] = metrics_queue
        self._instrument = instrument
        self._performance_tracker = None
        self._exit_mgr = None        # set via set_exit_manager()
        self._structured_log: object | None = None
        self._active_contract: str = ""

        self.open_position: Position | None = None

    @property
    def _cv(self) -> float:
        """Contract value in BTC per contract."""
        return self._instrument.contract_size if self._instrument is not None else _CONTRACT_VALUE

    @property
    def _fee_pct(self) -> float:
        return self._instrument.fee_taker_pct if self._instrument is not None else _FEE_BUFFER_PCT

    def set_performance_tracker(self, pt: object) -> None:
        self._performance_tracker = pt

    def set_exit_manager(self, mgr: object) -> None:
        """Inject the ExitManager. Must be called before any trades fire."""
        self._exit_mgr = mgr

    def set_structured_logger(self, slog: object) -> None:
        self._structured_log = slog

    # ── Entry ──────────────────────────────────────────────────────────────────

    async def on_entry(self, sized: SizedSignal, pos: Position) -> None:
        pos.entry_signal = sized
        pos.risk_dollars = sized.risk_dollars
        self.open_position = pos
        # Initialise MFE/MAE anchors at entry price (any favorable move beats these)
        pos.mfe_price = pos.entry_price
        pos.mae_price = pos.entry_price

        features  = sized.signal.features
        direction = pos.direction
        close_dir = "short" if direction == "long" else "long"

        # Determine scale: adaptive (ExitManager) or legacy 50/50
        if self._exit_mgr is not None:
            tp1_ct, tp2_ct, runner_ct = self._exit_mgr.compute_scale(
                pos.contracts, features, direction
            )
            pos.momentum_score_at_entry = self._exit_mgr.momentum_score(features, direction)
        else:
            half      = max(1, pos.contracts // 2)
            tp1_ct    = half
            tp2_ct    = max(1, pos.contracts - half)
            runner_ct = 0

        pos.tp1_contracts    = tp1_ct
        pos.tp2_contracts    = tp2_ct
        pos.runner_contracts = runner_ct

        if self._structured_log is not None:
            self._structured_log.log_position_opened(
                contract=getattr(self, "_active_contract", "?"),
                direction=pos.direction,
                entry=pos.entry_price,
                contracts=pos.contracts,
                stop=pos.stop,
                tp1=pos.tp1,
                tp2=pos.tp2,
                risk_dollars=pos.risk_dollars,
                leverage=sized.leverage,
            )

        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        tp1_id = await self._exec.place_limit(
            close_dir, pos.tp1, tp1_ct,
            reduce_only=True, post_only=True,
        )
        pos.stop_order_id = stop_id
        pos.tp1_order_id  = tp1_id
        pos.fsm_state     = ENTERED

        await self._metrics.put({
            "event": "fsm_transition", "fsm_state": ENTERED,
            "ts": time.time(), "stop": pos.stop, "tp1": pos.tp1,
            "tp1_ct": tp1_ct, "tp2_ct": tp2_ct, "runner_ct": runner_ct,
            "momentum_score": round(pos.momentum_score_at_entry, 1),
        })

    # ── Fill routing ───────────────────────────────────────────────────────────

    async def on_fill(self, order_id: str, fill_price: float) -> None:
        pos = self.open_position
        if pos is None:
            return

        if order_id == pos.tp1_order_id and pos.fsm_state == ENTERED:
            await self._transition_tp1_hit(pos, fill_price)
        elif order_id == pos.tp2_order_id and pos.fsm_state == TP2_RESTING:
            if pos.runner_contracts > 0:
                await self._transition_tp2_hit(pos, fill_price)
            else:
                await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    # ── TP1 hit → TRAILING ─────────────────────────────────────────────────────

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)

        # Fallback to 50/50 when on_entry() was not called (e.g. manual test setups)
        tp1_ct    = pos.tp1_contracts if pos.tp1_contracts > 0 else max(1, pos.contracts // 2)
        remaining = max(1, pos.contracts - tp1_ct)

        pnl_per  = (fill_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - fill_price)
        tp1_pnl  = pnl_per * tp1_ct * self._cv
        pos.cumulative_realized_pnl += tp1_pnl

        # Pull signal context
        entry_score = bw_pct = vol_pct = ofi = risk_dollars = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        r_multiple = round(tp1_pnl / risk_dollars, 2) if risk_dollars > 0 else 0.0

        tp1_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp1_ct, pnl=tp1_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=ENTERED, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP1",
            strategy_id=strategy_id,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp1_stats)

        # Compute breakeven stop price
        if self._exit_mgr is not None:
            be_price = self._exit_mgr.breakeven_stop(pos.entry_price, pos.direction)
        else:
            fee_adj  = pos.entry_price * self._fee_pct
            be_price = (pos.entry_price + fee_adj if pos.direction == "long"
                        else pos.entry_price - fee_adj)

        # Never move the stop in the wrong direction
        if pos.direction == "long":
            new_stop = max(be_price, pos.stop)
        else:
            new_stop = min(be_price, pos.stop)

        pos.breakeven_activated = True
        pos.contracts = remaining
        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, new_stop, remaining,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        pos.stop          = new_stop
        pos.fsm_state     = TP1_HIT

        await self._metrics.put({
            "event": "tp1_partial_close", "fsm_state": TP1_HIT, "ts": time.time(),
            "pnl": tp1_pnl, "contracts_closed": tp1_ct, "remaining": remaining,
            "be_price": new_stop,
        })

    # ── TP2 partial → RUNNER ───────────────────────────────────────────────────

    async def _transition_tp2_hit(self, pos: Position, fill_price: float) -> None:
        """Close tp2_contracts at TP2; keep runner_contracts trailing in RUNNER state."""
        tp2_ct  = pos.tp2_contracts
        pnl_per = (fill_price - pos.entry_price if pos.direction == "long"
                   else pos.entry_price - fill_price)
        tp2_pnl = pnl_per * tp2_ct * self._cv
        pos.cumulative_realized_pnl += tp2_pnl

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        r_multiple = round(tp2_pnl / risk_dollars, 2) if risk_dollars > 0 else 0.0

        tp2_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp2_ct, pnl=tp2_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=TP2_RESTING, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP2",
            strategy_id=strategy_id,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp2_stats)

        runner_ct          = pos.runner_contracts
        pos.contracts      = runner_ct
        pos.runner_contracts = 0
        pos.tp2_contracts  = 0
        pos.tp2_order_id   = None
        pos.fsm_state      = RUNNER

        # Place a fresh stop order for the runner at the current (trailed) stop level
        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, runner_ct,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id

        await self._metrics.put({
            "event": "tp2_partial_close", "fsm_state": RUNNER, "ts": time.time(),
            "pnl": tp2_pnl, "contracts_closed": tp2_ct, "runner": runner_ct,
        })
        logger.info(
            "TP2 partial: %d contracts at %.2f  P&L=%.4f  runner=%d trailing",
            tp2_ct, fill_price, tp2_pnl, runner_ct,
        )

    # ── Trail / breakeven loop (called every 10 s) ─────────────────────────────

    async def update_trail(self, mark_price: float, features=None) -> None:
        pos = self.open_position
        if pos is None:
            return

        # Pull ATR from features when available
        atr     = features.atr_14         if features is not None else 200.0
        atr_pct = features.atr_percentile if features is not None else 50.0

        # ── MFE / MAE tracking ────────────────────────────────────────────────
        if pos.direction == "long":
            if mark_price > pos.mfe_price:
                pos.mfe_price = mark_price
                pos.mfe_ts    = time.monotonic()
            if mark_price < pos.mae_price:
                pos.mae_price = mark_price
        else:  # short: lower price = more favorable
            if mark_price < pos.mfe_price:
                pos.mfe_price = mark_price
                pos.mfe_ts    = time.monotonic()
            if mark_price > pos.mae_price:
                pos.mae_price = mark_price

        # Cache the most recent feature snapshot for exit-time context
        if features is not None:
            pos.last_features = features

        # Track peak total P&L across the life of the trade
        pnl_per   = (mark_price - pos.entry_price if pos.direction == "long"
                     else pos.entry_price - mark_price)
        unrealized = pnl_per * pos.contracts * self._cv
        total_pnl  = pos.cumulative_realized_pnl + unrealized
        if total_pnl > pos.peak_total_pnl:
            pos.peak_total_pnl = total_pnl

        close_dir = "short" if pos.direction == "long" else "long"

        # ── Early breakeven check (any state before TP1) ───────────────────────
        if (pos.fsm_state == ENTERED
                and not pos.breakeven_activated
                and self._exit_mgr is not None
                and pos.risk_dollars > 0):
            current_r = total_pnl / pos.risk_dollars
            new_be = self._exit_mgr.check_breakeven(
                pos.entry_price, pos.stop, pos.direction,
                current_r, pos.breakeven_activated,
            )
            if new_be is not None:
                await self._update_stop(pos, new_be, close_dir)
                pos.breakeven_activated  = True
                pos.be_trigger_r         = current_r
                pos.be_trigger_price     = mark_price
                if features is not None:
                    pos.be_context = {
                        "ofi":            features.weighted_ofi,
                        "aggression_pct": features.aggressive_buy_pct,
                        "volume_pct":     features.volume_percentile,
                        "atr_pct":        features.atr_percentile,
                        "delta_vol":      features.delta_vol,
                    }
                await self._metrics.put({
                    "event":     "breakeven_activated",
                    "ts":        time.time(),
                    "r":         round(current_r, 3),
                    "be_price":  new_be,
                    "fsm_state": ENTERED,
                })

        # ── TP1_HIT → TRAILING transition ──────────────────────────────────────
        if pos.fsm_state == TP1_HIT:
            pos.fsm_state = TRAILING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time(),
            })

        if pos.fsm_state not in (TRAILING, RUNNER):
            return

        # ── Adaptive trail distance ────────────────────────────────────────────
        if self._exit_mgr is not None:
            trail_dist = self._exit_mgr.trail_distance(atr, atr_pct, pos.direction)
        else:
            trail_dist = atr * 2.0   # exact legacy behaviour

        # ── TP2 crossing check (TRAILING only; RUNNER has no TP2 target) ───────
        if pos.fsm_state == TRAILING:
            tp2_crossed = (
                (pos.direction == "long"  and mark_price > pos.tp2) or
                (pos.direction == "short" and mark_price < pos.tp2)
            )
            if tp2_crossed:
                if pos.stop_order_id:
                    await self._exec.cancel(pos.stop_order_id)
                    pos.stop_order_id = None
                close_ct = pos.tp2_contracts if pos.runner_contracts > 0 else pos.contracts
                tp2_id = await self._exec.place_limit(
                    close_dir, pos.tp2, close_ct,
                    reduce_only=True, post_only=True,
                )
                pos.tp2_order_id = tp2_id
                pos.fsm_state    = TP2_RESTING
                await self._metrics.put({
                    "event": "fsm_transition", "fsm_state": TP2_RESTING,
                    "ts": time.time(), "close_ct": close_ct,
                    "runner": pos.runner_contracts,
                })
                return

        # ── Trail the stop (TRAILING and RUNNER) ───────────────────────────────
        if pos.direction == "long":
            candidate = mark_price - trail_dist
            if candidate > pos.stop:
                await self._update_stop(pos, candidate, close_dir)
        else:
            candidate = mark_price + trail_dist
            if candidate < pos.stop:
                await self._update_stop(pos, candidate, close_dir)

    async def _update_stop(
        self, pos: Position, new_price: float, close_dir: str
    ) -> None:
        """Cancel existing stop order and place a new one at new_price."""
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)
        stop_id = await self._exec.place_limit(
            close_dir, new_price, pos.contracts,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        pos.stop          = new_price

    # ── Close position (full or runner) ───────────────────────────────────────

    async def _close_position(
        self, pos: Position, exit_price: float, exit_state: int
    ) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid:
                await self._exec.cancel(oid)

        duration = time.monotonic() - pos.opened_at
        pnl_per  = (exit_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - exit_price)
        pnl      = pnl_per * pos.contracts * self._cv
        expected = pos.tp2 if exit_state == TP2_RESTING else pos.stop
        slippage_bps = (abs(exit_price - expected) / expected * 10_000
                        if expected else 0.0)

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        r_multiple = round(pnl / risk_dollars, 2) if risk_dollars > 0 else 0.0

        # ── MFE / MAE analytics ────────────────────────────────────────────────
        mfe_r = mae_r = mfe_time_s = post_be_mfe_r = distance_to_tp1 = 0.0
        be_trig_r = be_trig_ofi = be_trig_agg = be_trig_vol = 0.0
        ofi_exit = agg_exit = vol_exit = 0.0

        # pos.risk_dollars is the authoritative source (set in on_entry);
        # the local risk_dollars var may be 0 when entry_signal is absent.
        rd = pos.risk_dollars if pos.risk_dollars > 0 else risk_dollars
        cv = self._cv
        if rd > 0:
            if pos.mfe_price != pos.entry_price:
                mfe_per = (pos.mfe_price - pos.entry_price if pos.direction == "long"
                           else pos.entry_price - pos.mfe_price)
                mfe_r = round(mfe_per * pos.contracts * cv / rd, 3)
            if pos.mae_price != pos.entry_price:
                mae_per = (pos.mae_price - pos.entry_price if pos.direction == "long"
                           else pos.entry_price - pos.mae_price)
                mae_r = round(mae_per * pos.contracts * cv / rd, 3)

        if pos.mfe_ts > 0:
            mfe_time_s = round(pos.mfe_ts - pos.opened_at, 1)

        if pos.be_trigger_price > 0 and rd > 0:
            be_trig_r = round(pos.be_trigger_r, 3)
            if pos.be_context:
                be_trig_ofi = pos.be_context.get("ofi", 0.0)
                be_trig_agg = pos.be_context.get("aggression_pct", 0.0)
                be_trig_vol = pos.be_context.get("volume_pct", 0.0)
            post_per = (pos.mfe_price - pos.be_trigger_price if pos.direction == "long"
                        else pos.be_trigger_price - pos.mfe_price)
            post_be_mfe_r = round(post_per * pos.contracts * cv / rd, 3)

        # Distance from MFE to TP1 (positive = didn't reach TP1)
        if pos.direction == "long":
            distance_to_tp1 = round(pos.tp1 - pos.mfe_price, 2)
        else:
            distance_to_tp1 = round(pos.mfe_price - pos.tp1, 2)

        if pos.last_features is not None:
            ofi_exit = pos.last_features.weighted_ofi
            agg_exit = pos.last_features.aggressive_buy_pct
            vol_exit = pos.last_features.volume_percentile

        stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=exit_price,
            contracts=pos.contracts, pnl=pnl, slippage_bps=slippage_bps,
            duration_s=duration, fsm_exit_state=exit_state, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple,
            exit_reason=_EXIT_LABELS.get(exit_state, str(exit_state)),
            strategy_id=strategy_id,
            mfe_r=mfe_r, mae_r=mae_r, mfe_time_s=mfe_time_s,
            post_be_mfe_r=post_be_mfe_r, distance_to_tp1=distance_to_tp1,
            be_trigger_r=be_trig_r, be_trigger_ofi=be_trig_ofi,
            be_trigger_aggression_pct=be_trig_agg, be_trigger_volume_pct=be_trig_vol,
            ofi_at_exit=ofi_exit, aggression_at_exit=agg_exit, volume_pct_at_exit=vol_exit,
        )

        self.open_position        = None
        self._exec.open_position  = None

        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(stats)

        if self._structured_log is not None:
            self._structured_log.log_position_closed(
                contract=getattr(self, "_active_contract", "?"),
                direction=pos.direction,
                entry=pos.entry_price,
                exit_price=exit_price,
                pnl=stats.pnl,
                r_multiple=stats.r_multiple,
                exit_reason=stats.exit_reason,
                duration_s=stats.duration_s,
            )

        # ── Exit quality metrics ───────────────────────────────────────────────
        if self._exit_mgr is not None:
            final_total = pnl + pos.cumulative_realized_pnl
            self._exit_mgr.record_trade_quality(
                peak_total_pnl=pos.peak_total_pnl,
                final_total_pnl=final_total,
                risk_dollars=pos.risk_dollars,
                post_tp1_pnl=pnl,  # runner or TP2 trailing contribution
            )
            if exit_state == RUNNER:
                self._exit_mgr.record_runner_return(pnl)
            # A breakeven stop that saved us from a significant loss
            if pos.breakeven_activated and pnl < 0 and pos.risk_dollars > 0:
                saved = abs(pos.risk_dollars) - abs(pnl)
                if saved > 0:
                    self._exit_mgr.record_breakeven_exit(saved)

        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.4f slippage=%.1fbps exit=%s",
                    pos.direction, pnl, slippage_bps,
                    _EXIT_LABELS.get(exit_state, str(exit_state)))

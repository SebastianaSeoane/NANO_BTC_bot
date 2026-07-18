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
TP3_RESTING = 5   # trend_continuation's fixed 2:1 R:R third level (no runner after this)

_CONTRACT_VALUE = 0.01        # BTC per nano contract
_FEE_BUFFER_PCT = 0.0002      # fallback breakeven fee buffer when ExitManager is absent

_EXIT_LABELS = {
    ENTERED:     "Stop",
    TP1_HIT:     "BE Stop",
    TRAILING:    "Trail Stop",
    TP2_RESTING: "TP2",
    RUNNER:      "Runner Stop",
    TP3_RESTING: "TP3",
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
        self._ledger: object | None = None   # ResearchLedger — set via set_research_ledger()
        self._active_contract: str = ""

        self.open_position: Position | None = None
        self._time_exit_min: float | None = 60.0  # None = disabled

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

    def set_research_ledger(self, ledger: object) -> None:
        self._ledger = ledger

    def set_time_exit_minutes(self, minutes: float | None) -> None:
        """Set the maximum duration (minutes) for ENTERED positions before a time exit fires.

        None disables the feature. Default is 60.0 min.
        """
        self._time_exit_min = minutes

    # ── Analytics helpers ──────────────────────────────────────────────────────

    def _round_trip_fees(self, entry_price: float, exit_price: float, contracts: int) -> float:
        """Fees for a closed chunk: entry-side + exit-side notional × taker rate.

        The entry fee is allocated pro-rata per contract, so summing over all
        partial closes (TP1 + TP2 + runner/stop) reproduces the full round-trip
        cost. Taker rate is applied to both sides (conservative: TP limits are
        makers, but Coinbase Derivatives has no maker rebate for retail).
        """
        return (entry_price + exit_price) * contracts * self._cv * self._fee_pct

    def _actual_risk(self, pos: Position) -> float:
        """Contracted risk at entry: stop_distance × initial_contracts × cv.

        This is the true dollar risk committed at entry, independent of the
        equity-based sizing formula (equity × 0.01) which becomes inaccurate
        when the leverage cap limits contracts below the formula target.
        """
        if pos.entry_signal is None:
            return 0.0
        stop_dist  = abs(pos.entry_price - pos.entry_signal.initial_stop)
        initial_ct = pos.initial_contracts or pos.entry_signal.contracts
        return stop_dist * initial_ct * self._cv

    # ── Entry ──────────────────────────────────────────────────────────────────

    async def on_entry(self, sized: SizedSignal, pos: Position) -> None:
        pos.entry_signal = sized
        pos.risk_dollars = sized.risk_dollars
        pos.initial_contracts = pos.contracts   # Phase 1: snapshot before partial closes
        # Millisecond wall-clock is unique enough (positions are minutes apart) and,
        # unlike an in-process counter, never collides with IDs from a prior run
        # after trades.jsonl history is reloaded at startup.
        pos.position_id = int(time.time() * 1000)
        self.open_position = pos
        # Initialise MFE/MAE anchors at entry price (any favorable move beats these)
        pos.mfe_price = pos.entry_price
        pos.mae_price = pos.entry_price

        features  = sized.signal.features
        direction = pos.direction
        close_dir = "short" if direction == "long" else "long"

        # Determine scale: fixed 35/35/30 R:R override (TP3 fully closes -- see
        # docs/superpowers/specs/2026-07-17-trend-continuation-fixed-rr-design.md),
        # shared by trend_continuation and compression_breakout so both strategies
        # exit identically,
        # trend_scalp override (100% TP1, no TP2/runner --
        # see docs/superpowers/specs/2026-07-17-trend-scalp-experiment-design.md
        # for why the shared MomentumScalingConfig can't express this per-strategy),
        # else adaptive (ExitManager), else legacy 50/50.
        tp3_ct = 0
        if sized.signal.strategy_id in ("trend_continuation", "compression_breakout"):
            stop_distance = abs(pos.entry_price - sized.initial_stop)
            pos.tp3 = (pos.entry_price + stop_distance * 2.0 if direction == "long"
                       else pos.entry_price - stop_distance * 2.0)
            pos.momentum_score_at_entry = 0.0
            if pos.contracts < 3:
                # Too few contracts for a genuine 3-way split -- mirrors
                # exit_manager.py's compute_scale total<3 fallback exactly
                # (including allowing tp1_ct to be legitimately 0, not
                # force-floored to 1, for a 1-contract position).
                half = pos.contracts // 2
                tp1_ct = half
                tp2_ct = max(1, pos.contracts - half)
                tp3_ct = 0
            else:
                tp1_ct = max(1, round(pos.contracts * 0.35))
                tp2_ct = max(1, round(pos.contracts * 0.35))
                if tp1_ct + tp2_ct >= pos.contracts:
                    # Edge case: too few contracts to fit tp1+tp2 at their
                    # rounded sizes AND still leave at least 1 for tp3.
                    # Mirrors exit_manager.py's compute_scale safety pattern.
                    tp1_ct = max(1, (pos.contracts - 1) // 2)
                    tp2_ct = max(1, pos.contracts - 1 - tp1_ct)
                tp3_ct = pos.contracts - tp1_ct - tp2_ct
            runner_ct = 0
        elif sized.signal.strategy_id == "trend_scalp":
            tp1_ct, tp2_ct, runner_ct = pos.contracts, 0, 0
            pos.momentum_score_at_entry = 0.0
        elif self._exit_mgr is not None:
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
        pos.tp3_contracts    = tp3_ct

        if self._ledger is not None:
            pos.ledger_trade_id = self._ledger.record_entry(pos, sized)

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
            if pos.tp3_contracts > 0:
                await self._transition_tp2_hit_to_tp3(pos, fill_price)
            elif pos.runner_contracts > 0:
                await self._transition_tp2_hit(pos, fill_price)
            else:
                await self._close_position(pos, fill_price, TP2_RESTING)
        elif order_id == pos.tp3_order_id and pos.fsm_state == TP3_RESTING:
            await self._close_position(pos, fill_price, TP3_RESTING)
        elif order_id == pos.stop_order_id:
            await self._close_position(pos, fill_price, pos.fsm_state)

    # ── TP1 hit → TRAILING ─────────────────────────────────────────────────────

    async def _transition_tp1_hit(self, pos: Position, fill_price: float) -> None:
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)

        # MFE: fill_price is the confirmed peak for this fill. Update mfe_price here so that
        # fast trades where TP1 fires within <1s of entry (before trail_task runs) still
        # record the correct MFE rather than leaving it at entry price.
        if pos.direction == "long":
            if fill_price > pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()
        else:
            if fill_price < pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()

        # Fallback to 50/50 when on_entry() was not called (e.g. manual test setups)
        tp1_ct        = pos.tp1_contracts if pos.tp1_contracts > 0 else max(1, pos.contracts // 2)
        raw_remaining = pos.contracts - tp1_ct

        if raw_remaining <= 0:
            # TP1 consumed the entire position (e.g. trend_scalp's 100%-at-target
            # sizing) -- there is no remainder to trail or place a stop for, so this
            # is really a full position close, not a partial TP1 slice. Delegate to
            # _close_position so it gets the same PnL/MFE-MAE analytics, research
            # ledger exit row, structured log entry, and exit_mgr hooks that every
            # other close path gets -- recording a standalone tp1_stats slice here
            # would both double-count (since _close_position also computes the full
            # position's PnL from pos.contracts, which equals tp1_ct in this branch)
            # and silently skip the ledger/structured-log/exit_mgr side effects.
            pos.stop_order_id = None  # already cancelled above; avoid a second cancel attempt
            await self._close_position(pos, fill_price, ENTERED, exit_reason_override="TP1")
            return

        pnl_per  = (fill_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - fill_price)
        tp1_fees = self._round_trip_fees(pos.entry_price, fill_price, tp1_ct)
        tp1_pnl  = pnl_per * tp1_ct * self._cv - tp1_fees
        pos.cumulative_realized_pnl += tp1_pnl

        # Pull signal context
        entry_score = bw_pct = vol_pct = ofi = risk_dollars = trend_ema = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            trend_ema    = sig.features.trend_ema
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        actual_risk = self._actual_risk(pos)
        r_multiple  = round(tp1_pnl / actual_risk, 2) if actual_risk > 0 else 0.0

        tp1_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp1_ct, pnl=tp1_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=ENTERED, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP1",
            strategy_id=strategy_id, fees=tp1_fees, position_id=pos.position_id,
            trend_ema=trend_ema,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp1_stats)

        remaining = raw_remaining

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
        # MFE: TP2 fill price is a confirmed high-water mark. Update mfe_price so that
        # fast TP2 fills within <1s of TP1 record the correct MFE for the runner portion.
        if pos.direction == "long":
            if fill_price > pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()
        else:
            if fill_price < pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()

        tp2_ct   = pos.tp2_contracts
        pnl_per  = (fill_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - fill_price)
        tp2_fees = self._round_trip_fees(pos.entry_price, fill_price, tp2_ct)
        tp2_pnl  = pnl_per * tp2_ct * self._cv - tp2_fees
        pos.cumulative_realized_pnl += tp2_pnl

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = trend_ema = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            trend_ema    = sig.features.trend_ema
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        actual_risk = self._actual_risk(pos)
        r_multiple  = round(tp2_pnl / actual_risk, 2) if actual_risk > 0 else 0.0

        tp2_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp2_ct, pnl=tp2_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=TP2_RESTING, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP2",
            strategy_id=strategy_id, fees=tp2_fees, position_id=pos.position_id,
            trend_ema=trend_ema,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp2_stats)

        runner_ct          = pos.runner_contracts
        pos.contracts      = runner_ct
        pos.runner_contracts = 0
        pos.tp2_contracts  = 0
        pos.tp2_order_id   = None
        pos.fsm_state      = RUNNER

        # Cancel any stop placed by the TP2_RESTING timeout guard before placing
        # the runner stop — prevents two open stop orders on the same contracts.
        close_dir = "short" if pos.direction == "long" else "long"
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)
            pos.stop_order_id = None

        # Place a fresh stop order for the runner at the current (trailed) stop level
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

    # ── TP2 partial → TP3_RESTING (fixed 2:1 R:R strategies only) ──────────────

    async def _transition_tp2_hit_to_tp3(self, pos: Position, fill_price: float) -> None:
        """Close tp2_contracts at TP2; place a resting limit order for the
        remaining tp3_contracts at pos.tp3 and enter TP3_RESTING (a fixed
        final target, not an open-ended runner). Only reached when
        pos.tp3_contracts > 0 (currently trend_continuation and
        compression_breakout's shared fixed 2:1 R:R structure) -- every
        other strategy's TP2 fill continues through the unmodified
        _transition_tp2_hit -> RUNNER path.
        """
        if pos.direction == "long":
            if fill_price > pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()
        else:
            if fill_price < pos.mfe_price:
                pos.mfe_price = fill_price
                pos.mfe_ts    = time.monotonic()

        tp2_ct   = pos.tp2_contracts
        pnl_per  = (fill_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - fill_price)
        tp2_fees = self._round_trip_fees(pos.entry_price, fill_price, tp2_ct)
        tp2_pnl  = pnl_per * tp2_ct * self._cv - tp2_fees
        pos.cumulative_realized_pnl += tp2_pnl

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = trend_ema = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            trend_ema    = sig.features.trend_ema
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        actual_risk = self._actual_risk(pos)
        r_multiple  = round(tp2_pnl / actual_risk, 2) if actual_risk > 0 else 0.0

        tp2_stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=fill_price,
            contracts=tp2_ct, pnl=tp2_pnl, slippage_bps=0.0,
            duration_s=time.monotonic() - pos.opened_at,
            fsm_exit_state=TP2_RESTING, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple, exit_reason="TP2",
            strategy_id=strategy_id, fees=tp2_fees, position_id=pos.position_id,
            trend_ema=trend_ema,
        )
        if self._performance_tracker is not None:
            self._performance_tracker.record_trade(tp2_stats)

        tp3_ct                = pos.tp3_contracts
        pos.contracts         = tp3_ct
        pos.tp3_contracts     = 0
        pos.tp2_contracts     = 0
        pos.tp2_order_id      = None
        pos.fsm_state         = TP3_RESTING
        pos.tp3_resting_since = time.monotonic()

        close_dir = "short" if pos.direction == "long" else "long"
        if pos.stop_order_id:
            await self._exec.cancel(pos.stop_order_id)
            pos.stop_order_id = None

        tp3_id = await self._exec.place_limit(
            close_dir, pos.tp3, tp3_ct,
            reduce_only=True, post_only=True,
        )
        pos.tp3_order_id = tp3_id

        await self._metrics.put({
            "event": "tp2_partial_close_to_tp3", "fsm_state": TP3_RESTING, "ts": time.time(),
            "pnl": tp2_pnl, "contracts_closed": tp2_ct, "tp3_remaining": tp3_ct,
        })
        logger.info(
            "TP2 partial (%s): %d contracts at %.2f  P&L=%.4f  tp3_remaining=%d resting",
            strategy_id, tp2_ct, fill_price, tp2_pnl, tp3_ct,
        )

    # ── Trail / breakeven loop (called every 1 s) ──────────────────────────────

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

        # ── Time exit: ENTERED positions held beyond limit ─────────────────────
        if pos.fsm_state == ENTERED and self._time_exit_min is not None:
            elapsed_min = (time.monotonic() - pos.opened_at) / 60.0
            if elapsed_min >= self._time_exit_min:
                logger.warning(
                    "[TIME EXIT] Position held %.0f min (≥ %.0f min limit) — "
                    "closing %s %d contracts at %.2f",
                    elapsed_min, self._time_exit_min,
                    pos.direction, pos.contracts, mark_price,
                )
                await self._close_position(
                    pos, mark_price, pos.fsm_state,
                    exit_reason_override="Time Exit",
                )
                return

        # ── TP1_HIT → TRAILING transition ──────────────────────────────────────
        if pos.fsm_state == TP1_HIT:
            pos.fsm_state = TRAILING
            await self._metrics.put({
                "event": "fsm_transition", "fsm_state": TRAILING, "ts": time.time(),
            })

        if pos.fsm_state not in (TRAILING, RUNNER):
            if pos.fsm_state == TP2_RESTING:
                await self._check_tp2_resting_timeout(pos)
            elif pos.fsm_state == TP3_RESTING:
                await self._check_tp3_resting_timeout(pos)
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
                close_ct = (pos.tp2_contracts if (pos.runner_contracts > 0 or pos.tp3_contracts > 0)
                            else pos.contracts)
                tp2_id = await self._exec.place_limit(
                    close_dir, pos.tp2, close_ct,
                    reduce_only=True, post_only=True,
                )
                pos.tp2_order_id      = tp2_id
                pos.fsm_state         = TP2_RESTING
                pos.tp2_resting_since = time.monotonic()
                await self._metrics.put({
                    "event": "fsm_transition", "fsm_state": TP2_RESTING,
                    "ts": time.time(), "close_ct": close_ct,
                    "runner": pos.runner_contracts,
                })
                return

        # ── Trail the stop (TRAILING and RUNNER) ───────────────────────────────
        if trail_dist <= 0:
            # ATR ≤ 0 (bad/missing volatility data) — trailing with a zero
            # distance would move the stop onto the mark and exit instantly.
            # Hold the current stop until a valid ATR returns.
            logger.warning(
                "[TRAIL] non-positive trail_dist=%.2f (atr=%.2f) — holding stop at %.2f",
                trail_dist, atr, pos.stop,
            )
            return

        if pos.direction == "long":
            candidate   = mark_price - trail_dist
            will_update = candidate > pos.stop
        else:
            candidate   = mark_price + trail_dist
            will_update = candidate < pos.stop

        logger.info(
            "[TRAIL] price=%.0f fsm=%d stop=%.0f trail=%.0f candidate=%.0f "
            "tp1=%.0f tp2=%.0f will_update=%s",
            mark_price, pos.fsm_state, pos.stop, trail_dist, candidate,
            pos.tp1, pos.tp2, will_update,
        )

        if will_update:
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

    async def _check_tp2_resting_timeout(self, pos: Position) -> None:
        """Place a protective stop for ALL remaining contracts when TP2 fill is overdue.

        Called every trail cycle while in TP2_RESTING. When the TP2 limit order has
        been sitting unfilled for >30 s the entire remaining position (tp2_contracts +
        runner_contracts) is exposed. We cancel the TP2 order and place a stop for
        pos.contracts so that _close_position() accounts for the correct quantity.
        _transition_tp2_hit cancels this stop if TP2 does eventually fill.
        """
        elapsed = time.monotonic() - pos.tp2_resting_since
        if elapsed <= 30.0:
            return
        if pos.stop_order_id is not None:
            return   # stop already placed by a previous timeout cycle — nothing to do
        # Cancel the pending TP2 limit so we don't have a fill race with the new stop.
        if pos.tp2_order_id:
            await self._exec.cancel(pos.tp2_order_id)
            pos.tp2_order_id = None
        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        logger.warning(
            "[TP2_RESTING] timeout after %.0fs — TP2 cancelled, stop placed at %.0f"
            " for %d contracts (tp2=%d runner=%d)",
            elapsed, pos.stop, pos.contracts, pos.tp2_contracts, pos.runner_contracts,
        )

    async def _check_tp3_resting_timeout(self, pos: Position) -> None:
        """Place a protective stop for ALL remaining contracts when TP3 fill
        is overdue. Mirrors _check_tp2_resting_timeout exactly (30s
        threshold) -- only reached by positions with a genuine fixed TP3
        target (trend_continuation/compression_breakout's shared fixed 2:1
        R:R structure), never by strategies still using the open-ended
        RUNNER phase.
        """
        elapsed = time.monotonic() - pos.tp3_resting_since
        if elapsed <= 30.0:
            return
        if pos.stop_order_id is not None:
            return   # stop already placed by a previous timeout cycle — nothing to do
        if pos.tp3_order_id:
            await self._exec.cancel(pos.tp3_order_id)
            pos.tp3_order_id = None
        close_dir = "short" if pos.direction == "long" else "long"
        stop_id = await self._exec.place_limit(
            close_dir, pos.stop, pos.contracts,
            reduce_only=True, post_only=False,
        )
        pos.stop_order_id = stop_id
        logger.warning(
            "[TP3_RESTING] timeout after %.0fs — TP3 cancelled, stop placed at %.0f for %d contracts",
            elapsed, pos.stop, pos.contracts,
        )

    # ── Close position (full or runner) ───────────────────────────────────────

    async def _close_position(
        self, pos: Position, exit_price: float, exit_state: int,
        exit_reason_override: str | None = None,
    ) -> None:
        for oid in [pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id]:
            if oid:
                await self._exec.cancel(oid)

        duration = time.monotonic() - pos.opened_at
        pnl_per  = (exit_price - pos.entry_price if pos.direction == "long"
                    else pos.entry_price - exit_price)
        fees     = self._round_trip_fees(pos.entry_price, exit_price, pos.contracts)
        pnl      = pnl_per * pos.contracts * self._cv - fees
        if exit_reason_override is not None:
            slippage_bps = 0.0   # time/manual exits have no order-level reference price
        else:
            expected = (pos.tp2 if exit_state == TP2_RESTING
                        else pos.tp3 if exit_state == TP3_RESTING
                        else pos.stop)
            slippage_bps = (abs(exit_price - expected) / expected * 10_000
                            if expected else 0.0)

        entry_score = bw_pct = vol_pct = ofi = risk_dollars = trend_ema = 0.0
        regime_label = strategy_id = ""
        if pos.entry_signal is not None:
            sig          = pos.entry_signal.signal
            entry_score  = sig.score
            regime_label = sig.regime.label
            bw_pct       = sig.features.bandwidth_percentile
            vol_pct      = sig.features.volume_percentile
            ofi          = sig.features.weighted_ofi
            trend_ema    = sig.features.trend_ema
            risk_dollars = pos.entry_signal.risk_dollars
            strategy_id  = sig.strategy_id
        actual_risk = self._actual_risk(pos)
        r_multiple  = round(pnl / actual_risk, 2) if actual_risk > 0 else 0.0

        # ── MFE / MAE analytics ────────────────────────────────────────────────
        # Normalise by stop_distance (dimensionless R), not dollar risk × contracts.
        # This is independent of leverage-cap distortion: 1.0 = moved one full
        # stop-distance in our favour; -1.0 = full stop hit.
        mfe_r = mae_r = mfe_time_s = post_be_mfe_r = distance_to_tp1 = 0.0
        be_trig_r = be_trig_ofi = be_trig_agg = be_trig_vol = 0.0
        ofi_exit = agg_exit = vol_exit = 0.0

        stop_dist = (abs(pos.entry_price - pos.entry_signal.initial_stop)
                     if pos.entry_signal is not None else 0.0)
        if stop_dist > 0:
            if pos.mfe_price != pos.entry_price:
                mfe_per = (pos.mfe_price - pos.entry_price if pos.direction == "long"
                           else pos.entry_price - pos.mfe_price)
                mfe_r = round(mfe_per / stop_dist, 3)
            if pos.mae_price != pos.entry_price:
                mae_per = (pos.mae_price - pos.entry_price if pos.direction == "long"
                           else pos.entry_price - pos.mae_price)
                mae_r = round(mae_per / stop_dist, 3)

        if pos.mfe_ts > 0:
            mfe_time_s = round(pos.mfe_ts - pos.opened_at, 1)

        if pos.be_trigger_price > 0 and stop_dist > 0:
            be_trig_r = round(pos.be_trigger_r, 3)
            if pos.be_context:
                be_trig_ofi = pos.be_context.get("ofi", 0.0)
                be_trig_agg = pos.be_context.get("aggression_pct", 0.0)
                be_trig_vol = pos.be_context.get("volume_pct", 0.0)
            post_per = (pos.mfe_price - pos.be_trigger_price if pos.direction == "long"
                        else pos.be_trigger_price - pos.mfe_price)
            post_be_mfe_r = round(post_per / stop_dist, 3)

        # Distance from MFE to TP1 (positive = didn't reach TP1)
        if pos.direction == "long":
            distance_to_tp1 = round(pos.tp1 - pos.mfe_price, 2)
        else:
            distance_to_tp1 = round(pos.mfe_price - pos.tp1, 2)

        if pos.last_features is not None:
            ofi_exit = pos.last_features.weighted_ofi
            agg_exit = pos.last_features.aggressive_buy_pct
            vol_exit = pos.last_features.volume_percentile

        exit_reason = (exit_reason_override
                       if exit_reason_override is not None
                       else _EXIT_LABELS.get(exit_state, str(exit_state)))

        stats = TradeStats(
            direction=pos.direction, entry=pos.entry_price, exit=exit_price,
            contracts=pos.contracts, pnl=pnl, slippage_bps=slippage_bps,
            duration_s=duration, fsm_exit_state=exit_state, ts=time.time(),
            entry_score=entry_score, regime=regime_label,
            bandwidth_pct=bw_pct, volume_pct=vol_pct, ofi=ofi,
            risk_dollars=risk_dollars, r_multiple=r_multiple,
            exit_reason=exit_reason,
            strategy_id=strategy_id, fees=fees, position_id=pos.position_id,
            mfe_r=mfe_r, mae_r=mae_r, mfe_time_s=mfe_time_s,
            post_be_mfe_r=post_be_mfe_r, distance_to_tp1=distance_to_tp1,
            be_trigger_r=be_trig_r, be_trigger_ofi=be_trig_ofi,
            be_trigger_aggression_pct=be_trig_agg, be_trigger_volume_pct=be_trig_vol,
            ofi_at_exit=ofi_exit, aggression_at_exit=agg_exit, volume_pct_at_exit=vol_exit,
            trend_ema=trend_ema,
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

        if self._ledger is not None and pos.ledger_trade_id > 0:
            # research_ledger records ONE exit row per position (unlike TradeStats,
            # which gets one row per leg) -- it must report the position's TOTAL
            # pnl/R, not just this final leg's. pnl/r_multiple above are correctly
            # per-leg for the TradeStats record built above; do not change those.
            total_pnl = pnl + pos.cumulative_realized_pnl
            total_r_multiple = round(total_pnl / actual_risk, 2) if actual_risk > 0 else 0.0
            self._ledger.record_exit(
                trade_id=pos.ledger_trade_id,
                pos=pos,
                exit_price=exit_price,
                exit_reason=exit_reason,
                r_multiple=total_r_multiple,
                pnl=total_pnl,
                mfe_r=mfe_r,
                mae_r=mae_r,
                mfe_time_s=mfe_time_s,
                duration_s=duration,
                stop_dist=stop_dist,
            )

        await self._metrics.put({
            "event": "trade_closed", "ts": time.time(),
            "direction": pos.direction, "pnl": pnl,
            "slippage_bps": slippage_bps, "fsm_exit_state": exit_state,
        })
        logger.info("Trade closed: %s PnL=%.4f slippage=%.1fbps exit=%s",
                    pos.direction, pnl, slippage_bps,
                    _EXIT_LABELS.get(exit_state, str(exit_state)))

        # Prune filled/cancelled orders so paper_orders dict stays bounded.
        if hasattr(self._exec, "prune_closed_orders"):
            self._exec.prune_closed_orders()

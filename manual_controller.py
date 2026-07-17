"""Manual operator override for position management.

All actions are isolated from automated strategy circuit-breaker logic:
  - DO record to performance_tracker with strategy_id="manual(...)" (visible in dashboard)
  - DO record to logs/manual_interventions.csv (full audit trail)
  - Do NOT trigger consecutive-loss counter or circuit-breaker checks
  - Verify position / order / dashboard quantity consistency after every action
"""
from __future__ import annotations
import asyncio
import csv
import logging
import os
import time

import math
from models import Position, TradeStats

logger = logging.getLogger(__name__)

MANUAL_CLOSE_50  = "MANUAL_CLOSE_50"
MANUAL_CLOSE_100 = "MANUAL_CLOSE_100"

_FSM_LABELS = {0: "ENTERED", 1: "TP1_HIT", 2: "TRAILING", 3: "TP2_RESTING", 4: "RUNNER"}
RUNNER = 4

_CSV_FIELDS = [
    "timestamp", "action", "contracts_before", "contracts_closed",
    "contracts_remaining", "mark_price", "fill_price", "slippage",
    "fsm_before", "fsm_after", "reason", "exchange_order_id",
    "exchange_response", "execution_latency_ms", "pnl",
]


class ManualController:
    """Operator override for manual position management.

    In paper trading a 'market order' is simulated as an immediate fill at the
    current mark price.  No exchange round-trip occurs.  The fill is recorded to
    logs/manual_interventions.csv with MANUAL_CLOSE_50 / MANUAL_CLOSE_100 exit
    reasons so strategy research can exclude manual actions from analysis.
    """

    def __init__(
        self,
        trade_manager: object,
        execution_engine: object,
        metrics_queue: asyncio.Queue,
        log_dir: str,
        instrument: object,
        portfolio_monitor: object = None,
        performance_tracker: object = None,
    ) -> None:
        self._tm      = trade_manager
        self._exec    = execution_engine
        self._metrics = metrics_queue
        self._log_dir = log_dir
        self._cv      = instrument.contract_size if instrument is not None else 0.01
        self._fee_pct = instrument.fee_taker_pct if instrument is not None else 0.0002
        self._portfolio = portfolio_monitor     # for balance/drawdown accounting
        self._perf_tracker = performance_tracker  # for trades.jsonl + dashboard analytics
        self._csv_path = os.path.join(log_dir, "manual_interventions.csv")
        self._in_progress = False   # double-click / duplicate-submission guard

    @property
    def in_progress(self) -> bool:
        return self._in_progress

    def _fees(self, entry_price: float, exit_price: float, contracts: int) -> float:
        """Round-trip fees for a closed chunk (entry + exit notional × taker rate)."""
        return (entry_price + exit_price) * contracts * self._cv * self._fee_pct

    # ── Public API ─────────────────────────────────────────────────────────────

    async def close_50_pct(self, mark_price: float) -> dict:
        """Close ~50 % of the open position at market price (round down if odd).

        Preserves trailing stop and FSM by transitioning remaining contracts
        into RUNNER state (pure trailing, no further TP targets).  Resizes the
        stop order to the remaining contract count.
        """
        if self._in_progress:
            return {"ok": False, "error": "Manual action already in progress"}

        pos = self._tm.open_position
        if pos is None:
            return {"ok": False, "error": "No open position"}

        n_total = pos.contracts
        n_close = n_total // 2
        if n_close < 1:
            return {"ok": False, "error": f"Too few contracts to halve (have {n_total})"}

        self._in_progress = True
        t0 = time.monotonic()
        fsm_before = pos.fsm_state
        try:
            return await self._do_partial_close(
                pos, n_close, mark_price, MANUAL_CLOSE_50, t0, fsm_before,
            )
        except Exception as exc:
            logger.critical("[MANUAL] close_50_pct unhandled: %s", exc, exc_info=True)
            return {"ok": False, "error": str(exc)}
        finally:
            self._in_progress = False

    async def close_100_pct(self, mark_price: float) -> dict:
        """Close the entire open position at market price.

        Cancels all open orders (stop, tp1, tp2), clears the Position from
        both trade_manager and execution_engine, and logs the intervention.
        Records to performance_tracker with strategy_id='manual(...)' so
        the trade appears in the dashboard trade table and trades.jsonl.
        """
        if self._in_progress:
            return {"ok": False, "error": "Manual action already in progress"}

        pos = self._tm.open_position
        if pos is None:
            return {"ok": False, "error": "No open position"}

        self._in_progress = True
        t0 = time.monotonic()
        n_total = pos.contracts
        fsm_before = pos.fsm_state
        try:
            fill_price = mark_price
            mult       = 1 if pos.direction == "long" else -1
            pnl        = ((fill_price - pos.entry_price) * mult * n_total * self._cv
                          - self._fees(pos.entry_price, fill_price, n_total))
            slippage   = 0.0  # paper: fills at mark

            # Cancel every open order — no orphaned orders may remain
            for oid in (pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id):
                if oid:
                    await self._exec.cancel(oid)

            latency_ms = (time.monotonic() - t0) * 1000

            # Clear position from both sides simultaneously
            self._tm.open_position   = None
            self._exec.open_position = None

            # Credit balance so equity gauge reflects correct value immediately.
            if self._portfolio is not None:
                self._portfolio.credit_manual_close(pnl)

            # Record to trades.jsonl + dashboard analytics.
            if self._perf_tracker is not None:
                stats = self._build_trade_stats(
                    pos, n_total, fill_price, MANUAL_CLOSE_100, fsm_before,
                )
                self._perf_tracker.record_trade(stats)

            record = {
                "timestamp":            time.time(),
                "action":               MANUAL_CLOSE_100,
                "contracts_before":     n_total,
                "contracts_closed":     n_total,
                "contracts_remaining":  0,
                "mark_price":           mark_price,
                "fill_price":           fill_price,
                "slippage":             slippage,
                "fsm_before":           _FSM_LABELS.get(fsm_before, str(fsm_before)),
                "fsm_after":            "CLOSED",
                "reason":               "Operator Override",
                "exchange_order_id":    "PAPER_MARKET",
                "exchange_response":    "OK",
                "execution_latency_ms": round(latency_ms, 2),
                "pnl":                  round(pnl, 4),
            }
            self._log_intervention(record)

            logger.warning(
                "[MANUAL] CLOSE 100%%: %s %d contracts @ %.2f  P&L=%.4f  fsm=%s",
                pos.direction, n_total, fill_price, pnl,
                _FSM_LABELS.get(fsm_before, str(fsm_before)),
            )

            await self._metrics.put({
                "event":       "manual_close_100",
                "ts":          time.time(),
                "action":      MANUAL_CLOSE_100,
                "contracts":   n_total,
                "fill_price":  fill_price,
                "pnl":         pnl,
                "reason":      "Operator Override",
            })

            return {
                "ok":                  True,
                "action":              MANUAL_CLOSE_100,
                "contracts_before":    n_total,
                "contracts_closed":    n_total,
                "contracts_remaining": 0,
                "fill_price":          fill_price,
                "pnl":                 round(pnl, 4),
            }
        except Exception as exc:
            logger.critical("[MANUAL] close_100_pct unhandled: %s", exc, exc_info=True)
            return {"ok": False, "error": str(exc)}
        finally:
            self._in_progress = False

    # ── Internal helpers ───────────────────────────────────────────────────────

    async def _do_partial_close(
        self,
        pos: Position,
        n_close: int,
        mark_price: float,
        action: str,
        t0: float,
        fsm_before: int,
    ) -> dict:
        n_before    = pos.contracts
        n_remaining = n_before - n_close
        fill_price  = mark_price
        mult        = 1 if pos.direction == "long" else -1
        pnl         = ((fill_price - pos.entry_price) * mult * n_close * self._cv
                       - self._fees(pos.entry_price, fill_price, n_close))
        slippage    = 0.0

        # Cancel ALL existing exit orders (stop, tp1, tp2) — we will re-place
        # only a correctly-sized stop.  This prevents mismatched order quantities.
        for oid in (pos.stop_order_id, pos.tp1_order_id, pos.tp2_order_id):
            if oid:
                await self._exec.cancel(oid)
        pos.stop_order_id = None
        pos.tp1_order_id  = None
        pos.tp2_order_id  = None

        # Update position: add the partial-close PnL to cumulative realized P&L so the
        # dashboard's "Realized P&L" reflects this manual close immediately.
        pos.cumulative_realized_pnl = getattr(pos, 'cumulative_realized_pnl', 0.0) + pnl
        pos.contracts = n_remaining

        # Credit balance so _save_balance() persists the correct value.
        if self._portfolio is not None:
            self._portfolio.credit_manual_close(pnl)

        # Record partial close to trades.jsonl + dashboard analytics.
        if self._perf_tracker is not None:
            stats = self._build_trade_stats(
                pos, n_close, fill_price, action, fsm_before,
            )
            self._perf_tracker.record_trade(stats)

        # Transition to RUNNER so trail logic continues with no further TP targets.
        # This is the safest state after a manual partial close: the remaining
        # contracts trail purely to the stop, and _update_stop will always place
        # orders for pos.contracts (= n_remaining).
        pos.fsm_state            = RUNNER
        pos.tp1_contracts        = 0
        pos.tp2_contracts        = 0
        pos.runner_contracts     = n_remaining
        pos.manual_partial_close = True   # signal dashboard: TP1/TP2 were cancelled, not filled

        # Place a fresh, correctly-sized stop order
        new_stop_id = None
        if n_remaining > 0:
            close_dir   = "short" if pos.direction == "long" else "long"
            new_stop_id = await self._exec.place_limit(
                close_dir, pos.stop, n_remaining,
                reduce_only=True, post_only=False,
            )
            pos.stop_order_id = new_stop_id

        latency_ms = (time.monotonic() - t0) * 1000

        # ── Consistency check ──────────────────────────────────────────────────
        self._check_consistency(pos, n_remaining, new_stop_id)

        record = {
            "timestamp":            time.time(),
            "action":               action,
            "contracts_before":     n_before,
            "contracts_closed":     n_close,
            "contracts_remaining":  n_remaining,
            "mark_price":           mark_price,
            "fill_price":           fill_price,
            "slippage":             slippage,
            "fsm_before":           _FSM_LABELS.get(fsm_before, str(fsm_before)),
            "fsm_after":            _FSM_LABELS.get(pos.fsm_state, str(pos.fsm_state)),
            "reason":               "Operator Override",
            "exchange_order_id":    "PAPER_MARKET",
            "exchange_response":    "OK",
            "execution_latency_ms": round(latency_ms, 2),
            "pnl":                  round(pnl, 4),
        }
        self._log_intervention(record)

        logger.warning(
            "[MANUAL] CLOSE 50%%: %s %d→%d contracts @ %.2f  P&L=%.4f  "
            "stop=%d@%.2f  new_fsm=%s",
            pos.direction, n_before, n_remaining, fill_price, pnl,
            n_remaining, pos.stop, _FSM_LABELS.get(pos.fsm_state, str(pos.fsm_state)),
        )

        await self._metrics.put({
            "event":               "manual_close_50",
            "ts":                  time.time(),
            "action":              action,
            "contracts_closed":    n_close,
            "contracts_remaining": n_remaining,
            "fill_price":          fill_price,
            "pnl":                 pnl,
            "reason":              "Operator Override",
        })

        return {
            "ok":                  True,
            "action":              action,
            "contracts_before":    n_before,
            "contracts_closed":    n_close,
            "contracts_remaining": n_remaining,
            "fill_price":          fill_price,
            "pnl":                 round(pnl, 4),
        }

    def _build_trade_stats(
        self,
        pos: "Position",
        n_contracts: int,
        fill_price: float,
        exit_reason: str,
        fsm_before: int,
    ) -> TradeStats:
        """Build a TradeStats record for a manual close so it appears in trades.jsonl."""
        now = time.time()
        # pos.opened_at is stamped with time.monotonic() (see trade_manager.on_entry) --
        # every other duration_s calculation in the codebase uses monotonic() to
        # match. Using time.time() here mixed clocks and produced a nonsensical
        # ~1.78 billion second duration on every manually-closed trade.
        duration_s = time.monotonic() - pos.opened_at

        # R-multiple: use actual contracted risk at entry (initial_stop from SizedSignal)
        sig = pos.entry_signal
        if sig is not None and hasattr(sig, "initial_stop") and pos.initial_contracts > 0:
            stop_dist = abs(pos.entry_price - sig.initial_stop)
            actual_risk = stop_dist * pos.initial_contracts * self._cv
        else:
            stop_dist = pos.risk_dollars / max(pos.initial_contracts, 1) / self._cv
            actual_risk = pos.risk_dollars

        mult = 1 if pos.direction == "long" else -1
        fees = self._fees(pos.entry_price, fill_price, n_contracts)
        pnl = (fill_price - pos.entry_price) * mult * n_contracts * self._cv - fees
        r_multiple = round(pnl / actual_risk, 4) if actual_risk > 0 else 0.0

        # MFE / MAE — dimensionless, normalized by stop_dist
        mfe_r = mae_r = 0.0
        if stop_dist > 0:
            if pos.mfe_price != pos.entry_price:
                mfe_r = round(abs(pos.mfe_price - pos.entry_price) / stop_dist, 4)
            if pos.mae_price != pos.entry_price:
                mae_r = -round(abs(pos.mae_price - pos.entry_price) / stop_dist, 4)

        entry_score = 0.0
        if sig is not None and hasattr(sig, "signal") and sig.signal is not None:
            entry_score = getattr(sig.signal, "score", 0.0)

        original_strategy = ""
        if sig is not None and hasattr(sig, "signal") and sig.signal is not None:
            original_strategy = getattr(sig.signal, "strategy_id", "")

        return TradeStats(
            direction=pos.direction,
            entry=pos.entry_price,
            exit=fill_price,
            contracts=n_contracts,
            pnl=round(pnl, 4),
            slippage_bps=0.0,
            duration_s=round(duration_s, 1),
            fsm_exit_state=fsm_before,
            ts=now,
            is_maker=False,
            strategy_id=f"manual({original_strategy})" if original_strategy else "manual",
            exit_reason=exit_reason,
            risk_dollars=pos.risk_dollars,
            r_multiple=r_multiple,
            fees=fees,
            position_id=getattr(pos, "position_id", 0),
            entry_score=entry_score,
            mfe_r=mfe_r,
            mae_r=mae_r,
            be_trigger_r=pos.be_trigger_r,
        )

    def _check_consistency(
        self,
        pos: "Position | None",
        expected_contracts: int,
        stop_order_id: "str | None",
    ) -> None:
        """Log CRITICAL if any quantity is inconsistent after a manual action."""
        if pos is None:
            return
        if pos.contracts != expected_contracts:
            logger.critical(
                "[MANUAL] CONSISTENCY FAIL: pos.contracts=%d expected=%d",
                pos.contracts, expected_contracts,
            )
        if stop_order_id and pos.contracts > 0:
            order = getattr(self._exec, "paper_orders", {}).get(stop_order_id)
            if order is not None and order.contracts != pos.contracts:
                logger.critical(
                    "[MANUAL] ORDER CONSISTENCY FAIL: stop_qty=%d pos.contracts=%d",
                    order.contracts, pos.contracts,
                )

    def _log_intervention(self, record: dict) -> None:
        """Append one row to logs/manual_interventions.csv."""
        try:
            os.makedirs(self._log_dir, exist_ok=True)
            write_header = not os.path.exists(self._csv_path)
            with open(self._csv_path, "a", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=_CSV_FIELDS, extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                writer.writerow(record)
        except Exception as exc:
            logger.error("[MANUAL] CSV log failed: %s", exc)

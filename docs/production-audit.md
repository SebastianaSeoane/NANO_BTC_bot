# Production Readiness Audit — NANO BTC Bot (BIT Futures)

**Date:** 2026-07-08
**Auditor:** System Architect Review
**Version:** Post-hardening (production-hardening branch)

---

## Executive Summary

The NANO BTC Bot is a functional paper-trading system with a well-structured signal pipeline, robust exit management, and good modular architecture. It is **not yet ready for live capital deployment** due to gaps in error recovery, position reconciliation, and operational tooling. The hardening pass addressed observability and monitoring; the gaps below are prerequisites for real money.

---

## 1. Architectural Weaknesses That Remain

### 1.1 Paper-Only Execution Layer
`execution.py` simulates fills via in-process price comparison. For live trading, every `place_limit()`, `cancel()`, and fill detection must be replaced with real Coinbase Derivatives API calls, order acknowledgment handling, and WebSocket `user` channel fill events. The paper layer has no concept of partial fills, queue position, or order rejection.

### 1.2 No Position Reconciliation on Startup
On restart, the bot starts fresh with no knowledge of open positions from a prior run (unless the `.env` balance was saved). If the bot crashes mid-trade, there is no reconciliation loop that reads live positions from the exchange, reconstructs FSM state, and re-arms stops and TP orders. Starting into an unknown position state is dangerous for live trading.

### 1.3 Single-Point-of-Failure Gateway
`CoinbaseGateway` is a single asyncio task. If it crashes and all reconnect attempts fail (> 6 retries), the bot enters an infinite reconnect loop but the `connected` flag stays False and no new signals are generated. There is no alerting mechanism (email, SMS, webhook) and no fallback data source. For unattended operation, an external watchdog is essential.

### 1.4 No Heartbeat to External Watchdog
The bot has an internal heartbeat check (WebSocket heartbeats), but there is no external dead-man's switch. If the Python process hangs (not crashes), all internal monitoring silently stops while the position remains open with no management.

### 1.5 Clock Synchronization Dependency
Signal generation relies on `time.monotonic()` for cooldowns and `time.time()` for timestamps. No NTP drift check is performed. On a machine with clock issues, the cooldown may fire incorrectly or structured log timestamps may be wrong. Low risk in practice, but not hardened.

---

## 2. Assumptions That Still Exist

| Assumption | Where | Risk if Wrong |
|---|---|---|
| BIT_INSTRUMENT constants match exchange spec | `instrument.py` compiled-in | Wrong PnL / stop distances if tick_size or contract_size changed by exchange |
| `mark_price` from ticker WS = fair value | `market_data.py` | Unrealised PnL, trail stops, and shutdown PnL all use this; spike = incorrect stop |
| Paper balance in `.env` survives crash | `main.py:_save_balance()` | Only saved on clean shutdown; crash loses the session's PnL |
| Single contract position (no multi-leg) | `execution.py`, `trade_manager.py` | Rollover opens a new contract; if old and new are open simultaneously, FSM breaks |
| Feature timestamps are exchange-issued | `feature_store.py` | If WS feed uses server time vs. local time, stale detection (`is_stale`) may fail |
| ContractManager front-month selection = correct front month | `contract_manager.py` | In thin markets near expiry, a back-month contract might be returned first |

---

## 3. Where Failures Could Still Occur

### 3.1 Rollover Window (Highest Risk)
The 2-day near-expiry block prevents new entries but does NOT guarantee zero slippage on the forced close. If BIT liquidity deteriorates sharply in the last 48 hours, the paper simulation fills at limit but a live order would fail or slip significantly.

### 3.2 WS Feed Interruption During Active Trade
If the WS reconnects while a position is open, the trail task continues using `_last_features[0]` (stale). The position is managed but with possibly outdated ATR and features. The reconnect does not refresh market state — the fill loop and trail resume from the last cached snapshot.

### 3.3 Coinbase Maintenance Windows
The MarketStatusMonitor polls every 2 minutes. A maintenance window shorter than 2 minutes could be missed entirely. The market status task is also the last line of defense — if it fails (exception in its loop), the bot defaults to `trading_available=True` (optimistic fail-open).

### 3.4 metrics_queue Backpressure
`metrics_queue` is unbounded. A failure in `metrics_task` (e.g., disk full) could cause the queue to grow without bound, eventually consuming all memory. The same applies to `diag_queue` (bounded at 500) and `shadow_queue` (bounded at 50) but not metrics.

### 3.5 Portfolio Monitor Circuit Breaker Race
`portfolio_monitor.halt` is set by circuit breakers (consecutive losses, daily drawdown). There is no lock between `halt = True` in portfolio_monitor and the signal_task reading it. In asyncio this is safe (single-threaded), but the check happens in `portfolio_monitor.supervisor_approve()` called from `risk.py`, not in `signal_task` directly — so a signal could reach `sized_queue` just before halt is set.

---

## 4. What Should Be Improved Before Live Trading

**Priority 1 (Blocking for live capital):**
1. Replace `execution.py` paper layer with real Coinbase Derivatives order placement via REST + user channel fills
2. Add startup position reconciliation loop — read live position from exchange, reconstruct FSM state
3. Add external alerting (webhook/SMS) on: WS down > 60s, halt triggered, rollover failure, consecutive losses
4. Implement dead-man's switch — write a heartbeat file every 60s; external process alerts if file is not updated

**Priority 2 (High value):**
5. Validate `BIT_INSTRUMENT` constants against live API at every startup (already added in Task 1 — verify spec fields from API response against compiled constants)
6. Add balance checkpoint to a database or durable file on every trade close (not only clean shutdown)
7. Add `metrics_queue` bound (e.g., maxsize=10_000) and a drop metric when full
8. Add reconnect-on-stale-data recovery: if `is_stale` for > 30s, force WS reconnect

**Priority 3 (Operational quality):**
9. Automated log rotation and alerting on disk usage
10. Grafana or similar dashboard consuming `logs/structured.jsonl` for real-time monitoring
11. Integration test that starts the full pipeline against a WS replay of saved market data
12. Formal backtesting framework that replays `deribit_bot_*.jsonl` logs through the current signal engine

---

## Conclusion

The bot is production-quality for **paper trading** under normal market conditions. For live capital:
- Execution and reconciliation are the critical blockers
- Monitoring gaps create unacceptable blind spots in unattended operation
- The strategy logic (signal, risk, exit) is sound and well-tested

Estimated engineering effort to reach live-capital readiness: 3–4 focused development sessions covering real execution, reconciliation, and alerting.

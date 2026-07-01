from __future__ import annotations
import math
from collections import deque
from datetime import datetime, timezone

from models import FeatureSnapshot, MarketSnapshot, Trade


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def _percentile_rank(value: float, history: deque) -> float:
    if not history:
        return 50.0
    lst = list(history)
    below = sum(1 for v in lst if v < value)
    return (below / len(lst)) * 100.0


class FeatureEngine:
    def __init__(self) -> None:
        self._bandwidth_history: deque[float] = deque(maxlen=500)
        self._atr_history: deque[float] = deque(maxlen=500)
        self._volume_history: deque[float] = deque(maxlen=500)
        self._prev_atr: float | None = None
        self._vwap_cum_pv: float = 0.0
        self._vwap_cum_vol: float = 0.0
        self._vwap_reset_date: str = ""
        self._volume_profile: dict[int, float] = {}
        self._vol_profile_reset_date: str = ""
        self._trades_processed_count: int = 0

    def _bollinger(self, candles: list, period: int = 20) -> tuple[float, float, float]:
        closes = [c.close for c in candles[-period:]]
        mid = sum(closes) / period
        std = _std(closes)
        return mid + 2 * std, mid, mid - 2 * std

    def _wilder_atr(self, candles: list) -> float:
        period = 14
        if self._prev_atr is None:
            trs = []
            for i in range(1, min(period + 1, len(candles))):
                h, l, pc = candles[i].high, candles[i].low, candles[i - 1].close
                trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            self._prev_atr = sum(trs) / len(trs) if trs else 0.0
        else:
            c, pc = candles[-1], candles[-2].close
            tr = max(c.high - c.low, abs(c.high - pc), abs(c.low - pc))
            self._prev_atr = self._prev_atr * (13 / 14) + tr * (1 / 14)
        return self._prev_atr

    def _update_vwap(self, trades: list[Trade]) -> float:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        if today != self._vwap_reset_date:
            self._vwap_cum_pv = 0.0
            self._vwap_cum_vol = 0.0
            self._vwap_reset_date = today
        for t in trades:
            self._vwap_cum_pv += t.price * t.size
            self._vwap_cum_vol += t.size
        return self._vwap_cum_pv / self._vwap_cum_vol if self._vwap_cum_vol > 0 else 0.0

    def _update_volume_profile(self, trades: list[Trade]) -> float:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        if today != self._vol_profile_reset_date:
            self._volume_profile.clear()
            self._vol_profile_reset_date = today
        for t in trades:
            bucket = int(t.price / 100) * 100
            self._volume_profile[bucket] = self._volume_profile.get(bucket, 0.0) + t.size
        if not self._volume_profile:
            return 0.0
        poc_bucket = max(self._volume_profile, key=self._volume_profile.__getitem__)
        return float(poc_bucket)

    def compute(self, snapshot: MarketSnapshot) -> FeatureSnapshot | None:
        if len(snapshot.candles_3m) < 20:
            return None

        candles = list(snapshot.candles_3m)
        trades = list(snapshot.last_trades)

        # ── Incremental trade slice for VWAP / volume profile ───────────────
        n_trades = len(trades)
        if self._trades_processed_count > n_trades:
            # Eviction: deque dropped old trades; restart from beginning
            self._trades_processed_count = 0
        new_trades = trades[self._trades_processed_count:]
        self._trades_processed_count = n_trades

        # ── OFI (top-5 levels) ──────────────────────────────────────────────
        bids5 = snapshot.bids[:5]
        asks5 = snapshot.asks[:5]
        bid_vol = sum(s for _, s in bids5)
        ask_vol = sum(s for _, s in asks5)
        total_book = bid_vol + ask_vol

        # Book-level derived metrics (weighted OFI, imbalance, pressure, ratio)
        weighted_ofi = (
            sum(s / (i + 1) for i, (_, s) in enumerate(bids5))
            - sum(s / (i + 1) for i, (_, s) in enumerate(asks5))
        )
        queue_imbalance = (bid_vol - ask_vol) / total_book if total_book > 0 else 0.0
        book_pressure = weighted_ofi / total_book if total_book > 0 else 0.0
        bid_ask_ratio = bid_vol / ask_vol if ask_vol > 0 else 1.0

        top5_bid_depth_usd = sum(p * s for p, s in bids5)
        top5_ask_depth_usd = sum(p * s for p, s in asks5)

        # ── Trade aggression (last 100) ──────────────────────────────────────
        recent = trades[-100:]
        buyer_vol = sum(t.size for t in recent if t.direction == "buy")
        seller_vol = sum(t.size for t in recent if t.direction == "sell")
        total_tv = buyer_vol + seller_vol
        aggressive_buy_pct = buyer_vol / total_tv if total_tv > 0 else 0.5
        aggressive_sell_pct = 1.0 - aggressive_buy_pct
        delta_vol = buyer_vol - seller_vol

        raw_ofi = bid_vol - ask_vol  # top-5 book imbalance

        # ── Bollinger Bands ──────────────────────────────────────────────────
        bb_upper, bb_mid, bb_lower = self._bollinger(candles)
        bandwidth = (bb_upper - bb_lower) / bb_mid if bb_mid > 0 else 0.0
        self._bandwidth_history.append(bandwidth)
        bandwidth_percentile = _percentile_rank(bandwidth, self._bandwidth_history)

        # ── ATR-14 (Wilder) ──────────────────────────────────────────────────
        atr_14 = self._wilder_atr(candles)
        self._atr_history.append(atr_14)
        atr_percentile = _percentile_rank(atr_14, self._atr_history)

        # ── Realized vol (20 bars, annualized at 3-min bars) ─────────────────
        if len(candles) >= 21:
            log_returns = [
                math.log(candles[-i - 1].close / candles[-i - 2].close)
                for i in range(20)
                if candles[-i - 2].close > 0
            ]
            realized_vol_20 = _std(log_returns) * math.sqrt(105120)
        else:
            realized_vol_20 = 0.0

        # ── Volume percentile ────────────────────────────────────────────────
        last_vol = candles[-1].volume
        self._volume_history.append(last_vol)
        volume_percentile = _percentile_rank(last_vol, self._volume_history)

        # ── VWAP + Volume Profile ────────────────────────────────────────────
        vwap = self._update_vwap(new_trades)
        poc_price = self._update_volume_profile(new_trades)

        # ── Spread ───────────────────────────────────────────────────────────
        mid = snapshot.mid_price or 1.0
        spread_bps = (snapshot.best_ask - snapshot.best_bid) / mid * 10000

        return FeatureSnapshot(
            timestamp=snapshot.timestamp,
            raw_ofi=raw_ofi,
            weighted_ofi=weighted_ofi,
            queue_imbalance=queue_imbalance,
            book_pressure=book_pressure,
            bid_ask_ratio=bid_ask_ratio,
            buyer_vol=buyer_vol,
            seller_vol=seller_vol,
            delta_vol=delta_vol,
            aggressive_buy_pct=aggressive_buy_pct,
            aggressive_sell_pct=aggressive_sell_pct,
            bb_upper=bb_upper,
            bb_mid=bb_mid,
            bb_lower=bb_lower,
            bandwidth=bandwidth,
            bandwidth_percentile=bandwidth_percentile,
            atr_14=atr_14,
            atr_percentile=atr_percentile,
            realized_vol_20=realized_vol_20,
            volume_percentile=volume_percentile,
            top5_bid_depth_usd=top5_bid_depth_usd,
            top5_ask_depth_usd=top5_ask_depth_usd,
            spread_bps=spread_bps,
            mark_price=snapshot.mark_price,
            funding_rate=snapshot.funding_rate,
            open_interest=snapshot.open_interest,
            open_interest_change=snapshot.open_interest_change,
            equity=snapshot.equity,
            vwap=vwap,
            poc_price=poc_price,
        )


FeatureStore = FeatureEngine  # backward-compat alias

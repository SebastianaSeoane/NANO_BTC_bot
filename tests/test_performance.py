import pytest
from models import TradeStats


def _stats(pnl: float, duration_s: float = 300.0,
           slippage_bps: float = 1.0, is_maker: bool = True) -> TradeStats:
    return TradeStats(
        direction="long", entry=50000.0,
        exit=50000.0 + pnl, contracts=1,
        pnl=pnl, slippage_bps=slippage_bps,
        duration_s=duration_s, fsm_exit_state=3,
        ts=1_700_000_000.0, is_maker=is_maker,
    )


def test_empty_summary_has_zero_trades():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    s = pt.summary()
    assert s["total_trades"] == 0
    assert s["win_rate"] is None


def test_win_rate():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["win_rate"] - 0.6) < 0.001


def test_profit_factor():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["profit_factor"] - 3.0) < 0.001  # 300 / 100


def test_expectancy():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    # (3*100 + 2*(-50)) / 5 = 200/5 = 40
    assert abs(s["expectancy"] - 40.0) < 0.001


def test_max_drawdown():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    pt.record_trade(_stats(100.0))
    pt.record_trade(_stats(-200.0))
    pt.record_trade(_stats(50.0))
    s = pt.summary()
    # cumulative: 100, -100, -50. Peak=100, trough=-100 → dd=200
    assert s["max_drawdown"] == pytest.approx(200.0)


def test_average_hold_time():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    pt.record_trade(_stats(10.0, duration_s=60.0))
    pt.record_trade(_stats(10.0, duration_s=120.0))
    pt.record_trade(_stats(10.0, duration_s=180.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    s = pt.summary()
    assert s["avg_hold_time_s"] == pytest.approx(96.0)


def test_maker_taker_ratio():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    for _ in range(4): pt.record_trade(_stats(10.0, is_maker=True))
    for _ in range(1): pt.record_trade(_stats(10.0, is_maker=False))
    s = pt.summary()
    assert s["maker_ratio"] == pytest.approx(0.8)

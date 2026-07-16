import pytest
from models import TradeStats
from performance import PerformanceTracker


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
    pt = PerformanceTracker()
    s = pt.summary()
    assert s["total_trades"] == 0
    assert s["win_rate"] is None


def test_win_rate():
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["win_rate"] - 60.0) < 0.1   # percentage: 60.0, not ratio 0.6


def test_profit_factor():
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    assert abs(s["profit_factor"] - 3.0) < 0.001  # 300 / 100


def test_expectancy():
    pt = PerformanceTracker()
    for _ in range(3): pt.record_trade(_stats(100.0))
    for _ in range(2): pt.record_trade(_stats(-50.0))
    s = pt.summary()
    # (3*100 + 2*(-50)) / 5 = 200/5 = 40
    assert abs(s["expectancy"] - 40.0) < 0.001


def test_max_drawdown():
    pt = PerformanceTracker()
    pt.record_trade(_stats(100.0))
    pt.record_trade(_stats(-200.0))
    pt.record_trade(_stats(50.0))
    s = pt.summary()
    # cumulative: 100, -100, -50. Peak=100, trough=-100 → dd=200
    assert s["max_drawdown"] == pytest.approx(200.0)


def test_average_hold_time():
    pt = PerformanceTracker()
    pt.record_trade(_stats(10.0, duration_s=60.0))
    pt.record_trade(_stats(10.0, duration_s=120.0))
    pt.record_trade(_stats(10.0, duration_s=180.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    pt.record_trade(_stats(-10.0, duration_s=60.0))
    s = pt.summary()
    assert s["avg_hold_time_s"] == pytest.approx(96.0)


def test_maker_taker_ratio():
    pt = PerformanceTracker()
    for _ in range(4): pt.record_trade(_stats(10.0, is_maker=True))
    for _ in range(1): pt.record_trade(_stats(10.0, is_maker=False))
    s = pt.summary()
    assert s["maker_ratio"] == pytest.approx(0.8)


# ── Position grouping (regression: TP1/TP2/runner partials inflated win rate) ─

def _leg(pnl: float, ts: float, position_id: int = 0, exit_reason: str = "Stop",
         duration_s: float = 300.0) -> TradeStats:
    return TradeStats(
        direction="long", entry=50000.0, exit=50000.0 + pnl, contracts=1,
        pnl=pnl, slippage_bps=1.0, duration_s=duration_s, fsm_exit_state=0,
        ts=ts, exit_reason=exit_reason, position_id=position_id,
    )


def test_partial_win_then_be_stop_loss_nets_to_one_winning_trade():
    """TP1 win (+30) then a breakeven-stop loss (-2) on the SAME position must
    count as ONE net-positive trade, not 1 win + 1 loss."""
    pt = PerformanceTracker()
    pt.record_trade(_leg(30.0, ts=1.0, position_id=555, exit_reason="TP1"))
    pt.record_trade(_leg(-2.0, ts=2.0, position_id=555, exit_reason="BE Stop"))
    s = pt.summary()
    assert s["total_trades"] == 1
    assert s["win_rate"] == pytest.approx(100.0)
    assert s["total_pnl"] == pytest.approx(28.0)


def test_position_id_zero_rows_counted_independently():
    """Legacy/standalone rows (position_id==0) must NEVER be grouped with each
    other just because they share the default id."""
    pt = PerformanceTracker()
    pt.record_trade(_leg(10.0, ts=1.0, position_id=0))
    pt.record_trade(_leg(-10.0, ts=2.0, position_id=0))
    s = pt.summary()
    assert s["total_trades"] == 2
    assert s["win_rate"] == pytest.approx(50.0)


def test_mixed_grouped_and_standalone_trades():
    pt = PerformanceTracker()
    pt.record_trade(_leg(20.0, ts=1.0, position_id=1))   # TP1 of position 1
    pt.record_trade(_leg(-5.0, ts=2.0, position_id=1))    # BE stop of position 1 → net +15
    pt.record_trade(_leg(-8.0, ts=3.0, position_id=0))    # standalone full stop
    s = pt.summary()
    assert s["total_trades"] == 2   # 1 grouped position + 1 standalone
    assert s["win_rate"] == pytest.approx(50.0)   # 1 win (+15), 1 loss (-8)
    assert s["total_pnl"] == pytest.approx(7.0)


def test_exit_reasons_breakdown_stays_per_leg_not_grouped():
    """Exit-reason breakdown must still show BOTH legs of a grouped position —
    grouping is only for win-rate/pnl aggregates, not for hiding partial exits."""
    pt = PerformanceTracker()
    pt.record_trade(_leg(20.0, ts=1.0, position_id=1, exit_reason="TP1"))
    pt.record_trade(_leg(-5.0, ts=2.0, position_id=1, exit_reason="BE Stop"))
    s = pt.summary()
    assert s["exit_reasons"]["TP1"]["count"] == 1
    assert s["exit_reasons"]["BE Stop"]["count"] == 1


def test_grouped_trade_uses_final_leg_duration_and_exit_reason():
    pt = PerformanceTracker()
    pt.record_trade(_leg(20.0, ts=1.0, position_id=7, duration_s=60.0, exit_reason="TP1"))
    pt.record_trade(_leg(5.0, ts=2.0, position_id=7, duration_s=900.0, exit_reason="Trail Stop"))
    s = pt.summary()
    assert s["total_trades"] == 1
    assert s["avg_hold_time_s"] == pytest.approx(900.0)   # final leg's duration, not summed/averaged

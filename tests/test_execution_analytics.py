from __future__ import annotations
import time
import pytest
from models import ExecutionRecord


def _record(
    signal_ts=1000.0,
    submit_ts=1000.1,
    fill_ts=1000.5,
    expected=62000.0,
    fill=62000.0,
    is_maker=True,
    direction="long",
    contracts=10,
    tick_size=5.0,
):
    slippage_ticks = (fill - expected) / tick_size * (1 if direction == "long" else -1)
    return ExecutionRecord(
        signal_ts=signal_ts,
        submit_ts=submit_ts,
        fill_ts=fill_ts,
        expected_price=expected,
        fill_price=fill,
        slippage_ticks=slippage_ticks,
        latency_ms=(fill_ts - submit_ts) * 1000,
        is_maker=is_maker,
        direction=direction,
        contracts=contracts,
    )


def test_execution_record_fields():
    r = _record(expected=62000.0, fill=62005.0, direction="long", tick_size=5.0)
    assert r.slippage_ticks == pytest.approx(1.0)
    assert r.latency_ms == pytest.approx(400.0)
    assert r.is_maker is True


def test_execution_analytics_records_and_summary():
    from execution_analytics import ExecutionAnalytics
    ea = ExecutionAnalytics()
    ea.record(_record(expected=62000.0, fill=62000.0))
    ea.record(_record(expected=62000.0, fill=62005.0, direction="long", tick_size=5.0))
    assert len(ea.records) == 2
    s = ea.summary()
    assert s["total_fills"] == 2
    assert "avg_latency_ms" in s
    assert "avg_slippage_ticks" in s
    assert "maker_rate_pct" in s


def test_analytics_maker_rate():
    from execution_analytics import ExecutionAnalytics
    ea = ExecutionAnalytics()
    ea.record(_record(is_maker=True))
    ea.record(_record(is_maker=True))
    ea.record(_record(is_maker=False))
    s = ea.summary()
    assert s["maker_rate_pct"] == pytest.approx(66.67, abs=0.1)


def test_analytics_avg_latency():
    from execution_analytics import ExecutionAnalytics
    ea = ExecutionAnalytics()
    ea.record(_record(submit_ts=0.0, fill_ts=0.4))   # 400ms
    ea.record(_record(submit_ts=0.0, fill_ts=0.2))   # 200ms
    s = ea.summary()
    assert s["avg_latency_ms"] == pytest.approx(300.0)


def test_analytics_empty_summary():
    from execution_analytics import ExecutionAnalytics
    ea = ExecutionAnalytics()
    s = ea.summary()
    assert s["total_fills"] == 0
    assert s["avg_latency_ms"] is None


def test_analytics_capped_at_1000_records():
    from execution_analytics import ExecutionAnalytics
    ea = ExecutionAnalytics(max_records=100)
    for _ in range(150):
        ea.record(_record())
    assert len(ea.records) == 100

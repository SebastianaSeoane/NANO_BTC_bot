# tests/test_diagnostics.py
import tempfile, os
from diagnostics import DiagnosticsCollector


def _make_dc() -> DiagnosticsCollector:
    d = tempfile.mkdtemp()
    return DiagnosticsCollector(d)


def _eval(stage: str, candidates: list[str] | None = None) -> dict:
    return {
        "ts": 1_000_000.0,
        "stage": stage,
        "reason": stage,
        "regime": "A",
        "squeeze": False,
        "long_score": 50.0,
        "short_score": 50.0,
        "bandwidth_pct": 15.0,
        "volume_pct": 60.0,
        "ofi": 10.0,
        "aggressive_buy_pct": 0.55,
        "spread_bps": 3.0,
        "funding_rate": 0.0,
        "atr": 200.0,
        "candidates": candidates or [],
    }


def test_strategy_trigger_counts_empty_initially():
    dc = _make_dc()
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"] == {}


def test_strategy_trigger_counts_single_strategy():
    dc = _make_dc()
    dc.record_eval(_eval("no_strategy", candidates=[]))
    dc.record_eval(_eval("accepted", candidates=["compression_breakout"]))
    dc.record_eval(_eval("spread", candidates=["compression_breakout"]))
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"]["compression_breakout"] == 2


def test_strategy_trigger_counts_two_strategies():
    dc = _make_dc()
    dc.record_eval(_eval("accepted", candidates=["compression_breakout", "trend_continuation"]))
    dc.record_eval(_eval("accepted", candidates=["trend_continuation"]))
    stats = dc.get_stats()
    assert stats["strategy_trigger_counts"]["compression_breakout"] == 1
    assert stats["strategy_trigger_counts"]["trend_continuation"] == 2


def test_no_strategy_stage_counted():
    dc = _make_dc()
    dc.record_eval(_eval("no_strategy"))
    stats = dc.get_stats()
    assert stats["filter_counts"].get("no_strategy", 0) == 1


def test_stages_includes_no_strategy():
    from diagnostics import STAGES
    assert "no_strategy" in STAGES
    assert "no_squeeze" not in STAGES
    assert "score" not in STAGES


def test_per_strategy_summary_empty():
    from performance import PerformanceTracker
    pt = PerformanceTracker()
    assert pt.per_strategy_summaries() == {}


def test_per_strategy_summary_separates_strategies():
    from performance import PerformanceTracker
    from models import TradeStats

    pt = PerformanceTracker()
    t1 = TradeStats(direction="long", entry=100_000.0, exit=101_000.0,
                    contracts=5, pnl=50.0, slippage_bps=0.0, duration_s=300.0,
                    fsm_exit_state=3, ts=1_000_000.0, strategy_id="compression_breakout")
    t2 = TradeStats(direction="short", entry=100_000.0, exit=99_000.0,
                    contracts=5, pnl=50.0, slippage_bps=0.0, duration_s=600.0,
                    fsm_exit_state=3, ts=1_000_001.0, strategy_id="trend_continuation")
    t3 = TradeStats(direction="long", entry=100_000.0, exit=100_500.0,
                    contracts=5, pnl=-30.0, slippage_bps=0.0, duration_s=200.0,
                    fsm_exit_state=0, ts=1_000_002.0, strategy_id="compression_breakout")
    pt.record_trade(t1)
    pt.record_trade(t2)
    pt.record_trade(t3)

    summaries = pt.per_strategy_summaries()
    assert "compression_breakout" in summaries
    assert "trend_continuation"   in summaries
    assert summaries["compression_breakout"]["total_trades"] == 2
    assert summaries["trend_continuation"]["total_trades"]   == 1
    assert abs(summaries["compression_breakout"]["total_pnl"] - 20.0) < 0.01
    assert abs(summaries["trend_continuation"]["total_pnl"]   - 50.0) < 0.01

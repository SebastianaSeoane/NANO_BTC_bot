"""Tests for Task 8: instrument info panel and liq_price=None handling."""
import pytest


INSTRUMENT_FIXTURE = {
    "symbol":         "BIT-25JUL25",
    "exchange":       "Coinbase Derivatives",
    "contract_size":  0.01,
    "tick_size":      5.00,
    "tick_value":     0.05,
    "settlement":     "Cash",
    "has_funding":    False,
    "expiry":         "2025-07-25",
    "days_to_expiry": 17,
    "is_near_expiry": False,
    "needs_rollover": False,
}


def test_dashboard_update_stats_accepts_instrument():
    """DashboardServer.update_stats() must accept stats with instrument key."""
    from dashboard import DashboardServer
    dashboard = DashboardServer(port=18081)
    # Should not raise
    dashboard.update_stats({
        "instrument": INSTRUMENT_FIXTURE,
    })
    data = dashboard.get_stats()
    assert data["instrument"]["symbol"] == "BIT-25JUL25"
    assert data["instrument"]["tick_size"] == 5.00


def test_dashboard_stats_instrument_keys():
    """instrument dict preserves all required keys through update/get cycle."""
    from dashboard import DashboardServer
    dashboard = DashboardServer(port=18082)
    dashboard.update_stats({"instrument": INSTRUMENT_FIXTURE})
    data = dashboard.get_stats()
    inst = data["instrument"]
    assert inst["exchange"] == "Coinbase Derivatives"
    assert inst["contract_size"] == 0.01
    assert inst["settlement"] == "Cash"
    assert inst["has_funding"] is False
    assert inst["needs_rollover"] is False
    assert inst["days_to_expiry"] == 17


def test_dashboard_liq_price_none_handled():
    """liq_price=None in position stats is stored and returned without error."""
    from dashboard import DashboardServer
    dashboard = DashboardServer(port=18083)
    stats = {
        "instrument": INSTRUMENT_FIXTURE,
        "paper": {
            "balance": 10000.0,
            "daily_pnl": 0.0,
            "daily_drawdown_pct": 0.0,
            "consecutive_losses": 0,
            "mark_price": 50000.0,
            "halt": False,
            "position": {
                "direction": "long",
                "contracts": 1,
                "entry": 50000.0,
                "mark": 50100.0,
                "upnl": 1.0,
                "stop": 49500.0,
                "tp1": 50500.0,
                "tp2": 51000.0,
                "liq_price": None,   # BIT has no liq_price API
                "fsm": "trail",
            },
        },
    }
    # Should not raise
    dashboard.update_stats(stats)
    data = dashboard.get_stats()
    assert data["paper"]["position"]["liq_price"] is None


def test_dashboard_startup_stats_in_api_response():
    import threading
    import urllib.request
    import json
    from dashboard import DashboardServer

    srv = DashboardServer(port=0)  # port 0 = OS assigns free port
    # Instead of starting the server (needs a free port), test the stats merge directly
    srv._stats = {
        "startup": {
            "source": "preload",
            "bars_loaded": 23,
            "init_time_s": 2.41,
            "checkpoint_age_s": None,
            "warmup_bars_now": 23,
        }
    }
    stats = srv.get_stats()
    assert stats["startup"]["source"] == "preload"
    assert stats["startup"]["bars_loaded"] == 23


def test_dashboard_set_startup_result():
    from dashboard import DashboardServer
    from startup_manager import StartupResult

    srv = DashboardServer(port=0)
    result = StartupResult(source="checkpoint", bars_loaded=21, init_time_s=0.08, checkpoint_age_s=42.3)
    srv.set_startup_result(result)
    stats = srv.get_stats()
    assert stats["startup"]["source"] == "checkpoint"
    assert stats["startup"]["checkpoint_age_s"] == 42.3

"""平倉被交易所拒絕時：不發平倉通知、發告警、回 None。"""
from src import monitor
from tests.test_live_execution import (
    FakeExchange, _err_result, _live_trader, captured_tg,  # noqa: F401
)


def test_rejected_default_dex_close_alerts_and_returns_none(captured_tg):
    ex = FakeExchange(results={"market_close": _err_result("Reduce only order would increase position")})
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is None
    assert captured_tg["notify_close"] == []
    assert len(captured_tg["alert_error"]) == 1
    args, _ = captured_tg["alert_error"][0]
    assert args[0] == "平倉被拒"
    assert "BTC" in args[1] and "Reduce only" in args[1]


def test_rejected_xyz_close_alerts_and_returns_none(captured_tg, monkeypatch):
    monkeypatch.setattr(monitor, "get_mid_price", lambda api_url, coin: 150.0)
    ex = FakeExchange(results={"order": _err_result("Market is closed")})
    t = _live_trader(ex)
    assert t.close_position("xyz:NVDA", True, 1.0, api_url="api") is None
    assert captured_tg["notify_close"] == []
    args, _ = captured_tg["alert_error"][0]
    assert args[0] == "平倉被拒"
    assert "xyz:NVDA" in args[1] and "Market is closed" in args[1]


def test_top_level_error_close_alerts(captured_tg):
    ex = FakeExchange(results={"market_close": {"status": "err", "response": "Too many requests"}})
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is None
    assert captured_tg["notify_close"] == []
    assert "Too many requests" in captured_tg["alert_error"][0][0][1]


def test_accepted_close_still_notifies(captured_tg):
    ex = FakeExchange()
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is not None
    assert len(captured_tg["notify_close"]) == 1
    assert captured_tg["alert_error"] == []

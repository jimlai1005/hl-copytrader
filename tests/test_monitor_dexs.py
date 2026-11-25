"""list_perp_dexs 與 get_trader_state / get_trader_open_orders 的 dexs 參數。"""
from src import monitor


def _empty_state():
    return {"marginSummary": {"accountValue": "0"}, "assetPositions": []}


def test_list_perp_dexs_skips_default_and_returns_names(monkeypatch):
    monkeypatch.setattr(monitor, "_post", lambda api, payload: [
        None, {"name": "xyz"}, {"name": "flx"}, {"name": ""}, "junk",
    ])
    assert monitor.list_perp_dexs("api") == ["xyz", "flx"]


def test_get_trader_state_queries_only_given_dexs(monkeypatch):
    seen = []

    def post(api, payload):
        seen.append(payload.get("dex", ""))
        return _empty_state()

    monkeypatch.setattr(monitor, "_post", post)
    monkeypatch.setattr(monitor, "EXTRA_DEXS", ["xyz"])
    monitor.get_trader_state("api", "0xabc", dexs=["flx", "vntl"])
    assert seen == ["", "flx", "vntl"]          # 預設 dex ＋ 指定的兩個，不含 EXTRA_DEXS


def test_get_trader_state_default_dexs_is_extra_dexs(monkeypatch):
    seen = []
    monkeypatch.setattr(monitor, "_post",
                        lambda api, payload: seen.append(payload.get("dex", "")) or _empty_state())
    monkeypatch.setattr(monitor, "EXTRA_DEXS", ["xyz"])
    monitor.get_trader_state("api", "0xabc")
    assert seen == ["", "xyz"]


def test_get_trader_open_orders_queries_only_given_dexs(monkeypatch):
    seen = []
    monkeypatch.setattr(monitor, "_post",
                        lambda api, payload: seen.append(payload.get("dex", "")) or [])
    monkeypatch.setattr(monitor, "EXTRA_DEXS", ["xyz"])
    orders, failed = monitor.get_trader_open_orders("api", "0xabc", dexs=["flx"])
    assert seen == ["", "flx"] and orders == [] and failed == set()


def test_get_my_state_forwards_dexs(monkeypatch):
    seen = []
    monkeypatch.setattr(monitor, "_post",
                        lambda api, payload: seen.append(payload.get("dex", "")) or _empty_state())
    monitor.get_my_state("api", "0xabc", dexs=["io"])
    assert seen == ["", "io"]

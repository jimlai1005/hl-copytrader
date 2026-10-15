"""調降 isolated 槓桿前自動補保證金（plan docs/plans/2026-10-14-isolated-margin-topup.md）。"""
import pytest

from src import instrument, monitor, resilience
from src.resilience import VERIFIED_OK


# ── Task 1：純函式 ───────────────────────────────────────────────
def test_topup_matches_live_incident_numbers():
    # 2026-10-15 實跑數字：posValue / marginUsed / 目標槓桿 → 補額
    assert instrument.isolated_margin_topup(30.05, 6.96, 1) == pytest.approx(24.59, abs=0.01)   # DELL
    assert instrument.isolated_margin_topup(29.93, 5.13, 3) == pytest.approx(6.35, abs=0.01)    # SNDK
    assert instrument.isolated_margin_topup(33.63, 4.03, 3) == pytest.approx(8.68, abs=0.01)    # SMSN


def test_topup_zero_when_margin_already_sufficient():
    assert instrument.isolated_margin_topup(30.0, 31.5, 1) == 0.0     # 已夠 → 不補
    assert instrument.isolated_margin_topup(30.0, 30.0, 1) == 0.0     # 剛好夠 → 不補（不為了緩衝多付）


def test_topup_buffer_scales_with_size():
    # 大部位：緩衝取 2%（100）而非固定 1.5
    assert instrument.isolated_margin_topup(10000.0, 100.0, 2) == pytest.approx(5000.0, abs=0.01)


def test_topup_defensive_inputs():
    assert instrument.isolated_margin_topup(0.0, 0.0, 1) == 0.0
    assert instrument.isolated_margin_topup(30.0, 5.0, 0) == 0.0
    assert instrument.isolated_margin_topup(30.0, 5.0, -1) == 0.0


# ── Task 1：monitor 部位 dict 帶 margin_used ─────────────────────
def test_parse_positions_carries_margin_used():
    data = {"assetPositions": [{"type": "oneWay", "position": {
        "coin": "xyz:DELL", "szi": "0.06", "entryPx": "513.01",
        "leverage": {"type": "isolated", "value": 4, "rawUsd": "-23.09"},
        "positionValue": "30.05", "unrealizedPnl": "-0.86", "marginUsed": "6.96",
    }}]}
    pos = monitor._parse_positions(data, dex="xyz")["xyz:DELL"]
    assert pos["margin_used"] == pytest.approx(6.96)
    assert pos["notional"] == pytest.approx(30.05)
    assert pos["leverage"] == 4 and pos["leverage_type"] == "isolated"


def test_parse_positions_margin_used_defaults_to_zero():
    data = {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.1", "leverage": {"type": "cross", "value": 40}}}]}
    assert monitor._parse_positions(data)["BTC"]["margin_used"] == 0.0


# ── Task 1：ResilientExchange.update_isolated_margin ────────────
class _FakeSDK:
    def __init__(self, fail=0):
        self.fail = fail; self.calls = 0
    def update_isolated_margin(self, amount, name):
        self.calls += 1
        if self.calls <= self.fail:
            raise ConnectionError("Connection reset by peer")
        return {"status": "ok", "response": {"type": "default"}}


def test_wrapper_topup_verify_true_skips_resend():
    sdk = _FakeSDK(fail=99)
    rex = resilience.ResilientExchange(sdk)
    assert rex.update_isolated_margin(24.59, "xyz:DELL", _verify=lambda: True) == VERIFIED_OK
    assert sdk.calls == 1                       # 驗證已送達 → 不重送（避免重複補錢）


def test_wrapper_topup_verify_false_resends():
    sdk = _FakeSDK(fail=1)
    rex = resilience.ResilientExchange(sdk)
    res = rex.update_isolated_margin(24.59, "xyz:DELL", _verify=lambda: False)
    assert res["status"] == "ok" and sdk.calls == 2


def test_wrapper_topup_without_verify_does_not_retry():
    sdk = _FakeSDK(fail=99)
    rex = resilience.ResilientExchange(sdk)
    with pytest.raises(ConnectionError):
        rex.update_isolated_margin(24.59, "xyz:DELL")
    assert sdk.calls == 1


def test_wrapper_topup_strips_verify_before_sdk():
    class Strict:
        def update_isolated_margin(self, amount, name):   # 不接受 _verify
            return {"status": "ok"}
    rex = resilience.ResilientExchange(Strict())
    assert rex.update_isolated_margin(1.0, "xyz:DELL", _verify=lambda: True)["status"] == "ok"


# ── Task 2：Trader 閘門 ─────────────────────────────────────────
import src.telegram as telegram
from src import trader as trader_mod
from src.trader import Trader

ME = "0x1A1d5eF3256e1A7de2db2082D7A1eEb976c90111"
NOW = 1_800_000_000.0


class FakeInfo:
    def meta(self, dex=""):
        if dex == "xyz":
            return {"universe": [{"name": "xyz:DELL", "szDecimals": 2, "maxLeverage": 10}]}
        return {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}


class TopupExchange:
    """記錄呼叫順序；可指定 update_isolated_margin / update_leverage 的回應。"""
    def __init__(self, topup=None, lev=None):
        self.calls = []
        self.topup = topup or {"status": "ok", "response": {"type": "default"}}
        self.lev = lev or {"status": "ok", "response": {"type": "default"}}
    def update_isolated_margin(self, amount, name):
        self.calls.append(("update_isolated_margin", amount, name)); return self.topup
    def update_leverage(self, leverage, coin, is_cross):
        self.calls.append(("update_leverage", leverage, coin, is_cross)); return self.lev
    def market_open(self, *a, **k):
        self.calls.append(("market_open",)); return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.06", "avgPx": "500"}}]}}}


def _held(lev=4, notional=30.05, margin=6.96, lev_type="isolated"):
    return {"coin": "xyz:DELL", "side": "long", "size": 0.06, "notional": notional,
            "leverage": lev, "leverage_type": lev_type, "margin_used": margin, "unrealized_pnl": 0.0}


def _live(ex, monkeypatch, alerts=None):
    monkeypatch.setattr(telegram, "alert_error", lambda et, d, extra="": (alerts if alerts is not None else []).append((et, d, extra)))
    t = Trader(ex, FakeInfo(), live_trading=True)
    t._sz_dec = {"xyz:DELL": 2}
    return t


def _names(ex):
    return [c[0] for c in ex.calls]


def test_prepare_entry_tops_up_before_decreasing_leverage(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4), my_address=ME, api_url="api") is True
    assert ex.calls == [("update_isolated_margin", pytest.approx(24.59, abs=0.01), "xyz:DELL"),
                        ("update_leverage", 1, "xyz:DELL", False)]      # 先補錢、後調槓桿


def test_prepare_entry_no_topup_when_same_or_higher_leverage(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    assert t.prepare_entry("xyz:DELL", 4, False, "掛單", held=_held(4)) is True
    assert _names(ex) == ["update_leverage"]
    ex.calls.clear(); t._lev_set.clear()
    assert t.prepare_entry("xyz:DELL", 4, False, "掛單", held=_held(3)) is True   # 持有 3 → 要 4（entry_leverage 不會給，但閘門不補錢）
    assert _names(ex) == ["update_leverage"]


def test_prepare_entry_no_topup_without_position_or_cross(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=None) is True            # 新開倉：無部位不必補
    assert t.prepare_entry("BTC", 5, True, "掛單", held=_held(40, lev_type="cross")) is True   # cross 不補
    assert _names(ex) == ["update_leverage", "update_leverage"]


def test_prepare_entry_no_topup_when_margin_sufficient(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4, notional=30.0, margin=31.5)) is True
    assert _names(ex) == ["update_leverage"]


def test_topup_failure_blocks_entry_alerts_and_backs_off(monkeypatch):
    clock = {"t": NOW}
    monkeypatch.setattr(trader_mod.time, "time", lambda: clock["t"])
    alerts = []
    ex = TopupExchange(topup={"status": "err", "response": "Insufficient spot balance"})
    t = _live(ex, monkeypatch, alerts)
    for _ in range(3):                                                   # 同一輪三張 DELL 單
        assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is False
    assert _names(ex) == ["update_isolated_margin"]                      # 只打一次交易所、沒碰 update_leverage
    assert len(alerts) == 1 and alerts[0][0] == "補保證金失敗"
    assert "xyz:DELL" in alerts[0][1] and "1x" in alerts[0][1]           # detail 穩定（進 dedup key）
    assert "24.59" in alerts[0][2] and "Insufficient" in alerts[0][2]    # 金額與原始錯誤放 extra
    clock["t"] += trader_mod._LEV_FAIL_TTL + 1
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is False
    assert _names(ex) == ["update_isolated_margin", "update_isolated_margin"]   # 退避過期才再試


def test_topup_exception_is_handled_like_err(monkeypatch):
    class Boom(TopupExchange):
        def update_isolated_margin(self, amount, name):
            self.calls.append(("update_isolated_margin",)); raise RuntimeError("boom")
    alerts = []
    ex = Boom()
    t = _live(ex, monkeypatch, alerts)
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is False
    assert _names(ex) == ["update_isolated_margin"]
    assert alerts and alerts[0][0] == "補保證金失敗"


def test_leverage_cache_hit_skips_topup(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is True
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is True
    assert _names(ex) == ["update_isolated_margin", "update_leverage"]   # 第二次全部走快取


def test_dry_run_topup_is_logged_only(dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    assert dry_trader.prepare_entry("xyz:DELL", 1, False, "掛單", held=_held(4)) is True   # exchange=None 也不炸


def test_open_position_passes_held_to_gate(monkeypatch):
    ex = TopupExchange()
    t = _live(ex, monkeypatch)
    monkeypatch.setattr(trader_mod, "_position_exists", lambda *a: True)
    t.open_position("xyz:DELL", True, 0.06, 1, False, entry_px=500.0, my_address=ME, api_url="api", held=_held(4))
    assert _names(ex) == ["update_isolated_margin", "update_leverage", "market_open"]


def test_adjust_position_add_passes_held(monkeypatch, dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    seen = {}
    monkeypatch.setattr(dry_trader, "open_position", lambda *a, **kw: seen.update(kw))
    held = _held(4)
    dry_trader.adjust_position("xyz:DELL", 0.06, 0.12, "long", "long", 1, False,
                               entry_px=500.0, my_address=ME, api_url="api", held=held)
    assert seen["held"] is held
    assert seen["my_address"] == ME and seen["api_url"] == "api"


def test_adjust_position_reversal_opens_without_held(monkeypatch, dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    seen = {}
    monkeypatch.setattr(dry_trader, "close_position", lambda *a, **kw: None)
    monkeypatch.setattr(dry_trader, "open_position", lambda *a, **kw: seen.update(kw))
    dry_trader.adjust_position("xyz:DELL", 0.06, 0.06, "long", "short", 1, False,
                               entry_px=500.0, my_address=ME, api_url="api", held=_held(4))
    assert seen.get("held") is None                                      # 平掉後再開：無部位不必補（反向分支不傳 held）


def test_margin_topped_up_verify_semantics(monkeypatch):
    import src.monitor as mon
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {"xyz:DELL": _held(4, margin=31.5)}})
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", 29.0) is True
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", 40.0) is False
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {}})
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", 29.0) is True    # 部位不見 → 假設已送達，不重補
    def boom(api, addr): raise RuntimeError("down")
    monkeypatch.setattr(mon, "get_my_state", boom)
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", 29.0) is True    # 查不到 → 假設已送達
    assert trader_mod._margin_topped_up("", "", "xyz:DELL", 29.0) is True       # 缺位址 → 假設已送達

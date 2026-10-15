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


# ── Task 3：orders / sync 接線 ───────────────────────────────────
from src import orders, sync


def _target_order(coin="xyz:DELL", px=483.0):
    return {"coin": coin, "is_buy": True, "size": 40.0, "limit_px": px, "trigger_px": 0.0,
            "reduce_only": False, "is_trigger": False, "tpsl": None, "is_market": False,
            "tif": "Gtc", "order_type_name": "Limit"}


def test_build_desired_carries_held_pos(dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    held = _held(4)
    desired, *_ = orders._build_desired(dry_trader, [_target_order()], 0.0015,
                                        my_positions={"xyz:DELL": held},
                                        target_positions={"xyz:DELL": {"leverage": 1}})
    assert desired[0]["held_pos"] is held
    assert desired[0]["held_leverage"] == 4 and desired[0]["target_leverage"] == 1


def test_build_desired_held_pos_none_without_position(dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    desired, *_ = orders._build_desired(dry_trader, [_target_order()], 0.0015,
                                        my_positions={}, target_positions={})
    assert desired[0]["held_pos"] is None


def test_set_entry_leverage_forwards_held_and_address(monkeypatch, dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    seen = {}
    monkeypatch.setattr(dry_trader, "prepare_entry", lambda coin, lev, is_cross, what, **kw: seen.update(kw) or True)
    held = _held(4)
    spec = {"coin": "xyz:DELL", "reduce_only": False, "target_leverage": 1, "held_leverage": 4, "held_pos": held}
    assert orders._set_entry_leverage(dry_trader, spec, my_address=ME, api_url="api") is True
    assert seen["held"] is held and seen["my_address"] == ME and seen["api_url"] == "api"


def test_set_entry_leverage_tolerates_legacy_spec(monkeypatch, dry_trader):
    dry_trader._sz_dec["xyz:DELL"] = 2
    seen = {}
    monkeypatch.setattr(dry_trader, "prepare_entry", lambda coin, lev, is_cross, what, **kw: seen.update(kw) or True)
    spec = {"coin": "xyz:DELL", "reduce_only": False, "target_leverage": 0, "held_leverage": 0}   # 舊格式無 held_pos
    assert orders._set_entry_leverage(dry_trader, spec) is True
    assert seen["held"] is None


def test_reconcile_passes_address_to_gate_on_all_three_paths(monkeypatch):
    """改單前、重掛、驗證重試補缺三條路徑都帶位址（否則 verify 退化為『假設已送達』）。"""
    ex = TopupExchange()
    ex.modify_order = lambda *a, **k: ex.calls.append(("modify_order",)) or {"status": "ok", "response": {"data": {"statuses": [{}]}}}
    ex.cancel = lambda coin, oid: ex.calls.append(("cancel",)) or {"status": "ok"}
    ex.order = lambda *a, **k: ex.calls.append(("order",)) or {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}}
    t = _live(ex, monkeypatch)
    seen = []
    real = t.prepare_entry
    monkeypatch.setattr(t, "prepare_entry", lambda coin, lev, is_cross, what, **kw: seen.append((what, kw.get("my_address"), kw.get("api_url"))) or real(coin, lev, is_cross, what, **kw))
    monkeypatch.setattr(telegram, "alert_order_sync_failed", lambda *a, **k: None)
    monkeypatch.setattr(orders, "get_my_open_orders", lambda api, addr: [])     # 驗證永遠「缺少」→ 走重試補缺
    monkeypatch.setattr(orders.time, "sleep", lambda s: None)
    monkeypatch.setattr(orders, "_modify_fail_until", {})
    spec_mod = {**_target_order(px=483.0), "size": 0.06, "target_leverage": 1, "held_leverage": 4, "held_pos": _held(4)}
    spec_new = {**_target_order(px=453.0), "size": 0.06, "target_leverage": 1, "held_leverage": 4, "held_pos": _held(4)}
    mine = [{"coin": "xyz:DELL", "is_buy": True, "reduce_only": False, "is_trigger": False,
             "limit_px": 490.0, "trigger_px": 0.0, "size": 0.06, "oid": 7, "tpsl": None, "is_market": False}]
    orders._reconcile_orders(t, "api", ME, [spec_mod, spec_new], mine)
    assert seen and all(addr == ME and api == "api" for _w, addr, api in seen)
    assert {w for w, *_ in seen} == {"掛單"}
    assert len(seen) >= 3                                                     # 改單前 + 新掛 + 重試補缺


def test_safety_net_add_passes_held_pos(monkeypatch, dry_trader):
    monkeypatch.setattr(trader_mod, "ISOLATED_ORDER_LEVERAGE", 4)
    monkeypatch.setattr(sync, "get_mid_price", lambda api, coin: 500.0)
    monkeypatch.setattr(sync, "SIZE_TOLERANCE", 0.05)
    dry_trader._sz_dec["xyz:DELL"] = 2
    seen = {}
    monkeypatch.setattr(dry_trader, "adjust_position",
                        lambda coin, cur, tgt, cs, ts, leverage, is_cross, **kw: seen.update(kw, leverage=leverage))
    tgt = {"coin": "xyz:DELL", "dex": "xyz", "side": "long", "size": 80.0, "entry_px": 500.0,
           "leverage": 1, "leverage_type": "isolated", "notional": 40000.0, "unrealized_pnl": 0.0}
    mine = _held(4)
    sync.sync_positions("api", dry_trader,
                        {"account_value": 1000.0, "failed_dexs": set(), "positions": {"xyz:DELL": tgt}},
                        {"account_value": 1000.0, "positions": {"xyz:DELL": mine}},
                        scale=0.0015, my_address=ME)                      # 目標 0.12 vs 我 0.06 → 加倉
    assert seen["held"] is mine
    assert seen["leverage"] == 1                                          # min(目標 1, 持有 4)



# ── Task 5：reviewer round 1 ────────────────────────────────────
from src import resilience as resilience_mod


def test_isolated_collateral_is_price_invariant():
    # 同一部位、價格往下 5 元：margin_used 與 upnl 同步下降，抵押不變
    before = _held(4, margin=6.96); before["unrealized_pnl"] = -0.86
    after = dict(before, margin_used=6.96 - 5.0, unrealized_pnl=-0.86 - 5.0)
    assert trader_mod._isolated_collateral(before) == pytest.approx(7.82)
    assert trader_mod._isolated_collateral(after) == pytest.approx(7.82)
    assert trader_mod._isolated_collateral({}) == 0.0


def test_margin_topped_up_ignores_adverse_mark_move(monkeypatch):
    """補了 24.59 且已送達，但驗證前價格跌了 5 元：舊門檻（margin_used 基準）會誤判未送達 → 重送。"""
    import src.monitor as mon
    landed = _held(4, margin=6.96 + 24.59 - 5.0); landed["unrealized_pnl"] = -0.86 - 5.0
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {"xyz:DELL": landed}})
    floor = (6.96 + 0.86) + 24.59 * 0.9                         # 抵押基準 + 0.9×need
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", floor) is True
    not_landed = _held(4, margin=6.96 - 5.0); not_landed["unrealized_pnl"] = -0.86 - 5.0
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {"xyz:DELL": not_landed}})
    assert trader_mod._margin_topped_up("api", ME, "xyz:DELL", floor) is False


def test_topup_transient_error_verified_landed_is_not_resent(monkeypatch):
    """補保證金請求送達但回應遇連線重置：驗證讀到抵押已增加 → 不重送、視為成功、繼續調槓桿。"""
    import src.monitor as mon
    class Flaky(TopupExchange):
        def update_isolated_margin(self, amount, name):
            self.calls.append(("update_isolated_margin", amount, name))
            raise ConnectionError("Connection reset by peer")
    ex = Flaky()
    t = _live(ex, monkeypatch)
    monkeypatch.setattr(resilience_mod.time, "sleep", lambda s: None)
    held = _held(4, margin=6.96); held["unrealized_pnl"] = -0.86
    landed = _held(4, margin=6.96 + 24.59 - 3.0); landed["unrealized_pnl"] = -0.86 - 3.0   # 已送達＋價格小跌
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {"xyz:DELL": landed}})
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=held, my_address=ME, api_url="api") is True
    assert _names(ex) == ["update_isolated_margin", "update_leverage"]    # 只補一次


def test_topup_transient_error_not_landed_is_resent_then_fails_loud(monkeypatch):
    import src.monitor as mon
    class Flaky(TopupExchange):
        def update_isolated_margin(self, amount, name):
            self.calls.append(("update_isolated_margin", amount, name))
            raise ConnectionError("Connection reset by peer")
    alerts = []
    ex = Flaky()
    t = _live(ex, monkeypatch, alerts)
    monkeypatch.setattr(resilience_mod.time, "sleep", lambda s: None)
    held = _held(4, margin=6.96); held["unrealized_pnl"] = -0.86
    monkeypatch.setattr(mon, "get_my_state", lambda api, addr: {"positions": {"xyz:DELL": dict(held)}})   # 未送達
    assert t.prepare_entry("xyz:DELL", 1, False, "掛單", held=held, my_address=ME, api_url="api") is False
    assert _names(ex) == ["update_isolated_margin"] * resilience_mod.RETRY_ATTEMPTS   # 驗證未送達才重送，共 3 次
    assert alerts and alerts[0][0] == "補保證金失敗"

"""熔斷流程接線：閘門三態、run_sync 確認中不同步、排程、觸發後清倉。"""
from datetime import datetime

import main as main_mod
from src import drawdown, monitor
from src.drawdown import DrawdownGuard, apply_drawdown_gate

BREACH = (790.0, 1000.0)
OK = (900.0, 1000.0)
BAD = (0.0, 0.0)


def _ae(e, p):
    """把舊測試的 (E, P) 讀值對包成 AccountEquity（無資金流：adj_current = equity）。"""
    return monitor.AccountEquity(e, e, p)


def _gate_rec(monkeypatch):
    rec = {"alert_drawdown": [], "alert_drawdown_pending": [], "alert_error": []}
    for name in rec:
        monkeypatch.setattr(drawdown.tg, name,
                            (lambda n: (lambda *a, **k: rec[n].append((a, k))))(name))
    return rec


# ── apply_drawdown_gate ─────────────────────────────────────────────
def test_gate_pending_then_trip_alerts(monkeypatch):
    rec = _gate_rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    assert [apply_drawdown_gate(g, *BREACH) for _ in range(3)] == ["pending", "pending", "drawdown"]
    assert [a[0][3] for a in rec["alert_drawdown_pending"]] == [1, 2]   # streak
    assert rec["alert_drawdown_pending"][0][0][4] == 3                  # need
    assert len(rec["alert_drawdown"]) == 1
    args, _ = rec["alert_drawdown"][0]
    assert args[0] == 790.0 and args[1] == 1000.0 and abs(args[2] - 0.21) < 1e-9


def test_gate_failed_read_when_idle_is_ok_and_silent(monkeypatch):
    rec = _gate_rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    assert apply_drawdown_gate(g, *BAD) == "ok"
    assert rec == {"alert_drawdown": [], "alert_drawdown_pending": [], "alert_error": []}


def test_gate_failed_read_while_armed_holds_and_alerts(monkeypatch):
    rec = _gate_rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    apply_drawdown_gate(g, *BREACH)
    assert apply_drawdown_gate(g, *BAD) == "pending"
    assert g.streak == 1
    assert len(rec["alert_error"]) == 1


# ── run_sync ────────────────────────────────────────────────────────
def _wire_run_sync(monkeypatch, equity_seq):
    calls = {"sync": 0}
    it = iter(equity_seq)
    monkeypatch.setattr(main_mod, "WALLET_ADDRESS", "0xme")
    monkeypatch.setattr(main_mod, "get_trader_state", lambda *a, **k: {
        "account_value": 1000.0, "positions": {}, "failed_dexs": set()})
    monkeypatch.setattr(main_mod, "get_trader_open_orders", lambda *a, **k: ([], set()))
    monkeypatch.setattr(main_mod, "get_my_state", lambda *a, **k: {
        "account_value": 0.0, "positions": {}, "failed_dexs": set()})
    monkeypatch.setattr(main_mod, "get_my_open_orders", lambda *a, **k: [])
    monkeypatch.setattr(main_mod, "get_account_equity", lambda *a, **k: _ae(*next(it)))
    monkeypatch.setattr(main_mod, "get_request_capacity", lambda *a, **k: None)

    def fake_sync(**k):
        calls["sync"] += 1
        return {"placed": 0, "cancelled": 0, "modified": 0, "pos_actions": [],
                "sync_failed": False, "scale": 0.0, "eff_lev": 0.0, "matched": 0,
                "trader_equity": 0.0}

    monkeypatch.setattr(main_mod, "sync_open_orders", fake_sync)
    _gate_rec(monkeypatch)
    return calls


def test_run_sync_does_not_sync_while_confirming_and_trips_on_third(monkeypatch):
    calls = _wire_run_sync(monkeypatch, [BREACH] * 3)
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(3)]
    assert got == ["pending", "pending", "drawdown"]
    assert calls["sync"] == 0


def test_run_sync_recovers_and_syncs_again(monkeypatch):
    calls = _wire_run_sync(monkeypatch, [BREACH, OK])
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(2)]
    assert got == ["pending", "ok"]
    assert calls["sync"] == 1 and g.streak == 0


def test_run_sync_failed_reads_alone_never_trip(monkeypatch):
    calls = _wire_run_sync(monkeypatch, [BAD] * 5)
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(5)]
    assert got == ["ok"] * 5
    assert calls["sync"] == 5


def test_run_sync_failed_read_while_armed_holds(monkeypatch):
    calls = _wire_run_sync(monkeypatch, [BREACH, BAD, BREACH, BREACH])
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(4)]
    assert got == ["pending", "pending", "pending", "drawdown"]
    assert calls["sync"] == 0


def test_gate_runs_before_any_other_read(monkeypatch):
    """確認中，後面的目標讀取就算會拋例外，guard 也照常收到讀值（Warning 3）。"""
    calls = _wire_run_sync(monkeypatch, [BREACH] * 3)

    def boom(*a, **k):
        raise RuntimeError("target read down")

    monkeypatch.setattr(main_mod, "get_trader_state", boom)
    monkeypatch.setattr(main_mod, "get_trader_open_orders", boom)
    monkeypatch.setattr(main_mod, "get_my_state", boom)
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(3)]
    assert got == ["pending", "pending", "drawdown"]
    assert calls["sync"] == 0


def test_idle_path_reads_equity_before_target(monkeypatch):
    order = []
    _wire_run_sync(monkeypatch, [OK])
    real_equity = main_mod.get_account_equity
    monkeypatch.setattr(main_mod, "get_account_equity",
                        lambda *a, **k: order.append("equity") or real_equity(*a, **k))
    real_target = main_mod.get_trader_state
    monkeypatch.setattr(main_mod, "get_trader_state",
                        lambda *a, **k: order.append("target") or real_target(*a, **k))
    main_mod.run_sync(object(), False, guard=DrawdownGuard(0.20, 3))
    assert order[:2] == ["equity", "target"]


def test_gate_uses_adjusted_pair_but_scale_uses_real_equity(monkeypatch):
    """閘門吃剔除資金流後的 (adj_current, adj_peak)；本金基準仍用真實淨值（Suggestion C7）。"""
    seen = {}
    calls = _wire_run_sync(monkeypatch, [OK])
    # 真實淨值 784；剔除資金流後 900/1000（dd=10%，未超標）
    monkeypatch.setattr(main_mod, "get_account_equity",
                        lambda *a, **k: monitor.AccountEquity(784.0, 900.0, 1000.0))

    def fake_sync(**k):
        seen["my_state"] = k["my_state"]
        return {"placed": 0, "cancelled": 0, "modified": 0, "pos_actions": [],
                "sync_failed": False, "scale": 0.0, "eff_lev": 0.0, "matched": 0,
                "trader_equity": 0.0}

    monkeypatch.setattr(main_mod, "sync_open_orders", fake_sync)
    g = DrawdownGuard(0.20, 3)
    assert main_mod.run_sync(object(), False, guard=g) == "ok"
    assert seen["my_state"]["account_value"] == 784.0
    assert g.streak == 0


def test_withdrawal_does_not_trip_the_gate(monkeypatch):
    """真實淨值只剩 200（提領 700 後），但剔除資金流的回撤只有 10% → 閘門放行。"""
    _wire_run_sync(monkeypatch, [OK] * 5)
    monkeypatch.setattr(main_mod, "get_account_equity",
                        lambda *a, **k: monitor.AccountEquity(200.0, 900.0, 1000.0))
    g = DrawdownGuard(0.20, 3)
    got = [main_mod.run_sync(object(), False, guard=g) for _ in range(5)]
    assert got == ["ok"] * 5


# ── 排程 ────────────────────────────────────────────────────────────
def test_should_run_every_minute_while_armed(monkeypatch):
    monkeypatch.setattr(main_mod, "OFFHOURS_SYNC_MODE", "5min")
    off_minute = datetime(2026, 11, 24, 3, 7)
    assert main_mod._should_run(off_minute, active=False, armed=False) is False
    assert main_mod._should_run(off_minute, active=False, armed=True) is True
    assert main_mod._should_run(off_minute, active=True, armed=False) is True
    assert main_mod._should_run(datetime(2026, 11, 24, 3, 10), active=False, armed=False) is True


def test_should_run_hourly_mode(monkeypatch):
    monkeypatch.setattr(main_mod, "OFFHOURS_SYNC_MODE", "hourly")
    monkeypatch.setattr(main_mod, "CHECK_MINUTE", 55)
    assert main_mod._should_run(datetime(2026, 11, 24, 3, 55), active=False, armed=False) is True
    assert main_mod._should_run(datetime(2026, 11, 24, 3, 10), active=False, armed=False) is False


# ── 觸發後接線 ──────────────────────────────────────────────────────
def test_handle_status_drawdown_flattens_then_stops(monkeypatch):
    seen = {"flatten": [], "stopped": []}
    monkeypatch.setattr(main_mod, "WALLET_ADDRESS", "0xme")
    monkeypatch.setattr(main_mod, "flatten_until_flat",
                        lambda trader, api_url, address: seen["flatten"].append((trader, address)) or 2)
    monkeypatch.setattr(main_mod.tg, "alert_bot_stopped", lambda reason: seen["stopped"].append(reason))
    t = object()
    assert main_mod._handle_status("drawdown", t) is True
    assert seen["flatten"] == [(t, "0xme")]
    assert len(seen["stopped"]) == 1 and "2 輪" in seen["stopped"][0]


def test_handle_status_other_statuses_do_nothing(monkeypatch):
    called = []
    monkeypatch.setattr(main_mod, "flatten_until_flat", lambda *a, **k: called.append(1) or 1)
    assert main_mod._handle_status("ok", object()) is False
    assert main_mod._handle_status("pending", object()) is False
    assert called == []

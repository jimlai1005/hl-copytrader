"""主迴圈單步 _loop_step：排程（含確認中每分鐘）、同分鐘去重、清倉停止、連續錯誤計數。"""
from datetime import datetime

import pytest

import main as main_mod
from src.drawdown import DrawdownGuard

OFF_MIN_7 = datetime(2026, 11, 24, 3, 7)     # 非 5 的倍數
OFF_MIN_10 = datetime(2026, 11, 24, 3, 10)   # 5 的倍數
OFF_MIN_8 = datetime(2026, 11, 24, 3, 8)


@pytest.fixture
def env(monkeypatch):
    """假 run_sync / _handle_status / is_us_active_hours，並記錄呼叫。"""
    calls = {"sync": 0, "handled": []}
    box = {"status": "ok", "active": False, "raise": None}

    def fake_run_sync(trader, is_dry_run, orders_only=False, *, guard):
        calls["sync"] += 1
        if box["raise"]:
            raise box["raise"]
        return box["status"]

    monkeypatch.setattr(main_mod, "run_sync", fake_run_sync)
    monkeypatch.setattr(main_mod, "is_us_active_hours", lambda dt: box["active"])
    monkeypatch.setattr(main_mod, "OFFHOURS_SYNC_MODE", "5min")
    monkeypatch.setattr(main_mod, "_handle_status",
                        lambda status, trader: calls["handled"].append(status) or status == "drawdown")
    monkeypatch.setattr(main_mod.tg, "alert_error", lambda *a, **k: calls.setdefault("alerts", []).append(a))
    return calls, box


def _state():
    return {"last_run_key": None, "prev_active": None, "consecutive_errors": 0}


def _step(now, guard=None, state=None):
    guard = guard or DrawdownGuard(0.20, 3)
    state = state if state is not None else _state()
    stop = main_mod._loop_step(now, object(), False, False, guard, state)
    return stop, state


def test_s1_armed_runs_every_minute_even_off_hours(env):
    calls, _ = env
    g = DrawdownGuard(0.20, 3)
    g.observe(790.0, 1000.0)                      # armed
    assert g.armed
    _step(OFF_MIN_7, guard=g)
    assert calls["sync"] == 1


def test_s2_idle_skips_off_hours_minute_not_multiple_of_5(env):
    calls, _ = env
    _step(OFF_MIN_7)
    assert calls["sync"] == 0


def test_s3_idle_runs_on_multiple_of_5_off_hours(env):
    calls, _ = env
    _step(OFF_MIN_10)
    assert calls["sync"] == 1


def test_s4_same_minute_runs_once(env):
    calls, _ = env
    g = DrawdownGuard(0.20, 3)
    g.observe(790.0, 1000.0)
    state = _state()
    _step(OFF_MIN_7, guard=g, state=state)
    _step(OFF_MIN_7, guard=g, state=state)
    assert calls["sync"] == 1
    _step(OFF_MIN_8, guard=g, state=state)
    assert calls["sync"] == 2


def test_s5_active_hours_runs_every_minute(env):
    calls, box = env
    box["active"] = True
    _step(OFF_MIN_7)
    assert calls["sync"] == 1


def test_s6_drawdown_status_stops_the_loop(env):
    calls, box = env
    box["status"] = "drawdown"
    stop, _ = _step(OFF_MIN_10)
    assert stop is True
    assert calls["handled"] == ["drawdown"]


def test_s7_ok_status_continues_and_resets_error_counter(env):
    calls, box = env
    state = _state()
    state["consecutive_errors"] = 3
    stop, state = _step(OFF_MIN_10, state=state)
    assert stop is False
    assert state["consecutive_errors"] == 0


def test_s8_four_errors_do_not_exit_fifth_does(env):
    calls, box = env
    box["raise"] = RuntimeError("boom")
    state = _state()
    minutes = [datetime(2026, 11, 24, 3, m) for m in (10, 15, 20, 25, 30)]
    for now in minutes[:4]:
        stop, state = _step(now, state=state)
        assert stop is False
    assert state["consecutive_errors"] == 4
    with pytest.raises(SystemExit) as ei:
        _step(minutes[4], state=state)
    assert ei.value.code == 1
    assert len(calls["alerts"]) == 1


def test_s9_keyboard_interrupt_propagates(env):
    calls, box = env
    box["raise"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _step(OFF_MIN_10)


def test_s10_tripped_guard_never_exits_on_consecutive_errors(env):
    """鎖存狀態下清倉持續失敗：程式不可退出（退出重啟會解除鎖存），改為持續告警。"""
    calls, box = env
    box["raise"] = RuntimeError("flatten blew up")
    g = DrawdownGuard(0.20, 3)
    g.tripped = True
    state = _state()
    minutes = [datetime(2026, 11, 24, 3, m) for m in (10, 15, 20, 25, 30, 35, 40)]
    for now in minutes:
        stop, state = _step(now, guard=g, state=state)       # 不得拋 SystemExit
        assert stop is False
    assert state["consecutive_errors"] == 7
    titles = [a[0] for a in calls.get("alerts", [])]
    assert titles and all(t == "熔斷清倉持續失敗" for t in titles)
    assert len(titles) == 3          # 第 5、6、7 次


def test_s11_untripped_guard_still_exits_after_five_errors(env):
    calls, box = env
    box["raise"] = RuntimeError("boom")
    g = DrawdownGuard(0.20, 3)
    state = _state()
    minutes = [datetime(2026, 11, 24, 3, m) for m in (10, 15, 20, 25, 30)]
    for now in minutes[:4]:
        _step(now, guard=g, state=state)
    with pytest.raises(SystemExit):
        _step(minutes[4], guard=g, state=state)
    assert [a[0] for a in calls["alerts"]] == ["連續錯誤，已暫停"]

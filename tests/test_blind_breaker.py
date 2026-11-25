"""熔斷失明告警：連續無效讀值達門檻發一次告警；有效讀值重置。"""
from src import drawdown
from src.drawdown import DrawdownGuard, apply_drawdown_gate, BLIND_ALERT_READS

BAD = (0.0, 0.0)
OK = (900.0, 1000.0)
BREACH = (790.0, 1000.0)


def _rec(monkeypatch):
    rec = {"alert_error": [], "alert_drawdown": [], "alert_drawdown_pending": []}
    for name in rec:
        monkeypatch.setattr(drawdown.tg, name,
                            (lambda n: (lambda *a, **k: rec[n].append((a, k))))(name))
    return rec


def test_threshold_is_ten():
    assert BLIND_ALERT_READS == 10


def test_guard_tracks_and_resets_unknown_streak():
    g = DrawdownGuard(0.20, 3)
    for _ in range(4):
        g.observe(*BAD)
    assert g.unknown_streak == 4
    g.observe(*OK)
    assert g.unknown_streak == 0


def test_no_alert_before_threshold(monkeypatch):
    rec = _rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    for _ in range(BLIND_ALERT_READS - 1):
        assert apply_drawdown_gate(g, *BAD) == "ok"
    assert rec["alert_error"] == []


def test_alert_exactly_once_at_threshold(monkeypatch):
    rec = _rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    for _ in range(BLIND_ALERT_READS + 5):
        assert apply_drawdown_gate(g, *BAD) == "ok"
    assert len(rec["alert_error"]) == 1
    args, _ = rec["alert_error"][0]
    assert "熔斷" in args[0] and str(BLIND_ALERT_READS) in args[1]


def test_valid_read_rearms_the_alert(monkeypatch):
    rec = _rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    for _ in range(BLIND_ALERT_READS):
        apply_drawdown_gate(g, *BAD)
    apply_drawdown_gate(g, *OK)
    for _ in range(BLIND_ALERT_READS):
        apply_drawdown_gate(g, *BAD)
    assert len(rec["alert_error"]) == 2


def test_no_blind_alert_while_confirming(monkeypatch):
    rec = _rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    apply_drawdown_gate(g, *BREACH)                 # armed
    for _ in range(BLIND_ALERT_READS):
        assert apply_drawdown_gate(g, *BAD) == "pending"
    # 確認中的無效讀值走既有的「確認中讀不到淨值」告警（每次一則），不發失明告警
    assert all("確認中" in a[0][0] for a in rec["alert_error"])


def test_latched_gate_keeps_returning_drawdown_without_realerting(monkeypatch):
    rec = _rec(monkeypatch)
    g = DrawdownGuard(0.20, 3)
    got = [apply_drawdown_gate(g, *BREACH) for _ in range(3)]
    assert got == ["pending", "pending", "drawdown"]
    assert len(rec["alert_drawdown"]) == 1
    # 清倉途中拋例外、淨值反彈：仍必須回 drawdown，且不再重複發告警
    assert [apply_drawdown_gate(g, *OK) for _ in range(3)] == ["drawdown"] * 3
    assert apply_drawdown_gate(g, *BAD) == "drawdown"
    assert len(rec["alert_drawdown"]) == 1

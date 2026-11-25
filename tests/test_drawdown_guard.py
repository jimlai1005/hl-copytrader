"""回撤確認狀態機：錨例 A1–A6（見 plan 的預註冊判準）。"""
from src.drawdown import DrawdownGuard

BREACH = (790.0, 1000.0)   # dd = 0.21 > 0.20
OK = (900.0, 1000.0)       # dd = 0.10
BAD = (0.0, 0.0)           # 讀值失敗


def _run(guard, seq):
    return [guard.observe(e, p).status for e, p in seq]


def test_a1_incident_reading_is_breach():
    g = DrawdownGuard(0.20, 3)
    r = g.observe(1124.0, 1411.0)
    assert r.status == "pending"
    assert r.streak == 1
    assert abs(r.drawdown - 0.2034018) < 1e-6
    assert r.peak == 1411.0


def test_a2_exactly_at_limit_is_not_breach():
    g = DrawdownGuard(0.20, 3)
    r = g.observe(800.0, 1000.0)
    assert r.status == "ok"
    assert g.streak == 0


def test_a3_three_consecutive_breaches_trip():
    g = DrawdownGuard(0.20, 3)
    assert _run(g, [BREACH] * 3) == ["pending", "pending", "trip"]


def test_a4_ok_reading_resets_streak():
    g = DrawdownGuard(0.20, 3)
    assert _run(g, [BREACH, BREACH, OK, BREACH]) == ["pending", "pending", "ok", "pending"]
    assert g.streak == 1


def test_a5_failed_read_neither_counts_nor_resets():
    g = DrawdownGuard(0.20, 3)
    assert _run(g, [BREACH, BAD, BREACH, BREACH]) == ["pending", "unknown", "pending", "trip"]


def test_a6_failed_reads_never_trip():
    g = DrawdownGuard(0.20, 3)
    assert _run(g, [BAD] * 5) == ["unknown"] * 5
    assert g.streak == 0
    assert g.armed is False


def test_peak_below_current_is_zero_drawdown():
    g = DrawdownGuard(0.20, 3)
    r = g.observe(1100.0, 1000.0)
    assert r.status == "ok"
    assert r.drawdown == 0.0
    assert r.peak == 1100.0


def test_armed_while_confirming():
    g = DrawdownGuard(0.20, 3)
    g.observe(*BREACH)
    assert g.armed is True


def test_confirm_reads_one_trips_immediately():
    g = DrawdownGuard(0.20, 1)
    assert g.observe(*BREACH).status == "trip"


def test_a7_trip_latches_even_if_equity_recovers():
    g = DrawdownGuard(0.20, 3)
    assert _run(g, [BREACH] * 3) == ["pending", "pending", "trip"]
    assert g.tripped is True
    assert _run(g, [OK, OK]) == ["tripped", "tripped"]
    assert g.armed is True


def test_a8_trip_latches_through_invalid_reads():
    g = DrawdownGuard(0.20, 3)
    _run(g, [BREACH] * 3)
    assert _run(g, [BAD, BREACH]) == ["tripped", "tripped"]

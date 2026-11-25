"""回撤基準：當前與高點都取自 portfolio 的『總帳戶淨值』，
而非 perp 子帳 accountValue（unified 帳戶會少算 spot 抵押 → 假性回撤）。
高點另以 week 列 pnlHistory 剔除入金／出金／轉帳。"""
from src import monitor


def _fake_portfolio(rows):
    def post(api_url, payload):
        assert payload["type"] == "portfolio"
        return rows
    return post


def _week(av, pnl):
    """組一個只有 week 列的 portfolio 回應；序列為 [[ts, 值字串], ...]，ts = 1, 2, 3…"""
    return [["week", {
        "accountValueHistory": [[i + 1, str(v)] for i, v in enumerate(av)],
        "pnlHistory": [[i + 1, str(v)] for i, v in enumerate(pnl)],
    }]]


def _patch(monkeypatch, rows):
    monkeypatch.setattr(monitor, "_post", _fake_portfolio(rows))


def test_f0_no_flow_matches_old_peak(monkeypatch):
    _patch(monkeypatch, _week([1000, 950, 700], [0, -50, -300]))
    assert monitor.get_account_equity("api", "0xabc") == (700.0, 1000.0)


def test_flat_account_zero_drawdown(monkeypatch):
    _patch(monkeypatch, _week([1000.0, 1031.2], [0, 31.2]))
    e, p = monitor.get_account_equity("api", "0xabc")
    assert e == 1031.2 and p == 1031.2


def test_f1_withdrawal_after_loss_is_not_a_drawdown(monkeypatch):
    # 虧 100 後提領 400：舊算法 (500, 1000) → dd 0.50；新算法 (500, 600) → dd 0.1667
    _patch(monkeypatch, _week([1000, 900, 500], [0, -100, -100]))
    e, p = monitor.get_account_equity("api", "0xabc")
    assert (e, p) == (500.0, 600.0)
    assert abs((p - e) / p - 100 / 600) < 1e-12


def test_f2_pure_withdrawal_has_no_drawdown(monkeypatch):
    _patch(monkeypatch, _week([1000, 1000, 700], [0, 0, 0]))
    assert monitor.get_account_equity("api", "0xabc") == (700.0, 700.0)


def test_f3_deposit_then_loss(monkeypatch):
    _patch(monkeypatch, _week([1000, 1500, 1400], [0, 0, -100]))
    assert monitor.get_account_equity("api", "0xabc") == (1400.0, 1500.0)


def test_f4_gain_then_loss_with_withdrawal(monkeypatch):
    _patch(monkeypatch, _week([1000, 1200, 950], [0, 200, 50]))
    e, p = monitor.get_account_equity("api", "0xabc")
    assert (e, p) == (950.0, 1100.0)
    assert abs((p - e) / p - 150 / 1100) < 1e-12


def test_missing_pnl_history_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (0.0, 0.0)


def test_length_mismatch_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]],
                      "pnlHistory": [[1, "0"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (0.0, 0.0)


def test_timestamp_mismatch_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]],
                      "pnlHistory": [[1, "0"], [3, "-300"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (0.0, 0.0)


def test_no_week_row_is_invalid_read(monkeypatch):
    rows = [["day", {"accountValueHistory": [[1, "1000"]], "pnlHistory": [[1, "0"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (0.0, 0.0)


def test_only_week_row_is_used(monkeypatch):
    # day 列的 pnl 基準不同（起點 0），perpWeek 是 perp 子帳；兩者都必須被忽略。
    rows = _week([1000, 700], [0, -300]) + [
        ["day", {"accountValueHistory": [[1, "720"], [2, "700"]],
                 "pnlHistory": [[1, "0"], [2, "-20"]]}],
        ["perpWeek", {"accountValueHistory": [[1, "600"], [2, "544"]],
                      "pnlHistory": [[1, "0"], [2, "-56"]]}],
    ]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (700.0, 1000.0)


def test_account_equity_network_fail_is_safe(monkeypatch):
    def boom(api_url, payload):
        raise RuntimeError("net down")
    monkeypatch.setattr(monitor, "_post", boom)
    # 取不到 → (0,0)，呼叫端 peak<=0 會跳過回撤判斷，不會誤觸停單
    assert monitor.get_account_equity("api", "0xabc") == (0.0, 0.0)

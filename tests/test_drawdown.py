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


INVALID = monitor.AccountEquity(0.0, 0.0, 0.0)


def _eq(av, pnl, monkeypatch):
    _patch(monkeypatch, _week(av, pnl))
    return monitor.get_account_equity("api", "0xabc")


def test_g0_no_flow_matches_old_peak(monkeypatch):
    assert _eq([1000, 950, 700], [0, -50, -300], monkeypatch) == (700.0, 700.0, 1000.0)


def test_flat_account_zero_drawdown(monkeypatch):
    e, c, p = _eq([1000.0, 1031.2], [0, 31.2], monkeypatch)
    assert e == 1031.2 and c == 1031.2 and p == 1031.2


def test_g1_withdrawal_after_loss(monkeypatch):
    e, c, p = _eq([1000, 900, 500], [0, -100, -100], monkeypatch)
    assert (e, c, p) == (500.0, 900.0, 1000.0)
    assert abs((p - c) / p - 0.10) < 1e-12


def test_g2_pure_withdrawal_has_no_drawdown(monkeypatch):
    assert _eq([1000, 1000, 700], [0, 0, 0], monkeypatch) == (700.0, 700.0, 700.0)


def test_g3_deposit_then_loss(monkeypatch):
    assert _eq([1000, 1500, 1400], [0, 0, -100], monkeypatch) == (1400.0, 1400.0, 1500.0)


def test_g4_gain_then_loss_with_withdrawal(monkeypatch):
    e, c, p = _eq([1000, 1200, 950], [0, 200, 50], monkeypatch)
    assert (e, c, p) == (950.0, 1050.0, 1200.0)
    assert abs((p - c) / p - 0.125) < 1e-12


def test_g5_huge_withdrawal_does_not_change_drawdown(monkeypatch):
    e, c, p = _eq([1000, 1000, 200], [0, 0, -100], monkeypatch)
    assert (e, c, p) == (200.0, 900.0, 1000.0)
    assert abs((p - c) / p - 0.10) < 1e-12


def test_dd_is_invariant_to_withdrawal_size(monkeypatch):
    """同樣的交易損失 100，後續提領 0 / 300 / 400 / 700，回撤必須全部相同。"""
    dds = set()
    for w in (0, 300, 400, 700):
        e, c, p = _eq([1000, 1000, 900 - w], [0, 0, -100], monkeypatch)
        dds.add(round((p - c) / p, 12))
    assert dds == {0.10}


def test_g6_deposit_after_peak_does_not_inflate_drawdown(monkeypatch):
    e, c, p = _eq([1000, 1200, 1100, 10100, 10000], [0, 200, 100, 100, 0], monkeypatch)
    assert (e, c, p) == (10000.0, 10000.0, 10200.0)
    assert abs((p - c) / p - 200 / 10200) < 1e-12


def test_g7_wiped_account_is_a_breach_not_an_invalid_read(monkeypatch):
    e, c, p = _eq([1000, 1000, 0], [0, 0, -1000], monkeypatch)
    assert e == 0.0 and p == 1000.0 and 0.0 < c <= 1e-9
    assert (p - c) / p > 0.999999


def test_latest_peak_point_is_used_as_base(monkeypatch):
    # pnl 高點在 idx0 與 idx1 並列：必須取最後一個（入金後）的淨值當 B
    e, c, p = _eq([1000, 1500, 1400], [0, 0, -100], monkeypatch)
    assert p == 1500.0


def test_missing_pnl_history_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == INVALID


def test_length_mismatch_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]],
                      "pnlHistory": [[1, "0"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == INVALID


def test_timestamp_mismatch_is_invalid_read(monkeypatch):
    rows = [["week", {"accountValueHistory": [[1, "1000"], [2, "700"]],
                      "pnlHistory": [[1, "0"], [3, "-300"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == INVALID


def test_no_week_row_is_invalid_read(monkeypatch):
    rows = [["day", {"accountValueHistory": [[1, "1000"]], "pnlHistory": [[1, "0"]]}]]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == INVALID


def test_nan_value_is_invalid_read(monkeypatch):
    assert _eq([1000, "NaN"], [0, -50], monkeypatch) == INVALID
    assert _eq([1000, 900], [0, "nan"], monkeypatch) == INVALID
    assert _eq([1000, "inf"], [0, -50], monkeypatch) == INVALID


def test_non_positive_base_is_invalid_read(monkeypatch):
    assert _eq([0, 0], [0, 0], monkeypatch) == INVALID


def test_only_week_row_is_used(monkeypatch):
    rows = _week([1000, 700], [0, -300]) + [
        ["day", {"accountValueHistory": [[1, "720"], [2, "700"]],
                 "pnlHistory": [[1, "0"], [2, "-20"]]}],
        ["perpWeek", {"accountValueHistory": [[1, "600"], [2, "544"]],
                      "pnlHistory": [[1, "0"], [2, "-56"]]}],
    ]
    _patch(monkeypatch, rows)
    assert monitor.get_account_equity("api", "0xabc") == (700.0, 700.0, 1000.0)


def test_account_equity_network_fail_is_safe(monkeypatch):
    def boom(api_url, payload):
        raise RuntimeError("net down")
    monkeypatch.setattr(monitor, "_post", boom)
    # 取不到 → 無效讀值，DrawdownGuard 不計數，不會誤觸停單
    assert monitor.get_account_equity("api", "0xabc") == monitor.AccountEquity(0.0, 0.0, 0.0)


def test_tied_peak_with_withdrawal_between_uses_latest(monkeypatch):
    # idx0 與 idx1 並列損益高點，之間提領 500：B 必須取最後一個（500），不是第一個（1000）
    e, c, p = _eq([1000, 500, 450], [0, 0, -50], monkeypatch)
    assert (e, c, p) == (450.0, 450.0, 500.0)
    assert abs((p - c) / p - 0.10) < 1e-12

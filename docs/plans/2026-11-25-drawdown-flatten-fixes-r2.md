# 熔斷自動清倉 — 第二輪審查修正 Implementation Plan

> **For agentic workers:** 本 plan 由主線程逐 task 派工（`@sdd` → impl-worker、`@inline` → builder），你只做被指派的那一個 task。Steps use checkbox (`- [ ]`) syntax for tracking. 你不知道規劃階段的對話——需要的背景全部在本檔。前置 plan：`docs/plans/2026-11-24-drawdown-auto-flatten.md`、`docs/plans/2026-11-25-drawdown-flatten-fixes.md`（已實作於同一分支）。**本 plan 的公式取代第二份 plan 的「預註冊判準」與 Task 8 的 F0–F4 錨例。**

**Goal:** 修掉第二輪 fresh reviewer（對 `git diff f90c7bc..HEAD`）找到的兩條 Critical、一條 Warning，以及主線程自己複驗後確認必須補的鎖存缺口。

**Architecture:** (C1) 熔斷回撤公式改成對出入金不變：`dd = L / max(B, E+L)`；(C2) `perpDexs` 回應格式異常視為讀取失敗、且讀回範圍永遠不窄於舊版；(W1) 非有限數值視為無效讀值；(Q3) `DrawdownGuard` 觸發後鎖存，清倉未完成前不會因淨值反彈而恢復正常跟單。

**Tech Stack:** Python 3.9、pytest。

---

## 背景（實作者必讀）

### reviewer 的發現與主線程複驗

1. **Critical 1：提領仍會觸發清倉。** 第二份 plan 的公式 $dd = L/(E+L)$ 中，提領使 $E$ 變小、$L$ 不變，回撤比例反而變大。主線程用我方真實特徵複驗（損失 $L=109.39$、$E=784$）：

| 提領額 | 舊公式 dd | 新公式 dd |
|---|---|---|
| 0 | 12.24% | 12.24% |
| 300 | 18.43% | 12.24% |
| 348 | **20.06% → 觸發** | 12.24% |
| 400 | **22.17% → 觸發** | 12.24% |
| 700 | **56.56% → 觸發** | 12.24% |

   這違背本功能的目的（使用者轉出資金不應觸發清倉），且 README／`.env.example` 已寫「出入金不計入」，文件與行為不符。
2. **Critical 2：`list_perp_dexs` 對異常格式安靜回 `[]`。** 實測 `{'error':'x'}` 與 `[None,'xyz','flx']` 都回 `[]`，`_read_book` 於是只讀預設 dex（連 xyz 都不讀），`flat=True` 誤報清空。
3. **Warning 1：`float("NaN")` 不拋例外**，NaN 讀值會走「有效且未超標」分支，把確認計數歸零。
4. **Q3（主線程升級為必修）：** `_handle_status` 在 `_loop_step` 的 `try/except` 內；若清倉途中拋出非預期例外，下一分鐘 guard 仍在確認狀態，但只要淨值反彈到上限內，guard 會回 `ok` 並歸零，機器人恢復正常跟單、甚至重新開倉——清倉做一半卻當沒事。必須鎖存。
5. Suggestion：`tests/test_flatten.py` 的 fallback 測試沒有隔離 `EXTRA_DEXS`（拿掉 `| {"xyz"}` 仍全綠）；`run_sync` 以 portfolio 淨值覆寫 `my_state["account_value"]`／`my_equity` 這段沒有測試守住。

### 預註冊判準：對出入金不變的回撤（取代前一份 plan 的公式）

令 $A_i$＝`week` 列 `accountValueHistory` 第 $i$ 點、$\pi_i$＝同列 `pnlHistory` 第 $i$ 點（同一次 `portfolio` 呼叫、同一組時間戳），$n$＝最後一點索引。

$$E = A_n,\quad \pi^* = \max_i \pi_i,\quad k = \max\{\,i : \pi_i = \pi^*\,\},\quad B = A_k,\quad L = \pi^* - \pi_n \ (\ge 0)$$

$$P' = \max\bigl(B,\; E + L\bigr),\qquad E' = \max(P' - L,\ \varepsilon),\qquad dd = \frac{P' - E'}{P'} = \frac{L}{P'}\quad(\varepsilon = 10^{-9})$$

- $B$＝損益高點（取**最後一個**達到高點的點）當時的帳戶淨值。
- $E + L$＝「若這段損失沒發生、資金流照舊」的淨值。取兩者較大者：
  - **提領**發生在高點之後：$E + L < B$ → 分母用 $B$，**dd 與提領額無關**。
  - **入金**發生在高點之後：$E + L > B$ → 分母用 $E + L$，入金不會把小虧損放大。
  - 無資金流：$E + L = B$（因為 $A_i - \pi_i = c$ 為常數，$B = c + \pi^*$、$E + L = c + \pi_n + \pi^* - \pi_n = c + \pi^*$），與前版及舊算法完全同值，前置 plan 的錨例 A1–A6（`DrawdownGuard`）不變。
- 熔斷判定仍交給 `DrawdownGuard.observe(adj_current, adj_peak)`：$dd = (P' - E')/P' = L/P'$。
- **無效讀值**（回 `AccountEquity(0.0, 0.0, 0.0)`）：缺 `week` 列、缺 `pnlHistory`、兩序列長度或時間戳不一致、任一數值非有限（NaN／inf）、$B \le 0$、網路失敗。
- $E' $ 的下限 $\varepsilon$ 讓「損失 ≥ 全部高點淨值（帳戶全毀）」落在 $dd \approx 1$ 而被判為**超標**，而不是被當成無效讀值。

數值錨例（`get_account_equity` 回傳 `AccountEquity(equity, adj_current, adj_peak)`；序列為 `[ts, 值字串]`，ts=1,2,3…）：

| # | `accountValueHistory` | `pnlHistory` | `(equity, adj_current, adj_peak)` | dd |
|---|---|---|---|---|
| G0 | 1000, 950, 700 | 0, −50, −300 | (700, 700, 1000) | 0.30 |
| G1 | 1000, 900, 500 | 0, −100, −100 | (500, 900, 1000) | 0.10（虧 100 後提領 400） |
| G2 | 1000, 1000, 700 | 0, 0, 0 | (700, 700, 700) | 0（純提領 300） |
| G3 | 1000, 1500, 1400 | 0, 0, −100 | (1400, 1400, 1500) | 0.0667（入金 500 後虧 100） |
| G4 | 1000, 1200, 950 | 0, 200, 50 | (950, 1050, 1200) | 0.125（先賺後虧再提領 100） |
| G5 | 1000, 1000, 200 | 0, 0, −100 | (200, 900, 1000) | 0.10（虧 100 後提領 700，**不觸發**） |
| G6 | 1000, 1200, 1100, 10100, 10000 | 0, 200, 100, 100, 0 | (10000, 10000, 10200) | 0.0196（高點後入金 9000 再虧） |
| G7 | 1000, 1000, 0 | 0, 0, −1000 | (0, 1e-9, 1000) | ≈1（帳戶全毀，必須觸發） |

### 已核對的程式事實（2026-11-25，分支 `feat/drawdown-auto-flatten`，HEAD `d5db5a6`，267 passed）

- `src/monitor.py:125` 起 `get_account_equity(api_url, address) -> tuple` 目前回 `(E, P)`（第二份 plan 的公式）；呼叫端只有 `main.py` 的 `run_sync`（約 158 行：`current_equity, peak = get_account_equity(...)`，隨後 `apply_drawdown_gate(guard, current_equity, peak)`，再以 `current_equity` 覆寫 `my_state["account_value"]`／`my_equity`——這個**真實淨值**仍要保留給本金基準）。
- `src/monitor.py:74` 起 `list_perp_dexs(api_url)`：對非 list、無命名項目都靜默回 `[]`。
- `src/flatten.py` `_read_book`：成功取得清單時直接用清單；失敗時退回 `sorted(set(EXTRA_DEXS) | {"xyz"})` 並記 `"dex清單"`。
- `src/drawdown.py`：`DrawdownGuard`（`streak`、`unknown_streak`、`armed`、`observe`）與 `apply_drawdown_gate(guard, current, peak) -> "ok"|"pending"|"drawdown"`。`DrawdownReading.status ∈ {ok, pending, trip, unknown}`。
- `tests/test_main_drawdown_flow.py` 的 `_wire_run_sync(monkeypatch, equity_seq)` 目前以 `(E, P)` 對供應 `main_mod.get_account_equity`；`BREACH=(790,1000)`、`OK=(900,1000)`、`BAD=(0,0)`。
- `src/telegram.py` 的 `alert_drawdown`、`alert_drawdown_pending` 目前標籤為「近期高點」「當前帳戶」。
- 第二份 plan 的 Q1 結論更正：對 SDK 不認識的 dex（如 `flx:FOO`），`trader.close_position` 內部的 `except Exception` 會自己接住 `KeyError`、發 `alert_error("平倉失敗", …)` 並回 `None`；`flatten_account` 的 except 實際上不會觸發。`cancel_one` 同樣吞掉並只記 log。這不影響正確性（部位殘留 → `flat=False` → 重試＋告警）。
- 測試基線：`python3 -m pytest tests/ -q` → **267 passed**。

### 範圍外（不要做）

- 不改 `sync.py`、`orders.py`、`resilience.py`、`trader.py`；不改 SDK `perp_dexs`；不做基準復位；不部署、不 push、不動伺服器。

### 工作分支

沿用 `feat/drawdown-auto-flatten`（不要切換、不要建新分支）。

---

## 檔案結構

| 檔案 | 動作 | 責任 |
|---|---|---|
| `src/monitor.py` | 修改 | `AccountEquity`、新公式、有限值檢查；`list_perp_dexs` 嚴格化 |
| `main.py` | 修改 | `run_sync` 改吃 `AccountEquity` |
| `src/flatten.py` | 修改 | `_read_book` 讀回範圍取聯集 |
| `src/drawdown.py` | 修改 | 鎖存（`tripped`、狀態 `tripped`） |
| `src/telegram.py` | 修改 | 兩個回撤告警的標籤加「剔除出入金」 |
| `tests/test_drawdown.py` | 改寫 | 錨例 G0–G7、異常輸入 |
| `tests/test_main_drawdown_flow.py` | 修改 | 假讀值改 `AccountEquity`、新增真實淨值覆寫測試 |
| `tests/test_monitor_dexs.py` | 修改 | `list_perp_dexs` 異常格式 |
| `tests/test_flatten.py` | 修改 | 聯集、隔離 `EXTRA_DEXS` |
| `tests/test_drawdown_guard.py` | 修改 | 鎖存 A7–A8 |
| `tests/test_blind_breaker.py` | 修改 | 鎖存下的閘門 |
| `README.md`、`.env.example` | 修改 | 文字與行為一致 |

---

### Task 14: 對出入金不變的回撤公式（Critical 1 ＋ Warning 1）`@inline`

**Files:**
- Modify: `src/monitor.py`（`get_account_equity`、新增 `AccountEquity`、檔頭 import）
- Modify: `main.py`（`run_sync` 的閘門區塊）
- Modify: `src/telegram.py`（`alert_drawdown`、`alert_drawdown_pending` 標籤）
- Modify（改寫）: `tests/test_drawdown.py`
- Modify: `tests/test_main_drawdown_flow.py`

- [ ] **Step 1: 改寫 `tests/test_drawdown.py`**

先讀現有檔案。保留 `_fake_portfolio`、`_week`、`_patch` helper 與 `test_account_equity_network_fail_is_safe`（其斷言改為 `== monitor.AccountEquity(0.0, 0.0, 0.0)`）。刪除所有以 `F0`–`F4`、缺欄位為主的舊測試，換成下列測試（把 `from src.monitor import AccountEquity` 加到檔頭）：

```python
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
```

`_eq` 傳 `"NaN"`／`"inf"` 時 `_week` 會 `str()` 成字串，剛好符合 API 的字串格式。

- [ ] **Step 2: 改 `tests/test_main_drawdown_flow.py`**

先讀現有檔案。(a) 在檔頭加 `from src import monitor`（若尚未）與 helper：

```python
def _ae(e, p):
    """把舊測試的 (E, P) 讀值對包成 AccountEquity（無資金流：adj_current = equity）。"""
    return monitor.AccountEquity(e, e, p)
```

(b) `_wire_run_sync` 內把 `lambda *a, **k: next(it)` 改成 `lambda *a, **k: _ae(*next(it))`（其餘 BREACH／OK／BAD 序列語意不變）。(c) `test_idle_path_reads_equity_before_target` 內包住 `get_account_equity` 的 lambda 不需改（它轉呼叫已被包過的函式）。(d) 新增兩個測試：

```python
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
```

- [ ] **Step 3: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_drawdown.py tests/test_main_drawdown_flow.py -q`
Expected: 多個 FAIL（`AccountEquity` 不存在）。

- [ ] **Step 4: 改 `src/monitor.py`**

(a) 檔頭 import 區加 `import math` 與 `from typing import Any, NamedTuple, Optional`（把現有 `from typing import Any, Optional` 擴充）。

(b) 在 `get_account_equity` 之前加：

```python
class AccountEquity(NamedTuple):
    """回撤熔斷用的帳戶淨值讀值（同一次 portfolio 呼叫、同一列 week）。

    equity      真實總淨值（week 列末點）；本金基準／顯示用，**不可**拿來算回撤。
    adj_current 剔除資金流後的「當前」；adj_peak 剔除資金流後的「高點」。
                回撤 dd = (adj_peak − adj_current) / adj_peak，對入金／提領不變。
    無效讀值＝AccountEquity(0.0, 0.0, 0.0)。
    """
    equity: float
    adj_current: float
    adj_peak: float


_INVALID_EQUITY = AccountEquity(0.0, 0.0, 0.0)
_EQUITY_EPS = 1e-9
```

(c) 把整個 `get_account_equity` 換成：

```python
def get_account_equity(api_url: str, address: str) -> AccountEquity:
    """
    回撤熔斷用的淨值讀值，對入金／出金／轉帳不變（工程原則 #1 事故 #4 同型）。

    accountValueHistory 含資金流；同一個 portfolio week 列的 pnlHistory 是不含資金流的
    累計損益，且與前者逐點同一組時間戳（實測：無資金流時 AV − pnl 恆為常數，
    有資金流時恰好跳階＝資金流金額）。兩者取自同一次呼叫、同一列，basis 一致。

        E  = AV_last
        π* = max(pnl)；k = 最後一個達到 π* 的索引；B = AV_k（損益高點當時的淨值）
        L  = π* − pnl_last                         自損益高點以來的交易損失（≥ 0）
        P' = max(B, E + L)                         分母
        E' = max(P' − L, ε)；dd = L / P'

    提領發生在高點之後 → E + L < B → 分母為 B，dd 與提領額無關；
    入金發生在高點之後 → E + L > B → 分母為 E + L，入金不會放大小虧損；
    無資金流時 E + L = B，P' 恰等於 max(AV)，與舊算法同值。
    E' 有下限 ε：損失 ≥ 全部高點淨值（帳戶全毀）時 dd ≈ 1 → 判為超標，而不是無效讀值。

    只用 week 列（pnl 基準是該列起點，不可跨列混用）。任何異常（缺 week 列／缺 pnlHistory／
    長度或時間戳不一致／任一數值非有限／B ≤ 0／網路失敗）回 AccountEquity(0,0,0)＝無效讀值
    （讀不到錢 ≠ 錢虧光，由 DrawdownGuard 不計數）。
    """
    try:
        pf = _post(api_url, {"type": "portfolio", "user": address})
        week = next(
            (r[1] for r in pf if isinstance(r, list) and len(r) == 2 and r[0] == "week"),
            None,
        )
        if not isinstance(week, dict):
            return _INVALID_EQUITY
        av = week.get("accountValueHistory") or []
        pnl = week.get("pnlHistory") or []
        if not av or len(av) != len(pnl) or any(a[0] != p[0] for a, p in zip(av, pnl)):
            return _INVALID_EQUITY
        avs = [float(a[1]) for a in av]
        pnls = [float(p[1]) for p in pnl]
        if not all(math.isfinite(x) for x in avs + pnls):
            return _INVALID_EQUITY
        equity = avs[-1]
        peak_pnl = max(pnls)
        k = max(i for i, v in enumerate(pnls) if v == peak_pnl)
        base = avs[k]
        if base <= 0:
            return _INVALID_EQUITY
        loss = peak_pnl - pnls[-1]
        adj_peak = max(base, equity + loss)
        adj_current = max(adj_peak - loss, _EQUITY_EPS)
        return AccountEquity(equity, adj_current, adj_peak)
    except Exception as e:
        logger.warning(f"取得帳戶淨值/高點失敗: {e}")
        return _INVALID_EQUITY
```

- [ ] **Step 5: 改 `main.py` 的 `run_sync` 閘門區塊**

把

```python
        # E、P 取自 portfolio 同一列同一次呼叫，且 P 已剔除出入金（見 get_account_equity）。
        current_equity, peak = get_account_equity(HL_API_URL, WALLET_ADDRESS)
        gate = apply_drawdown_gate(guard, current_equity, peak)
```

換成

```python
        # 回撤用 adj_current／adj_peak（同一次 portfolio 呼叫、同一列，已剔除出入金）；
        # 本金基準仍用真實淨值 equity（見 monitor.get_account_equity）。
        eq = get_account_equity(HL_API_URL, WALLET_ADDRESS)
        current_equity = eq.equity
        gate = apply_drawdown_gate(guard, eq.adj_current, eq.adj_peak)
```

其餘不動。

- [ ] **Step 6: 改 `src/telegram.py` 標籤**

在 `alert_drawdown` 與 `alert_drawdown_pending` 中，把 `<b>近期高點：</b>` 改成 `<b>近期高點（剔除出入金）：</b>`、`<b>當前帳戶：</b>` 改成 `<b>當前帳戶（剔除出入金）：</b>`。數字格式不變。

- [ ] **Step 7: 跑測試確認通過**

Run: `python3 -m pytest tests/test_drawdown.py tests/test_main_drawdown_flow.py tests/test_flatten_alerts.py -q`
Expected: 全部 passed。

Run: `python3 -m pytest tests/ -q`
Expected: 全部 passed。`test_drawdown.py` 共 19 個測試（本 step 列出的 18 個＋保留的網路失敗 1 個；原本 12 個）、`test_main_drawdown_flow.py` 增加 2 個 → 全量 **276 passed**（267 − 12 + 19 + 2）。若實測數字不同，在回報說明差異（不是 blocker，但要說明）。

Run: `grep -n "get_account_equity" main.py src/*.py`
Expected: 只在 `src/monitor.py` 定義與 `main.py` 一處呼叫、import。

- [ ] **Step 8: Commit**

```bash
git add src/monitor.py main.py src/telegram.py tests/test_drawdown.py tests/test_main_drawdown_flow.py
git commit -m "fix(monitor): drawdown is invariant to deposits/withdrawals (dd = L / max(B, E+L)); reject non-finite reads"
```

---

### Task 15: `perpDexs` 異常格式與讀回範圍（Critical 2）`@inline`

**Files:**
- Modify: `src/monitor.py`（`list_perp_dexs`）
- Modify: `src/flatten.py`（`_read_book`）
- Modify: `tests/test_monitor_dexs.py`、`tests/test_flatten.py`

- [ ] **Step 1: 測試**

`tests/test_monitor_dexs.py` 新增：

```python
import pytest


@pytest.mark.parametrize("payload", [
    {"error": "x"},                 # 非 list
    "oops",                         # 非 list
    [],                             # 空清單
    [None],                         # 只有預設 dex
    [None, "xyz", "flx"],           # 字串項目，不是 dict
    [None, {"fullName": "XYZ"}],    # dict 但沒有 name
])
def test_list_perp_dexs_rejects_malformed_responses(monkeypatch, payload):
    monkeypatch.setattr(monitor, "_post", lambda api, p: payload)
    with pytest.raises(ValueError):
        monitor.list_perp_dexs("api")
```

`tests/test_flatten.py`：
1. 把 `test_dex_list_failure_is_not_flat_and_falls_back` 開頭加 `monkeypatch.setattr(flatten, "EXTRA_DEXS", [])`（需把 `monkeypatch` 加進該測試參數），斷言改為 `all(sorted(d) == ["xyz"] for d in book.seen_dexs)`（隔離 `EXTRA_DEXS`，確保 `| {"xyz"}` 這一項被測到）。
2. 新增：

```python
def test_read_scope_is_never_narrower_than_extra_dexs_and_xyz(wired, tg_rec, monkeypatch):
    """perpDexs 回了有效但不含 xyz 的清單時，讀回仍涵蓋 xyz 與 EXTRA_DEXS。"""
    monkeypatch.setattr(flatten, "EXTRA_DEXS", ["abcd"])
    book = Book()
    book.dex_list = ["flx"]
    wired(book)
    flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert all(sorted(d) == ["abcd", "flx", "xyz"] for d in book.seen_dexs)
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_monitor_dexs.py tests/test_flatten.py -q`
Expected: 新增的異常格式測試 FAIL（目前回 `[]` 不拋）；聯集測試 FAIL。

- [ ] **Step 3: 改 `list_perp_dexs`**

```python
def list_perp_dexs(api_url: str) -> list:
    """目前所有「非預設」perp dex 的名稱（perpDexs 回傳 list，第一項 None＝預設 dex，略過）。
    回應不是 list、或找不到任何命名 dex → 拋 ValueError（清倉讀回必須視為讀取失敗，
    不可靜默當成『沒有其他 dex』）。網路／HTTP 錯誤由 _post 拋出。"""
    data = _post(api_url, {"type": "perpDexs"})
    if not isinstance(data, list):
        raise ValueError(f"perpDexs 回應格式異常: {type(data).__name__}")
    names = [d["name"] for d in data if isinstance(d, dict) and d.get("name")]
    if not names:
        raise ValueError("perpDexs 回應中找不到任何命名 dex")
    return names
```

- [ ] **Step 4: 改 `_read_book`**

把 `try` 區塊成功路徑改成聯集：

```python
    read_failed = []
    try:
        dexs = sorted(set(list_perp_dexs(api_url)) | set(EXTRA_DEXS) | {"xyz"})
    except Exception as e:
        logger.error(f"[清倉] 讀取 perp dex 清單失敗: {e}")
        read_failed.append("dex清單")
        dexs = sorted(set(EXTRA_DEXS) | {"xyz"})
```

其餘不動。

- [ ] **Step 5: 跑測試確認通過**

Run: `python3 -m pytest tests/test_monitor_dexs.py tests/test_flatten.py -q`
Expected: 全部 passed。`python3 -m pytest tests/ -q` 全綠；新增測試數 = 6（parametrize）＋1（聯集）＝7，全量為 Task 14 後的數字 + 7（回報實際數字）。

- [ ] **Step 6: Commit**

```bash
git add src/monitor.py src/flatten.py tests/test_monitor_dexs.py tests/test_flatten.py
git commit -m "fix(flatten): malformed perpDexs is a read failure; read scope is never narrower than xyz/EXTRA_DEXS"
```

---

### Task 16: 熔斷鎖存（Q3）`@inline`

規格：`DrawdownGuard` 一旦 `trip` 就鎖存（`tripped=True`）。之後任何 `observe`（有效、無效、反彈）都回新狀態 `"tripped"`，不改 `streak`。`apply_drawdown_gate` 對 `"tripped"` 回 `"drawdown"`，**只記 log、不重複發 `alert_drawdown`**。`armed` 在鎖存後恆為真（`_should_run` 因此每分鐘執行）。清倉成功後主程式本來就退出，不需要「解鎖」。

**Files:**
- Modify: `src/drawdown.py`
- Modify: `tests/test_drawdown_guard.py`、`tests/test_blind_breaker.py`

- [ ] **Step 1: 測試**

`tests/test_drawdown_guard.py` 新增：

```python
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
```

`tests/test_blind_breaker.py` 新增（沿用該檔的 `_rec`）：

```python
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
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_drawdown_guard.py tests/test_blind_breaker.py -q`
Expected: 新測試 FAIL（`tripped` 屬性不存在）。

- [ ] **Step 3: 實作**

`src/drawdown.py`：
1. `DrawdownGuard.__init__` 加 `self.tripped = False`。
2. `armed` 屬性改為 `return self.streak > 0 or self.tripped`。
3. `observe` 最前面加：

```python
        if self.tripped:
            return DrawdownReading("tripped", 0.0, self.streak, 0.0)
```

4. `observe` 內產生 `trip` 的那一行之前設定鎖存：把 `status = "trip" if self.streak >= self.confirm_reads else "pending"` 之後加 `if status == "trip": self.tripped = True`。
5. 檔頭 docstring 加一行：`熔斷一旦觸發即鎖存（tripped），之後讀值一律回 "tripped"，直到程序結束；清倉完成才會退出。`
6. `apply_drawdown_gate` 在 `r = guard.observe(...)` 之後、`if r.status == "trip":` 之前加：

```python
    if r.status == "tripped":
        logger.error("熔斷已觸發、清倉尚未完成：維持清倉（不受淨值反彈影響）")
        return "drawdown"
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/ -q`
Expected: 全綠。新增 3 個測試；全量為 Task 15 後的數字 + 3（回報實際數字）。錨例 A1–A6 與 `tests/test_blind_breaker.py` 既有測試必須維持通過。

- [ ] **Step 5: Commit**

```bash
git add src/drawdown.py tests/test_drawdown_guard.py tests/test_blind_breaker.py
git commit -m "fix(drawdown): latch the breaker once tripped so a failed flatten cannot resume normal copying"
```

---

### Task 17: 文件與 plan 更正 `@sdd`

**Files:**
- Modify: `README.md`、`.env.example`
- Modify: `docs/plans/2026-11-25-drawdown-flatten-fixes.md`（兩處更正）

- [ ] **Step 1: `README.md`**

找到以 `- **回撤熔斷會自動清倉**` 開頭的那一行，整行換成：

```markdown
- **回撤熔斷會自動清倉**：機器人以「自本週損益高點以來的交易損失 ÷ max(高點當時淨值, 剔除出入金後的淨值)」計算回撤；入金、提領、轉帳不會改變這個比例（提領再多也不會觸發）。連續 3 次（每分鐘一次，`DRAWDOWN_CONFIRM_READS`）超過 `MAX_DRAWDOWN_PCT` 時，機器人撤掉全部掛單、市價平掉全部永續部位，確認帳戶清空後才退出。觸發後即鎖存，清倉途中就算淨值反彈也不會恢復跟單。清空的判定涵蓋 Hyperliquid 全部 perp dex。確認期間暫停同步（不開新倉、不掛新單）；平不掉的部位每分鐘重試並發 Telegram——若是機器人不支援的 dex 或休市，請到交易所手動平倉，平完後機器人會自動確認並退出。現貨資產不會被賣出。清倉後一週內重啟會立刻再次熔斷。`--once` 與乾跑模式不會清倉。若連續 10 次讀不到有效淨值，會發一則「熔斷讀不到淨值」告警（熔斷此時形同失效）。
```

- [ ] **Step 2: `.env.example`**

把以 `# 最大虧損比例 (0.0 ~ 1.0)：` 開頭的那一行註解換成：

```
# 最大虧損比例 (0.0 ~ 1.0)：自「近一週損益高點」以來的交易損失占高點淨值的比例超過此值即熔斷（入金／提領／轉帳不影響）。
```

其餘註解行不動。

- [ ] **Step 3: 更正前一份 plan**

在 `docs/plans/2026-11-25-drawdown-flatten-fixes.md`：
(a) 檔案最上方（第一行 `# ...` 標題之後）插入一行引用：`> **2026-11-25 更正：本份的「預註冊判準」公式與 Task 8 的 F0–F4 錨例已被 `docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md` 取代（提領會誤觸發）。**`
(b) 把「已核對的程式事實」中 `src/trader.py` 的 `close_position` 那一條末尾「這是預期行為（見 Task 9）」之前，加上一句：`（更正：`close_position` 內部的 `except Exception` 會自己接住 KeyError、發 `alert_error` 並回 None，`flatten_account` 的 except 不會觸發；`cancel_one` 同樣吞掉並只記 log。）`

- [ ] **Step 4: 驗收**

Run: `grep -c "提領再多也不會觸發" README.md`
Expected: `1`

Run: `grep -c "入金／提領／轉帳不影響" .env.example`
Expected: `1`

Run: `grep -c "已被 \`docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md\` 取代" docs/plans/2026-11-25-drawdown-flatten-fixes.md`
Expected: `1`

Run: `python3 -m pytest tests/ -q`
Expected: 與 Task 16 後的數字相同。

- [ ] **Step 5: Commit**

```bash
git add README.md .env.example docs/plans/2026-11-25-drawdown-flatten-fixes.md
git commit -m "docs: breaker is invariant to withdrawals and latches once tripped"
```

---

### Task 19: 第二輪 reviewer 後續修正（鎖存不因連續錯誤退出、測試與文件）`@inline`

來源：第二輪 reviewer（無 Critical）的 Warning 1、Warning 2、Suggestion 1、Suggestion 2，與主線程複驗結論。Warning 3（高點後提領超過約 80% 本金，熔斷實質失效）是設計取捨，只更新文件與資料極限，不改程式。

**Files:**
- Modify: `main.py`（`_loop_step` 的連續錯誤分支）
- Modify: `src/drawdown.py`（三則 log 文字）
- Modify: `tests/test_loop_step.py`、`tests/test_drawdown.py`
- Modify: `README.md`、`.env.example`、`docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md`（資料極限一段）

- [ ] **Step 1: 寫失敗測試**

`tests/test_loop_step.py` 新增（沿用該檔的 `env` fixture、`_step`、`_state` helper；`env` fixture 內 `tg.alert_error` 已被換成記錄到 `calls["alerts"]` 的函式；`calls["alerts"]` 在第一次 alert 時才建立，取用時用 `calls.get("alerts", [])`）：

```python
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
```

`tests/test_drawdown.py` 新增（沿用檔內 `_eq`）：

```python
def test_tied_peak_with_withdrawal_between_uses_latest(monkeypatch):
    # idx0 與 idx1 並列損益高點，之間提領 500：B 必須取最後一個（500），不是第一個（1000）
    e, c, p = _eq([1000, 500, 450], [0, 0, -50], monkeypatch)
    assert (e, c, p) == (450.0, 450.0, 500.0)
    assert abs((p - c) / p - 0.10) < 1e-12
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_loop_step.py tests/test_drawdown.py -q`
Expected: `test_s10…` FAIL（目前第 5 次錯誤會 `SystemExit`）；`test_s11…` PASS（既有行為）；`test_tied_peak…` PASS（實作本來就對，這個測試用來堵 R3 變異，見 Step 6）。

- [ ] **Step 3: 改 `main.py` 的 `_loop_step`**

把

```python
        if state["consecutive_errors"] >= MAX_CONSECUTIVE_ERRORS:
            tg.alert_error(
                "連續錯誤，已暫停",
                str(e),
                f"連續失敗 {MAX_CONSECUTIVE_ERRORS} 次，請檢查網路或 API 狀態",
            )
            sys.exit(1)
```

換成

```python
        if state["consecutive_errors"] >= MAX_CONSECUTIVE_ERRORS:
            if guard.tripped:
                # 熔斷已觸發、清倉卻持續失敗：不可退出——退出會被 systemd 重啟，
                # 新程序的 guard 沒有鎖存，淨值反彈後會恢復正常跟單。持續重試並告警。
                tg.alert_error(
                    "熔斷清倉持續失敗",
                    str(e),
                    "程式不會退出（退出重啟會解除鎖存）；請到交易所手動平倉並檢查 log",
                )
            else:
                tg.alert_error(
                    "連續錯誤，已暫停",
                    str(e),
                    f"連續失敗 {MAX_CONSECUTIVE_ERRORS} 次，請檢查網路或 API 狀態",
                )
                sys.exit(1)
```

- [ ] **Step 4: 改 `src/drawdown.py` 的 log 文字**

`apply_drawdown_gate` 內三則 `logger` 訊息，把其中的 `高點 ${...}` 改成 `高點（剔除出入金）${...}`、`現值 ${...}` 改成 `現值（剔除出入金）${...}`（只改文字，不改邏輯與變數）。先 `grep -rn "現值\|高點" tests/` 確認沒有測試以 caplog 斷言這些文字；若有，回報而不要自行放寬。

- [ ] **Step 5: 文件**

(a) `README.md`：以 `- **回撤熔斷會自動清倉**` 開頭的那一行整行換成：

```markdown
- **回撤熔斷會自動清倉**：機器人以「自本週損益高點以來的交易損失 ÷ max(高點當時淨值, 剔除出入金後的淨值)」計算回撤。高點之後的**提領**不會改變這個比例（提領再多也不會觸發）；高點之後的**入金**會讓分母變大、回撤被稀釋（確認期間入金可能使確認歸零）。限制：高點之後若提領超過約 (1 − `MAX_DRAWDOWN_PCT`) 的高點淨值，熔斷在該高點滑出一週窗口前實質上不會再觸發（可損失的金額上限就是剩餘本金）。連續 3 次（每分鐘一次，`DRAWDOWN_CONFIRM_READS`）超過 `MAX_DRAWDOWN_PCT` 時，機器人撤掉全部掛單、市價平掉帳戶內**全部**永續部位（含不是跟單來的手動倉位），確認帳戶清空後才退出。清空的判定涵蓋 Hyperliquid 全部 perp dex。確認期間暫停同步（不開新倉、不掛新單），但**已掛在簿上的單不會被撤，仍可能成交**。觸發後鎖存，清倉途中就算淨值反彈也不會恢復跟單，清倉持續失敗時程式不會退出而是持續告警；但若程序在清倉途中被外力重啟（部署、主機重開、OOM），新程序需重新確認 3 次。平不掉的部位每分鐘重試並發 Telegram——若是機器人不支援的 dex 或休市，請到交易所手動平倉，平完後機器人會自動確認並退出。現貨資產不會被賣出。清倉後一週內重啟會立刻再次熔斷。`--once` 與乾跑模式不會清倉。若連續 10 次讀不到有效淨值，會發一則「熔斷讀不到淨值」告警（熔斷此時形同失效）。
```

(b) `.env.example`：以 `# 最大虧損比例 (0.0 ~ 1.0)：` 開頭的那一行註解換成：

```
# 最大虧損比例 (0.0 ~ 1.0)：自「近一週損益高點」以來的交易損失占高點當時淨值的比例超過此值即熔斷（提領不影響；入金會稀釋分母，詳見 README）。
```

(c) 本 plan（`docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md`）檔尾「資料極限與已知風險」段落，新增兩個項目：

```markdown
- 高點之後提領超過約 (1 − `MAX_DRAWDOWN_PCT`) 的高點淨值時，熔斷在該高點滑出一週窗口前實質上不會再觸發（損失上限＝剩餘本金）；這是「只算相對高點淨值的美元損失、不隨提領收緊」的取捨（第二輪 reviewer W3，呈報使用者知情）。
- `pnlHistory` 不含資金流只在「無資金流時 `AV − pnl` 恆為常數」與目標錢包的跳階特徵上驗證過；spot↔perp 內轉、vault、staking、HIP-3 到期結算是否被算進 pnl 沒有驗證。確認期間（每分鐘一則「確認中」Telegram）使用者可以在 2–3 分鐘內手動停服務。
```

- [ ] **Step 6: 跑測試與驗收**

Run: `python3 -m pytest tests/ -q`
Expected: `289 passed`（基線 286；新增 3 個：s10、s11、tied-peak）。

Run: `grep -c "提領再多也不會觸發" README.md` → `1`；`grep -c "仍可能成交" README.md` → `1`；`grep -c "占高點當時淨值" .env.example` → `1`；`grep -c "熔斷清倉持續失敗" main.py tests/test_loop_step.py` → `main.py:1`、`tests/test_loop_step.py:2`（測試內字串出現在 s10 的斷言兩處：`titles` 比較一處、註解或字串一處，以實測為準，只要 ≥ 1 即可）。

Run（變異自測，驗完必須 `git checkout -- <檔案>` 還原並重跑全量回到全綠）：把 `src/monitor.py` 的 `k = max(i for i, v in enumerate(pnls) if v == peak_pnl)` 暫時改成 `k = pnls.index(peak_pnl)`，`tests/test_drawdown.py` 必須有**至少兩個**測試 FAIL（`test_g2…` 與 `test_tied_peak_with_withdrawal_between_uses_latest`）。

- [ ] **Step 7: Commit**

```bash
git add main.py src/drawdown.py tests/test_loop_step.py tests/test_drawdown.py README.md .env.example docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md
git commit -m "fix(main): a tripped breaker never exits on consecutive errors (restart would drop the latch); tests and docs"
```

---

### Task 18: 審核與驗收（主線程＋reviewer）

- [ ] **Step 1: 主線程親跑**全量測試、Task 14–17 各自的 grep、並用真實 API 再算一次我方與目標錢包的 `get_account_equity`（預期我方 dd≈12.3%，且與舊算法一致；目標錢包不再讀出 65%）。

- [ ] **Step 2: 派 fresh `reviewer`**（輸入：`git diff d5db5a6..HEAD`、三份 plan、測試輸出），要求逐一植入並回報被哪個測試抓到：

| # | 變異 | 應被抓到的測試 |
|---|---|---|
| R1 | `get_account_equity`：`adj_peak = equity + loss`（退回上一版公式） | `test_dd_is_invariant_to_withdrawal_size`、G1、G5 |
| R2 | 同函式：`adj_peak = base`（拿掉 `max(..., equity + loss)`） | `test_g6_deposit_after_peak_does_not_inflate_drawdown` |
| R3 | 同函式：`k` 改取第一個達到高點的索引 | `test_latest_peak_point_is_used_as_base`、G2、G3 |
| R4 | 同函式：拿掉 `math.isfinite` 檢查 | `test_nan_value_is_invalid_read` |
| R5 | 同函式：`_EQUITY_EPS` 下限拿掉（`adj_current = adj_peak - loss`） | `test_g7_wiped_account_is_a_breach_not_an_invalid_read`（或 guard 把 0 當無效） |
| R6 | `list_perp_dexs`：拿掉 `if not names: raise` | `test_list_perp_dexs_rejects_malformed_responses` |
| R7 | `_read_book`：成功路徑不做聯集（只用 `list_perp_dexs` 的結果） | `test_read_scope_is_never_narrower_than_extra_dexs_and_xyz` |
| R8 | `DrawdownGuard.observe`：拿掉鎖存（`if self.tripped:` 區塊） | `test_a7`、`test_a8`、`test_latched_gate_keeps_returning_drawdown_without_realerting` |
| R9 | `apply_drawdown_gate`：`tripped` 時也再發一次 `alert_drawdown` | `test_latched_gate_keeps_returning_drawdown_without_realerting` |
| R10 | `run_sync`：`current_equity = eq.adj_current`（真實淨值被調整值取代） | `test_gate_uses_adjusted_pair_but_scale_uses_real_equity` |

另請 reviewer 自選至少 2 個「最可能的測試抓不到的錯」並實測，並回答：(Q1) 新公式在 `week` 列末點之前才發生的提領／入金是否一律不影響 $dd$（用 python 構造 3 個案例實跑）；(Q2) `L / P'` 的 $P'$ 在任何輸入下是否可能 ≤ 0 或 NaN；(Q3) 鎖存後 `_loop_step` 在 `flatten_until_flat` 拋非預期例外的情境下，下一分鐘的行為（請寫測試或腳本實跑，不要只用推理）。

- [ ] **Step 3: 主線程複驗** reviewer 的實跑證據，裁決 findings。

- [ ] **Step 4: 向使用者回報**並詢問部署（需要明確同意）。部署前清單：(a) 伺服器 `systemctl cat hl-copytrader` 確認 `Restart=` 是 `on-failure`（清倉完成 exit 0 不會被拉起；若是 `always` 要先改）；(b) 當下淨值與熔斷線距離；(c) 唯讀確認 `week` 列末點與 `day` 列同樣即時。

---

## 資料極限與已知風險

- 公式的資金流不變性由「`AV − pnl` 在無資金流時恆為常數、有資金流時跳階」的資料特徵加上代數推導支持；我方錢包近 40 天沒有出入金，沒有在我方實際提領驗證。上線後第一次出入金時應檢查 `[風控]` 日誌的讀值。
- `week` 列只有 1 個點（剛開戶）時 $L=0$，熔斷看不到任何回撤，等同無保護；這是窗口性質，不是 bug。
- 提領後若本金變小，同樣的美元損失占剩餘本金的比例會更高，但熔斷刻意只看「相對高點淨值的美元損失」，不隨提領收緊；要更保守可調低 `MAX_DRAWDOWN_PCT`。
- 鎖存後若清倉永遠無法完成（例如 SDK 不支援的 dex 部位無人手動平倉），機器人會停在清倉迴圈、每 60 秒告警，不會恢復跟單——這是刻意的。
- 高點之後提領超過約 (1 − `MAX_DRAWDOWN_PCT`) 的高點淨值時，熔斷在該高點滑出一週窗口前實質上不會再觸發（損失上限＝剩餘本金）；這是「只算相對高點淨值的美元損失、不隨提領收緊」的取捨（第二輪 reviewer W3，呈報使用者知情）。
- `pnlHistory` 不含資金流只在「無資金流時 `AV − pnl` 恆為常數」與目標錢包的跳階特徵上驗證過；spot↔perp 內轉、vault、staking、HIP-3 到期結算是否被算進 pnl 沒有驗證。確認期間（每分鐘一則「確認中」Telegram）使用者可以在 2–3 分鐘內手動停服務。

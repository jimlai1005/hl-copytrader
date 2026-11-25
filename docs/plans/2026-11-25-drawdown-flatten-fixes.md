# 熔斷自動清倉 — 審查修正（Warning 1/2/3 ＋ 排程測試）Implementation Plan

> **2026-11-25 更正：本份的「預註冊判準」公式與 Task 8 的 F0–F4 錨例已被 `docs/plans/2026-11-25-drawdown-flatten-fixes-r2.md` 取代（提領會誤觸發）。**

> **For agentic workers:** 本 plan 由主線程逐 task 派工（`@sdd` → impl-worker、`@inline` → builder），你只做被指派的那一個 task。Steps use checkbox (`- [ ]`) syntax for tracking. 你不知道規劃階段的對話——需要的背景全部在本檔。前置 plan：`docs/plans/2026-11-24-drawdown-auto-flatten.md`（已實作於同一分支，請先讀它的「背景」與「預註冊判準」）。

**Goal:** 修掉 reviewer 對 `feat/drawdown-auto-flatten` 的三條 Warning，並補上主迴圈「確認中每分鐘重讀」排程的測試。

**Architecture:** (W1) 熔斷淨值改用 portfolio 同一列的 `pnlHistory` 剔除出入金／轉帳；(W2) 清倉的讀回涵蓋 `perpDexs` 列出的全部 dex，不只 `EXTRA_DEXS`；(W3) 回撤閘門移到 `run_sync` 最前面，其他讀取失敗不再餓死 guard；(測試) 主迴圈單步抽成可單測的 `_loop_step`。另加一個「熔斷失明」告警，因為 W1 讓熔斷多依賴一個欄位。

**Tech Stack:** Python 3.9、pytest。

---

## 背景（實作者必讀）

### 三條 Warning（reviewer 原文摘要，已由主線程複驗事實）

1. **使用者自己提領／轉出資金會被當成回撤而市價清倉。** `get_account_equity` 的 `accountValueHistory` 含出入金；一週內轉出超過約 20% 的淨值，連續 3 分鐘讀到「回撤」就會撤單＋市價平倉。舊程式只會停機，新程式是不可逆的清倉。工程原則 #1 事故 #4 同型。
2. **清倉讀回的範圍比熔斷量測窄。** `monitor.EXTRA_DEXS = ["xyz"] if ENABLE_XYZ else []`，清倉只讀預設 dex 加 `EXTRA_DEXS`；熔斷用的 portfolio 淨值涵蓋整個帳戶。帳上若有其他 dex 的部位，讀回看不到 → 誤報「清倉完成」並以碼 0 退出，殘留部位靜默續虧。工程原則 #1 事故 #5 同型。
3. **回撤閘門排在不相關的讀取之後。** `run_sync` 在閘門（`main.py` 約 178 行）之前先讀目標狀態、目標掛單、我方狀態。確認期間這些讀取連續 5 次拋例外 → 主迴圈 `sys.exit(1)` → systemd 重啟 → 新的 guard 連續計數歸零，部位留在場上沒人管。
4. **（測試缺口）** 主迴圈 `_should_run(now, active, guard.armed)` 沒有任何測試；reviewer 把 `guard.armed` 改成 `False`，232 個測試全過。後果：非活躍時段的確認從 3 分鐘拖成 15 分鐘（`OFFHOURS_SYNC_MODE=5min`）或 3 小時（hourly）。

### 使用者裁決（2026-11-25）

四項都要修；修好之後才談部署。其餘設計（下列）由主線程依資料決定，部署前會一併呈給使用者。

### 資料驗證（2026-11-25，主線程實測，唯讀）

- 我方錢包 `0x1A1d…0111` 的 portfolio `week`／`month` 列：`accountValueHistory` 與 `pnlHistory` **長度相同、時間戳逐點相同**；`AV − pnl` 在整段期間恆為常數（week 列 893.39、month 列 1382.25）。這段期間該錢包沒有出入金（`userNonFundingLedgerUpdates` 近 40 天為空）。
- `pnlHistory` 含未實現損益（AV 隨行情即時下降時 pnl 同步下降，差值不變）。
- 目標錢包 `0xf97a…ddd1`（有大量入出金）：month 列的 `AV − pnl` 出現整數級跳階（−150,001.6、−200,000.0、+349,999.2、+100,605.4、−150,000.2、−250,000.2、+549,999.4…），對應帳本裡的 `withdraw` 300,000、多筆 `send`、`spotTransfer`。**結論：資金流只會讓 AV 跳階，`pnlHistory` 不受影響。**
- `{"type":"perpDexs"}` 回傳 list：第一項為 `null`（預設 dex），其後為 10 個命名 dex：`xyz, flx, vntl, hyna, km, abcd, cash, para, mkts, io`。
- 現況：我方淨值 ≈ $784、週高點 $893.39，回撤 ≈ 12.3%（舊版 20% 停機線約 $715）；伺服器仍跑舊版 `0145116`。

### 預註冊判準：剔除資金流的回撤（取代前置 plan 的 $P_w$ 定義）

令 $A_i$ = `week` 列 `accountValueHistory` 第 $i$ 點、$\pi_i$ = 同列 `pnlHistory` 第 $i$ 點（同一次 `portfolio` 呼叫、同一組時間戳）。

$$E = A_n, \qquad L = \max_i \pi_i - \pi_n \ (\ge 0), \qquad P = E + L, \qquad dd = \frac{P - E}{P} = \frac{L}{E + L}$$

- 只使用 `week` 列：`pnlHistory` 的基準是該列起點（=0），不可跨列混用。
- **無資金流時 $P = \max_i A_i$**（與舊算法同值）：因為 $A_i - \pi_i = c$ 為常數，$E + L = c + \pi_n + \max\pi - \pi_n = c + \max\pi = \max A$。所以前置 plan 的錨例 A1–A6（`DrawdownGuard`）完全不變。
- 提領 $W$ 發生在損益高點之後：$E$ 少 $W$、$L$ 不變，所以 $P = P_{\text{舊}} - W$，回撤相對「提領後的本金」計算。
- 入金 $D$ 同理：$P = P_{\text{舊}} + D$。
- 任何異常（缺 `week` 列、缺 `pnlHistory`、兩序列長度或時間戳不一致、非數值、網路失敗）→ 回 `(0.0, 0.0)`＝**無效讀值**（`DrawdownGuard` 對無效讀值不計數也不歸零）。

數值錨例（`get_account_equity` 回傳 $(E, P)$；每個序列為 `[ts, 值字串]`，ts=1,2,3…）：

| # | `accountValueHistory` | `pnlHistory` | $(E, P)$ | 說明 |
|---|---|---|---|---|
| F0 | 1000, 950, 700 | 0, −50, −300 | (700, 1000) | 無資金流，等同舊算法（dd = 0.30） |
| F1 | 1000, 900, 500 | 0, −100, −100 | (500, 600) | 虧 100 後提領 400；舊算法會讀成 dd = 0.50，新算法 dd = 0.1667 |
| F2 | 1000, 1000, 700 | 0, 0, 0 | (700, 700) | 純提領 300，無虧損，dd = 0 |
| F3 | 1000, 1500, 1400 | 0, 0, −100 | (1400, 1500) | 入金 500 後虧 100，dd = 0.0667 |
| F4 | 1000, 1200, 950 | 0, 200, 50 | (950, 1100) | 先賺 200、後虧 150 並提領 100，dd = 0.1364 |

### 已核對的程式事實（2026-11-25，分支 `feat/drawdown-auto-flatten`，HEAD `f90c7bc`，232 passed）

- `src/monitor.py:125` `get_account_equity(api_url, address) -> (current, peak)`：目前取所有總列的最新點為 current、`week` 列 AV 最大值為 peak；失敗回 `(0.0, 0.0)`。呼叫端只有 `main.py:168`。
- `src/monitor.py:74` `get_trader_state(api_url, address, include_spot=False)`：預設 dex 用 `clearinghouseState`（失敗會拋例外），額外 dex 迴圈 `for dex in EXTRA_DEXS`（失敗記入 `failed_dexs`、不拋）。`src/monitor.py:212` `get_trader_open_orders(api_url, address) -> (orders, failed_dexs)` 同樣迴圈 `EXTRA_DEXS`，預設 dex 失敗時 `failed_dexs` 含 `""`。`get_my_state`（:120）只是 `get_trader_state(..., include_spot=False)`。
- 以上三個函式的其他呼叫端（`main.py`、`orders.py`、`trader.py`、`sync.py`）都用預設行為，**必須維持不變**（新參數預設值＝現行行為）。
- `src/monitor.py:236` `get_mid_price(api_url, coin)` 對含 `:` 的幣名用 `allMids` 的 `dex` 參數，對任意 dex 都可用。
- `src/flatten.py:30` `_read_book(api_url, address) -> (orders, positions, read_failed)`；`flatten_account`（:51）逐筆撤單、逐筆呼叫 `trader.close_position(coin, side=="long", size, upnl, address, api_url)`、等待、再 `_read_book` 驗證；`flat = not v_failed and not v_orders and not v_positions`。
- `src/trader.py` 的 `close_position`：含 `:` 的幣名走 `_close_xyz`（reduce-only IoC 限價單，經 `exchange.order`）。SDK `Exchange` 在 `main.build_exchange()` 只載入 `perp_dexs=["", "xyz"]`，**其他 dex 的幣名 SDK 不認識，下單會拋例外**——清倉對這類部位會被 `flatten_account` 的 try/except 接住並告警，部位殘留 → `flat=False` → 重試。（更正：`close_position` 內部的 `except Exception` 會自己接住 KeyError、發 `alert_error` 並回 None，`flatten_account` 的 except 不會觸發；`cancel_one` 同樣吞掉並只記 log。）這是預期行為（見 Task 9）。
- `src/drawdown.py`：`DrawdownGuard.observe(current, peak) -> DrawdownReading`；`apply_drawdown_gate(guard, current, peak) -> "ok"|"pending"|"drawdown"`。
- `main.py`（HEAD）：`run_sync(trader, is_dry_run, orders_only=False, *, guard)`；`_should_run(now, active, armed)`、`_handle_status(status, trader)`；`main()` 的 `while True` 迴圈內聯了排程、`run_sync` 呼叫與連續錯誤計數（`MAX_CONSECUTIVE_ERRORS = 5` 是 `main()` 內的區域變數）。
- `tests/test_drawdown.py` 現有 3 個測試用「沒有 `pnlHistory`」的假 portfolio 資料，會因 Task 8 而失敗，必須改寫。`tests/test_main_drawdown_flow.py` 的 `_wire_run_sync(monkeypatch, equity_seq)` 以 `main_mod.get_account_equity` 的 fake 供應讀值。
- 測試基線：`python3 -m pytest tests/ -q` → **232 passed**。本機 `python3` 是系統 3.9；若源碼對、行為不符，刪 `~/Library/Caches/com.apple.python/` 下對應專案路徑的過期 pyc 再跑。

### 範圍外（不要做）

- 不改 `sync.py`、`orders.py`、`resilience.py`、`trader.py`（`trader.py` 在前置 plan 已改完）。
- 不做回撤基準復位。
- 不新增對其他 dex 的下單支援（SDK `perp_dexs` 不動）；其他 dex 的部位只做「偵測＋大聲告警＋等人工平倉後自動確認退出」。
- 不部署、不 push、不動伺服器。
- 不改 `get_trader_state` 等函式對既有呼叫端的行為。

### 工作分支

沿用 `feat/drawdown-auto-flatten`（不要切換、不要建新分支）。

---

## 檔案結構

| 檔案 | 動作 | 責任 |
|---|---|---|
| `src/monitor.py` | 修改 | `get_account_equity` 剔除資金流；新增 `list_perp_dexs`；`get_trader_state`／`get_trader_open_orders`／`get_my_state` 加選用參數 `dexs` |
| `src/flatten.py` | 修改 | `_read_book` 涵蓋全部 dex，列表讀不到視為讀取失敗 |
| `src/telegram.py` | 修改 | `alert_flatten_incomplete` 加人工處理提示 |
| `src/drawdown.py` | 修改 | `unknown_streak`＋「熔斷失明」告警 |
| `main.py` | 修改 | 閘門前移；抽 `_loop_step` |
| `tests/test_drawdown.py` | 改寫 | 錨例 F0–F4 與異常輸入 |
| `tests/test_monitor_dexs.py` | 新增 | `list_perp_dexs`、`dexs` 參數 |
| `tests/test_flatten.py` | 修改 | fake 支援 `dexs`、新增全 dex 覆蓋測試 |
| `tests/test_flatten_alerts.py` | 修改 | 斷言人工處理提示 |
| `tests/test_blind_breaker.py` | 新增 | 失明告警 |
| `tests/test_main_drawdown_flow.py` | 修改 | 閘門前移的測試 |
| `tests/test_loop_step.py` | 新增 | 主迴圈單步（排程、去重、錯誤計數、清倉停止） |
| `README.md`、`.env.example` | 修改 | 說明新行為 |

---

### Task 8: `get_account_equity` 剔除資金流（Warning 1）`@inline`

**Files:**
- Modify: `src/monitor.py:125-159`（整個 `get_account_equity`）
- Modify（改寫）: `tests/test_drawdown.py`

- [ ] **Step 1: 改寫測試**

先讀 `tests/test_drawdown.py` 現有內容。保留檔頭的 `_fake_portfolio` helper 與 `test_account_equity_network_fail_is_safe`（若還有其他與本函式無關的測試也保留）。把另外兩個舊測試（`test_account_equity_uses_total_not_perp`、`test_account_equity_detects_real_drawdown`）刪除，換成下面的測試。在檔頭加 helper：

```python
def _week(av, pnl):
    """組一個只有 week 列的 portfolio 回應；序列為 [[ts, 值字串], ...]，ts = 1, 2, 3…"""
    return [["week", {
        "accountValueHistory": [[i + 1, str(v)] for i, v in enumerate(av)],
        "pnlHistory": [[i + 1, str(v)] for i, v in enumerate(pnl)],
    }]]


def _patch(monkeypatch, rows):
    monkeypatch.setattr(monitor, "_post", _fake_portfolio(rows))
```

新增測試（錨例見 plan「預註冊判準」表）：

```python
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
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_drawdown.py -q`
Expected: 多個 FAIL（F1 回 `(500.0, 1000.0)`、缺 `pnlHistory` 的測試回非 `(0,0)`）。

- [ ] **Step 3: 寫實作**

把 `get_account_equity` 整個函式（含 docstring）換成：

```python
def get_account_equity(api_url: str, address: str) -> tuple:
    """
    回傳 (E, P)：當前總淨值 E，與「剔除資金流」後的近期高點 P。供回撤熔斷使用。

    為何不直接用 accountValueHistory 的週高點：該序列含入金／出金／轉帳，
    使用者一週內轉出 >20% 資金會被誤判成回撤並觸發清倉（工程原則 #1 事故 #4 同型）。
    同一個 portfolio 回應的 week 列另有 pnlHistory（不含資金流的累計損益），
    與 accountValueHistory 逐點同一組時間戳（實測：無資金流時 AV − pnl 恆為常數，
    有資金流時恰好跳階＝資金流金額）。兩者取自同一次呼叫、同一列，basis 一致。

        L = max_i(pnl_i) − pnl_last        自週內損益高點以來的損失（≥ 0）
        E = av_last
        P = E + L                          若這段損失沒發生、資金流照舊時的淨值
        dd = (P − E) / P = L / (E + L)

    無資金流時 P 恰等於 max(av)，與舊算法同值。只用 week 列（pnl 的基準是該列起點，
    不可跨列混用）。任何異常（缺 week 列／缺 pnlHistory／兩序列長度或時間戳不一致／
    非數值／網路失敗）回 (0.0, 0.0)＝無效讀值（讀不到錢 ≠ 錢虧光，由 DrawdownGuard 不計數）。
    """
    try:
        pf = _post(api_url, {"type": "portfolio", "user": address})
        week = next(
            (r[1] for r in pf if isinstance(r, list) and len(r) == 2 and r[0] == "week"),
            None,
        )
        if not isinstance(week, dict):
            return 0.0, 0.0
        av = week.get("accountValueHistory") or []
        pnl = week.get("pnlHistory") or []
        if not av or len(av) != len(pnl) or any(a[0] != p[0] for a, p in zip(av, pnl)):
            return 0.0, 0.0
        current = float(av[-1][1])
        pnls = [float(p[1]) for p in pnl]
        loss = max(pnls) - pnls[-1]
        return current, current + loss
    except Exception as e:
        logger.warning(f"取得帳戶淨值/高點失敗: {e}")
        return 0.0, 0.0
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/test_drawdown.py -q`
Expected: 全部 passed（該檔共 12 個測試）。

Run: `python3 -m pytest tests/ -q`
Expected: `241 passed`（基線 232；本 task 淨增 9 個測試）。若因 `main.py` 的註解或其他檔案假設舊簽名而失敗，回報而不要自行改。

- [ ] **Step 5: Commit**

```bash
git add src/monitor.py tests/test_drawdown.py
git commit -m "fix(monitor): drawdown equity excludes deposits/withdrawals via week pnlHistory"
```

---

### Task 9: 清倉讀回涵蓋全部 perp dex（Warning 2）`@inline`

設計：`list_perp_dexs` 取得全部命名 dex；`get_trader_state`／`get_trader_open_orders`／`get_my_state` 加選用 `dexs` 參數（`None` ＝ 沿用 `EXTRA_DEXS`，既有呼叫端行為不變）；`_read_book` 用全部 dex 讀。`perpDexs` 讀不到時：退回 `sorted(set(EXTRA_DEXS) | {"xyz"})` 繼續做事，但 **`read_failed` 加 `"dex清單"` → 本輪不得判定清空**。對 SDK 不認識的 dex，`close_position` 會拋例外並被既有 try/except 接住（`alert_error`），部位殘留 → 重試＋告警；告警文字加上「請手動平倉」提示，人工平完後下一輪讀回為空，機器人自動確認並退出。

**Files:**
- Modify: `src/monitor.py`（新增 `list_perp_dexs`；`get_trader_state`、`get_my_state`、`get_trader_open_orders`）
- Modify: `src/flatten.py`（`_read_book`、import）
- Modify: `src/telegram.py`（`alert_flatten_incomplete`）
- Modify: `tests/test_flatten.py`、`tests/test_flatten_alerts.py`
- Create: `tests/test_monitor_dexs.py`

- [ ] **Step 1: 寫 `tests/test_monitor_dexs.py`**

```python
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
```

- [ ] **Step 2: 改 `tests/test_flatten.py`**

先讀現有檔案。改動：

1. `Book` 的 `get_orders`、`get_state` 簽名各加 `dexs=None`，並記錄 `self.seen_dexs = []`（每次呼叫 `self.seen_dexs.append(list(dexs) if dexs is not None else None)`）。`Book.__init__` 加 `self.dex_list = ["xyz", "flx"]`、`self.dex_list_raises = False`，並加方法：

```python
    def list_dexs(self, api_url):
        if self.dex_list_raises:
            raise RuntimeError("perpDexs down")
        return list(self.dex_list)
```

2. `wired` fixture 多一行：`monkeypatch.setattr(flatten, "list_perp_dexs", book.list_dexs)`。

3. 新增測試：

```python
def test_reads_every_listed_dex(wired, tg_rec):
    book = Book()
    book.dex_list = ["xyz", "flx", "io"]
    wired(book)
    flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert book.seen_dexs                                      # 有讀過
    assert all(sorted(d) == ["flx", "io", "xyz"] for d in book.seen_dexs)


def test_dex_list_failure_is_not_flat_and_falls_back(wired, tg_rec):
    book = Book()
    book.dex_list_raises = True
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert "dex清單" in res.read_failed
    assert all("xyz" in d for d in book.seen_dexs)             # 退回至少含 xyz


def test_position_in_non_default_dex_is_closed(wired, tg_rec):
    book = Book(positions={"flx:FOO": {"side": "short", "size": 3.0, "unrealized_pnl": 0.0}})
    wired(book)
    t = FakeTrader(book)
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    assert ("close", "flx:FOO", False, 3.0) in t.calls
    assert res.flat is True


def test_stuck_position_in_foreign_dex_keeps_not_flat(wired, tg_rec):
    book = Book(positions={"flx:FOO": {"side": "long", "size": 1.0, "unrealized_pnl": 0.0}})
    book.stuck = {"flx:FOO"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert list(res.remaining_positions) == ["flx:FOO"]
```

- [ ] **Step 3: 改 `tests/test_flatten_alerts.py`**

在 `test_alert_flatten_incomplete_lists_residual` 的斷言末尾加一行：`assert "手動平倉" in text`。

- [ ] **Step 4: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_monitor_dexs.py tests/test_flatten.py tests/test_flatten_alerts.py -q`
Expected: FAIL（`list_perp_dexs` 不存在、`dexs` 不是合法參數、`flatten` 沒有 `list_perp_dexs`、告警文字無「手動平倉」）。

- [ ] **Step 5: 改 `src/monitor.py`**

(a) 在 `get_trader_state` 之前新增：

```python
def list_perp_dexs(api_url: str) -> list:
    """目前所有「非預設」perp dex 的名稱（perpDexs 回傳 list，第一項 None＝預設 dex，略過）。
    查詢失敗由呼叫端處理（拋例外）。"""
    data = _post(api_url, {"type": "perpDexs"})
    return [d["name"] for d in data if isinstance(d, dict) and d.get("name")]
```

(b) `get_trader_state` 簽名改為 `get_trader_state(api_url: str, address: str, include_spot: bool = False, dexs: Optional[list] = None) -> dict`；docstring 補一句「dexs=None 沿用 EXTRA_DEXS；清倉讀回傳入全部 dex」；函式內把 `for dex in EXTRA_DEXS:` 改成 `for dex in (EXTRA_DEXS if dexs is None else dexs):`。

(c) `get_my_state` 改為：

```python
def get_my_state(api_url: str, address: str, dexs: Optional[list] = None) -> dict:
    """查詢自己的帳戶。account_value = Σ各 DEX accountValue（unified 下已含 spot 抵押品）。"""
    return get_trader_state(api_url, address, include_spot=False, dexs=dexs)
```

(d) `get_trader_open_orders` 簽名改為 `(api_url: str, address: str, dexs: Optional[list] = None) -> tuple`，函式內 `for dex in EXTRA_DEXS:` 改成 `for dex in (EXTRA_DEXS if dexs is None else dexs):`。

不要動 `get_my_open_orders`。

- [ ] **Step 6: 改 `src/flatten.py`**

import 改成 `from .monitor import EXTRA_DEXS, get_my_state, get_trader_open_orders, list_perp_dexs`。把 `_read_book` 整個換成：

```python
def _read_book(api_url: str, address: str) -> tuple:
    """讀我方掛單與部位（涵蓋 perpDexs 列出的全部 dex）。回傳 (orders, positions, read_failed)。

    read_failed 非空代表這次讀值不完整，呼叫端不得據此判定「已清空」。
    perpDexs 讀不到時退回「EXTRA_DEXS ∪ {xyz}」繼續讀，但仍記為讀取失敗。
    """
    read_failed = []
    try:
        dexs = list(list_perp_dexs(api_url))
    except Exception as e:
        logger.error(f"[清倉] 讀取 perp dex 清單失敗: {e}")
        read_failed.append("dex清單")
        dexs = sorted(set(EXTRA_DEXS) | {"xyz"})
    orders, failed = get_trader_open_orders(api_url, address, dexs=dexs)
    for dex in sorted(failed):
        read_failed.append(f"掛單:{dex or '預設'}")
    positions = {}
    try:
        state = get_my_state(api_url, address, dexs=dexs)
        positions = dict(state.get("positions", {}))
        for dex in sorted(state.get("failed_dexs", set())):
            read_failed.append(f"部位:{dex or '預設'}")
    except Exception as e:
        logger.error(f"[清倉] 讀取部位失敗: {e}")
        read_failed.append("部位:預設")
    return orders, positions, read_failed
```

- [ ] **Step 7: 改 `src/telegram.py`**

在 `alert_flatten_incomplete` 的訊息字串中，把最後一行 `f"60 秒後自動重試，清空前不會退出",` 換成：

```python
        f"60 秒後自動重試，清空前不會退出。\n"
        f"若某部位反覆平不掉（例如休市，或在機器人不支援的 dex），請到交易所手動平倉；"
        f"平完後機器人會自動確認並退出",
```

- [ ] **Step 8: 跑測試確認通過**

Run: `python3 -m pytest tests/test_monitor_dexs.py tests/test_flatten.py tests/test_flatten_alerts.py tests/test_dex_failure.py -q`
Expected: 全部 passed。

Run: `python3 -m pytest tests/ -q`
Expected: `250 passed`（Task 8 後 241；本 task 淨增 9：`test_monitor_dexs.py` 5 個、`test_flatten.py` 新增 4 個；`test_flatten_alerts.py` 只改斷言）。若實測數字不同，在回報註明差異（不是 blocker，但要說明）。

Run: `grep -n "list_perp_dexs\|dexs=" src/flatten.py`
Expected: 出現 import 與 `_read_book` 內三處。

- [ ] **Step 9: Commit**

```bash
git add src/monitor.py src/flatten.py src/telegram.py tests/test_monitor_dexs.py tests/test_flatten.py tests/test_flatten_alerts.py
git commit -m "fix(flatten): read back every perp dex so residual positions are never reported as flat"
```

---

### Task 10: 「熔斷失明」告警 `@inline`

背景：Task 8 讓熔斷多依賴 `pnlHistory`。若 API 欄位改變，`get_account_equity` 永遠回 `(0,0)`，guard 永遠 `unknown`，而 idle 時 `unknown` 是靜默的 → 熔斷悄悄失效。加一個「連續 10 次無效讀值（不在確認中）就告警一次」的守門。

**Files:**
- Modify: `src/drawdown.py`
- Create: `tests/test_blind_breaker.py`

- [ ] **Step 1: 寫失敗測試**

```python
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
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_blind_breaker.py -q`
Expected: FAIL（`BLIND_ALERT_READS` 不存在）。

- [ ] **Step 3: 寫實作**

`src/drawdown.py`：

1. 在 `logger = ...` 之後加：`BLIND_ALERT_READS = 10   # 不在確認中時，連續這麼多次無效讀值就告警一次（熔斷等於失效）`
2. `DrawdownGuard.__init__` 加 `self.unknown_streak = 0`。
3. `observe` 改成：無效讀值時 `self.unknown_streak += 1` 後回 `unknown`；其餘（有效讀值）路徑一開頭就 `self.unknown_streak = 0`。具體：

```python
    def observe(self, current: float, peak: float) -> DrawdownReading:
        if current <= 0 or peak <= 0:
            self.unknown_streak += 1
            return DrawdownReading("unknown", 0.0, self.streak, 0.0)
        self.unknown_streak = 0
        p = max(peak, current)
        ...（其餘不變）
```

4. `apply_drawdown_gate` 的 `unknown` 分支：保留 `guard.armed` 時的既有行為；在其後（不在確認中）加：

```python
    if r.status == "unknown" and guard.unknown_streak == BLIND_ALERT_READS:
        logger.error(f"回撤熔斷已連續 {guard.unknown_streak} 次讀不到有效淨值，熔斷目前失效")
        tg.alert_error(
            "回撤熔斷讀不到淨值",
            f"連續 {guard.unknown_streak} 次讀值無效（淨值或 pnlHistory 缺失）",
            "熔斷目前形同失效，請檢查 portfolio API 回應格式",
        )
    return "ok"
```

（`return "ok"` 是函式原本的最後一行；不要重複。）

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/test_blind_breaker.py tests/test_drawdown_guard.py tests/test_main_drawdown_flow.py -q`
Expected: 全部 passed。

Run: `python3 -m pytest tests/ -q`
Expected: `256 passed`（Task 9 後 250；本 task 淨增 6：`test_blind_breaker.py` 6 個測試）。若實測數字不同，在回報註明差異。

- [ ] **Step 5: Commit**

```bash
git add src/drawdown.py tests/test_blind_breaker.py
git commit -m "feat(drawdown): alert once when the breaker has been blind for 10 consecutive reads"
```

---

### Task 11: 閘門前移（Warning 3）＋ 主迴圈單步可測（排程測試）`@inline`

**Files:**
- Modify: `main.py`（`run_sync` 前段、新增 `MAX_CONSECUTIVE_ERRORS` 常數與 `_loop_step`、`main()` 迴圈）
- Modify: `tests/test_main_drawdown_flow.py`（新增兩個測試）
- Create: `tests/test_loop_step.py`

- [ ] **Step 1: 寫 `tests/test_loop_step.py`**

```python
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
```

- [ ] **Step 2: 在 `tests/test_main_drawdown_flow.py` 新增兩個測試**

```python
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
```

- [ ] **Step 3: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_loop_step.py tests/test_main_drawdown_flow.py -q`
Expected: `test_loop_step.py` 全部 FAIL（`_loop_step` 不存在）；`test_gate_runs_before_any_other_read` FAIL（目標讀取先拋例外）；`test_idle_path_reads_equity_before_target` FAIL（順序是 target 先）。

- [ ] **Step 4: 改 `run_sync`（閘門前移）**

把 `run_sync` 內，從 `logger = logging.getLogger("sync")` 之後到「2b」註解之前（目前的 1. 與 2. 兩段）換成：

```python
    # 0. 回撤閘門：放在所有其他讀取之前（僅 live）。
    #    確認中（pending）本函式在這裡就 return；若閘門排在目標／我方讀取之後，
    #    那些讀取連續拋例外會讓 guard 漏收讀值、並讓連續錯誤計數走到 sys.exit(1)，
    #    重啟後確認計數歸零而部位留在場上沒人管。
    live = (not is_dry_run) and bool(WALLET_ADDRESS)
    current_equity = 0.0
    if live:
        # E、P 取自 portfolio 同一列同一次呼叫，且 P 已剔除出入金（見 get_account_equity）。
        current_equity, peak = get_account_equity(HL_API_URL, WALLET_ADDRESS)
        gate = apply_drawdown_gate(guard, current_equity, peak)
        if gate != "ok":
            return gate

    # 1. 目標交易員的部位與掛單（分母只看目標 perp 槓桿，視 TARGET_EQUITY_INCLUDE_SPOT 決定）
    target_state = get_trader_state(
        HL_API_URL, TARGET_TRADER, include_spot=TARGET_EQUITY_INCLUDE_SPOT
    )
    target_orders, order_failed_dexs = get_trader_open_orders(HL_API_URL, TARGET_TRADER)
    target_state["failed_dexs"] = target_state.get("failed_dexs", set()) | order_failed_dexs
    print_status(target_state, f"目標交易員 {TARGET_TRADER[:10]}...")
    print_orders(target_orders, "目標交易員")

    # 2. 我的帳戶（權益給本金基準；dry-run 也抓真實權益、但部位用空以預覽全新）
    my_state_real = get_my_state(HL_API_URL, WALLET_ADDRESS) if WALLET_ADDRESS else None
    my_equity = my_state_real["account_value"] if my_state_real else max(ALLOCATED_CAPITAL, 0.0)

    if live:
        my_state = my_state_real
        # 帳戶權益改用 portfolio 的「總帳戶淨值」(unified 帳戶權威值，含 spot 抵押)，
        # 取代 get_my_state 的 perp 子帳 accountValue（會少算 spot → 顯示與本金基準偏低）。
        if current_equity > 0:
            my_state["account_value"] = current_equity
            my_equity = current_equity
        my_orders = get_my_open_orders(HL_API_URL, WALLET_ADDRESS)
        print_status(my_state, "我的帳戶")
        print_orders(my_orders, "我的帳戶")
    else:
        my_state = {"account_value": my_equity, "positions": {}}
        my_orders = []
```

（保留原有 `logger = logging.getLogger("sync")` 與其後的 `# 2b.` 起的所有程式碼不動。）

- [ ] **Step 5: 抽 `_loop_step`，改 `main()` 迴圈**

(a) 在 `_handle_status` 之後新增：

```python
MAX_CONSECUTIVE_ERRORS = 5


def _loop_step(now: datetime, trader, is_dry_run: bool, orders_only: bool,
               guard: DrawdownGuard, state: dict) -> bool:
    """主迴圈單步（可單測）。回傳 True＝主程式應結束（熔斷清倉完成）。

    state: {"last_run_key": tuple|None, "prev_active": bool|None, "consecutive_errors": int}
    連續錯誤達 MAX_CONSECUTIVE_ERRORS 會發告警並 sys.exit(1)；KeyboardInterrupt 往外拋。
    回撤確認中（guard.armed）不論時段都每分鐘執行（見 _should_run）。
    """
    log = logging.getLogger("main")
    offhours_desc = "每 5 分鐘" if OFFHOURS_SYNC_MODE == "5min" else f"每小時 :{CHECK_MINUTE:02d}"
    active = is_us_active_hours(now.astimezone())
    if active != state["prev_active"]:
        log.info(
            "美股活躍時段(盤前起) → 切換為每分鐘同步" if active
            else f"美股非活躍時段 → 切換為 {offhours_desc} 同步"
        )
        state["prev_active"] = active

    run_key = _minute_key(now)
    if not (_should_run(now, active, guard.armed) and run_key != state["last_run_key"]):
        return False
    state["last_run_key"] = run_key
    try:
        status = run_sync(trader, is_dry_run, orders_only, guard=guard)
        if _handle_status(status, trader):
            return True
        state["consecutive_errors"] = 0
    except KeyboardInterrupt:
        raise
    except Exception as e:
        state["consecutive_errors"] += 1
        log.error(
            f"同步錯誤 ({state['consecutive_errors']}/{MAX_CONSECUTIVE_ERRORS}): {e}",
            exc_info=True,
        )
        if state["consecutive_errors"] >= MAX_CONSECUTIVE_ERRORS:
            tg.alert_error(
                "連續錯誤，已暫停",
                str(e),
                f"連續失敗 {MAX_CONSECUTIVE_ERRORS} 次，請檢查網路或 API 狀態",
            )
            sys.exit(1)
    return False
```

(b) `main()` 內刪掉區域的 `consecutive_errors = 0` 與 `MAX_CONSECUTIVE_ERRORS = 5` 兩行（保留 `guard = DrawdownGuard(...)`）。

(c) 把 `last_run_key = ...`、`prev_active = None` 與整個 `while True:` 迴圈換成：

```python
        # 已在這分鐘跑過初始同步，避免迴圈立刻重跑同一分鐘
        state = {
            "last_run_key": _minute_key(datetime.now()),
            "prev_active": None,
            "consecutive_errors": 0,
        }

        # 每分鐘醒來判斷：活躍時段(盤前起)或回撤確認中→每分鐘；其餘→依 OFFHOURS_SYNC_MODE
        while True:
            if _loop_step(datetime.now(), trader, is_dry_run, orders_only, guard, state):
                break
            time.sleep(seconds_until_next_minute())
```

`offhours_desc`（`main()` 內，供啟動橫幅與 `logger.info("啟動完成…")` 使用）保留不動。外層的 `except KeyboardInterrupt:` 區塊保留不動。

- [ ] **Step 6: 跑測試確認通過**

Run: `python3 -m pytest tests/test_loop_step.py tests/test_main_drawdown_flow.py -q`
Expected: 全部 passed。

Run: `python3 -m pytest tests/ -q`
Expected: `267 passed`（Task 10 後 256；本 task 淨增 11：`test_loop_step.py` 9 個、`test_main_drawdown_flow.py` 2 個）。若實測數字不同，在回報註明差異。

Run: `grep -c "_loop_step(" main.py`
Expected: `2`（一個定義、一個呼叫點）。

Run: `grep -n "consecutive_errors\|MAX_CONSECUTIVE_ERRORS" main.py`
Expected: 只出現在 `MAX_CONSECUTIVE_ERRORS = 5`、`_loop_step` 與 `state` 的初始化內，`main()` 內不再有區域變數。

Run: `python3 -m py_compile main.py src/*.py`
Expected: 無輸出。

- [ ] **Step 7: Commit**

```bash
git add main.py tests/test_main_drawdown_flow.py tests/test_loop_step.py
git commit -m "fix(main): run the drawdown gate before other reads; extract testable loop step"
```

---

### Task 12: 文件 `@sdd`

**Files:**
- Modify: `README.md`（前置 plan 加的那一個「回撤熔斷會自動清倉」清單項目）
- Modify: `.env.example`（`MAX_DRAWDOWN_PCT` 上方註解）

- [ ] **Step 1: `README.md`**

找到以 `- **回撤熔斷會自動清倉**` 開頭的那一行，整行換成：

```markdown
- **回撤熔斷會自動清倉**：淨值相對近一週損益高點的回撤（已剔除入金／出金／轉帳，只算交易損益）連續 3 次（每分鐘一次，`DRAWDOWN_CONFIRM_READS`）超過 `MAX_DRAWDOWN_PCT` 時，機器人撤掉全部掛單、市價平掉全部永續部位，確認帳戶清空後才退出。清空的判定涵蓋 Hyperliquid 全部 perp dex。確認期間暫停開新倉；平不掉的部位每分鐘重試並發 Telegram——若是機器人不支援的 dex 或休市，請到交易所手動平倉，平完後機器人會自動確認並退出。現貨資產不會被賣出。清倉後一週內重啟會立刻再次熔斷。`--once` 與乾跑模式不會清倉。若連續 10 次讀不到有效淨值，會發一則「熔斷讀不到淨值」告警（熔斷此時形同失效）。
```

- [ ] **Step 2: `.env.example`**

把 `MAX_DRAWDOWN_PCT=0.20` 上方第一行註解（以 `# 最大虧損比例 (0.0 ~ 1.0)：` 開頭）換成：

```
# 最大虧損比例 (0.0 ~ 1.0)：帳戶「交易損益」相對近一週損益高點的回撤超過此比例即熔斷（出入金／轉帳不計入）。
```

其餘註解行不動。

- [ ] **Step 3: 驗收**

Run: `grep -c "已剔除入金" README.md`
Expected: `1`

Run: `grep -c "出入金／轉帳不計入" .env.example`
Expected: `1`

Run: `python3 -m pytest tests/ -q`
Expected: 與 Task 11 後的數字相同（文件改動不影響測試）。

- [ ] **Step 4: Commit**

```bash
git add README.md .env.example
git commit -m "docs: drawdown excludes deposits/withdrawals; flatten covers every perp dex"
```

---

### Task 13: 審核與驗收（主線程＋reviewer，不派實作 agent）

- [ ] **Step 1: 主線程親跑全量測試與 grep 計數**（Task 8–12 各自的驗收指令）。

- [ ] **Step 2: 派 `reviewer`**，輸入只有 `git diff f90c7bc..HEAD`、本 plan 與前置 plan、測試輸出。除一般審查外，要求逐一植入下列變異並回報被哪個測試抓到：

| # | 變異 | 應被抓到的測試 |
|---|---|---|
| N1 | `get_account_equity` 回傳 `(current, max(float(a[1]) for a in av))`（退回舊的 AV 高點） | `test_f1_withdrawal_after_loss_is_not_a_drawdown` |
| N2 | `get_account_equity` 的 `loss` 改成 `0.0` | `test_f0_no_flow_matches_old_peak` 與 F4 |
| N3 | `_read_book` 不傳 `dexs=dexs`（退回只讀 `EXTRA_DEXS`） | `test_reads_every_listed_dex` |
| N4 | `_read_book` 拿掉 `read_failed.append("dex清單")` | `test_dex_list_failure_is_not_flat_and_falls_back` |
| N5 | `run_sync` 把閘門移回目標讀取之後 | `test_gate_runs_before_any_other_read` |
| N6 | `_loop_step` 內 `_should_run(now, active, guard.armed)` 改成 `_should_run(now, active, False)` | `test_s1_armed_runs_every_minute_even_off_hours` |
| N7 | `_loop_step` 成功路徑不重置 `consecutive_errors` | `test_s7_ok_status_continues_and_resets_error_counter` |
| N8 | `BLIND_ALERT_READS` 判斷 `==` 改成 `>=` | `test_alert_exactly_once_at_threshold` |

每個變異驗完用 `git checkout -- <檔案>` 還原，刪過期 pyc，重跑全量測試回到全綠。另要求 reviewer 回答：
- Q1：`flatten_account` 對 `flx:FOO` 這類部位呼叫 `trader.close_position` 時，實際會走到哪條程式路徑、SDK 不認識該 dex 時拋什麼、是否被接住並告警（讀 `src/trader.py`、`main.build_exchange`）？
- Q2：`get_account_equity` 的 `week` 列在 API 回傳點數很少（例如剛開戶、只有 1 點）時的行為是否合理？
- Q3：閘門前移後，`print_status`／`print_orders`、`weight`、`my_equity` 的後續使用是否有任何路徑依賴舊順序？

- [ ] **Step 3: 主線程複驗** reviewer 的實跑證據（自己重跑），裁決 findings，必要時補 task 寫回本檔。

- [ ] **Step 4: 向使用者回報**，並詢問部署（部署會重啟實盤服務，須明確同意；部署前先確認伺服器當下淨值與熔斷線的距離）。

---

## 資料極限與已知風險

- `pnlHistory` 與資金流的對應只在兩個錢包上驗證（我方：無資金流、`AV − pnl` 恆為常數；目標錢包：大量資金流、跳階與帳本一致）。我方錢包近 40 天沒有出入金，所以「提領後新算法不誤報」這件事是由目標錢包的資料與公式推導支持，不是在我方錢包實際提領驗證的——上線後第一次出入金時應觀察 `[風控]` 日誌的 `(E, P)`。
- `perpDexs` 目前列出 10 個命名 dex；新增 dex 會自動納入讀回，不需改程式。
- SDK 只載入 `["", "xyz"]`：其他 dex 的部位機器人讀得到、關不了，只能告警等人工處理。
- `get_account_equity` 現在只信 `week` 列；若 API 之後移除 `pnlHistory`，熔斷會失明，由 Task 10 的告警提示（連續 10 次無效讀值）。
- 確認期間仍有「既有掛單可能成交」的風險（前置 plan 已接受）。

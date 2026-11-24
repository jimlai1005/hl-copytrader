# 回撤熔斷自動清倉 Implementation Plan

> **For agentic workers:** 本 plan 由主線程逐 task 派工（`@sdd` → impl-worker、`@inline` → builder），你只做被指派的那一個 task。Steps use checkbox (`- [ ]`) syntax for tracking. 你不知道規劃階段的對話——需要的背景全部在本檔。

**Goal:** 回撤熔斷觸發時，自動撤掉全部掛單並把全部永續部位市價平倉，確認帳戶真的清空後才讓服務退出。

**Architecture:** 熔斷判定抽成純狀態機 `DrawdownGuard`（連續 3 次有效讀值超標才觸發；讀不到淨值不計數）。清倉抽成 `src/flatten.py`：撤單 → 平倉 → 讀回驗證，沒清乾淨就每 60 秒重試、永不放棄，全程 Telegram 告警。`main.py` 只做接線：確認期間暫停同步並改為每分鐘重讀，觸發後呼叫清倉、清完才退出。

**Tech Stack:** Python 3.9、hyperliquid-python-sdk、pytest。

---

## 背景（實作者必讀）

### 為什麼做

2026-11-05 22:57 CST 回撤 20.3%（高點 $1,411 → $1,124）觸發熔斷。現行行為是主迴圈 `break` 退出，**不平倉、不撤單**。停機後殘留的部位與掛單繼續成交 34 筆，實現損益 −$386.96，其中 LITE、ZEC 各被清算一次，直到 11-15 才出清。使用者要求：熔斷時自動把所有部位清空變成現金。

### 使用者裁決（2026-11-24）

| 編號 | 題目 | 裁決 |
|---|---|---|
| D1 | 觸發確認 | 連續 3 次確認。第一次超標就暫停開新倉與掛新單，之後每分鐘重讀，連續 3 次都超標才清倉 |
| D2 | 平不掉時 | 持續重試到清空。程式不退出，每分鐘重試並告警，全部歸零才退出 |
| D3 | 清倉後重啟的基準復位 | 這次不做 |
| D4 | `close_position` 檢查交易所拒單 | **待使用者確認**（見 Task 3；否決則跳過 Task 3，其餘 task 不依賴它） |

### 預註冊判準（方程式＋數值錨例，實作與測試都以此為準）

令 $E$ = 當前淨值、$P_w$ = 近一週淨值高點（兩者都來自同一次 `get_account_equity` 呼叫，同源）、$L$ = `MAX_DRAWDOWN_PCT`、$N$ = `DRAWDOWN_CONFIRM_READS`。

$$P = \max(P_w, E), \qquad dd = \frac{P - E}{P}$$

- 有效讀值：$E > 0$ 且 $P_w > 0$。否則為**無效讀值**。
- 單次超標 ⟺ $dd > L$（嚴格大於）。
- 熔斷 ⟺ 連續 $N$ 次有效讀值都超標。
- 有效且未超標的讀值把連續計數歸零。
- 無效讀值**不計數、也不歸零**（讀不到錢 ≠ 錢虧光）。

錨例（$L = 0.20$、$N = 3$）：

| # | 讀值序列 $(E, P_w)$ | 每次的狀態 |
|---|---|---|
| A1 | (1124, 1411) | dd = 0.20340… → 超標，`pending`（1/3） |
| A2 | (800, 1000) | dd = 0.20 → **不**超標，`ok` |
| A3 | (790,1000) ×3 | `pending`、`pending`、`trip` |
| A4 | (790,1000)、(790,1000)、(900,1000)、(790,1000) | `pending`、`pending`、`ok`、`pending`（計數回到 1） |
| A5 | (790,1000)、(0,0)、(790,1000)、(790,1000) | `pending`、`unknown`（計數仍 1）、`pending`、`trip` |
| A6 | (0,0) ×5 | 全部 `unknown`，計數恆 0，永不觸發 |

### 已核對的程式事實（2026-11-24，commit `0145116`）

- `main.py:137` `run_sync(trader, is_dry_run, orders_only=False) -> str` 回傳 `"ok"`／`"drawdown"`；回撤計算在 `main.py:164-182`，只在 live 模式（`not is_dry_run and WALLET_ADDRESS`）執行。
- `main.py:311-313`（啟動首輪）與 `main.py:345-347`（迴圈內）處理 `"drawdown"`：只發 `tg.alert_bot_stopped` 然後結束。`main.py:297` 的 `--once` 路徑忽略回傳值。
- `src/monitor.py:125` `get_account_equity(api_url, address) -> (current, peak)`；失敗回 `(0.0, 0.0)`。實測該 API 的最新一點是即時值（時間戳＝現在、每次讀值都不同），所以相隔一分鐘的三次讀值是三個獨立樣本。
- `src/monitor.py:212` `get_trader_open_orders(api_url, address) -> (orders, failed_dexs)`：查詢失敗**不拋例外**，把失敗的 dex 名放進 `failed_dexs`（預設 dex 是 `""`）。每筆掛單有 `coin`、`oid`。
- `src/monitor.py:231` `get_my_open_orders` 會丟掉 `failed_dexs`，查詢失敗與真的沒掛單分不出來——**清倉不得使用它**。
- `src/monitor.py:120` `get_my_state(api_url, address) -> {"account_value", "positions", "failed_dexs"}`：預設 dex 查詢失敗會**拋例外**；xyz 查詢失敗則記入 `failed_dexs`。`positions` 的 key 是幣名（xyz 為 `xyz:NVDA`），每筆有 `side`（`"long"`／`"short"`）、`size`（絕對值）、`unrealized_pnl`。
- `src/trader.py:311` `close_position(coin, is_buy, size, unrealized_pnl=0.0, my_address="", api_url="") -> Optional[dict]`：`is_buy=True` 表示我持有多單。xyz 標的走 `_close_xyz`（reduce-only IoC、5% 滑點）。**不檢查回應裡的拒單**，被拒也照發 `tg.notify_close`。
- `src/trader.py:550` `cancel_one(coin, oid) -> bool`：忽略交易所回應，只要沒例外就回 `True`。
- 因為上面兩點，**清倉成功與否只能靠讀回帳戶狀態判斷**，不能相信平倉／撤單函式的回傳值。
- `src/instrument.py:50` `_extract_order_error(result) -> str`：從回應取第一個錯誤，無錯誤回空字串；`src/trader.py` 已 import 它。
- `src/telegram.py:48` `_send(text, dedup_key=None, retries=0) -> bool`；同檔有 `_now()`、`_e()`（HTML escape）。
- `tests/conftest.py:18` autouse fixture 已把 `telegram._send` 換成 `lambda *a, **k: True`，測試不會發出真訊息。
- `tests/test_live_execution.py:16` 有 `FakeExchange`、`FakeInfo`、`_err_result(msg)`、`_live_trader(ex)`、`captured_tg` 可重用。
- 測試基線：`python3 -m pytest tests/ -q` → **193 passed**。本機 `python3` 是系統 3.9；若源碼正確但行為不符，刪 `~/Library/Caches/com.apple.python/` 下對應專案路徑的過期 pyc 再跑。

### 範圍外（不要做）

- 現貨資產不賣：機器人從不買現貨，「清空」指永續部位（預設 dex＋xyz）與全部掛單。
- 不做回撤基準復位（D3）。清倉後一週內重啟會再次熔斷，這是已知行為。
- `--once` 與 dry-run 不清倉。
- 不改 `sync.py`、`orders.py`、`resilience.py`、`monitor.py`。
- 不部署、不 push、不動伺服器。部署由主線程在使用者同意後另行處理。

### 工作分支

所有 commit 落在分支 `feat/drawdown-auto-flatten`（主線程在派 Task 1 前建立）。

---

## 檔案結構

| 檔案 | 動作 | 責任 |
|---|---|---|
| `src/drawdown.py` | 新增 | `DrawdownGuard` 純狀態機＋`apply_drawdown_gate`（狀態 → 日誌／告警／回傳字串） |
| `src/flatten.py` | 新增 | `flatten_account`（一輪：撤單、平倉、讀回驗證）＋`flatten_until_flat`（重試到清空） |
| `src/config.py` | 修改 | 新增 `DRAWDOWN_CONFIRM_READS` |
| `src/telegram.py` | 修改 | 新增三個告警；改 `alert_drawdown` 文案 |
| `src/trader.py` | 修改（D4） | `close_position` 檢查拒單 |
| `main.py` | 修改 | 接線：`run_sync` 用 guard、`_should_run`、`_handle_status` |
| `tests/test_drawdown_guard.py` | 新增 | 錨例 A1–A6 |
| `tests/test_flatten_alerts.py` | 新增 | 設定預設值與三個告警 |
| `tests/test_close_rejected.py` | 新增（D4） | 平倉被拒不發平倉通知 |
| `tests/test_flatten.py` | 新增 | 清倉一輪與重試迴圈 |
| `tests/test_main_drawdown_flow.py` | 新增 | 閘門、`run_sync` 三態、排程、接線 |
| `README.md`、`.env.example` | 修改 | 說明新行為與新設定 |

---

### Task 1: `DrawdownGuard` 純狀態機 `@sdd`

**Files:**
- Create: `src/drawdown.py`
- Test: `tests/test_drawdown_guard.py`

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_drawdown_guard.py`：

```python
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
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_drawdown_guard.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'src.drawdown'`

- [ ] **Step 3: 寫實作**

建立 `src/drawdown.py`：

```python
"""回撤熔斷的確認狀態機。

判準（預註冊，見 docs/plans/2026-11-24-drawdown-auto-flatten.md）：
    P = max(peak, E)；dd = (P - E) / P
    有效讀值：E > 0 且 peak > 0
    單次超標 ⟺ dd > limit（嚴格大於）
    熔斷 ⟺ 連續 confirm_reads 次有效讀值都超標
    有效且未超標 → 連續計數歸零
    無效讀值 → 不計數、不歸零（讀不到錢 ≠ 錢虧光）
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class DrawdownReading:
    status: str       # "ok" | "pending" | "trip" | "unknown"
    drawdown: float   # 本次回撤比例；unknown 時為 0.0
    streak: int       # 本次觀察後的連續超標次數
    peak: float       # 本次採用的高點 P；unknown 時為 0.0


class DrawdownGuard:
    """純狀態機，不做任何 IO。"""

    def __init__(self, limit: float, confirm_reads: int = 3) -> None:
        self.limit = float(limit)
        self.confirm_reads = max(1, int(confirm_reads))
        self.streak = 0

    @property
    def armed(self) -> bool:
        """確認中（已有至少一次超標、尚未歸零）。"""
        return self.streak > 0

    def observe(self, current: float, peak: float) -> DrawdownReading:
        if current <= 0 or peak <= 0:
            return DrawdownReading("unknown", 0.0, self.streak, 0.0)
        p = max(peak, current)
        dd = (p - current) / p
        if dd > self.limit:
            self.streak += 1
            status = "trip" if self.streak >= self.confirm_reads else "pending"
            return DrawdownReading(status, dd, self.streak, p)
        self.streak = 0
        return DrawdownReading("ok", dd, 0, p)
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/test_drawdown_guard.py -q`
Expected: `9 passed`

- [ ] **Step 5: Commit**

```bash
git add src/drawdown.py tests/test_drawdown_guard.py
git commit -m "feat(drawdown): confirmation state machine for the drawdown breaker"
```

---

### Task 2: 設定與 Telegram 告警 `@sdd`

**Files:**
- Modify: `src/config.py`（`MAX_DRAWDOWN_PCT` 那一行的下一行，約 :73）
- Modify: `src/telegram.py`（`alert_drawdown`，約 :277-286）
- Test: `tests/test_flatten_alerts.py`

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_flatten_alerts.py`：

```python
"""熔斷清倉相關的設定預設值與 Telegram 告警文案。"""
from src import config, telegram


def _capture(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "_send",
                        lambda text, **k: sent.append((text, k)) or True)
    return sent


def test_confirm_reads_default_is_three():
    assert config.DRAWDOWN_CONFIRM_READS == 3


def test_alert_drawdown_says_flatten_starts(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_drawdown(1124.0, 1411.0, 0.2034)
    text, kw = sent[0]
    assert "開始自動清倉" in text
    assert "$1,411.00" in text and "$1,124.00" in text and "20.3%" in text
    assert kw.get("retries") == 2


def test_alert_drawdown_pending(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_drawdown_pending(790.0, 1000.0, 0.21, 2, 3)
    text, kw = sent[0]
    assert "2/3" in text
    assert "21.0%" in text
    assert "暫停" in text
    assert kw.get("retries") == 2
    assert kw.get("dedup_key") == "dd_pending:2"


def test_alert_flatten_incomplete_lists_residual(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_incomplete(
        4, {"xyz:NVDA": {"side": "long", "size": 2.57}}, 1, ["掛單:xyz"])
    text, kw = sent[0]
    assert "第 4 輪" in text
    assert "xyz:NVDA" in text and "long" in text and "2.57" in text
    assert "剩餘掛單：</b>1" in text
    assert "掛單:xyz" in text
    assert kw.get("retries") == 2
    assert kw.get("dedup_key") == "flatten_incomplete:xyz:NVDA|1|掛單:xyz"


def test_alert_flatten_incomplete_with_nothing_readable(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_incomplete(1, {}, 0, ["部位:預設"])
    text, _ = sent[0]
    assert "剩餘部位：</b>無" in text
    assert "部位:預設" in text


def test_alert_flatten_done(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_done(3)
    text, kw = sent[0]
    assert "清倉完成" in text and "3 輪" in text
    assert kw.get("retries") == 2
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_flatten_alerts.py -q`
Expected: FAIL，`AttributeError: module 'src.config' has no attribute 'DRAWDOWN_CONFIRM_READS'`

- [ ] **Step 3: 加設定**

在 `src/config.py` 的 `MAX_DRAWDOWN_PCT = _env_float("MAX_DRAWDOWN_PCT", "0.20")` 正下方加：

```python
# 回撤熔斷確認次數：連續這麼多次有效讀值都超過 MAX_DRAWDOWN_PCT 才清倉（每分鐘重讀一次）
DRAWDOWN_CONFIRM_READS = _env_int("DRAWDOWN_CONFIRM_READS", "3")
```

- [ ] **Step 4: 改 `alert_drawdown` 並加三個告警**

把 `src/telegram.py` 的整個 `alert_drawdown` 函式換成下面四個函式：

```python
def alert_drawdown(current_value: float, peak: float, drawdown_pct: float) -> None:
    _send(
        f"【警告】帳戶回撤超過上限，已停止跟單，開始自動清倉！ 🛑\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>近期高點：</b>${peak:,.2f}\n"
        f"<b>當前帳戶：</b>${current_value:,.2f}\n"
        f"<b>回撤幅度：</b>{drawdown_pct:.1%}\n"
        f"將撤掉全部掛單並市價平掉全部部位；清空後服務會退出，請確認後再手動重新啟動",
        retries=2,
    )


def alert_drawdown_pending(current_value: float, peak: float, drawdown_pct: float,
                           streak: int, need: int) -> None:
    """回撤超標、確認中：已暫停開新倉，尚未清倉。"""
    _send(
        f"【警告】帳戶回撤超過上限，確認中（{streak}/{need}）⚠️\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>近期高點：</b>${peak:,.2f}\n"
        f"<b>當前帳戶：</b>${current_value:,.2f}\n"
        f"<b>回撤幅度：</b>{drawdown_pct:.1%}\n"
        f"已暫停開新倉與掛新單，每分鐘重讀一次；連續 {need} 次都超標將自動清倉",
        dedup_key=f"dd_pending:{streak}",
        retries=2,
    )


def alert_flatten_incomplete(round_no: int, remaining_positions: dict,
                             remaining_orders: int, read_failed: list) -> None:
    """清倉一輪後仍未確認清空：列出殘留，60 秒後重試。"""
    pos_txt = "、".join(
        f"{_e(c)} {_e(str(p.get('side')))} {p.get('size')}"
        for c, p in sorted(remaining_positions.items())
    ) or "無"
    failed_txt = "、".join(_e(x) for x in read_failed) or "無"
    key = "|".join([
        ",".join(sorted(remaining_positions)),
        str(remaining_orders),
        ",".join(read_failed),
    ])
    _send(
        f"【警告】熔斷清倉尚未完成（第 {round_no} 輪）⚠️\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>剩餘部位：</b>{pos_txt}\n"
        f"<b>剩餘掛單：</b>{remaining_orders}\n"
        f"<b>讀取失敗：</b>{failed_txt}\n"
        f"60 秒後自動重試，清空前不會退出",
        dedup_key=f"flatten_incomplete:{key}",
        retries=2,
    )


def alert_flatten_done(rounds: int) -> None:
    _send(
        f"【系統】熔斷清倉完成：部位與掛單皆已歸零 ✅\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>輪數：</b>{rounds} 輪",
        retries=2,
    )
```

- [ ] **Step 5: 跑測試確認通過**

Run: `python3 -m pytest tests/test_flatten_alerts.py tests/test_alert_retry.py -q`
Expected: 全部 passed。若 `tests/test_alert_retry.py` 因 `alert_drawdown` 文案改變而失敗，**停下來回報**，不要自行改既有測試。

- [ ] **Step 6: Commit**

```bash
git add src/config.py src/telegram.py tests/test_flatten_alerts.py
git commit -m "feat(telegram,config): drawdown confirmation setting and flatten alerts"
```

---

### Task 3: `close_position` 檢查交易所拒單 `@inline`（D4，待使用者確認）

背景：`close_position` 目前不看回應裡的錯誤。交易所拒單（例如 xyz 休市）時，它照樣記一行「平倉」並發 `tg.notify_close`，損益還用未實現損益頂替。清倉迴圈每分鐘重試一次，會每分鐘發一則假的「已平倉」通知。這個修改同時影響部位安全網的平倉路徑：被拒時從「假通知」變成「告警」。

**Files:**
- Modify: `src/trader.py`（`close_position`，約 :347-350）
- Test: `tests/test_close_rejected.py`

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_close_rejected.py`：

```python
"""平倉被交易所拒絕時：不發平倉通知、發告警、回 None。"""
from src import monitor
from tests.test_live_execution import (
    FakeExchange, _err_result, _live_trader, captured_tg,  # noqa: F401
)


def test_rejected_default_dex_close_alerts_and_returns_none(captured_tg):
    ex = FakeExchange(results={"market_close": _err_result("Reduce only order would increase position")})
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is None
    assert captured_tg["notify_close"] == []
    assert len(captured_tg["alert_error"]) == 1
    args, _ = captured_tg["alert_error"][0]
    assert args[0] == "平倉被拒"
    assert "BTC" in args[1] and "Reduce only" in args[1]


def test_rejected_xyz_close_alerts_and_returns_none(captured_tg, monkeypatch):
    monkeypatch.setattr(monitor, "get_mid_price", lambda api_url, coin: 150.0)
    ex = FakeExchange(results={"order": _err_result("Market is closed")})
    t = _live_trader(ex)
    assert t.close_position("xyz:NVDA", True, 1.0, api_url="api") is None
    assert captured_tg["notify_close"] == []
    args, _ = captured_tg["alert_error"][0]
    assert args[0] == "平倉被拒"
    assert "xyz:NVDA" in args[1] and "Market is closed" in args[1]


def test_top_level_error_close_alerts(captured_tg):
    ex = FakeExchange(results={"market_close": {"status": "err", "response": "Too many requests"}})
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is None
    assert captured_tg["notify_close"] == []
    assert "Too many requests" in captured_tg["alert_error"][0][0][1]


def test_accepted_close_still_notifies(captured_tg):
    ex = FakeExchange()
    t = _live_trader(ex)
    assert t.close_position("BTC", True, 0.01) is not None
    assert len(captured_tg["notify_close"]) == 1
    assert captured_tg["alert_error"] == []
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_close_rejected.py -q`
Expected: 前三個 FAIL（`close_position` 回傳了 dict、`notify_close` 被呼叫），第四個 PASS。

- [ ] **Step 3: 寫實作**

在 `src/trader.py` 的 `close_position` 裡，緊接在這一段之後：

```python
            if result is None:
                logger.warning(f"平倉 {coin} 回傳 None，倉位可能已不存在，跳過通知")
                return None
```

插入：

```python
            err = _extract_order_error(result)
            if err:
                logger.error(f"平倉 {coin} {action} 被拒: {err}")
                tg.alert_error("平倉被拒", f"{coin} {action}: {err}")
                return None
```

`_extract_order_error` 在 `src/trader.py` 檔頭已經 import；若沒有，從 `.instrument` 補上。

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/ -q`
Expected: 全部 passed（193 ＋ Task 1 的 9 ＋ Task 2 的 6 ＋本 task 的 4 = 212）。既有測試若因這個修改失敗，代表有測試依賴「被拒仍通知」的舊行為——回報該測試名稱與斷言，不要自行改它。

- [ ] **Step 5: Commit**

```bash
git add src/trader.py tests/test_close_rejected.py
git commit -m "fix(trader): rejected close alerts instead of sending a false close notification"
```

---

### Task 4: 清倉模組 `src/flatten.py` `@inline`

設計要點：

- 一輪 = 讀掛單與部位 → 逐筆撤單 → 逐筆平倉 → 等 2 秒 → **重新讀一次**判斷是否清空。
- 「清空」的唯一定義：這次讀回**沒有任何讀取失敗**，且掛單數 0、部位數 0。只要有一個 dex 讀不到，就不算清空。
- 不相信 `cancel_one`、`close_position` 的回傳值（見背景）。
- 單一幣的例外不得中斷其他幣的平倉。
- `flatten_until_flat` 沒有重試上限（D2）。

**Files:**
- Create: `src/flatten.py`
- Test: `tests/test_flatten.py`

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_flatten.py`：

```python
"""熔斷清倉：撤單 → 平倉 → 讀回驗證；沒清空就重試到清空。"""
import pytest

from src import flatten


class Book:
    """假帳戶：掛單、部位，以及可注入的讀取失敗。"""

    def __init__(self, orders=None, positions=None):
        self.orders = list(orders or [])
        self.positions = dict(positions or {})
        self.stuck = set()              # 平不掉的幣
        self.order_failed_dexs = set()  # 掛單查詢失敗的 dex
        self.state_failed_dexs = set()  # 部位查詢失敗的 dex（不拋例外的那種）
        self.state_raises = False       # 預設 dex 部位查詢拋例外

    def get_orders(self, api_url, address):
        return list(self.orders), set(self.order_failed_dexs)

    def get_state(self, api_url, address):
        if self.state_raises:
            raise RuntimeError("default dex down")
        return {"account_value": 0.0, "positions": dict(self.positions),
                "failed_dexs": set(self.state_failed_dexs)}


class FakeTrader:
    def __init__(self, book, raise_on=None):
        self.book = book
        self.calls = []
        self.raise_on = raise_on

    def cancel_one(self, coin, oid):
        self.calls.append(("cancel", coin, oid))
        self.book.orders = [o for o in self.book.orders if o["oid"] != oid]
        return True

    def close_position(self, coin, is_buy, size, unrealized_pnl=0.0,
                       my_address="", api_url=""):
        self.calls.append(("close", coin, is_buy, size))
        if coin == self.raise_on:
            raise RuntimeError("boom")
        if coin not in self.book.stuck:
            self.book.positions.pop(coin, None)
        return {"status": "ok"}


@pytest.fixture
def wired(monkeypatch):
    def _wire(book):
        monkeypatch.setattr(flatten, "get_trader_open_orders", book.get_orders)
        monkeypatch.setattr(flatten, "get_my_state", book.get_state)
    return _wire


@pytest.fixture
def tg_rec(monkeypatch):
    rec = {"alert_flatten_incomplete": [], "alert_flatten_done": [], "alert_error": []}
    for name in rec:
        monkeypatch.setattr(flatten.tg, name,
                            (lambda n: (lambda *a, **k: rec[n].append((a, k))))(name))
    return rec


def _book():
    return Book(
        orders=[{"coin": "HYPE", "oid": 1}, {"coin": "xyz:NVDA", "oid": 2}],
        positions={
            "HYPE": {"side": "long", "size": 15.42, "unrealized_pnl": -3.0},
            "xyz:NVDA": {"side": "short", "size": 2.57, "unrealized_pnl": 1.0},
        },
    )


def _no_sleep(_sec):
    return None


def test_cancels_all_then_closes_all_and_confirms_flat(wired, tg_rec):
    book = _book()
    wired(book)
    t = FakeTrader(book)
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    kinds = [c[0] for c in t.calls]
    assert kinds == ["cancel", "cancel", "close", "close"]   # 先撤完再平
    assert ("close", "HYPE", True, 15.42) in t.calls         # 多單 → is_buy=True
    assert ("close", "xyz:NVDA", False, 2.57) in t.calls     # 空單 → is_buy=False
    assert res.flat is True
    assert res.cancelled == 2 and res.close_attempts == 2
    assert res.remaining_positions == {} and res.remaining_orders == 0
    assert res.read_failed == []


def test_stuck_position_is_not_flat(wired, tg_rec):
    book = _book()
    book.stuck = {"xyz:NVDA"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert list(res.remaining_positions) == ["xyz:NVDA"]


def test_order_read_failure_is_not_flat_even_when_nothing_seen(wired, tg_rec):
    book = Book()
    book.order_failed_dexs = {"xyz"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["掛單:xyz"]


def test_state_read_exception_is_not_flat_and_does_not_raise(wired, tg_rec):
    book = Book()
    book.state_raises = True
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["部位:預設"]


def test_state_failed_dex_is_not_flat(wired, tg_rec):
    book = Book()
    book.state_failed_dexs = {"xyz"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["部位:xyz"]


def test_one_close_exception_does_not_block_the_others(wired, tg_rec):
    book = _book()
    wired(book)
    t = FakeTrader(book, raise_on="HYPE")
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    assert ("close", "xyz:NVDA", False, 2.57) in t.calls
    assert list(res.remaining_positions) == ["HYPE"]
    assert res.flat is False
    assert len(tg_rec["alert_error"]) == 1


def test_already_flat_account_makes_no_writes_and_skips_settle(wired, tg_rec):
    book = Book()
    wired(book)
    t = FakeTrader(book)
    slept = []
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=slept.append)
    assert t.calls == [] and slept == []
    assert res.flat is True


def test_until_flat_retries_every_60s_until_flat(wired, tg_rec):
    book = _book()
    book.stuck = {"xyz:NVDA"}
    wired(book)
    t = FakeTrader(book)
    slept = []

    def sleep_fn(sec):
        slept.append(sec)
        if slept.count(60.0) == 2:      # 第二次重試等待後市場開了
            book.stuck = set()

    rounds = flatten.flatten_until_flat(t, "api", "0xme", sleep_fn=sleep_fn)
    assert rounds == 3
    assert slept.count(60.0) == 2
    assert len(tg_rec["alert_flatten_incomplete"]) == 2
    args, _ = tg_rec["alert_flatten_incomplete"][0]
    assert args[0] == 1 and list(args[1]) == ["xyz:NVDA"]
    assert tg_rec["alert_flatten_done"] == [((3,), {})]


def test_until_flat_survives_a_round_that_raises(wired, tg_rec, monkeypatch):
    book = Book()
    wired(book)
    real = flatten.flatten_account
    n = {"calls": 0}

    def flaky(*a, **k):
        n["calls"] += 1
        if n["calls"] == 1:
            raise RuntimeError("unexpected")
        return real(*a, **k)

    monkeypatch.setattr(flatten, "flatten_account", flaky)
    rounds = flatten.flatten_until_flat(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert rounds == 2
    assert len(tg_rec["alert_error"]) == 1
    assert tg_rec["alert_flatten_done"] == [((2,), {})]
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_flatten.py -q`
Expected: FAIL，`ImportError: cannot import name 'flatten' from 'src'`

- [ ] **Step 3: 寫實作**

建立 `src/flatten.py`：

```python
"""熔斷清倉：撤掉全部掛單、市價平掉全部永續部位，並以讀回驗證帳戶真的清空。

「清空」的唯一定義：讀回時沒有任何讀取失敗，且掛單數 0、部位數 0。
不採信 cancel_one / close_position 的回傳值——它們不保證交易所真的接受了。
現貨資產不在範圍內（機器人不買現貨）。
"""
import logging
import time
from dataclasses import dataclass, field

from . import telegram as tg
from .monitor import get_my_state, get_trader_open_orders

logger = logging.getLogger(__name__)

FLATTEN_SETTLE_SEC = 2.0    # 送出後等交易所結算再讀回
FLATTEN_RETRY_SEC = 60.0    # 未清空時的重試間隔


@dataclass
class FlattenResult:
    flat: bool
    cancelled: int = 0
    close_attempts: int = 0
    remaining_positions: dict = field(default_factory=dict)
    remaining_orders: int = 0
    read_failed: list = field(default_factory=list)


def _read_book(api_url: str, address: str) -> tuple:
    """讀我方掛單與部位。回傳 (orders, positions, read_failed)。

    read_failed 非空代表這次讀值不完整，呼叫端不得據此判定「已清空」。
    """
    read_failed = []
    orders, failed = get_trader_open_orders(api_url, address)
    for dex in sorted(failed):
        read_failed.append(f"掛單:{dex or '預設'}")
    positions = {}
    try:
        state = get_my_state(api_url, address)
        positions = dict(state.get("positions", {}))
        for dex in sorted(state.get("failed_dexs", set())):
            read_failed.append(f"部位:{dex or '預設'}")
    except Exception as e:
        logger.error(f"[清倉] 讀取部位失敗: {e}")
        read_failed.append("部位:預設")
    return orders, positions, read_failed


def flatten_account(trader, api_url: str, address: str,
                    settle_sec: float = FLATTEN_SETTLE_SEC,
                    sleep_fn=time.sleep) -> FlattenResult:
    """執行一輪清倉並讀回驗證。不拋出單筆撤單／平倉的例外。"""
    orders, positions, _ = _read_book(api_url, address)

    cancelled = 0
    for o in orders:
        try:
            if trader.cancel_one(o["coin"], o["oid"]):
                cancelled += 1
        except Exception as e:
            logger.error(f"[清倉] 撤單 {o.get('coin')} oid={o.get('oid')} 例外: {e}")

    close_attempts = 0
    for coin, pos in positions.items():
        close_attempts += 1
        try:
            trader.close_position(
                coin, pos["side"] == "long", pos["size"],
                pos.get("unrealized_pnl", 0.0), address, api_url,
            )
        except Exception as e:
            logger.error(f"[清倉] 平倉 {coin} 例外: {e}")
            tg.alert_error("清倉平倉例外", f"{coin}: {e}")

    if orders or positions:
        sleep_fn(settle_sec)

    v_orders, v_positions, v_failed = _read_book(api_url, address)
    flat = not v_failed and not v_orders and not v_positions
    logger.info(
        f"[清倉] 本輪撤單 {cancelled}、平倉嘗試 {close_attempts} → "
        f"剩餘部位 {len(v_positions)}、剩餘掛單 {len(v_orders)}、讀取失敗 {v_failed}"
    )
    return FlattenResult(
        flat=flat,
        cancelled=cancelled,
        close_attempts=close_attempts,
        remaining_positions=v_positions,
        remaining_orders=len(v_orders),
        read_failed=v_failed,
    )


def flatten_until_flat(trader, api_url: str, address: str,
                       retry_sec: float = FLATTEN_RETRY_SEC,
                       sleep_fn=time.sleep) -> int:
    """重複清倉直到讀回確認清空，回傳用了幾輪。沒有重試上限。"""
    round_no = 0
    while True:
        round_no += 1
        try:
            res = flatten_account(trader, api_url, address, sleep_fn=sleep_fn)
        except Exception as e:
            logger.error(f"[清倉] 第 {round_no} 輪例外: {e}", exc_info=True)
            tg.alert_error("清倉輪次例外", f"第 {round_no} 輪: {e}",
                           f"{int(retry_sec)} 秒後重試")
            sleep_fn(retry_sec)
            continue
        if res.flat:
            logger.info(f"[清倉] 第 {round_no} 輪確認清空")
            tg.alert_flatten_done(round_no)
            return round_no
        logger.error(
            f"[清倉] 第 {round_no} 輪後未清空：部位 {sorted(res.remaining_positions)}、"
            f"掛單 {res.remaining_orders}、讀取失敗 {res.read_failed}"
        )
        tg.alert_flatten_incomplete(
            round_no, res.remaining_positions, res.remaining_orders, res.read_failed)
        sleep_fn(retry_sec)
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest tests/test_flatten.py -q`
Expected: `9 passed`

- [ ] **Step 5: Commit**

```bash
git add src/flatten.py tests/test_flatten.py
git commit -m "feat(flatten): cancel all orders, close all positions, verify by read-back, retry until flat"
```

---

### Task 5: 閘門與 `main.py` 接線 `@inline`

行為規格：

| `run_sync` 回傳 | 意義 | 主程式動作 |
|---|---|---|
| `"ok"` | 未超標，或讀不到淨值且不在確認中 | 照常（已完成同步） |
| `"pending"` | 超標確認中，或確認中讀不到淨值 | 本輪**沒有**同步（不掛單、不開倉）；下一分鐘無條件再跑 |
| `"drawdown"` | 連續 N 次確認 | 呼叫 `flatten_until_flat`，清空後發停止通知並結束 |

- 確認中（`guard.armed`）不論是否美股活躍時段，每分鐘都要跑。
- `--once` 不清倉：回傳 `"drawdown"` 時只記一行 log。
- dry-run 不做回撤判定（維持現狀）。

**Files:**
- Modify: `src/drawdown.py`（加 `apply_drawdown_gate`）
- Modify: `main.py`（import、`run_sync`、`main()`）
- Test: `tests/test_main_drawdown_flow.py`

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_main_drawdown_flow.py`：

```python
"""熔斷流程接線：閘門三態、run_sync 確認中不同步、排程、觸發後清倉。"""
from datetime import datetime

import main as main_mod
from src import drawdown
from src.drawdown import DrawdownGuard, apply_drawdown_gate

BREACH = (790.0, 1000.0)
OK = (900.0, 1000.0)
BAD = (0.0, 0.0)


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
    monkeypatch.setattr(main_mod, "get_account_equity", lambda *a, **k: next(it))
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
```

`print_status`／`print_orders`（`main.py:54-92`）若需要假資料多帶欄位，補齊測試裡的假資料即可，不得改這兩個函式。

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest tests/test_main_drawdown_flow.py -q`
Expected: FAIL，`ImportError: cannot import name 'apply_drawdown_gate' from 'src.drawdown'`

- [ ] **Step 3: 加 `apply_drawdown_gate`**

在 `src/drawdown.py` 檔頭 docstring 之後、`from dataclasses import dataclass` 附近補上 import 與 logger：

```python
import logging

from . import telegram as tg

logger = logging.getLogger(__name__)
```

在檔尾加：

```python
def apply_drawdown_gate(guard: DrawdownGuard, current: float, peak: float) -> str:
    """把一次淨值讀值餵給 guard，負責日誌與告警。回傳 "ok" | "pending" | "drawdown"。

    "pending" 的意思是本輪不得同步（不開新倉、不掛新單）。
    """
    r = guard.observe(current, peak)
    if r.status == "trip":
        logger.error(
            f"帳戶回撤 {r.drawdown:.1%}（高點 ${r.peak:,.0f} → 現值 ${current:,.0f}）"
            f"連續 {r.streak} 次確認超過上限，停止跟單並清倉！"
        )
        tg.alert_drawdown(current, r.peak, r.drawdown)
        return "drawdown"
    if r.status == "pending":
        logger.warning(
            f"帳戶回撤 {r.drawdown:.1%}（高點 ${r.peak:,.0f} → 現值 ${current:,.0f}）超過上限，"
            f"確認中 {r.streak}/{guard.confirm_reads}：本輪暫停同步"
        )
        tg.alert_drawdown_pending(current, r.peak, r.drawdown, r.streak, guard.confirm_reads)
        return "pending"
    if r.status == "unknown" and guard.armed:
        logger.warning(
            f"回撤確認中（{guard.streak}/{guard.confirm_reads}）但本輪讀不到淨值："
            f"不計數、不歸零，維持暫停同步"
        )
        tg.alert_error(
            "回撤確認中讀不到淨值",
            f"已確認 {guard.streak}/{guard.confirm_reads} 次，本輪讀值無效",
            "維持暫停開新倉與掛新單，下一分鐘重讀",
        )
        return "pending"
    return "ok"
```

- [ ] **Step 4: 改 `main.py` 的 import**

`from src.config import (...)` 加入 `DRAWDOWN_CONFIRM_READS`。在 `from src import weight` 之後加：

```python
from src.drawdown import DrawdownGuard, apply_drawdown_gate
from src.flatten import flatten_until_flat
```

- [ ] **Step 5: 改 `run_sync`**

簽名改成（`guard` 為必填的 keyword-only 參數，避免呼叫端漏傳而靜默失去保護）：

```python
def run_sync(trader, is_dry_run, orders_only=False, *, guard: DrawdownGuard) -> str:
    """
    執行一次完整同步。
    orders_only=True 時只做掛單鏡像，跳過部位安全網（不以市價接部位）。
    回傳狀態字串："ok" | "pending" | "drawdown"。
      pending  = 回撤超標確認中，本輪沒有同步
      drawdown = 連續確認達標，呼叫端必須清倉
    例外往外拋給呼叫端計算連續錯誤。
    """
```

把現有這一段（`main.py:172-182`）：

```python
        # 回撤保護：當前與高點同取自 portfolio 的「總帳戶淨值」。
        peak = max(peak, current_equity)
        if peak > 0:
            drawdown = (peak - current_equity) / peak
            if drawdown > MAX_DRAWDOWN_PCT:
                logger.error(
                    f"帳戶回撤 {drawdown:.1%}（高點 ${peak:,.0f} → 現值 ${current_equity:,.0f}）"
                    f"超過上限，停止跟單！"
                )
                tg.alert_drawdown(current_equity, peak, drawdown)
                return "drawdown"
```

換成：

```python
        # 回撤保護：當前與高點同取自 portfolio 的「總帳戶淨值」（同一次呼叫、同源）。
        # 連續 DRAWDOWN_CONFIRM_READS 次有效讀值超標才回 "drawdown"；確認中回 "pending" 不同步。
        gate = apply_drawdown_gate(guard, current_equity, peak)
        if gate != "ok":
            return gate
```

- [ ] **Step 6: 在 `run_sync` 定義之後、`main()` 之前加兩個函式**

```python
def _should_run(now: datetime, active: bool, armed: bool) -> bool:
    """這一分鐘要不要跑同步。armed＝回撤確認中，必須每分鐘重讀淨值。"""
    if active or armed:
        return True
    if OFFHOURS_SYNC_MODE == "5min":
        return now.minute % 5 == 0
    return now.minute == CHECK_MINUTE


def _handle_status(status: str, trader) -> bool:
    """處理 run_sync 的回傳。回傳 True 表示主程式應該結束。"""
    if status == "drawdown":
        rounds = flatten_until_flat(trader, HL_API_URL, WALLET_ADDRESS)
        tg.alert_bot_stopped(f"回撤超過上限，已清空部位與掛單（{rounds} 輪）")
        return True
    return False
```

- [ ] **Step 7: 改 `main()`**

1. 在 `consecutive_errors = 0` 之前建立 guard：

```python
    guard = DrawdownGuard(MAX_DRAWDOWN_PCT, DRAWDOWN_CONFIRM_READS)
```

2. `--once` 區塊改成：

```python
    if args.once:
        try:
            status = run_sync(trader, is_dry_run, orders_only, guard=guard)
            if status != "ok":
                logger.warning(f"--once 回撤狀態：{status}（--once 不會自動清倉）")
        except Exception as e:
            logger.error(f"同步錯誤: {e}", exc_info=True)
            sys.exit(1)
        return
```

3. 啟動首輪：

```python
            status = run_sync(trader, is_dry_run, orders_only, guard=guard)
            if _handle_status(status, trader):
                return
```

4. 迴圈內的排程判斷，把現有的 `if active: ... elif ...: ... else: ...` 三段換成：

```python
            should_run = _should_run(now, active, guard.armed)
```

5. 迴圈內的同步呼叫：

```python
                    status = run_sync(trader, is_dry_run, orders_only, guard=guard)
                    if _handle_status(status, trader):
                        break
                    consecutive_errors = 0
```

- [ ] **Step 8: 跑測試確認通過**

Run: `python3 -m pytest tests/ -q`
Expected: 全部 passed（含 Task 3 為 232；跳過 Task 3 為 228）。

Run: `grep -c "_handle_status(" main.py`
Expected: `3`（一個定義、兩個呼叫點）

Run: `grep -c "alert_bot_stopped(\"回撤超過上限\")" main.py`
Expected: `0`（舊的直接退出路徑已歸零）

Run: `python3 -m py_compile main.py src/drawdown.py src/flatten.py`
Expected: 無輸出

- [ ] **Step 9: Commit**

```bash
git add main.py src/drawdown.py tests/test_main_drawdown_flow.py
git commit -m "feat(main): confirm drawdown over consecutive reads, then flatten the account before stopping"
```

---

### Task 6: 文件 `@sdd`

**Files:**
- Modify: `.env.example`（`MAX_DRAWDOWN_PCT=0.20` 那一行，約 :57）
- Modify: `README.md`（約 :17 的風險提示清單）

- [ ] **Step 1: `.env.example`**

把 `MAX_DRAWDOWN_PCT=0.20` 上方的註解行與該行，換成：

```
# 最大虧損比例 (0.0 ~ 1.0)：帳戶淨值相對「近一週高點」的回撤超過此比例即熔斷。
# 熔斷動作：撤掉全部掛單、市價平掉全部永續部位，確認清空後服務退出（不會自動重啟）。
# 平不掉（如美股休市）會每分鐘重試並發 Telegram，清空前不退出。現貨資產不會被賣出。
# 注意：基準是近一週高點，清倉後一週內重啟會立刻再次熔斷。
MAX_DRAWDOWN_PCT=0.20
# 熔斷確認次數：連續這麼多次讀值都超標才清倉（每分鐘重讀一次，預設 3）。
# 第一次超標起就暫停開新倉與掛新單。讀不到淨值的那幾次不算數。
DRAWDOWN_CONFIRM_READS=3
```

- [ ] **Step 2: `README.md`**

在 `README.md` 含有 `MAX_DRAWDOWN_PCT` 的那一個清單項目（約 :17）正下方，加一個同層級的清單項目：

```markdown
- **回撤熔斷會自動清倉**：淨值相對近一週高點的回撤連續 3 次（每分鐘一次，`DRAWDOWN_CONFIRM_READS`）超過 `MAX_DRAWDOWN_PCT` 時，機器人撤掉全部掛單、市價平掉全部永續部位，確認帳戶清空後才退出。確認期間暫停開新倉；平不掉的部位每分鐘重試並發 Telegram。現貨資產不會被賣出。清倉後一週內重啟會立刻再次熔斷。`--once` 與乾跑模式不會清倉。
```

- [ ] **Step 3: 驗收**

Run: `grep -c "DRAWDOWN_CONFIRM_READS" .env.example README.md`
Expected: `.env.example:1`、`README.md:1`（2026-11-24 主線程更正：原寫 2 是 plan 的計數錯誤，範本註解本來就不含變數名）

- [ ] **Step 4: Commit**

```bash
git add .env.example README.md
git commit -m "docs: describe automatic flatten on drawdown breaker and DRAWDOWN_CONFIRM_READS"
```

---

### Task 7: 審核與驗收（主線程＋reviewer，不派實作 agent）

- [ ] **Step 1: 主線程親跑全量測試**

Run: `python3 -m pytest tests/ -q`
Expected: 全部 passed，數量與 Task 5 Step 8 相同。

- [ ] **Step 2: 派 `reviewer`**，輸入只有 `git diff main...feat/drawdown-auto-flatten`、本 plan 檔、測試輸出。除一般審查外，要求逐一植入下列變異並回報哪個測試抓到（測試全綠不算證據，抓得到刻意植入的錯才算）：

| # | 變異 | 應被抓到的測試 |
|---|---|---|
| M1 | `src/drawdown.py`：`dd > self.limit` 改成 `>=` | `test_a2_exactly_at_limit_is_not_breach` |
| M2 | `src/drawdown.py`：無效讀值時把 `self.streak += 1` | `test_a6_failed_reads_never_trip` |
| M3 | `src/drawdown.py`：未超標時不歸零 | `test_a4_ok_reading_resets_streak` |
| M4 | `src/flatten.py`：`flat` 的判斷拿掉 `not v_failed` | `test_order_read_failure_is_not_flat_even_when_nothing_seen` |
| M5 | `src/flatten.py`：平倉迴圈拿掉 try/except | `test_one_close_exception_does_not_block_the_others` |
| M6 | `main.py`：`run_sync` 在 `gate == "pending"` 時不 return | `test_run_sync_does_not_sync_while_confirming_and_trips_on_third` |
| M7 | `src/flatten.py`：`flatten_until_flat` 未清空時直接 `return` | `test_until_flat_retries_every_60s_until_flat` |

每個變異驗完必須還原，並刪掉過期 pyc 後重跑全量測試確認回到全綠。

- [ ] **Step 3: 主線程複驗** reviewer 回報的每一條實跑證據（自己重跑，不轉述），裁決 findings，必要時補 task 寫回本檔。

- [ ] **Step 4: 向使用者回報**，並詢問是否合併與部署。部署會重啟實盤服務，必須使用者明確同意。

---

## 資料極限與已知風險

- 確認期間（約 2–3 分鐘）既有部位與掛單仍在場，行情續跌時清倉價會更差。這是用來換「不被單次假讀值清倉」的代價（D1）。
- 清倉用市價：預設 dex 走 `market_close`，xyz 走 reduce-only IoC（5% 滑點）。流動性差時可能分多輪才平完。
- xyz 休市時該部位平不掉，程式會一直重試到開市；這段期間部位仍暴露在跳空風險下，只能靠 Telegram 提醒人工處理。
- 清倉迴圈沒有重試上限。如果某筆掛單永遠撤不掉（例如人工掛的現貨單），程式會一直告警而不退出——這是刻意的，寧可吵也不要靜默留倉。
- 程式在清倉途中崩潰時，systemd 會重啟它；重啟後要重新連續確認 3 次才會繼續清倉，確認期間不會開新倉。
- 回撤基準沒有復位機制（D3）。
- 主迴圈本身（`while True`）沒有單元測試；接線靠 `_should_run`、`_handle_status` 兩個可測函式加上 grep 計數保證兩個呼叫點都走同一條路。

# Isolated 槓桿調降前自動補保證金 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 我方已持有 isolated 部位、要把槓桿調到比持有值更低時，先自動對該部位補足保證金（`updateIsolatedMargin`），再 `updateLeverage`，消除「調降被拒 → 該幣掛單與加倉全部被閘門擋住」的死鎖。

**Architecture:** 公式抽成 `instrument.py` 純函式；`Trader.prepare_entry`（進場單一閘門）在「isolated 且 新槓桿 < 持有槓桿」時先呼叫新方法 `ensure_isolated_margin`，兩條進場路徑（掛單對帳、安全網加倉）都自動涵蓋。補保證金是非冪等寫入，經 `ResilientExchange` 包裝並以部位 `marginUsed` 讀回驗證。補失敗 → 告警（fail loud）＋維持既有封鎖與 120s 退避（使用者裁決：B 維持封鎖）。

**Tech Stack:** Python 3.9、hyperliquid-python-sdk 0.24.0（`Exchange.update_isolated_margin(amount, name)`）、pytest。

---

## 背景（builder 必讀，不必再去翻對話）

### 事故（2026-10-15 伺服器日誌）

```
設定 xyz:DELL 槓桿 1x isolated 失敗: Isolated position does not have sufficient margin
available to decrease leverage. To decrease leverage, add margin to the position.
[SKIP] xyz:DELL isolated 槓桿 1x 設定失敗，跳過掛單   （×3，每輪）
[SKIP] xyz:SNDK isolated 槓桿 3x 設定失敗，跳過開倉   （安全網加倉也被擋）
同步完成：掛單(保留 75、改單 0、新增 0、取消 0) | 部位調整 5 筆（⚠掛單同步失敗）  缺少 8
```

1. 目標在 DELL/SNDK/SMSN 只有掛單（無部位）時，`Trader.entry_leverage` 看不到目標槓桿，用預設 `ISOLATED_ORDER_LEVERAGE=4`。我方掛單先成交 → 部位停在 4x isolated。
2. 目標成交後露出 1x/3x → `entry_leverage` 回 `min(目標, 持有)` = 1/3，比持有的 4 低。
3. 調降 isolated 槓桿 = 交易所要把 `notional/新槓桿 − 現有保證金` 從 **xyz 子帳本自由餘額** 搬進部位。unified 帳戶下「下單」會自動從 spot 拉錢，但 `updateLeverage` 不會；xyz 自由餘額恆近零（withdrawable 1.76），所以調降幾乎必敗。
4. `prepare_entry` 把這個失敗當「不安全」→ 該幣所有進場掛單與加倉跳過，120s 退避後下一輪再撞。死鎖：迴圈內沒有任何動作會釋放 xyz 保證金。

### 已實證的解法（另一 session 一次性腳本，2026-10-15 09:08 CST 跑過）

```
before withdrawable 1.757939
xyz:DELL: posValue=30.05 marginUsed=6.96 lev=4x -> target 1x, add $24.59   RESULT ok
xyz:SNDK: posValue=29.93 marginUsed=5.13 lev=4x -> target 3x, add $6.34    RESULT ok
xyz:SMSN: posValue=33.63 marginUsed=4.03 lev=4x -> target 3x, add $8.68    RESULT ok
after withdrawable 1.757939        ← xyz 自由餘額沒動，錢是從 spot 自動拉的
xyz:DELL: marginUsed=31.54
```

結論：unified 帳戶下 `Exchange.update_isolated_margin(need, "xyz:DELL")` 可成功且自動從 spot 拉錢；
`need = positionValue / 目標槓桿 − marginUsed + 緩衝`。補完後下一輪 `updateLeverage` 成功（10:10 日誌三檔 ok），缺的 8 筆掛單自動補齊。

### 使用者裁決（2026-10-14）

- A 做：調降前自動補保證金（本 plan）。
- B 維持封鎖：補保證金仍失敗時維持既有「跳過該幣進場」＋120s 退避，只把告警寫清楚。
- C 不做：`ISOLATED_ORDER_LEVERAGE` 維持 4。
- D 不做：一次性腳本不收進 repo。
- E 做：修完並部署後由主線程更新記憶檔（不在 builder 範圍）。

### 既有程式事實（已核對）

- `src/trader.py:159` `prepare_entry(coin, leverage, is_cross, what)` 是唯一進場閘門；`open_position` 與 `orders._set_entry_leverage` 都呼叫它。
- `src/trader.py:126` `set_leverage` 有成功快取 `_lev_set[coin] = (leverage, is_cross)` 與失敗退避 `_lev_fail_until[coin]`（`_LEV_FAIL_TTL = 120`）。
- `src/monitor.py:34` `_parse_positions` 建的部位 dict 已有 `leverage`、`leverage_type`、`notional`（= `positionValue`），**沒有** `margin_used`。
- `src/orders.py:118-132` `_build_desired` 的 spec 已帶 `target_leverage`、`held_leverage`；`_set_entry_leverage(trader, desired)` 在 `_reconcile_orders` 被呼叫 3 次（改單前、重掛、驗證重試補缺），該函式有 `api_url`、`my_address`。
- `src/sync.py:192` 安全網加倉呼叫 `trader.adjust_position(...)`，手上有 `my_pos`；`adjust_position` 加倉分支呼叫 `open_position`。
- `src/resilience.py:69` `ResilientExchange`：非冪等寫入用 `run(..., idempotent=False, verify=_verify)`，驗證偏向「假設已送達」。
- 測試基線：`python3 -m pytest tests/ -q` → **161 passed**。本機 `python3` 是系統 3.9；若源碼對、行為不符，刪 `~/Library/Caches/com.apple.python/<專案路徑>/` 下的過期 pyc 再跑。
- 告警：`tg.alert_error(error_type, detail, extra="")`，dedup key = `error:{error_type}:{detail}`（`extra` 不進 key）。

## 檔案地圖

| 檔案 | 動作 | 責任 |
|---|---|---|
| `src/instrument.py` | 修改 | 新增純函式 `isolated_margin_topup` |
| `src/monitor.py` | 修改 | 部位 dict 加 `margin_used` |
| `src/resilience.py` | 修改 | `ResilientExchange.update_isolated_margin`（非冪等＋verify） |
| `src/trader.py` | 修改 | `_margin_topped_up`、`Trader.ensure_isolated_margin`、`prepare_entry`/`open_position`/`adjust_position` 加 `held` |
| `src/orders.py` | 修改 | spec 帶 `held_pos`；`_set_entry_leverage` 傳 `held`/位址 |
| `src/sync.py` | 修改 | `adjust_position(..., held=my_pos)` |
| `tests/test_isolated_margin_topup.py` | 新建 | 全部新測試 |
| `README.md` | 修改 | 一句話說明自動補保證金 |

---

### Task 0: 開分支 `@sdd`

- [ ] **Step 1**

```bash
cd /Users/jim/projects/hl-copytrader && git checkout -b fix/isolated-margin-topup && git status --short
```
Expected: 無輸出（工作樹乾淨）。

---

### Task 1: 純函式、部位欄位、resilience 包裝 `@sdd`

**Files:**
- Modify: `src/instrument.py`（檔尾追加）
- Modify: `src/monitor.py:46-55`
- Modify: `src/resilience.py:101-104` 之前插入
- Test: `tests/test_isolated_margin_topup.py`（新建）

- [ ] **Step 1: 寫失敗測試**

建立 `tests/test_isolated_margin_topup.py`：

```python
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
```

- [ ] **Step 2: 跑測試確認失敗**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -5
```
Expected: 10 個測試 FAIL/ERROR（`isolated_margin_topup` 不存在、`margin_used` KeyError、`update_isolated_margin` AttributeError）。

- [ ] **Step 3: `src/instrument.py` 檔尾追加**

```python


# ── 調降 isolated 槓桿前的保證金補額 ──────────────────────────────
# 交易所規則：isolated 部位要調低槓桿，部位保證金必須先 ≥ notional/新槓桿，
# 缺的要從子帳本自由餘額搬進去；unified 帳戶下 updateLeverage 不會自動從 spot 拉錢，
# 但 updateIsolatedMargin 會（2026-10-15 實證）。
ISOLATED_MARGIN_BUFFER_USD = 1.5    # 固定緩衝，吸收 mark 價在讀取→送出之間的小波動
ISOLATED_MARGIN_BUFFER_PCT = 0.02   # 大部位改用比例緩衝（取兩者較大）


def isolated_margin_topup(notional: float, margin_used: float, new_leverage: int) -> float:
    """調降 isolated 槓桿到 new_leverage 前，需要補進部位的保證金（USD，2 位小數）。
    回 0.0 表示不必補（已足夠、或輸入無效）。notional 與 margin_used 必須來自同一次
    clearinghouseState 讀取（同源同基準）。"""
    try:
        notional = float(notional or 0.0)
        margin_used = float(margin_used or 0.0)
        new_leverage = int(new_leverage or 0)
    except (TypeError, ValueError):
        return 0.0
    if notional <= 0 or new_leverage <= 0:
        return 0.0
    required = notional / new_leverage
    if margin_used >= required:
        return 0.0
    buffer = max(ISOLATED_MARGIN_BUFFER_USD, required * ISOLATED_MARGIN_BUFFER_PCT)
    return round(required - margin_used + buffer, 2)
```

- [ ] **Step 4: `src/monitor.py` `_parse_positions` 的 dict 加一個欄位**

在 `"notional": float(pos.get("positionValue") or 0),` 之後加：

```python
            "margin_used": float(pos.get("marginUsed") or 0),
```

- [ ] **Step 5: `src/resilience.py` 在「已自帶 cancel→重掛 退回機制」註解之前插入**

```python
    # 補 isolated 保證金：非冪等（重送 = 重複補錢）→ 驗證後重試（無 _verify 則只跑一次）
    def update_isolated_margin(self, *a, _verify=None, **k):
        return run(lambda: self._ex.update_isolated_margin(*a, **k),
                   what="補 isolated 保證金", idempotent=False, verify=_verify)
```

並把 class docstring 的那行改成：

```python
    """包住 SDK Exchange，所有交易寫入經此分類。Trader 只持有這個包裝物件。
    冪等/ reduce-only → 直接重試；market_open / 非 reduce-only 掛單 / 補 isolated 保證金 →
    驗證後重試（由呼叫端以 _verify 提供驗證）；modify_order → 不重試（已自帶 cancel→重掛 退回）。"""
```

- [ ] **Step 6: 跑測試確認通過**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -3 && python3 -m pytest tests/ -q 2>&1 | tail -2
```
Expected: 新檔 `10 passed`；全量 `171 passed`。

- [ ] **Step 7: Commit**

```bash
git add src/instrument.py src/monitor.py src/resilience.py tests/test_isolated_margin_topup.py
git commit -m "feat(margin): isolated_margin_topup formula, margin_used in positions, resilient update_isolated_margin

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 2: `Trader` 補保證金閘門 `@inline`

**Files:**
- Modify: `src/trader.py`（import、模組 helper、`prepare_entry`、`open_position`、`adjust_position`）
- Test: `tests/test_isolated_margin_topup.py`（追加）

- [ ] **Step 1: 追加失敗測試**

在 `tests/test_isolated_margin_topup.py` 檔尾追加：

```python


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
```

- [ ] **Step 2: 跑測試確認失敗**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -5
```
Expected: Task 2 的 12 個測試 FAIL（`prepare_entry() got an unexpected keyword argument 'held'`、`_margin_topped_up` 不存在等）；Task 1 的 10 個仍 PASS。

- [ ] **Step 3: `src/trader.py` import 補上純函式**

把

```python
from .instrument import (
    _is_spot_coin, _round_size, _coin_dex, _order_type_and_px,
    _extract_order_error, _route_order_error,
    get_sz_decimals, get_max_leverage, get_only_isolated,
)
```

改成

```python
from .instrument import (
    _is_spot_coin, _round_size, _coin_dex, _order_type_and_px,
    _extract_order_error, _route_order_error,
    get_sz_decimals, get_max_leverage, get_only_isolated,
    isolated_margin_topup,
)
```

- [ ] **Step 4: `src/trader.py` 在 `_order_rests` 之後、`ENTRY_LEVERAGE_FALLBACK` 之前加模組 helper**

```python
def _margin_topped_up(api_url: str, my_address: str, coin: str, floor: float) -> bool:
    """驗證補 isolated 保證金是否已送達：偏向『假設已送達』（重補 = 重複搬錢）。
    只有讀到部位、且該部位 margin_used 仍 < floor 時才回 False（→ 允許重送）。
    部位不存在（已被平／清算）或無法查詢一律回 True。"""
    if not (api_url and my_address):
        return True
    try:
        from .monitor import get_my_state
        pos = get_my_state(api_url, my_address)["positions"].get(coin)
        if not pos:
            return True
        return float(pos.get("margin_used", 0) or 0) >= floor
    except Exception:
        return True


def _needs_isolated_decrease(held: Optional[dict], leverage: int) -> bool:
    """我方已持有 isolated 部位、且要調到比持有值更低的槓桿 → 需要先補保證金。"""
    if not held or held.get("leverage_type") != "isolated":
        return False
    try:
        return int(held.get("leverage", 0) or 0) > int(leverage)
    except (TypeError, ValueError):
        return False
```

- [ ] **Step 5: `src/trader.py` 把 `prepare_entry` 整個換掉，並在它前面加 `ensure_isolated_margin`**

把現有：

```python
    def prepare_entry(self, coin: str, leverage: int, is_cross: bool, what: str = "進場") -> bool:
        """進場前設定槓桿的唯一閘門。cross：設定失敗只影響保證金，放行；
        isolated：槓桿決定清算價，設定失敗就不准進場（回 False，呼叫端必須跳過）。"""
        ok = self.set_leverage(coin, leverage, is_cross)
        if ok or is_cross:
            return True
        logger.error(f"[SKIP] {coin} isolated 槓桿 {leverage}x 設定失敗，跳過{what}")
        return False
```

換成：

```python
    def ensure_isolated_margin(self, coin: str, leverage: int, held: dict,
                               my_address: str = "", api_url: str = "") -> bool:
        """調降 isolated 槓桿前，把部位保證金補到 ≥ notional/新槓桿（＋緩衝）。
        交易所規則：isolated 調降 = 要往部位搬保證金；unified 帳戶下 updateLeverage 不會
        自動從 spot 拉錢，updateIsolatedMargin 會（2026-10-15 實證）。
        回 False = 補失敗（已告警），呼叫端必須視同槓桿設定失敗（不進場＋退避）。"""
        need = isolated_margin_topup(held.get("notional", 0), held.get("margin_used", 0), leverage)
        if need <= 0:
            return True
        if not self.live_trading:
            logger.info(f"[DRY RUN] 補 {coin} isolated 保證金 ${need:.2f}（調降至 {leverage}x）")
            return True
        floor = float(held.get("margin_used", 0) or 0) + need * 0.9
        verify = lambda: _margin_topped_up(api_url, my_address, coin, floor)
        detail = f"{coin} 調降至 {leverage}x"
        try:
            result = self.exchange.update_isolated_margin(need, coin, _verify=verify)
            if isinstance(result, dict) and result.get("status") == "err":
                err = result.get("response", "")
                logger.error(f"補 {coin} isolated 保證金 ${need:.2f} 失敗: {err}")
                tg.alert_error("補保證金失敗", detail, f"需補 ${need:.2f}（spot 可用餘額可能不足）: {err}")
                return False
            logger.info(f"補 {coin} isolated 保證金 ${need:.2f}（調降至 {leverage}x）: {result}")
            return True
        except Exception as e:
            logger.error(f"補 {coin} isolated 保證金 ${need:.2f} 失敗: {e}")
            tg.alert_error("補保證金失敗", detail, f"需補 ${need:.2f}: {e}")
            return False

    def prepare_entry(self, coin: str, leverage: int, is_cross: bool, what: str = "進場",
                      held: Optional[dict] = None, my_address: str = "", api_url: str = "") -> bool:
        """進場前設定槓桿的唯一閘門。cross：設定失敗只影響保證金，放行；
        isolated：槓桿決定清算價，設定失敗就不准進場（回 False，呼叫端必須跳過）。
        held：我方已持有該標的的部位 dict（monitor 格式，含 leverage/leverage_type/notional/
        margin_used），調降 isolated 槓桿時先補保證金；無部位傳 None。"""
        if not is_cross and _needs_isolated_decrease(held, leverage):
            if self._lev_set.get(coin) == (leverage, is_cross):
                return True                                   # 已設過同值 → 不必補、不必再設
            if time.time() < self._lev_fail_until.get(coin, 0):
                logger.debug(f"{coin} 槓桿/補保證金近期失敗，退避中不重試")
                return False
            if not self.ensure_isolated_margin(coin, leverage, held, my_address, api_url):
                self._lev_fail_until[coin] = time.time() + _LEV_FAIL_TTL
                logger.error(f"[SKIP] {coin} 補 isolated 保證金失敗，跳過{what}")
                return False
        ok = self.set_leverage(coin, leverage, is_cross)
        if ok or is_cross:
            return True
        logger.error(f"[SKIP] {coin} isolated 槓桿 {leverage}x 設定失敗，跳過{what}")
        return False
```

- [ ] **Step 6: `src/trader.py` `open_position` 加 `held` 並傳給閘門**

簽章改成：

```python
    def open_position(self, coin: str, is_buy: bool, size: float,
                      leverage: int, is_cross: bool,
                      entry_px: float = 0, scale: float = 0,
                      trader_account: float = 0,
                      my_address: str = "", api_url: str = "",
                      held: Optional[dict] = None) -> Optional[dict]:
```

函式內

```python
        if not self.prepare_entry(coin, leverage, is_cross, "開倉"):
            return None
```

改成

```python
        if not self.prepare_entry(coin, leverage, is_cross, "開倉",
                                  held=held, my_address=my_address, api_url=api_url):
            return None
```

- [ ] **Step 7: `src/trader.py` `adjust_position` 加 `held`，加倉分支傳下去、反向分支傳 None**

簽章末尾 `api_url: str = "") -> None:` 改成：

```python
                        my_address: str = "",
                        api_url: str = "",
                        held: Optional[dict] = None) -> None:
```

反向分支的 `self.open_position(...)` 保持不傳 `held`（平掉後再開，無部位不必補；既有 `leverage` 仍受 held 上限限制，行為不變）。

加倉分支：

```python
            self.open_position(coin, is_buy, diff, leverage, is_cross,
                               entry_px=entry_px, scale=scale,
                               trader_account=trader_account,
                               my_address=my_address, api_url=api_url)
```

改成

```python
            self.open_position(coin, is_buy, diff, leverage, is_cross,
                               entry_px=entry_px, scale=scale,
                               trader_account=trader_account,
                               my_address=my_address, api_url=api_url,
                               held=held)
```

- [ ] **Step 8: 跑測試確認通過**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -3 && python3 -m pytest tests/ -q 2>&1 | tail -2
```
Expected: 新檔 `22 passed`；全量 `183 passed`（既有 `test_review_fixes_r3` 的退避測試不受影響：那些沒傳 `held`）。

- [ ] **Step 9: Commit**

```bash
git add src/trader.py tests/test_isolated_margin_topup.py
git commit -m "feat(trader): top up isolated margin before decreasing leverage in prepare_entry

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 3: 掛單對帳與安全網把 `held` 傳進閘門 `@inline`

**Files:**
- Modify: `src/orders.py`（`_build_desired` spec、`_set_entry_leverage`、`_reconcile_orders` 3 個呼叫點）
- Modify: `src/sync.py:192-197`
- Test: `tests/test_isolated_margin_topup.py`（追加）

- [ ] **Step 1: 追加失敗測試**

檔尾追加：

```python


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
```

> 簽章已核對：`sync_positions(api_url, trader, target_state, my_state, my_address="", protected=None, scale=None)`；`_build_desired(trader, target_orders, scale, protected=None, my_positions=None, target_positions=None)`。

- [ ] **Step 2: 跑測試確認失敗**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -5
```
Expected: Task 3 的 6 個測試 FAIL（`held_pos` KeyError、`_set_entry_leverage() got an unexpected keyword argument 'my_address'`、`seen["held"]` KeyError）。

- [ ] **Step 3: `src/orders.py` `_build_desired` spec 加 `held_pos`**

在 `"held_leverage": held_isolated_leverage(my_positions.get(coin)),` 之後加：

```python
            "held_pos": my_positions.get(coin),   # 調降 isolated 槓桿前補保證金用（notional/margin_used 同源）
```

並把該函式 docstring 的「每張 spec 帶 target_leverage（…）供 isolated 標的設槓桿用。」改成：

```
    每張 spec 帶 target_leverage（目標在該標的的部位槓桿，無部位=0）、held_leverage 與 held_pos
    （我方已持有部位的 dict，無則 None），供 isolated 標的設槓桿／調降前補保證金用。
```

- [ ] **Step 4: `src/orders.py` `_set_entry_leverage` 加位址參數並傳 `held`**

整個函式換成：

```python
def _set_entry_leverage(trader: Trader, desired: dict, my_address: str = "", api_url: str = "") -> bool:
    """進場單（非 reduce-only）下單前設定名目槓桿。回 False 表示 isolated 槓桿設定失敗、
    這張單不得掛出（呼叫端必須跳過）。cross 用 max；isolated 跟目標／持有上限／預設，
    調降時先補保證金（見 Trader.prepare_entry）。位址供補保證金的送達驗證使用。"""
    if desired["reduce_only"]:
        return True
    coin = desired["coin"]
    return trader.prepare_entry(
        coin,
        trader.entry_leverage(coin, desired.get("target_leverage", 0), desired.get("held_leverage", 0)),
        trader.entry_is_cross(coin),
        "掛單",
        held=desired.get("held_pos"),
        my_address=my_address,
        api_url=api_url,
    )
```

- [ ] **Step 5: `src/orders.py` `_reconcile_orders` 的 3 個呼叫點都帶位址**

三處 `_set_entry_leverage(trader, spec)` / `_set_entry_leverage(trader, d)` 分別改成：

```python
        if not _set_entry_leverage(trader, spec, my_address=my_address, api_url=api_url):
```
```python
        if not _set_entry_leverage(trader, d, my_address=my_address, api_url=api_url):
```
```python
                if not _set_entry_leverage(trader, d, my_address=my_address, api_url=api_url):
```

檢查：

```bash
grep -n "_set_entry_leverage(" src/orders.py
```
Expected: 4 行（1 個 def ＋ 3 個呼叫），3 個呼叫都含 `my_address=my_address, api_url=api_url`。

- [ ] **Step 6: `src/sync.py` 安全網加倉傳 `held`**

```python
                trader.adjust_position(
                    coin, my_size, target_size, my_side, target_side, leverage, is_cross,
                    entry_px=mid_px, scale=scale, trader_account=trader_account_value,
                    unrealized_pnl=my_pos.get("unrealized_pnl", 0),
                    my_address=my_address, api_url=api_url,
                )
```

改成

```python
                trader.adjust_position(
                    coin, my_size, target_size, my_side, target_side, leverage, is_cross,
                    entry_px=mid_px, scale=scale, trader_account=trader_account_value,
                    unrealized_pnl=my_pos.get("unrealized_pnl", 0),
                    my_address=my_address, api_url=api_url,
                    held=my_pos,
                )
```

新開倉那條 `trader.open_position(...)`（`coin not in my_positions` 分支）不動：無部位不必補。

- [ ] **Step 7: 跑測試確認通過**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -3 && python3 -m pytest tests/ -q 2>&1 | tail -2
```
Expected: 新檔 `28 passed`；全量 `189 passed`。

- [ ] **Step 8: Commit**

```bash
git add src/orders.py src/sync.py tests/test_isolated_margin_topup.py
git commit -m "feat(orders,sync): pass held position and address into entry gate for margin top-up

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 4: README 一句話 `@sdd`

**Files:**
- Modify: `README.md:28`

- [ ] **Step 1**

在第 28 行「…因為 isolated 的槓桿直接決定清算價。」句尾追加：

```
我方已持有 isolated 部位而要調到更低槓桿時（例如部位在目標只有掛單時以預設 4x 開出、目標成交後露出 1x），程式會先對該部位補足保證金（`updateIsolatedMargin`，unified 帳戶下自動從 spot 拉錢）再調降；補保證金失敗會發「補保證金失敗」告警並暫停該標的進場 120 秒。
```

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: describe automatic isolated margin top-up before leverage decrease

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

## Task 5: 審查修正（reviewer round 1）`@inline`

**背景**：reviewer 實跑變異測試後提出兩個 Warning（無 Critical）：

- **W-1 `src/trader.py` `ensure_isolated_margin`**：送達驗證的門檻 `floor = margin_used + need*0.9` 建立在會隨標記價變動的數字上。主線程已用交易所快照核實：isolated 部位 `marginUsed == rawUsd + positionValue`（七檔全部吻合到 4 位小數），即 `marginUsed` 含未實現損益。斷線重試時若價格往不利方向移動超過 `0.1×need`，錢已送達但驗證回 False → `resilience.run` 重送 → 重複補錢（違反工程原則 #2）。價格不變量是 `margin_used − unrealized_pnl`（= 部位的本金抵押，只隨搬錢／成交／資金費變動，多空皆成立）。
- **W-2 測試缺口**：拿掉 `_verify=verify` 或把 0.9 改成讓驗證恆 False 的值，189 個測試仍全綠。要補「暫時性錯誤 → 驗證已送達 → 不重送」與「未送達 → 重送」兩個測試。

**Files:**
- Modify: `src/trader.py`（`_margin_topped_up`、新 helper `_isolated_collateral`、`ensure_isolated_margin` 的 floor）
- Test: `tests/test_isolated_margin_topup.py`（追加）

- [ ] **Step 1: 追加失敗測試**

檔尾追加：

```python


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
```

- [ ] **Step 2: 跑測試確認失敗**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -5
```
Expected: 4 個新測試中至少 3 個 FAIL（`_isolated_collateral` 不存在；`test_margin_topped_up_ignores_adverse_mark_move` 因舊門檻誤判）；既有 28 個仍 PASS。

- [ ] **Step 3: `src/trader.py` 加 helper，改 `_margin_topped_up` 與 floor**

在 `_margin_topped_up` 之前加：

```python
def _isolated_collateral(pos: Optional[dict]) -> float:
    """isolated 部位的本金抵押 = margin_used − unrealized_pnl。
    交易所的 marginUsed（= rawUsd + positionValue）含未實現損益、隨標記價變動；
    扣掉 upnl 後只隨搬錢／成交／資金費變動，可當送達驗證的價格不變量。"""
    if not pos:
        return 0.0
    try:
        return float(pos.get("margin_used", 0) or 0) - float(pos.get("unrealized_pnl", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
```

`_margin_topped_up` 的

```python
        return float(pos.get("margin_used", 0) or 0) >= floor
```

改成

```python
        return _isolated_collateral(pos) >= floor
```

docstring 的「該部位 margin_used 仍 < floor」改成「該部位抵押（margin_used − unrealized_pnl）仍 < floor」。

`ensure_isolated_margin` 的

```python
        floor = float(held.get("margin_used", 0) or 0) + need * 0.9
```

改成

```python
        floor = _isolated_collateral(held) + need * 0.9   # 價格不變量基準（見 _isolated_collateral）
```

- [ ] **Step 4: 跑測試確認通過**

```bash
python3 -m pytest tests/test_isolated_margin_topup.py -q 2>&1 | tail -3 && python3 -m pytest tests/ -q 2>&1 | tail -2
```
Expected: 新檔 `32 passed`；全量 `193 passed`。

- [ ] **Step 5: 變異自檢（builder 跑完要還原）**

把 `ensure_isolated_margin` 裡 `_verify=verify` 暫時刪掉 → `test_topup_transient_error_verified_landed_is_not_resent` 必須 FAIL；還原後重跑全綠，`git status --short` 只剩本 task 的兩個檔。

- [ ] **Step 6: Commit**

```bash
git add src/trader.py tests/test_isolated_margin_topup.py
git commit -m "fix: review round-1 — verify margin top-up on price-invariant collateral; cover verify-then-skip-resend path

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

## 整體驗收（主線程親跑，不採信 builder 回報）

```bash
cd /Users/jim/projects/hl-copytrader
python3 -m pytest tests/ -q 2>&1 | tail -2                       # 期望 193 passed
python3 -m pyflakes src/ main.py 2>&1 | head                     # 期望無輸出（若無 pyflakes：python3 -m py_compile src/*.py）
grep -n "_set_entry_leverage(" src/orders.py                     # 4 行，3 個呼叫帶位址
grep -n "held=" src/sync.py src/trader.py src/orders.py          # sync 1 處、trader 加倉 1 處＋open_position 1 處、orders 1 處
grep -n "margin_used" src/monitor.py                             # 1 處
git log --oneline main..HEAD                                     # 6 個 commit（plan + 4 task + round-1 修正）
```

接著派 `reviewer`（opus）：輸入 `git diff main...HEAD`、本 plan、測試輸出。重點：
1. 補保證金的失敗路徑是否 fail loud（告警＋退避＋不進場），沒有吞掉。
2. 重試語意：`update_isolated_margin` 不得被盲目重送；verify 偏向「假設已送達」。
3. `notional`/`margin_used` 必須同一次讀取（同源同基準）；`_lev_set` 快取命中時不補錢。
4. 既有行為不變：cross 路徑、無部位新開、同值或調高、反轉後再開。

## 部署與上線後觀察（使用者操作，本 plan 不執行）

- 合併到 main、push、`ssh -n … 'cd ~/projects/hl-copytrader && sudo -n bash deploy/update.sh'`（memory 既有流程）。
- 目前 DELL/SNDK/SMSN 已在目標槓桿，部署後首輪**不會**觸發補保證金；觸發條件要等下一次「目標只掛單 → 我方先成交 → 目標成交且槓桿更低」。
- 觸發時預期日誌：`補 xyz:XXX isolated 保證金 $N（調降至 Kx）: {'status': 'ok'…}` 緊接 `設定 xyz:XXX 槓桿 Kx isolated: {'status': 'ok'…}`，且該輪掛單驗證不再出現「缺少」。
- 若出現 TG「補保證金失敗」：看 extra 的原始錯誤；最可能是 spot 可用餘額不足，屬資金問題不是程式問題。

## 部署後主線程待辦（E）

更新記憶檔 `~/.claude/projects/-Users-jim-projects-hl-copytrader/memory/isolated-leverage-decrease-gate.md`：
把「程式層未修，使用者指示不改碼」改為「2026-10-xx 已由程式自動處理（`Trader.ensure_isolated_margin`，plan `docs/plans/2026-10-14-isolated-margin-topup.md`）」；scratchpad 腳本指標改為「公式與 SDK 呼叫見 `src/instrument.py:isolated_margin_topup` 與 `src/trader.py:ensure_isolated_margin`」；保留事故敘述與實證數字。MEMORY.md 索引那行同步改。

## 不在範圍內（刻意）

- `ISOLATED_ORDER_LEVERAGE` 預設不改（C 不做）。
- 補保證金失敗後不退回用持有槓桿下單（B 維持封鎖）。
- 不把一次性腳本收進 repo（D 不做）。
- 不處理「調高槓桿釋放多餘保證金」：既有規則 held 是上限、永不調高。
- 不加新 config：緩衝常數放 `instrument.py`。
- 補保證金成功不另發 TG（只進日誌）；若使用者日後想看到，另開小 plan。

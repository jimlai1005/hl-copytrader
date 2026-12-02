# hl-copytrader

Hyperliquid 跟單機器人 —— 以「**掛單鏡像（open-orders mirror）+ 部位安全網**」的方式，按比例複製目標交易員在 Hyperliquid（含 xyz 美股永續）的操作。

支援動態頻率（美股活躍時段每分鐘、其餘可設每小時/每 5 分鐘）、波動度去槓桿、抗單保護、Telegram 通知、systemd 部署。

---

## ⚠️ 風險聲明（請務必先讀）

> **這是會用真錢下單的程式，永續合約槓桿交易，可能在短時間內造成重大甚至全部本金虧損。**

- 本專案僅供學習與個人使用，**不構成任何投資建議**，作者不對任何虧損負責。
- 跟單的本質是放大他人的操作 —— **目標交易員賠錢時，你也會等比例賠錢**。對方若爆倉/抗單，你也會被一起拖下水。
- **請先用 `--dry-run` 乾跑充分測試**，確認下單大小、方向、保證金都符合預期，再開 `LIVE_TRADING=true`。
- 已知限制與殘餘風險請見 [docs/superpowers/plans/](docs/superpowers/plans/) 與程式內註解（例如：API 瞬間缺資料、xyz 交易時段、首次接手的市價成交、目標瀕臨清算時的有效槓桿暴衝等）。
- 建議只投入「賠光也不影響生活」的金額，並設定 `MAX_DRAWDOWN_PCT` 與（選用）`MAX_TARGET_LEVERAGE` 保護。
- **回撤熔斷會自動清倉**：機器人以「自本週損益高點以來的交易損失 ÷ max(高點當時淨值, 剔除出入金後的淨值)」計算回撤。高點之後的**提領**不會改變這個比例（提領再多也不會觸發）；高點之後的**入金**會讓分母變大、回撤被稀釋（確認期間入金可能使確認歸零）。限制：高點之後若提領超過約 (1 − `MAX_DRAWDOWN_PCT`) 的高點淨值，熔斷在該高點滑出一週窗口前實質上不會再觸發（可損失的金額上限就是剩餘本金）。連續 3 次（每分鐘一次，`DRAWDOWN_CONFIRM_READS`）超過 `MAX_DRAWDOWN_PCT` 時，機器人撤掉全部掛單、市價平掉帳戶內**全部**永續部位（含不是跟單來的手動倉位），確認帳戶清空後才退出。清空的判定涵蓋 Hyperliquid 全部 perp dex。確認期間暫停同步（不開新倉、不掛新單），但**已掛在簿上的單不會被撤，仍可能成交**。觸發後鎖存，清倉途中就算淨值反彈也不會恢復跟單，清倉持續失敗時程式不會退出而是持續告警；但若程序在清倉途中被外力重啟（部署、主機重開、OOM），新程序需重新確認 3 次。平不掉的部位每分鐘重試並發 Telegram——若是機器人不支援的 dex 或休市，請到交易所手動平倉，平完後機器人會自動確認並退出。現貨資產不會被賣出。清倉後一週內重啟會立刻再次熔斷。`--once` 與乾跑模式不會清倉。若連續 10 次讀不到有效淨值，會發一則「熔斷讀不到淨值」告警（熔斷此時形同失效）。

---

## 策略簡介

每次同步（頻率見下）會做兩件事：

1. **掛單對帳（diff）**：抓目標交易員當前掛單，依比例縮放成自己的掛單，只動「不一樣」的（相同的保留不動）。能改價/量就用 `modify` 就地改，否則先取消再重掛。
2. **部位安全網**：比對自己與目標的實際部位，跟上目標用市價造成的部分平/建倉（全平→全平、部分平→等比例減、部分建→跟著建）。

**跟單大小** = `(你的本金 × 資金使用率 × 倉位權重) / 目標帳戶淨值`，自動反映目標的有效槓桿（而非照抄名目槓桿）。名目槓桿：cross 標的設標的最大值（只為節省保證金、不影響倉位大小）；isolated 標的（xyz／onlyIsolated）跟目標的槓桿、無目標部位時用 `ISOLATED_ORDER_LEVERAGE`（預設 4x），因為 isolated 的槓桿直接決定清算價。我方已持有 isolated 部位而要調到更低槓桿時（例如部位在目標只有掛單時以預設 4x 開出、目標成交後露出 1x），程式會先對該部位補足保證金（`updateIsolatedMargin`，unified 帳戶下自動從 spot 拉錢）再調降；補保證金失敗會發「補保證金失敗」告警並暫停該標的進場 120 秒。

被交易所清算的標的進入 `LIQUIDATION_COOLDOWN_HOURS`（預設 2 小時）冷卻，期間只准減倉。

---

## 安裝與設定

需求：Python 3.12+（正式伺服器為 Ubuntu 24.04 內建的 3.12，CI 也只測 3.12；macOS 內建的 3.9 不再支援，請用 `uv venv --python 3.12` 或 `brew install python@3.12` 建 venv）

```bash
git clone git@github.com:jimlai1005/hl-copytrader.git
cd hl-copytrader
pip install -r requirements.txt

cp .env.example .env
# 編輯 .env，至少填好下面「必填」欄位
```

### 必填 / 關鍵設定（.env）

| 變數 | 說明 |
|------|------|
| `TARGET_TRADER_ADDRESS` | 要跟單的目標交易員主帳戶地址 |
| `WALLET_PRIVATE_KEY` | 簽名下單用的私鑰（建議用 Hyperliquid API/agent 錢包的私鑰） |
| `WALLET_ADDRESS` | **你的主帳戶地址（實際持有 USDC 的那個）—— 不是 agent 地址！** |
| `ALLOCATED_CAPITAL` | 跟單資金 (USDC)。設 `<= 0` 則自動用帳戶當前權益 |
| `LIVE_TRADING` | `false`（預設，只監控不下單）/ `true`（真實下單） |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram 通知（選填） |
| `WALLET_LABEL` | Telegram 訊息第一行的錢包識別（選填）。多台機器各跑一顆錢包、共用同一個 bot 時用來分辨來源；留空則用 `WALLET_ADDRESS` 縮寫。慣例 `<機器名>｜Multi-Asset Copy｜<錢包末四碼>` |

其餘可調參數（資金使用率、波動權重、抗單保護、同步頻率、size 容忍度、目標槓桿上限、通知開關等）都在 `.env.example` 內有完整中文說明。

> 🔒 `.env` 已被 `.gitignore`，**永遠不會被提交**。請勿把私鑰/Token 放進任何會進版控的檔案。

---

## 執行

```bash
python main.py --status            # 只看目標當前部位與掛單，不下單
python main.py --once --dry-run    # 乾跑一次完整同步（強烈建議先跑這個）
python main.py --dry-run           # 持續乾跑（不下單）
python main.py                     # 正式運行（依 .env 的 LIVE_TRADING 決定是否真下單）
python main.py --orders-only       # 只鏡像掛單、不跑部位安全網（溫和接手用）
```

**同步頻率**：美股活躍時段（盤前 04:00–16:00 ET）每分鐘；其餘依 `OFFHOURS_SYNC_MODE`（`hourly` 每小時 :55 / `5min` 每 5 分鐘）。

---

## 測試

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

測試全離線（mock 掉網路與交易所），涵蓋下單核心的 characterization、DEX 查詢失敗保護、reduce-only/modify/safety-net 等邊界。CI 會在每次 push 自動跑。

---

## 架構

| 模組 | 職責 |
|------|------|
| `main.py` | 進入點、排程迴圈、每輪同步編排、回撤保護 |
| `src/config.py` | 從 `.env` 載入所有設定 |
| `src/monitor.py` | 查詢目標/自己的帳戶狀態、掛單、權益、近期高點（Hyperliquid REST） |
| `src/orders.py` | 掛單對帳（diff / modify / cancel+place）+ 呼叫部位安全網 |
| `src/sync.py` | 部位安全網（市價跟上目標部位）+ 跟單比例計算 |
| `src/trader.py` | `Trader` 類別：實際下單/改單/取消/開平倉（包裝 Hyperliquid SDK） |
| `src/instrument.py` | 無狀態工具：幣名/DEX、現貨判斷、size 進位、meta 查詢、錯誤路由 |
| `src/weight.py` | 倉位權重（對目標單日盈虧算 Z-Score 去槓桿）+ 帳戶波動統計 |
| `src/protection.py` | 抗單保護（對目標持倉時間算 Z-Score） |
| `src/market.py` | 美股交易時段判斷 |
| `src/telegram.py` | Telegram 通知（系統/警告/同步/平倉一律發；掛單/開倉/波動可開關） |

---

## 部署（systemd）

`deploy/` 下有腳本（`setup.sh` 互動式安裝、`update.sh` 更新重啟、`hl-copytrader.service`）。在 VPS 上：

```bash
sudo bash deploy/setup.sh      # 首次安裝（含 .env 設定精靈、venv、systemd）
sudo bash deploy/update.sh     # 拉新版 + 重啟
journalctl -u hl-copytrader -f # 看即時 log
```

---

## 免責

本軟體以「現狀」提供，不附任何明示或暗示的擔保。使用本軟體進行交易的一切風險與後果由使用者自行承擔。

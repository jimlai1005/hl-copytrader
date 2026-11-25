"""
Telegram 通知模組
所有傳送失敗只 log，不拋出例外，避免因通知失敗影響交易主流程。
"""
import html as _html
import logging
import os
import time as _time
import requests
from datetime import datetime

from .config import (
    NOTIFY_ORDERS, NOTIFY_OPENS, NOTIFY_VOLATILITY, NOTIFY_CLOSES,
    WALLET_ADDRESS, WALLET_LABEL,
)

logger = logging.getLogger(__name__)

_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
_API = "https://api.telegram.org/bot{token}/sendMessage"

# 相同警告訊息在此秒數內不重複發送（避免如「市場未開盤」每分鐘洗版）
_DEDUP_TTL = 300
_recent_sent = {}

# 送失敗後同 dedup_key 此秒數內不重送（Telegram 限流時不放大請求）
_FAIL_SUPPRESS = 60
_recent_failed = {}


_RETRY_SLEEP = 2   # 重試間隔秒


def _wallet_tag() -> str:
    """訊息前綴用的錢包識別：WALLET_LABEL 優先，否則 WALLET_ADDRESS 縮寫
    （0x1A1d…0111）；兩者皆空回空字串（不加前綴）。"""
    if WALLET_LABEL:
        return WALLET_LABEL
    if WALLET_ADDRESS and len(WALLET_ADDRESS) > 10:
        return f"{WALLET_ADDRESS[:6]}…{WALLET_ADDRESS[-4:]}"
    return WALLET_ADDRESS


_WALLET_TAG = _wallet_tag()


def _send(text: str, dedup_key: str = None, retries: int = 0) -> bool:
    """送出訊息。成功回 True，否則 False（未設定/被去重/失敗）。
    retries：失敗後再試幾次（預設 0＝不重試）。只給一次性的關鍵告警用
    （回撤停機、機器人停止、被清算）；一般通知失敗就算了，避免拖慢主流程。
    去重只在第一次嘗試前判斷一次。"""
    if not _BOT_TOKEN or not _CHAT_ID:
        logger.debug("Telegram 未設定，跳過通知")
        return False
    if dedup_key is not None:
        now = _time.time()
        # 順手清掉過期項，避免無限長
        for k in [k for k, t in _recent_sent.items() if now - t > _DEDUP_TTL]:
            _recent_sent.pop(k, None)
        if now - _recent_sent.get(dedup_key, 0) < _DEDUP_TTL:
            return False
        if now - _recent_failed.get(dedup_key, 0) < _FAIL_SUPPRESS:
            return False
    if _WALLET_TAG:
        text = f"[{_html.escape(_WALLET_TAG)}]\n{text}"
    url = _API.format(token=_BOT_TOKEN)
    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                url,
                json={"chat_id": _CHAT_ID, "text": text, "parse_mode": "HTML"},
                timeout=8,
            )
            if resp.ok:
                if dedup_key is not None:
                    _recent_sent[dedup_key] = _time.time()   # 成功才佔用去重視窗；失敗下次可立即補送
                    _recent_failed.pop(dedup_key, None)
                return True
            logger.warning(f"Telegram 傳送失敗: {resp.status_code} {resp.text[:200]}")
        except Exception as e:
            logger.warning(f"Telegram 例外: {e}")
        if attempt < retries:
            _time.sleep(_RETRY_SLEEP)
    if dedup_key is not None:
        _recent_failed[dedup_key] = _time.time()
    return False


def _now() -> str:
    return datetime.now().strftime("%m/%d %H:%M")


def _c(coin: str) -> str:
    """幣名安全顯示：HTML escape 後包在 <code> tag。"""
    return f"<code>{_html.escape(coin)}</code>"


def _e(text: str) -> str:
    """對 API 回傳的動態字串做 HTML escape，避免破壞 parse_mode=HTML。"""
    return _html.escape(str(text))


# ── 開倉通知（NOTIFY_OPENS）────────────────────────────────
def notify_open(coin: str, side: str, size: float, entry_px: float,
                leverage: int, lev_type: str, notional: float,
                scale: float, trader_account: float) -> None:
    if not NOTIFY_OPENS:
        return
    side_emoji = "🟢" if side == "long" else "🔴"
    side_zh = "多單 Long" if side == "long" else "空單 Short"
    _send(
        f"【通知】{_c(coin)} 跟單開倉 {side_emoji}\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>方向：</b>{side_zh}\n"
        f"<b>數量：</b>{size:.4f} {_c(coin)}\n"
        f"<b>槓桿：</b>{leverage}x {lev_type.capitalize()}\n"
        f"<b>進場價：</b>${entry_px:,.4f}\n"
        f"<b>名目值：</b>${notional:,.2f}\n"
        f"━━━━━━━━━━\n"
        f"<b>跟單比例：</b>{scale:.2%}\n"
        f"<b>交易員帳戶：</b>${trader_account:,.0f}"
    )


# ── 掛單/改單通知（NOTIFY_ORDERS）─────────────────────────
def notify_order_placed(coin: str, is_buy: bool, size: float, px: float,
                        order_type_name: str, reduce_only: bool,
                        notional: float) -> None:
    if not NOTIFY_ORDERS:
        return
    side_emoji = "🟢" if is_buy else "🔴"
    side_zh = "買進 Buy" if is_buy else "賣出 Sell"
    ro = "（減倉 reduce-only）" if reduce_only else ""
    _send(
        f"【掛單】{_c(coin)} 跟單掛單 {side_emoji}\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>方向：</b>{side_zh} {ro}\n"
        f"<b>類型：</b>{_e(order_type_name)}\n"
        f"<b>數量：</b>{size:.4f} {_c(coin)}\n"
        f"<b>掛單價：</b>${px:,.4f}\n"
        f"<b>名目值：</b>${notional:,.2f}"
    )


def notify_order_modified(coin: str, is_buy: bool, size: float, px: float,
                          order_type_name: str, reduce_only: bool) -> None:
    if not NOTIFY_ORDERS:
        return
    side_emoji = "🟢" if is_buy else "🔴"
    side_zh = "買進 Buy" if is_buy else "賣出 Sell"
    ro = "（減倉 reduce-only）" if reduce_only else ""
    _send(
        f"【改單】{_c(coin)} 修改掛單 ✏️\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>方向：</b>{side_zh} {side_emoji} {ro}\n"
        f"<b>類型：</b>{_e(order_type_name)}\n"
        f"<b>新數量：</b>{size:.4f} {_c(coin)}\n"
        f"<b>新掛單價：</b>${px:,.4f}"
    )


# ── 我的帳戶波動權重（NOTIFY_VOLATILITY，每小時最多一則）──────
_vol_last_sent = {"ts": 0.0}


def notify_account_volatility(stats: dict, get_remaining=None) -> None:
    if not NOTIFY_VOLATILITY or not stats:
        return
    now = _time.time()
    if now - _vol_last_sent["ts"] < 3600:   # 每小時最多發一則
        return
    z = stats["z"]
    days = stats.get("days", 0)
    妖 = "🟢 正常" if z <= 1.5 else ("🟠 偏高" if z <= 2.0 else "🔴 妖")
    msg = (
        f"【我的帳戶波動】{妖}\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>今日 |PnL|：</b>${stats['today']:,.0f}\n"
        f"<b>{days}日均值 μ：</b>${stats['mu']:,.0f}\n"
        f"<b>標準差 σ：</b>${stats['sigma']:,.0f}\n"
        f"<b>Z-Score：</b>{z:.2f}\n"
        f"<b>對應權重：</b>{stats['weight']:.2f}"
    )
    # 可用 API request 額度：只在真的要發(通過每小時節流)時才查，不每輪查
    if get_remaining is not None:
        try:
            remaining = get_remaining()
        except Exception:
            remaining = None
        if remaining is not None:
            msg += f"\n<b>可用Request：</b>{remaining:,}"
    ok = _send(msg)
    if ok:   # 只有成功送出才前進節流時間戳；失敗則下一輪重試，不鎖死一小時
        _vol_last_sent["ts"] = now


def notify_orders_synced(scale: float, eff_lev: float, matched: int,
                         placed: int, cancelled: int, modified: int,
                         pos_actions: int, trader_equity: float,
                         sync_failed: bool = False) -> None:
    head = "【同步】掛單已更新 🔄" if not sync_failed else "【同步】掛單更新（含異常）⚠️"
    _send(
        f"{head}\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>掛單：</b>保留 {matched}、改單 {modified}、新增 {placed}、取消 {cancelled} 筆\n"
        f"<b>部位安全網調整：</b>{pos_actions} 筆\n"
        f"━━━━━━━━━━\n"
        f"<b>有效槓桿：</b>{eff_lev:.2f}x\n"
        f"<b>跟單比例：</b>{scale:.2%}\n"
        f"<b>交易員淨值：</b>${trader_equity:,.0f}"
    )


# ── 平倉通知（含實際 P&L）────────────────────────────────
def notify_close(coin: str, side: str, size: float, pnl: float,
                 reason: str = "跟單平倉") -> None:
    if not NOTIFY_CLOSES:
        return
    pnl_emoji = "💰" if pnl >= 0 else "🔻"
    pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"
    pnl_label = "已實現盈虧（含手續費）" if pnl != 0 else "已實現盈虧"
    _send(
        f"【通知】{_c(coin)} {reason} {pnl_emoji}\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>方向：</b>{'多單' if side == 'long' else '空單'}\n"
        f"<b>數量：</b>{size:.4f} {_c(coin)}\n"
        f"<b>{pnl_label}：</b><b>{pnl_str}</b>"
    )


# ── 錯誤警告 ──────────────────────────────────────────────
def alert_error(error_type: str, detail: str, extra: str = "") -> None:
    _send(
        f"【警告】Hyperliquid 跟單失敗！ 🚨\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>錯誤：</b>{_e(error_type)}\n"
        f"<b>詳情：</b>{_e(detail)}"
        + (f"\n{_e(extra)}" if extra else ""),
        dedup_key=f"error:{error_type}:{detail}",
    )


def alert_insufficient_balance(balance: float, required: float, coin: str) -> None:
    _send(
        f"【警告】帳戶餘額不足！ 🚨\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>標的：</b>{_c(coin)}\n"
        f"<b>可用餘額：</b>${balance:,.2f} USDC\n"
        f"<b>所需保證金：</b>${required:,.2f} USDC\n"
        f"請立即充值或縮減跟單比例",
        dedup_key=f"insufficient:{coin}",
    )


def alert_api_error(status_code: int, message: str) -> None:
    _send(
        f"【警告】Hyperliquid 跟單失敗！ 🚨\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>錯誤代碼：</b>{status_code}\n"
        f"<b>訊息：</b>{_e(message)}\n"
        f"請檢查 API Key 或網路連線",
        dedup_key=f"apierr:{message}",
    )


def alert_rate_limited() -> None:
    """Hyperliquid 請求額度用盡（限流）。固定 dedup key → 最多每 5 分鐘一則，不洗版。"""
    _send(
        f"【警告】Hyperliquid 請求額度已用盡（限流）⏳\n"
        f"<b>時間：</b>{_now()}\n"
        f"訂單暫時無法送出。額度依成交量與時間回補，通常稍後自動恢復。",
        dedup_key="rate_limited",
    )


def alert_drawdown(current_value: float, peak: float, drawdown_pct: float) -> None:
    _send(
        f"【警告】帳戶回撤超過上限，已停止跟單，開始自動清倉！ 🛑\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>近期高點（剔除出入金）：</b>${peak:,.2f}\n"
        f"<b>當前帳戶（剔除出入金）：</b>${current_value:,.2f}\n"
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
        f"<b>近期高點（剔除出入金）：</b>${peak:,.2f}\n"
        f"<b>當前帳戶（剔除出入金）：</b>${current_value:,.2f}\n"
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
        f"60 秒後自動重試，清空前不會退出。\n"
        f"若某部位反覆平不掉（例如休市，或在機器人不支援的 dex），請到交易所手動平倉；"
        f"平完後機器人會自動確認並退出",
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


def alert_order_sync_failed(missing: list, extra: list) -> None:
    """掛單同步重試後仍與目標不一致，需人為介入。"""
    lines = ""
    for d in missing:
        px = d.get("limit_px") or d.get("trigger_px") or 0
        side = "買" if d.get("is_buy") else "賣"
        lines += f"  ❌ 缺少：{_c(d['coin'])} {side} {d.get('size', 0):.4f} @ ${px:,.4f}\n"
    for m in extra:
        px = m.get("limit_px") or m.get("trigger_px") or 0
        side = "買" if m.get("is_buy") else "賣"
        lines += f"  ⚠️ 多餘：{_c(m['coin'])} {side} {m.get('size', 0):.4f} @ ${px:,.4f}\n"
    _send(
        f"【警告】掛單同步異常，需人為介入 🛠\n"
        f"<b>時間：</b>{_now()}\n"
        f"重試後仍與目標不一致：\n{lines}"
        f"━━━━━━━━━━\n"
        f"<b>請至 Hyperliquid 手動處理：</b>\n"
        f"• 「缺少」的單 → 手動補掛\n"
        f"• 「多餘」的單 → 手動取消\n"
        f"或重啟服務重試：<code>systemctl restart hl-copytrader</code>"
    )


def notify_holding_protection(coin: str, z: float) -> None:
    """抗單保護觸發：目標持倉時間異常，拒絕複製其補倉。"""
    _send(
        f"【抗單保護】拒絕補倉 🛡\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>標的：</b>{_c(coin)}\n"
        f"<b>持倉時間 Z-Score：</b>{z:.1f}（異常偏高，疑似抗單）\n"
        f"已拒絕複製此標的的新補倉單；其減倉/止盈止損仍會跟。"
    )


def alert_mid_price_failed(coin: str, consequence: str) -> None:
    """取得標的中間價失敗。consequence 為本輪實際後果（由呼叫端描述）。
    dedup key 帶 coin：API 整段故障時是多標的×每分鐘，需去重避免打爆 Telegram。"""
    _send(
        f"【錯誤】取得中間價失敗 ⚠️\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>標的：</b>{_c(coin)}\n"
        f"<b>後果：</b>{consequence}\n"
        f"<b>說明：</b>通常為暫時性網路問題，下一輪同步會自動重試；"
        f"若持續出現請檢查網路或 Hyperliquid API 狀態。",
        dedup_key=f"mid_px_failed:{coin}",
    )


def alert_position_too_small(coin: str, notional: float, min_notional: float) -> None:
    """換算後部位低於最小門檻而被跳過。"""
    _send(
        f"【提醒】部位過小已跳過 ℹ️\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>標的：</b>{_c(coin)}\n"
        f"<b>換算名目值：</b>${notional:,.2f}\n"
        f"<b>最小門檻：</b>${min_notional:,.2f}\n"
        f"<b>建議：</b>跟單資金分散到過多標的所致。可考慮提高跟單資金，"
        f"或此標的本就太小、可忽略。"
    )


def alert_bot_started(live: bool, capital: float, target: str) -> None:
    mode = "🔴 真實交易" if live else "🟡 乾跑模式"
    _send(
        f"【系統】跟單機器人已啟動 🤖\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>模式：</b>{mode}\n"
        f"<b>跟單資金：</b>${capital:,.0f} USDC\n"
        f"<b>目標交易員：</b><code>{target[:10]}...</code>"
    )


# ── 被清算告警（一律發送）──────────────────────────────────
def alert_liquidated(coin: str, pnl: float, until_str: str) -> bool:
    return _send(
        f"【警告】{_c(coin)} 部位被交易所清算 💥\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>已實現損益：</b>{pnl:+.2f} USDC\n"
        f"<b>冷卻至：</b>{until_str}（期間只准減倉，不重開不加倉）",
        dedup_key=f"liquidated:{coin}:{until_str}",
        retries=2,
    )


def alert_bot_stopped(reason: str) -> None:
    _send(
        f"【系統】跟單機器人已停止 ⏹\n"
        f"<b>時間：</b>{_now()}\n"
        f"<b>原因：</b>{_e(reason)}",
        retries=2,
    )

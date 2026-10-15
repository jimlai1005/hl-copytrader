"""
標的/下單相關的無狀態工具（從 trader.py 抽出，與 Trader 的執行狀態解耦）：
幣名與 DEX 判斷、現貨判斷、size 進位、meta 欄位查詢、order_type 組裝、下單錯誤路由。
"""
import logging
import math

from . import telegram as tg

logger = logging.getLogger(__name__)


def _is_spot_coin(coin: str) -> bool:
    """
    判斷是否為現貨標的（不支援跟單）。Hyperliquid 現貨有兩種表示法：
      - 交易對名稱含 '/'，如 PURR/USDC
      - 索引代號以 '@' 開頭，如 @85
    現貨不能設槓桿、size 規則不同，故一律跳過。
    """
    return coin.startswith("@") or "/" in coin


def _round_size(size: float, sz_decimals: int) -> float:
    factor = 10 ** sz_decimals
    return math.floor(size * factor) / factor


def _coin_dex(coin: str) -> str:
    """標的所屬 DEX：xyz:NVDA → 'xyz'；BTC → ''（預設 DEX）。"""
    return coin.split(":")[0] if ":" in coin else ""


def _order_type_and_px(spec: dict) -> tuple:
    """由 spec 算出下單價與 SDK order_type。回傳 (px, order_type)。"""
    if spec["is_trigger"]:
        px = spec["limit_px"] or spec["trigger_px"]
        order_type = {
            "trigger": {
                "triggerPx": spec["trigger_px"],
                "isMarket": spec["is_market"],
                "tpsl": spec["tpsl"] or "sl",
            }
        }
    else:
        px = spec["limit_px"]
        order_type = {"limit": {"tif": spec["tif"]}}
    return px, order_type


def _extract_order_error(result) -> str:
    """從下單/改單回應取出第一個錯誤訊息；無錯誤回空字串。
    Hyperliquid 兩種錯誤形態：
      - 頂層錯誤（限流、簽名等）：{'status':'err','response':'<錯誤字串>'} ← response 是 str
      - 單筆委託錯誤：{'status':'ok','response':{'data':{'statuses':[{'error':...}]}}}
    """
    if not isinstance(result, dict):
        return ""
    resp = result.get("response")
    if isinstance(resp, str):          # 頂層錯誤，response 直接是字串（勿對它 .get()）
        return resp
    if not isinstance(resp, dict):
        return ""
    for st in resp.get("data", {}).get("statuses", []):
        if isinstance(st, dict) and st.get("error"):
            return st["error"]
    return ""


def _route_order_error(coin: str, err: str, margin_required: float, context: str) -> None:
    """把下單/開倉回應的錯誤路由到對應的 Telegram 警告。"""
    el = err.lower()
    if "insufficient" in el or "margin" in el:
        tg.alert_insufficient_balance(0, margin_required, coin)
    elif "market" in el and "closed" in el:
        tg.alert_error("市場未開盤", f"{coin} 目前市場關閉（美股交易時段外）")
    elif "too many" in el or "cumulative requests" in el or "rate limit" in el:
        # 限流：訊息含會變動的數字，用固定 dedup key 避免每筆/每輪洗版
        tg.alert_rate_limited()
    else:
        tg.alert_api_error(0, f"{coin} {context}: {err}")


def _meta_field(info, coin: str, field: str, default):
    """從 meta universe 取標的的某欄位（用完整 coin 比對）。查不到回 default。"""
    try:
        dex = _coin_dex(coin)
        meta = info.meta(dex) if dex else info.meta()
        for asset in meta.get("universe", []):
            if asset["name"] == coin:
                return asset.get(field, default)
    except Exception as e:
        logger.debug(f"_meta_field({coin}, {field}) 失敗: {e}")
    return default


def get_sz_decimals(info, coin: str) -> int:
    return int(_meta_field(info, coin, "szDecimals", 4))


def get_max_leverage(info, coin: str) -> int:
    return int(_meta_field(info, coin, "maxLeverage", 0))


def get_only_isolated(info, coin: str) -> bool:
    return bool(_meta_field(info, coin, "onlyIsolated", False))


def held_isolated_leverage(pos) -> int:
    """我方已持有部位的槓桿，只在該部位本身是 isolated 時才回傳（cross 的倍率是帳戶設定，
    與 isolated 清算價無關，不能拿來當 held 上限）。無部位／cross → 0。"""
    if not pos or pos.get("leverage_type") != "isolated":
        return 0
    try:
        return int(pos.get("leverage", 0) or 0)
    except (TypeError, ValueError):
        return 0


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

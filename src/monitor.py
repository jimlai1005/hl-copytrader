"""
監控目標交易員的持倉狀態，透過 Hyperliquid REST API 輪詢。
支援預設 perp DEX 與 xyz DEX（美股永續）。
"""
import logging
import math
import requests
from typing import Any, NamedTuple, Optional

from .config import ENABLE_XYZ

logger = logging.getLogger(__name__)

# 需要額外監控的 DEX 清單（xyz = 美股永續合約）；ENABLE_XYZ=false 時清空，只做 crypto。
EXTRA_DEXS = ["xyz"] if ENABLE_XYZ else []


def _post(api_url: str, payload: dict) -> Any:
    resp = requests.post(f"{api_url}/info", json=payload, timeout=10)
    resp.raise_for_status()
    return resp.json()


def _canon_coin(raw_coin: str, dex: str) -> str:
    """
    正規化成標準幣名（meta/allMids/SDK 都用這個）。
    非預設 DEX（如 xyz）的標的本身已含前綴（如 'xyz:NVDA'）；
    若 API 偶爾回未含前綴的名稱，這裡補上，確保恰好一層前綴。
    """
    if dex and not raw_coin.startswith(f"{dex}:"):
        return f"{dex}:{raw_coin}"
    return raw_coin


def _parse_positions(data: dict, dex: str = "") -> dict:
    """從 clearinghouseState 回傳值解析倉位。dex 為非預設 DEX 名（如 'xyz'）。"""
    positions = {}
    for item in data.get("assetPositions", []):
        pos = item["position"]
        size = float(pos["szi"])
        if size == 0:
            continue

        coin = _canon_coin(pos["coin"], dex)
        lev_info = pos.get("leverage", {})
        positions[coin] = {
            "coin": coin,
            "dex": dex,
            "side": "long" if size > 0 else "short",
            "size": abs(size),
            "entry_px": float(pos.get("entryPx") or 0),
            "leverage": lev_info.get("value", 1),
            "leverage_type": lev_info.get("type", "cross"),
            "notional": float(pos.get("positionValue") or 0),
            "margin_used": float(pos.get("marginUsed") or 0),
            "unrealized_pnl": float(pos.get("unrealizedPnl") or 0),
        }
    return positions


def _spot_usdc(api_url: str, address: str) -> float:
    """取得 spot 錢包的 USDC 餘額。unified account 下 spot 也是可用抵押品。"""
    try:
        spot = _post(api_url, {"type": "spotClearinghouseState", "user": address})
        total = 0.0
        for b in spot.get("balances", []):
            if b.get("coin") == "USDC":
                total += float(b.get("total") or 0)
        return total
    except Exception as e:
        logger.warning(f"查詢 spot 餘額失敗: {e}")
        return 0.0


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


def get_trader_state(api_url: str, address: str, include_spot: bool = False,
                     dexs: Optional[list] = None) -> dict:
    """
    回傳交易員的帳戶狀態，包含所有 DEX 的倉位。
    結構:
      {
        "account_value": float,   # 帳戶權益 equity
        "positions": { "BNB": {...}, "xyz:NVDA": {...}, ... }
      }

    account_value = Σ(各 perp DEX 的 marginSummary.accountValue) (+ include_spot 時加 spot USDC)。
    用 accountValue 加總是 Hyperliquid 的權威權益值：unified account 下 spot 抵押品已折入
    perp.accountValue（且 totalRawUsd 可能為負＝向 spot 借款），故不可用 raw+uPnL（會算成負值）。
    對 unified 與一般帳戶都正確；一般帳戶各 DEX accountValue 即各自 perp 權益。

    include_spot=True 時額外加 spot 錢包 USDC（僅在 spot 未折入 accountValue 的非 unified 情境需要）。
    dexs=None 沿用 EXTRA_DEXS；清倉讀回傳入全部 dex。
    """
    # 1. 預設 perp DEX：accountValue 與倉位
    data = _post(api_url, {"type": "clearinghouseState", "user": address})
    account_value = float(data["marginSummary"].get("accountValue") or 0)
    positions = _parse_positions(data)

    # 2. 額外 DEX（xyz 美股）：accountValue 加總；查詢失敗記錄該 DEX
    failed_dexs = set()
    for dex in (EXTRA_DEXS if dexs is None else dexs):
        try:
            dex_data = _post(api_url, {
                "type": "clearinghouseState",
                "user": address,
                "dex": dex,
            })
            account_value += float(dex_data["marginSummary"].get("accountValue") or 0)
            positions.update(_parse_positions(dex_data, dex=dex))
        except Exception as e:
            logger.warning(f"查詢 {dex} DEX 倉位失敗（將跳過該 DEX 的平倉判斷）: {e}")
            failed_dexs.add(dex)

    if include_spot:
        account_value += _spot_usdc(api_url, address)

    return {
        "account_value": account_value,
        "positions": positions,
        "failed_dexs": failed_dexs,
    }


def get_my_state(api_url: str, address: str, dexs: Optional[list] = None) -> dict:
    """查詢自己的帳戶。account_value = Σ各 DEX accountValue（unified 下已含 spot 抵押品）。"""
    return get_trader_state(api_url, address, include_spot=False, dexs=dexs)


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


def get_request_capacity(api_url: str, address: str) -> Optional[int]:
    """位址級請求額度剩餘量 = nRequestsCap - nRequestsUsed（可為負＝超額）。
    這是 info 查詢，不佔用位址級『動作』額度本身。取不到回 None。"""
    try:
        d = _post(api_url, {"type": "userRateLimit", "user": address})
        return int(d.get("nRequestsCap", 0)) - int(d.get("nRequestsUsed", 0))
    except Exception as e:
        logger.warning(f"取得請求額度失敗: {e}")
        return None


def _parse_orders(orders_raw: list, dex: str = "") -> list:
    """
    從 frontendOpenOrders 回傳值解析掛單。dex 為非預設 DEX 名（如 'xyz'）。
    side: "B"=bid=買, "A"=ask=賣。支援限價單與觸發單（止盈/止損）。
    """
    result = []
    for o in orders_raw:
        coin = _canon_coin(o["coin"], dex)

        is_trigger = bool(o.get("isTrigger", False))
        order_type_name = o.get("orderType", "Limit")
        tpsl = None
        is_market = False
        if is_trigger:
            is_market = "Market" in order_type_name
            low = order_type_name.lower()
            if "take profit" in low or low.startswith("tp"):
                tpsl = "tp"
            elif "stop" in low or "sl" in low:
                tpsl = "sl"

        result.append({
            "coin": coin,
            "dex": dex,
            "oid": o["oid"],
            "is_buy": o["side"] == "B",
            "limit_px": float(o.get("limitPx") or 0),
            "size": abs(float(o.get("sz") or 0)),
            "reduce_only": bool(o.get("reduceOnly", False)),
            "is_trigger": is_trigger,
            "trigger_px": float(o.get("triggerPx") or 0),
            "tpsl": tpsl,
            "is_market": is_market,
            "tif": o.get("tif") or "Gtc",
            "order_type_name": order_type_name,
        })
    return result


def get_trader_open_orders(api_url: str, address: str, dexs: Optional[list] = None) -> tuple:
    """取得交易員所有未成交掛單。回傳 (orders, failed_dexs)。"""
    orders = []
    failed_dexs = set()
    try:
        orders.extend(_parse_orders(_post(api_url, {"type": "frontendOpenOrders", "user": address})))
    except Exception as e:
        logger.warning(f"查詢預設 DEX 掛單失敗: {e}")
        failed_dexs.add("")
    for dex in (EXTRA_DEXS if dexs is None else dexs):
        try:
            dex_data = _post(api_url, {"type": "frontendOpenOrders", "user": address, "dex": dex})
            orders.extend(_parse_orders(dex_data, dex=dex))
        except Exception as e:
            logger.warning(f"查詢 {dex} DEX 掛單失敗（將跳過該 DEX 撤單）: {e}")
            failed_dexs.add(dex)
    return orders, failed_dexs


def get_my_open_orders(api_url: str, address: str) -> list:
    orders, _failed = get_trader_open_orders(api_url, address)
    return orders


def get_mid_price(api_url: str, coin: str) -> Optional[float]:
    """取得標的當前中間價。allMids 的 key 為標準幣名（xyz 為 'xyz:NVDA'）。"""
    try:
        # xyz:NVDA → 查 xyz DEX 的 allMids，並用完整幣名當 key
        dex = coin.split(":")[0] if ":" in coin else ""
        data = _post(api_url, {"type": "allMids", "dex": dex}) if dex \
            else _post(api_url, {"type": "allMids"})
        return float(data.get(coin, 0)) or None
    except Exception as e:
        logger.warning(f"取得 {coin} 中間價失敗: {e}")
        return None


def get_recent_fills_pnl(api_url: str, address: str, coin: str,
                          since_ts: int) -> float:
    """
    取得指定幣種在 since_ts 之後的已實現盈虧合計。
    用於平倉後取得實際 P&L。
    使用 userFillsByTime 以避免拉全量歷史成交記錄。
    """
    try:
        # 成交記錄的 coin 可能是完整名(xyz:NVDA)或去前綴名(NVDA)，兩者都比對
        raw_coin = coin.split(":")[-1] if ":" in coin else coin
        fills = _post(api_url, {
            "type": "userFillsByTime",
            "user": address,
            "startTime": since_ts,
        })
        total_pnl = 0.0
        for f in fills:
            if f["coin"] == coin or f["coin"] == raw_coin:
                closed = float(f.get("closedPnl", 0))
                fee = float(f.get("fee", 0))
                total_pnl += closed - fee
        return total_pnl
    except Exception as e:
        logger.warning(f"取得 {coin} 已實現盈虧失敗: {e}")
        return 0.0

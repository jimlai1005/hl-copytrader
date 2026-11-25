"""
監控目標交易員的持倉狀態，透過 Hyperliquid REST API 輪詢。
支援預設 perp DEX 與 xyz DEX（美股永續）。
"""
import logging
import requests
from typing import Any, Optional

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
    查詢失敗由呼叫端處理（拋例外）。"""
    data = _post(api_url, {"type": "perpDexs"})
    return [d["name"] for d in data if isinstance(d, dict) and d.get("name")]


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

"""熔斷清倉：撤掉全部掛單、市價平掉全部永續部位，並以讀回驗證帳戶真的清空。

「清空」的唯一定義：讀回時沒有任何讀取失敗，且掛單數 0、部位數 0。
不採信 cancel_one / close_position 的回傳值——它們不保證交易所真的接受了。
現貨資產不在範圍內（機器人不買現貨）。
"""
import logging
import time
from dataclasses import dataclass, field

from . import telegram as tg
from .monitor import EXTRA_DEXS, get_my_state, get_trader_open_orders, list_perp_dexs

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
    """讀我方掛單與部位（涵蓋 perpDexs 列出的全部 dex）。回傳 (orders, positions, read_failed)。

    read_failed 非空代表這次讀值不完整，呼叫端不得據此判定「已清空」。
    perpDexs 讀不到時退回「EXTRA_DEXS ∪ {xyz}」繼續讀，但仍記為讀取失敗。
    """
    read_failed = []
    try:
        dexs = sorted(set(list_perp_dexs(api_url)) | set(EXTRA_DEXS) | {"xyz"})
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

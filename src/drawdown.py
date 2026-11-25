"""回撤熔斷的確認狀態機。

判準（預註冊，見 docs/plans/2026-11-24-drawdown-auto-flatten.md）：
    P = max(peak, E)；dd = (P - E) / P
    有效讀值：E > 0 且 peak > 0
    單次超標 ⟺ dd > limit（嚴格大於）
    熔斷 ⟺ 連續 confirm_reads 次有效讀值都超標
    有效且未超標 → 連續計數歸零
    無效讀值 → 不計數、不歸零（讀不到錢 ≠ 錢虧光）
    熔斷一旦觸發即鎖存（tripped），之後讀值一律回 "tripped"，直到程序結束；清倉完成才會退出。
"""
import logging
from dataclasses import dataclass

from . import telegram as tg

logger = logging.getLogger(__name__)

BLIND_ALERT_READS = 10   # 不在確認中時，連續這麼多次無效讀值就告警一次（熔斷等於失效）


@dataclass(frozen=True)
class DrawdownReading:
    status: str       # "ok" | "pending" | "trip" | "tripped" | "unknown"
    drawdown: float   # 本次回撤比例；unknown 時為 0.0
    streak: int       # 本次觀察後的連續超標次數
    peak: float       # 本次採用的高點 P；unknown 時為 0.0


class DrawdownGuard:
    """純狀態機，不做任何 IO。"""

    def __init__(self, limit: float, confirm_reads: int = 3) -> None:
        self.limit = float(limit)
        self.confirm_reads = max(1, int(confirm_reads))
        self.streak = 0
        self.unknown_streak = 0
        self.tripped = False

    @property
    def armed(self) -> bool:
        """確認中（已有至少一次超標、尚未歸零）。"""
        return self.streak > 0 or self.tripped

    def observe(self, current: float, peak: float) -> DrawdownReading:
        if self.tripped:
            return DrawdownReading("tripped", 0.0, self.streak, 0.0)
        if current <= 0 or peak <= 0:
            self.unknown_streak += 1
            return DrawdownReading("unknown", 0.0, self.streak, 0.0)
        self.unknown_streak = 0
        p = max(peak, current)
        dd = (p - current) / p
        if dd > self.limit:
            self.streak += 1
            status = "trip" if self.streak >= self.confirm_reads else "pending"
            if status == "trip":
                self.tripped = True
            return DrawdownReading(status, dd, self.streak, p)
        self.streak = 0
        return DrawdownReading("ok", dd, 0, p)


def apply_drawdown_gate(guard: DrawdownGuard, current: float, peak: float) -> str:
    """把一次淨值讀值餵給 guard，負責日誌與告警。回傳 "ok" | "pending" | "drawdown"。

    "pending" 的意思是本輪不得同步（不開新倉、不掛新單）。
    """
    r = guard.observe(current, peak)
    if r.status == "tripped":
        logger.error("熔斷已觸發、清倉尚未完成：維持清倉（不受淨值反彈影響）")
        return "drawdown"
    if r.status == "trip":
        logger.error(
            f"帳戶回撤 {r.drawdown:.1%}（高點（剔除出入金）${r.peak:,.0f} → 現值（剔除出入金）${current:,.0f}）"
            f"連續 {r.streak} 次確認超過上限，停止跟單並清倉！"
        )
        tg.alert_drawdown(current, r.peak, r.drawdown)
        return "drawdown"
    if r.status == "pending":
        logger.warning(
            f"帳戶回撤 {r.drawdown:.1%}（高點（剔除出入金）${r.peak:,.0f} → 現值（剔除出入金）${current:,.0f}）超過上限，"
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
    if r.status == "unknown" and guard.unknown_streak == BLIND_ALERT_READS:
        logger.error(f"回撤熔斷已連續 {guard.unknown_streak} 次讀不到有效淨值，熔斷目前失效")
        tg.alert_error(
            "回撤熔斷讀不到淨值",
            f"連續 {guard.unknown_streak} 次讀值無效（淨值或 pnlHistory 缺失）",
            "熔斷目前形同失效，請檢查 portfolio API 回應格式",
        )
    return "ok"

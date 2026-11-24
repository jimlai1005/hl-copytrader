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

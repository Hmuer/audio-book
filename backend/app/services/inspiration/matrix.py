"""W248 C3：api 搜索 query 矩阵（{渠道} {时间窗} {题材} 热榜）。

规则：
- 每轮 3 条 query；
- 以目标日期 ordinal 做确定性轮转：`idx = ordinal*3 + i`；
- 渠道 6 选 1、题材 24 选 1、时间窗按周（7 天）轮转；
- 7 天内 21 条 query 的 (渠道, 题材) 组合互不重复（idx 连续 21 个，
  模 6 与模 24 的联合周期是 24，21 < 24）；
- 相同日期 + 相同序号 → 同一 query（可复算，便于验收）。

只做「真实搜索词」的生成，不生成任何书名/榜单内容。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .constants import GENRE_MAJORS

QUERY_CHANNELS: tuple[str, ...] = (
    "起点", "番茄小说", "七猫", "晋江文学城", "短剧平台", "抖音",
)
QUERY_WINDOWS: tuple[str, ...] = ("本周", "本月", "近7天", "近30天")
QUERY_GENRES: tuple[str, ...] = tuple(GENRE_MAJORS)


@dataclass(frozen=True, slots=True)
class PlannedQuery:
    query: str
    channel: str
    window: str
    genre: str

    def to_dict(self) -> dict[str, str]:
        return {
            "query": self.query,
            "channel": self.channel,
            "window": self.window,
            "genre": self.genre,
        }


def plan_queries(day: date, count: int = 3) -> list[PlannedQuery]:
    """生成某一天的搜索词（默认 3 条）。"""
    n = max(0, int(count))
    window = QUERY_WINDOWS[(day.toordinal() // 7) % len(QUERY_WINDOWS)]
    out: list[PlannedQuery] = []
    for i in range(n):
        idx = day.toordinal() * 3 + i
        channel = QUERY_CHANNELS[idx % len(QUERY_CHANNELS)]
        genre = QUERY_GENRES[idx % len(QUERY_GENRES)]
        query = f"{channel} {window} {genre} 热榜"
        out.append(PlannedQuery(
            query=query, channel=channel, window=window, genre=genre,
        ))
    return out


def combos_of(day: date, count: int = 3) -> list[tuple[str, str]]:
    """(渠道, 题材) 组合，供「7 天不重复」断言与指标脚本使用。"""
    return [(q.channel, q.genre) for q in plan_queries(day, count)]

"""「灵感」流水线内部数据结构。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, Field


class InspirationError(RuntimeError):
    """可预期的业务错误（API 层转 4xx / 运行层标记 failed）。"""


@dataclass(slots=True)
class Signal:
    """一条采集到的原始信号。"""

    sid: str                     # 供 LLM 引用的短 id（如 "s0"）
    title: str
    url: str
    excerpt: str                 # ≤300 字；可为空
    source_id: int | None        # inspiration_sources.id
    source_name: str
    source_type: str             # rss | html | api
    weight: float = 1.0
    published: datetime | None = None
    fetched_at: datetime | None = None
    credibility: str = "medium"  # high | medium | low


@dataclass(slots=True)
class TopicCluster:
    """一个候选主题（同一题材/相似信号聚类）。"""

    signals: list[Signal] = field(default_factory=list)

    @property
    def source_ids(self) -> list[int]:
        seen: list[int] = []
        for s in self.signals:
            if s.source_id is not None and s.source_id not in seen:
                seen.append(s.source_id)
        return seen

    @property
    def source_names(self) -> list[str]:
        seen: list[str] = []
        for s in self.signals:
            if s.source_name and s.source_name not in seen:
                seen.append(s.source_name)
        return seen

    @property
    def primary(self) -> Signal | None:
        if not self.signals:
            return None
        # 信息量最大的一条优先：摘录长、发布时间新。
        return max(
            self.signals,
            key=lambda s: (
                len(s.excerpt),
                s.published.timestamp() if s.published else 0.0,
            ),
        )


class SignalScore(BaseModel):
    """LLM 对单条信号的四维打分 + 一句话理由。"""

    id: str = ""
    heat: int = Field(default=0, ge=0, le=100)
    gap: int = Field(default=0, ge=0, le=100)
    competition: int = Field(default=0, ge=0, le=100)
    feasibility: int = Field(default=0, ge=0, le=100)
    reason: str = ""


class ScoreBatchResult(BaseModel):
    """一批信号打分的 LLM 输出容器。"""

    items: list[SignalScore] = Field(default_factory=list)


class DistilledInspiration(BaseModel):
    """提炼后的完整灵感 JSON（Pydantic 校验；字段见 PS §14.2）。"""

    title: str = ""
    logline: str = ""
    recommended_type: str = "drama"          # drama | novel
    audience: str = "male"                    # male | female
    audience_detail: str = ""
    genre_major: str = ""
    genre_minor: str = ""
    theme: str = ""                           # 核心情绪价值（短）
    hook: str = ""
    protagonist_json: dict = Field(default_factory=dict)
    rhythm: str = ""
    platform_advice: str = ""
    monetization_advice: str = ""
    scale_json: dict = Field(default_factory=dict)
    novel_payload: dict = Field(default_factory=dict)
    drama_payload: dict = Field(default_factory=dict)
    scores: dict = Field(default_factory=dict)
    source_ids: list = Field(default_factory=list)


class ScoredSignal:
    """打分后的信号（含四维分 + 综合分 + 理由）。"""

    __slots__ = ("signal", "heat", "gap", "competition", "feasibility", "reason")

    def __init__(
        self,
        signal: Signal,
        heat: int = 0,
        gap: int = 0,
        competition: int = 0,
        feasibility: int = 0,
        reason: str = "",
    ):
        self.signal = signal
        self.heat = int(heat)
        self.gap = int(gap)
        self.competition = int(competition)
        self.feasibility = int(feasibility)
        self.reason = reason

    @property
    def total(self) -> int:
        return round(
            0.35 * self.heat
            + 0.30 * self.gap
            + 0.20 * (100 - self.competition)
            + 0.15 * self.feasibility
        )

"""「灵感」流水线内部数据结构。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema


class InspirationError(RuntimeError):
    """可预期的业务错误（API 层转 4xx / 运行层标记 failed）。"""


class InspirationNoNewTopics(InspirationError):
    """W444：当天没有可出的新选题——**不是故障**。

    只在「候选全部被冷却/去重/母题拒收」时抛出；由 `pipeline._mark_skipped` 把运行
    记成 `status=skipped`（页面显示「无新增」），**不计连续失败、不触发熔断、不发告警**。
    LLM/系统异常仍然走 `InspirationError` → `failed`，两者必须分开：
    前者是「今天没有值得出的选题」，后者是「机制坏了」。
    """


@dataclass(slots=True)
class Signal:
    """一条采集到的原始信号。

    `meta_json` 存榜单页上**真实解析到**的元数据（名次/月票/分类/字数/作者/query）
    与规则派生字段（heat_percentile/newness/audience_channel/genre_major/tags）。
    标题/摘录/链接都留在这三个专属字段里，永不经 `to_llm_view()` 进提示词。
    """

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
    meta_json: dict = field(default_factory=dict)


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
    """一批信号打分的 LLM 输出容器（旧逐条打分，保留给历史调用/测试）。"""

    items: list[SignalScore] = Field(default_factory=list)


class TagItem(BaseModel):
    """批分类器对单条信号的爽点标签（封闭词表）。"""

    id: str = ""
    tags: list[str] = Field(default_factory=list)


class TagBatchResult(BaseModel):
    """一次批分类器的输出（全部信号一次调用）。"""

    items: list[TagItem] = Field(default_factory=list)


class CellScore(BaseModel):
    """LLM 对单个需求格的四维打分 + 一句话理由（没有标题可打）。"""

    id: str = ""
    heat: int = Field(default=0, ge=0, le=100)
    gap: int = Field(default=0, ge=0, le=100)
    competition: int = Field(default=0, ge=0, le=100)
    feasibility: int = Field(default=0, ge=0, le=100)
    reason: str = ""


class CellScoreBatchResult(BaseModel):
    """一批需求格打分的 LLM 输出容器。"""

    items: list[CellScore] = Field(default_factory=list)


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
    # W79：各项尺度（集数/时长/风格/画幅/章数字数）的推断依据，必填（由 LLM 写）
    inference_notes: str = ""
    # 以下两个由代码置位（SkipJsonSchema：不进 JSON Schema，免得反过来教模型抄格式）
    inference_missing: SkipJsonSchema[bool] = False
    inference_missing_fields: SkipJsonSchema[list] = Field(default_factory=list)
    # W248：本条灵感来自哪个需求格（代码置位，不进 schema）
    demand_cell_id: SkipJsonSchema[str] = ""
    # W398：占位符槽位规格（slot/kind/role/gender/era/tone/count），LLM 必须输出；
    # 旧行 name_slots_json 为 NULL，新生成始终落 [] 或规格数组。
    name_slots: list = Field(default_factory=list)
    # W452：长线目标结构（endgame_goal/stakes/stages[{range,goal,opponent_move,cost,turn}]/
    # escalation/why_this_length）。旧行没有 → 空 dict，兼容读侧按 `{}` 兜底。
    story_arc: dict = Field(default_factory=dict)
    scores: dict = Field(default_factory=dict)
    source_ids: list = Field(default_factory=list)


class MotifVerdict(BaseModel):
    """W441：语义去重闸门的判定结果（一次轻量 LLM 调用，字段刻意最小）。"""

    same_motif: bool = False
    #: 与近 7 天第几条实为同一母题（清单里的序号；0 = 未指明）
    matched: int = Field(default=0, ge=0, le=99)
    #: 被判同类的维度（中文维度名，可为空）
    dims: list[str] = Field(default_factory=list)
    reason: str = ""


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

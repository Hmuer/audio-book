"""小说创作结构化输出模型（Pydantic v2）。

所有结构化步通过 get_llm().chat_structured(prompt, schema) 获取这些对象。
字段尽量给默认值，配合 provider 的抢救逻辑，降低解析失败率。
"""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class ConceptCard(BaseModel):
    title: str = ""
    title_candidates: list[str] = Field(default_factory=list)
    premise: str = ""
    genre: str = ""
    subgenre: str = ""
    audience: str = "general"  # male|female|general
    target_chapters: int = 20
    words_per_chapter: int = 2500
    selling_points: list[str] = Field(default_factory=list)
    cover_seed: dict = Field(default_factory=dict)


class StoryBible(BaseModel):
    world: str = ""
    power_system: list[dict] = Field(default_factory=list)
    timeline: list[dict] = Field(default_factory=list)
    factions: list[dict] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    glossary: list[dict] = Field(default_factory=list)


class Character(BaseModel):
    name: str = ""
    role: str = "supporting"  # protagonist|antagonist|supporting|volume
    appearance: str = ""
    personality: str = ""
    goal: str = ""
    arc: str = ""
    relationships: list[dict] = Field(default_factory=list)
    speech_style: str = ""
    knowledge_boundary: list[str] = Field(default_factory=list)


class CharacterRoster(BaseModel):
    characters: list[Character] = Field(default_factory=list)


class ChapterPlan(BaseModel):
    idx: int = 0
    title: str = ""
    goal: str = ""
    conflict: str = ""
    key_events: list[str] = Field(default_factory=list)
    cast: list[str] = Field(default_factory=list)
    foreshadow_plant: list[str] = Field(default_factory=list)
    foreshadow_payoff: list[str] = Field(default_factory=list)
    hooks: list[str] = Field(default_factory=list)
    word_target: int = 2500
    status: str = "planned"

    @model_validator(mode="before")
    @classmethod
    def _coerce_shape(cls, value):
        """兼容模型把单章返回成字符串数组/单元素对象数组。"""
        if isinstance(value, list):
            if len(value) == 1 and isinstance(value[0], dict):
                return value[0]
            if all(not isinstance(x, dict) for x in value):
                return {"key_events": [str(x) for x in value if x is not None]}
            if all(isinstance(x, dict) for x in value):
                return value[0] if value else {}
        return value


class VolumePlan(BaseModel):
    idx: int = 0
    title: str = ""
    summary: str = ""
    chapter_count: int = 0


class OutlineTree(BaseModel):
    """P0 采用「主线 + 扁平章纲列表」；volumes 预留，可空。"""
    main_line: str = ""
    volumes: list[VolumePlan] = Field(default_factory=list)
    chapters: list[ChapterPlan] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_shape(cls, value):
        """兼容模型直接返回章节数组而不是 OutlineTree 对象。"""
        if isinstance(value, list):
            if all(isinstance(x, dict) for x in value):
                return {"chapters": value}
            return {"chapters": []}
        return value


class ChapterMeta(BaseModel):
    title: str = ""
    summary: dict = Field(default_factory=dict)
    continuity_notes: list[str] = Field(default_factory=list)
    hook_type: str = ""

    @model_validator(mode="before")
    @classmethod
    def _coerce_shape(cls, value):
        """模型偶尔把元信息返回成数组/摘要字符串列表，归一化成 summary.events。"""
        if isinstance(value, list):
            events = [str(x) for x in value if x is not None and not isinstance(x, dict)]
            dict_events = [x for x in value if isinstance(x, dict)]
            summary = {"events": events} if events else {"events": dict_events}
            return {"summary": summary}
        if isinstance(value, dict):
            summary = value.get("summary")
            if isinstance(summary, list):
                return {**value, "summary": {"events": [str(x) for x in summary]}}
            if isinstance(summary, str):
                return {**value, "summary": {"events": [summary]}}
        return value


class QAIssue(BaseModel):
    dimension: str = ""
    severity: str = "low"  # high|medium|low
    location: str = ""
    evidence: str = ""
    suggestion: str = ""


class QAReport(BaseModel):
    scores: dict = Field(default_factory=dict)
    issues: list[QAIssue] = Field(default_factory=list)
    verdict: str = "pass"  # pass|revise|needs_human

    @model_validator(mode="before")
    @classmethod
    def _coerce_shape(cls, value):
        """兼容模型直接返回问题数组。"""
        if isinstance(value, list):
            return {"issues": [x for x in value if isinstance(x, dict)]}
        return value


class ChapterRecommendation(BaseModel):
    recommended_chapters: int = 20
    range_min: int = 10
    range_max: int = 40
    reason: str = ""
    structure: str = ""


class ThemeOptimization(BaseModel):
    optimized_theme: str = ""
    one_line: str = ""
    key_elements: list[str] = Field(default_factory=list)
    reason: str = ""


class ChapterTitle(BaseModel):
    title: str = ""

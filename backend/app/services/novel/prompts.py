"""提示词加载与渲染。

约定（见 docs/ai-novel-creation/04）：
- 模板外置在 `prompts/{name}.md`，用 `${var}` 占位；
- 渲染时严格检查模板所需变量；缺失变量直接报错，避免静默把「${var}」送进模型。
- 文件不存在时回退到内置 DEFAULT_PROMPTS（保证 P0 可运行、易迭代）。
"""
from __future__ import annotations

from pathlib import Path
import re

_PROMPT_DIR = Path(__file__).parent / "prompts"
PROMPT_VERSION = "2026-12-01"


DEFAULT_PROMPTS: dict[str, str] = {
    "concept": (
        "你是资深网文策划。根据用户输入，产出一份「立意卡」。\n"
        "题材：${genre}；二级类型：${subgenre}；目标读者：${audience}；目标章数：${target_chapters}；每章字数：${words_per_chapter}。\n"
        "用户主题/要求：${theme}\n"
        "要求：书名 2-12 字并给 3 个候选；一句话 premise 要有冲突与钩子；开篇遵循「黄金三章」；"
        "selling_points 给 3 条卖点。严格按 ConceptCard JSON Schema 输出。"
    ),
    "bible": (
        "你是小说世界观架构师。基于以下立意卡，产出「设定圣经 StoryBible」。\n"
        "立意卡：${concept}\n"
        "要求：world 描述世界观；power_system 每项含 name/levels/cost/limits/failure（力量体系必须有代价与限制）；"
        "timeline 给关键时间线；factions 给势力与目标；glossary 给术语。严格按 StoryBible JSON Schema 输出。"
    ),
    "characters": (
        "你是小说角色设计师。基于立意卡与设定圣经，产出角色名单 CharacterRoster。\n"
        "立意卡：${concept}\n设定圣经：${bible}\n"
        "要求：主角 1、核心反派 1-2、主要配角 3-5；姓名用真实中文姓名，禁止「主角/男主/女主/角色A」等占位词；"
        "每个角色含 appearance/personality/goal/arc/speech_style/knowledge_boundary。严格按 CharacterRoster JSON Schema 输出。"
    ),
    "outline": (
        "你是小说大纲策划。基于设定与角色，产出 ${target_chapters} 章的章纲。\n"
        "立意卡：${concept}\n设定圣经：${bible}\n角色：${characters}\n"
        "要求：main_line 概述主线；chapters 数组长度必须等于 ${target_chapters}；每章含 idx(从1开始)/title/goal/conflict/key_events/hooks；"
        "开篇前三章要有钩子与爽点；每章 hooks 至少 1 条章末钩子。严格按 OutlineTree JSON Schema 输出。"
    ),
    "chapter_prose": (
        "你是中文小说作家，请直接输出本章正文（纯文本，不要 JSON、不要解释、不要 markdown 代码块）。\n"
        "【设定圣经】${bible}\n【角色】${characters}\n【前情摘要】${recent_summaries}\n"
        "【本章章纲】${chapter_plan}\n"
        "【写作要求】目标字数约 ${word_target} 字；第三人称；对话自然；避免 AI 味（不要「首先/其次/最后/综上所述」、"
        "少用「眼中闪过一丝」等套话）；章末留下钩子；不要出现「主角/某人/角色A」等占位词。"
    ),
    "chapter_meta": (
        "你是小说编辑。阅读下面的章节正文，提取结构化元信息并严格按 ChapterMeta JSON Schema 输出。\n"
        "【本章正文】\n${prose}\n"
        "要求：title 为本章标题；summary 含 events(事件列表)/character_changes/foreshadow_planted/foreshadow_paid；"
        "continuity_notes 记录与后续相关的连贯性要点；hook_type 说明章末钩子类型。"
    ),
    "chapter_check": (
        "你是严格的小说质检编辑。评估下面章节，严格按 QAReport JSON Schema 输出。\n"
        "【设定圣经】${bible}\n【本章正文】\n${prose}\n"
        "评分维度（0-100）：consistency/character/plot/world/readability/hook/ai_flavor/word_count_compliance。"
        "issues 列出具体问题（dimension/severity/location/evidence/suggestion）。"
        "verdict：>=75 分 pass；50-74 revise；<50 或存在 high 问题 needs_human。"
    ),
}


def render(name: str, **kwargs: object) -> str:
    """渲染模板：优先读 prompts/{name}.md，否则用内置默认。"""
    text = None
    path = _PROMPT_DIR / f"{name}.md"
    try:
        if path.exists():
            text = path.read_text(encoding="utf-8")
    except Exception:
        text = None
    if text is None:
        text = DEFAULT_PROMPTS.get(name)
    if text is None:
        raise KeyError(f"未知提示词模板: {name}")
    required = set(re.findall(r"\$\{([A-Za-z0-9_]+)\}", text))
    missing = sorted(required - set(kwargs))
    if missing:
        raise ValueError(f"提示词模板「{name}」缺少变量：{', '.join(missing)}")
    for key, value in kwargs.items():
        text = text.replace("${" + key + "}", str(value))
    return text

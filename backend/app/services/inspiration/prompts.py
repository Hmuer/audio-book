"""「灵感」打分 / 提炼 Prompt 模板。"""
from __future__ import annotations

import json

from .constants import NOVEL_GENRES


SCORE_SYSTEM = (
    "你是资深网文/漫剧主编，负责评估一批网络内容选题信号的可开发价值。"
    "你的评分要克制、可解释，只依据给出的信号文本，不得凭空编造。"
)

SCORE_PROMPT = """你是资深网文/漫剧主编。下面是采集到的一批选题信号（每条含 id、标题、摘录、来源、发布时间）。

请逐条给出四个维度的 0–100 整数分，以及一句话理由：

- heat 热度：讨论量/榜单排名/增速的直观热度；
- gap 供给缺口：同类作品少、需求未被满足的程度；
- competition 竞争度：该方向已有多红海（越高越拥挤，是反向指标）；
- feasibility 可执行性：与个人产能/画风/成本（中小体量、单人自用）的匹配度。

评分标准：
- 只依据「标题 + 摘录 + 来源 + 发布时间」中明确出现的信息判断；
- 摘录为空或缺少发布时间的信号，信息不确定，各维度打低分（不超过 60）；
- 禁止编造具体数据（如"播放量 3 亿"）——除非信号原文明确写出。

严格只输出 JSON，格式如下（不要输出任何其它文字/注释/markdown）：
{{"items": [{{"id": "s0", "heat": 88, "gap": 79, "competition": 62, "feasibility": 90, "reason": "一句话理由"}}]}}

信号列表：
{signals_json}
"""


DISTILL_SYSTEM = (
    "你是资深网文/漫剧主编，擅长从公开榜单信号里提炼可执行的选题卡。"
    "输出必须是严格 JSON，字段完整可执行，不得编造信号里没有的事实。"
)

DISTILL_PROMPT = """你是资深网文/漫剧主编。请根据下面一组「选题信号」（含 id、标题、摘录、来源），提炼出一条完整的灵感选题卡。

硬性要求：
1. 必须引用至少 {min_sources} 条信号的 id 填入 source_ids，且每个关键判断都能在对应信号里找到依据；
2. 不得编造具体数据（如"播放量 3 亿"），除非信号明确写出；
3. 不得连续复制来源原文超过 30 字；
4. audience 只能是 "male" 或 "female"；recommended_type 只能是 "drama" 或 "novel"；
5. genre_major 必须从以下题材库选择；genre_minor 必须严格是该一级题材对应的细分之一，
   不得自造措辞（例如「年代种田」的细分只能是「年代文、种田文、六零七零、知青、乡村生活」）：
{genre_map}
6. novel_payload.theme 写 200–4000 字、可直接作为小说主题正文；novel_payload.target_chapters 固定 20、words_per_chapter 2500；novel_payload.genre/subgenre 与题材一致、audience 与公共字段一致；
7. drama_payload 完整：style（默认 2D国漫厚涂）、episodes_target、duration_target_sec、aspect_ratio（默认 9:16）、visual_refs；
8. scores 含 heat/competition/gap/feasibility 四个 0–100 分与 total（total = round(0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility)）；
9. protagonist_json 含 identity/desire/obstacle/golden_finger 四要素。

{genre_pref}

严格只输出 JSON，不要输出任何其它文字/注释/markdown。JSON 结构：
{{
  "title": "工作标题",
  "logline": "一句话卖点",
  "recommended_type": "drama",
  "audience": "male",
  "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
  "genre_major": "玄幻",
  "genre_minor": "东方玄幻",
  "theme": "核心情绪价值（一句话）",
  "hook": "前 3 秒/前三章钩子",
  "protagonist_json": {{"identity": "", "desire": "", "obstacle": "", "golden_finger": ""}},
  "rhythm": "爽点/反转密度",
  "platform_advice": "平台建议",
  "monetization_advice": "变现建议",
  "scale_json": {{"episodes": 10, "duration_sec": 90}},
  "novel_payload": {{"audience": "male", "genre": "玄幻", "subgenre": "东方玄幻", "theme": "（200-4000 字主题正文）", "notes": "", "target_chapters": 20, "words_per_chapter": 2500}},
  "drama_payload": {{"style": "2D国漫厚涂", "episodes_target": 10, "duration_target_sec": 90, "aspect_ratio": "9:16", "visual_refs": ""}},
  "scores": {{"heat": 88, "competition": 62, "gap": 79, "feasibility": 90, "total": 76}},
  "source_ids": ["s0", "s1", "s2"]
}}

信号列表：
{signals_json}
"""


def render_genre_map() -> str:
    """「一级题材 → 合法细分」紧凑文本，写进提炼 prompt 约束 LLM 措辞。"""
    return "\n".join(
        f"{major}：{'、'.join(subs)}" for major, subs in NOVEL_GENRES.items()
    )


def render_score_prompt(signals: list[dict]) -> str:
    """渲染打分 prompt。signals 为已序列化的信号字典列表。"""
    return SCORE_PROMPT.format(signals_json=json.dumps(signals, ensure_ascii=False))


def render_distill_prompt(
    signals: list[dict],
    *,
    min_sources: int,
    genre_pref: str = "",
    genre_map: str = "",
) -> str:
    """渲染提炼 prompt。genre_pref 为继承的题材偏好提示（可为空）。"""
    return DISTILL_PROMPT.format(
        min_sources=min_sources,
        genre_map=genre_map or render_genre_map(),
        genre_pref=genre_pref,
        signals_json=json.dumps(signals, ensure_ascii=False),
    )

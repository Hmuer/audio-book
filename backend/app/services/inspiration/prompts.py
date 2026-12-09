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
1. 必须引用至少 1 条信号的 id 填入 source_ids（可引用多条，但不得少于 1 条），且每个关键判断都能在对应信号里找到依据；
2. 不得编造具体数据（如"播放量 3 亿"），除非信号明确写出；
3. 不得连续复制来源原文超过 30 字；
4. audience 只能是 "male" 或 "female"；recommended_type 只能是 "drama" 或 "novel"；
5. genre_major 必须从以下题材库选择；genre_minor 必须严格是该一级题材对应的细分之一，
   不得自造措辞（例如「年代种田」的细分只能是「年代文、种田文、六零七零、知青、乡村生活」）：
{genre_map}
6. **顶层 theme 与 novel_payload.theme 是两个不同字段，含义与长度都不同，不要混**：
   - 顶层 theme = **核心情绪价值**，一句话、**≤40 字**（如「至亲背叛后的隐忍反杀」）；
   - novel_payload.theme = **小说主题正文**，必须 **300–800 字**、可直接当小说正文开头的完整段落
     （人物处境 + 核心冲突 + 走向），**绝不允许写成一句话或一个短语**；
   - novel_payload.target_chapters 与 words_per_chapter **必须按题材篇幅与叙事密度推断**（长线权谋/成长/种田 100–400 章，快节奏爽文/都市 40–120 章，短篇脑洞 12–40 章；单章 1800–4000 字，节奏越快偏短），禁止沿用任何"常见默认值"；novel_payload.genre/subgenre 与题材一致、audience 与公共字段一致；
7. drama_payload 必须**依据本次信号推断**，禁止挑"最稳妥的常见值"：
   - episodes_target（5–200 的整数）：按题材叙事容量与爽点密度推——快节奏复仇/打脸体 20–60 集；长线权谋/成长/种田 60–120 集；单点奇观/设定流/悬疑单元 10–20 集；
   - duration_target_sec（30–600 的整数）：按投放平台与受众推——竖屏通勤短剧 60–120 秒；下沉爽剧 90–180 秒；横屏/剧场向 180–300 秒；
   - style：按题材与受众推——古装权谋→写实电影质感或水墨，玄幻/仙侠→2D国漫厚涂或赛璐璐，都市/职场→写实生活，悬疑/刑侦→冷调写实，言情→柔光唯美；**不要一律填 2D国漫厚涂**；
   - aspect_ratio：只有明确是竖屏短剧才用 9:16，否则按内容给 16:9 或 1:1（4:3、3:4 亦可用）并说明依据；
   - visual_refs：写具体可执行的画面元素（场景、光源、服化道、色彩、镜头质感），不写套话；
   - platform_advice / monetization_advice 与上述推断自洽（不要一边说横屏一边按竖屏写）；
8. inference_notes **必填**：逐行写 episodes_target、duration_target_sec、style、aspect_ratio 的推断依据（以及 novel 的章数/单章字数），必须引用信号里的具体线索（题材、榜单名次、受众、平台、同类密度），不要写"综合判断"这类空话；
9. scores 含 heat/competition/gap/feasibility 四个 0–100 分与 total（total = round(0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility)）；
10. protagonist_json 含 identity/desire/obstacle/golden_finger 四要素。

{genre_pref}

严格只输出 JSON，不要输出任何其它文字/注释/markdown。

下面 JSON 只是**格式示意**：其中 scale / 章数字数 / 风格 / 画幅 / 集数 / 时长的取值都是**占位符**
（形如「<…>」或明显不合理的古怪值），**禁止照抄**——必须按本次信号重新推断后填真实值。

JSON 结构：
{{
  "title": "工作标题",
  "logline": "一句话卖点",
  "recommended_type": "drama",
  "audience": "male",
  "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
  "genre_major": "玄幻",
  "genre_minor": "东方玄幻",
  "theme": "至亲背叛后的隐忍反杀（一句话核心情绪价值，≤40 字）",
  "hook": "前 3 秒/前三章钩子",
  "protagonist_json": {{"identity": "", "desire": "", "obstacle": "", "golden_finger": ""}},
  "rhythm": "爽点/反转密度",
  "platform_advice": "平台建议",
  "monetization_advice": "变现建议",
  "scale_json": {{"episodes": "<按叙事容量推断>", "duration_sec": "<按平台受众推断>"}},
  "novel_payload": {{"audience": "male", "genre": "玄幻", "subgenre": "东方玄幻", "theme": "<300-800 字小说主题正文，不是一句话>", "notes": "", "target_chapters": "<按题材篇幅推断>", "words_per_chapter": "<按叙事密度推断>"}},
  "drama_payload": {{"style": "<按题材受众推断：写实电影质感/水墨/2D国漫厚涂/赛璐璐/写实生活/冷调写实>", "episodes_target": "<按叙事容量推断>", "duration_target_sec": "<按平台受众推断>", "aspect_ratio": "<按投放形态推断：9:16 或 16:9 或 1:1>", "visual_refs": ""}},
  "inference_notes": "episodes_target：…；duration_target_sec：…；style：…；aspect_ratio：…（逐项引用信号线索）",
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
    genre_pref: str = "",
    genre_map: str = "",
) -> str:
    """渲染提炼 prompt。genre_pref 为继承的题材偏好提示（可为空）。"""
    return DISTILL_PROMPT.format(
        genre_map=genre_map or render_genre_map(),
        genre_pref=genre_pref,
        signals_json=json.dumps(signals, ensure_ascii=False),
    )

"""AI 漫剧 · Prompt 与风格/情绪/运镜映射模板（§8.1/§8.3/§8.4）。"""
from __future__ import annotations

# 风格基底模板：改风格只改这里一处；{style} 由项目 style 字段注入。
STYLE_BASE = "动漫风格：{style}。统一画风、统一角色外观，画面干净、层次分明。"

# 情绪 → 出图画面描述片段（§8.4 情绪映射）
EMOTION_MAP = {
    "calm": "平静、克制的表情与光线",
    "happy": "喜悦、明亮的笑容与暖光",
    "sad": "悲伤、低落的神情与冷色调",
    "angry": "愤怒、紧绷的神态与高反差",
    "fearful": "恐惧、惊恐的表情与阴影",
    "surprised": "惊讶、瞪大的双眼与强光",
    "disgusted": "厌恶、皱眉与灰暗色调",
    "tense": "紧张、凝重的氛围与暗部",
}

# 运镜 → 出图画面描述片段
CAMERA_MAP = {
    "static": "固定机位",
    "push_in": "镜头缓慢推进，主体逐渐放大",
    "pull_out": "镜头缓慢拉远，展现环境",
    "pan": "镜头横移扫过场景",
    "tilt": "镜头上下摇移",
    "shake": "轻微手持晃动，增加紧张感",
}

# 台词 → TTS 情绪（与 MiniMax 情绪参数对齐）
TTS_EMOTIONS = ("calm", "happy", "sad", "angry", "fearful", "surprised", "disgusted")

SCRIPT_SYSTEM = (
    "你是资深漫剧编剧与分镜导演。你输出必须严格 JSON，字段完整可执行，"
    "不编造信号里没有的事实；台词口语化、有钩子、每 30 秒一个钩子、结尾留钩。"
)

SCRIPT_PROMPT = """你是资深漫剧编剧与分镜导演。请为一集漫剧产出标题、梗概、前情摘要与完整分镜表。

项目信息：
- 标题：{title}
- 卖点：{logline}
- 受众：{audience}
- 题材：{genre_major} / {genre_minor}
- 主题：{theme}
- 钩子：{hook}
- 主角设定：{protagonist}
- 视觉风格：{style}

{source_block}

本集：
- 集号：第 {idx} 集
- 目标时长：{duration_sec} 秒，按每 {shot_seconds} 秒一镜推导，镜数约 {shot_count} 个，硬上限 {max_shots} 个
- 前情摘要：{prev_summary}

节奏规则：每 5 秒一个信息点、每 30 秒一个钩子、结尾留钩；台词口语化，单句不超过 40 字。

输出 JSON 结构（不要输出任何其它文字/注释/markdown）：
{{
  "title": "本集标题",
  "synopsis": "本集梗概",
  "prev_summary": "本集结尾的前情摘要（供下一集用，可空）",
  "shots": [
    {{
      "idx": 1,
      "scene_desc": "画面描述（供出图，含角色动作与场景）",
      "asset_ids": [1, 2],
      "scene_asset_id": 9,
      "emotion": "calm",
      "camera_move": "push_in",
      "duration_sec": 5,
      "lines": [{{"speaker_asset_id": 0, "text": "台词", "emotion": "calm"}}]
    }}
  ]
}}

约束：
1. 镜数 = round(duration_sec / {shot_seconds})，夹在 6 ~ {max_shots} 之间；
2. emotion 只能是 {emotions}；camera_move 只能是 {camera_moves}；
3. asset_ids 是出场角色/场景资产 id 数组（本集尚无资产 id 时按角色名占位：1=主角，2=第二角色，0=旁白不占用 asset id）；scene_asset_id 是主场景资产 id（可空）；
4. 每个有台词的镜至少一条 lines；旁白 speaker_asset_id=0。
"""

ASSET_SYSTEM = (
    "你是漫剧角色设定师与场景美术。输出必须严格 JSON，"
    "为每个角色/场景写一段可复用的固定外观锚描述（30–80 字），保证跨镜一致性。"
)

ASSET_PROMPT = """你是漫剧角色设定师与场景美术。请根据剧本汇总角色与场景清单，并为每条写文字设定。

项目信息：标题 {title}，题材 {genre_major}/{genre_minor}，风格 {style}。
主角设定（如有，请并入角色清单）：{protagonist}
剧本梗概：{synopsis}
分镜出场信息（scene_desc / lines）：{shots_brief}

输出 JSON（不要输出其它文字）：
{{
  "characters": [
    {{"name": "角色名", "gender": "male|female|unknown", "desc": "外观、服装、气质（可编辑正文）", "locked_prompt": "30–80 字外观锚描述，每次出图原样拼接"}}
  ],
  "scenes": [
    {{"name": "场景名", "desc": "场景描述", "locked_prompt": "30–80 字场景锚描述"}}
  ]
}}

约束：角色至少 1 个、最多 8 个；场景至少 1 个、最多 8 个；locked_prompt 必须 30–80 字。
"""

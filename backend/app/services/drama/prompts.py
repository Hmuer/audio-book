"""AI 漫剧 · Prompt 与风格/情绪/运镜映射模板（§8.1/§8.3/§8.4）。

五层结构：`OUTLINE_PROMPT` 产出 ①②③④（项目级一次）；`SCRIPT_PROMPT` 每集只出 ⑤
（分场正文 + 逐镜分镜，一次调用）。资产设定不再由 LLM 汇总生成。
"""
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

# 景别枚举（对齐 LibTV scriptText shotSize；顺序=由近到远）
SHOT_SIZES = ("特写", "近景", "中景", "全景", "远景")

# W229：景别操作化锚点（裁切线优先，占高/机位为辅）。
# 只写「景别：中景」时模型会自行放大一档；锚点让「这一镜取到哪里」可判定。
# 中全景是模板/导演常用档位，不入 SHOT_SIZES 枚举（剧本枚举保持不变）。
SHOT_SIZE_ANCHORS = {
    "特写": "画面取头顶到下巴，肩部以下不入画；人脸占画面高度约65%；机位与眼睛齐平或略低",
    "近景": "画面下沿切在胸线，腰部以下不入画；人物占画面高度约60%；机位与视线齐平",
    "中景": "画面下沿切在腰线，膝盖以下不入画；人物占画面高度约50%；平视机位",
    "中全景": "画面下沿切在膝盖，小腿以下不入画；人物占画面高度约60%；机位与腰齐平",
    "全景": (
        "人物头顶到脚底完整入画、脚底不被裁切；人物占画面高度约45%、环境占55%；"
        "机位与腰齐平"
    ),
    "远景": "人物全身入画但只作尺度参照，占画面高度不足25%；环境主导画面",
}

# W229：情绪 → 可见体征（眉/眼/下颌/肩背），不再写「情绪：愤怒」这种形容词。
# `lines.emotion` / `shot.emotion` 的值不变（仍喂 TTS / 视频），这里只决定出图怎么写。
EMOTION_VISIBLE_MAP = {
    "calm": "眉平、目光稳定、下颌放松、肩背松弛",
    "happy": "眉眼舒展、嘴角上扬带笑意、肩背轻快",
    "sad": "眉心微蹙、目光下垂、嘴角下沉、肩背内收",
    "angry": "眉压低、目光收紧、下颌绷紧、肩背发紧",
    "fearful": "瞳孔放大、眉心上提、唇色发白、肩背缩起",
    "surprised": "双眼瞪大、眉高挑、口微张、身体后仰",
    "disgusted": "眉头皱起、鼻翼收紧、嘴角下撇、上身微后撤",
    "tense": "眉间收紧、颈肩僵硬、手指收拢、呼吸变浅",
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

# =====================================================================
# outline：项目级四层（①②③④）
# =====================================================================

OUTLINE_SYSTEM = (
    "你是资深网文/漫剧主编与设定师。你的输出必须严格 JSON，字段完整可执行；"
    "每个字段都要能被下游直接消费（配音、出图、分镜、道具一致性），不是给人读的文章。"
    "不编造用户没有提供的事实；用户指定的题材、集数、时长、创作模式不得改写。"
)

OUTLINE_PROMPT = """你是资深网文/漫剧主编与设定师。请为下面这部剧产出项目级设定：
① 故事大纲、② 人物小传、③ 场景设计、④ 道具设计。

项目信息（用户指定，不得改写）：
- 标题：{title}
- 卖点：{logline}
- 受众：{audience}
- 题材：{genre_major} / {genre_minor}
- 主题：{theme}
- 钩子：{hook}
- 视觉风格：{style}
- 总集数：{episodes_target}（由代码写入，不向你要）
- 单集时长：{duration_target_sec} 秒（由代码写入，不向你要）
- 创作模式：{creation_mode}（{creation_mode_note}，必须原样回填）

主角设定（如有，请并入人物小传）：
{protagonist}
{source_block}{used_names_block}{available_names_block}
输出 JSON 结构（不要输出任何其它文字/注释/markdown）：
{{
  "outline": {{
    "synopsis": "故事简介（≤800 字）",
    "selling_points": ["核心看点1", "核心看点2"],
    "protagonist": "主角一句话（≤80 字）",
    "antagonist_force": "主要阻力一句话（≤80 字）",
    "genre_taste": "题材与口味（≤120 字）",
    "creation_mode": "{creation_mode}",
    "source_note": "来源说明，原创为空"
  }},
  "characters": [
    {{
      "name": "角色名（≤40 字）",
      "role_type": "protagonist|antagonist|supporting|functional",
      "gender": "male|female|unknown",
      "profile": "人物设定（≤300 字）",
      "drama_function": "在本剧的作用（≤120 字）",
      "tags": ["标签（≤12 字）"],
      "speech_style": "语言风格（≤120 字，下游 TTS 表演提示）",
      "speech_flaw": "说话的破绽（≤80 字，如口头禅/结巴/用词习惯）",
      "memory_hook": "设定记忆点（30–80 字，出图一致性锚点，必须具体可画）",
      "arc": "弧光（≤150 字）",
      "under_pressure": "被逼急时怎么做（≤100 字）",
      "addressing_rules": "称呼规则（≤120 字，谁叫谁什么）",
      "first_episode": 1,
      "key_episodes": [1]
    }}
  ],
  "scenes": [
    {{
      "name": "场景名（≤40 字）",
      "scene_type": "interior|exterior",
      "drama_function": "戏剧作用（≤120 字）",
      "action_constraints": "空间对行动的限制（≤150 字，如沙发与电视之间留有通道）",
      "reusable_positions": "可复用动作位置（≤150 字，同一场景不同镜头复用以避免漂移）",
      "locked_prompt": "场景外观锚描述（30–80 字）",
      "first_episode": 1,
      "key_episodes": []
    }}
  ],
  "props": [
    {{
      "name": "道具名（≤40 字）",
      "prop_type": "key|ambience",
      "drama_function": "戏剧作用（≤120 字）",
      "usage_boundary": "使用边界（≤150 字，防止下游滥用，如手机只接收现实约束不能联系外界）",
      "locked_prompt": "道具外观锚描述（30–80 字）",
      "first_episode": 1,
      "key_episodes": []
    }}
  ]
}}

约束：
1. characters 至少 1 个、scenes 至少 1 个、props 可为 0 个；同一项目内角色名、场景名、道具名各自唯一；
2. role_type / scene_type / prop_type / gender / creation_mode 只能取上面列出的枚举值；
3. memory_hook、场景与道具的 locked_prompt 必须 30–80 字，写具体可画的外观；
4. 每层每个字段都要有实质内容，不得留空字符串、空数组或 null；
5. 所有推断内容都是「Agent 判断」，不得声称是用户要求；用户提供的信息逐字保留。
"""


def render_outline_prompt(
    *, title: str, logline: str, audience: str, genre_major: str, genre_minor: str,
    theme: str, hook: str, style: str, episodes_target: int, duration_target_sec: int,
    creation_mode: str, protagonist: str, source_block: str,
    used_names_block: str = "", available_names_block: str = "",
) -> str:
    return OUTLINE_PROMPT.format(
        title=title or "",
        logline=logline or "",
        audience=audience or "男频",
        genre_major=genre_major or "",
        genre_minor=genre_minor or "",
        theme=theme or "",
        hook=hook or "",
        style=style or "2D国漫厚涂",
        episodes_target=episodes_target,
        duration_target_sec=duration_target_sec,
        creation_mode=creation_mode,
        creation_mode_note=(
            "用户提供了原著文本，本剧为改编" if creation_mode == "adaptation"
            else "原创，无原著文本"
        ),
        protagonist=protagonist or "（未提供）",
        source_block=source_block or "",
        used_names_block=used_names_block or "",
        available_names_block=available_names_block or "",
    )


#: W375：库内已用名清单（生成侧注入；禁止重名）
def render_used_names_block(names: list[str]) -> str:
    """把「已用名清单」渲染成提示词块；清单为空返回空串（不加噪音）。"""
    items = []
    seen: set[str] = set()
    for n in names or []:
        text = str(n or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        items.append(text)
    if not items:
        return ""
    return (
        "\n**库内已用名清单（禁止重名，硬约束）**："
        + "、".join(items)
        + "\n新生成的角色名 / 场景名 / 道具名 / 组织宗派名 / 功法称号名，"
        "**一律不得与上面任何一个完全相同**（归一化后去空白标点比较）；"
        "也不要只差一个字或加「小/老/的」凑近似名（如「林晚」→「林小晚」），要换一套字。"
        "重名会被出图前的专名查重闸门判为撞名并拦住出图。\n"
    )


# =====================================================================
# script：每集只出 ⑤（分场正文 + 逐镜分镜，一次调用）
# =====================================================================

SCRIPT_SYSTEM = (
    "你是资深漫剧编剧与分镜导演。你输出必须严格 JSON，字段完整可执行；"
    "台词口语化、有钩子、每 30 秒一个钩子、结尾留钩。"
    "必须使用给定的真实资产 id 引用角色/场景/道具，禁止编造 id 或使用占位数字。"
)

SCRIPT_PROMPT = """你是资深漫剧编剧与分镜导演。请为第 {idx} 集产出：本集元信息 + 分场正文 + 逐镜分镜。

项目级设定（只读，不得改写）：
{outline_block}
{available_names_block}

{context_pack}

可用资产（引用时必须使用这里的真实 id）：
{assets_block}

本集要求：
- 集号：第 {idx} 集
- 目标时长：{duration_sec} 秒，按每 {shot_seconds} 秒一镜推导，镜数约 {shot_count} 个，硬上限 {max_shots} 个（不得少于 6 个）
- **分镜配额（必须照此排，缺一项即不合格）**：
  · 场数 **{scene_count} 个**，每场约 **{scene_seconds} 秒**（15–25 秒，单场不得超过 30 秒），
    {scene_count} 场时长合计**正好 {duration_sec} 秒**；
  · 每场 2 个短镜、单镜 5–15 秒（若总镜数会超过 {max_shots}，改为每场 1 镜）；
  · 取景组合（顺序可按剧情调换，四种必须齐全；场次更多时循环使用）：
    ① static + 全景　② **camera_move 必须写 `push_in`** + 中景　③ static + 近景　④ static + 特写
    （除 ② 之外的其它场 camera_move 一律写 `static`；**整集不得全部 static**）
  · 台词：全集 **{dialogue_min_lines}–{dialogue_max_lines} 句**，每句 **{line_chars_floor}–{line_chars_ceil} 字**
    （合计约 **{dialogue_min_chars}–{dialogue_max_chars} 字**）；
    **句数与字数是两条轴**：只补其中一条不算过——句子数不够就**新增句**，
    **不要靠把已有句子写长凑字数**；字数不够才补现有短句；
    **少于 {dialogue_min_lines} 句或 {dialogue_min_chars} 字即不合格**，必须补台词——
    补的是「信息量与停顿后的关键句」，**不许靠堆轮次补**，也不许把动作写成台词；
    **超过 {dialogue_max_lines} 句或 {dialogue_max_chars} 字同样不合格**——
    优先把同一角色相邻的碎句**并成一句**，再删重复信息，不要继续加句；
    **场次配额**：本集 **{scene_count} 场**；**允许多数场无声**——其中最多 **2 个无声场（0 句）**
    （用动作/反应承载信息），其余场每场 **1–3 句**；**相邻两场不得各 ≥3 句**
    （会挤进同一段变 4 轮）。{scene_count} 场 6 句示例：1,2,0,3 或 2,1,0,2,1；
    7 句示例：2,1,0,3,1；
    同时满足 任意连续 30 秒 **≤ 3 轮**、每镜 ≤ 时长×4.5 字；
    每场至少 1 个短镜完全不写台词（无声镜，用动作/反应说话）
  · {scene_count} 场时长合计**必须正好 {duration_sec} 秒**（差 5 秒以上不合格），
    例如 {duration_sec} 秒可以拆成 {scene_split}；
- 前情摘要：{prev_summary}
- 上集钩子（本集 carry_over 的依据）：{prev_hook}

节奏规则：每 5 秒一个信息点、每 30 秒一个钩子、结尾留钩；台词口语化，单句不超过 40 字。
表演纪律：同一拍只安排一人说话，另一人只给身体反应（点头、皱眉、侧目或停顿）；
打断或齐声只在剧情明确需要时写出，作为例外，不得常规使用。
专名与数值（收窄）：台词避免出现数字+计量单位（如「173cm」「三米」）、长编号、
生僻/方言专名、英文缩写（如「IRM」「AI」），改用口语量级（如「几百块」「好几年」）；
必须保留人物称呼、剧情序数（如「第七次了」）与关键金额（如「三百八十六块」）；
严禁因此禁用人名或删除一切数字。

{source_block}
输出 JSON 结构（不要输出任何其它文字/注释/markdown）：
{{
  "idx": {idx},
  "title": "本集标题（≤60 字）",
  "target_duration_sec": {duration_sec},
  "genre_taste": "本集题材与口味（≤120 字）",
  "beats": ["节拍1（≤120 字，写清谁/因为什么/做了什么/结果）", "节拍2", "节拍3"],
  "atmosphere": "核心氛围（≤80 字）",
  "carry_over": "上集钩子回收（首集为空字符串）",
  "hook": "本集钩子（≤150 字）",
  "asset_refs": {{"character_ids": [1], "scene_ids": [2], "prop_ids": [3]}},
  "synopsis": "剧情梗概（≤300 字）",
  "scenes": [
    {{"scene_no": "{idx}-1", "scene_asset_id": 2, "time": "夜", "characters": [1], "content": "本场发生的事（≤400 字）"}}
  ],
  "shots": [
    {{
      "idx": 1,
      "scene_no": "{idx}-1",
      "scene_desc": "画面描述（供出图，含角色动作与场景）",
      "asset_ids": [1, 3],
      "scene_asset_id": 2,
      "emotion": "calm",
      "camera_move": "push_in",
      "shotSize": "全景",
      "characterAction": "本短镜一个主动作，可含一个微表情",
      "sceneTags": ["金銮殿", "日", "内景"],
      "lightingAndAtmosphere": "同场统一的主光方向、色温与氛围",
      "audioEffects": "至多一个必要音效",
      "duration_sec": 5,
      "lines": [{{"speaker_asset_id": 1, "text": "台词", "emotion": "calm"}}],
      "staging": {{
        "mode": "over_shoulder",
        "focusAssetId": 1,
        "participants": [
          {{"assetId": 1, "screenPosition": "right_middle", "bodyFacing": "left",
            "visibility": "single_clear_face"}},
          {{"assetId": 3, "screenPosition": "left_foreground", "bodyFacing": "right",
            "visibility": "shoulder_back_blurred"}}
        ],
        "continuity": "keep_relative_positions"
      }},
      "eyeline": {{
        "mode": "partner", "fromAssetId": 1, "toAssetId": 3,
        "direction": "screen_left", "faceTurnDegrees": 35,
        "allowedRangeDegrees": [20, 45],
        "cameraPerspective": "observer", "cameraContact": "forbidden",
        "contactSource": "generated", "mouthVisibility": "unobstructed"
      }}
    }}
  ],
  "prev_summary": "本集结尾的前情摘要（供下一集用，≤500 字）"
}}

约束：
1. 本集分 **{scene_count} 个场**（scene_no；每场约 {scene_seconds} 秒，
   **单场不得超过 30 秒**，超过会被强制切段）；各场时长合计必须等于 {duration_sec} 秒。
   各场时长合计必须**精确等于 {duration_sec} 秒（允许 ±2 秒）**：不足或超出都在最后一镜
   加减秒数补齐，宁可让一个镜从 10 秒变 8 秒，也不要整集写成 {duration_sec}±5 秒以外；
   shots 总数 **6–24 条，单镜 5–15 秒（硬限）**——用「每场 2–3 个短镜」凑出该场时长；
   场是「一次时空连续的事件」，换场必须有新的信息或地点变化，不要靠换场凑数；
2. emotion 只能是 {emotions}；camera_move 只能是 {camera_moves}；
3. asset_ids / scene_asset_id / asset_refs / scenes[].characters 只能使用上面「可用资产」里的真实 id；
   asset_ids 可含角色、场景、道具 id；scene_asset_id 只能是场景 id；
4. 分场 scene_no 格式为「本集号-场序」（如 {idx}-1），本集内唯一且递增；
5. shots[].scene_no 若非空，必须是本集 scenes 里已有的场号；
6. lines 只写角色实际说出的台词（或场景/时间交代的旁白）：**动作、表情、走位、
   敲桌、翻名册、压低声音等一律写进 scene_desc / characterAction，不要写进 lines**；
   旁白 speaker_asset_id=0 只用于「万年前…」这类场景交代，不写角色动作；
   角色台词必须用该角色真实 id；
7. 道具不得越界使用，遵守其 usage_boundary；
8. target_duration_sec 必须等于 {duration_sec}，idx 必须等于 {idx}；
9. 景别（shotSize）只能取 {shot_sizes}，并且**每场的正文里必须写出该场景别**
   （例：「近景：画面下沿切在胸线，人物占画面高度约 60%」）。
   - 景别必须和机位配对：`static` 场按正文取景别（全景/远景/近景/特写都行）；
     `push_in`/`pull_out` 的场会被系统固定成「中景→近景」递进，正文不要再写别的景别；
   - **全集按下面的配额排（合格线，缺一项即不合格）**：
     · {scene_count} 场：① static 全景或远景（交代空间）② static 中景（对话/动作）
       ③ static 近景或特写（情绪/细节道具）④ **恰好 1 场** push_in（其余 static）
       ——场次更多时循环使用这四类组合，但相邻两场不得「同景别 + 同机位」
   - 这样全集自然 ≥3 种景别、机位 ≥2 种；相邻两场不得「同景别 + 同机位」连着排；
   - 取景先后顺序按剧情需要排，不要机械循环「全景→中景→近景」；
10. 每场用 2–3 个短镜凑出该场时长（单镜 5–15 秒）；系统会按场合并成一段连续画面，
    所以同场短镜之间只换取景/动作，不要写跳切、反打或人物位置突变；
    同场内部允许过肩、肩背前景、三分之四侧身，不允许并排正脸摆拍；
    以台词/微表情为主的场用 static，不要为了「结束有情绪」强行推镜；
11. characterAction 每短镜只写一个主动作（可含一个微表情），同场可合并成 2–3 个节拍，
    不堆无意义动作；lightingAndAtmosphere 同场保持同一光向/色温，不逐镜换光；
12. lines 仍是唯一的台词来源，不得在别的字段另写一套台词；
13. staging / eyeline（站位与视线，每镜必填）：
    - 双人/多人对话必须给对视目标，禁止角色无对象地面向观众念台词；
    - 只保留焦点一张清晰人脸（visibility=single_clear_face），其他角色用虚化肩背
      （shoulder_back_blurred）/画外（offscreen）/远景剪影（background_silhouette），
      不得为每人轮流出正脸；
    - 默认 viewer 视角：说话焦点身体 3/4 侧向对象、面部相对镜头光轴 20–45°
      （默认 35°），口部无遮挡、cameraContact=forbidden、cameraPerspective=observer；
      只有剧情明确需要角色 POV 或有意打破第四墙时才可放开镜头接触（见下）；
    - 允许镜头接触（仅两种，必须显式写）：
      intent_pov → cameraPerspective=character_pov、cameraContact=intent_pov、
      toAssetId=镜头所代表的角色、direction=camera、0–15°；
      intent_fourth_wall → cameraPerspective=audience、cameraContact=intent_fourth_wall、
      toAssetId=null、direction=camera、0–15°；
      contactSource 一律写 generated（hitl 只能由人工编辑产生，模型写无效）；
    - staging.mode 只能取 over_shoulder/side_profile/single/action/narration；
      screenPosition 只能取 left_foreground/right_foreground/left_middle/right_middle/
      center_middle/background/offscreen_left/offscreen_right；bodyFacing 只能取
      left/right/camera/away/action_target；visibility 只能取 single_clear_face/
      shoulder_back_blurred/background_silhouette/offscreen/full_body_action；
      continuity 只能是 keep_relative_positions；
    - 单人独白（mode=single）看向道具/动作目标/画外点，不默认看观众，不虚构第二个角色；
    - 纯旁白（所有台词 speaker_asset_id=0）不要求人物口型，不得写「面对观众念旁白」；
    - 对话双方不在同一空间（隔空传音、两地同时发生等）时 staging.mode 写 single，
      对方只以 visibility=offscreen 的画外声音参与，不得同框过肩或给第二张正脸；
    - staging/eyeline 只能引用上面「可用资产」里的真实 id，不能新增对话角色。
14. 台词预算（W347 上限 + W366 下限，硬约束）：台词只用来交代「必须说出口」的信息；
    能用动作、表情、环境变化或画外声表达的，一律不写台词。这一集是**画面叙事**，
    不是口播拼接——**但也不许几乎没人说话**（4 句/全集这种「过度收敛」同样不合格）。
    - **本集台词量必须落在区间内**：{dialogue_min_lines}–{dialogue_max_lines} 句，
      每句 {line_chars_floor}–{line_chars_ceil} 字，合计约 {dialogue_min_chars}–{dialogue_max_chars} 字。
      **少于 {dialogue_min_lines} 句或 {dialogue_min_chars} 字视为不合格**，必须补台词：
      补的是「信息量与停顿后的关键句」（条件、威胁、心事、反转），
      **不许靠堆轮次补**，也不许把动作、走位写进台词。
    - **句数 × 字数两轴**：句数够但字数少 → 补现有短句；字数够但句数少 → **只新增句、
      不得加长已有句子**；都少 → 都补。只补一条不算过。
    - 上限（同时必须满足）：每 90 秒 ≤ 8 句台词；每 30 秒 ≤ 3 轮（一问一答算 2 轮；
      同一个人连续说算 1 轮）；**最多 2 个无声场（0 句），其余场每场 1–3 句，
      相邻两场不得各 ≥3 句**（例：2,1,0,3,1；相邻各 3 句会挤成 4 轮）。
      **超过 {dialogue_max_lines} 句或 {dialogue_max_chars} 字同样视为不合格**
      （要**并句/删句**：优先把同一角色相邻的碎句并成一句，再删重复信息，不要加句）；
      **场次配额违规即不合格**（无声场 >2 个、某场 >3 句、相邻两场各 ≥3 句）——
      把挤在相邻两场的一句挪到无声场，不要新增台词、不要新增场次。
    - **句数不够时优先「拆句」而不是「新增句」**：把已有的长句（≥18 字、含标点）
      按标点拆成两句（同一个人连续说，仍算 1 轮，不增加轮次占位）；只有在确认
      本窗口还有轮次空间时才新增一句。
      轮次要按场分布，不要在同一场里堆连续问答；**任意连续 30 秒内最多 3 轮**，
      两句台词之间至少隔 1 个无声镜（或 ≥8 秒），不要连着排对话。
    - 单句字数 ≤ min(40 字, 4.5 × 该镜 duration_sec)。
    - **允许多数镜头无声**：每个无声镜都必须有事发生（动作、表情反应、环境变化、
      道具特写），禁止「对着空气发呆」的空镜。但**无声镜 ≠ 少信息**：动作/反应承载
      画面信息，台词承载「必须听见」的信息；**整集台词总量仍必须达到上面的下限**。
    - 第 1 个镜头的前 3 秒必须有冲突、异常或信息点，不得用来交代背景。
    - 每集至少 1 个「不说话但推进剧情」的镜头（用画面叙事，不许全靠台词交代）。
15. 一镜只写一个空间（`scene_asset_id` 指向的那个场景）：`scene_desc` 不得出现第二个地点；
    剧情确实跨空间时必须拆成两镜、各给 `scene_asset_id`，不得用「画外/与此同时」把两地塞进一镜。
16. `asset_ids` 只列本镜画面内实际可见的角色与道具（场景一律写 `scene_asset_id`）；
    画外角色/地点不得写进 `asset_ids`（否则会被当成入画角色并进参考图），
    只能在 `scene_desc` 里以「画外音：…」「声音从X传来」这类画外表述出现。
17. `scene_desc` 里提到的场景必须就是 `scene_asset_id` 那个场景（名称一致），不得写别的场景名。
18. 动机与因果（硬约束）：beats 的每一拍必须写清「谁、因为什么、做了什么、结果如何」，
    单拍不超过 120 字；写不下就**拆成相邻两拍**（前拍动机+行为、后拍结果+钩子），
    不得为了压字数删掉动机或因果；
    首次出现的金手指/道具/商业行为/关键动作，必须写出**合乎人设与处境**的动机（调查、试探、
    旧案、还债、救人、炫富试探等），并让观众能从本集信息里理解；禁止无铺垫的奇观设定。
    反例（不成立）：便利店夜班场景里，陌生客人直接说「我要买下这条街」而没有任何动机；
    正确做法：先给出动机（如他奉命查这家店的旧账，买店只是接近手段），再落行为与台词。
19. 台词必须服务于本拍动机：不要用「黑卡/买下整条街/一个亿」这类奇观词替代动机铺垫；
    同一拍只保留一句能推动冲突的台词，其余写成动作或反应。
"""


# =====================================================================
# 三层大纲：卷纲 / 集纲 / 事实抽取（W66 阶段 1）
# =====================================================================

VOLUME_SYSTEM = (
    "你是资深网文/漫剧主编。只输出严格 JSON；卷纲必须能约束后续每一集的推进，"
    "不得改写用户给定的总集数、时长与题材。"
)

VOLUME_PROMPT = """你是资深网文/漫剧主编。请为下面这部剧生成第 {seq} 卷的卷纲，并给出后续卷的卷索引。

项目总纲（硬约束，不得改写）：
{outline_block}
{available_names_block}

已生成卷纲（避免重复，保持递进）：
{volumes_block}

本卷信息：
- 卷号：第 {seq} 卷
- 覆盖集数：第 {first_ep}–{last_ep} 集，共 {count} 集
- 全书总卷数：{total_volumes}（供你把握节奏与终局方向）

输出 JSON 结构（不要输出其它文字）：
{{
  "seq": {seq},
  "title": "本卷标题（≤60 字）",
  "summary": "本卷卷纲（≤1200 字：本卷核心矛盾、阶段目标、关键转折、卷末钩子）",
  "index": [{{"seq": {seq_next}, "title": "下一卷标题，最多再给 {index_n} 条"}}]
}}

约束：
1. 卷纲必须承接已生成卷的结尾，并为下一卷留钩；
2. 覆盖集数内完成一个相对完整的阶段弧，不得提前透支终局；
3. index 只给后续卷的单行标题，不要编造具体剧情。
"""

EPISODE_OUTLINE_SYSTEM = (
    "你是资深漫剧编剧。只输出严格 JSON；每集集纲要能直接驱动分镜剧本，"
    "集与集之间钩子相接、事实自洽。"
)

EPISODE_OUTLINE_PROMPT = """你是资深漫剧编剧。请为第 {seq} 卷（第 {first_ep}–{last_ep} 集）生成逐集纲。

项目总纲（硬约束，不得改写）：
{outline_block}
{available_names_block}

本卷卷纲：
{volume_summary}

已出场角色（只能使用这些名字）：
{characters_block}

上一卷末状态（承接，不得矛盾）：
{prev_state}

输出 JSON 结构（不要输出其它文字）：
{{
  "volume_seq": {seq},
  "episodes": [
    {{
      "idx": {first_ep},
      "logline": "本集一句话主线（≤200 字）",
      "conflict": "本集核心冲突与升级（≤400 字）",
      "key_events": ["关键事件1", "关键事件2"],
      "closing_hook": "本集结尾钩子（≤300 字）",
      "characters": ["本集出场角色名"]
    }}
  ]
}}

约束：
1. 必须为第 {first_ep}–{last_ep} 每一集各输出一条，idx 连续不重复；
2. 集间钩子相接：上一集 closing_hook 要在下一集被推进或回收；
3. 不得新增未出场且不在角色名单里的角色名；
4. 本卷集数 {count} 集，不得多写或少写；
5. 动机与因果（硬约束）：key_events 每一项都要带前因或动机（谁、因为什么、做了什么）；
   首次出现的金手指/道具/商业行为必须写出合乎人设与处境的动机，禁止无铺垫的奇观设定。

【字段类型硬约束（违反会导致整批作废）】
- key_events 必须是**中文字符串数组**，每项是一句完整的事件描述（15–60 字）；
- characters 必须是**角色名字符串数组**，每个名字来自上面的角色名单；
- 禁止用数字/序号代替：不要输出 "key_events": [0, 1, 2]，
  也不要输出 "characters": [0, 1] 或 "characters": [72, 73]；
- 反例（会失败）：{{"key_events": [0, 1, 2], "characters": [0, 1]}}
- 正例：{{"key_events": ["凌晨3:17护士站座机响起", "三号床患者心脏骤停"], "characters": ["沈默", "陈国栋"]}}
"""

FACT_SYSTEM = (
    "你是漫剧连续性校对员。只输出严格 JSON；事实要粗粒度、可跨集复用，"
    "不逐句摘抄，不编造剧本没有的信息。"
)

FACT_PROMPT = """请从本集剧本中抽取 20–40 条粗粒度事实，并给出本集结束时的状态快照。

已有事实库（当前值；本集若变化请给出新值，未变化不要重复输出）：
{facts_block}

本集剧本（节选）：
{script_block}

输出 JSON 结构（不要输出其它文字）：
{{
  "facts": [
    {{"fact_key": "character:角色名:状态", "fact_value": "当前值（≤800 字）",
      "fact_type": "character|relation|prop|timeline|foreshadow|location"}}
  ],
  "continuity_state": {{
    "characters": [{{"name": "角色名", "state": "本集结束时的状态/位置/伤势"}}],
    "location": "本集结束时主要人物所在位置",
    "open_foreshadows": ["尚未回收的伏笔"]
  }}
}}

约束：
1. 事实 20–40 条，粗粒度；fact_key 用「类型:主体:属性」格式，稳定可复用；
2. 只写本集明确发生/确认的事实，不推测；
3. 状态快照以本集结尾为准，供下一集直接承接。
"""

"""「灵感」打分 / 提炼 / 标签 Prompt 模板。

W248 起提示词只喂「需求格画像」与封闭词表标签，不含任何书名/简介/链接。
"""
from __future__ import annotations

import json

from .cliche_names import render_cliche_block
from .constants import NOVEL_GENRES
from ..naming.placeholders import KIND_LABELS, ROLES_BY_KIND


def render_slot_roles() -> str:
    """10 类占位符的 kind 标签 + role 允许值（注入提炼 prompt，约束 name_slots）。"""
    return "；".join(
        f"{kind}（{KIND_LABELS.get(kind, kind)}）：{'/'.join(roles)}"
        for kind, roles in ROLES_BY_KIND.items()
    )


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


# ---------------------------------------------------------------------------
# W248 A2：爽点标签批分类器（**唯一**允许读标题+简介的 LLM 调用）
# ---------------------------------------------------------------------------

TAG_SYSTEM = (
    "你是短剧/网文爽点标注器。只从给定封闭词表里选标签，"
    "不得输出任何书名、作者名、人物名或自造词；标签只描述爽点类型，不复述标题。"
)

TAG_PROMPT = """下面是同一批选题信号（id + 标题 + 简介）。请为每条选择 0–3 个**爽点标签**。

封闭词表（只能从这里选，不许自造、不许改写）：
{tag_vocab}

硬性要求：
1. 标签必须逐字来自上面的词表；每条 0–3 个，按主要程度排序；
2. 禁止把书名、作者名、人物名、平台名当标签；
3. 判断只看「读者爽点/故事引擎」，不要复述标题用词；
4. 没有明显爽点的条目返回空数组。

严格只输出 JSON（不要其它文字）：
{{"items": [{{"id": "s0_ab12cd34", "tags": ["逆袭", "系统"]}}]}}

信号：
{signals_json}
"""


# ---------------------------------------------------------------------------
# W248 A4：按需求格打分（没有标题可打，只打格子）
# ---------------------------------------------------------------------------

CELL_SCORE_SYSTEM = (
    "你是资深网文/漫剧主编，评估「题材×爽点×受众×渠道」需求格的可开发价值。"
    "只看给出的需求画像与统计量，不得臆造具体作品或数据。"
)

CELL_SCORE_PROMPT = """你是资深网文/漫剧主编。下面是采集信号聚合出的需求格（每个格子含题材、爽点标签、
受众、渠道、故事引擎、条目数、来源数、热度分位、上新占比、月票总和、搜索词）。

请逐格给出四个 0–100 整数分与一句话理由：

- heat 热度：热度分位、月票/榜单位置、来源数反映的需求强度；
- gap 供给缺口：该格子同类供给少、需求未被满足的程度；
- competition 竞争度：该方向已有多拥挤（越高越红海，是反向指标）；
- feasibility 可执行性：与个人产能/画风/成本（中小体量、单人自用）的匹配度。

评分标准：
- 只依据格子里的统计量与题材/爽点语义判断，**没有书名可参考**，不要臆造作品；
- 条目数少（≤2）、热度分位为 0（无榜单名次）的格子，heat 不超过 60；
- 禁止编造具体数据（播放量/订阅数），格子里没有的数字不许出现在理由里。

严格只输出 JSON：
{{"items": [{{"id": "c_ab12cd34", "heat": 88, "gap": 79, "competition": 62, "feasibility": 90, "reason": "一句话理由"}}]}}

需求格：
{cells_json}
"""


DISTILL_SYSTEM = (
    "你是资深网文/漫剧主编，擅长从公开榜单信号里提炼可执行的选题卡。"
    "输入只有需求格画像（题材/爽点/受众/渠道/统计量），没有任何书名或简介；"
    "输出必须是严格 JSON，字段完整可执行，不得编造输入里没有的事实。"
)

DISTILL_PROMPT = """你是资深网文/漫剧主编。请根据下面一个「需求格画像」（题材、爽点标签、受众、渠道、
故事引擎、条目数、来源数、热度分位、上新占比、月票总和、搜索词），提炼出一条完整的灵感选题卡。

硬性要求：
1. 输入**没有书名/简介/链接**，你只能依据需求格画像做原创选题；source_ids 由系统回填，可留空；
   每个关键判断必须能追溯到格子里的题材/爽点/受众/统计量，不得编造具体作品或数据；
2. 不得编造具体数据（如"播放量 3 亿"），除非信号明确写出；
3. 不得连续复制来源原文超过 30 字；
4. audience 只能是 "male" 或 "female"；recommended_type 只能是 "drama" 或 "novel"；
5. genre_major 必须从以下题材库选择；genre_minor 必须严格是该一级题材对应的细分之一，
   不得自造措辞（例如「年代种田」的细分只能是「年代文、种田文、六零七零、知青、乡村生活」）：
{genre_map}
6. **顶层 theme 与 novel_payload.theme 是两个不同字段，含义与长度都不同，不要混**：
   - 顶层 theme = **核心情绪价值**，一句话、**≤40 字**（如「至亲背叛后的隐忍反杀」）；不以「被」字
     起手，不写「被…后」「被…那日」这类公式，也不写「逆袭/打脸/走上人生巅峰/人生赢家」这类空泛口号；
   - novel_payload.theme = **小说主题正文**，必须 **300–800 字**、可直接当小说正文开头的完整段落，
     必须是**开头正文**而不是梗概：写出具体场景、人物动作，并含**至少 1 组用「」或“”包住的对白**，
     停在当下的冲突或悬疑上；**绝不允许写成一句话或一个短语**，也不允许写成剧情概要+金句总结；
   - novel_payload.target_chapters 与 words_per_chapter **必须按题材篇幅与叙事密度推断**（长线权谋/成长/种田 100–400 章，快节奏爽文/都市 40–120 章，短篇脑洞 12–40 章；单章 1800–4000 字，节奏越快偏短），禁止沿用任何"常见默认值"；novel_payload.genre/subgenre 与题材一致、audience 与公共字段一致；
7. drama_payload 必须**依据本次需求格画像推断**，禁止挑"最稳妥的常见值"：
   - episodes_target（5–200 的整数）：按题材叙事容量与爽点密度推——快节奏复仇/打脸体 20–60 集；长线权谋/成长/种田 60–120 集；单点奇观/设定流/悬疑单元 10–20 集；
   - duration_target_sec（30–600 的整数）：按投放平台与受众推——竖屏通勤短剧 60–120 秒；下沉爽剧 90–180 秒；横屏/剧场向 180–300 秒；
   - style：按题材与受众推——古装权谋→写实电影质感或水墨，玄幻/仙侠→2D国漫厚涂或赛璐璐，都市/职场→写实生活，悬疑/刑侦→冷调写实，言情→柔光唯美；**不要一律填 2D国漫厚涂**；
   - aspect_ratio：**固定 9:16（竖屏短剧是产品形态，不要推断、不要给别的画幅）**；
   - visual_refs：写具体可执行的画面元素，**至少覆盖 3 类**（场景 / 光源 / 服化道 / 色彩 / 镜头质感）；
     20–400 字，不写套话；至少一处写出具体的场景地名或器物；
   - platform_advice / monetization_advice 与上述推断自洽（不要一边说横屏一边按竖屏写）；
8. inference_notes **必填**：逐行写 episodes_target、duration_target_sec、style 的推断依据（以及 novel 的章数/单章字数），必须引用画像里的具体线索（题材、爽点、受众、渠道、热度分位、上新比例、来源数），不要写"综合判断"这类空话；画幅固定 9:16 无需推断；另写一行 story_arc 各阶段的集数切分依据（各段为什么各占这么多集、合计 = episodes_target）；
  9. scores 含 heat/competition/gap/feasibility 四个 0–100 分与 total（total = round(0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility)）；
 10. protagonist_json 含 identity/desire/obstacle/golden_finger 四要素，逐字段按下面标准写：
    - identity：职业/身份 + 年资 + 一个可看见的细节，**12–80 字**；**不得以「{{{{P1}}}}——」这种占位符加破折号的写法起手**，写成「在…做了…年的{{{{P1}}}}，…」；
    - desire：具体目标 + 期限 + 做不成的代价，**12–80 字**（不要写「想变强」这类空目标）；
    - obstacle：压迫方的具体手段（谁、用什么办法、为什么现在动手），**12–80 字**；
    - golden_finger：能力/手艺的规则、边界与使用代价，**20–100 字**（不要写成万能外挂）；
    - 同一件事的年资/期限/时长全卡必须一致：identity 说他做了八年，就别在 golden_finger 里写十年；
      规模数字也要自洽：正文提到的集数/章数不得超过 episodes_target / target_chapters；
 11. **所有自造专名必须原创、具体、贴合本次题材**（人名 / 宗门组织 / 地名 / 功法宝物 /
    公司产品名都算）。**禁止**使用下列「AI 惯用名」，也禁止换前缀继续套同一个模板：
{cliche_block}
    - 取字方法：从**职业、地域、器物、方言、行业黑话**里取字——人物名从工种/籍贯/器物/方言词
      取字，组织名从当地旧称/行业行话取字，功法宝物名从具体器物与动作里拆字；
      不要凑「青/玄/天/云/霄/辰/轩/凡/婉/雪」这类万能字；主角名要像一个真人名字（有姓有名、
      不堆复姓）；名字要贴合题材年代与地域，不要用与设定时代错位的词；
    - 同一张卡里的人名/组织名必须前后一致，同一角色不要出现两个名字；
    - 输出前逐字自检：清单与模板里出现任何一项都必须换掉，换成贴合本格题材的自造名。
 12. **所有具名实体一律用占位符，不写实名**：人名 / 宗门 / 组织 / 宠物 / 妖兽 / 地名 /
     功法 / 法宝 / 称号 / 书名全部写成 ASCII 双花括号占位符 `{{{{KINDn}}}}`，同类从 1 编号
     （n ≤ 99）。KIND 只能是：P（人名）、SECT（宗门/门派）、ORG（组织/公司）、PET（宠物）、
     BEAST（妖兽/怪兽）、PLACE（地名）、SKILL（功法/技能）、ITEM（法宝/道具）、
     TITLE（称号）、WORK（书名/剧名）。
     - logline / theme / hook / rhythm / protagonist_json / novel_payload.theme /
       drama_payload.visual_refs / platform_advice / monetization_advice / inference_notes
       等所有自由文本里出现具名实体，一律写 `{{{{...}}}}`，不得写任何人名、宗门名、地名等实名
       （第 11 条的禁词表同样适用于任何残留的实名文本）；
     - 同一实体全卡复用同一占位符（男主始终 {{{{P1}}}}，他的宗门始终 {{{{SECT1}}}}）；
     - `title` 是「工作标题」：**零占位符**、不得含人名/宗门/书名号《》，只写主题短语
       （如「至亲背叛后的隐忍反杀」）；需要书名时在正文用 {{{{WORK1}}}}，由起名阶段再选；
     - **占位符密度**：全卡占位符总数 **≤24 个**；同一句最多 2 个；两个占位符之间必须有正文
       （至少 6 个汉字，或一个连接词/介词——写成「{{{{P1}}}}在{{{{PLACE1}}}}里…」也算合规），
       但**两个占位符直接挨着是硬性违规**；只给 2–3 个关键实体起名，其余用「他/她/掌柜/宗主/管事」等称谓；
     - 必须输出 `name_slots` 数组，每个被正文引用的占位符对应一条：
       {{"slot":"P1","kind":"P","role":"protagonist","gender":"female","era":"ancient",
         "tone":["清冷"],"count":1}}。字段仅限 slot/kind/role/gender/era/tone/count：
       slot 前缀必须与 kind 一致；role 必须是该 kind 的允许值（见下）；
       gender ∈ male/female/unknown（可 null）；era ∈ modern/ancient/xianxia（可 null）；
       tone 为 1–3 个气质词数组；count 为 ≥1 整数；
     - name_slots 里的每个 slot 必须至少被正文引用一次；正文引用的每个槽位也必须在
       name_slots 中声明。无具名实体时 name_slots 输出空数组 []；
     - role 允许值：{slot_roles}。
 13. **标题（工作标题）必须有吸引力、且标题承诺必须有支撑**：**6–20 字**，零占位符，
     不含人名/宗门名/书名号《》：
     - 吸引力 = 具体处境 + 主角要达成的目标/反差，或一个可验证的悬念（物件/期限/一句对白）；
       例：把「账本」写进标题、把「期限」写进标题、把「被顶替的位置」写进标题；
     - 标题承诺的内容必须在本卡的 logline / golden_finger / hook / story_arc 里找得到依据，
       标题与正文不能各说各的；
     - **禁止标题党**：不得用「震惊/史上/全网/第一/最/惊天/封神/看哭/跪了/不敢信/想不到」这类夸张词，
       不得用「！」和连续省略号；默认不用「被X的Y」「被X那日」句式；
     - 标题尺度必须与 episodes_target 匹配：一个当场就能了结的小事件，不要标成 40 集以上的长线；
 14. **story_arc 长线目标（必填，5 键对象）**：
     - endgame_goal：终局要拿到的结果，必须是比首段目标更高一级的场合或裁决（大典/审计/名册/
       终审这类），不能把首段目标换个说法当终局；
     - stakes：失败会失去什么，具体到人/资格/生计；
     - stages：**3–5 段**，每段 5 键 `{{"range": "1-8", "goal": …, "opponent_move": …, "cost": …, "turn": …}}`；
       range 必须从 1 开始、首尾无缝衔接、不重叠、**合计等于 episodes_target**（末段结束 = 集数）；
       每段 goal / opponent_move / cost / turn 都必须具体，且**互相不重复**——每段是对手的一次升级，
       不是同一招重复四遍；20 集以上每段至少 3 集，12–19 集每段至少 2 集，12 集以下每段至少 1 集；
     - escalation：从首段到终局的升级链（对手一次比一次强在哪里）；
     - why_this_length：解释**为什么需要这么多集、折合多少章**（逐段说明各占多少集；
       直接写「共 36 集、约 180 章」这类**中文读者语言**，**不得写 episodes_target /
       target_chapters 这类字段名**——这些是内部键名，写进正文会被判内部元语言）；
     - rhythm（**必填，不得留空**）必须按 stages 逐段写「第1–8集：…；第9–20集：…」，
       **至少 3 段**，20–160 字，区间与 story_arc 各阶段一一对应；缺这一段整张卡会被拒收；
 15. **读者可见正文一律遵守下列口径**：
     - 纯文本，**禁止任何 HTML 标签**（如 <a>/<b>/<br>，一个都不能有）；
     - **禁止内部元语言**：不得出现 snake_case 键名、也不得出现「在榜样本/同形态中位/top20/
       换手率/反证条件/需求格/热度分位/上新占比/来源数/条目数/月票总和/统计口径」这类统计词；
       统计依据只写进 inference_notes（内部字段，不展示给读者）；
     - 禁止空泛口号（逆袭/打脸/走上人生巅峰/人生赢家/所有人刮目相看），用具体动作与代价替代；
     - 禁止模板句式：theme/logline/hook 不以「被…」或「被…后/那日/那夜/那天」起手；
       hook **不以「前3秒/前三秒/开场3秒/开头3秒」起手**，直接写现场的声音、动作或一句对白；
       正文不写「每N集一次」这类机械重复；
     - 连续同开头：theme 的前 6 个汉字、hook 的前 8 个汉字，不得与下方清单里已用过的开头相同
       （本轮已指定口吻与开头类型，换角度而不是换形容词）；
 16. **反重复（W441）**：下方「近 7 天已用过的母题」清单是最近已经产出的灵感
    （标题 + 卖点 + 主角职业 + 能力来源 + 反派结构 + 收尾套路）。新卡必须在
    「主角职业 / 能力来源 / 反派结构 / 核心冲突 / 结局走向」这 5 项里**至少 4 项
    与清单每一条都不同**——同一套路换个说法（同一种"偏门感知"、同一类压迫方、
    同一个收尾仪式）也算相同；标题、卖点、人物设定措辞都不得照抄清单，也不得只换
    同义词或形容词。清单里已经有过的题材倾向，本轮优先换题材/换受众/换形态。

## 近 7 天已用过的母题（已用过，禁止重复）
{avoid_block}
## 本轮的风格与轮换（口吻/标题形态/开头类型已指定，必须照此写）
{style_block}
{genre_pref}
{target_block}

严格只输出 JSON，不要输出任何其它文字/注释/markdown。

下面 JSON 只是**格式示意**：其中 scale / 章数字数 / 风格 / 画幅 / 集数 / 时长的取值都是**占位符**
（形如「<…>」或明显不合理的古怪值），**禁止照抄**——必须按本次需求格画像重新推断后填真实值。

JSON 结构：
{{
  "title": "工作标题（具体处境+目标或可验证悬念，零占位符，不含人名/宗门/书名号，6-20 字）",
  "logline": "{{{{P1}}}}在……为了……必须在……之前……（一句话卖点，30-90 字；具名实体一律占位符）",
  "recommended_type": "drama",
  "audience": "male",
  "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
  "genre_major": "玄幻",
  "genre_minor": "东方玄幻",
  "theme": "至亲背叛后的隐忍反杀（一句话核心情绪价值，≤40 字，不以「被」起手）",
  "hook": "<20-60 字的当下画面：一个声音/一个动作/一句对白，不以「前3秒」起手，具名实体用占位符>",
  "protagonist_json": {{"identity": "在{{{{PLACE1}}}}做了……年的{{{{P1}}}}，<一个可看见的细节>（12-80 字，不以「{{{{P1}}}}——」起手）", "desire": "<具体目标+期限+做不成的代价，12-80 字>", "obstacle": "<压迫方的具体手段，12-80 字>", "golden_finger": "<能力/手艺的规则、边界与代价，20-100 字>"}},
  "name_slots": [{{"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female", "era": "ancient", "tone": ["清冷"], "count": 1}}, {{"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction", "gender": null, "era": "ancient", "tone": ["邪道"], "count": 1}}],
  "story_arc": {{"endgame_goal": "<终局要拿到的结果：比首段目标更高一级的场合/裁决>", "stakes": "<失败会失去什么：具体到人/资格/生计>", "stages": [{{"range": "1-8", "goal": "<本段目标>", "opponent_move": "<对手本段手段>", "cost": "<本段代价>", "turn": "<阶段末转折>"}}, {{"range": "9-16", "goal": "<…>", "opponent_move": "<…>", "cost": "<…>", "turn": "<…>"}}, {{"range": "17-24", "goal": "<…>", "opponent_move": "<…>", "cost": "<…>", "turn": "<…>"}}], "escalation": "<从首段到终局的升级链：对手一次比一次强在哪>", "why_this_length": "<逐段各占多少集、合计=集数、折合多少章；必须写出集数与章数的具体数字>"}},
  "rhythm": "第1-8集：…；第9-16集：…；第17-24集：…（逐段对应 story_arc 各阶段，至少 3 段，20-160 字）",
  "platform_advice": "平台建议（具名实体用占位符，不写统计词）",
  "monetization_advice": "变现建议",
  "scale_json": {{"episodes": "<按叙事容量推断>", "duration_sec": "<按平台受众推断>"}},
  "novel_payload": {{"audience": "male", "genre": "玄幻", "subgenre": "东方玄幻", "theme": "<300-800 字小说主题正文，不是一句话>", "notes": "", "target_chapters": "<按题材篇幅推断>", "words_per_chapter": "<按叙事密度推断>"}},
  "drama_payload": {{"style": "<按题材受众推断：写实电影质感/水墨/2D国漫厚涂/赛璐璐/写实生活/冷调写实>", "episodes_target": "<按叙事容量推断>", "duration_target_sec": "<按平台受众推断>", "aspect_ratio": "9:16", "visual_refs": "<≥3 类画面元素：场景（可写 {{{{PLACE1}}}}）/光源/服化道/色彩/镜头质感，20-400 字>"}},
  "inference_notes": "episodes_target：…；duration_target_sec：…；style：…；story_arc 阶段切分：…（逐项引用画像线索；画幅固定 9:16 无需推断）",
  "scores": {{"heat": 88, "competition": 62, "gap": 79, "feasibility": 90, "total": 76}},
  "source_ids": []
}}

需求格画像：
{cell_json}
"""


def render_genre_map() -> str:
    """「一级题材 → 合法细分」紧凑文本，写进提炼 prompt 约束 LLM 措辞。"""
    return "\n".join(
        f"{major}：{'、'.join(subs)}" for major, subs in NOVEL_GENRES.items()
    )


def render_score_prompt(signals: list[dict]) -> str:
    """渲染旧逐条打分 prompt。signals 为已序列化的信号字典列表。"""
    return SCORE_PROMPT.format(signals_json=json.dumps(signals, ensure_ascii=False))


def render_tag_prompt(signals: list[dict], tag_vocab: tuple[str, ...]) -> str:
    """渲染爽点批分类器 prompt。signals 只允许含 id/title/excerpt。"""
    return TAG_PROMPT.format(
        tag_vocab="、".join(tag_vocab),
        signals_json=json.dumps(signals, ensure_ascii=False),
    )


def render_cell_score_prompt(cells: list[dict]) -> str:
    """渲染需求格打分 prompt。cells 为 `DemandCell.to_view()` 的结果。"""
    return CELL_SCORE_PROMPT.format(cells_json=json.dumps(cells, ensure_ascii=False))


def render_distill_prompt(
    cell: dict,
    *,
    genre_pref: str = "",
    genre_map: str = "",
    target_block: str = "",
    cliche_block: str = "",
    slot_roles: str = "",
    avoid_block: str = "",
    style_block: str = "",
) -> str:
    """渲染提炼 prompt。cell 为 `DemandCell.to_view()`（无标题/摘录/链接）。

    W327：`target_block` 是「目标需求格」段落（`cells_target.render_target_block`），
    只含形态/题材/三信号/反证条件，同样不含任何作品信息；空串 = 原画像路径。

    W388：`cliche_block` 是禁词清单（`cliche_names.render_cliche_block`）。默认空串
    时自动渲染，保证既有调用点（在线校验、测试、基线 prompt）口径一致。

    W441：`avoid_block` 是「近 7 天已用过的母题」清单
    （`diversity.render_used_block`，只含我们自己已产出条目的字段，不含采集信号）。
    空串（默认/基线 prompt）→ 渲染「（近 7 天暂无已用母题）」，保证反重复要求
    始终出现在 prompt 里，同时不改变无历史时的既有行为。

    W452：`style_block` 是「本轮风格与轮换」清单（`diversity.render_style_block`），
    紧跟在 avoid_block 之后：本轮指定的叙事口吻 / 标题形态 / 开头类型，以及近 7 天
    已用过的标题与开头（防模板化）。空串（默认/基线 prompt）→ 渲染
    「（本轮未指定风格轮换。）」，同样保证段落常在且默认行为不变。
    """
    return DISTILL_PROMPT.format(
        genre_map=genre_map or render_genre_map(),
        genre_pref=genre_pref,
        target_block=target_block,
        cliche_block=cliche_block or render_cliche_block(),
        slot_roles=slot_roles or render_slot_roles(),
        avoid_block=(avoid_block or "").strip() or "（近 7 天暂无已用母题。）",
        style_block=(style_block or "").strip() or "（本轮未指定风格轮换。）",
        cell_json=json.dumps(cell, ensure_ascii=False),
    )


# ---------------------------------------------------------------------------
# W441：语义去重闸门（一次轻量判定；与 DISTILL 主调用分开的最小 prompt）
# ---------------------------------------------------------------------------

MOTIF_JUDGE_SYSTEM = (
    "你是选题去重的审核员：只判断两条选题卡是不是同一个母题（inner 套路），"
    "不看文笔、不看题材名。输出必须是严格 JSON。"
)

MOTIF_JUDGE_PROMPT = """判断「新卡」与「近 7 天已用过」清单里是否存在**同一个母题**。

「同一母题」= 同一个故事骨架，必须**同时**满足下面两条：
1. 主角的**破局方式**实质相同（能力来源/凭什么叫板，职业与手段构成的同一套解法）；
2. 压迫方结构 或 核心冲突 实质相同（谁在压他、为哪件事对抗）。

只有通用套路相同、破局方式不同的，**不算**同母题，判 same_motif=false：
- 通用收尾仪式（当众举证、听证、庭审、直播打脸、公开清算、登顶称尊）本身不构成同母题；
- 通用的反派桶（机构/公司/主管部门）与通用的冲突桶（查旧案、翻案、整顿）也不构成同母题；
- 判典型反例：一个是「能听见金属残留声音的检修工查管线旧案」，一个是「被休的商户女
  拿账本把夫家的账摊开」，两者都查到旧案、都在公开场合收尾，但破局方式完全不同 →
  不同母题（题材、年代、受众不同通常也是这个结论）。

反过来，换了措辞、换了职业名，但**破局手段 + 压迫结构**实质可逐项替换的，判同母题。
判同母题时给出 matched（清单序号，从 1 开始）与 dims（同类维度中文名，只能取
主角职业/能力来源/反派结构/核心冲突/结局走向 之一）。
题材相同、受众相同本身**不算**同母题；只有同一套路才算。

【新卡】
{card_block}

【近 7 天已用过】
{recent_block}

严格只输出 JSON：
{{"same_motif": false, "matched": 0, "dims": [], "reason": "一句话理由"}}
"""


def render_motif_judge_prompt(*, card_block: str, recent_block: str) -> str:
    """渲染语义去重闸门 prompt（输入只含条目自身的结构化摘要，无采集信号）。"""
    return MOTIF_JUDGE_PROMPT.format(
        card_block=card_block or "（无）",
        recent_block=recent_block or "（无）",
    )


# ---------------------------------------------------------------------------
# W452：编辑审校 / 重写 / 复审（每卡最多 3 次调用，最多重写 1 次）
# ---------------------------------------------------------------------------

QA_SYSTEM = (
    "你是网文/漫剧选题的终稿审校，标准严格但克制：只报卡里真实存在的问题，"
    "每条必须给原文片段与具体改法；没有问题就放过，不得为了显得认真而编造问题。"
    "输出必须是严格 JSON，字段只能取约定值。"
)

QA_PROMPT = """下面是一张已通过确定性检查的灵感选题卡，以及本轮指定的风格轮换。请做**终稿审校**：
不重写、不改写，只判断这张卡能不能发。

审校清单（逐项过，只报真实存在的问题）：
1. 逻辑与可信：因果链成立吗；人物动机与能力边界自洽吗；同一件事的年资/期限/时长有没有前后矛盾
   （identity / desire / golden_finger 与 novel 正文要能对上）；正文提到的集数/章数有没有超过
   episodes_target / target_chapters。
2. 文风与套路：有无空泛口号（逆袭/打脸/走上人生巅峰/所有人刮目相看）、内部统计词、
   「前3秒」式开头、「被…后」公式、「{{{{P1}}}}——」式身份句、卡内复用同一开头；
   叙事口吻是否与本轮指定口吻一致；novel 正文是**场景/动作/对白**，还是梗概+金句总结。
3. 标题：吸引力打分 1–5（5 = 具体处境+目标/反差或可验证悬念，一眼想点；3 = 平淡但没错；
   1–2 = 抽象、口号、与正文无关）。**≤2 分、或 title_scope 不是 ok、或标题承诺在卡里找不到支撑，
   都必须进 must_fix**。标题党词（震惊/史上/全网/第一/最/惊天/封神/看哭/跪了/不敢信/想不到）
   与感叹号：直接 must_fix；「被X的Y」既视感：写进 should_fix 即可（除非整张卡只有这一个卖点）。
4. 长线目标：story_arc 的终局是不是真终局（比首段高一级）；阶段是否层层升级；
   每段的对手手段/代价/转折是否真的不同；why_this_length 有没有解释「为什么需要这么多集」。
   一个单点事件标成 40 集以上、或缺少终局/阶段链 → must_fix（category=longline）。
5. 每条 must_fix 必须带 field（字段路径）、quote（卡里原文片段，≤30 字）、problem（问题）、
   fix（具体改法）。给不出原文片段的问题不要报 must_fix，写进 should_fix。
6. should_fix 只是建议、不拦截；没有问题就输出空数组。

字段口径：
- field 只能用这些路径：title / logline / theme / hook / rhythm / protagonist.identity /
  protagonist.desire / protagonist.obstacle / protagonist.golden_finger / novel.theme /
  novel.notes / drama.visual_refs / story_arc.endgame_goal / story_arc.stakes /
  story_arc.escalation / story_arc.why_this_length / story_arc.stages[i].range /
  story_arc.stages[i].goal / story_arc.stages[i].opponent_move / story_arc.stages[i].cost /
  story_arc.stages[i].turn；
- title_support：逐条列出标题的承诺点 claim 与卡内支撑（supported_by 写「字段名 + 原文」）；
  **找不到支撑就把 supported_by 留空**——留空即按无支撑处理；
- title_scope 只能取 ok / single_event_too_long / too_generic / clickbait；
- voice_ok：叙事口吻是否符合本轮指定；novel_opening_ok：novel 开头是不是场景正文。

【本轮风格与轮换】
{style_block}

【选题卡】
{card_block}

【复审时只需复核的既有问题（首审为空）】
{focus_block}

严格只输出 JSON（不要任何其它文字/注释/markdown）：
{{"must_fix": [{{"category": "logic", "field": "…", "quote": "…", "problem": "…", "fix": "…"}}],
 "should_fix": [{{"field": "…", "note": "…"}}],
 "title_attractiveness": 4,
 "title_support": [{{"claim": "…", "supported_by": "logline + 原文", "quote": "…"}}],
 "title_scope": "ok",
 "voice_ok": true,
 "novel_opening_ok": true}}
"""

QA_REWRITE_PROMPT = """下面这张灵感选题卡被判为「必须修改」。请按 must_fix 清单重写这张卡：
**只改被判的问题字段**，其它字段保持原样。

铁律：
1. 只输出**整张卡**的 JSON（键与「原卡」完全一致，含 story_arc 与 name_slots），
   不要输出 diff、不要输出说明文字；
2. 冻结字段一律照抄原值，不要改：recommended_type / audience / genre_major / genre_minor /
   scores / source_ids / name_slots / scale_json / drama_payload.style / episodes_target /
   duration_target_sec / aspect_ratio / novel_payload.target_chapters / words_per_chapter；
3. story_arc 只能改 endgame_goal / stakes / escalation / why_this_length 与各 stage 的
   goal / opponent_move / cost / turn 的**文字**；阶段数量与每段 range 必须与原来完全一致
   （区间已按集数校验过，改数字会让整卡作废）；
4. 占位符契约不变：所有具名实体仍写 {{{{KINDn}}}}，被正文引用的槽位必须在 name_slots 里；
   工作标题零占位符、不含人名/宗门/书名号；
5. 按本轮指定口吻与开头类型重写，不要只换形容词；卡内不要复用同一开头；
6. 改完自己过一遍：数值一致（年资/期限/时长）、正文集数章数不超目标、novel 正文是
   300–800 字场景正文且含对白、story_arc 阶段合计 = episodes_target、
   标题承诺卡里有支撑、标题不用标题党词与感叹号。

【本轮风格与轮换】
{style_block}

【必须修改（must_fix）】
{issues_block}

【原卡】
{card_block}

严格只输出 JSON（键与「原卡」完全一致）。
"""


def render_qa_prompt(
    *, card_block: str, style_block: str, focus_block: str = "",
) -> str:
    """渲染审校 prompt。`focus_block` 非空 = 复审（只复核既有 must_fix）。"""
    return QA_PROMPT.format(
        card_block=card_block or "（无）",
        style_block=style_block or "（本轮未指定风格轮换。）",
        focus_block=(focus_block or "").strip() or "（无，这是首审）",
    )


def render_qa_rewrite_prompt(
    *, card_block: str, issues_block: str, style_block: str,
) -> str:
    """渲染重写 prompt（只改 must_fix 命中字段，冻结字段照抄）。"""
    return QA_REWRITE_PROMPT.format(
        card_block=card_block or "（无）",
        issues_block=issues_block or "（无）",
        style_block=style_block or "（本轮未指定风格轮换。）",
    )

# 漫剧镜头语言设计：短镜导演构思编译为场级长镜

**状态：** 定稿，供后端实现  
**日期：** 2026-12-10  
**适用模式：** `DRAMA_SHOT_MODE=scene`，一场一个 14–30 秒长镜  
**核心约束：** 不把场拆回 4–5 秒短镜；短镜结果只作为导演构思素材，最终始终输出一个连续空间、一条景别路线、一条主动作时间轴。

## 1. 问题与结论

当前场级合并在 `script.py` 中完成，但运镜只取第一个非 `static` 值，情绪取众数；视频提示词又在 `video.py` 固定追加「全景 → 中景 → 近景」。这会让固定表演场也被强行推进，并丢失短镜中的动作、光线和音效信息。

设计结论：

1. 保留现有「短镜剧本 → 合场」流程，但把短镜字段扩展为 LibTV 对齐的导演数据。
2. 在 **script 阶段**增加可选的 LibTV scriptText 导演增强；不得在 `shots.py` 出图时才临时补镜头语言。
3. 用确定性 `compile_scene_language()` 把短镜序列编译成场级指令；不让 LLM 直接决定最终长镜 prompt。
4. `lines_json`、资产 id、场号、场时长、剧情正文始终以现有剧本/DB 为准；GVLM 只能增强视觉与语气，不得改写剧情。
5. GVLM 失败时使用主剧本 LLM 已产出的镜头语言；主剧本也没有时使用旧字段降级。导演增强永远不能使整集失败。

## 2. 现有代码落点

- 场级合并：`backend/app/services/drama/script.py` 的 `MergedShot`、`merge_shots_to_scenes()`、`shots_for_persist()`。
- 当前固定景别句：`backend/app/services/drama/video.py` 的 `build_video_prompt()`，约 101–102 行；实现时删除该固定句，改为消费编译结果。
- 首帧 prompt：`backend/app/services/drama/shots.py` 的 `build_image_prompt()`。
- 剧本 prompt：`backend/app/services/drama/prompts.py` 的 `SCRIPT_PROMPT`。
- 输入校验：`backend/app/services/drama/schemas.py` 的 `ShotSpec`；场景长镜仍使用 `MergedShot`，不要误把 `ShotSpec.duration_sec` 的 15 秒上限套到场上。
- 落库：`script.py:persist_script()`；分镜 HITL：`api/drama_routes.py` 的 `ShotPatch`、`patch_shots()`、`_shot_changed()`。
- 调用顺序：`pipeline.py` 的 script 分支应变为「主剧本生成 → 可选导演增强 → 场级编译/合场 → 落库」。

## 3. 数据契约

### 3.1 `drama_shots` 新增列

逻辑字段名严格沿用 LibTV；Python 属性用项目既有 snake_case，物理列名保留 LibTV 拼写。

| Python 属性 | 物理列 | 类型 | 含义 |
|---|---|---|---|
| `shot_size` | `shotSize` | `VARCHAR(16) NOT NULL DEFAULT ''` | **首帧景别**；只允许 `特写/近景/中景/全景/远景`。场内的后续变化不塞入此列 |
| `character_action` | `characterAction` | `TEXT NOT NULL DEFAULT ''` | 编译后的动作时间轴人读投影，如 `0–4秒：…；4–15秒：…` |
| `scene_tags` | `sceneTags` | `TEXT NOT NULL DEFAULT '[]'` | JSON 字符串数组，如 `["金銮殿","日","内景"]` |
| `lighting_and_atmosphere` | `lightingAndAtmosphere` | `TEXT NOT NULL DEFAULT ''` | 全场唯一光线基调；不含换方向、换色温的跳变 |
| `audio_effects` | `audioEffects` | `TEXT NOT NULL DEFAULT ''` | 编译后的音效 cue 人读投影，含时间点 |
| `shot_language_json` | `shot_language_json` | `TEXT NOT NULL DEFAULT '{}'` | 原始返回、标准化场级结构、来源、告警和复现元数据 |

不新增以下重复列：

- `emotion / camera_move / duration_sec` 已对应 LibTV `emotion / 运镜 / durationSeconds`。
- `lines_json` 是 `dialogue` 的唯一权威来源。
- `asset_ids_json / scene_asset_id` 是 `characters` 的权威来源；GVLM 的 `characters` 只做交叉校验。
- `chain_from_shot_id / image_path` 等承接 `videoReference`，不信任 GVLM 新建引用。
- 最终 `imageGenerationPrompt / videoMotionPrompt` 分别继续落现有 `image_prompt / video_prompt`；原始短镜 prompt 保存在 `shot_language_json.raw`。

### 3.2 `shot_language_json` 结构

必须保存原始结果便于复核，同时把程序实际消费的 `normalized` 与原始响应隔离：

```json
{
  "schemaVersion": 1,
  "requestHash": "sha256:...",
  "source": {
    "provider": "libtv",
    "model": "GVLM 3.1",
    "status": "success|partial|fallback",
    "elapsedMs": 20000,
    "credits": null,
    "fallbackReason": ""
  },
  "raw": {
    "rows": ["LibTV 原始 14 列行，原样保存"]
  },
  "normalized": {
    "shotSizeRoute": [
      {"startSec": 0, "endSec": 4, "shotSize": "全景", "purpose": "建立空间"},
      {"startSec": 4, "endSec": 15, "shotSize": "中景", "purpose": "承接质问"},
      {"startSec": 15, "endSec": 18, "shotSize": "近景", "purpose": "落情绪"}
    ],
    "characterAction": [
      {"startSec": 0, "endSec": 4, "text": "沈砚独立殿中，保持克制"},
      {"startSec": 15, "endSec": 18, "text": "沈砚抬眼直视高台"}
    ],
    "lightingAndAtmosphere": {
      "base": "殿顶丁达尔光与暖金烛火，光向不变",
      "events": []
    },
    "audioEffects": [
      {"startSec": 0, "endSec": 18, "text": "低频弦乐持续"},
      {"startSec": 14, "endSec": 15, "text": "质问落下时大鼓轻击"}
    ],
    "dialogueDelivery": [
      {"lineIndex": 0, "note": "平静、威压；仅作表演提示"}
    ],
    "cameraPlan": {
      "cameraMove": "push_in",
      "phrases": ["全程缓慢推近", "不换机位", "无跳切"]
    }
  },
  "warnings": []
}
```

`shotSizeRoute` 与 `cameraPlan` 是场级派生结构，不冒充 LibTV 原始字段；其中每一项仍使用 LibTV 的 `shotSize` 枚举。

### 3.3 兼容与失效

- 旧分镜没有这些列时：空映射走 `legacy` 编译器，从 `scene_desc / camera_move / emotion / lines_json` 构造最小结果。
- 用户修改 `shotSize / characterAction / sceneTags / lightingAndAtmosphere / audioEffects / shotSizeRoute` 后：`image_status=stale`，已生成的视频也必须标记重生成；**不得把 `audio_status` 置 stale**。
- 只有 `lines_json` 改动才使音频 stale；画面是否需要重跑由动作/表演是否变化决定。
- `requestHash = sha256(规范剧本内容 + 模型 + promptVersion + schemaVersion)`；同 hash 重试优先复用已保存结果，避免重复消耗积分。

## 4. 总体管线

```text
SCRIPT_PROMPT 主 LLM
  └─ 产出短镜 + shotSize/characterAction/sceneTags/
                 lightingAndAtmosphere/audioEffects + 权威 dialogue
       └─ 可选：LibTV scriptText 整集导演增强（默认每集一次）
            └─ 校验/归一化每个 scene_no 的短镜序列
                 └─ compile_scene_language()：逐场确定性压缩
                      └─ merge_shots_to_scenes()：仍只生成一个场级 DramaShot
                           ├─ shots.py：编译单张场首帧 prompt
                           └─ video.py：编译单场一镜到底 video prompt
```

权威优先级：**用户/HITL 编辑 > DB 既有剧本字段 > 主剧本 LLM > GVLM 导演增强 > legacy 推导**。

## 5. 短镜压长镜的确定性规则

### 5.1 输入归一化

1. 按 `scene_no` 分组，保持原始顺序；未知场号、空场号行不并入任何场，记 warning。
2. 场时长取 DB/主剧本，GVLM 的 `durationSeconds` 只用于计算短镜相对时长比例：

```python
scale = scene_duration_sec / sum(valid_short_durations)
short_boundary_sec = round(accumulated_short_duration * scale)
```

3. 景别同义词归一：`大全景→全景`、`中近景→中景`、`近特写→特写`；其余未知值记 warning 并忽略该行景别。
4. 景别距离固定为：`特写=0，近景=1，中景=2，全景=3，远景=4`。数值下降只能推近，上升只能拉远。
5. 时长无效或合计为 0 时，使用主剧本短镜时长；仍无则等分，仅用于素材定位，不改场总时长。

### 5.2 景别路线：允许固定，禁止机械三段式

**固定景别判定，任一命中即固定：**

- `camera_move=static`，且没有用户显式给出的景别路线；
- 全场以单角色台词、微表情或心理反应为主，没有新的空间信息需要建立；
- 短镜景别相同，或景别序列出现往返振荡（如 `全景→近景→全景`）而没有明确揭示动作；
- 为凑路线会产生超过 2 次景别变化，或任一景别段短于 3 秒。

固定值选择：用户指定 > 从 `scene_desc` 明确解析 > 按短镜时长加权的 dominant `shotSize` > 第一镜。固定表演场优先中景/近景，不为了「结束要有情绪」强行特写。

**推进/拉远路线判定，必须同时满足：**

1. 至少有两个不同叙事目的：建立空间、交代人物/道具关系、动作升级、落情绪；
2. 首末景别能组成单调路线；
3. 场时长足以让每段至少 3 秒；
4. 未被固定景别规则拦截。

路线编译：

- 合并相邻同景别；删除不服务叙事目的的中间景别。
- 最多 3 段、最多 2 次变化；推荐 `全景→中景→近景` 或 `全景→中景`，不是每场都必须到近景。
- 首末跨越超过 2 个景别等级时，补一个中间景别；仍无法平滑则退回固定景别。
- 推近/拉远都通过同一条连续机位运动完成，禁止 `cut / 切换 / 反打 / 新机位 / 希区柯克变焦` 进入最终场 prompt。
- `drama_shots.shotSize` 始终写路线第一项，保证首帧与视频起点一致。

### 5.3 动作节奏：动作是节拍，不是逐镜清单

```python
max_actions = min(3, max(1, scene_duration_sec // 8))
if total_dialogue_chars >= 40 or dialogue_line_count >= 2:
    max_actions = min(max_actions, 2)
```

因此 18 秒最多 2 个主动作，24–30 秒最多 3 个；14 秒固定表演场通常只有 1 个连续表演节拍。

- 一个动作节拍 = 一个主动作 + 至多一个微表情变化；台词本身不占动作名额。
- 合并同一角色的连续微动作，如「抬眼、皱眉、抿嘴」合成一个「抬眼，神情转冷」。
- 舍弃优先级：纯装饰动作 < 重复情绪动作 < 普通位移 < 台词驱动动作 < 剧情关键动作。
- 先按短镜比例得到时间点，再吸附到最近的 DB 台词开始/结束点；不得改变台词顺序。
- 主动作段至少 3 秒；结尾保留至少 2 秒情绪定格，不在最后一秒再安排新动作。
- 视频生成时的台词时间点由 `lines_json` 重新计算，不能复制 GVLM 的台词时间。当前未保存逐句真实音频时长，时间轴只是规划值；精确口型/音画对齐需实测，不作承诺。

### 5.4 运镜冲突

按以下顺序只选一个主运镜：

1. 已确定的景别路线决定方向：路线推近才允许 `push_in`，拉远才允许 `pull_out`。
2. 固定景别默认 `static`；即使某个短镜写推镜，也不因此推进。
3. 多个短镜同时出现推、固定：路线推近时统一为一次缓慢 `push_in`；固定时统一 `static`，不是前半推后半固定地来回切换。
4. 同时出现推与拉：看首末景别；首末相同或方向反复则 `static`。
5. `pan/tilt/shake` 只有在不与景别路线冲突、且主导短镜时长占比 ≥50% 时才保留；否则降为 `static`。
6. 最终 prompt 只允许一个主运镜，可加「前段静止、随后一次缓慢推近」，禁止多个互相矛盾的速度和方向。

### 5.5 光线与音效

**光线：全场一个基调。**

- 选择优先级：DB/HITL > 主剧本 > 按短镜时长加权的 GVLM dominant 描述。
- 主光源方向、色温、场景时间全程不变；丁达尔、侧逆光、聚光灯、底光不能为了覆盖所有短镜而全部堆入 prompt。
- 最多允许一次与剧情转折绑定的**强度**变化，如「结尾亮度略降」；禁止换光源方向或从暖光跳冷光。
- 首帧只写 `base`，不写未来才发生的强度变化。

**音效：保存为稀疏 cue，不把短镜音效全部叠加。**

- 允许一个持续环境/音乐床 + 最多两个事件 cue；相同音效合并。
- cue 时间点跟随动作或 DB 台词，不使用 GVLM 改写后的台词。
- 当前合成没有独立音效资产生产链，`audioEffects` 本期是存储、展示和视频声音提示数据，不宣称已经生成真实音效；是否由视频模型出声需实测。不得影响现有 TTS 音轨。

### 5.6 台词权威与语气提取

- `text / speaker_asset_id / 顺序 / lines_json` 永远以 DB 为准；禁止用 GVLM 的 `dialogue` 覆盖、补写或纠错。
- 只对「去空白与标点后的文本完全相等」的行尝试对齐；speaker 还必须能映射到同一资产。模糊匹配一律不用。
- 对齐成功后，只把语气写入 `shot_language_json.normalized.dialogueDelivery[lineIndex].note`。
- DB 行已有 `emotion` 时不得覆盖；GVLM 语气只作为视频表演提示。TTS 仍消费 DB `lines_json`，本期不改 TTS 参数。
- 未对齐的 GVLM dialogue 原样留在 `raw`，记 warning，不进入最终 prompt。

## 6. 首帧与长镜 prompt 编译

### 6.1 LibTV 分镜 prompt 的使用边界

`imageGenerationPrompt / videoMotionPrompt` 是素材，不是可整段拼接的最终答案。保留其中的构图、空间关系、微表情、光影、镜头参数短语；剔除其他短镜景别、未来动作、跳切、台词改写和不存在的角色/道具。

### 6.2 单张场首帧 `image_prompt`

顺序固定：

```text
现有 STYLE_BASE
+ shotSizeRoute[0].shotSize 的构图
+ 首帧空间关系与单焦点约束
+ 场首帧的静态 characterAction（不写后续动作）
+ 角色/场景/道具 locked_prompt 与状态参考图
+ lightingAndAtmosphere.base
+ 项目风格与既有负向约束
```

禁止出现：运镜路线、后续秒数、音效、台词全文、「之后/随后/转场」、多格拼图。

### 6.3 单场 `video_prompt`

顺序固定：

```text
「以给定首帧为起点，一镜到底；不切镜、不换机位、不重新构图」
+ 权威 scene_desc
+ shotSizeRoute（固定场只有一项）
+ cameraPlan（唯一主运镜）
+ characterAction 时间轴
+ 由 DB lines_json 生成的台词/表演时间轴
+ lightingAndAtmosphere.base（以及至多一次强度变化）
+ 单焦点、资产状态、光线方向、服装和空间连续性约束
```

`audioEffects` 默认写 cue 数据，不在未确认模型声音能力时强行加入视觉 prompt。最终 prompt 必须是单线连续指令，不能保留 `[短镜1] [短镜2]` 的分段结构。

## 7. 剧本阶段改造

### 7.1 `prompts.py`

`SCRIPT_PROMPT.shots[]` 增加以下字段，主 LLM 必须在剧本阶段就提供：

```json
{
  "shotSize": "全景",
  "characterAction": "本短镜一个主动作，可含一个微表情",
  "sceneTags": ["金銮殿", "日", "内景"],
  "lightingAndAtmosphere": "同一场内统一的主光方向、色温与氛围",
  "audioEffects": "至多一个必要音效"
}
```

同时把以下规则写进 prompt：

- 场级最终画面是一镜到底；短镜只是导演构思，不得写跳切、反打。
- 同场尽量保持同一光线基调；不要每镜换光。
- 同场动作应能合成至多 2–3 个节拍，不堆无意义动作。
- 单角色以台词/微表情为主的场允许全程固定中景或近景。
- `dialogue` 仍只写现有 `lines`，不得另外生成一套台词。

`schemas.py:ShotSpec` 增加对应字段与枚举/长度校验；`MergedShot` 携带编译结果。`merge_shots_to_scenes()` 不再用「第一个非 static 运镜 + 情绪众数」作为最终镜头语言。

### 7.2 新模块建议

新增 `services/drama/shot_language.py`，集中放：

```python
normalize_libtv_rows(rows) -> dict[scene_no, list[Row]]
compile_scene_language(scene, rows, db_lines, duration_sec) -> NormalizedSceneLanguage
build_legacy_language(shot) -> NormalizedSceneLanguage
render_first_frame_parts(normalized) -> dict
render_video_parts(normalized, db_lines) -> dict
```

LibTV 调用封装与编译器分离；编译器必须是离线纯函数，测试不依赖 LibTV。

## 8. 降级与故障策略

| 故障 | 行为 |
|---|---|
| 未配置 LibTV / 功能关闭 | 直接用主剧本 LLM 的镜头语言，正常落库 |
| 请求超时、网络未知结果 | **不重新派发可能重复计费的请求**；记录 `status=fallback` 与原因，用主剧本结果 |
| 4xx / 配置错误 | 不重试；降级并给出来源可定位 warning |
| 已完成但 JSON 畸形 | 可用 CVLM 5.5 做一次修复重试；仍失败则降级。每集最多两次已确认调用 |
| 部分场缺失/字段非法 | 有效场正常采用；问题场单独 `partial/fallback`，不污染其他场 |
| 主剧本也没有新字段 | `build_legacy_language()`：从 `scene_desc` 解析首景别；`static` 固定，`push_in` 只允许 `全景→中景`，`pull_out` 只允许 `近景→全景`；动作用 `scene_desc + DB 台词`，音效为空 |
| 编译器自身异常 | 捕获到场级，写 warning 并使用 legacy；script 阶段不失败 |

所有降级都只影响镜头语言丰富度，不改变 `drama_episodes.status` 的成功推进，不阻断后续图片/TTS/视频。

## 9. 调用次数、耗时与成本

- 默认 **整集一次 GVLM 3.1 调用**，输入本集全部场，输出按 `scene_no` 分组；当前约 90 秒、5 场的单集不需要逐场调用。
- 理由：整集调用可共享空间、光线与角色连续性，也减少计费次数；逐场调用会把同一集的全局风格切碎。
- 实测耗时基线：GVLM 3.1 Pro 约 20 秒，CVLM 5.5 约 10 秒，GVLM 3.1 Flash 约 15 秒。默认质量优先选 GVLM 3.1；仅「已完成但畸形」时用 CVLM 5.5 修复一次，典型总耗时约 30 秒。
- 5 场若逐场调用 Pro 约 100 秒且为 5 次计费，不采用。
- 超出当前单集形态的长内容（场数 >8 或总时长 >180 秒）才按连续 4 场一批拆分，并携带同一项目风格摘要；该路径需实测。
- **单次积分单价目前未给出，不编造。** 实现必须从任务回执读取 `credits`（若有）写入 `source.credits` 和日志；没有返回则保持 `null`，不能用 0 冒充已确认免费。LibTV 的 CNY 账本仍按现有规则记 0。

## 10. 两个真实场次套例

以下输入来自现有《工科状元：金殿复试》EP1；输出是规则套用的预期结果，不宣称是新增 GVLM 实测。

### 10.1 场 1：沈砚单焦点，18 秒，全景推近，皇帝画外质问

真实内容：金銮殿大全景，沈砚独立殿中，朝臣列班，远处皇帝端坐；DB 台词为皇帝当殿复试质问。

即使 GVLM 给出 `全景/中景/近景/特写` 四个短镜，也编译为一条连续推近路线；18 秒只允许两个主动作，不把四个短镜动作逐条执行。

```json
{
  "shotSize": "全景",
  "characterAction": "0–4秒：沈砚独立殿中，保持克制；15–18秒：沈砚抬眼直视高台",
  "sceneTags": ["金銮殿", "日", "内景"],
  "lightingAndAtmosphere": "殿顶丁达尔光与暖金烛火，光向和色温不变",
  "audioEffects": "0–18秒：低频弦乐持续；14–15秒：质问落下时大鼓轻击",
  "camera_move": "push_in",
  "shotSizeRoute": "0–4秒全景 → 4–15秒中景 → 15–18秒近景"
}
```

首帧只画「全景、沈砚单焦点、朝臣虚化、丁达尔光」，不画抬眼。视频 prompt 写「全程一次缓慢推近；皇帝画外质问期间沈砚保持克制；结尾抬眼；不得跳切到皇帝或朝臣特写」。景别到近景即止，不再强行跳特写。

### 10.2 场 4：皇帝固定中景，14 秒，户部尚书画外嘲讽

真实内容：皇帝单人端坐龙椅前倾，食指轻敲扶手，嘴角微扬；现有 `camera_move=static`。

该场是单角色微表情表演，命中固定景别规则。GVLM 即使给了全景建立或推近建议，也不采用。

```json
{
  "shotSize": "中景",
  "characterAction": "0–14秒：皇帝端坐前倾，食指轻敲扶手；画外嘲讽时停敲，嘴角微扬（同一连续表演节拍）",
  "sceneTags": ["金銮殿", "日", "内景"],
  "lightingAndAtmosphere": "沿用金銮殿暖金侧光，方向、色温、亮度均不变",
  "audioEffects": "0–14秒：朝堂低频环境底；不额外添加重音",
  "camera_move": "static",
  "shotSizeRoute": "0–14秒固定中景"
}
```

首帧即中景。视频 prompt 只写「固定机位、固定中景、画外台词驱动停敲与微表情」，**不得再出现「全景→中景→近景」或任何推镜句**。

## 11. 验收与最小实测

离线契约测试必须覆盖：

1. 4 个短镜合场后仍只有一条 `DramaShot`，无跳切词。
2. 18 秒四动作被压成至多两个主动作，时间单调且不越界。
3. `static` 场输出固定景别；`shotSize` 与首帧景别一致。
4. 推拉冲突、景别往返时回退 static，不生成振荡路线。
5. 光线只保留一个 base；首帧不包含未来变化。
6. GVLM 改写台词后 DB `lines_json` 完全不变；未对齐语气不进入 normalized。
7. GVLM 超时、畸形、缺场均不使 script 阶段失败；legacy 场仍可出图和出视频。
8. 视觉字段 HITL 修改只 stale 图/视频，不错误 stale 音频。

最小线上实测：只对《工科状元》EP1 场 1 与场 4 各生成一次首帧和视频；检查场 1 是连续推近、场 4 无推镜且两场的角色、光线方向、台词与 DB 一致。模型是否可靠生成音效、长镜内是否发生面部漂移，均需实测，不由本设计预先承诺。

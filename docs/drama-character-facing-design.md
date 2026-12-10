# 漫剧角色朝向与视线修复设计

**状态：** 定稿，供后端B直接实现  
**日期：** 2026-12-10  
**关联审计：** W120  
**目标：** 双人/多人对话有明确交流对象，减少面向镜头口播，同时不引入人物复制，不降低视频自带对白的 ASR 覆盖率。

## 1. 根因确认与修复总原则

已核对真实代码、生产表结构和 W120 证据帧。当前问题不是单次模型随机失误，而是提示词逐层把角色推向镜头：

1. `shots.py:53–63` 同时用于首帧和视频的 `single_focus_clause()` 把非焦点人物一律压成背影/剪影，删除了有效对视对象。
2. `video.py:293–306` 的台词重试显式要求「角色面向镜头」，覆盖原构图。
3. `assets.py:43–49` 的定妆图带 `looking forward`，而 `shots.py:130–134` 只声明外观/服装继承，没有声明「不继承朝向」。
4. `video.py:158–166` 与 `prompts.py:234–240` 禁止反打，却没有提供同机位过肩、侧向交流等合法替代构图。
5. `DramaShot` 当前字段止于 `shotSize/characterAction/sceneTags/lightingAndAtmosphere/audioEffects/shot_language_json`（`models.py:1164–1171`），没有站位和视线字段；生产库 `PRAGMA table_info(drama_shots)` 同样无 `staging/eyeline`。
6. 当前角色参考图优先于场景（`shots.py:199–231`），多人对话时多张正面定妆图先占满 `_MAX_REF_IMAGES=4` 的名额。

**总原则：只保留一张清晰人脸，但这张脸必须朝交流对象，而不是朝观众。** 对话对象可以只露虚化肩背，声音可以画外发出；这同时满足防克隆与自然交流。

## 2. 方案选择

| 方案 | 结果 | 结论 |
|---|---|---|
| 直接删除单焦点约束 | 容易出现两张清晰正脸，触发 HappyWan 人物复制 | 否决 |
| **结构化 staging/eyeline + 单清晰脸 + 过肩/侧向构图** | 保留防克隆，同时给主焦点明确视线目标；首帧、视频、重试共用同一契约 | **采用** |
| 重做全部角色定妆图为侧面 | 能减弱正面锚定，但需重出资产且无法表达每镜不同的交流对象 | 不作为本次修复；仅后续清理 |

本次不开放双人清晰正脸同框，不恢复反打，不改变场级一镜到底。

## 3. 场景分档

分类由 `asset_ids_json`、`lines_json` 和资产表中的 `kind='character'` 计算，不让 LLM 自由猜测。

| 类型 | 判定 | staging | eyeline / 口型 |
|---|---|---|---|
| `dialogue` 双人或多人对话 | 有角色台词，且画面角色数 ≥2；或非零 speaker 数 ≥2 | 默认 `over_shoulder`；只保留焦点一张清晰脸，对象虚化肩背入镜，其余人远景弱化 | `partner`；说话焦点脸部与镜头光轴 **20–45°**，默认 35°，口部无遮挡 |
| `monologue` 单人独白 | 有且仅有一个画面角色和一个非零 speaker，或只有非零 speaker 且无其他画面角色 | `single`；无对视对象时不强行加肩背 | `object/offscreen`；默认看向动作目标或画外一点，20–45°，禁止正对镜头 |
| `action` 单人/多人无台词动作 | 无非零 speaker，且 `lines` 为空或只有旁白 | 朝向动作、道具或其他角色，保持位置连续 | 无口型约束；禁止无理由转向镜头 |
| `narration` 纯旁白 | 所有台词 `speaker_asset_id=0` | 按剧情需要，不虚构对话站位 | 不生成人物口播要求；旁白完整性与人物口型解耦 |

补充规则：

- 默认焦点沿用当前 `focus_character_name()` 的资产顺序，优先 HITL 指定的 `staging.focusAssetId`，再退到当前第一个角色；不要突然改成第一个 speaker，避免改变沈砚倾听、皇帝画外发问的原有导演意图。
- 当前 speaker 不是焦点时，其声音从过肩对象或画外发出；**不要求被肩背遮挡的配角张嘴**。
- 多人对话仍只保留焦点一张清晰脸；其他人不能为了「每人说一句话」轮流切正脸。
- 默认不出现正面对观众的直接 address。确有需要只能由 HITL 显式改字段，剧本/GVLM 不得自行开启。

## 4. 数据契约

### 4.1 `drama_shots` 新增两列

```python
staging: Mapped[str] = mapped_column(Text, default="{}")
eyeline: Mapped[str] = mapped_column(Text, default="{}")
```

`_DRAMA_SHOT_NEW_COLUMNS` 追加：

```python
"staging": "TEXT NOT NULL DEFAULT '{}'",
"eyeline": "TEXT NOT NULL DEFAULT '{}'",
```

只加列，不加索引，不改旧数据，不删除任何现有字段。`shot_language_json.normalized.staging/eyeline` 是完整规范对象，两个顶层列是同内容的 JSON 投影，用于 HITL、查询和旧字段兜底。

### 4.2 `staging` 结构

```json
{
  "mode": "over_shoulder",
  "focusAssetId": 23,
  "participants": [
    {
      "assetId": 23,
      "screenPosition": "right_middle",
      "bodyFacing": "left",
      "visibility": "single_clear_face"
    },
    {
      "assetId": 24,
      "screenPosition": "left_foreground",
      "bodyFacing": "right",
      "visibility": "shoulder_back_blurred"
    }
  ],
  "continuity": "keep_relative_positions"
}
```

枚举冻结：

- `mode`: `over_shoulder | side_profile | single | action | narration`。
- `screenPosition`: `left_foreground | right_foreground | left_middle | right_middle | center_middle | background | offscreen_left | offscreen_right`。
- `bodyFacing`: `left | right | camera | away | action_target`；生成器默认不得给焦点 `camera`。
- `visibility`: `single_clear_face | shoulder_back_blurred | background_silhouette | offscreen | full_body_action`。
- `continuity`: 当前只允许 `keep_relative_positions`，防止视频中互换左右位置。

默认双人位置：焦点 `right_middle/bodyFacing=left`，对话对象 `left_foreground/bodyFacing=right`。对象也可以 `offscreen_left`，但 eyeline 必须指向同一侧。

### 4.3 `eyeline` 结构

```json
{
  "mode": "partner",
  "fromAssetId": 23,
  "toAssetId": 24,
  "direction": "screen_left",
  "faceTurnDegrees": 35,
  "allowedRangeDegrees": [20, 45],
  "cameraContact": "forbidden",
  "mouthVisibility": "unobstructed"
}
```

- `mode`: `partner | object | offscreen | action | narration`。
- `direction`: `screen_left | screen_right | action_target | offscreen_left | offscreen_right | none`，必须与 staging 的左右位置一致。
- `faceTurnDegrees` 是**面部相对镜头光轴的水平转角**，0°=正对镜头，90°=正侧脸；不是身体转角。
- 对话/独白说话角色允许 20–45°，默认 35°；禁止 >60° 或背对镜头。纯旁白/动作不启用此口型范围。
- 生成数据只允许 `cameraContact='forbidden'`。如未来支持直接对观众表演，应由单独产品开关引入，本次不预留 LLM 自由值。
- `mouthVisibility` 对说话焦点固定 `unobstructed`；旁白为 `not_required`。

## 5. 各文件的精确改动

### 5.1 `schemas.py`

`ShotSpec` 增加：

```python
staging: dict = Field(default_factory=dict)
eyeline: dict = Field(default_factory=dict)
```

校验：

- 必须是 dict；空 dict 走确定性默认编译。
- `focusAssetId/fromAssetId` 必须属于本镜角色资产；`toAssetId` 必须属于本镜角色或本镜有效 speaker。
- `eyeline.mode=partner` 时 `toAssetId` 必填，且不得等于 `fromAssetId`。
- 说话焦点的 `faceTurnDegrees` 必须在 20–45，`cameraContact` 只能为 `forbidden`。
- 不让 LLM 输入自由角度的字符串、左右矛盾的位置或 `visibility=two_clear_faces` 一类新枚举。

`ShotLine`、`lines_json`、资产 id、dialogue 均不改。

### 5.2 `prompts.py`

在 `SCRIPT_PROMPT.shots[]` 示例加入 `staging/eyeline`，并增加硬规则：

- 双人/多人对话必须给对视目标，禁止角色无对象地面向观众念台词。
- 同机位允许过肩、肩背前景、三分之四侧身；不允许以「禁止反打」为由并排正脸摆拍。
- 只保留焦点一张清晰人脸，其他角色用虚化肩背/画外声音；不得为每人轮流出正脸。
- 说话焦点保持 20–45°侧身，不能背对镜头，口部无遮挡。
- 单人独白看向道具/动作目标/画外点，不默认看观众；纯旁白不要求人物口型。
- `staging/eyeline` 只写 Given 的真实资产 id，不能新增对话角色。

### 5.3 `shot_language.py`

**输入与缓存：**

- `build_director_prompt()` 增加 `staging/eyeline` 输出要求，并在每个短镜输入中附 `asset_ids`、speaker id 和角色名，否则 GVLM 无法可靠填写 id。
- `normalize_libtv_rows()` 原样解析并校验两字段。
- CVLM 修复 prompt 同步要求补齐两字段；不可用时保留 `{}`，由本地编译器补默认值。
- `PROMPT_VERSION` 升为 `w122-facing-1`，使旧导演缓存自然失效；`requestHash` 机制不变。

**编译：**

新增纯函数：

```python
classify_scene(asset_ids, speaker_ids) -> Literal["dialogue","monologue","action","narration"]
compile_staging(scene_type, focus_id, character_ids, speaker_ids, existing=None) -> dict
compile_eyeline(scene_type, staging, existing=None) -> dict
validate_blocking(staging, eyeline, valid_asset_ids, valid_speaker_ids) -> list[str]
```

用户/HITL 的合法 staging/eyeline 优先；非法或缺失字段逐项降级，不能因单字段错误丢掉整场镜头语言。

`compile_scene_language()` 返回的 `normalized` 必须增加 `staging/eyeline`；`build_legacy_language()` 对 `{}` 老数据调用同一默认编译器。

`render_first_frame_parts()`、`render_video_parts()` 新增：

```python
{
  "staging": "焦点沈砚位于右侧中景，身体朝左；皇帝位于左侧前景，仅以虚化肩背入画",
  "eyeline": "沈砚面部相对镜头约35°，视线落向左侧皇帝，口部无遮挡，严禁直视镜头"
}
```

`slice_language()` 原样保留 staging/eyeline；同场拆段不得改变左右位置和朝向。

### 5.4 `script.py`

- `MergedShot` 增加 `staging: dict`、`eyeline: dict`。
- `_language_columns()` 把 normalized 两字段同时写入顶层 JSON 列和 `shot_language.normalized`。
- `shots_for_persist()` 的 shot 模式也走校验与默认补全。
- 不改变权威剧情、台词、景别路线、时长和合场逻辑。

### 5.5 `shots.py`

**重写 `single_focus_clause()`。** 不再输出「其他在场人物一律虚化、只留背影或剪影」，改为按类型输出。

双人/多人对话标准句：

> 单清晰脸防复制：全场只允许「沈砚」一张人脸清晰可辨。沈砚身体朝左，面部与镜头光轴保持约35°，视线落向左侧的皇帝，口部无遮挡，严禁直视镜头或对观众口播。皇帝只以左侧前景的虚化肩部、肩背或后脑入画，不展示第二张清晰人脸；其余人物仅作远景剪影。严禁同一人物复制、镜像复制、多胞胎式重复，禁止两人交换站位。

防克隆句保留，但不再把所有在场人物无差别压成背影。单人、动作、旁白分别渲染，不给所有场统一塞过肩句。

**首帧覆盖定妆图朝向：**

- 在角色外观锁后增加：「定妆图仅提供五官、发型、服装与身份参考，不继承其正面站姿、视线方向和镜头关系，本镜以 staging/eyeline 为准。」
- staging/eyeline 放在 `single_focus_clause()` 之前，确保最后约束不互相覆盖。
- 首帧只写开始时的站位与视线，不写未来转头动作。

**不改 `assets.py` 作为本次热修复。** 不重出全部定妆图；后续资产清理时可把 `looking forward` 改为 off-camera，但不是修复必要条件，也不能引发旧资产失效。

**调整 `_ref_order()`：**

双人/多人对话顺序固定为：①焦点角色 ②主场景 ③同场且 staging/eyeline 兼容的上一镜 ④关键道具。非焦点角色的正面定妆图默认不进入参考图，避免强化第二张正脸。

- 上一镜仅当 `scene_no` 相同、焦点及双方左右位置一致时保留；旧正面首帧或朝向不兼容时跳过。
- `_MAX_REF_IMAGES=4` 不变；`candidates` 按新顺序计算，不把有意排除的配角图误报为截断。
- 单人场景保持原优先级。

### 5.6 `video.py`

`build_video_prompt()` 在景别路线前插入 staging/eyeline，首帧与视频使用同一个 normalized 对象。双人场把「禁止反打」改写成可执行正句：

> 同一连续机位内保持右侧中景焦点与左侧前景肩背的相对位置，视线彼此有依据；不切镜、不反打、不交换站位、不新增 staging 未声明人物。

不得使用「为了口型清晰所以转向镜头」之类补偿句。

**`_retry_video_for_dialogue()` 只修发音，不改构图。** 角色台词重试统一追加：

> 台词完整性修正：严格保持首帧的 staging、eyeline、景别和运镜不变，不得改成正面口播或重新构图。当前说话焦点维持20–45°侧身并看向既定对话对象，口部无遮挡，逐句完整说出以下台词，不得省略、不得含糊带过：…

纯旁白改用：

> 旁白完整性修正：保持首帧构图与人物朝向不变，完整清晰说出以下旁白，不新增人物口播或口型要求：…

删除 `角色面向镜头`，不得换成「正面朝向观众」「正对摄像头」等同义词。ASR 阈值、灰色告警档、重试次数和 idempotency token 机制全部不变。

### 5.7 `models.py` / `session.py` / API

- 按 §4 加列；老库启动自动 ALTER，老行读到 `{}`。
- `drama_routes._shot_public()` 返回解析后的 staging/eyeline；`ShotPatch` 接受两字段并复用 schema 校验。
- 视觉字段变化使 `image_status=stale`，视频也需重跑；音频不因此 stale。
- 不重写旧 `image_prompt/video_prompt`，不自动重跑旧产物。用户选定镜头重新生成时才使用新契约，避免上线后整库自动产生费用。

## 6. 生成与重试的完整约束顺序

最终 prompt 统一为：

```text
一镜到底/同机位约束
→ 权威 scene_desc
→ staging（谁站哪、谁只有肩背）
→ eyeline（焦点看哪里、角度、口部可见）
→ shotSizeRoute + 唯一主运镜
→ characterAction + DB 台词时间轴
→ 单清晰脸与禁止复制
→ 原有资产状态/光线/服装连续性
```

这样站位先于运镜，模型不会把「推近」理解成「转向观众推近」。

## 7. 验收

### 7.1 离线单测契约

1. 双人对话：首帧和视频都包含 `20–45°`、对话对象、过肩/画外目标、口部无遮挡；保留单清晰脸和禁止复制。
2. 多人对话：不出现轮流清晰正脸；非焦点仅肩背/背景/画外。
3. 单人独白：视线到 object/offscreen，不虚构第二个角色，不直视镜头。
4. 纯旁白：没有人物口型或「面对观众念旁白」要求。
5. 台词重试：不包含 `角色面向镜头`、`正对观众`；staging/eyeline 序列化值与基础 prompt 完全一致，DB 台词原样保留。
6. 老数据 `{}`：同步生成合法 staging/eyeline，无需 GVLM，也不抛异常。
7. 非法值： partner 指向自己、左右矛盾、角度 >60、未知资产均被降级或拒绝，不进入最终 prompt。
8. 参考图：双人对话清单第一项为焦点、包含场景，不默认包含非焦点正面图。
9. 拆段：staging/eyeline 不变，时间段裁切不影响左右关系。
10. 全链路 negative contract：不得再出现旧句「其他在场人物一律虚化」和「角色面向镜头」。

### 7.2 最小线上验帧

只重跑 **2 个典型双人对话镜**（建议《现代渡劫》镜3，以及一个古代双人对话镜），每镜一次新首帧 + 一次视频，不跑整集。保存 prompt、ref manifest、首帧、视频与 ASR 结果到 `verify/w122/`。

每镜抽首、中、尾三帧同时满足：

- 焦点视线落向对话对象或正确的画外点，没有持续直视镜头；说话焦点不是背脸，口部可见。
- 全场只有一张清晰人脸，无复制、镜像、多胞胎，左右站位不交换。
- `_verify_shot_dialogue()` 的 `avg`、`min` 均 ≥0.70；如触发台词重试，重试前后 staging/eyeline 不变。

最大成本边界：2 张首帧 + 首轮2个视频；若 ASR 不达线，按现有逻辑最多再重试2个视频。未达到朝向要求时修 prompt 后只重跑失败镜，不通过放宽防克隆或 ASR 阈值验收。

## 8. 实施顺序

1. 数据列、schema、默认编译器与离线测试。
2. `single_focus_clause()` 和首帧定妆图朝向覆盖；这是最高优先级止血点。
3. `_retry_video_for_dialogue()` 删除正面口播话术。
4. 首帧/视频渲染、参考图顺序、HITL 字段透传。
5. GVLM/CVLM 字段增强与缓存版本升级。
6. 两镜低成本验帧后再推广到全量重生成。

**本次不做：** 双人同时清晰正脸、反打多机位、全量资产重画、全库视频自动重跑、ASR 阈值调整。

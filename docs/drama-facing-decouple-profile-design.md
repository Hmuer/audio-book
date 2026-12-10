# 漫剧角色朝向轻量松绑与 ModelCapabilityProfile 解耦设计

**状态：** 定稿，供后端B实现  
**日期：** 2026-12-11  
**前置：** `docs/drama-character-facing-design.md`，基线实现 `ece79c6`  
**边界：** 本文只设计；不改业务代码、不提交、不部署。

## 1. 目标与原则

基线修复把「不正对镜头」写死在编译、校验和渲染多层，导致人工 PATCH 也无法表达 POV、第四墙或人工直视镜头。第二步改为：

1. **先解析视线目标与镜头视角，再决定是否接触镜头**；`cameraContact` 是推导结果或人工决定，不再是无条件洗回值。
2. **通用导演契约与模型短板补丁分离**；HappyWan 的单清晰脸、参考图剔除、禁反打、动作密度限制全部由 `ModelCapabilityProfile` 承接。
3. **保留空间轴线优先于构图轮换**；安全构图池只在导演漏填或跨场重复时介入，不能为了变化而同场左右交换。
4. 两镜基线未确认前，**不默认重出资产**；侧面派生定妆图只是带触发条件的分支。

## 2. `cameraContact` 新契约

### 2.1 `eyeline` 扩展字段

沿用 `drama_shots.eyeline` JSON 列及 `shot_language_json.normalized.eyeline`，**不新增数据库列**：

```json
{
  "mode": "partner",
  "fromAssetId": 23,
  "toAssetId": 24,
  "direction": "camera",
  "cameraPerspective": "character_pov",
  "cameraContact": "intent_pov",
  "contactSource": "generated",
  "faceTurnDegrees": 10,
  "allowedRangeDegrees": [0, 15],
  "mouthVisibility": "unobstructed"
}
```

新增/修订枚举：

| 字段 | 合法值 | 语义 |
|---|---|---|
| `cameraPerspective` | `observer`（默认）/ `character_pov` / `audience` | 镜头分别是旁观者、某角色所见、观众 |
| `cameraContact` | `forbidden`（默认）/ `intent_pov` / `intent_fourth_wall` / `hitl_override` | 禁止接触；角色 POV 对视；有意第四墙；人工保留 |
| `contactSource` | `generated` / `hitl` | 来源证明；只有 API/HITL 能写 `hitl` |
| `direction` | 原枚举 + `camera` | `camera` 仅在允许镜头接触时合法 |
| `allowedRangeDegrees` | 禁止时说话焦点 `[20,45]`；其余三种接触 `[0,15]` | 编译器输出，不能手工写矛盾范围 |

`intent_pov`：`cameraPerspective=character_pov`，`toAssetId` 必填且表示镜头所代表的角色，`direction=camera`。焦点看镜头就是看向该角色，不是对观众口播。

`intent_fourth_wall`：`cameraPerspective=audience`、`direction=camera`、`toAssetId=null`，属于明确导演意图。

`hitl_override`：只认可 `contactSource=hitl`；允许 `observer/character_pov/audience`，用于人工明确保留镜头接触。它表示“人工决定优先”，不是让 LLM 绕过限制的枚举后门。

### 2.2 编译优先级

```text
HITL 且 contactSource=hitl
  > 结构完整的 intent_pov / intent_fourth_wall
  > 显式 forbidden
  > 由目标与 cameraPerspective 推导
  > 默认 observer + forbidden
```

- GVLM/主 LLM 提交 `hitl_override` 但没有 `contactSource=hitl`：忽略该值，按目标与视角重新推导。
- HITL 写入时由 API 同时设置 `contactSource=hitl`；后续 GVLM 增强、legacy 编译、拆段和台词重试均不得洗掉。
- HITL 只传 `cameraContact=hitl_override`、未传角度时，编译器补 `[0,15]`，默认 10°；不再回到 20–45°。
- HITL 修改对话对象后，若原 POV 目标失效：保留人工镜头接触，清除无效 `toAssetId`，转为安全的 audience/observer 表达并写 warning；不能悄悄改回 `forbidden`。
- 自动生成的 `intent_pov` 缺目标或视角矛盾时才降级 `forbidden`，并记录 warning。
- `forbidden` 且说话角色有口型要求：保持 `[20,45]`，默认 35°；动作/纯旁白不需要口型时仍可为空角度。

### 2.3 必须同步调整的现有点

- 删除 `shot_language.py:390` 的固定回写，并让 `compile_eyeline()` 先确定 range，再校验角度；不能先用 `[20,45]` 拒绝 0–15°。
- `validate_blocking()`（当前 `shot_language.py:477–495`）按四种 contact 分支校验，不再只接受 forbidden。
- `compile_staging()` 目前会把焦点 `bodyFacing=camera` 洗回侧面（当前 `shot_language.py:270–278`）：只有在 contact=forbidden 时才允许该修正。
- 新增统一入口 `compile_blocking()`，一次性编译 staging 与 eyeline；`compile_scene_language()` 和 `resolve_shot_blocking()` 都调用它，避免“先编译站位、后知道接触意图”的顺序错误。
- `render_blocking_parts()` 使用 `eyeline.allowedRangeDegrees`，不能继续读全局 `FACE_TURN_RANGE`。
- `shots.single_focus_clause()` 在允许接触时不得再输出「人物保持20–45°侧身、不直视镜头」；防克隆句始终保留。
- `video.dialogue_retry_hint()` 在允许接触时改为“保持既定视角与镜头接触，面部 0–15°、口部无遮挡”，不再输出“不得改成正面口播”。
- 首帧、视频、重试共享同一 normalized eyeline；重试不得重新推导或改变 contact。

推荐渲染：

```text
intent_pov：镜头即「皇帝」的视角；沈砚看向镜头即看向皇帝，面部相对镜头 0–15°，
口部无遮挡；这是角色间对视，不是对观众口播。
intent_fourth_wall：有意打破第四墙，角色短暂直视观众，面部 0–15°，其余站位不变。
hitl_override：人工指定镜头接触，面部 0–15°，保持首帧站位与运镜，不擅自改回侧身。
```

## 3. ModelCapabilityProfile

### 3.1 新模块与结构

新增 `backend/app/services/drama/model_capabilities.py`，使用不可变 dataclass，首版为代码内注册表，不建 DB 表：

```python
@dataclass(frozen=True)
class ModelCapabilityProfile:
    profile_id: str
    provider: str
    model_patterns: tuple[str, ...]
    max_clear_faces: int
    exclude_nonfocus_front_refs: bool
    single_scene_single_camera: bool
    allow_reverse_shot: bool
    max_action_beats: int
    seconds_per_action: int
    dialogue_action_cap: int
    ref_image_limit: int

    def action_limit(self, duration_sec: int, dialogue_chars: int, line_count: int) -> int:
        n = min(self.max_action_beats,
                max(1, int(duration_sec) // self.seconds_per_action))
        if dialogue_chars >= 40 or line_count >= 2:
            n = min(n, self.dialogue_action_cap)
        return n
```

注册表：

| Profile | 匹配 | 策略 |
|---|---|---|
| `happywan_v1` | provider=`libtv` 且规范化 model 含 `happywan` | `max_clear_faces=1`；剔除非焦点正面定妆图；单场禁切机位/反打；动作 `min(3,max(1,时长//8))`，台词密时最多 2；参考图 4 |
| `conservative_v1` | 未识别 provider/model 的默认档 | 同 HappyWan 的保守安全约束；不能因模型名缺失而放开 |
| 未来 `model_v2` | 明确 provider + model 前缀，实测后启用 | 各项独立配置，不通过改通用 if 分支“顺便放开” |

`provider/model` 先 lower + strip 后匹配；profile id 写入产物元数据，不能只写模型显示名。

### 3.2 调用边界

```text
pipeline/script/shot_language 从当前视频 provider/model 解析 Profile
  → compile_scene_language(..., capability=profile)
  → shots.py 参考图筛选/清晰脸约束读取同一 Profile
  → video.py 运镜、动作、连续性约束读取同一 Profile
```

不在各处重复判断 `if model == 'HappyWan'`。图片阶段仍从当前视频模型取 Profile，因为它生成的是该视频模型的首帧。

### 3.3 `rule_hits` 与退场口径

`shot_language_json` 增加：

```json
{
  "capability": {
    "profileId": "happywan_v1",
    "provider": "libtv",
    "model": "HappyWan",
    "ruleHits": [
      {"rule": "max_clear_faces", "value": 1, "effect": "nonfocus_to_shoulder_back"},
      {"rule": "exclude_nonfocus_front_refs", "value": true},
      {"rule": "single_scene_single_camera", "value": true},
      {"rule": "action_limit", "value": 2}
    ]
  }
}
```

- `ruleHits` 记录实际命中的补丁，不记录 Profile 里未使用的全部能力。
- `requestHash` 加入 `profile_id` 与 Profile 版本，切档后旧导演缓存不得直接复用。
- 新 Profile 上线前必须跑同一组离线契约与固定镜头 A/B；切档不等于自动重跑历史产物。
- 退场只看新模型实测：无人物复制、空间轴线稳定、ASR 达标后，才提高 `max_clear_faces` 或开放反打；不能因为厂商宣传直接删除约束。
- `conservative_v1` 始终保留，作为未知模型和新模型失败时的回退档。

## 4. 构图多样性与空间轴线

### 4.1 安全构图池

以下是**缺省/跨场去重模板**，不是每镜必须执行的轮盘：

| key | 焦点 | 对话对象 | 视线 |
|---|---|---|---|
| `right_ots_left` | 右中景，朝左 | 左前景虚化肩背 | 左 |
| `left_ots_right` | 左中景，朝右 | 右前景虚化肩背 | 右 |
| `right_profile_left` | 右侧中近景 | 对象在左侧画外 | 画外左 |
| `left_profile_right` | 左侧中近景 | 对象在右侧画外 | 画外右 |
| `right_deep_partner` | 右侧前景/中景 | 对象在左后方纵深，仍无第二张清晰脸 | 左后方 |
| `left_deep_partner` | 左侧前景/中景 | 对象在右后方纵深 | 右后方 |

所有模板保持 `continuity=keep_relative_positions`，同场拆段继承完全相同的模板，不做左右轮换。

### 4.2 触发条件

按以下优先级：

1. 合法 HITL staging 永远优先，不参与轮换。
2. 导演给了合法且完整的 staging：优先保留，不为了“多样性”改写。
3. 导演漏填：优先沿用同场景资产上一场已建立的左右轴线；无历史才选池内默认。
4. 仅当同一项目、同一组有序角色 id、同一空间内，连续 **3 个不同场**使用相同 `compositionKey` 时，第 3 场可从不与上一场同侧的安全池模板中选一个。
5. 若换模板会造成同场/拆段左右交换，或破坏已有视线目标，则放弃轮换，记录 `axis_preserved`。

“导演漏填”与“导演连续给了相同过肩”分别记录；后者只在满足第 4 条时去重，不是导演每次填过肩就强制改掉。

### 4.3 禁词收敛

禁词只保留物理防崩坏项：人物复制、镜像复制、多胞胎、同一人物重复、人物新增/消失、换装、换景、轴线交换、非 Profile 允许的切镜/反打。

「希区柯克变焦」属于美学/运镜选择，从通用禁词表移除；是否采用由导演意图、景别路线与 Profile 的相机能力决定。不能借移除美学禁词放开人物复制或同场越轴。

### 4.4 `risk.py` 统计口径

沿用现有按整卷/整项目聚合与 `n<8` 样本不足口径，新增：

```python
compositionKey = (
    staging.mode,
    focusParticipant.screenPosition,
    focusParticipant.bodyFacing,
    partnerParticipant.screenPosition if exists else "none",
    eyeline.mode,
    cameraContact,
)
```

输出：

- `composition_unique_ratio = 唯一 compositionKey 数 / 有 staging 的镜头数`；缺字段镜头单独计数，不混入“唯一构图”。
- `composition_max_run`：按集号、镜序排序后，相同 `compositionKey` 的最长连续场数；同场拆段只算一次。
- `over_shoulder_ratio`：`mode=over_shoulder` 占对话场比例，分母只含有角色的对话场。
- `camera_contact_ratio`：非 forbidden 占比；按四个枚举另给 counts，便于发现异常放开。
- `axis_override_count`：轮换候选因空间轴线而放弃的次数。

首版只观测告警，不设“重复即失败”。把构图重复指标纳入现有 `risk.py` 聚合结果，不在单集 3–5 镜上做结论。

## 5. 两镜基线的条件分支

### 5.1 默认路径

若基线两镜已满足朝向、无复制、ASR `avg/min≥0.70`，只实施本文的契约松绑与 Profile 解耦；**不重画资产、不改变现有首帧参考链**。

### 5.2 正面定妆图仍拉扯首帧时

仅当两镜证据同时满足以下条件才启用：

1. 新首帧已明确包含 staging/eyeline 和“不继承定妆图朝向”，仍稳定回到正面；
2. 移除焦点正面定妆图的对照首帧能恢复侧身，但角色身份漂移加重；
3. 视频问题可追溯到首帧，而不是台词重试或视频 prompt 单独造成。

满足后，为**焦点角色当前状态版本**补一张 3/4 侧脸派生定妆图，不全量重画：

- 最小入口：复用 `assets.generate_asset_image()` 的出图、落盘、归档路径，在其前增加可选 `reference_image` 输入；以原定妆图为身份参考，prompt 只改姿态为「35° 三分之四侧身、视线离镜、五官发型服装不变」。
- 存储：复用 `drama_asset_states`，新增 `state_key=default__profile_35`（或人工选择的具体状态）的新 version，不覆盖 default 当前版本，不新增另一张表。
- 引用：在 `shots._asset_ref()` 前由 Profile 选择该派生版本；仅用于需要侧身的焦点角色。对话对象仍不引入第二张正面图。
- 成本：先只对基线中仍失败的焦点角色生成 1 张派生图，再重跑 1 镜首帧+视频；失败即停止，不扩展全项目。
- `intent_pov / intent_fourth_wall / hitl_override` 场不强制使用侧面派生图，避免把正面创作意图再次洗回侧面。

若基线没有证明“正面参考图是直接原因”，不得启用该分支；单靠抽帧观感不能区分参考图与 prompt 的权重。

## 6. 模块改动清单

| 文件 | 改动 |
|---|---|
| `services/drama/shot_language.py` | 新 contact/视角契约、`compile_blocking()`、动态角度、HITL 保留、构图池与 rule_hits |
| `services/drama/model_capabilities.py` | 新增 Profile dataclass、注册与匹配、动作上限计算 |
| `services/drama/schemas.py` | 扩展 eyeline 枚举校验；不将 hitl_override 当 LLM 自由权限 |
| `services/drama/prompts.py` | 输出 `cameraPerspective/contactSource`；不再写死只能 forbidden；清理美学禁词 |
| `services/drama/script.py` | 透传新字段、Profile id 与 rule_hits；同场拆段继承构图 |
| `services/drama/shots.py` | 按 contact 渲染、按 Profile 选参考图与清晰脸约束 |
| `services/drama/video.py` | 按 contact 生成视频/重试话术；Profile 驱动运镜与动作 |
| `api/drama_routes.py` | HITL PATCH 写 `contactSource=hitl`；返回新字段；后续编译不覆盖 |
| `services/drama/risk.py` | 新增 compositionKey 与聚合指标，仅观测 |
| `services/drama/assets.py` / `asset_states.py` | 默认不动；仅 §5.2 证据成立时增加派生图接入 |

`models.py/session.py` 无需新增列；若未来把 Profile 做成用户可编辑配置，再另评存储，本期保持代码注册表。

## 7. 离线单测验收

1. 默认双人对话仍为 forbidden、20–45°、单清晰脸。
2. 合法 `intent_pov` 保留 0–15°，镜头代表的角色与 `toAssetId` 一致。
3. 合法 `intent_fourth_wall` 保留直视观众，不再被清洗器改回 forbidden。
4. HITL PATCH 的 `hitl_override + contactSource=hitl` 经读取、legacy 编译、导演缓存、拆段后完全保留。
5. LLM/GVLM 伪造 `hitl_override` 且无 hitl 来源时不获特权。
6. HITL 改对象后目标失效时保留人工接触决定，并产生可解释 warning。
7. 所有允许接触分支的首帧、视频、台词重试角度一致；禁止接触分支不残留冲突句。
8. HappyWan Profile 仍输出单清晰脸、剔除非焦点正面图、动作上限公式与基线一致。
9. 未知模型落 `conservative_v1`；切换到未来 Profile 只改变对应规则，并记录 rule_hits/requestHash。
10. 同场及拆段绝不因构图池左右交换；HITL 构图永不轮换。
11. 导演漏填时沿用已建立轴线；连续 3 个不同场同 compositionKey 才允许跨场去重。
12. “希区柯克变焦”不再被通用禁词误杀；人物复制、越轴等物理禁词仍在。
13. `risk.py` 在缺 staging、同场拆段、n<8 时计数正确且不输出确定性结论。
14. 基线未触发时资产调用次数为 0；满足 §5.2 后也只生成焦点当前状态的一张派生图。

## 8. 需实测/拍板项

- 基线两镜是否已达标，决定第二步能否直接进入全量实现。
- 正面定妆图是否仍拉扯首帧，必须用 §5.2 的参考图对照验证；未验证前不默认做派生图。
- 未来模型的多清晰脸、反打、复杂运镜能力均需固定镜头 A/B 实测，Profile 只是退场开关，不是能力证明。
- POV/第四墙开放后的 ASR 覆盖需各选 1 镜验证，目标仍为 `avg/min≥0.70`；不与基线两镜混在同一验收结论里。

# 「AI 漫剧」功能产品说明书（PS）

**版本：** v1.1（v1.0 已实现并上线；v1.1 增补五层结构化剧本，见 §8.1）  
**日期：** 2026-12-07  
**状态：** 待评审 → 待开发（一次性完整交付，不分期）  
**目标读者：** DSH 开发 Agent  
**代码仓库：** `/opt/audio-book/audio-book`  
**UI 强制规范：** `docs/design-language.md`（实现前先读，实现后同步更新）  
**产品定位：** 自用工具（单用户），不对外 SaaS  
**上游文档：** `docs/inspiration-ps.md`（灵感一键创建漫剧草稿，已上线）

---

## 1. 背景与目标

### 1.1 背景

平台已有「AI 小说创作」「AI 有声书」「灵感」，侧边栏「AI 漫剧」目前是 disabled 占位。「灵感」功能已能一键创建漫剧草稿（`drama_projects`，只读占位页 `#/drama/:id`），但草稿到成片之间没有任何生产能力。

行业侧（2026）：AI 漫剧已进入单人可出剧的阶段。即梦（Seedance）角色一致性稳、长文本分镜理解强；可灵（Kling）动作与长镜头时序连贯；海螺擅运镜；全链路平台（Tago Movie 六步填空、LibTV 节点画布聚合多模型）把「写故事—定剧本—建角色—画分镜—出成片」串成流水线。单人生产链路共识为：剧本按「每 5 秒一个信息点、每 30 秒一个钩子」节奏产出 → 分镜表（每集 12–18 镜）→ 角色一致性靠设定表 + 参考图 + 固定 seed → 图生视频（首帧 + 运动提示词）→ 剪辑配音字幕。

两个现实约束决定本期形态：

1. **视频模型未就绪**：用户暂无任何视频生成 API Key。功能必须照常交付——视频步骤做成「预留接口 + pending 状态」，无视频模型时流程跑到「分镜图（静态画面）+ 配音」并产出可预览、可导出的成果。
2. **静态画面与配音能力平台已有**：图片模型（AIHubMix Gemini / OpenAI 兼容）、TTS 与音色库、LLM、ffmpeg 均在线上运行（封面生成、有声书、日报三条业务已验证）。漫剧一期 = 用现有能力串出「剧本 → 设定 → 分镜图 → 配音 → 图文版合成」的漫剧创作台，视频作为最后一段可跳过。

### 1.2 产品目标

1. **漫剧创作台上线**：「AI 漫剧」从 disabled 占位变为一级菜单可用（路由沿用 `#/drama`，方案见 §4.1）。
2. **大纲设定 → 剧本分镜 → 定妆图 → 分镜图 → 配音 → 合成** 全流程在平台内完成，产出可预览、可导出的单集成果（图文版 MP4）。剧本采用五层结构化格式（故事大纲 / 人物小传 / 场景设计 / 道具设计 / 分集剧本），每个字段都供下游配音、出图、分镜直接消费（§8.1）。
3. **视频模型配置先行**：`PROVIDERS_CONFIG` 支持 `kind=video` 模型 + 「激活视频」指针（仿 LLM/TTS/图片激活机制）；接口与降级路径就位，用户配好 key 后视频步骤即可启用。
4. **复用现有能力**：LLM 用 `get_llm()`；配音用现有 TTS 与音色库；静态画面用现有图片模型（封面同链路）；剧本来源接灵感 / 手动（粘贴原著文本）/ 小说（P1，见 §1.3）。
5. **成本可观测、可熔断**：每集每阶段落成本账本，超项目预算自动 blocked（沿用 `AGENT_TASK_BUDGET_CNY` 思路）。

### 1.3 非目标（本期不做）

- 不做真实视频厂商 adapter 落地（可灵 / 即梦 / Runway 等）——只定 `BaseVideoProvider` 接口与 OpenAI 兼容草案、pending 状态与降级路径；等用户提供 key 与厂商后另起任务。
- 不做对口型（MuseTalk / LivePortrait 类）、动态运镜、BGM / 音效、字幕样式定制。
- 不做「小说项目一键转漫剧」的深度改编（长文 LLM 改编成本高、验收复杂）——本期手动新建支持粘贴原著文本作为剧本源；novel → drama 一键改编列为 P1。
- 不做整季多集批量流水线（一键跑全部集）；一期按单集推进，成本与一致性可控。
- 不做对外发布 / 平台上传 / 多用户协作。

### 1.4 成功标准

- 从灵感或手动新建一个漫剧项目，单集在无视频模型的情况下完整走完：大纲设定 → 剧本分镜 → 定妆图 → 分镜图 → 配音 → 合成导出 MP4，全程无人工干预即可得到产物，失败镜头可单独重试。
- 剧本的每个字段都标注来源（用户指定 / Agent 判断），用户填写的原文逐字保留；分集引用的人物 / 场景 / 道具必须存在于项目设定中，引用错误会明确报错而不是被忽略。
- 未配置视频模型时：工作台视频步骤显示「待配置视频模型」，一键「合成图文版」成功导出；配置并激活视频模型后，同一集可补跑视频步骤并合成完整版（不重跑前面的阶段）。
- 一条集内分镜图角色一致性肉眼可辨（同一角色在相邻分镜外观稳定，依赖设定描述模板 + 固定 seed + 参考图通道，见 §8.3）。
- 单项目成本超过预算（默认 5 元）自动 blocked，账本可查；重试、断点续跑不重复扣费（已完成产物跳过）。
- 服务重启后队列自动恢复（running → queued 续跑），产物不丢。
- `pytest backend/tests -q` 全量通过；`npm run build` 通过；`docs/design-language.md`、`README.md` 同步更新。

---

## 2. 用户与权限

- 单用户（管理员）自用，沿用现有 JWT 认证。
- 漫剧所有数据表带 `owner_user_id`（`nullable=True + ForeignKey("users.id", ondelete="SET NULL") + index=True`，与 `drama_projects` 现状一致）；接口按当前登录用户过滤，admin 可访问全部。
- `drama_projects` 现有幂等（`source_inspiration_id` 唯一索引）与权限守卫（`_get_checked`）保持不变。

---

## 3. 名词定义

| 名词 | 定义 |
|---|---|
| 漫剧项目（Drama） | 一次漫剧创作的根实体，复用现有 `drama_projects` 表；来源：灵感一键创建 / 手动新建 |
| 集（Episode） | 漫剧项目下的一集，默认 10 集、单集约 90 秒；创作按集推进 |
| 分镜（Shot） | 集内的一个镜头，结构化字段：画面描述、出场角色、场景、情绪、运镜、时长、台词；是图 / 音 / 视频生成的最小单元 |
| 资产（Asset） | `drama_assets` 中的一条项目级设定，`kind=character` 角色 / `kind=scene` 场景 / `kind=prop` 道具；由 `outline` 阶段生成，项目内 `kind + name` 唯一且 id 稳定。角色与场景可出定妆图（固定 seed），角色带音色；道具只有文字锚，不出图 |
| 分场（Scene） | 集内的一场戏（场号如 `1-1`），粗粒度叙事单位：场景、时间、出场人物、内容；一个分场对应一个或多个分镜 |
| 故事大纲（Outline） | 项目级的故事简介、看点、主角、阻力、口味、集数、时长、创作模式与来源，存 `drama_projects.outline_json` |
| 分镜图 | 用图片模型对单个分镜生成的静态画面（9:16 或 16:9，按项目画幅） |
| 图文版 | 无视频模型时的合成产物：分镜图静帧按音频时长拼接 + 音轨 + 台词字幕的 MP4（ffmpeg 幻灯片式合成） |
| 完整版 | 视频模型就绪后：分镜图（首帧）→ 视频模型逐镜生成动态视频 → 与音轨合成的 MP4 |
| 视频模型 | `PROVIDERS_CONFIG` 中 `kind=video` 的模型条目；由「激活视频」指针（`ACTIVE_VIDEO_*`）指向当前使用的一个 |
| 阶段（Stage） | 工作台步骤对应的任务粒度：`outline / script / assets / shots / tts / video / compose`；`outline` 为项目级，其余按集 |

---

## 4. 信息架构与导航

### 4.1 导航与路由（决策）

- 「AI 漫剧」一级菜单从 disabled 占位改为**上线启用**，位置保持在 `AI有声书` 之后、`AI短剧` 之前。
- **路由沿用 `#/drama`**（推荐方案）：
  - `#/drama` → 漫剧作品库（列表）
  - `#/drama/:id` → 漫剧工作台（取代现有「漫剧草稿只读占位页」，占位页下线）
  - 理由：`drama_projects` 表、`/api/drama/*` 路由、灵感一键创建跳转 `#/drama/{id}` 已全部存在；沿用即零迁移。备选 `#/manga` 会形成 drama/manga 双轨命名（表叫 drama、路由叫 manga），无收益。
  - 灵感详情「一键创建漫剧」成功后的跳转目标从「只读草稿页」变为「工作台」，行为不变、内容升级。
- 图标：沿用侧边栏现有 AI 漫剧占位图标，按 `AppSidebar.tsx` 线性 SVG 风格，不使用 emoji。

### 4.2 面包屑与状态胶囊

| 页面 | 面包屑 |
|---|---|
| 漫剧作品库 | `AI漫剧 · 我的作品库` |
| 漫剧工作台 | `AI漫剧 · 工作台` |

- 顶栏状态胶囊：`作品`（总数）、`进行中`、`已合成`；颜色语义：总数=brand、进行中=cold、已合成=ok；零数据只显示总数（遵循 design-language §1.2）。

### 4.3 页面标题

- 作品库：标题 `AI 漫剧`；副标题 `剧本 → 分镜 → 画面 → 配音 → 成片，单集推进，视频可后补。`
- 工作台不放大标题区，沿用「返回 + 标题 + 状态 chip」的详情页模式。

---

## 5. 功能需求

### 5.1 漫剧作品库（列表）

- 列顺序：`标题 / 题材 / 状态 / 进度 / 已合成集 / 更新时间`
- 不设操作列，整行可点击进入工作台（遵循 design-language §3.6）
- 主操作：`＋ 新建漫剧`（primary，唯一主按钮）；次操作：`刷新`（ghost）
- 筛选：状态（全部 / 草稿 / 制作中 / 已合成 / 已导出）、题材大类、关键词
- 空状态：标题 `还没有漫剧项目` + 主按钮 `＋ 新建漫剧`；提示可从「灵感」一键创建
- 加载 skeleton；失败显示错误说明 + `重试`
- 项目级进度 = 已进入终态（合成完成 / 已导出）的集数 ÷ `episodes_target`

### 5.2 新建漫剧项目（弹窗，遵循 design-language §3.7 portal 规则）

创建弹窗 `CreateDramaDialog`（结构参考 `CreateNovelDialog` 顺序化布局）：

1. **来源**（三选一，radio 卡片）：
   - `灵感导入`：输入灵感 ID 或从最近灵感下拉选（服务端按 `source_inspiration_id` 幂等复用已建草稿）；带入 title / logline / audience / genre / theme / hook / protagonist / style / episodes_target / duration_target_sec / aspect_ratio
   - `手动新建`（默认）：直接填表单
   - `粘贴原著`：手动新建的变体——`script_source_text`（≤5 万字 textarea，可选），作为剧本改编的原文输入；不填则纯凭主题原创
2. **标题**（必填，≤256 字）
3. **一句话卖点 logline**（≤512 字）
4. **受众**：男频 / 女频
5. **题材大类 / 细分**：复用 `novelGenres.ts` 题材库（联动重置）
6. **主题**（textarea，`0/8000` 计数；必填）+ `✨ AI 优化主题`（复用小说侧优化能力，可多轮）
7. **视觉风格**：下拉，默认 `2D国漫厚涂`（内置：2D国漫厚涂 / 3D写实 / 水彩绘本 / 赛璐璐平涂 / 自定义）
8. **目标集数**（默认 10，范围 1–100）+ **单集时长秒**（默认 90，范围 30–600）+ **画幅**（9:16 / 16:9，默认 9:16）
9. 底部：`取消` / `创建并进入工作台`

- 提交 `POST /api/drama/projects`（现有接口扩展，见 §7.2）；灵感来源命中幂等时返回已有项目 + `idempotent: true`，前端 toast「该灵感已有漫剧项目，已直接打开」。
- 校验失败在弹窗内展示错误（422 detail）。

### 5.3 漫剧工作台

工作台是单项目页，按步骤条组织（等宽、连续线，遵循 design-language §3.8）：

```
① 大纲设定 → ② 剧本分镜 → ③ 角色场景 → ④ 分镜图 → ⑤ 配音 → ⑥ 视频 → ⑦ 合成导出
```

- 共 7 步。①大纲设定是项目级，只在项目开始时做一次；②–⑦按集推进。步骤⑥默认带 `待配置视频模型` 徽标（激活视频模型后消失）；步骤状态三色语义同小说工作台（当前=品牌实心、完成=成功色）。
- 顶部：`← 返回作品库` + 标题 + 状态 chip + 题材 + 集数进度。
- **集选择器**：横排集号 chips（`1…N`，`＋ 加一集`追加），当前集高亮；②–⑦的阶段操作作用于当前集，①与当前集无关。
- 页面结构：标题区 → 状态横幅（见下）→ 步骤条 + 集选择器 → 当前阶段内容（Tab 化：`大纲 / 剧本 / 设定 / 分镜 / 配音 / 成片`，允许回看已完成阶段）。
- 状态横幅（在标题区与步骤条之间，参考灵感页横幅模式）：
  - 任务运行中：info 横幅「正在{阶段名} · 第 {n} 集 · {progress}%」+ 进度条（项目级的 `outline` 阶段不显示集号）；运行中对应阶段的按钮禁用
  - 预算熔断：warn 横幅「本项目预算已用尽（已花费 ¥{x} / ¥{y}），已暂停生成。可在设置调整预算」+ `调整预算` ghost 按钮（跳设置）
  - 无图片模型：进入③④前检查，warn 横幅「请先在设置激活图片模型」，③④ 按钮禁用
  - 阶段失败：error 横幅 + `重试本阶段` 按钮（只重跑失败单元）

#### 5.3.0 大纲与设定（Stage: `outline`，项目级）

- 入口按钮：`生成大纲与设定`（primary，仅项目尚无 `outline_json` 时可用）。一次 LLM 调用产出五层结构的前四层：① 故事大纲、② 人物小传、③ 场景设计、④ 道具设计（字段见 §8.1.1–8.1.4）。
- 前置条件：项目已创建且填写了主题；有 `script_source_text` 时按改编模式生成。
- 生成成功后：① 落 `drama_projects.outline_json`；②③④ 落 `drama_assets`（`kind=character / scene / prop`），资产 id 自此固定。
- **人工闸门**：项目已有设定时再次点击返回 409，前端弹确认框「项目设定已存在。重新生成会更新所有人物 / 场景 / 道具的设定（你手动编辑过的字段会保留）。是否继续？」，确认后带 `force=true` 重新提交。
- 本阶段不产生图片、不产生音频，只消耗一次 LLM 调用。
- 本期的前端范围：入口按钮、运行中横幅、完成后的结果摘要（人物 / 场景 / 道具各多少条）。五层内容的完整展示界面后补（§8.1.10）。

#### 5.3.1 剧本与分镜（Stage: `script`）

- 前置条件：项目已生成 `outline`（否则 422「请先生成大纲与设定」）。
- 入口按钮：`生成本集剧本`（primary）。LLM 输入：项目级四层的压缩摘要（§8.1.6）+（若有）`script_source_text` 对应章节片段 + 当前集号 + 上一集钩子与前情摘要（第 1 集无）+ 节奏规则（每 5 秒一个信息点、每 30 秒一个钩子、结尾留钩）。
- 一次调用同时产出两样东西（§8.1.5）：
  - **分场正文** → `drama_episodes.scenes_json`：每场含场号（如 `1-1`）、场景、时间、出场人物、内容，供阅读校对。
  - **本集元信息** → `drama_episodes.script_json`：节拍、核心氛围、本集承接、本集钩子、关联资产、题材与口味。
  - **逐镜分镜** → `drama_shots`（结构见 §8.1）：
    - 每镜字段：`scene_desc`（画面描述，供出图）、`asset_ids[]`（出场角色 / 道具）、`scene_asset_id`、`emotion`、`camera_move`、`duration_sec`、`lines[]`（台词：speaker / text / 情绪）、`scene_no`（所属分场，可空）。
    - 镜数由单集时长 ÷ `DRAMA_SHOT_SECONDS`（默认 5s）推导，默认 90s ≈ 18 镜，硬上限 `DRAMA_MAX_SHOTS_PER_EPISODE`（默认 24）。
- 分镜与分场引用的角色 / 场景 / 道具必须是项目设定中已有的条目。引用了不存在的条目时本次生成失败，错误信息指出是哪一场、哪个 id（§8.1.7）。
- **分镜表可编辑（HITL）**：表格行内编辑（画面描述 / 台词 / 运镜 / 情绪 / 时长 / 出场角色勾选），`保存` 走 `PATCH /api/drama/episodes/{ep_id}/shots`（乐观锁，版本号冲突 409）；编辑后未重新生成的分镜图 / 音频标记 `stale`（黄点提示重新生成）。
- 单镜可 `删除` / `上方插入`；序号自动重排。

#### 5.3.2 角色与场景设定（Stage: `assets`）

- 本阶段**只出定妆图，不再生成或改写设定**。人物 / 场景 / 道具的文字设定由 `outline` 阶段产出（§5.3.0），本阶段只读取。
- 入口按钮：`生成定妆图`。为所有尚无图的资产出图：角色出三视图拼图（正 / 45° / 侧；视图片模型能力，不支持多视图时出单张正面全身）；场景出主视图。**道具不出图**（`image_path` 恒为空，分镜中只用其 `locked_prompt` 文字锚）。
- 出图调用现有图片模型（封面同链路，`get_active("image")`），画幅按项目 `aspect_ratio`，seed 固定（§8.3）。
- 资产卡片：图（可重生成，换 seed offset）、文字设定（可编辑；改动会被记录，重跑 `outline` 时不覆盖）、角色绑定音色（从当前激活 TTS 厂商音色库按性别推荐 + 试听 + 手动改，复用有声书音色推荐模式）；场景与道具无音色。
- 已出图的角色与场景在分镜图中作为参考图 / 一致性锚（§8.3）。

#### 5.3.3 分镜图生成（Stage: `shots`）

- 入口按钮：`生成本集分镜图`。逐镜文生图：prompt = 风格基底模板 + 场景描述 + 出场角色 `locked_prompt` + 情绪 / 运镜映射片段（§8.4），seed 确定性生成。
- 分镜图画廊：网格缩略图，点击放大查看 + `重生成此镜`（ghost）；失败镜显示错误占位（不阻断其他镜，§8.5）。
- 全集完成判据：无 `failed` 镜且 ≥90% 镜有图；未达标时阶段标记 `partial`，可一键 `只补失败镜`。
- 本阶段完成即可**预览**：画廊模式按镜顺序播放配音（若有）或静态连播。

#### 5.3.4 配音（Stage: `tts`）

- 入口按钮：`生成本集配音`。按镜逐句 TTS：台词按 speaker → 角色资产音色，旁白用项目旁白音色（弹窗选择，默认当前厂商第一条）；句级情绪沿用 MiniMax 情绪参数机制（M3）；镜内逐句合成后拼接为该镜音频 `audio_path`，静音间隔沿用有声书规格（0.25s / 1.5s）。
- 逐镜试听（复用内联播放器模式，点击才签发 URL）；不满意可改音色后 `重配本镜`。
- 集级时间轴：各镜音频时长汇总即为集时长，写回 `drama_episodes.duration_actual_sec`。

#### 5.3.5 视频生成（Stage: `video`，预留接口 + 降级）

- 前置检查：`get_active("video")` 为空 → 本阶段按钮变为 `待配置视频模型`（muted 禁用态）+ 旁注「在系统 → 设置激活视频模型后可补跑」；步骤条步骤⑥显示同款徽标。
- 已配置并激活：按钮 `生成本集视频`。逐镜提交视频模型（首帧=分镜图 + 运动提示词，`BaseVideoProvider.submit/poll`，§8.6），状态机：`pending → submitted → rendering → ready / failed`；轮询间隔 10–15s，单镜超时 20 分钟标 failed。
- 单镜视频失败不阻断其他镜；失败镜可重试，或 `跳过此镜`（合成时该镜回退为静帧 + 音频）。
- **未配置视频模型不是失败**：集状态保持 `voiced`，`video_status='pending_model'`（黄色「待视频」chip），可直接进入⑥合成图文版。

#### 5.3.6 合成与导出（Stage: `compose`）

- 入口按钮：视频未就绪时显示 `合成图文版`（primary）+ 说明「静态画面 + 配音 + 字幕」；视频就绪后显示 `合成完整版`；两者都完成后按钮组 `重新合成`。
- 合成规则（§8.7）：
  - 图文版：每镜 = 分镜图静帧持续该镜音频时长（无音频镜按 `duration_sec` 静默），ffmpeg 拼接 + 集音轨 + 台词 SRT 字幕，输出 `episode_xxx_storyboard.mp4`（9:16 / 16:9 按项目画幅）。
  - 完整版：每镜用视频片段（短于音频时末帧 hold，长于音频时截断）+ 音轨 + 字幕，输出 `episode_xxx_full.mp4`。
- 成片页：内联播放器 + 下载按钮（drama 专属 sign/download 接口，见 §7.8）+ 集合成状态 chip（`图文版 / 完整版`）。
- 导出产物只保存到已配置的对象存储（未启用对象存储时提示先配置，同封面逻辑）；本地模式落 `DATA_DIR/drama/{drama_id}/`。

### 5.4 降级路径汇总（硬约束）

| 缺失能力 | 系统行为 |
|---|---|
| 未配置视频模型 | 视频 stage 不可进入（`pending_model`）；图文版合成照常；配置后可对任意已配音的集补跑视频 → 重新合成完整版，**不重跑剧本 / 图 / 配音** |
| 未配置图片模型 | ③④⑥ 的入口禁用 + warn 横幅「请先在设置激活图片模型」；①② 的纯文本部分（大纲设定 / 剧本分镜）照常可产出 |
| 未配置 TTS | ⑤ 禁用 + 横幅；①②③④ 照常，⑦ 图文版降级为「无音轨、按 duration_sec 静默时长」仍可导出 |
| LLM 失败 | ①② 按「自动重试 2 次（2s/8s 指数退避）→ 阶段 failed 可整段重试」处理；不产生部分入库（LLM 输出整体验证通过后才落库；`outline` 校验失败时不写入 `outline_json`，也不创建任何资产） |
| `outline` 引用完整性失败 | `script` 阶段整集失败并提示具体位置；已存在的前一版剧本与分镜保持不变（整批替换只在新的输出校验通过后才执行） |

### 5.5 设置项

「系统 → 设置」新增分组 **「AI漫剧」**，写入现有 `_EDITABLE_SETTINGS`：

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `DRAMA_ENABLED` | bool | true | 总开关（关闭后 `/api/drama/*` 生成类接口 404、队列不启动） |
| `DRAMA_QUEUE_CONCURRENCY` | int | 1 | 漫剧车道并发（同一项目内串行） |
| `DRAMA_SHOT_SECONDS` | int | 5 | 默认单镜时长（秒），用于推导镜数 |
| `DRAMA_MAX_SHOTS_PER_EPISODE` | int | 24 | 单集镜数硬上限 |
| `DRAMA_MAX_EPISODES` | int | 100 | 单项目集数上限（创建表单同校验） |
| `DRAMA_IMAGE_CONCURRENCY` | int | 2 | 分镜图 / 资产图生成并发 |
| `DRAMA_IMAGE_TIMEOUT_SECONDS` | int | 240 | 单图生成超时（与封面一致） |
| `DRAMA_VIDEO_TIMEOUT_SECONDS` | int | 1200 | 单镜视频轮询超时 |
| `DRAMA_BUDGET_CNY_PER_PROJECT` | float | 8.0 | 单项目成本熔断阈值（元）；覆盖单集图文版 ¥5–7 并留余量，避免第一集刚完成即熔断 |
| `DRAMA_MODEL_PRICES` | json | 见 §11.2 | 单价表（元 / 千token、元 / 张、元 / 千字、元 / 秒）；`image_per_call_by_model` / `video_per_sec_by_model` 按模型 id 覆盖 |
| `DRAMA_LLM_TIMEOUT` | int | 300 | 单次剧本 / 设定 LLM 调用超时（`outline` 输出四层、`script` 输出分场加分镜，均较长） |
| `DRAMA_PROMPT_VERSION` | str | `v1` | Prompt 版本号（写入账本） |
| `DRAMA_TASK_TIMEOUT_HOURS` | int | 6 | 单阶段任务超时（孤儿判定） |

「模型配置」分组新增（§6.3 视频模型激活机制）：

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `ACTIVE_VIDEO_PROVIDER` | str | 空 | 激活的视频厂商 id |
| `ACTIVE_VIDEO_MODEL` | str | 空 | 激活的视频模型 id |

---

## 6. 数据模型

新增 6 张表 + 扩展 `drama_projects`。全部 SQLAlchemy 2.0 `Mapped` 风格写入 `backend/app/db/models.py`；`owner_user_id` 统一 `nullable=True + ForeignKey("users.id", ondelete="SET NULL") + index=True`（与 `drama_projects` 现状一致；本项目 SQLite 未开启 `foreign_keys=ON`，删除语义靠 ORM relationship 显式处理）。

### 6.1 drama_projects 扩展列（旧库启动自动补列）

```sql
ALTER TABLE drama_projects ADD COLUMN status TEXT DEFAULT 'draft';          -- 已有；取值扩展见 §14.1
ALTER TABLE drama_projects ADD COLUMN source_type TEXT DEFAULT 'manual';     -- manual | inspiration | novel
ALTER TABLE drama_projects ADD COLUMN script_source_text TEXT;               -- 粘贴原著（可空，≤50000 字）
ALTER TABLE drama_projects ADD COLUMN narrator_voice_id TEXT;                -- 旁白音色（可空=TTS 厂商默认）
ALTER TABLE drama_projects ADD COLUMN budget_cny REAL DEFAULT 8.0;          -- 本项目预算（复制 DRAMA_BUDGET_CNY_PER_PROJECT 初值，可单独调）
ALTER TABLE drama_projects ADD COLUMN spent_cny REAL DEFAULT 0.0;           -- 已花费（含全部阶段）
ALTER TABLE drama_projects ADD COLUMN prompt_version TEXT;                   -- 创建时的 DRAMA_PROMPT_VERSION
ALTER TABLE drama_projects ADD COLUMN outline_json TEXT;                     -- ① 故事大纲（JSON，含 _sources；§8.1.1）；NULL = 尚未生成 outline
```

- `status` 取值扩展：`draft | in_production | ready | exported | blocked`（`blocked` 仅表示预算熔断，解除即回 `in_production`）。
- `outline_json` 非空表示项目级设定已存在，是 `outline` 阶段人工闸门的判断依据（§8.1.8）。

### 6.2 新增表

```sql
-- 集
CREATE TABLE drama_episodes (
  id VARCHAR(64) PRIMARY KEY,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index
  drama_id VARCHAR(64) NOT NULL,
  idx INTEGER NOT NULL,                       -- 1..N
  title VARCHAR(256) DEFAULT '',
  synopsis TEXT,
  prev_summary TEXT,                          -- 前情摘要（供下一集剧本 prompt）
  script_json TEXT,                           -- ⑤ 本集元信息（genre_taste/beats/atmosphere/carry_over/hook/asset_refs/target_duration_sec + _sources；§8.1.5）
  scenes_json TEXT,                           -- ⑤ 分场正文数组（供人阅读校对；§8.1.5）
  duration_actual_sec INTEGER,
  status VARCHAR(24) DEFAULT 'draft',         -- draft|scripted|assets_ready|shots_ready|voiced|video_ready|composed|exported|failed（9 值；视频子状态由 video_status 表达）
  video_status VARCHAR(24) DEFAULT 'pending_model',  -- pending_model|partial|ready|skipped
  shots_version INTEGER DEFAULT 0,            -- 分镜表乐观锁
  error TEXT,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_drama_episodes_drama_idx ON drama_episodes(drama_id, idx);

-- 角色 / 场景 / 道具资产（由 outline 阶段生成，按 kind+name 业务键 upsert，§8.1.8）
CREATE TABLE drama_assets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index
  drama_id VARCHAR(64) NOT NULL,
  kind VARCHAR(16) NOT NULL,                  -- character | scene | prop
  name VARCHAR(128) NOT NULL,                 -- 业务键的一半；项目内 kind+name 唯一
  gender VARCHAR(16),                         -- character：male | female | unknown
  role_type VARCHAR(32),                      -- 按 kind 解释：角色 protagonist|antagonist|supporting|functional；场景 interior|exterior；道具 key|ambience
  drama_function VARCHAR(256),                -- 在本剧的作用（三种 kind 通用）
  profile_json TEXT NOT NULL DEFAULT '{}',    -- 完整结构化设定 + _sources + _locked_by_user（§8.1.2–8.1.4）
  desc_json TEXT NOT NULL DEFAULT '{}',       -- 含 locked_prompt：出图文字锚的唯一来源（角色=memory_hook）
  voice_id VARCHAR(64),                       -- character：音色库音色 id
  image_path VARCHAR(512),                    -- 定妆图（对象存储 key / 本地路径）；prop 恒为空
  image_seed INTEGER,                         -- 固定 seed（§8.3）
  first_episode INTEGER,                      -- 首次出场集号
  key_episodes_json TEXT NOT NULL DEFAULT '[]', -- 关键集次数组
  status VARCHAR(16) DEFAULT 'draft',         -- draft | imaged | failed
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE INDEX ix_drama_assets_drama ON drama_assets(drama_id);
CREATE UNIQUE INDEX ux_drama_assets_drama_kind_name ON drama_assets(drama_id, kind, name);  -- id 稳定性依赖；旧库启动补建

-- 分镜
CREATE TABLE drama_shots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；不设列级 index，用复合索引
  drama_id VARCHAR(64) NOT NULL,
  episode_id VARCHAR(64) NOT NULL,
  idx INTEGER NOT NULL,                       -- 集内 1..M
  scene_no VARCHAR(16),                       -- 所属分场号（如 1-1），可空；与 drama_episodes.scenes_json 对照（§8.1.5）
  scene_desc VARCHAR(1024) NOT NULL,          -- 画面描述（出图主输入）
  asset_ids_json TEXT NOT NULL DEFAULT '[]',  -- 出场角色/场景/道具 asset id 数组
  scene_asset_id INTEGER,                     -- 主场景（冗余便于出图）
  emotion VARCHAR(32),                        -- calm|happy|sad|angry|fearful|surprised|disgusted|tense
  camera_move VARCHAR(32),                    -- static|push_in|pull_out|pan|tilt|shake
  duration_sec INTEGER DEFAULT 5,
  lines_json TEXT NOT NULL DEFAULT '[]',      -- [{speaker_asset_id|0=旁白, text, emotion}]
  image_prompt TEXT,                          -- 组装后的完整出图 prompt（复现用）
  image_path VARCHAR(512),
  image_seed INTEGER,
  image_status VARCHAR(16) DEFAULT 'pending', -- pending|ready|failed|stale
  audio_path VARCHAR(512),
  audio_status VARCHAR(16) DEFAULT 'pending', -- pending|ready|failed|stale
  video_task_id VARCHAR(128),
  video_path VARCHAR(512),
  video_status VARCHAR(16) DEFAULT 'pending', -- pending|submitted|rendering|ready|failed|skipped
  video_prompt TEXT,
  error TEXT,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_drama_shots_ep_idx ON drama_shots(episode_id, idx);
CREATE INDEX ix_drama_shots_drama_ep ON drama_shots(drama_id, episode_id);

-- 漫剧阶段任务（车道条目 + 断点）
CREATE TABLE drama_generation_task (
  id VARCHAR(64) PRIMARY KEY,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index
  drama_id VARCHAR(64) NOT NULL,
  episode_id VARCHAR(64),                     -- 可空：outline 为项目级任务，无 episode_id
  stage VARCHAR(16) NOT NULL,                 -- outline|script|assets|shots|tts|video|compose
  status VARCHAR(16) DEFAULT 'queued',        -- queued|running|success|failed|cancelled|blocked
  progress_json TEXT,                         -- {done,total,current_shot_id,...}
  cost_cny REAL DEFAULT 0.0,                  -- 本任务实际花费
  error TEXT,
  started_at DATETIME,
  finished_at DATETIME,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE INDEX ix_drama_task_drama ON drama_generation_task(drama_id, created_at);
CREATE INDEX ix_drama_task_status ON drama_generation_task(status);

-- 漫剧独立车道（仿 novel_queue_items；不复用 task_queue——其 kind/project_id 硬编码 prepare/build 且指向有声书 Project）
CREATE TABLE drama_queue_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id VARCHAR(64) NOT NULL,
  drama_id VARCHAR(64) NOT NULL,
  status VARCHAR(16) DEFAULT 'queued',        -- queued|running|done
  created_at DATETIME NOT NULL,
  started_at DATETIME,
  finished_at DATETIME
);
CREATE INDEX ix_drama_queue_status ON drama_queue_items(status);

-- 成本账本（独立表，仿 NovelLlmUsage；不复用 usage_events）
CREATE TABLE drama_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index
  drama_id VARCHAR(64) NOT NULL,
  episode_id VARCHAR(64),                    -- 可空（项目级调用如剧本前情摘要）
  stage VARCHAR(16) NOT NULL,                -- outline|script|assets|shots|tts|video|compose（outline 为项目级，episode_id 可空）
  model VARCHAR(128) NOT NULL DEFAULT '',
  kind VARCHAR(16) NOT NULL,                -- llm|image|tts|video
  calls INTEGER NOT NULL DEFAULT 0,
  chars INTEGER NOT NULL DEFAULT 0,          -- llm=字符/token 量纲、tts=字数、image=张数、video=秒数
  cost_cny REAL NOT NULL DEFAULT 0.0,
  estimated BOOLEAN NOT NULL DEFAULT 1,      -- 按单价表估算（=1）；有真实账单回填后置 0
  created_at DATETIME NOT NULL
);
CREATE INDEX ix_drama_usage_drama ON drama_usage(drama_id, created_at);
CREATE INDEX ix_drama_usage_episode ON drama_usage(episode_id);
```

成本账本说明：

- 账本为独立表 `drama_usage`（仿 `NovelLlmUsage`），**不复用** 有声书的 `usage_events`（其 `project_id` 语义指向有声书 Project，混用会造成账本口径污染）。
- 项目级 `drama_projects.spent_cny` 由 pipeline 在每次模型调用记账后累加（`drama_usage` 是明细，`spent_cny` 是聚合缓存，两者同事务写入）。
- `estimated=1` 表示按 `DRAMA_MODEL_PRICES` 单价估算；拿到真实厂商账单后可回填修正并置 0。

### 6.2.1 五层剧本结构的迁移（旧库启动自动执行）

现有部署已有 `drama_projects` / `drama_episodes` / `drama_assets` / `drama_shots` 四张表的数据，按 `session.py` 现有的 `_xxx_NEW_COLUMNS` 模式补列，按 `_NEW_INDEXES` 模式补索引：

| 表 | 新增列 | 索引 |
|---|---|---|
| `drama_projects` | `outline_json TEXT` | — |
| `drama_episodes` | `script_json TEXT`、`scenes_json TEXT` | — |
| `drama_assets` | `role_type VARCHAR(32)`、`drama_function VARCHAR(256)`、`profile_json TEXT DEFAULT '{}'`、`first_episode INTEGER`、`key_episodes_json TEXT DEFAULT '[]'` | `ux_drama_assets_drama_kind_name (drama_id, kind, name)` 唯一 |
| `drama_shots` | `scene_no VARCHAR(16)` | — |

存量数据处理：

- **已有项目没有 `outline_json`**：视为「尚未生成大纲」，可正常提交 `outline` 阶段；此前已生成的分镜、图片、配音保持可用，不强制重新生成。
- **补建唯一索引前先去重**：旧数据若存在同一项目下 `kind + name` 相同的资产（旧逻辑每次整批替换，理论上不会残留重复；防御性处理），保留 `id` 最小的一行，并把其余行引用（`drama_shots.asset_ids_json` / `scene_asset_id`）改指向保留行后再删除，避免加索引失败或引用悬空。
- **已有资产的 `profile_json` 为空**：不回填。下游读取时按空值兼容（§8.3 文字锚各片段为空则跳过）；用户重跑 `outline`（带 `force`）后补全，且保留原 `id`。
- **已有分镜的 `scene_no` 为空**：不影响出图与配音。

### 6.3 视频模型配置机制（硬约束 2）

- `PROVIDERS_CONFIG.providers[].models[]` 允许 `kind=video` 条目（与 `kind=llm|tts|image` 并列）；厂商卡片 UI 照现有卡片，添加模型行可选 kind 增加「视频」。
- 激活指针仿 LLM/TTS 双写机制：设置页「激活视频」卡片 → 写 `ACTIVE_VIDEO_PROVIDER` / `ACTIVE_VIDEO_MODEL`（`_EDITABLE_SETTINGS` 新增，组「模型配置」）+ 同步 `PROVIDERS_CONFIG.active.video = {provider_id, model_id}`。
- `config.get_active()` 扩展支持 `kind="video"`：优先读 `active.video`，回退扁平 `ACTIVE_VIDEO_*`（与 tts/llm 相同的 fallback 顺序）。
- **即使用户没有任何视频厂商 key，配置项、卡片、激活指针也要就位并可保存**；未激活时 `get_active("video")` 返回 `(None, None, None)`，前端据此显示「待配置视频模型」。
- 现有 `PUT /api/settings` 保存链路无需新接口；`ProviderModelsEditor` 增加「激活视频」区块（布局对齐「激活 LLM」）。
- **模型优先级（W54）**：实际取模型 `ACTIVE_VIDEO_MODEL`（设置页「激活视频」）优先，为空才回退 `DRAMA_VIDEO_MODEL`（AI漫剧组，脚本/高级覆盖），两者都空 → video 阶段 409；`PUT /api/providers` 保存「激活视频」时同步写 `DRAMA_VIDEO_MODEL`，避免两处脱节。
- **实现提醒**：`_parse_providers_config()` 的 active `setdefault` 目前只补 `image`，本次需 **4 处同步加 `"video": {}`**（空结构初始化、非 dict 解析失败回退结构、`setdefault` 默认 dict、active 默认模板）——漏任何一处都会在保存后重启时丢失 `active.video`。`get_active("video")` 的扁平 fallback 顺序照 tts/llm：`active.video` 优先 → `ACTIVE_VIDEO_PROVIDER / ACTIVE_VIDEO_MODEL` 回退。

---

## 7. API 设计

全部挂 `/api` 前缀 + `get_current_user` 鉴权，沿用 `drama_routes.py`；权限守卫复用 `_get_checked`（owner 或 admin）。

### 7.1 项目列表

`GET /api/drama/projects?page=1&page_size=20&status=&genre_major=&q=`

响应含 `drama_public` 字段 + `status` / `episodes_target` / `episodes_done`（终态集数）/ `spent_cny`。

### 7.2 创建 / 编辑项目

- `POST /api/drama/projects`：现有接口扩展请求体：`source_type`、`script_source_text`（≤50000 字）、`narrator_voice_id`；其余字段不变；幂等规则不变（`source_inspiration_id` 唯一索引）。**不校验视频模型存在**（硬约束：配置先行）。
- `PATCH /api/drama/projects/{id}`：可编辑 `title / logline / audience / genre_major / genre_minor / theme / hook / style / episodes_target / duration_target_sec / aspect_ratio / narrator_voice_id / budget_cny`；`episodes_target` 只允许调大或维持（调小时若已有更高集号则 422）。
- `POST /api/drama/projects/{id}/episodes`：追加一集（`idx=N+1`），不入队生成。

### 7.3 工作台读取

- `GET /api/drama/projects/{id}`：项目详情（含 `outline_json`，尚无则为 `null`）+ 集（`id/idx/title/status/duration_actual_sec/video_status`）+ 资产列表（含 `kind=prop`；每条带 `profile_json`、`role_type`、`first_episode`、`key_episodes`）+ `spent_cny/budget_cny` + 当前队列状态。
- `GET /api/drama/episodes/{ep_id}`：集详情（含 `script_json`、`scenes_json`）+ 全部分镜（含 `scene_no`、图 / 音 / 视频路径与状态、`shots_version`）。
- `GET /api/drama/projects/{id}/assets`、`PATCH /api/drama/assets/{asset_id}`（编辑 `profile_json` 内的字段 / `voice_id` / `name`）、`POST /api/drama/assets/{asset_id}/regenerate-image`（重生成定妆图，seed offset +1；`kind=prop` 调用时返回 422「道具不出定妆图」）。
- `PATCH /api/drama/assets/{asset_id}` 的行为约定：请求体中的字段合并进 `profile_json`；被写入的字段名同时追加到 `profile_json._locked_by_user`，之后重跑 `outline`（含 `force`）不会覆盖这些字段。修改角色 `memory_hook`、场景或道具的 `locked_prompt` 时，同步更新 `desc_json.locked_prompt`，保持出图文字锚一致。

### 7.4 阶段执行（借鉴 novel 的 submit→claim→执行 模式）

`POST /api/drama/projects/{id}/stage/{stage}`，body `{"episode_id": "..."}`（`stage=outline` 时不需要 `episode_id`，可省略）：

- 队列执行**借鉴** novel 的 submit → claim → 执行三段模式；**返回格式 drama 自定**（`202 + task_id`），不绑定 novel 的响应结构与状态命名。
- `stage ∈ outline | script | assets | shots | tts | video | compose`
- `outline`（项目级）：请求可带查询参数 `?force=true`。项目已有 `outline_json` 且未带 `force` 时返回 `409 {"detail":"项目设定已存在，如需重新生成请显式确认"}`。同一项目已有 `queued|running` 的 `outline` 任务时返回 409。
- 校验依赖链（不满足 422 + `detail`）：
  - `script`：项目须已有 `outline_json`（否则「请先生成大纲与设定」），且集状态为 `draft`；
  - `assets`：集状态为 `scripted`；
  - `shots`：集状态为 `assets_ready`（资产未全部出图允许，但角色一致性下降，前端提示）；
  - `tts`：集状态为 `shots_ready`；
  - `video`：激活视频模型（否则 409 `{"detail":"未配置视频模型"}`，见 §7.7 状态接口）且集状态为 `voiced`；
  - `compose`：集状态为 `voiced`（图文版）或 `video_ready`（完整版）。
- 同一集同一阶段有 `queued|running` 任务时返回 409「本集该阶段已有任务在运行」；不同集、不同阶段可并行入队（车道并发 `DRAMA_QUEUE_CONCURRENCY`，默认 1 = 全项目串行）。
- 成功 `202 {"task_id": "..."}`；任务完成后阶段状态与产物状态落库（§8 管线）。

### 7.5 分镜编辑（HITL）

`PATCH /api/drama/episodes/{ep_id}/shots`

```json
{ "shots_version": 3, "shots": [ {"id": 101, "scene_desc": "...", "lines": [...], "emotion": "tense", "camera_move": "push_in", "duration_sec": 5, "asset_ids": [1,2], "scene_asset_id": 9} ] }
```

- 乐观锁：`shots_version` 不匹配 → 409；保存成功版本 +1。
- 改动过的镜：`image_status/audio_status` 置 `stale`（已有图 / 音保留展示，黄点提示重新生成；`shots` / `tts` 阶段重跑时 stale 镜优先、ready 镜跳过）。

### 7.6 单元重试

- `POST /api/drama/shots/{id}/regenerate-image` → 重生成单镜图（seed offset +1，202）。
- `POST /api/drama/shots/{id}/regenerate-audio` → 重配单镜音。
- `POST /api/drama/shots/{id}/regenerate-video` / `POST /api/drama/shots/{id}/skip-video`（跳过后合成回退静帧）。

### 7.7 状态、队列与成本

- `GET /api/drama/status`：`{"enabled": true, "video_active": false, "image_active": true, "queued": 0, "running": null}`；前端启动时拉取决定横幅与步骤徽标。
- `GET /api/drama/projects/{id}/tasks?page=`：阶段任务历史（stage / status / progress / cost / error）。
- `GET /api/drama/projects/{id}/usage`：按 stage 聚合 `drama_usage`（calls / chars / cost 合计，含 estimated 标记）。
- `POST /api/drama/projects/{id}/unblock`：预算熔断后手动解除（要求 `budget_cny > spent_cny`，或先 PATCH 调大预算）。
- 任务 `cancel`：`POST /api/drama/tasks/{task_id}/cancel`（当前单元完成后停，产物保留）。

### 7.8 产物访问

- 图片与资产文件：**沿用封面（cover）模式**——对象存储私有读 + 签名直链，浏览器凭登录态读取；本地模式直接由服务端静态返回。
- MP4 成片：**新建 drama 专属 sign/download 接口** `GET /api/drama/episodes/{ep_id}/download?variant=storyboard|full`——本地模式返回 `FileResponse`，对象存储模式 302 临时签名直链（有效期沿用封面一小时口径）；接口内校验 owner/admin，**不**复用 `/media` 按文件名反查归属的机制。
- 播放 / 下载在点击时才签发 URL（与有声书「点击才签发」原则一致）。

### 7.9 项目删除

`DELETE /api/drama/projects/{id}`：

- 鉴权：owner 或 admin（复用项目归属校验，不依赖行上 `owner_user_id`）。
- 同一事务内**显式级联删除**（SQLite 未开 foreign_keys）：`drama_shots` → `drama_assets`
  → `drama_episodes` → `drama_generation_task` → `drama_queue_items` → `drama_usage`
  → `drama_projects`。
- 删除前把该项目未完成的任务/队列项（`queued|running|blocked`）置 `cancelled`，
  避免车道 worker 继续推进已删项目；已运行的单元在找不到行时自行终止。
- 事务提交后清理本地产物目录 `{DATA_DIR}/drama/{id}/`（shots / audio / assets / compose）；
  删除失败只记 warning，不回滚数据库。
- 项目不存在返回 404；成功返回 `{"ok": true, "drama_id": "..."}`。

---

## 8. 生成管线

`backend/app/services/drama/`：`prompts.py / schemas.py / outline.py / script.py / assets.py / shots.py / tts.py / video.py / compose.py / pipeline.py / queue.py`。

### 8.1 剧本阶段：五层结构化剧本（outline.py + script.py）

剧本阶段从「集 + 分镜」扩展为**五层结构**。每个字段都是给下游机器消费的输入（配音 / 出图 / 分镜 / 道具一致性），不是给人读的文章。五层分两个阶段生成：

| 层 | 内容 | 生成阶段 | 粒度 | 落库 |
|---|---|---|---|---|
| ① 故事大纲 | 简介、看点、主角、阻力、口味、集数、时长、模式、来源 | `outline` | 项目级，一次 | `drama_projects.outline_json` |
| ② 人物小传 | 每人一条，12 个字段 | `outline` | 项目级，一次 | `drama_assets(kind=character)` |
| ③ 场景设计 | 每场景一条，5 个字段 | `outline` | 项目级，一次 | `drama_assets(kind=scene)` |
| ④ 道具设计 | 每道具一条，5 个字段 | `outline` | 项目级，一次 | `drama_assets(kind=prop)` |
| ⑤ 分集剧本 | 每集一条，含节拍、钩子、关联资产、分场正文 | `script` | 每集一次 | `drama_episodes` + `drama_shots` |

阶段顺序（共 7 步）：`outline`（项目级）→ `script`（每集）→ `assets`（只出定妆图）→ `shots` → `tts` → `video` → `compose`。

- LLM：`get_llm()` + JSON mode + Pydantic 校验（失败自动重试 2 次：2s/8s）。
- 校验失败不落半成品（同 §8.6 有声书精神）。
- **来源标注原则**：每层每个字段都标「用户指定」或「Agent 判断」。用户在新建弹窗填写或粘贴的原文**逐字保留**，Agent 不得改写；Agent 推断的内容不得写成用户要求。落库时来源随字段一起存（见 §8.1.8 的 `_sources`）。

#### 8.1.1 ① 故事大纲（项目级）

| 字段 | 含义 | 来源 | 约束 |
|---|---|---|---|
| `synopsis` | 故事简介 | Agent 判断 | 必填，≤800 字 |
| `selling_points` | 核心看点 | Agent 判断 | 必填，2–5 条，每条 ≤40 字 |
| `protagonist` | 主角（一句话） | Agent 判断（已有 `protagonist_json` 时以其为准） | 必填，≤80 字 |
| `antagonist_force` | 主要阻力（一句话） | Agent 判断 | 必填，≤80 字 |
| `genre_taste` | 题材与口味 | 用户指定（取 `genre_major` / `genre_minor` / 受众），口味描述为 Agent 判断 | 必填，≤120 字 |
| `total_episodes` | 总集数 | 用户指定（取 `episodes_target`） | ≥1，**Agent 不得更改** |
| `episode_duration_sec` | 单集时长（秒） | 用户指定（取 `duration_target_sec`） | 30–600，**Agent 不得更改** |
| `creation_mode` | 创作模式：`original` 原创 / `adaptation` 改编 | 用户指定（`script_source_text` 非空即 `adaptation`，否则 `original`） | 枚举，**Agent 不得更改** |
| `source_note` | 来源说明 | 用户指定（有原著时记录「改编自用户提供的原文」；原创为空） | ≤200 字 |

#### 8.1.2 ② 人物小传（项目级，每人一条 → `drama_assets.kind=character`）

| 字段 | 含义 | 来源 | 约束 |
|---|---|---|---|
| `name` | 人物名 | Agent 判断（用户在 `protagonist_json` 中已命名时沿用） | 必填，≤40 字，项目内角色名唯一 |
| `role_type` | 类型：`protagonist` 主角 / `antagonist` 对手 / `supporting` 配角 / `functional` 功能性 | Agent 判断 | 枚举 |
| `profile` | 人物设定 | Agent 判断 | 必填，≤300 字 |
| `drama_function` | 在本剧的作用 | Agent 判断 | 必填，≤120 字 |
| `tags` | 标签 | Agent 判断 | 0–6 个，每个 ≤12 字 |
| `speech_style` | 语言风格 | Agent 判断 | 必填，≤120 字；下游 TTS 表演提示输入 |
| `speech_flaw` | 说话的破绽 | Agent 判断 | 必填，≤80 字；下游 TTS 表演提示输入（口头禅、结巴、用词习惯等） |
| `memory_hook` | 设定记忆点 | Agent 判断 | 必填，30–80 字；**出图一致性锚点**，即 `locked_prompt` |
| `arc` | 弧光 | Agent 判断 | 必填，≤150 字 |
| `under_pressure` | 被逼急时怎么做 | Agent 判断 | 必填，≤100 字；下游 TTS 表演提示输入 |
| `addressing_rules` | 称呼规则 | Agent 判断 | 必填，≤120 字；下游 TTS 表演提示输入（谁叫谁什么） |
| `first_episode` | 首次出场（第几集） | Agent 判断 | ≥1 的整数 |
| `key_episodes` | 关键集次 | Agent 判断 | 集号数组，可为空，每个 ≥1 |
| `gender` | 性别 | Agent 判断 | `male` / `female` / `unknown`；沿用现有列，供音色推荐 |

#### 8.1.3 ③ 场景设计（项目级，每场景一条 → `drama_assets.kind=scene`）

| 字段 | 含义 | 来源 | 约束 |
|---|---|---|---|
| `name` | 场景名 | Agent 判断 | 必填，≤40 字，项目内场景名唯一 |
| `scene_type` | 类型：`interior` 内景 / `exterior` 外景 | Agent 判断 | 枚举 |
| `drama_function` | 戏剧作用 | Agent 判断 | 必填，≤120 字 |
| `action_constraints` | 空间对行动的限制 | Agent 判断 | 必填，≤150 字；**分镜构图约束**（如「沙发与电视之间留有通道」） |
| `reusable_positions` | 可复用动作位置 | Agent 判断 | 必填，≤150 字；**跨镜复用**，同一场景的不同镜头引用相同位置描述，避免反复出图漂移 |
| `first_episode` | 首次出场 | Agent 判断 | ≥1 的整数 |
| `key_episodes` | 关键集次 | Agent 判断 | 集号数组，可为空 |
| `locked_prompt` | 场景外观锚描述 | Agent 判断 | 必填，30–80 字（沿用现有 `desc_json.locked_prompt`） |

#### 8.1.4 ④ 道具设计（项目级，每道具一条 → `drama_assets.kind=prop`）

| 字段 | 含义 | 来源 | 约束 |
|---|---|---|---|
| `name` | 道具名 | Agent 判断 | 必填，≤40 字，项目内道具名唯一 |
| `prop_type` | 类型：`key` 关键道具 / `ambience` 氛围道具 | Agent 判断 | 枚举 |
| `drama_function` | 戏剧作用 | Agent 判断 | 必填，≤120 字 |
| `usage_boundary` | 使用边界 | Agent 判断 | 必填，≤150 字；**防止下游生成滥用道具**（如「手机只承担接收现实约束，不能联系外界」） |
| `first_episode` | 首次出场 | Agent 判断 | ≥1 的整数 |
| `key_episodes` | 关键集次 | Agent 判断 | 集号数组，可为空 |
| `locked_prompt` | 道具外观锚描述 | Agent 判断 | 必填，30–80 字；**道具不出定妆图**，出图时只用此文字锚 |

#### 8.1.5 ⑤ 分集剧本（每集一条 → `drama_episodes` + `drama_shots`）

`script` 阶段**一次 LLM 调用**同时产出本集的分场正文与逐镜分镜（分场是粗粒度叙事、分镜是细粒度执行，同一次生成上下文最完整；拆成两次会多花一倍 token 且容易前后不一致）。

| 字段 | 含义 | 来源 | 约束 | 落库 |
|---|---|---|---|---|
| `idx` | 集号 | 用户指定（当前集） | 与请求的集一致 | `drama_episodes.idx`（已有） |
| `title` | 本集标题 | Agent 判断 | 必填，≤60 字 | `drama_episodes.title`（已有） |
| `target_duration_sec` | 目标时长 | 用户指定（取项目 `duration_target_sec`） | 与项目值一致，**Agent 不得更改** | 不单独落库，校验用 |
| `genre_taste` | 题材与口味 | 继承①，Agent 可补本集口味 | 必填，≤120 字 | `drama_episodes.script_json` |
| `beats` | 节拍序列 | Agent 判断 | 必填，3–12 条，每条 ≤60 字 | `drama_episodes.script_json` |
| `atmosphere` | 核心氛围 | Agent 判断 | 必填，≤80 字 | `drama_episodes.script_json` |
| `carry_over` | 本集承接（上集钩子回收） | Agent 判断 | 首集可为空，其余必填，≤150 字 | `drama_episodes.script_json` |
| `hook` | 本集钩子（下集引子） | Agent 判断 | 必填，≤150 字 | `drama_episodes.script_json` |
| `asset_refs` | 关联资产：引用的角色 / 场景 / 道具 id | Agent 判断 | 必填，至少 1 个角色；**引用完整性校验**见 §8.1.7 | `drama_episodes.script_json` |
| `synopsis` | 剧情梗概 | Agent 判断 | 必填，≤300 字 | `drama_episodes.synopsis`（已有） |
| `scenes` | 分场正文 | Agent 判断 | 必填，1–12 场 | `drama_episodes.scenes_json` |
| `shots` | 逐镜分镜 | Agent 判断 | 6–`DRAMA_MAX_SHOTS_PER_EPISODE` 镜，字段同现有结构 | `drama_shots`（已有，不变） |

分场正文 `scenes[]` 每场字段：

| 字段 | 含义 | 约束 |
|---|---|---|
| `scene_no` | 场号，如 `1-1`（集号-场序） | 必填，格式 `^\d+-\d+$`，集内唯一且递增 |
| `scene_asset_id` | 场景（引用 ③ 场景资产 id） | 必填，须存在于项目场景清单 |
| `time` | 时间（如「夜」「黄昏」） | 必填，≤20 字 |
| `characters` | 出场人物（引用 ② 角色资产 id 数组） | 至少 1 个，均须存在于项目角色清单 |
| `content` | 内容（本场发生的事） | 必填，≤400 字 |

分镜 `shots[]` 保持现有字段与落库方式不变（`idx / scene_desc / asset_ids / scene_asset_id / emotion / camera_move / duration_sec / lines`），新增一条约束：每个分镜新增可选 `scene_no`，指向其所属的分场，用于分场与分镜的对照；未提供时为空，不影响出图。`asset_ids` 现在可以包含道具资产 id（出图时道具只拼 `locked_prompt` 文字锚，不附参考图）。

#### 8.1.6 分层生成策略（控制 token 成本）

五层体积大，按「项目级一次、每集一次」分层，避免每集重复生成项目级内容：

1. **`outline` 阶段（项目级，只跑一次）**：一次 LLM 调用产出 ①②③④。输入为项目元数据与（若有）`script_source_text` 节选；输出整体校验后落库。项目级内容**只在此时生成**，之后所有集共享。
2. **`script` 阶段（每集一次）**：输入为项目级四层的**压缩摘要**（每位角色只取 `name / role_type / speech_style / speech_flaw / under_pressure / addressing_rules / memory_hook`，每个场景只取 `name / action_constraints / reusable_positions`，每个道具只取 `name / usage_boundary`），不回灌完整小传；加上当前集号、`prev_summary`、节奏规则。输出只含本集 ⑤。
3. **`assets` 阶段不再调用 LLM 生成设定**，只读取已有 `drama_assets` 出定妆图（见下「与现有实现的变化」）。
4. 压缩摘要的组装是确定性代码，不经 LLM，不产生 token 成本。

**与现有实现的变化（必须改）**：

- 现有 `assets.py` 中「LLM 汇总角色 / 场景清单 → 先删旧资产 → 整批替换」的逻辑**必须删除**。资产设定改由 `outline` 阶段产出；`assets` 阶段只负责出图。
- `script.py` 的 LLM 调用改为在原有分镜输出上**增加**分场正文与本集元信息，仍是一次调用。
- 现有 `SCRIPT_PROMPT` 中「本集尚无资产 id 时按角色名占位：1=主角，2=第二角色」的占位规则**作废**——资产 id 在 `outline` 阶段已确定，`script` 必须引用真实 id。

#### 8.1.7 LLM 输出 JSON Schema 与校验规则

以下结构可直接作为 Pydantic 模型依据。字段名即落库键名。

```json
// outline 阶段输出（项目级，一次）
{
  "outline": {
    "synopsis": "故事简介",
    "selling_points": ["看点1", "看点2"],
    "protagonist": "主角一句话",
    "antagonist_force": "主要阻力一句话",
    "genre_taste": "题材与口味",
    "creation_mode": "original | adaptation",
    "source_note": "来源说明，原创为空"
  },
  "characters": [
    {
      "name": "角色名", "role_type": "protagonist", "gender": "male",
      "profile": "人物设定", "drama_function": "在本剧的作用",
      "tags": ["标签"],
      "speech_style": "语言风格", "speech_flaw": "说话的破绽",
      "memory_hook": "设定记忆点（30–80 字）", "arc": "弧光",
      "under_pressure": "被逼急时怎么做", "addressing_rules": "称呼规则",
      "first_episode": 1, "key_episodes": [1, 5]
    }
  ],
  "scenes": [
    {
      "name": "场景名", "scene_type": "interior",
      "drama_function": "戏剧作用", "action_constraints": "空间对行动的限制",
      "reusable_positions": "可复用动作位置", "locked_prompt": "外观锚描述（30–80 字）",
      "first_episode": 1, "key_episodes": []
    }
  ],
  "props": [
    {
      "name": "道具名", "prop_type": "key",
      "drama_function": "戏剧作用", "usage_boundary": "使用边界",
      "locked_prompt": "外观锚描述（30–80 字）",
      "first_episode": 1, "key_episodes": []
    }
  ]
}
```

```json
// script 阶段输出（每集一次）
{
  "idx": 1,
  "title": "本集标题",
  "target_duration_sec": 90,
  "genre_taste": "本集题材与口味",
  "beats": ["节拍1", "节拍2", "节拍3"],
  "atmosphere": "核心氛围",
  "carry_over": "上集钩子回收，首集为 null",
  "hook": "本集钩子",
  "asset_refs": { "character_ids": [1, 2], "scene_ids": [9], "prop_ids": [15] },
  "synopsis": "剧情梗概",
  "scenes": [
    { "scene_no": "1-1", "scene_asset_id": 9, "time": "夜", "characters": [1], "content": "本场内容" }
  ],
  "shots": [
    {
      "idx": 1, "scene_no": "1-1",
      "scene_desc": "画面描述", "asset_ids": [1, 15], "scene_asset_id": 9,
      "emotion": "calm", "camera_move": "static", "duration_sec": 5,
      "lines": [{ "speaker_asset_id": 0, "text": "台词", "emotion": "calm" }]
    }
  ],
  "prev_summary": "本集结尾的前情摘要（供下一集用）"
}
```

校验规则（Pydantic 字段校验 + 落库前整体校验；任一不通过即视为本次生成失败，按 §8.1 重试，**不静默跳过、不落半成品**）：

| 类别 | 规则 | 违反时 |
|---|---|---|
| 必填 | 各层表中标注「必填」的字段不得为空字符串、空数组或 `null` | 校验失败 |
| 长度 | 按各层表「约束」列的字符上限；超限直接判失败，不截断（截断会破坏下游一致性锚） | 校验失败 |
| 枚举 | `role_type` / `scene_type` / `prop_type` / `creation_mode` / `gender` / `emotion` / `camera_move` 取值限定 | 校验失败 |
| 锚描述 | `memory_hook`、场景与道具的 `locked_prompt` 长度 30–80 字 | 校验失败 |
| 业务键唯一 | 同一项目内 `kind + name` 唯一（角色名之间、场景名之间、道具名之间各自唯一） | 校验失败 |
| 用户指定字段 | `total_episodes` / `episode_duration_sec` / `creation_mode` / `target_duration_sec` 的权威值来自项目本身，不由 LLM 决定。其中 `total_episodes` 与 `episode_duration_sec` **不向 LLM 索取**，由代码从项目字段写入 `outline_json`；`creation_mode` 与 `target_duration_sec` 在 LLM 输出中出现，必须等于项目当前值 | `creation_mode` / `target_duration_sec` 不一致即校验失败（Agent 越权改写） |
| **引用完整性** | ⑤ 的 `asset_refs`、`scenes[].scene_asset_id`、`scenes[].characters`、`shots[].asset_ids`、`shots[].scene_asset_id` 中每个 id，必须存在于本项目 `drama_assets` 中对应 `kind` 的清单；`character_ids` 与 `characters` 只能指向 `character`，`scene_ids` / `scene_asset_id` 只能指向 `scene`，`prop_ids` 与 `shots[].asset_ids` 中的道具只能指向 `prop` | **报明确错误并终止**：`引用完整性校验失败：第 2 场 characters 含不存在的角色 id 7`；不静默跳过 |
| 分场与分镜对应 | `shots[].scene_no` 若非空，必须等于 `scenes[]` 中已有的场号 | 校验失败 |
| 集号 | 分场 `scene_no` 的集号前缀必须等于本集 `idx` | 校验失败 |

#### 8.1.8 落库映射

**道具复用 `drama_assets` 表并新增 `kind=prop`，不新建表**。理由：道具与角色、场景同构（名称、设定、戏剧作用、首次出场、关键集次、外观锚），下游消费方式一致（出图时拼 `locked_prompt`）；差异只在不出定妆图，用 `image_path` 留空表达即可，无需新表。

| LLM 输出 | 落库位置 | 说明 |
|---|---|---|
| `outline.*` | `drama_projects.outline_json`（新列，JSON） | 整体存为 JSON；其中 `total_episodes` 与 `episode_duration_sec` 由代码从 `episodes_target` / `duration_target_sec` 写入（LLM 不输出这两项）；用户指定字段同时保留在原列，以原列为准 |
| `characters[]` | `drama_assets` 一行，`kind='character'` | `name` / `gender` 进原列；其余字段进 `profile_json`（新列）；`memory_hook` 同时写入 `desc_json.locked_prompt` |
| `scenes[]` | `drama_assets` 一行，`kind='scene'` | `name` 进原列；其余字段进 `profile_json`；`locked_prompt` 写入 `desc_json.locked_prompt` |
| `props[]` | `drama_assets` 一行，`kind='prop'` | 同上；`image_path` 恒为空 |
| ⑤ `title` / `synopsis` / `prev_summary` | `drama_episodes` 原列 | 不变 |
| ⑤ `genre_taste` / `beats` / `atmosphere` / `carry_over` / `hook` / `asset_refs` / `target_duration_sec` | `drama_episodes.script_json`（新列，JSON） | 本集元信息整体存为 JSON |
| ⑤ `scenes[]` | `drama_episodes.scenes_json`（新列，JSON） | 分场正文，供人阅读校对 |
| ⑤ `shots[]` | `drama_shots` | 沿用现有列与落库方式；新增 `scene_no` 列（可空） |
| 各字段的来源标注 | 与字段同层存储：项目级存入 `outline_json._sources` 与 `profile_json._sources`，集级存入 `script_json._sources` | `_sources` 为 `{字段名: "user" | "agent"}` |

`drama_assets` 需新增的列：

| 列 | 类型 | 说明 |
|---|---|---|
| `profile_json` | TEXT，默认 `{}` | 该资产的完整结构化设定（人物 12 字段 / 场景 5 字段 / 道具 5 字段）+ `_sources` |
| `role_type` | VARCHAR(32)，可空 | 角色：`protagonist` / `antagonist` / `supporting` / `functional`；场景：`interior` / `exterior`；道具：`key` / `ambience`。按 `kind` 解释，便于列表筛选 |
| `first_episode` | INTEGER，可空 | 首次出场集号 |
| `key_episodes_json` | TEXT，默认 `[]` | 关键集次数组 |
| `drama_function` | VARCHAR(256)，可空 | 在本剧的作用（三种 kind 通用） |

`desc_json.locked_prompt` 保留并继续作为出图文字锚的唯一来源（现有 `shots.py` 只读这一处，不改其消费逻辑）。`profile_json` 是完整设定的权威来源，`locked_prompt` 是其中面向出图的投影。

**id 稳定性（硬要求）**：`outline` 生成资产时以「`kind + name`」为业务键去重。重跑 `outline` 时，已存在的资产**保留原 id、只更新字段**，不删除重建。原因是前面各集的分镜图与配音通过资产 id 引用角色，删除重建会让这些引用悬空。为此需要：

- `drama_assets` 新增唯一索引 `ux_drama_assets_drama_kind_name (drama_id, kind, name)`，旧库启动时补建。
- 落库逻辑为「按业务键 upsert」：存在则更新 `profile_json` / `desc_json.locked_prompt` / `role_type` / `first_episode` / `key_episodes_json` / `drama_function`，不存在则插入。`voice_id`、`image_path`、`image_seed`、`status` 在重跑时**不覆盖**。

**人工闸门**：项目已有 `outline_json` 时，再次提交 `outline` 默认返回 `409 {"detail":"项目设定已存在，如需重新生成请显式确认"}`；带 `?force=true` 才整批重建。force 重建同样遵守 id 稳定性（按业务键更新而非删除重建），且不覆盖用户手动编辑过的字段——`profile_json` 中被用户通过 `PATCH /api/drama/assets/{id}` 改过的字段视为已锁定，重建时跳过（实现方式：`PATCH` 时把改动的字段名记入 `profile_json._locked_by_user` 数组）。新项目首次生成 `outline` 不需要 `force`。

#### 8.1.9 字段 → 下游消费者

下游各阶段对剧本字段的消费方式。「现状」指当前代码已经这样用；「本期新增」指本次需要把该字段接入消费方。

| 字段 | 消费阶段 | 怎么用 | 状态 |
|---|---|---|---|
| `outline.synopsis` / `selling_points` | `script` | 作为每集剧本 prompt 的项目背景（压缩后） | 本期新增 |
| `outline.total_episodes` / `episode_duration_sec` | `script` | 决定节拍密度与镜数；校验 LLM 未越权改写 | 现状（镜数推导）+ 本期新增（校验） |
| 角色 `memory_hook`（= `locked_prompt`） | `shots` | 拼入分镜图 prompt 的文字锚；`assets` 阶段据此出定妆图 | 现状 |
| 角色 `memory_hook` | `assets` | 定妆图 prompt 主体 | 现状 |
| 角色 `speech_style` / `speech_flaw` / `under_pressure` / `addressing_rules` | `tts` | 组装成该角色的表演提示，合成该角色台词时作为上下文下发；`addressing_rules` 用于校验台词中的称呼是否合规，不合规在集详情提示 | 本期新增 |
| 角色 `gender` | `assets` | 音色推荐按性别筛选 | 现状 |
| 角色 `first_episode` / `key_episodes` | `script` | 生成某集时，只把「首次出场 ≤ 本集」的角色纳入候选，减少无关角色干扰；本集是某角色关键集时在 prompt 中强调其弧光节点 | 本期新增 |
| 角色 `arc` / `drama_function` | `script` | 决定本集该角色的行为边界与节拍安排 | 本期新增 |
| 角色 `role_type` | 前端（后补） | 设定页分组展示 | 后补 |
| 场景 `locked_prompt` | `shots` / `assets` | 分镜图场景文字锚；场景定妆图 prompt 主体 | 现状 |
| 场景 `action_constraints` | `shots` | 拼入分镜图 prompt 作为构图约束（位于画面描述之后） | 本期新增 |
| 场景 `reusable_positions` | `shots` | 同一场景的多个分镜共用同一段位置描述，减少跨镜漂移；拼入 prompt | 本期新增 |
| 场景 `scene_type` | `shots` | 映射为光线 / 环境提示词片段（内景 / 外景） | 本期新增 |
| 场景 `first_episode` / `key_episodes` | `script` | 同角色，限定本集可用场景 | 本期新增 |
| 道具 `locked_prompt` | `shots` | 分镜引用该道具时拼入 prompt 文字锚；**不附参考图** | 本期新增 |
| 道具 `usage_boundary` | `script` | 写入剧本 prompt，约束 LLM 不得让道具越界使用；校验时若分镜内容明显越界则在集详情提示（提示级，不阻断） | 本期新增 |
| 道具 `prop_type` | `shots` | `ambience` 道具不单独占用 `asset_ids` 槽位之外的任何资源（无图、无音） | 本期新增 |
| ⑤ `beats` / `hook` / `carry_over` / `atmosphere` | `script`（下一集） | 下一集生成时，上一集的 `hook` 即本集 `carry_over` 的依据，写入 prompt 保证钩子回收 | 本期新增 |
| ⑤ `asset_refs` | `script` 落库前 | 引用完整性校验 | 本期新增 |
| ⑤ `scenes[]` | 前端（后补） | 分场正文阅读校对 | 后补 |
| ⑤ `shots[]`（`scene_desc` / `asset_ids` / `scene_asset_id` / `emotion` / `camera_move`） | `shots` | 分镜图生成 | 现状 |
| ⑤ `shots[].lines[]`（`speaker_asset_id` / `text` / `emotion`） | `tts` | 按说话人取音色、按情绪合成 | 现状 |
| ⑤ `shots[].lines[].text` | `compose` | 生成台词字幕 | 现状 |
| ⑤ `shots[].scene_no` | 前端（后补） | 分场与分镜对照展示 | 后补 |

视频阶段（`video`）本期**不接入**任何新增字段，维持现有「首帧 + 运动提示词」逻辑不变。

#### 8.1.10 分期落地

| 期 | 内容 |
|---|---|
| **本期** | ①–⑤ 的 Pydantic schema 与校验（含引用完整性、业务键唯一、用户指定字段保护）；`outline` 阶段（队列、依赖链、人工闸门 `force`）；按业务键 upsert 与 id 稳定性；`assets` 阶段改为只出图；`script` 阶段一次调用产出分场 + 分镜；落库映射涉及的列与索引；下游 `shots` / `tts` / `script` 接入标注为「本期新增」的字段；对应单元测试 |
| **后补** | 前端展示五层内容（大纲页、人物 / 场景 / 道具设定卡、分场正文面板、分场与分镜对照）；来源标注的可视化（区分「用户指定」与「Agent 判断」） |
| **不扩展** | 视频环节不接入新增字段；道具不出定妆图 |

后补期间，五层数据已可通过 `GET /api/drama/projects/{id}` 与 `GET /api/drama/episodes/{ep_id}` 读取，前端现有页面不受影响。

### 8.2 资产定妆图（assets.py）

- 本阶段不再调用 LLM，也不再增删 `drama_assets` 行。人物 / 场景 / 道具的设定由 `outline` 阶段生成（§8.1.2–8.1.4）；`assets` 阶段只读取已有资产并出图。
- 出图范围：`kind=character` 与 `kind=scene` 且 `image_path` 为空的资产。`kind=prop` 不出图（跳过，不计数、不报错）。
- 出图：经 `BaseImageProvider`（从 `cover.py` 图片调用核心抽成，见 §8.3）调用当前激活图片模型（`get_active("image")`；AIHubMix Gemini 原生接口优先，支持参考图通道时定妆图可作后续镜的参考），画幅按项目 `aspect_ratio`；seed = `hash(drama_id + asset_id)`。定妆图 prompt 由 `desc_json.locked_prompt` 加项目风格拼成。
- 角色 → 音色推荐：复用现有 voice_recommender 模式（按 `gender` 从当前激活厂商音色库推荐 + 排除旁白）；只对 `voice_id` 为空的角色执行，不覆盖用户已选音色。
- 道具的 `locked_prompt` 只在分镜图 prompt 中作为文字锚使用（§8.3），不附参考图。

### 8.3 一致性策略（分镜图，shots.py）

按行业共识三锚定，工程上全部确定性可复现：

1. **文字锚**：`image_prompt = 风格基底模板(style_base) + 画面描述 + 场景约束 + 出场角色各自 locked_prompt + 出场道具各自 locked_prompt + 情绪映射(emotion_map) + 运镜映射(camera_map)`；模板集中存放（改风格只改模板一处）。
   - 画面描述取 `drama_shots.scene_desc`。
   - 场景约束取主场景资产的 `profile_json.action_constraints` 与 `profile_json.reusable_positions`（§8.1.3），按 `scene_type` 追加内景 / 外景光线提示；主场景的 `locked_prompt` 仍原样拼接。
   - 出场角色：`asset_ids` 中 `kind=character` 的条目，各拼 `locked_prompt`（即人物 `memory_hook`）。
   - 出场道具：`asset_ids` 中 `kind=prop` 的条目，只拼 `locked_prompt`，**不附参考图**。
   - 上述字段为空时跳过对应片段，不报错（兼容 `outline` 之前生成的旧资产）。
2. **Seed 锚**：`image_seed = stable_hash(drama_id, episode_id, shot_idx, seed_offset)`；重生成只增 `seed_offset`，不污染其他镜。
3. **参考图锚**：provider 支持参考图输入时，附该镜出场角色的定妆图（只取 `kind=character`；场景定妆图与道具不作为参考图）；不支持（OpenAI 兼容 `/images/generations`）时自动降级为纯文字 + seed，UI 在设置卡片注明「当前图片厂商不支持参考图，一致性依赖设定描述」。
- **实现要点（架构已定）**：分镜图画幅参数化（9:16 / 16:9）与参考图输入通道是本次**新写**的调用能力——将 `cover.py` 的图片调用核心抽成 `BaseImageProvider` 抽象（`generate(prompt, aspect_ratio, ref_images?)`），封面与 drama 分镜图共同复用；注意 Gemini 分支的 `imageConfig.aspectRatio` 与 OpenAI 兼容分支的 `size` 当前为封面硬编码（1:1 / 1024x1024），抽出时必须参数化，封面调用保持原值不变。
- 逐镜并发 `DRAMA_IMAGE_CONCURRENCY`（默认 2）；单镜失败重试 1 次后标 `failed`，不阻断全集。

### 8.4 配音（tts.py）

- 复用 `get_tts()` + 音色库 + 逐句情绪；镜内台词句间 0.25s、旁白段后 1.5s（同有声书）；`loudnorm` 统一响度（复用现有开关与参数）。
- 表演提示（本期新增输入）：合成某角色的台词时，把该角色 `profile_json` 中的 `speech_style`、`speech_flaw`、`under_pressure`、`addressing_rules` 组装成表演上下文。当前 TTS 接口若只接受情绪参数，则先只用于两处：① 情绪缺省时按 `under_pressure` 与当前镜 `emotion` 选择更贴合的情绪；② 称呼校验——台词中的称呼与 `addressing_rules` 明显冲突时，在该镜标注提示（不阻断合成）。豆包分支支持自然语言语音指令时，直接把表演上下文作为指令下发。
- 产物：`drama_shots.audio_path`（逐镜 MP3）；集时长 = Σ 镜音频。
- stale 镜优先重配，ready 镜直接跳过（省 TTS 费）。

### 8.5 预算与熔断（pipeline.py）

- 每次模型调用（LLM/图/TTS/视频）后写一条 `drama_usage`（kind/model/calls/chars/cost_cny，缺单价按 0 估、`estimated=1`）并同事务累加 `drama_projects.spent_cny`（单价表 `DRAMA_MODEL_PRICES`）。
- 每镜 / 每批调用前检查：`spent_cny >= budget_cny` → 当前任务置 `blocked`，未开始的镜不动；UI warn 横幅 + `调整预算 / 解除` 入口（§7.7）。
- 连续失败防护：单阶段内失败单元占比 >30% → 阶段 `failed`（防大面积烧钱重试）；单镜 / 单资产最多自动重试 1 次，之后留人工重试。

### 8.6 视频预留接口（video.py）

- `BaseVideoProvider`：`async submit(prompt, image_path, seconds) -> task_id`；`async poll(task_id) -> {status, url?, error?}`；`async cancel(task_id)`。
- 一期只实现 `OpenAICompatibleVideoProvider` 草案：`POST {base_url}/videos` `{model, prompt, image, seconds}` → `{task_id}`；`GET {base_url}/videos/{task_id}` 轮询（间隔 10–15s，防限流）。真实厂商（可灵 / 即梦）等 key 就绪后按同一接口适配，**本期不验收真实出片**。
- 无激活视频模型：`video` stage 提交时直接 409（§7.4）；集 `video_status` 保持 `pending_model`，不是 failed。

### 8.7 合成（compose.py）

- 图文版：ffmpeg `-loop 1 -t {audio_sec}` 逐镜成段 → concat + 集音轨（镜音拼接）+ SRT 台词字幕（句时间戳按镜音频内比例切分，同日报字幕机制）。
- 完整版：镜视频短于音频 → `-tstream_loop` hold 末帧；长于音频 → 截断；音画对齐后 concat + 字幕。
- 产物命名：`drama/{drama_id}/ep{n}_{variant}.mp4`；sidecar JSON 记录全参数（prompt / seed / 模型 / 版本，可复现，参考行业 sidecar 实践）。
- 合成失败可整段重试，产物上传成功才置 `composed/exported`。

### 8.8 队列与恢复（queue.py）

- 独立漫剧车道（`drama_queue_items`，串行 `DRAMA_QUEUE_CONCURRENCY`），不复用 `task_queue`（kind / project_id 硬编码指向有声书）与 `novel_queue_items`。
- 持久化 + 启动恢复：重启后 `running → queued` 自动续跑；阶段内断点 = 单元级（镜 / 资产粒度），续跑只补未完成单元，已完成产物直接复用（不重复扣费）。
- 看门狗沿用 `job_tasks` 心跳模式（`kind='drama'`，超时 `DRAMA_TASK_TIMEOUT_HOURS` 判孤儿标 failed，可整段重试）。

---

## 9. UI 规格（遵循 design-language.md）

- 侧边栏「AI 漫剧」启用（创作中心第 4 位）；面包屑 `AI漫剧 · 我的作品库` / `AI漫剧 · 工作台`。
- 颜色只用 CSS 变量；列表不设操作列、整行可点击；创建用弹窗（portal 硬规则）；状态 chip 用 `.chip` + `.badge-dot`；加载 skeleton；Toast 右下角。
- 工作台步骤条 7 步（§5.3），步骤⑥挂「待配置视频模型」muted 徽标；步骤状态与集状态一致，进度单调递增。
- 集选择器 chips + 阶段 Tab（`大纲 / 剧本 / 设定 / 分镜 / 配音 / 成片`）；阶段 Tab 允许回看已完成阶段（只读 + 局部重生成入口）。
- 资产卡片按 `kind` 区分标签：角色 / 场景 / 道具；道具卡片不显示图片位与「生成定妆图」入口，只显示文字设定。
- 设定字段旁的来源标注（「用户指定」/「Agent 判断」）属于后补范围（§8.1.10）；本期前端不做。
- 分镜表：行内编辑 + `stale` 黄点；画廊缩略图网格；内联播放器（镜试听 / 成片播放，点击才签发 URL）。
- 移动端单栏，工作台操作按钮吸底。
- 顶栏状态胶囊：`作品 / 进行中 / 已合成`。
- 文案全中文；「✨ AI 优化主题」沿用既定例外标识；不写「人工补」；错误先说事实再说已采取的处理再给动作。
- design-language.md 需同步更新：AI漫剧导航启用、面包屑两行、列表 / 工作台 / 步骤条 + 降级徽标模式、设计决策记录各一行。

---

## 10. 错误处理与可观测性

- 日志前缀 `[drama]`；阶段开始 / 结束 / 失败各一条；单镜失败含 shot_id 与错误摘要。
- 阶段任务（`drama_generation_task`）记录 progress / cost / error；失败可整段或单元级重试。
- 超时 / 孤儿：LLM 单次 `DRAMA_LLM_TIMEOUT`；图 `DRAMA_IMAGE_TIMEOUT_SECONDS`；视频 `DRAMA_VIDEO_TIMEOUT_SECONDS`；阶段任务 `DRAMA_TASK_TIMEOUT_HOURS` + 看门狗。
- 供应商限流：TTS 沿用现有 RPM / 配额熔断机制；LLM 沿用 `LLM_MAX_CONCURRENCY` 与 402 熔断；图片并发受 `DRAMA_IMAGE_CONCURRENCY` 控制。
- 所有接口错误 `HTTPException`，detail 中文可执行。

---

## 11. 安全与成本

### 11.1 安全

- 全接口登录；数据按 `owner_user_id` 过滤（owner 或 admin）；图片/资产沿用封面签名直链模式，MP4 走 drama 专属 sign/download 接口（§7.8）。
- `script_source_text` 仅存文本，不入 prompt 时做长度截断；LLM / 图片输出不自动对外发布。
- 视频厂商 key 走现有厂商卡片脱敏机制（`***LAST4`）；`GET /api/settings` 的 `PROVIDERS_CONFIG` 同样脱敏（`api_key` / `secret` / `app_id` → `***`），`PUT` 收到掩码视为不修改。

### 11.2 成本口径与预算

- `DRAMA_MODEL_PRICES` 默认（元）：`{"llm_per_1k_tokens_in": 0.004, "llm_per_1k_tokens_out": 0.012, "image_per_call": 0.57, "image_per_call_by_model": {"opendesign/nano-banana-2": 0.57}, "tts_per_1k_chars": 2.0, "video_per_sec": 1.3, "video_per_sec_by_model": {"opendesign/magi-2": 0.0, "opendesign/doubao-seedance-2-5-flash-261115": 1.3}}`（校准方式：有真实账单后改 JSON，无需改代码）。
- 查找规则：图片 / 视频先按实际 model id 在 `*_by_model` 精确匹配，未命中回退全局 `image_per_call` / `video_per_sec`。
- ⚠️ MAGI-2 的 0 元/秒仅限 7 天畅用期（至 2026-12-14 07:18），到期必须把它改成实测价，否则账本低估、预算熔断失效。
- 参考量级（默认参数单集）：剧本 LLM ≈ 一次长上下文调用（≤2 万 token 级）；分镜图 18 张 × 0.2 = ¥3.6；TTS 约 600–900 字 ≈ ¥1.8；**单集图文版全流程估 ¥5–7** → 默认项目预算 8.0 元，覆盖单集并留余量（避免第一集刚完成即熔断），跑飞仍被挡在第一集内。视频 18 × 5s × 0.5 ≈ ¥45/集，**必须先手动调预算再开视频**（UI 在激活视频模型后的首次 video 提交前弹预算确认）。
- 账本：`drama_usage`（DramaUsage，§6.2）+ 项目 `spent_cny` 聚合；`GET /api/drama/projects/{id}/usage` 聚合展示。

---

## 12. 验收标准（逐条可测）

1. 侧边栏「AI 漫剧」可点击，面包屑 `AI漫剧 · 我的作品库` / `AI漫剧 · 工作台`；灵感「一键创建漫剧」跳转到工作台（原只读占位页不再出现）。
2. 手动新建漫剧项目（含粘贴原著文本），创建后进入工作台，步骤条与集选择器正常显示。
3. `outline`：新项目提交后一次 LLM 调用产出 ①大纲与 ②③④资产；`drama_projects.outline_json` 非空，`drama_assets` 中角色 / 场景 / 道具各至少 1 条，每条的 `profile_json` 含 §8.1.2–8.1.4 表中的全部必填字段，`_sources` 标注齐全。
4. `outline` 闸门：已有 `outline_json` 的项目再次提交 `outline` 返回 409 且提示「项目设定已存在，如需重新生成请显式确认」，设定内容不变；带 `force=true` 可重建。
5. `outline` id 稳定性：记录首轮各资产 `id` → 手动修改某角色一个设定字段 → 带 `force` 重跑 `outline` → 所有资产 `id` 不变；已有分镜的 `asset_ids` 仍能解析到同名资产；被手动修改过的字段保持修改后的值，其余字段已更新。
6. `outline` 校验：LLM 返回的角色 `memory_hook` 不足 30 字、或两名角色同名、或 `creation_mode` 与项目不符时，生成失败并给出明确错误；`outline_json` 保持为空、`drama_assets` 不新增任何行。
7. `script`：单集一次调用同时产出分场正文与本集元信息（`scenes_json`、`script_json` 非空，字段完整）和 6–24 镜分镜表；`script_json.total_duration_sec` 等于项目 `duration_target_sec`；编辑分镜并保存，`shots_version` +1，改过的镜显示 stale 黄点。
8. `script` 引用完整性：构造 LLM 返回引用了不存在角色 id 的分场，提交后任务 `failed`，错误信息指明场号与 id（如「引用完整性校验失败：第 2 场 characters 含不存在的角色 id 7」）；该集原有的分镜与已生成的图片不变。
9. `script` 依赖：未生成 `outline` 的项目提交 `script` 返回 422「请先生成大纲与设定」。
10. `assets`：只出定妆图，不新增、不删除、不改写任何 `drama_assets` 行（对比执行前后的行数与 `profile_json`）；角色与场景出图成功，角色可换音色（试听可用），重生成换 seed；`kind=prop` 的资产行 `image_path` 始终为空，对其调用重生成图接口返回 422。
11. `shots`：全集分镜图生成 ≥90%，失败镜可单独重试；画廊可逐镜查看；分镜图 prompt 中包含主场景的 `action_constraints` 与出场道具的 `locked_prompt`（检查 `drama_shots.image_prompt`）。
12. `tts`：逐镜音频生成，镜试听可用；改动台词后重跑只重配 stale 镜。
13. 未配置视频模型：步骤⑥显示「待配置视频模型」，`video` stage 提交返回 409；集状态停在 `voiced` + `video_status=pending_model`，不视为失败。
14. `compose`（图文版）：导出 MP4 可播放，画面 = 分镜图静帧、时长与音频对齐、含台词字幕；下载走签名 URL。
15. 配置并激活视频模型（用 mock video provider 测试）：`video` stage 可跑，集状态 `video_ready`，重新合成完整版；此过程不重跑 outline/script/assets/shots/tts（账本无新增 llm/image/tts 费用）。
16. 设置页：厂商卡片可添加 `kind=video` 模型、「激活视频」指针可保存并在重启后回填（`providers_config.json` 落盘机制同现有）。
17. 预算熔断：将 `DRAMA_BUDGET_CNY_PER_PROJECT` 调至 0.01，任一阶段提交后任务转 `blocked`，横幅展示已花费与操作入口；调大预算并解除后可继续。
18. 断点续跑：阶段运行中重启服务，任务自动 `running → queued` 续跑，已完成镜不重复扣费（账本验证）。
19. 归属：跨用户访问他人漫剧项目 / 产物返回 403。
20. 旧库迁移：对一份含旧漫剧数据（无 `outline_json`、资产无 `profile_json`、分镜无 `scene_no`）的数据库启动服务，补列与唯一索引均成功；旧项目可直接提交 `outline`，旧分镜的图片与配音仍可访问。
21. `pytest backend/tests -q` 全量通过（含 mock provider 的管线单测）；`npm run build` 通过；`README.md` 与 `design-language.md` 已同步「AI 漫剧」章节。

---

## 13. DSH 开发交付清单

### 13.1 后端

| 文件 | 动作 |
|---|---|
| `backend/app/db/models.py` | 新增 6 表：`DramaEpisode / DramaAsset / DramaShot / DramaGenerationTask / DramaQueueItem / DramaUsage`；`DramaProject` 扩展列（§6.1，含 `outline_json`）；五层剧本结构新增列（§6.2.1）与 `ux_drama_assets_drama_kind_name` 唯一索引 |
| `backend/app/db/session.py` | 旧库补列 / 补索引（`_NEW_INDEXES` 模式）；五层结构迁移：四张表补列、补建唯一索引（先去重存量重复资产，§6.2.1） |
| `backend/app/core/config.py` | `DRAMA_*` 设置 + `ACTIVE_VIDEO_PROVIDER/MODEL`；`get_active()` 支持 `kind="video"` |
| `backend/app/api/routes.py` | `_EDITABLE_SETTINGS` 新增 §5.5 全部键（分组「AI漫剧」「模型配置」） |
| `backend/app/ai/base.py` | `BaseImageProvider`（从 cover.py 图片调用核心抽出，画幅 / 参考图参数化）+ `BaseVideoProvider` 抽象（submit/poll/cancel） |
| `backend/app/services/cover.py` | 图片调用核心改走 `BaseImageProvider`（封面行为与参数不变，回归现有封面测试） |
| `backend/app/ai/providers/openai_video.py` | OpenAI 兼容视频草案 provider（不接真实厂商） |
| `backend/app/services/drama/prompts.py` | `OUTLINE_PROMPT`（①②③④）/ `SCRIPT_PROMPT`（⑤，含分场正文）/ `style_base / emotion_map / camera_map` 模板；删除 `ASSET_PROMPT`（不再由 LLM 生成资产设定）；删除 `SCRIPT_PROMPT` 中按名字占位资产 id 的规则 |
| `backend/app/services/drama/schemas.py`（新） | 五层结构的 Pydantic 模型（§8.1.7）与校验函数：必填 / 长度 / 枚举 / 锚描述长度 / 业务键唯一 / 用户指定字段保护 / 引用完整性 / 分场与分镜对应 |
| `backend/app/services/drama/outline.py`（新） | `outline` 阶段：一次 LLM 调用生成 ①②③④，校验，按 `kind+name` 业务键 upsert（保留 id，不覆盖 `_locked_by_user` 字段与 `voice_id` / 图片字段），写 `outline_json`；人工闸门 `force` 判定 |
| `backend/app/services/drama/script.py` | 剧本阶段改为：读取项目级四层压缩摘要 → 一次调用产出分场正文 + 本集元信息 + 逐镜分镜 → 引用完整性校验 → 落 `script_json` / `scenes_json` / `drama_shots` |
| `backend/app/services/drama/assets.py` | **删除**「LLM 生成资产 + 先删旧资产整批替换」逻辑；只保留定妆图生成与音色推荐；`kind=prop` 跳过出图 |
| `backend/app/services/drama/shots.py` | 分镜图生成（一致性三锚定）；文字锚接入场景 `action_constraints` / `reusable_positions` / `scene_type` 与道具 `locked_prompt`；参考图只取角色 |
| `backend/app/services/drama/tts.py` | 逐镜逐句配音 + 拼接 + 响度；接入角色表演提示字段（§8.4） |
| `backend/app/services/drama/video.py` | 视频阶段编排（submit/poll/降级 skipped）；本期不接入新增字段 |
| `backend/app/services/drama/compose.py` | ffmpeg 图文版 / 完整版合成 + SRT + sidecar |
| `backend/app/services/drama/pipeline.py` | 阶段状态机、预算熔断、`drama_usage` 记账 + `spent_cny` 累加；新增 `outline` 分派；**支持项目级任务（`episode_id` 为空）** |
| `backend/app/services/drama/queue.py` | 独立车道 + 启动恢复 + 看门狗接线；**`submit` / 幂等判定 / worker 调度需支持 `episode_id=None`**（现有实现把 `episode_id` 当必填非空字符串，并在日志中对其取 `[:8]`，项目级任务会出错） |
| `backend/app/api/drama_routes.py` | §7 全部接口（含 MP4 sign/download）；`outline` 阶段入参（`episode_id` 可省、`force` 查询参数）与 409 闸门；依赖链加入「`script` 需已有 `outline_json`」；`PATCH /assets/{id}` 记录 `_locked_by_user` 并同步 `locked_prompt`；读取接口返回新增字段 |
| `backend/tests/test_drama_*.py` | mock provider 单测：五层 schema 校验、引用完整性报错信息、id 稳定性（force 重跑）、`_locked_by_user` 保护、`assets` 不增删资产行、项目级队列任务、一致性 seed、stale 跳过、预算 blocked、断点续跑、降级路径、API 归属、旧库迁移 |

### 13.2 前端

| 文件 | 动作 |
|---|---|
| `frontend/src/components/DramaPage.tsx` | 作品库列表 |
| `frontend/src/components/DramaWorkbenchPage.tsx` | 工作台（步骤条 / 集选择器 / 阶段 Tab / 横幅 / 播放器）；替代并删除 `DramaDraftPage.tsx`；本期增加步骤 ①「大纲设定」入口、运行横幅与结果摘要，步骤条改为 7 步，资产卡片支持「道具」类型（无图、无音色） |
| `frontend/src/lib/api.ts` | drama API 方法；类型增加 `outline` 阶段、`DramaAsset.kind='prop'`、`profile_json` / `script_json` / `scenes_json` / `scene_no` |
| `frontend/src/app/page.tsx` | `#/drama` 列表 + 工作台路由与面包屑 |
| `frontend/src/components/AppSidebar.tsx` | 「AI 漫剧」启用（去 disabled） |
| `frontend/tests/*.mjs` | 路由 / 状态映射单测 |

### 13.3 文档

| 文件 | 动作 |
|---|---|
| `docs/design-language.md` | §4.6 漫剧草稿占位改为「AI漫剧」模块模式；导航启用、面包屑、步骤条降级徽标；决策记录补行 |
| `README.md` | 「AI 漫剧」章节：流程、降级、视频模型配置、成本口径；侧边栏状态表更新 |
| `docs/inspiration-ps.md` | §5.4.2「漫剧草稿详情页只读展示」表述同步为工作台跳转（实现时一并改） |

### 13.4 交付纪律

- 不重启服务、不部署；提交并 push `main`，由用户手动执行 `/opt/audio-book/reinstall.sh`。
- 保留 `$NOVEL_TTS_HOME` 运行时数据；`drama_projects` 旧数据（灵感创建的草稿）兼容升级为项目根。
- 新增代码全部带测试（mock provider 离线可跑）；不修改现有小说 / 有声书 / 灵感行为（`drama_routes` 扩展保持旧字段响应兼容）。

---

## 14. 附录

### 14.1 状态枚举

| 枚举 | 值 | 说明 |
|---|---|---|
| 项目状态 | `draft / in_production / ready / exported / blocked` | 草稿 / 制作中 / 至少一集合成 / 已导出 / 预算熔断 |
| 集状态 | `draft / scripted / assets_ready / shots_ready / voiced / video_ready / composed / exported / failed` | 单集推进主状态机；「未配置视频模型」由 `video_status=pending_model` 表达，不是独立集状态 |
| 集 video_status | `pending_model / partial / ready / skipped` | 视频子状态（`pending_model`=未配置模型） |
| 镜 image_status | `pending / ready / failed / stale` | stale=分镜表改动后待重生成 |
| 镜 audio_status | `pending / ready / failed / stale` | 同上 |
| 镜 video_status | `pending / submitted / rendering / ready / failed / skipped` | skipped=合成回退静帧 |
| 阶段 | `outline / script / assets / shots / tts / video / compose` | 工作台步骤一一对应；`outline` 为项目级，其余按集 |
| 任务状态 | `queued / running / success / failed / cancelled / blocked` | blocked 仅预算熔断 |
| 资产 kind | `character / scene / prop`；资产状态 `draft / imaged / failed`（`prop` 恒为 `draft`） | — |
| 角色 role_type | `protagonist / antagonist / supporting / functional` | 主角 / 对手 / 配角 / 功能性 |
| 场景 role_type | `interior / exterior` | 内景 / 外景 |
| 道具 role_type | `key / ambience` | 关键道具 / 氛围道具 |
| 创作模式 | `original / adaptation` | 原创 / 改编 |
| 字段来源 | `user / agent` | 用户指定 / Agent 判断（存于各层 `_sources`） |
| 情绪 | `calm / happy / sad / angry / fearful / surprised / disgusted / tense` | 与 TTS 情绪参数对齐 |

集状态推进（阶段成功后取交集，可回退到 stale 触发重跑）：

```
draft ─script→ scripted ─assets→ assets_ready ─shots→ shots_ready
      ─tts→ voiced ─video→ video_ready ─compose→ composed ─export→ exported
                     └─（无视频模型，直接 compose 图文版）→ composed
```

### 14.2 剧本 JSON 示例

`script` 阶段 LLM 输出示例（一次调用含分场正文与逐镜分镜，与 §8.1.7 schema 同构）：

```json
{
  "idx": 1,
  "title": "除名之日",
  "target_duration_sec": 90,
  "genre_taste": "东方玄幻 · 逆袭爽感",
  "beats": ["杂役弟子被当众除名", "众人嘲讽，少年沉默", "破庙中一头猪开口叫他主人"],
  "atmosphere": "压抑后转机，冷色调转暖",
  "carry_over": null,
  "hook": "猪眼中闪过金光，说出第一句预言",
  "asset_refs": { "character_ids": [1, 2], "scene_ids": [9, 10], "prop_ids": [15] },
  "synopsis": "杂役弟子被逐出宗门，一头会说话的猪开口叫他主人。",
  "scenes": [
    { "scene_no": "1-1", "scene_asset_id": 9, "time": "夜", "characters": [1], "content": "暴雨中，少年跪在青云宗大殿外的青石板上，被当众除去名籍。" },
    { "scene_no": "1-2", "scene_asset_id": 10, "time": "夜", "characters": [1, 2], "content": "破庙篝火旁，少年抬头，一头猪开口叫他主人。" }
  ],
  "shots": [
    {
      "idx": 1, "scene_no": "1-1",
      "scene_desc": "青云宗大殿外，暴雨，少年跪在青石板上，周围弟子指指点点",
      "asset_ids": [1, 15], "scene_asset_id": 9,
      "emotion": "sad", "camera_move": "push_in", "duration_sec": 5,
      "lines": [
        { "speaker_asset_id": 0, "text": "被逐出青云宗那天，所有人都等着看他饿死。", "emotion": "calm" }
      ]
    },
    {
      "idx": 2, "scene_no": "1-2",
      "scene_desc": "破庙内，篝火，少年抬头，猪的眼中闪过金光",
      "asset_ids": [1, 2], "scene_asset_id": 10,
      "emotion": "surprised", "camera_move": "static", "duration_sec": 5,
      "lines": [
        { "speaker_asset_id": 2, "text": "主人，别怕。", "emotion": "happy" }
      ]
    }
  ],
  "prev_summary": "少年被逐出青云宗，破庙中一头会说话的猪认他为主。"
}
```

对应的资产（由 `outline` 阶段生成，此处示意第 2 号角色在 `drama_assets` 中的一行）：

```json
{
  "id": 2, "drama_id": "d1a2", "kind": "character", "name": "金瞳猪", "gender": "male",
  "role_type": "functional",
  "drama_function": "金手指的具象化：用预言推动主角每一步逆袭",
  "profile_json": {
    "name": "金瞳猪", "role_type": "functional", "gender": "male",
    "profile": "一头会说人话的猪，眼瞳金色，能预知机缘，嘴硬心软。",
    "drama_function": "金手指的具象化：用预言推动主角每一步逆袭",
    "tags": ["金手指", "预言", "嘴硬心软"],
    "speech_style": "短句、爱下断言，常以「听好了」开头",
    "speech_flaw": "一紧张就重复最后一句话",
    "memory_hook": "圆滚粉白的小猪，金色竖瞳，獠牙外露，颈系褪色红绳，矮壮四蹄",
    "arc": "从居高临下的指点者，变成真正为少年担心的同伴",
    "under_pressure": "先虚张声势地哼哼，再说出真正的预言",
    "addressing_rules": "称主角「小子」，自称「本座」",
    "first_episode": 1, "key_episodes": [1, 5],
    "_sources": { "name": "agent", "profile": "agent", "memory_hook": "agent" },
    "_locked_by_user": []
  },
  "desc_json": { "locked_prompt": "圆滚粉白的小猪，金色竖瞳，獠牙外露，颈系褪色红绳，矮壮四蹄" },
  "first_episode": 1, "key_episodes_json": "[1, 5]"
}
```

### 14.3 开发顺序（仅代码依赖顺序）

v1.0（已上线）的顺序保留作参考；v1.1 五层剧本结构的开发顺序：

1. 数据模型与迁移：四张表补列、`ux_drama_assets_drama_kind_name` 唯一索引（先去重存量）、旧库迁移测试
2. `schemas.py`（五层 Pydantic 模型与全部校验）+ 单测——校验先行，后续模块都依赖它
3. `prompts.py`：新增 `OUTLINE_PROMPT`、改写 `SCRIPT_PROMPT`、删除 `ASSET_PROMPT`
4. `queue.py` / `pipeline.py` 支持项目级任务（`episode_id` 为空）
5. `outline.py`：生成 → 校验 → 业务键 upsert → 写 `outline_json`
6. `script.py`：压缩摘要输入、一次调用产出分场 + 分镜、引用完整性校验、落库
7. `assets.py`：删除 LLM 生成与整批替换，只保留出图；`kind=prop` 跳过
8. `shots.py` / `tts.py` 接入「本期新增」字段
9. `drama_routes.py`：`outline` 入参与闸门、依赖链、`PATCH /assets/{id}` 的 `_locked_by_user`
10. 前端：7 步步骤条、大纲入口与结果摘要、道具资产卡片
11. 测试补齐（§12 第 3–11、20 条）+ README / design-language 同步

原 v1.0 顺序：

1. 数据模型 + `get_active("video")` + 设置项 + 旧库补列
2. `services/drama/`：prompts → script → assets → shots → tts → compose（video 接口占位）→ pipeline → queue
3. API 路由扩展 + 媒体鉴权
4. 前端：作品库 → 新建弹窗 → 工作台（步骤条 / 分镜编辑 / 画廊 / 播放器）→ 设置页视频卡片
5. 测试 + 文档同步

### 14.4 关键假设

- 单 uvicorn worker 部署；漫剧车道与识别 / 构建 / 小说车道互不抢占（各自串行）。
- 图片模型沿用封面已验证链路（AIHubMix Gemini 原生接口为主，OpenAI 兼容为兜底）；Gemini 支持参考图输入（inlineData 多图），不支持时自动降级纯文字 + seed。
- ffmpeg 可用（日报响度标准化已依赖）；无 ffmpeg 时图文版合成跳过标准化并提示。
- 视频厂商接口无行业标准，OpenAI 兼容草案（`POST /videos` + 轮询）可能需要按真实厂商调整——接口层已隔离在 `BaseVideoProvider`，调整不改管线。
- 一致性目标为「肉眼可辨同一角色」，非像素级复刻；跨集一致性依赖同一 `locked_prompt` + 定妆图参考，接受长线漂移，用户可重生成单镜修正。
- 单集图文版成本估 ¥5–7（见 §11.2），预算默认值以此为量纲；真实账单出来后只需改单价 JSON。
- **架构评审定案（2026-12-06）**：① 成本账本改独立 `DramaUsage` 表（仿 NovelLlmUsage，不复用 `usage_events`），项目 `spent_cny` 由 pipeline 累加；② MP4 产物走 drama 专属 sign/download 接口（本地 FileResponse / 对象存储 302 直链），图片与资产沿用封面签名直链模式；③ 集状态仅 9 值，视频子状态完全由 `video_status` 表达；④ 预算默认 8.0 元（覆盖单集图文版并留余量），视频仍需先调预算；⑤ 阶段队列借鉴 novel 的 submit→claim→执行 模式，响应格式 drama 自定（202 + task_id）；⑥ 图片调用抽 `BaseImageProvider`（分镜图画幅与参考图通道为新写，Gemini `aspectRatio` / OpenAI `size` 去硬编码）；⑦ providers 配置解析需 4 处同步补 `active.video`，`get_active("video")` fallback 顺序照 tts/llm。

- **五层剧本结构定案（2026-12-07）**：① 剧本阶段扩展为五层——故事大纲 / 人物小传 / 场景设计 / 道具设计 / 分集剧本，每个字段供下游机器消费并标注来源（用户指定 / Agent 判断）；② 新增项目级阶段 `outline` 产出前四层，阶段顺序为 `outline → script → assets → shots → tts → video → compose`（7 步），`assets` 保持原位、只出定妆图不再生成设定；③ 资产 id 稳定为硬要求：按 `kind + name` 业务键 upsert，重跑保留 id，配套唯一索引与人工闸门（已有设定时重跑需 `force=true`，用户手动编辑过的字段不被覆盖）；④ 道具复用 `drama_assets` 并新增 `kind=prop`，不出定妆图，只用 `locked_prompt` 文字锚，不新建表；⑤ `script` 一次 LLM 调用同时产出分场正文与逐镜分镜，分场落 `scenes_json` 供阅读校对、不替代分镜；⑥ 引用完整性为硬校验，分集引用的人物 / 场景 / 道具必须存在于项目设定，否则明确报错并终止，不静默跳过；⑦ 分期：本期做 schema + 校验 + 落库 + 提示词 + 下游接入，前端完整展示后补，视频环节不扩展；⑧ token 成本控制：项目级四层只在 `outline` 生成一次，每集 `script` 只读取压缩摘要并输出本集内容。

### 14.5 调研来源（摘要）

- 行业链路与成本：[电影界 · AI漫剧工具进入填空式全链路时代](https://www.dianyingjie.com.cn/2026/1102/410907.shtml)（Tago Movie 六步流程、单人周更链路、每集成本量级、角色崩坏痛点）
- 工程实践（分镜 JSON Schema / 异步轮询 / seed+参考图锚定 / 预算熔断 / 提示词模板化 / sidecar 复现）：[火星人教育 · AI漫剧批量生产工程技巧](https://www.2ds.cn/ai-comic-batch-api-automation-tips)
- 角色一致性开源路线：[StoryDiffusion](https://storydiffusion.github.io/)（Consistent Self-Attention 多图一致 + Motion Predictor 图生视频）
- 视频生成开源备选：[EasyAnimate（阿里，中文 README）](https://github.com/ZardZen/EasyAnimate/blob/main/README_zh-CN.md)、[MuseTalk / LivePortrait 对口型与肖像驱动方向](https://www.aiposthub.com/liveportrait-open-source-portrait-animation-guide-20261130)（本期均不引入，记为后续候选）

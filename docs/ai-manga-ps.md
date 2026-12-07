# 「AI 漫剧」功能产品说明书（PS）

**版本：** v1.0（设计稿，未开发）  
**日期：** 2026-12-06  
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
2. **剧本 → 分镜 → 设定 → 分镜图 → 配音 → 合成** 全流程在平台内完成，产出可预览、可导出的单集成果（图文版 MP4）。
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

- 从灵感或手动新建一个漫剧项目，单集在无视频模型的情况下完整走完：剧本分镜 → 角色场景图 → 分镜图 → 配音 → 合成导出 MP4，全程无人工干预即可得到产物，失败镜头可单独重试。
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
| 角色资产 / 场景资产（Asset） | `kind=character` / `kind=scene` 的设定条目：文字设定 + 定妆图 + 固定 seed + 音色（角色） |
| 分镜图 | 用图片模型对单个分镜生成的静态画面（9:16 或 16:9，按项目画幅） |
| 图文版 | 无视频模型时的合成产物：分镜图静帧按音频时长拼接 + 音轨 + 台词字幕的 MP4（ffmpeg 幻灯片式合成） |
| 完整版 | 视频模型就绪后：分镜图（首帧）→ 视频模型逐镜生成动态视频 → 与音轨合成的 MP4 |
| 视频模型 | `PROVIDERS_CONFIG` 中 `kind=video` 的模型条目；由「激活视频」指针（`ACTIVE_VIDEO_*`）指向当前使用的一个 |
| 阶段（Stage） | 工作台步骤对应的任务粒度：`script / assets / shots / tts / video / compose` |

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
① 剧本分镜 → ② 角色场景 → ③ 分镜图 → ④ 配音 → ⑤ 视频 → ⑥ 合成导出
```

- 步骤⑤默认带 `待配置视频模型` 徽标（激活视频模型后消失）；步骤状态三色语义同小说工作台（当前=品牌实心、完成=成功色）。
- 顶部：`← 返回作品库` + 标题 + 状态 chip + 题材 + 集数进度。
- **集选择器**：横排集号 chips（`1…N`，`＋ 加一集`追加），当前集高亮；所有阶段操作作用于当前集。
- 页面结构：标题区 → 状态横幅（见下）→ 步骤条 + 集选择器 → 当前阶段内容（Tab 化：`剧本 / 设定 / 分镜 / 配音 / 成片`，与步骤一一对应但允许回看已完成阶段）。
- 状态横幅（在标题区与步骤条之间，参考灵感页横幅模式）：
  - 任务运行中：info 横幅「正在{阶段名} · 第 {n} 集 · {progress}%」+ 进度条；运行中当前集的阶段按钮禁用
  - 预算熔断：warn 横幅「本项目预算已用尽（已花费 ¥{x} / ¥{y}），已暂停生成。可在设置调整预算」+ `调整预算` ghost 按钮（跳设置）
  - 无图片模型：进入③④前检查，warn 横幅「请先在设置激活图片模型」，③④ 按钮禁用
  - 阶段失败：error 横幅 + `重试本阶段` 按钮（只重跑失败单元）

#### 5.3.1 剧本与分镜（Stage: `script`）

- 入口按钮：`生成本集剧本`（primary）。LLM 输入：项目元数据 +（若有）`script_source_text` 对应章节片段或 theme + 当前集号 + 前情摘要（第 1 集无）+ 节奏规则（每 5 秒一个信息点、每 30 秒一个钩子、结尾留钩）。
- 输出落 `drama_episodes`（标题、梗概）+ `drama_shots`（分镜表，结构化 JSON Schema，见 §8.1）：
  - 每镜字段：`scene_desc`（画面描述，供出图）、`character_ids[]`、`scene_id`、`emotion`、`camera_move`、`duration_sec`、`lines[]`（台词：speaker / text / 情绪）。
  - 镜数由单集时长 ÷ `DRAMA_SHOT_SECONDS`（默认 5s）推导，默认 90s ≈ 18 镜，硬上限 `DRAMA_MAX_SHOTS_PER_EPISODE`（默认 24）。
- **分镜表可编辑（HITL）**：表格行内编辑（画面描述 / 台词 / 运镜 / 情绪 / 时长 / 出场角色勾选），`保存` 走 `PATCH /api/drama/episodes/{ep_id}/shots`（乐观锁，版本号冲突 409）；编辑后未重新生成的分镜图 / 音频标记 `stale`（黄点提示重新生成）。
- 单镜可 `删除` / `上方插入`；序号自动重排。

#### 5.3.2 角色与场景设定（Stage: `assets`）

- 入口按钮：`生成设定与定妆图`。LLM 先按剧本汇总角色清单（含主角设定 JSON 已有则并入）与场景清单，逐条生成文字设定（外观、服装、气质、固定描述锚 `desc_json.locked_prompt`）。
- 每条资产：`生成立绘/定妆图`（角色出三视图拼图：正 / 45° / 侧；场景出主视图）——调用现有图片模型（封面同链路，`get_active("image")`），画幅按项目 `aspect_ratio`，seed 固定（§8.3）。
- 资产卡片：图（可重生成，换 seed offset）、文字设定（可编辑）、角色绑定音色（从当前激活 TTS 厂商音色库按性别推荐 + 试听 + 手动改，复用有声书音色推荐模式）、场景无需音色。
- 已出图资产在分镜图中作为参考图 / 一致性锚（§8.3）。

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

- 前置检查：`get_active("video")` 为空 → 本阶段按钮变为 `待配置视频模型`（muted 禁用态）+ 旁注「在系统 → 设置激活视频模型后可补跑」；步骤条步骤⑤显示同款徽标。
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
| 未配置图片模型 | ③④⑥ 的入口禁用 + warn 横幅「请先在设置激活图片模型」；①② 的纯文本部分（剧本 / 设定文字）照常可产出 |
| 未配置 TTS | ④ 禁用 + 横幅；①②③ 照常，⑥ 图文版降级为「无音轨、按 duration_sec 静默时长」仍可导出 |
| LLM 失败 | ①② 按「自动重试 2 次（2s/8s 指数退避）→ 阶段 failed 可整段重试」处理；不产生部分入库（剧本 LLM 输出整体验证后才落 `drama_shots`） |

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
| `DRAMA_MODEL_PRICES` | json | 见 §11.2 | 单价表（元 / 千token、元 / 张、元 / 千字、元 / 秒） |
| `DRAMA_LLM_TIMEOUT` | int | 300 | 单次剧本 / 设定 LLM 调用超时 |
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
```

- `status` 取值扩展：`draft | in_production | ready | exported | blocked`（`blocked` 仅表示预算熔断，解除即回 `in_production`）。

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
  duration_actual_sec INTEGER,
  status VARCHAR(24) DEFAULT 'draft',         -- draft|scripted|assets_ready|shots_ready|voiced|video_ready|composed|exported|failed（9 值；视频子状态由 video_status 表达）
  video_status VARCHAR(24) DEFAULT 'pending_model',  -- pending_model|partial|ready|skipped
  shots_version INTEGER DEFAULT 0,            -- 分镜表乐观锁
  error TEXT,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_drama_episodes_drama_idx ON drama_episodes(drama_id, idx);

-- 角色与场景资产
CREATE TABLE drama_assets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index
  drama_id VARCHAR(64) NOT NULL,
  kind VARCHAR(16) NOT NULL,                  -- character | scene
  name VARCHAR(128) NOT NULL,
  gender VARCHAR(16),                         -- character：male | female | unknown
  desc_json TEXT NOT NULL DEFAULT '{}',       -- 外观/服装/气质 + locked_prompt（一致性锚描述）
  voice_id VARCHAR(64),                       -- character：音色库音色 id
  image_path VARCHAR(512),                    -- 定妆图（对象存储 key / 本地路径）
  image_seed INTEGER,                         -- 固定 seed（§8.3）
  status VARCHAR(16) DEFAULT 'draft',         -- draft | imaged | failed
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE INDEX ix_drama_assets_drama ON drama_assets(drama_id);

-- 分镜
CREATE TABLE drama_shots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；不设列级 index，用复合索引
  drama_id VARCHAR(64) NOT NULL,
  episode_id VARCHAR(64) NOT NULL,
  idx INTEGER NOT NULL,                       -- 集内 1..M
  scene_desc VARCHAR(1024) NOT NULL,          -- 画面描述（出图主输入）
  asset_ids_json TEXT NOT NULL DEFAULT '[]',  -- 出场角色/场景 asset id 数组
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
  episode_id VARCHAR(64),
  stage VARCHAR(16) NOT NULL,                 -- script|assets|shots|tts|video|compose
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
  stage VARCHAR(16) NOT NULL,                -- script|assets|shots|tts|video|compose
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

### 6.3 视频模型配置机制（硬约束 2）

- `PROVIDERS_CONFIG.providers[].models[]` 允许 `kind=video` 条目（与 `kind=llm|tts|image` 并列）；厂商卡片 UI 照现有卡片，添加模型行可选 kind 增加「视频」。
- 激活指针仿 LLM/TTS 双写机制：设置页「激活视频」卡片 → 写 `ACTIVE_VIDEO_PROVIDER` / `ACTIVE_VIDEO_MODEL`（`_EDITABLE_SETTINGS` 新增，组「模型配置」）+ 同步 `PROVIDERS_CONFIG.active.video = {provider_id, model_id}`。
- `config.get_active()` 扩展支持 `kind="video"`：优先读 `active.video`，回退扁平 `ACTIVE_VIDEO_*`（与 tts/llm 相同的 fallback 顺序）。
- **即使用户没有任何视频厂商 key，配置项、卡片、激活指针也要就位并可保存**；未激活时 `get_active("video")` 返回 `(None, None, None)`，前端据此显示「待配置视频模型」。
- 现有 `PUT /api/settings` 保存链路无需新接口；`ProviderModelsEditor` 增加「激活视频」区块（布局对齐「激活 LLM」）。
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

- `GET /api/drama/projects/{id}`：项目详情 + 集（`id/idx/title/status/duration_actual_sec/video_status`）+ 资产汇总（名称 / 缩略图 key）+ `spent_cny/budget_cny` + 当前队列状态。
- `GET /api/drama/episodes/{ep_id}`：集详情 + 全部分镜（含图 / 音 / 视频路径与状态、`shots_version`）。
- `GET /api/drama/projects/{id}/assets`、`PATCH /api/drama/assets/{asset_id}`（编辑 `desc_json` / `voice_id` / `name`）、`POST /api/drama/assets/{asset_id}/regenerate-image`（重生成定妆图，seed offset +1）。

### 7.4 阶段执行（借鉴 novel 的 submit→claim→执行 模式）

`POST /api/drama/projects/{id}/stage/{stage}`，body `{"episode_id": "..."}`：

- 队列执行**借鉴** novel 的 submit → claim → 执行三段模式；**返回格式 drama 自定**（`202 + task_id`），不绑定 novel 的响应结构与状态命名。
- `stage ∈ script | assets | shots | tts | video | compose`
- 校验依赖链（不满足 422 + `detail`）：`script` 需项目 status ≥ draft；`assets` 需 `scripted`；`shots` 需 `assets_ready`（资产未全部出图允许，但角色一致性下降，前端提示）；`tts` 需 `shots_ready`；`video` 需激活视频模型且 `voiced`（否则 409 `{"detail":"未配置视频模型"}`，见 §7.7 状态接口）；`compose` 需 `voiced`（图文版）或 `video_ready`（完整版）。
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

`backend/app/services/drama/`：`prompts.py / script.py / assets.py / shots.py / tts.py / video.py / compose.py / pipeline.py / queue.py`。

### 8.1 剧本分镜（script.py）

- LLM：`get_llm()` + JSON mode + Pydantic 校验（失败自动重试 2 次：2s/8s）。
- 输入：项目元数据、`script_source_text`（若有，按集切窗给对应部分 + 全局梗概）、theme / hook / protagonist、当前集号、`prev_summary`（上一集梗概，首集为空）、节奏规则与镜数推导值。
- 输出整体校验后**一次性**落 `drama_episodes`（title/synopsis/prev_summary 由 LLM 顺带产出）+ `drama_shots`（整批替换该集旧镜；已有人工编辑过的镜在生成前弹确认「重新生成将覆盖未保存的编辑」——工作台保存过才入 `shots_version` 基线）。
- 校验失败不落半成品（同 §8.6 有声书精神）。

### 8.2 资产设定（assets.py）

- LLM 汇总角色 / 场景清单（合并 drama_projects.protagonist_json 里的主角）→ 逐条 `desc_json`（含 `locked_prompt`：一段每次出图都原样拼接的外观锚描述，30–80 字）。
- 出图：经 `BaseImageProvider`（从 `cover.py` 图片调用核心抽成，见 §8.3）调用当前激活图片模型（`get_active("image")`；AIHubMix Gemini 原生接口优先，支持参考图通道时定妆图可作后续镜的参考），画幅按项目 `aspect_ratio`；seed = `hash(drama_id + asset_id)`。
- 角色 → 音色推荐：复用现有 voice_recommender 模式（按性别从当前激活厂商音色库推荐 + 排除旁白）。

### 8.3 一致性策略（分镜图，shots.py）

按行业共识三锚定，工程上全部确定性可复现：

1. **文字锚**：`image_prompt = 风格基底模板(style_base) + 场景 desc + 出场角色各自 locked_prompt + 情绪映射(emotion_map) + 运镜映射(camera_map)`；模板集中存放（改风格只改模板一处）。
2. **Seed 锚**：`image_seed = stable_hash(drama_id, episode_id, shot_idx, seed_offset)`；重生成只增 `seed_offset`，不污染其他镜。
3. **参考图锚**：provider 支持参考图输入时，附该镜出场角色的定妆图；不支持（OpenAI 兼容 `/images/generations`）时自动降级为纯文字 + seed，UI 在设置卡片注明「当前图片厂商不支持参考图，一致性依赖设定描述」。
- **实现要点（架构已定）**：分镜图画幅参数化（9:16 / 16:9）与参考图输入通道是本次**新写**的调用能力——将 `cover.py` 的图片调用核心抽成 `BaseImageProvider` 抽象（`generate(prompt, aspect_ratio, ref_images?)`），封面与 drama 分镜图共同复用；注意 Gemini 分支的 `imageConfig.aspectRatio` 与 OpenAI 兼容分支的 `size` 当前为封面硬编码（1:1 / 1024x1024），抽出时必须参数化，封面调用保持原值不变。
- 逐镜并发 `DRAMA_IMAGE_CONCURRENCY`（默认 2）；单镜失败重试 1 次后标 `failed`，不阻断全集。

### 8.4 配音（tts.py）

- 复用 `get_tts()` + 音色库 + 逐句情绪；镜内台词句间 0.25s、旁白段后 1.5s（同有声书）；`loudnorm` 统一响度（复用现有开关与参数）。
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
- 工作台步骤条 6 步（§5.3），步骤⑤挂「待配置视频模型」muted 徽标；步骤状态与集状态一致，进度单调递增。
- 集选择器 chips + 阶段 Tab（`剧本 / 设定 / 分镜 / 配音 / 成片`）；阶段 Tab 允许回看已完成阶段（只读 + 局部重生成入口）。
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
- 视频厂商 key 走现有厂商卡片脱敏机制（`***LAST4`）。

### 11.2 成本口径与预算

- `DRAMA_MODEL_PRICES` 默认（元）：`{"llm_per_1k_tokens_in": 0.004, "llm_per_1k_tokens_out": 0.012, "image_per_call": 0.2, "tts_per_1k_chars": 2.0, "video_per_sec": 0.5}`（校准方式：有真实账单后改 JSON，无需改代码）。
- 参考量级（默认参数单集）：剧本 LLM ≈ 一次长上下文调用（≤2 万 token 级）；分镜图 18 张 × 0.2 = ¥3.6；TTS 约 600–900 字 ≈ ¥1.8；**单集图文版全流程估 ¥5–7** → 默认项目预算 8.0 元，覆盖单集并留余量（避免第一集刚完成即熔断），跑飞仍被挡在第一集内。视频 18 × 5s × 0.5 ≈ ¥45/集，**必须先手动调预算再开视频**（UI 在激活视频模型后的首次 video 提交前弹预算确认）。
- 账本：`drama_usage`（DramaUsage，§6.2）+ 项目 `spent_cny` 聚合；`GET /api/drama/projects/{id}/usage` 聚合展示。

---

## 12. 验收标准（逐条可测）

1. 侧边栏「AI 漫剧」可点击，面包屑 `AI漫剧 · 我的作品库` / `AI漫剧 · 工作台`；灵感「一键创建漫剧」跳转到工作台（原只读占位页不再出现）。
2. 手动新建漫剧项目（含粘贴原著文本），创建后进入工作台，步骤条与集选择器正常显示。
3. `script`：单集生成 12–24 镜分镜表，字段完整（scene_desc / asset_ids / emotion / camera_move / duration / lines）；编辑分镜并保存，`shots_version` +1，改过的镜显示 stale 黄点。
4. `assets`：角色 / 场景文字设定与定妆图生成成功，角色可换音色（试听可用），重生成换 seed。
5. `shots`：全集分镜图生成 ≥90%，失败镜可单独重试；画廊可逐镜查看。
6. `tts`：逐镜音频生成，镜试听可用；改动台词后重跑只重配 stale 镜。
7. 未配置视频模型：步骤⑤显示「待配置视频模型」，`video` stage 提交返回 409；集状态停在 `voiced` + `video_status=pending_model`，不视为失败。
8. `compose`（图文版）：导出 MP4 可播放，画面 = 分镜图静帧、时长与音频对齐、含台词字幕；下载走签名 URL。
9. 配置并激活视频模型（用 mock video provider 测试）：`video` stage 可跑，集状态 `video_ready`，重新合成完整版；此过程不重跑 script/assets/shots/tts（账本无新增 llm/image/tts 费用）。
10. 设置页：厂商卡片可添加 `kind=video` 模型、「激活视频」指针可保存并在重启后回填（`providers_config.json` 落盘机制同现有）。
11. 预算熔断：将 `DRAMA_BUDGET_CNY_PER_PROJECT` 调至 0.01，任一阶段提交后任务转 `blocked`，横幅展示已花费与操作入口；调大预算并解除后可继续。
12. 断点续跑：阶段运行中重启服务，任务自动 `running → queued` 续跑，已完成镜不重复扣费（账本验证）。
13. 归属：跨用户访问他人漫剧项目 / 产物返回 403。
14. `pytest backend/tests -q` 全量通过（含 mock provider 的管线单测）；`npm run build` 通过；`README.md` 与 `design-language.md` 已同步「AI 漫剧」章节。

---

## 13. DSH 开发交付清单

### 13.1 后端

| 文件 | 动作 |
|---|---|
| `backend/app/db/models.py` | 新增 6 表：`DramaEpisode / DramaAsset / DramaShot / DramaGenerationTask / DramaQueueItem / DramaUsage`；`DramaProject` 扩展列（§6.1） |
| `backend/app/db/session.py` | 旧库补列 / 补索引（`_NEW_INDEXES` 模式） |
| `backend/app/core/config.py` | `DRAMA_*` 设置 + `ACTIVE_VIDEO_PROVIDER/MODEL`；`get_active()` 支持 `kind="video"` |
| `backend/app/api/routes.py` | `_EDITABLE_SETTINGS` 新增 §5.5 全部键（分组「AI漫剧」「模型配置」） |
| `backend/app/ai/base.py` | `BaseImageProvider`（从 cover.py 图片调用核心抽出，画幅 / 参考图参数化）+ `BaseVideoProvider` 抽象（submit/poll/cancel） |
| `backend/app/services/cover.py` | 图片调用核心改走 `BaseImageProvider`（封面行为与参数不变，回归现有封面测试） |
| `backend/app/ai/providers/openai_video.py` | OpenAI 兼容视频草案 provider（不接真实厂商） |
| `backend/app/services/drama/prompts.py` | `SCRIPT_PROMPT / ASSET_PROMPT / style_base / emotion_map / camera_map` 模板 |
| `backend/app/services/drama/script.py` | 剧本分镜 LLM + 校验 + 落库 |
| `backend/app/services/drama/assets.py` | 资产设定 + 定妆图 + 音色推荐 |
| `backend/app/services/drama/shots.py` | 分镜图生成（一致性三锚定） |
| `backend/app/services/drama/tts.py` | 逐镜逐句配音 + 拼接 + 响度 |
| `backend/app/services/drama/video.py` | 视频阶段编排（submit/poll/降级 skipped） |
| `backend/app/services/drama/compose.py` | ffmpeg 图文版 / 完整版合成 + SRT + sidecar |
| `backend/app/services/drama/pipeline.py` | 阶段状态机、预算熔断、`drama_usage` 记账 + `spent_cny` 累加 |
| `backend/app/services/drama/queue.py` | 独立车道 + 启动恢复 + 看门狗接线 |
| `backend/app/api/drama_routes.py` | §7 全部接口（含 MP4 sign/download） |
| `backend/tests/test_drama_*.py` | mock provider 单测：分镜校验、一致性 seed、stale 跳过、预算 blocked、断点续跑、降级路径、API 归属 |

### 13.2 前端

| 文件 | 动作 |
|---|---|
| `frontend/src/components/DramaPage.tsx` | 作品库列表 |
| `frontend/src/components/DramaWorkbenchPage.tsx` | 工作台（步骤条 / 集选择器 / 阶段 Tab / 横幅 / 播放器）；替代并删除 `DramaDraftPage.tsx` |
| `frontend/src/components/CreateDramaDialog.tsx` | 新建弹窗（三来源） |
| `frontend/src/components/ProviderModelsEditor.tsx` | kind=video 模型行 + 「激活视频」卡片 |
| `frontend/src/lib/api.ts` | drama API 方法 |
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
| 阶段 | `script / assets / shots / tts / video / compose` | 工作台步骤一一对应 |
| 任务状态 | `queued / running / success / failed / cancelled / blocked` | blocked 仅预算熔断 |
| 资产 kind | `character / scene`；资产状态 `draft / imaged / failed` | — |
| 情绪 | `calm / happy / sad / angry / fearful / surprised / disgusted / tense` | 与 TTS 情绪参数对齐 |

集状态推进（阶段成功后取交集，可回退到 stale 触发重跑）：

```
draft ─script→ scripted ─assets→ assets_ready ─shots→ shots_ready
      ─tts→ voiced ─video→ video_ready ─compose→ composed ─export→ exported
                     └─（无视频模型，直接 compose 图文版）→ composed
```

### 14.2 分镜 JSON 示例（script 阶段 LLM 输出 / 分镜表展示同构）

```json
{
  "episode": { "idx": 1, "title": "除名之日", "synopsis": "杂役弟子被逐出宗门，一头会说话的猪开口叫他主人。", "prev_summary": null },
  "shots": [
    {
      "idx": 1,
      "scene_desc": "青云宗大殿外，暴雨，少年跪在青石板上，周围弟子指指点点",
      "asset_ids": [1],
      "scene_asset_id": 9,
      "emotion": "sad",
      "camera_move": "push_in",
      "duration_sec": 5,
      "lines": [
        { "speaker_asset_id": 0, "text": "被逐出青云宗那天，所有人都等着看他饿死。", "emotion": "calm" }
      ]
    },
    {
      "idx": 2,
      "scene_desc": "破庙内，篝火，少年抬头，猪的眼中闪过金光",
      "asset_ids": [1, 2],
      "scene_asset_id": 10,
      "emotion": "surprised",
      "camera_move": "static",
      "duration_sec": 5,
      "lines": [
        { "speaker_asset_id": 2, "text": "主人，别怕。", "emotion": "happy" }
      ]
    }
  ]
}
```

### 14.3 开发顺序（仅代码依赖顺序）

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

### 14.5 调研来源（摘要）

- 行业链路与成本：[电影界 · AI漫剧工具进入填空式全链路时代](https://www.dianyingjie.com.cn/2026/1102/410907.shtml)（Tago Movie 六步流程、单人周更链路、每集成本量级、角色崩坏痛点）
- 工程实践（分镜 JSON Schema / 异步轮询 / seed+参考图锚定 / 预算熔断 / 提示词模板化 / sidecar 复现）：[火星人教育 · AI漫剧批量生产工程技巧](https://www.2ds.cn/ai-comic-batch-api-automation-tips)
- 角色一致性开源路线：[StoryDiffusion](https://storydiffusion.github.io/)（Consistent Self-Attention 多图一致 + Motion Predictor 图生视频）
- 视频生成开源备选：[EasyAnimate（阿里，中文 README）](https://github.com/ZardZen/EasyAnimate/blob/main/README_zh-CN.md)、[MuseTalk / LivePortrait 对口型与肖像驱动方向](https://www.aiposthub.com/liveportrait-open-source-portrait-animation-guide-20261130)（本期均不引入，记为后续候选）

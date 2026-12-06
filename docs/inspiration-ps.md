# 「灵感」功能产品说明书（PS）

**版本：** v1.0  
**日期：** 2026-12-06  
**状态：** 待开发（一次性完整交付，无分期、无 MVP）  
**目标读者：** DSH 开发 Agent  
**代码仓库：** `/opt/audio-book/audio-book`  
**UI 强制规范：** `docs/design-language.md`（实现前先读，实现后同步更新）  
**产品定位：** 自用工具（单用户），不对外 SaaS

---

## 1. 背景与目标

### 1.1 背景

平台已有「AI 小说创作」「AI 有声书」，「AI 漫剧」「AI 短剧」为 disabled 占位。创作的第一步——选题——目前依赖人工浏览平台榜单，存在三个问题：

1. 信息分散在多个平台，无法统一沉淀；
2. 看到爆款后无法快速转成可执行项目；
3. 没有历史记录，无法复盘"当时为什么选这个题"。

本功能把"选题情报"产品化：每天自动采集公开网络信号，提炼成一条结构化灵感（选题卡），并可一键创建小说项目或漫剧草稿项目。

### 1.2 产品目标

1. **每日 05:00（Asia/Shanghai）自动生成 1 条灵感**，支持手动立即生成。
2. **灵感库**：浏览、筛选、评估、编辑、淘汰、重新生成，全生命周期可追溯。
3. **每条灵感 = 公共选题字段 + 小说可执行 payload + 漫剧可执行 payload**，两种形态都能一键创建。
4. **可观测**：来源管理、运行记录、失败重试、连续失败熔断。
5. **可复用**：采集与解析复用 `backend/app/services/daily/` 的现有能力，不重复造轮子。

### 1.3 非目标（本期不做）

- 不做完整 AI 漫剧生产（分镜、出图、渲染、合成）——只做"漫剧草稿项目"创建与占位详情页。
- 不做多用户协作、团队权限、对外 SaaS。
- 不做版权采购 / 授权管理。
- 不做自动发布到任何外部平台。
- 不做模型训练 / 微调。

### 1.4 成功标准

- 连续 7 天自动运行成功，每天恰好 1 条，主题不重复。
- 每条灵感至少 3 个来源证据，公共字段完整率 100%。
- 一键创建成功率 100%，重复点击不重复创建项目。
- 任一运行失败可在 1 次点击内重试，错误信息能定位到来源或阶段。
- `pytest backend/tests -q` 全量通过；`npm run build` 通过。

---

## 2. 用户与权限

- **单用户（管理员）自用**，沿用现有 JWT 认证体系。
- 所有数据表带 `owner_user_id`，接口按当前登录用户过滤（即使当前只有一个用户，也保持一致，避免未来多用户改造）。
- 仅管理员可执行：来源增删改、调度配置、删除灵感、重置熔断。
- 灵感生成使用平台现有 LLM provider（`ai.factory.get_llm()`），不新增模型账号体系。

---

## 3. 名词定义

| 名词 | 定义 |
|---|---|
| 信号 Signal | 从来源抓取的一条原始信息：标题、链接、摘要、发布时间、来源 |
| 灵感 Inspiration | 由一组信号提炼出的结构化选题卡，含公共字段 + 小说 payload + 漫剧 payload |
| 运行 Run | 一次「采集 → 去重 → 打分 → 提炼 → 入库」的执行记录 |
| 来源 Source | 可配置的采集源：`rss` / `html` / `api` |
| 一键创建 | 前端统一调用 `POST /api/inspirations/{id}/create`，由灵感层用 payload 调用目标模块的创建逻辑，生成小说项目或漫剧草稿 |
| 自动运行 | 每天 05:00 由内置调度器触发的运行 |
| 手动运行 | 用户点击「立即生成」触发的运行 |

---

## 4. 信息架构与导航

### 4.1 导航

- 左侧「创作中心」新增一级菜单项：`灵感`
- **位置：放在 `AI小说创作` 之前**（选题是创作起点）
- 图标：新增 `sparkles` 图标（按 `AppSidebar.tsx` 现有 SVG 风格绘制，不得使用 emoji）
- 路由：`#/inspiration`（列表）、`#/inspiration/:id`（详情）
- 同时新增 `#/drama/:id` 路由（漫剧草稿详情占位页），但**不启用侧边栏 `AI漫剧` 菜单**，仅从灵感一键创建后跳转使用。

### 4.2 面包屑与状态胶囊

| 页面 | 面包屑 |
|---|---|
| 灵感库 | `灵感 · 灵感库` |
| 灵感详情 | `灵感 · 灵感详情` |
| 漫剧草稿 | `灵感 · 漫剧草稿` |

- 顶栏状态胶囊：`灵感`（总数）、`待评估`、`已采用`
- 颜色语义：总数=brand、待评估=cold、已采用=ok
- 不在页面内容顶部放大统计卡（遵循 design-language §1.2）

### 4.3 页面标题

- 标题：`灵感`
- 副标题：`每天一条可执行选题，一键开启小说或漫剧创作。`

---

## 5. 功能需求

### 5.1 灵感库（Tab 1）

**顶部操作区**

- 主操作：`立即生成`（primary，唯一主按钮）
- 次操作：`刷新`（ghost）
- 生成中：显示横幅「正在生成灵感 · 阶段：提炼中 · 65%」，`立即生成` 禁用

**列表**

- 列顺序：`日期 / 标题 / 一句话卖点 / 题材 / 综合推荐 / 状态`
- 不设操作列，整行可点击进入详情（遵循 design-language §3.6）
- 默认排序：日期倒序；可选「综合推荐」降序
- 分页：每页 20 条

**筛选**

- 日期范围：默认近 30 天
- 状态：全部 / 待评估 / 已采用 / 已淘汰 / 已替代
- 题材大类：下拉（复用 `novelGenres.ts` 的题材库）
- 关键词：标题 / 卖点模糊搜索

**状态 chip 映射**

| 数据状态 | 中文文案 | 语义色 |
|---|---|---|
| `new` | 待评估 | cold |
| `adopted` | 已采用 | ok |
| `rejected` | 已淘汰 | muted |
| `superseded` | 已替代 | muted |

**空状态**

- 标题：`还没有灵感`
- 说明：`每天 05:00 自动生成一条，也可以立即手动生成。`
- 主按钮：`立即生成`

**加载 / 错误**

- 列表加载使用 skeleton（不整页 spinner）
- 请求失败：显示错误说明 + `重试` 按钮

### 5.2 灵感详情

**顶部**

- 返回列表
- 标题 + 日期 + 状态 chip + 综合推荐分（0–100）
- 主操作：`一键创建`（下拉菜单：`创建小说项目` / `创建漫剧草稿`）
- 次级操作：`编辑`、`重新生成`、`淘汰`

**内容区块（按顺序）**

1. **选题卡（公共字段）**
   - 工作标题
   - 一句话卖点（logline）
   - 推荐类型（漫剧优先 / 小说优先）
   - 受众（男频/女频 + 年龄段 + 阅读/观看场景）
   - 题材大类 / 细分题材
   - 主题（核心情绪价值）
   - 核心钩子（前 3 秒 / 前三章）
   - 主角设定（身份、欲望、阻碍、金手指）
   - 节奏（爽点 / 反转密度）
   - 平台与变现建议
   - 规模建议（小说：章数 × 每章字数；漫剧：集数 × 单集时长）
2. **小说可执行信息**
   - 受众、一级题材、细分题材
   - 可直接用于新建小说的主题正文（200–4000 字）
   - 补充意见
   - 目标章数、每章字数
   - 对标作品与差异化卖点
3. **漫剧可执行信息**
   - 受众、题材大类/细分
   - Logline、前 3 秒钩子
   - 主角设定
   - 视觉风格（默认 `2D国漫厚涂`）
   - 目标集数、单集时长、画幅（默认 9:16）
   - 变现平台建议
   - 对标作品与差异化卖点
4. **评分与理由**
   - 热度、竞争度、供给缺口、可执行性四项子分
   - 竞争度是反向指标：值越高越红海，对综合分的贡献越低（综合分按 `100-competition` 计入，见 §8.3）。为避免用户把「竞争度高分」误读为好事，UI 不得直接以正向分数形式展示该子分；改用「竞争压力」措辞（如「竞争压力：高」），或展示反向后的「蓝海度」（`100-competition`，越高越好）。两种展示方式二选一，全站保持一致
   - 综合推荐分与一句话理由
5. **来源证据**
   - 每条：标题（可点击外链）、来源名称、发布时间、抓取时间、摘录（≤300 字；摘录为空时显示「（无摘录）」，见 §5.5）、可信度标签
   - 至少 3 条，按相关度排序
6. **生成信息**
   - Run ID、生成时间、模型名、Prompt 版本、触发方式

**编辑**

- 点击「编辑」进入编辑态（可复用弹窗或行内编辑），可修改：标题、logline、受众、题材大类、细分题材、主题、钩子、主角设定、节奏、平台/变现建议、小说 payload、漫剧 payload
- 公共字段中受众、题材大类/细分题材可改（题材判错时的纠错方式：直接编辑，无需重新生成）。约束：受众只能是 `male` / `female`；题材大类须属于 `novelGenres.ts` 的 `NOVEL_GENRES`，细分题材须属于其 `subs`。
- 公共字段与两套 payload 中的受众/题材不自动联动；一键创建以 payload 为准，改了公共字段后需自行同步对应 payload。
- 不可改：推荐类型、评分、来源证据、`dedupe_key`（编辑题材后不会重算，属已知限制）。
- 保存调用 `PATCH /api/inspirations/{id}`

**状态流转**

```
new（待评估）
  ├─ 一键创建成功 → adopted（已采用）
  ├─ 手动淘汰 → rejected（已淘汰）
  └─ 重新生成 → superseded（已替代）
adopted（已采用）
  └─ 重新生成 → superseded（已替代）；已创建的项目保留，created_project_type/created_project_id 仍留在旧条目上
```

**重新生成**

- `new` 与 `adopted` 条目均可重新生成。生成一条新灵感（新 Run），旧条目标记 `superseded`，新条目 `regenerated_from_id` 指向旧条目。
- 新条目继承旧条目的题材偏好（作为 prompt 输入），但必须重新采集信号。

### 5.3 生成（自动 + 手动）

**自动调度**

- 每天 `INSPIRATION_DAILY_TIME`（默认 05:00，时区 `INSPIRATION_TIMEZONE`，默认 Asia/Shanghai）自动运行一次，生成 1 条灵感。
- 调度器为进程内异步任务（单 uvicorn worker 部署，与现有 `job_tasks` 看门狗模式一致），每 30 秒检查一次。
- 服务重启补跑：启动时若当天（目标时区日期）已过 `INSPIRATION_DAILY_TIME` 且当天无 `auto/auto_catchup` 运行记录，则补跑一次，`trigger=auto_catchup`；当天已有记录（包括已失败的）则不补跑，见 §5.8。
- 同一天最多一条自动运行，成功或失败都算（数据库唯一索引兜底）。

**手动运行**

- 任意时间点击「立即生成」。
- 手动运行生成新条目，不覆盖当天自动条目。
- 同一时刻全局只允许一个运行（自动或手动）：若已有运行中，返回 409 + 提示「已有生成任务在运行中」。

**运行阶段与进度**

| 阶段 | progress | 说明 |
|---|---|---|
| `collect` | 5–30 | 并发抓取所有启用来源 |
| `dedupe` | 30–45 | URL/标题去重、30 天主题去重 |
| `score` | 45–65 | LLM 批量打分 |
| `distill` | 65–90 | LLM 提炼成结构化灵感 |
| `persist` | 90–100 | 事务入库 |

**失败与重试**

- 单来源失败：记 `last_status/last_error`，不影响整次运行。
- 可用信号 < 3 条：运行失败，错误写「有效信号不足（N 条），请检查来源配置」。
- LLM 输出 JSON 校验失败：自动重试 2 次（指数退避 2s/8s），仍失败则运行失败。
- 连续失败 2 次：熔断（`circuit_open=true`），顶部显示告警横幅，禁止自动运行；用户可点「重置熔断」。
- 告警 webhook：复用 `DAILY_ALERT_WEBHOOK`，若 `INSPIRATION_ALERT_WEBHOOK` 非空则优先用它。

**生成数量**

- 每次运行固定生成 1 条。若未来要改，可通过 `INSPIRATION_ITEMS_PER_RUN` 配置（本期默认 1，UI 不暴露）。

### 5.4 一键创建

**入口**：灵感详情页主按钮下拉。

#### 5.4.1 创建小说项目

前端只调用本期新增接口 `POST /api/inspirations/{id}/create`（见 §7.8，请求体 `{"target_type":"novel"}`），**不得直连 `POST /api/novel/jobs`**。灵感层在该接口内完成校验与字段映射，再调用小说模块现有的创建逻辑（`backend/app/api/novel_routes.py` 背后的 service），字段映射：

| 灵感字段 | 请求字段 | 规则 |
|---|---|---|
| `novel_payload.theme` | `theme` | 灵感层校验 200–4000 字（产品约束）。后端 `CreateNovelReq.theme` 仅 `max=4000`、无下限、允许为空，不会拦截过短或为空，必须由灵感层校验 |
| `novel_payload.notes` | `notes` | 可空 |
| `novel_payload.genre` | `genre` | 必须属于 `novelGenres.ts` 的 `NOVEL_GENRES` |
| `novel_payload.subgenre` | `subgenre` | 必须属于对应 `subs` |
| `novel_payload.audience` | `audience` | 必须显式传 `male` / `female` 之一。后端 `CreateNovelReq.audience` 默认 `general`、无枚举校验，灵感层须自行校验，非法或为空时拦截（422），不得落到后端默认值 |
| `novel_payload.target_chapters` | `target_chapters` | 灵感层显式传 20（产品预期 20 章）。后端 `CreateNovelReq.target_chapters` 默认 10，不得依赖后端默认值；范围按 `/api/novel/limits` |
| `novel_payload.words_per_chapter` | `words_per_chapter` | 默认 2500，范围按 `/api/novel/limits` |
| 固定值 | `mode` | `collab` |
| 固定值 | `goal` | `audiobook` |
| — | `idempotency_key` | `inspiration:{id}:novel` |

- 事务边界：「创建小说项目 + 灵感状态改为 `adopted` + 写入 `created_project_type='novel'` / `created_project_id` + 幂等判定」全部在灵感层 `/api/inspirations/{id}/create` 的**同一事务**内完成；任一步失败整体回滚，不出现「项目已建但灵感未标记」或反之。
- 创建成功：灵感状态 → `adopted`，记录 `created_project_type='novel'`、`created_project_id`，跳转 `#/novel/{job_id}`。
- 重复点击：若已创建，接口幂等返回原项目，按钮变为`已创建小说`，点击直接跳转原项目。
- 字段缺失/校验失败（theme 不足 200 字或超 4000 字、audience 非 `male/female`、题材不在库中等）：接口返回 422 + `missing_fields`，前端弹出「补全后创建」弹窗（复用 `CreateNovelDialog` 的表单与校验），预填已有字段，用户确认后仍调用 `POST /api/inspirations/{id}/create`，并通过请求体的 `overrides` 携带补全字段（见 §7.8）。

#### 5.4.2 创建漫剧草稿

前端同样只调用 `POST /api/inspirations/{id}/create`（请求体 `{"target_type":"drama"}`，见 §7.8），由灵感层调用本期新增的漫剧草稿创建接口 `POST /api/drama/projects` 的逻辑（见 §7.13），字段映射：

| 灵感字段 | 请求字段 |
|---|---|
| `title` | `title` |
| `logline` | `logline` |
| `audience` | `audience` |
| `genre_major` | `genre_major` |
| `genre_minor` | `genre_minor` |
| `theme` | `theme` |
| `hook` | `hook` |
| `protagonist_json` | `protagonist_json` |
| `drama_payload.style` | `style` |
| `drama_payload.episodes_target` | `episodes_target` |
| `drama_payload.duration_target_sec` | `duration_target_sec` |
| `drama_payload.aspect_ratio` | `aspect_ratio` |
| 灵感 id | `source_inspiration_id` |

- 创建成功：「创建漫剧草稿 + 灵感状态 → `adopted` + 记录 `created_project_type='drama'`、`created_project_id`」同样在 `/api/inspirations/{id}/create` 的同一事务内完成，随后跳转 `#/drama/{id}`。
- 重复点击：`source_inspiration_id` 唯一索引保证不重复；按钮变为`已创建漫剧`。
- 漫剧草稿详情页（`#/drama/:id`）本期只做只读展示：标题、logline、题材、风格、集数、单集时长、来源灵感链接；提示「漫剧生产功能建设中」。

### 5.5 来源管理（Tab 2）

**列表**

- 列：`名称 / 类型 / 地址 / 启用 / 最近抓取 / 状态`
- 不设操作列，行点击打开编辑弹窗
- 顶部主按钮：`＋ 新增来源`

**新建/编辑弹窗字段**

| 字段 | 类型 | 说明 |
|---|---|---|
| 名称 | 文本，必填 | 如「起点月票榜」 |
| 类型 | 单选：`rss` / `html` / `api` | — |
| 地址 | URL，必填 | http/https |
| 权重 | 数字 0.1–3.0 | 参与打分加权，默认 1.0 |
| 启用 | 开关 | 默认开 |
| 配置 JSON | textarea | `html` 类型必填选择器；`api` 类型填查询参数；`rss` 可空 |
| 请求头 JSON | textarea，选填 | 自定义 UA/Referer 等 |

**配置 JSON 约定**

```json
// html 类型
{
  "item_selector": "ul.list li",
  "title_selector": "a.title",
  "link_selector": "a.title",
  "date_selector": "span.date",
  "summary_selector": "p.intro",   // 可选：摘录选择器，未配置时按下方「摘录规则」回退
  "base_url": "https://example.com"
}
// 说明：选择器是 CSS 选择器，支持「class 包含」写法如 `h2[class*="_title_"]`，
// 适配 CSS Module 哈希后缀会变的站点；页面按 Content-Type/meta charset 解码
// （GBK/GB18030 均可），无需在 config_json 里指定编码。
// api 类型（magpie web_search）
{ "query": "漫剧 爆款 题材", "max_results": 20 }
```

**摘录（excerpt）规则**

- 统一上限 300 字：`rss` / `html` / `api` 三路来源的摘录最终都经过同一个截断函数，`limit=300`；入库 `inspiration_item_sources.excerpt` ≤300 字。
- `rss`：复用 `services/daily/collect.py` 时须显式传 `limit=300`（该处默认 400，不传会得到 400 字摘录）。
- `html`：优先取 `config_json.summary_selector`（可选，CSS 选择器）命中的文本；未配置或未命中时回退：取条目根元素（`item_selector` 命中节点）的文本，去掉与 title 命中部分重复的文字，折叠空白后截 300 字。
- `api`：magpie web_search 只返回结果 URL（不含 title/snippet），因此对每条结果 URL
  做一次 SSRF 防护下的轻量抓取，只取 `<title>` 与 meta description（title 截 256 字、
  摘录截 300 字）；抓取失败/超时/超预算时回退「URL 当标题、摘录为空」，不阻塞整次运行。
- 摘录为空不视为信号无效：榜单页常只有标题行。摘录为空的信号照常参与评分与聚类，但参与打分时降权（同「无发布时间」的处理方式）；UI 来源证据处显示「（无摘录）」。
- 一期不做详情页二次抓取：`html` 摘录 = 列表页可见文本，不跟进条目链接抓正文。

**测试抓取**

- 弹窗内提供 `测试抓取` 按钮，返回：抓取条数、前 3 条标题、耗时、错误信息。
- 测试结果不落库。

**删除**

- 编辑弹窗底部 `删除来源`（danger），二次确认。

**默认来源（首次启动自动 seed）**

- 内置 **N 条 magpie 搜索来源，N = `INSPIRATION_SEARCH_QUERIES_JSON` 的默认查询词数**
  （当前 5 条），每条来源对应一个查询词：
  - name =「灵感搜索 · {词}」（截 128 字）、`config_json={"query": 词, "max_results": 20}`；
  - 一源一词是为了让每个查询词拥有独立的 `source_id` —— 选题阶段 `select_topic`
    按 source_id 去重统计主题簇来源数，硬性要求 ≥ `INSPIRATION_MIN_SOURCES`（默认 3），
    只 seed 1 条来源会让 distinct 来源数=1、选题必然失败；
- 调用激活 LLM 厂商（magpie 网关）的 OpenAI Responses 格式 web_search，
  key/base_url/model 复用 `PROVIDERS_CONFIG`；未配置 magpie LLM 则该来源返回空信号并记录日志；
- seed 时机：后端 lifespan 初始化时，若 `inspiration_sources` 表为空则插入 N 条，
  owner 取 seed admin 用户；表已有任意来源则不重复插入（兼容手动预置的数据）；
- **另内置 HTML 榜单来源**（实测可稳定抓取）：
  - 起点月票榜（移动端）`https://m.qidian.com/rank/yuepiao/`，需移动端 User-Agent
    （写在来源的 headers_json）；item=`div.y-list__item`、书名=`h2[class*="_title_"]`、
    链接=`a[class*="_bookItem_"]`、简介=`p[class*="_bookDesc_"]`；
  - 原生短剧热播榜（zongyimi）：两步榜单来源——先抓入口页
    `https://www.zongyimi.com/drama/rankings/native/` 取最新一期链接（`a.rank-date-card`
    第一个），再抓榜单页；榜单页 item=`ol.rank-list li.rank-row`、
    剧名/链接=`div.rank-work-title h2 a`、简介=`p.rank-work-summary`（截 300 字）；
- 用户仍可在来源管理中自行新增 RSS / HTML / 更多 api 来源。

**安全（SSRF）**

- 仅允许 `http` / `https`；
- 解析域名后拒绝私有 IP、回环、链路本地地址；
- 重定向后重新校验；
- 响应体最大 2 MB，超时 20 秒；
- HTML 解析只取文本，不执行脚本。

### 5.6 运行记录（Tab 3）

**列表**

- 列：`时间 / 触发方式 / 状态 / 阶段 / 耗时 / 信号数 / 结果`
- 行点击打开运行详情弹窗
- 分页 20；保留最近 90 天（`INSPIRATION_RETENTION_DAYS`）

**运行详情弹窗**

- 基本信息：run_id、trigger、开始/结束时间、状态、阶段、进度
- 统计：抓取信号数、去重后信号数、生成灵感链接
- 阶段时间线（collect/dedupe/score/distill/persist 各耗时）
- 日志尾部 200 行（等宽字体，可复制）
- 操作：`重试`（仅失败运行）、`查看灵感`（成功运行）

### 5.7 设置项

在「系统 → 设置」新增分组「灵感」，写入现有 `_EDITABLE_SETTINGS`：

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `INSPIRATION_ENABLED` | bool | true | 总开关（关闭后不自动运行，手动也禁用） |
| `INSPIRATION_DAILY_TIME` | str | `05:00` | 每日运行时间，HH:MM；非法值处理：解析失败时回退 `05:00` 并打告警，不中断调度 |
| `INSPIRATION_TIMEZONE` | str | `Asia/Shanghai` | 调度时区（非法值回退 `Asia/Shanghai` 并告警） |
| `INSPIRATION_ITEMS_PER_RUN` | int | 1 | 每次生成条数（本期固定 1） |
| `INSPIRATION_DEDUPE_DAYS` | int | 30 | 主题去重窗口（天） |
| `INSPIRATION_SIGNAL_WINDOW_HOURS` | int | 72 | 信号时间窗口（小时） |
| `INSPIRATION_MAX_SIGNALS` | int | 200 | 单次最多处理信号数 |
| `INSPIRATION_FETCH_TIMEOUT_SECONDS` | int | 20 | 单来源抓取超时 |
| `INSPIRATION_MIN_SOURCES` | int | 3 | 生成所需最少来源数 |
| `INSPIRATION_LLM_MODEL` | str | `""` | 空 = 使用当前激活 LLM |
| `INSPIRATION_SEARCH_QUERIES_JSON` | json | 见下 | 搜索查询词列表 |
| `INSPIRATION_CIRCUIT_FAILURES` | int | 2 | 连续失败熔断阈值 |
| `INSPIRATION_ALERT_WEBHOOK` | str | `""` | 告警 webhook，空则用 `DAILY_ALERT_WEBHOOK` |
| `INSPIRATION_RETENTION_DAYS` | int | 90 | 运行记录保留天数 |

默认搜索查询词：

```json
[
  "漫剧 爆款 题材 2026",
  "短剧 分账 热门 题材",
  "网文 新书榜 上升 题材",
  "有声书 畅销榜 题材",
  "小说 改编 漫剧 趋势"
]
```

### 5.8 调度与恢复

- 新增 `backend/app/services/inspiration/scheduler.py`：
  - `ensure_scheduler_started()`：在 `main.py` lifespan 中调用；
  - 时区：保留 `INSPIRATION_TIMEZONE` 设置项，scheduler 用 `ZoneInfo(INSPIRATION_TIMEZONE)` 换算当前时间；`run_date` 取目标时区的日期（不是 UTC 日期，也不是服务器本地日期），唯一索引按该 `run_date` 占坑；
  - 每 30 秒检查一次：读取 `INSPIRATION_DAILY_TIME`，当「目标时区当前时间 >= 当日 `INSPIRATION_DAILY_TIME`」且总开关开启、未熔断、当天尚无自动运行时，创建当天 `trigger='auto'` 的运行；
  - 幂等：先查当天 `auto/auto_catchup` 记录，再依赖 `inspiration_runs` 的唯一索引 `ux_inspiration_runs_auto_date` 占坑；并发插入触发 `IntegrityError` 时回滚并跳过本次，视为「当天已尝试」（同一天自动运行最多一次）；
  - 启动时调用 `recover_stale_runs()`：把 `status='running'` 且超过 30 分钟未更新的运行标记为 `failed`，随后执行一次补跑判断（规则同 §5.3：当天已有 `auto/auto_catchup` 记录——包括刚被标记为 `failed` 的——则不补跑）。
- 失败不自动补跑：当天自动运行（`auto` 或 `auto_catchup`）已是 `failed` 时，不再自动跑第二次——唯一索引占坑即视为「当天已尝试」，也不触发 `auto_catchup`。失败运行由用户在运行记录中手动重试（`POST /api/inspirations/runs/{run_id}/retry`，见 §7.9），避免熔断场景下调度器反复烧钱。**手动重试定案为原地重跑**：复用原 `run_id` 与 `trigger`，重置 `status='running'`、`stage='collect'`、`progress=0`，清空 `finished_at` 与 `error`，保留 `started_at` 更新为本次开始时间；不新增记录、不占当天 `auto` 唯一索引坑位，同样受「同一时刻全局只允许一个运行」约束。
- 手动触发走 API `POST /api/inspirations/generate`，与自动运行共用同一把模块级锁。
- 运行状态写入 `inspiration_runs`，不依赖内存，重启可恢复。

---

## 6. 数据模型

新增 5 张表，全部使用 SQLAlchemy 2.0 `Mapped` 风格写入 `backend/app/db/models.py`；旧库迁移按 `backend/app/db/session.py` 现有 `_NEW_INDEXES` 模式补建索引。

```sql
-- 来源
CREATE TABLE inspiration_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index=True
  name VARCHAR(128) NOT NULL,
  source_type VARCHAR(16) NOT NULL,          -- rss | html | api
  url VARCHAR(1024) NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT 1,
  weight FLOAT NOT NULL DEFAULT 1.0,
  config_json TEXT NOT NULL DEFAULT '{}',
  headers_json TEXT NOT NULL DEFAULT '{}',
  last_fetch_at DATETIME,
  last_status VARCHAR(16),                   -- ok | error
  last_error VARCHAR(512),
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
-- 不再单独建 ix_inspiration_sources_owner：owner_user_id 改用列级 index=True

-- 运行
CREATE TABLE inspiration_runs (
  id VARCHAR(64) PRIMARY KEY,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；不设列级 index，用下方复合索引
  run_date DATE NOT NULL,
  trigger VARCHAR(16) NOT NULL,              -- auto | manual | auto_catchup
  status VARCHAR(16) NOT NULL,               -- running | success | failed
  stage VARCHAR(24) NOT NULL,                -- collect|dedupe|score|distill|persist|done|failed
  progress INTEGER NOT NULL DEFAULT 0,
  signals_fetched INTEGER NOT NULL DEFAULT 0,
  signals_after_dedupe INTEGER NOT NULL DEFAULT 0,
  item_id INTEGER,
  error TEXT,
  log_tail TEXT,
  started_at DATETIME,
  finished_at DATETIME,
  created_at DATETIME NOT NULL
);
CREATE INDEX ix_inspiration_runs_owner_date ON inspiration_runs(owner_user_id, run_date);
CREATE UNIQUE INDEX ux_inspiration_runs_auto_date
  ON inspiration_runs(run_date) WHERE trigger IN ('auto','auto_catchup');

-- 灵感条目
CREATE TABLE inspiration_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；已有 (owner_user_id, item_date) 复合索引，省列级 index
  run_id VARCHAR(64) NOT NULL,
  item_date DATE NOT NULL,
  title VARCHAR(256) NOT NULL,
  logline VARCHAR(512) NOT NULL,
  recommended_type VARCHAR(16) NOT NULL,     -- drama | novel
  audience VARCHAR(32) NOT NULL,             -- male | female
  audience_detail VARCHAR(256),
  genre_major VARCHAR(64) NOT NULL,
  genre_minor VARCHAR(64) NOT NULL,
  theme VARCHAR(2048) NOT NULL,
  hook VARCHAR(1024) NOT NULL,
  protagonist_json TEXT NOT NULL DEFAULT '{}',
  rhythm VARCHAR(512),
  platform_advice VARCHAR(512),
  monetization_advice VARCHAR(512),
  scale_json TEXT NOT NULL DEFAULT '{}',
  novel_payload_json TEXT NOT NULL DEFAULT '{}',
  drama_payload_json TEXT NOT NULL DEFAULT '{}',
  payload_version INTEGER NOT NULL DEFAULT 1,
  score_heat INTEGER NOT NULL DEFAULT 0,
  score_competition INTEGER NOT NULL DEFAULT 0,
  score_gap INTEGER NOT NULL DEFAULT 0,
  score_feasibility INTEGER NOT NULL DEFAULT 0,
  score_total INTEGER NOT NULL DEFAULT 0,
  score_reason TEXT,
  status VARCHAR(16) NOT NULL DEFAULT 'new', -- new | adopted | rejected | superseded
  created_project_type VARCHAR(16),          -- novel | drama
  created_project_id VARCHAR(64),
  regenerated_from_id INTEGER,
  dedupe_key VARCHAR(64) NOT NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE INDEX ix_inspiration_items_owner_date ON inspiration_items(owner_user_id, item_date);
CREATE INDEX ix_inspiration_items_status ON inspiration_items(status);
CREATE INDEX ix_inspiration_items_dedupe ON inspiration_items(dedupe_key);

-- 灵感 ↔ 来源证据
CREATE TABLE inspiration_item_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id INTEGER NOT NULL REFERENCES inspiration_items(id) ON DELETE CASCADE,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index=True
  source_id INTEGER,
  title VARCHAR(512) NOT NULL,
  url VARCHAR(1024) NOT NULL,
  published_at DATETIME,
  fetched_at DATETIME NOT NULL,
  excerpt VARCHAR(512) NOT NULL,             -- ≤300 字
  credibility VARCHAR(16) NOT NULL DEFAULT 'medium', -- high | medium | low
  sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_inspiration_item_sources_item ON inspiration_item_sources(item_id);

-- 漫剧草稿项目（最小契约，供一键创建）
CREATE TABLE drama_projects (
  id VARCHAR(64) PRIMARY KEY,
  owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- nullable；列级 index=True
  title VARCHAR(256) NOT NULL,
  logline VARCHAR(512),
  audience VARCHAR(32),
  genre_major VARCHAR(64),
  genre_minor VARCHAR(64),
  theme TEXT,
  hook VARCHAR(1024),
  protagonist_json TEXT DEFAULT '{}',
  style VARCHAR(128) DEFAULT '2D国漫厚涂',
  episodes_target INTEGER DEFAULT 10,
  duration_target_sec INTEGER DEFAULT 90,
  aspect_ratio VARCHAR(16) DEFAULT '9:16',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  source_inspiration_id INTEGER,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
);
CREATE UNIQUE INDEX ux_drama_projects_source_insp
  ON drama_projects(source_inspiration_id) WHERE source_inspiration_id IS NOT NULL;
```

**`owner_user_id` 统一写法（5 张表一致，与现有 `Project` / `CreationJob` 相同）**

- 列定义：`nullable=True` + `ForeignKey("users.id", ondelete="SET NULL")`；`inspiration_sources` 原先的 `CASCADE` 改为 `SET NULL`。
- 索引：`inspiration_sources`、`inspiration_item_sources`、`drama_projects` 用列级 `index=True`（`sources` 不再单独建 `ix_inspiration_sources_owner`）；`inspiration_runs` 用 `(owner_user_id, run_date)` 复合索引；`inspiration_items` 已有 `(owner_user_id, item_date)` 复合索引，省列级 `index`。
- 删除语义注意：本项目 SQLite **未开启 `foreign_keys=ON`**，DDL 中的 `ON DELETE` 不会被数据库执行，删除语义必须靠 ORM relationship 显式处理：
  - 删除灵感条目 → 通过 relationship 级联删除其 `inspiration_item_sources`；
  - 删除用户 → 各表 `owner_user_id` 置 NULL，不删业务数据；
  - `inspiration_item_sources.source_id` 未声明外键，删除来源不联动证据行（证据已冗余存储标题/链接/摘录）。

---

## 7. API 设计

所有接口挂载在 `/api` 前缀下，使用现有 `get_current_user` 鉴权依赖。响应直接返回 JSON（与现有路由风格一致）。

### 7.1 灵感列表

`GET /api/inspirations?page=1&page_size=20&status=&genre_major=&q=&date_from=&date_to=`

响应：

```json
{
  "items": [
    {
      "id": 1,
      "item_date": "2026-12-06",
      "title": "被宗门除名后我靠养猪成圣",
      "logline": "被逐出宗门的杂役弟子，靠一头会说话的猪逆袭成圣。",
      "genre_major": "玄幻",
      "genre_minor": "东方玄幻",
      "score_total": 86,
      "status": "new",
      "recommended_type": "drama"
    }
  ],
  "total": 12,
  "page": 1,
  "page_size": 20
}
```

### 7.2 当前状态

`GET /api/inspirations/status`

```json
{
  "enabled": true,
  "running": false,
  "circuit_open": false,
  "consecutive_failures": 0,
  "next_run_at": "2026-12-07T05:00:00+08:00",
  "current_run": null
}
```

### 7.3 手动生成

`POST /api/inspirations/generate`

```json
{ "trigger": "manual" }
```

- 成功：`202 {"run_id":"run_20261206153000","started_at":"..."}`
- 已有运行：`409 {"detail":"已有生成任务在运行中，请稍候"}`

### 7.4 灵感详情

`GET /api/inspirations/{id}`

返回完整字段 + `sources` 数组（标题/链接/发布时间/摘录/可信度/来源名）。

### 7.5 编辑灵感

`PATCH /api/inspirations/{id}`

可编辑字段：`title`、`logline`、`audience`、`genre_major`、`genre_minor`、`theme`、`hook`、`protagonist_json`、`rhythm`、`platform_advice`、`monetization_advice`、`novel_payload_json`、`drama_payload_json`（`audience` / `genre_major` / `genre_minor` 的约束见 §5.2「编辑」）。

### 7.6 淘汰

`POST /api/inspirations/{id}/reject` → `{"status":"rejected"}`

### 7.7 重新生成

`POST /api/inspirations/{id}/regenerate` → `202 {"run_id":"...","item_id":null}`；完成后旧条目 `superseded`。

### 7.8 一键创建

`POST /api/inspirations/{id}/create`

```json
{ "target_type": "novel" }
```

响应：

```json
{ "project_type": "novel", "project_id": "job_xxx", "redirect": "#/novel/job_xxx" }
```

- 已创建：`200` 返回原项目（幂等）。
- 字段不合法：`422` + `{"detail":"...","missing_fields":["target_chapters"]}`，前端弹补全框。
- `target_type` 为 `novel` 或 `drama`，前端两种一键创建都只调本接口（见 §5.4.1 / §5.4.2），不直连 `/api/novel/jobs`。
- 事务边界：项目创建、灵感状态改 `adopted`、写入 `created_project_type` / `created_project_id`、幂等判定，全部在本接口同一事务内完成。
- 补全后创建：请求体可附带可选的 `overrides` 对象，携带用户在补全弹窗中修正的字段（仅允许 §5.4.1 映射表中的 `theme` / `genre` / `subgenre` / `audience` / `target_chapters` / `words_per_chapter` / `notes`），校验规则与原字段相同，仍走本接口的同一事务与幂等。

### 7.9 运行记录

`GET /api/inspirations/runs?page=1&page_size=20`

`GET /api/inspirations/runs/{run_id}` → 含阶段耗时与日志尾部。

`POST /api/inspirations/runs/{run_id}/retry` → 仅 `failed` 可重试；原地重跑（复用原 `run_id`/`trigger`，重置状态与阶段，不新增记录）。

### 7.10 熔断重置

`POST /api/inspirations/reset-circuit`

### 7.11 来源 CRUD

- `GET /api/inspirations/sources`
- `POST /api/inspirations/sources`
- `PATCH /api/inspirations/sources/{id}`
- `DELETE /api/inspirations/sources/{id}`
- `POST /api/inspirations/sources/{id}/test` → `{"ok":true,"count":18,"samples":["标题1","标题2","标题3"],"elapsed_ms":820}`

### 7.12 调度配置（可选，复用设置页）

设置项通过现有 `/api/settings` 读写，不新增专用接口。

### 7.13 漫剧草稿创建（本期新增最小契约）

`POST /api/drama/projects`

```json
{
  "title": "被宗门除名后我靠养猪成圣",
  "logline": "被逐出宗门的杂役弟子，靠一头会说话的猪逆袭成圣。",
  "audience": "male",
  "genre_major": "玄幻",
  "genre_minor": "东方玄幻",
  "theme": "...",
  "hook": "...",
  "protagonist_json": "{}",
  "style": "2D国漫厚涂",
  "episodes_target": 10,
  "duration_target_sec": 90,
  "aspect_ratio": "9:16",
  "source_inspiration_id": 1
}
```

- 幂等：同一 `source_inspiration_id` 重复创建返回已存在的草稿。
- `GET /api/drama/projects/{id}` 返回草稿详情。

---

## 8. 生成管线

### 8.1 采集

- 遍历所有 `enabled=true` 的来源，按来源类型分派：
  - `rss`：复用 `services/daily/collect.py` 的 `parse_feed_xml`、`clean_title`、`strip_html`；
  - `html`：`httpx` 抓取 + BeautifulSoup 按 `config_json` 选择器解析；
  - `api`：调用激活 LLM 厂商（magpie 网关）的 OpenAI Responses 格式 web_search
    （`POST {base_url}/responses`，`tools:[{"type":"web_search"}]`），key/base_url/model
    复用 `PROVIDERS_CONFIG`；搜索返回的每条结果 URL 再经 SSRF 防护的轻量抓取补齐
    title + meta description（单条 10s、并发 5、全程 60s 预算），失败回退 URL 当标题。
- 每个来源独立 `try/except`，失败写 `last_error`，不中断整次运行。
- 时间窗口：`INSPIRATION_SIGNAL_WINDOW_HOURS`（默认 72 小时），无发布时间的条目保留但降权。
- 摘录：三路来源的摘录统一经同一截断函数，`limit=300`（RSS 复用 `daily/collect.py` 时须显式传 `limit=300`，该处默认 400）；摘录为空的信号保留、降权，不算无效信号；`html` 不做详情页二次抓取。规则见 §5.5「摘录（excerpt）规则」。
- 单来源最多 50 条，全量最多 `INSPIRATION_MAX_SIGNALS`（默认 200）。

### 8.2 标准化与去重

- 标题清洗：去 HTML、去 `【】` 前缀、折叠空白（复用 daily 的 `clean_title`）。
- URL 规范化：去 utm/跟踪参数、统一小写域名、去 fragment。
- 精确去重：URL hash。
- 标题近似去重：`difflib.SequenceMatcher.ratio() >= 0.88` 视为重复。
- 主题去重：与近 `INSPIRATION_DEDUPE_DAYS`（30 天）内已有灵感的 `dedupe_key` 比对；`dedupe_key = sha256(genre_major + ":" + 核心主题词)`。

### 8.3 打分

LLM 批量打分（每批 20 条），输出每条四个维度 0–100 分及一句话理由：

| 维度 | 含义 | 权重 |
|---|---|---|
| `heat` 热度 | 讨论量/榜单排名/增速 | 35% |
| `gap` 供给缺口 | 同类作品少、需求未被满足 | 30% |
| `competition` 竞争度 | 越高越红海（反向计分） | 20% |
| `feasibility` 可执行性 | 与自用产能/画风/成本的匹配度 | 15% |

综合分：

```
score_total = round(0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility)
```

### 8.4 聚类与选题

- 按关键词/题材聚类（可用 jieba 或简单关键词命中；若项目无 jieba，用 LLM 一次聚类）。
- 取综合分最高且来源数 ≥ `INSPIRATION_MIN_SOURCES` 的 cluster 作为当日主题。
- 若最高 cluster 来源不足，回退到下一个；全部不足则运行失败。

### 8.5 提炼

LLM 输出严格 JSON（Pydantic 校验），字段见 §6 `inspiration_items`。要求：

- 必须引用 `source_ids`，且每个关键判断能在来源中找到依据；
- 不得编造具体数据（如"播放量 3 亿"）除非来源明确写出；
- 不得复制来源原文超过 30 字连续片段；
- `theme` 写 200–4000 字，可直接作为小说主题；
- `novel_payload` 和 `drama_payload` 都必须完整可执行。

### 8.6 入库

- 单事务写入 `inspiration_items` + `inspiration_item_sources`；
- 失败回滚，Run 标 failed，不留半成品。

### 8.7 Prompt 模板

实现时放在 `services/inspiration/prompts.py`，至少包含：

- `SCORE_PROMPT`：输入信号列表，输出 JSON 数组（id/heat/gap/competition/feasibility/reason）。
- `DISTILL_PROMPT`：输入高分 cluster + 来源摘录，输出完整灵感 JSON。
- 两个 prompt 均需包含：角色设定（资深网文/漫剧主编）、评分标准、禁止编造、输出 JSON Schema。

---

## 9. UI 规格（遵循 design-language.md）

- 所有颜色使用 CSS 变量，禁止硬编码 hex。
- 列表不设操作列，整行可点击。
- 创建/编辑使用弹窗，不用侧边抽屉。
- 状态胶囊使用 `.chip` + `.badge-dot`。
- 加载使用 skeleton；空状态含标题 + 主操作。
- Tabs 使用 `tab-indicator`。
- 页面结构：标题区 → 状态横幅（生成中/熔断）→ Tabs → 内容。
- 详情页桌面双栏：左侧 2/3（选题卡/两套 payload/来源），右侧 1/3（评分卡/生成信息/操作）。
- 移动端单栏，操作按钮吸底。
- 所有文案中文；不使用 emoji 作图标（`✨ AI 推荐` 例外）。

---

## 10. 错误处理与可观测性

- 日志前缀统一 `[inspiration]`，阶段开始/结束/失败各一条。
- Run 表记录 `log_tail`（最近 200 行），UI 可查看。
- 来源失败单独记录，不阻断整次运行。
- 连续失败熔断 + 告警 webhook。
- 所有接口错误使用 `HTTPException`，detail 为中文可执行提示。
- 生成中进程崩溃：启动时 `recover_stale_runs()` 将超时 `running` 标 `failed`，允许重试。

---

## 11. 安全与合规

- 所有接口需登录；灵感/来源/运行记录按 `owner_user_id` 过滤。
- SSRF 防护见 §5.5。
- 抓取只存标题/链接/≤300 字摘录，不存全文；不把来源原文直接写入小说/漫剧 payload。
- 遵守来源站点 robots/ToS；默认来源只选公开可访问页面；遇到 403/429 自动降频并记录。
- API Key 使用现有设置脱敏机制（`***` + 后 4 位）。

---

## 12. 验收标准（逐条可测）

1. 侧边栏「创作中心」第一项为「灵感」，面包屑为 `灵感 · 灵感库` / `灵感 · 灵感详情`。
2. 自动调度：将 `INSPIRATION_DAILY_TIME` 临时改为当前时间 +1 分钟，到点自动生成 1 条；同日重启不重复生成；当天自动运行失败后不再自动补跑，只能手动重试。
3. 手动生成：点击「立即生成」产生新条目；运行中再次点击提示 409。
4. 灵感详情：公共字段、小说 payload、漫剧 payload、四项评分、≥3 条来源全部展示，来源链接可点击。
5. 一键创建小说：前端调用 `POST /api/inspirations/{id}/create`（`target_type=novel`），由灵感层校验并映射字段（`audience` 非 `male/female`、`theme` 不足 200 字等被 422 拦截；`target_chapters` 显式为 20）；第二次点击返回原项目，不重复创建。
6. 一键创建漫剧：`drama_projects` 新增一条 `status='draft'`；重复点击不重复；跳转 `#/drama/:id` 可见只读详情。
7. 来源管理：新增/编辑/删除/测试抓取均可工作；测试返回条数与样例标题。
8. 运行记录：列表显示最近运行；失败运行可重试；详情含阶段耗时与日志尾部。
9. 熔断：连续 2 次失败后禁止自动运行并显示横幅；重置后可恢复。
10. 空状态、加载 skeleton、错误重试均符合设计语言。
11. `pytest backend/tests -q` 全量通过；`npm run build` 通过。
12. `docs/design-language.md` 已补充「灵感」导航、面包屑、列表与详情模式，并记录设计决策。

---

## 13. DSH 开发交付清单

### 13.1 后端

| 文件 | 动作 |
|---|---|
| `backend/app/db/models.py` | 新增 5 个模型：`InspirationSource`、`InspirationRun`、`InspirationItem`、`InspirationItemSource`、`DramaProject` |
| `backend/app/db/session.py` | 为上述表补建索引（参照 `_NEW_INDEXES`） |
| `backend/app/core/config.py` | 新增 §5.7 的 `INSPIRATION_*` 设置 |
| `backend/app/api/routes.py` | 将 `INSPIRATION_*` 加入 `_EDITABLE_SETTINGS` 对应分组 |
| `backend/app/services/inspiration/__init__.py` | 新建包 |
| `backend/app/services/inspiration/types.py` | Signal / Score / Distilled 数据结构 |
| `backend/app/services/inspiration/collect.py` | RSS/HTML/API 采集 |
| `backend/app/services/inspiration/dedupe.py` | URL/标题/主题去重 |
| `backend/app/services/inspiration/score.py` | LLM 打分与综合分 |
| `backend/app/services/inspiration/distill.py` | LLM 提炼 + Pydantic 校验 |
| `backend/app/services/inspiration/prompts.py` | 打分/提炼 Prompt |
| `backend/app/services/inspiration/pipeline.py` | 编排、Run 状态机、熔断 |
| `backend/app/services/inspiration/scheduler.py` | 05:00 调度与恢复 |
| `backend/app/api/inspiration_routes.py` | §7 全部接口 |
| `backend/app/api/drama_routes.py` | 漫剧草稿创建/查询 |
| `backend/app/main.py` | 注册路由；启动 scheduler；启动恢复 |
| `backend/tests/test_inspiration_*.py` | 单测：采集解析、去重、打分、提炼校验、API、调度幂等（时区换算、`IntegrityError` 兜底、失败不自动补跑）、一键创建幂等与事务回滚 |

### 13.2 前端

| 文件 | 动作 |
|---|---|
| `frontend/src/components/InspirationPage.tsx` | 列表 + 三个 Tab（灵感库/来源管理/运行记录） |
| `frontend/src/components/InspirationDetailPage.tsx` | 详情 + 编辑 + 一键创建 |
| `frontend/src/components/DramaDraftPage.tsx` | 漫剧草稿只读页 |
| `frontend/src/lib/api.ts` | 新增 inspiration/drama API 方法 |
| `frontend/src/app/page.tsx` | 新增 `inspiration-list`、`inspiration-detail`、`drama-detail` 路由与面包屑 |
| `frontend/src/components/AppSidebar.tsx` | 新增「灵感」一级项（创作中心第一位） |
| `frontend/tests/*.mjs` | 路由解析/状态映射单测（如适用） |

### 13.3 文档

| 文件 | 动作 |
|---|---|
| `docs/design-language.md` | 补充「灵感」导航顺序、面包屑、列表/详情模式、设计决策记录 |
| `README.md` | 新增「灵感」功能章节：用途、调度、来源配置、API 摘要 |

### 13.4 交付纪律

- 不重启服务、不部署；提交并 push `main`，由用户手动执行 `/opt/audio-book/reinstall.sh`。
- 保留 `$NOVEL_TTS_HOME` 运行时数据。
- 所有新增代码必须有测试；不要修改现有小说/有声书行为。

---

## 14. 附录

### 14.1 状态枚举

| 枚举 | 值 | 说明 |
|---|---|---|
| 灵感状态 | `new` / `adopted` / `rejected` / `superseded` | 待评估/已采用/已淘汰/已替代 |
| 运行状态 | `running` / `success` / `failed` | — |
| 运行阶段 | `collect` / `dedupe` / `score` / `distill` / `persist` / `done` / `failed` | — |
| 触发方式 | `auto` / `manual` / `auto_catchup` | 自动/手动/补跑 |
| 来源类型 | `rss` / `html` / `api` | — |
| 推荐类型 | `drama` / `novel` | 漫剧优先/小说优先 |

### 14.2 灵感 JSON 示例

```json
{
  "title": "被宗门除名后我靠养猪成圣",
  "logline": "被逐出宗门的杂役弟子，靠一头会说话的猪逆袭成圣。",
  "recommended_type": "drama",
  "audience": "male",
  "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
  "genre_major": "玄幻",
  "genre_minor": "东方玄幻",
  "theme": "底层逆袭 + 反套路金手指，用最卑微的身份打最响的脸。",
  "hook": "被逐出宗门那天，所有人都等着看他饿死，只有一头猪开口叫了他一声主人。",
  "protagonist_json": {
    "identity": "青云宗杂役弟子",
    "desire": "重新修炼、证明自己",
    "obstacle": "灵根被废、宗门驱逐",
    "golden_finger": "一头会说话、能预知机缘的猪"
  },
  "rhythm": "每 30 秒一个小反转，每集结尾一个打脸钩子",
  "platform_advice": "抖音/快手竖屏；番茄漫剧频道",
  "monetization_advice": "平台分账 + 付费解锁",
  "scale_json": { "episodes": 10, "duration_sec": 90 },
  "novel_payload": {
    "audience": "male",
    "genre": "玄幻",
    "subgenre": "东方玄幻",
    "theme": "（200-4000 字可直接用于新建小说的主题正文）",
    "notes": "节奏快、打脸密、避免苦大仇深",
    "target_chapters": 20,
    "words_per_chapter": 2500
  },
  "drama_payload": {
    "style": "2D国漫厚涂",
    "episodes_target": 10,
    "duration_target_sec": 90,
    "aspect_ratio": "9:16",
    "visual_refs": "金色宗门、青色灵光、粗粝麻衣"
  },
  "scores": { "heat": 88, "competition": 62, "gap": 79, "feasibility": 90, "total": 76 },
  "source_ids": [1, 2, 3]
}
```

### 14.3 开发顺序（仅代码依赖顺序，不代表产品分期）

1. 数据模型 + 配置 + 迁移
2. `services/inspiration/`（types → collect → dedupe → score → distill → pipeline → scheduler）
3. API 路由 + 漫剧草稿路由
4. 前端页面 + 路由 + 侧边栏
5. 测试 + 设计语言/README 更新

### 14.4 关键假设

- 平台为单 uvicorn worker 部署（与现有 `job_tasks` 看门狗一致）；若未来多 worker，调度需改为分布式锁。
- LLM 使用现有激活 provider；若未配置 LLM Key，生成会失败并提示「请先在设置中配置 LLM」。
- 搜索 API 复用激活 LLM 厂商（magpie 网关）的 web_search；未配置 magpie LLM 时
  api 来源返回空信号，仍可依赖 RSS/HTML 来源运行。
- 默认来源为 N 条 magpie 搜索来源（N=默认查询词数，首次启动自动 seed），
  不保证长期可用；不可用时用户可在来源管理中替换。

# AI 有声小说生成器 (Novel TTS App)

**LLM 优先** 架构的中文有声小说一键生成器。输入小说文本 → LLM 纠错 / 识别角色 / 标对白 / 分章 / 推音色 → 多音色 TTS → MP3。

一条命令启动，单进程、单端口、默认只监听 127.0.0.1。

> **UI 设计规范：** 所有页面、弹窗、列表、状态和文案必须遵循 [docs/design-language.md](docs/design-language.md)。

---

## 环境要求

| 组件 | 最低版本 |
|---|---|
| Python | **3.11+**（推荐 3.11 / 3.12，本地用 pyenv 安装最稳） |
| Node.js | **18+**（只用于构建前端静态产物，运行时无 Node 进程） |
| OS | macOS / Linux（Windows 可用 WSL2） |
| AI 服务 | 至少配置可用的 LLM 与 TTS 厂商凭据（MiniMax / 豆包 Doubao / OpenAI 兼容端点） |

---

## 启动步骤

### 1. 一键启动

```bash
cd audio-book
./start.sh
```

首次运行 `start.sh` 会自动：
- 从 `.env.example` 复制 `$NOVEL_TTS_HOME/.env`（默认 `~/.novel-tts/.env`；记得填 API Key；至少一个 LLM + 一个 TTS）
- 创建 `$NOVEL_TTS_HOME/.venv`（Python 3.11+）并装依赖
- 安装前端依赖并 `npm run build`（Next.js static export → `frontend/out/`）
- 最后启动 **单进程 uvicorn**（1 worker）
- 把 PID 写到 `$NOVEL_TTS_HOME/data/uvicorn.pid`；日志在 `$NOVEL_TTS_HOME/data/logs/`

> 更新已有部署请运行 `./deploy.sh`。`start.sh` 仅在前端产物不存在时自动构建；`deploy.sh` 会在拉取代码后重建前端，再重启服务。详见下文「升级与数据迁移」。

### 2. 打开浏览器

访问 **http://127.0.0.1:28000/**

- `/api/health` — 健康检查（无需登录）
- `/docs` — FastAPI Swagger 文档
- `/api/voices` — 当前激活厂商的内置音色 JSON
- `/media/<filename>` — 章节 MP3、ZIP、时间轴与预告片访问（需登录；Build 文件只允许所属项目的 owner 或 admin，音色试听只允许创建者或 admin）
- `/api/auth/login` — 默认账号 `admin / admin`（**首次登录后必须改密**）

### 3. 跑测试

```bash
cd audio-book
VENV_PY="${NOVEL_TTS_HOME:-$HOME/.novel-tts}/.venv/bin/python"
"$VENV_PY" -m pip install -r backend/requirements-dev.txt
"$VENV_PY" -m pytest backend/tests -q
```

测试覆盖：鉴权 / 资源归属 / 媒体鉴权（一次性签名 URL）/ 后台任务持久化（启动恢复+看门狗）/ 速率限制（login/prepare/build）/ 配置持久化（providers + settings 重启回填）/ 厂商 API 脱敏 / 上传限制 / Build 取消竞态 / 修复合重 等。

CI / 依赖：
- 依赖锁定见 `backend/requirements.lock` 与 `requirements-dev.txt`；
- Dependabot 配置 `.github/dependabot.yml`（每周一自动开 PR）；
- CI 流水线 `.github/workflows/ci.yml`（lint + pytest + pip-audit + 前端构建）。

---

## `.env` 配置说明

`start.sh` 首次启动时会把 `.env.example` 复制到 `$NOVEL_TTS_HOME/.env`（默认 `~/.novel-tts/.env`）。也可以在启动前手动创建：

```bash
mkdir -p "${NOVEL_TTS_HOME:-$HOME/.novel-tts}"
cp .env.example "${NOVEL_TTS_HOME:-$HOME/.novel-tts}/.env"
```

### 必填 / 推荐字段

| 变量 | 必须 | 默认 | 说明 |
|---|---|---|---|
| `JWT_SECRET` | ✅（prod） | `change-me-...` | JWT 签名密钥。**生产环境必须改成 ≥32 字符随机串**，否则启动直接失败 |
| `SEED_ADMIN_USER` | | `admin` | 首次启动自动创建的默认管理员用户名 |
| `SEED_ADMIN_PASS` | | `admin` | 默认管理员密码。**生产环境必须改成强密码**，否则启动直接失败 |
| `ENV` | | `dev` | `prod` 时启动会强制校验 `JWT_SECRET` / 默认密码 / `DISABLE_AUTH` |
| `DISABLE_AUTH` | | `false` | **生产环境严禁 `true`**，否则启动直接失败 |
| `BIND_HOST` | | `127.0.0.1` | 默认只监听本机；需要从其他设备访问时再按部署环境调整 |
| `PORT` | | `28000` | 监听端口 |
| `NOVEL_TTS_HOME` | | `~/.novel-tts` | `start.sh` 使用的运行时根目录，可在启动前通过环境变量覆盖 |
| `DATA_DIR` | | `$NOVEL_TTS_HOME/data` | `start.sh` 启动时设置的数据库和上传文件根目录 |
| `AUDIO_DIR` | | `$NOVEL_TTS_HOME/data/audio` | `start.sh` 启动时设置的 MP3 / ZIP 目录 |
| `DATABASE_URL` | | 指向 `$NOVEL_TTS_HOME/data/app.db` | `start.sh` 启动时设置的 SQLite URL |
| `DSH_SERVICE_TOKEN` | | 空 | DSH 插件调 `/api/agent/*` 的服务 token（请求头 `X-DSH-Token`）。留空时整个命名空间返回 503；**不要**写进前端或提交进仓库 |
| `AGENT_TASK_BUDGET_CNY` | | `2.0` | 单个创作任务的 LLM 成本熔断阈值（元），上报成本累计超限后任务置 `blocked` |
| `DAILY_OUTPUT_DIR` | | `$DATA_DIR/daily` | 日报产物根目录（每期一个子目录） |
| `DAILY_SOURCES_JSON` | | 空=内置 7 个源 | 信源数组 `[{"name","url","enabled"}]`，整体覆盖内置列表 |
| `DAILY_TTS_VOICE_ID` | | 空=自动挑 | 日报播报音色；留空取当前 TTS 厂商第一个可用音色 |
| `DAILY_TTS_CHUNK_CHARS` | | `500` | 单次合成块大小：越大语气越连贯，但字幕按块内比例切分、过大会影响字幕精度 |
| `DAILY_TTS_SENTENCE_GAP_MS` | | `350` | 句间停顿（毫秒，实际会 ±90ms 抖动） |
| `DAILY_TTS_PARAGRAPH_GAP_MS` | | `900` | 段落间停顿（毫秒，实际会 ±90ms 抖动） |
| `DAILY_TTS_SPEED` | | `1.0` | 语速（0.85–1.1 之间较自然） |
| `DAILY_TTS_EMOTION` | | `calm` | MiniMax 情绪参数（calm/happy/sad/angry/fearful/disgusted/surprised） |
| `DAILY_TTS_ATTEMPT_TIMEOUT_SECONDS` | | `420` | 单次整期合成尝试超时，超时后进入额度等待重试 |
| `DAILY_SCRIPT_MIN_CHARS` | | `3400` | 脚本低于该字数时自动让 LLM 扩写一次 |
| `DAILY_FEED_KEY` | | 空 | 播客 RSS 的 `?key=` 订阅密钥；**留空则 RSS 不开放** |
| `DAILY_LLM_ENABLED` | | `true` | 关闭后用离线模板出稿（无 LLM Key 也能跑） |
| `DAILY_TARGET_MINUTES` | | `12` | 目标时长（写进脚本 prompt） |
| `DAILY_DEDUPE_DAYS` | | `7` | 跨期去重窗口（天）：窗口内讲过的选题按 URL / 标题相似度排除或降权 |
| `DAILY_PUBLIC_BASE_URL` | | 空=按请求推导 | RSS enclosure 用的对外地址，生产建议显式设为 `https://audio-book.ls-lh.cn` |
| `DAILY_ALERT_WEBHOOK` | | 空 | 失败/熔断告警 webhook（POST JSON，兼容企业微信/飞书/Slack text 格式）；留空只写日志 |

### 多厂商配置

设置页支持 **MiniMax（LLM 与 TTS）**、**豆包 TTS**、**OpenAI 兼容 LLM** 与自定义 LLM 端点。`PROVIDERS_CONFIG` 保存厂商信息，`ACTIVE_TTS_PROVIDER` / `ACTIVE_TTS_MODEL` / `ACTIVE_LLM_PROVIDER` / `ACTIVE_LLM_MODEL` 指向激活的模型。旧的 `LLM_BASE_URL` / `LLM_MODEL_PRO` / `LLM_MODEL_FAST` 字段仅用于迁移，设置页不展示。

**思考模式开关（默认关闭）**：每个 LLM 模型条目带 `thinking` 布尔字段，设置页 LLM 模型行内显示「思考·开/关」按钮，默认关闭。关闭时统一向网关下发 `thinking: {"type":"disabled"}`（对 MiniMax 直连与 magpie 等 OpenAI 兼容网关通用；实测 magpie 不认 `enable_thinking:false`，会仍思考并把 `<think>` 泄进正文导致非法 JSON），并使用 `response_format=json_object`（schema 写入 system prompt 约束）。开启思考则不强制关闭、保留模型默认推理行为（更慢、更耗 token）。任意 OpenAI 兼容端点（如 **Magpie**：Base URL `https://magpie.ls-lh.cn/v1`、LLM 模型 `group/book`）都可直接作为一个厂商卡片添加，并在「激活 LLM」中选用；切换后 `PUT /providers` 会即时清空 LLM 实例缓存生效，无需重启。

具体厂商卡片配置请在「设置」页按厂商填写 API Key。接口**一律不回显明文**：`GET /api/providers` 返回 `***` + 末 4 位（`api_key_configured` 表示是否已配置），`GET /api/settings` 里的 `PROVIDERS_CONFIG` 也把各厂商 `api_key` / `secret` / `app_id` 换成 `***`；`PUT /api/settings` 收到掩码时视为「不修改」，保留库里原值，收到真实值才覆盖（新增厂商无法还原掩码，按空值处理）。

### 设置项里的凭据（只认 .env，不入库）

W147 起，任何凭据型设置键（`*_KEY`、`*_TOKEN`、`*_SECRET*`、`*_PASSWORD*`、
`*_WEBHOOK`、`*_CREDENTIAL(S)`，显式含 `JWT_SECRET` / `SEED_ADMIN_PASS`）都遵守三条：

- `GET /api/settings` 回显 `***` + 末 4 位（未配置回空串），`PUT` 收到 `***` 掩码视为
  「不修改」；
- **不写入 `app_settings`**：值只能来自 `.env` / 环境变量，避免随库备份扩散，
  也避免 DB 旧值把新改的 `.env` 静默压回去（`load_runtime_settings_async` 跳过这些键）；
- `PUT /api/settings` 仍会即时生效到内存（响应 `note` 会写明「不入库，重启后请在 .env 配置」），
  但重启后需要 `.env` 提供。

已落库的历史明文由一次性脚本清理（默认只删「.env 已提供」的键，避免删完凭据彻底消失；
`--force` 才强删）：

```bash
set -a && . /root/.novel-tts/.env && set +a
/root/.novel-tts/.venv/bin/python backend/scripts/purge_plaintext_settings.py          # 体检
/root/.novel-tts/.venv/bin/python backend/scripts/purge_plaintext_settings.py --apply  # 执行删除
```
删除后验证三步：① `app_settings` 里不再有敏感键；② 重启后 `GET /api/settings` 显示
`***<末4位>`（空串说明 .env 没配上）；③ 启动日志不再出现「app_settings 里仍有 N 个敏感键明文」。

### TTS 厂商与音色

在「设置 → 模型厂商」启用豆包或 MiniMax，并在「激活 TTS」选定厂商及模型。MiniMax 可选 `speech-2.8-hd`（音质优先）或 `speech-2.8-turbo`（速度和成本优先），使用 MiniMax API Key；中文语音接口默认使用官方 `https://api.minimax.cn/v1`。豆包使用官方 `seed-tts-2.0` 系统音色。音色库、试听、角色推荐、全局旁白、构建与重试均限定为当前激活厂商的官方音色。MiniMax 音色从官方 `/v1/get_voice` 的 `system` 分类读取**普通话中文系统音色**；接口暂不可用时使用仓库附带的官方普通话音色清单。粤语、四川话等非普通话音色不进入音色库，也不会参与试听、角色推荐或构建；历史数据里已保存的粤语（zh-HK）音色引用会在启动迁移中清理（角色音色置空，构建快照回退到同性别普通话音色）。项目不提供上传或复刻音色。

「启动新构建」弹窗为**本次构建**选择默认男声和女声，未选时分别取当前厂商列表中第一条相应性别音色；若与旁白相同，则取下一条。默认音色不能与旁白相同，男女默认音色可以相同。未分配音色的角色与未识别归属的对白按角色性别使用默认男声或女声，未知性别使用默认男声。这两个默认音色写入 Build 快照，重试继承，不写入项目全局设置。切换 TTS 厂商后，旧角色音色须重新选择或让新构建使用默认音色。

书籍识别在角色音色推荐前，会让当前激活的 LLM 根据书名和分布于全书的正文样本，一次生成**书籍分类、标签、卖点、介绍和默认旁白音色**。分类可为男频、女频、文学、非虚构或其他；卖点不超过 20 字（喜马拉雅专辑要求）；介绍要求把核心信息放在前 150 字。旁白从当前激活 TTS 的官方音色中按作品气质选择，男频限定男声、女频限定女声；模型返回无效音色时按分类从官方列表兜底。旁白会先落库，再从角色音色推荐候选中排除。识别重跑只填补空字段，保留已手动编辑的资料；切换 TTS 厂商后会重新选择当前厂商的旁白。LLM 配额耗尽会沿用识别任务的断点与重试机制，普通资料生成失败会记录日志并允许之后重试。

已有识别结果可在「项目设置」点击「AI 重新生成并覆盖」，直接重新生成这五项，无需重新识别角色和对白；该操作会覆盖手动编辑过的对应内容。替换项目源文件时旧书资料与旁白会清空，下次识别按新书重新生成。人工仍可在项目设置中调整生成结果。

识别时还会从喜马拉雅标签体系（`backend/app/resources/ximalaya_tags.json`）自动选择内容分类、受众、题材/子类、情节、恋爱、角色、风格、背景和最多 10 个自定义标签；模型返回的候选值会按该体系校验，自造标签会被丢弃。概览页会按分组展示全部选中的喜马拉雅标签。

书籍详情概览显示自动生成的分类、标签、卖点和介绍。介绍的前 150 字外显，其余内容可展开；这些字段可在「项目设置」中编辑；卖点输入框限制 20 字。详情概览还提供封面框，初始为空，可上传 PNG、JPEG 或 WebP（最大 8 MB）、点击「一键 AI 生成」或删除已有封面。生成时封面框显示阶段进度；成功写入对象存储后才替换原封面，失败时保留原图并显示错误。封面随项目删除，单次 Build 删除不会影响封面。

AI 封面需先在「设置 → 模型厂商」激活图片模型。推荐使用 AIHubMix 的 Gemini 图片模型（例如 `gemini-nano-banana-2.1`）：在 aihubmix 厂商卡片填写 HTTPS Base URL（`https://aihubmix.com/v1`）、API Key，并添加 `kind=image` 的模型；服务会调用 Gemini 原生接口 `https://aihubmix.com/gemini/v1beta/models/{model}:generateContent`，请求 `responseModalities=["TEXT","IMAGE"]`、`imageConfig.aspectRatio=1:1`，从 `candidates[].content.parts[].inlineData.data` 读取图片。该模型对中文书名渲染明显更可靠，prompt 参考 `/opt/novels` 的写法：明确要求书名按正确汉字显示、按分类/标签选择场景、从书名提取意象，并附带 negative prompt。旧版 MiniMax 图片模型仍可选（官方 `image-01` / `image-01-live`，`https://api.minimax.cn/v1/image_generation`），但它对中文文字渲染不稳定，可能画出伪汉字。其他图片厂商沿用 OpenAI 兼容 `POST /images/generations`，填写 HTTPS Base URL、API Key、图片模型 ID，请求 `size=1024x1024`（分镜按画幅映射 9:16→832x1472、16:9→1472x832），响应支持两种形式：`data[0].b64_json` 直接解码，或 `data[0].url`（如 magpie/opendesign 的 `opendesign/nano-banana-2`）由服务端下载（仅 http/https、120 秒超时、≤8MB、按文件头校验格式）；上游 4xx 会原样透出错误信息；其中 OpenAI 兼容分支对 **404 且响应体含 `model_not_found`** 的偶发路由错误（magpie 命中了未加载该模型的节点）自动重试 3 次（1s/2s/4s 指数退避），其它 4xx 仍不重试，重试耗尽后透传最后一次原始错误。推荐默认：`magpie` 厂商下添加 `kind=image` 的 `opendesign/nano-banana-2`（备用 `opendesign/gpt-image-2`）并激活 `active.image`；AIHubMix 的 Gemini 图片模型仍保留可随时切回。封面 prompt 会使用书名、分类、标签、卖点和介绍；生成请求超时为 240 秒，期间进度条按请求、解码、上传阶段推进；服务重启中断生成任务后，重新打开页面会显示失败，可点击再次生成。封面只保存到已配置的对象存储，未启用对象存储时上传和生成会提示先配置；浏览器通过登录态读取私有封面。

豆包保留逐段语音指令生成；激活 MiniMax 时，识别流程跳过该 LLM 阶段，合成使用 MiniMax 的音色与情绪参数。

### 对象存储与下载

在「设置 → 对象存储」选用腾讯云 COS 时，`S3_BUCKET` 填完整桶名，`S3_REGION` 填地域（例如 `ap-beijing`）。`S3_ENDPOINT` 可以填地域端点 `https://cos.ap-beijing.myqcloud.com`，也可以填控制台给出的含桶名访问域名 `https://<桶名>.cos.ap-beijing.myqcloud.com`；程序会统一处理，避免下载地址重复拼接桶名。私有桶可直接使用；`S3_PUBLIC_BASE_URL` 仅在有公开可读的 CDN 下载域名时填写，否则留空，下载链接由 COS 临时签名生成（有效期一小时）。

对象存储启用且 `STORAGE_CLEANUP_LOCAL=true`（默认）时，章节 MP3 上传成功即删除本地临时文件；LRC 直接上传；整书 ZIP 从 COS 逐章回源，并流式上传到对象存储（大文件由 SDK 分片），不在本地生成完整 ZIP。构建结束后，MP3、LRC、ZIP 交付物只保留在 COS，下载使用 COS 签名直链。打包期间本地仅暂存当前章节 MP3；目录里会保留体积较小的时间轴 JSON 和音色试听片段。设置为 `local` 或关闭 `STORAGE_CLEANUP_LOCAL` 时，整书 ZIP 会先生成在本地，再按配置归档。整书 ZIP 可能较大，下载可使用支持断点续传的客户端。

`_seg_cache` 是跨构建复用的 TTS 逐段 MP3 缓存，不是章节成品。本地存储模式会按 `TTS_SEGMENT_CACHE_TTL_DAYS`（默认 30 天）及 `TTS_SEGMENT_CACHE_MAX_SIZE_GB`（默认 20 GB）清理。W145：GC 只在服务启动与真实合成路径执行，**不再在 `services.build` 导入时触发**；`AUDIO_DIR` 不是绝对路径时一律跳过并告警，避免未加载运行时配置的脚本/测试把 `.seg_cache_gc_ts` 写进仓库工作目录。对象存储省盘模式只保留最多 512 条内存缓存，不再写磁盘缓存；升级启动时会删除已有的 `_seg_cache` 目录。这会释放本地空间，但之后重建相同内容可能再次产生 TTS 费用。

对象存储省盘模式下，章节 MP3、LRC 或 ZIP 上传失败会使构建失败，不会把仅存在本地的文件当作已交付成功；检查服务日志中的 `[storage] 归档失败` / `写入失败` 后点击“重试失败章节或打包”。若所有章节已完成而只在 LRC/ZIP 阶段失败，重试会复用远端章节重新打包，不再调用 TTS。旧构建的本地文件不会自动补传。删除构建或项目时，COS 批量删除请求会附上所需的 `Content-MD5`；若远端删除失败，数据库和本地文件仍保留，可在修复后重新点击删除。

---

## 目录结构

```
audio-book/
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI 入口 + StaticFiles 挂载前端 + /media 鉴权
│   │   ├── api/routes.py           # /api/* 路由（薄壳 → services；所有路由强制鉴权）
│   │   ├── api/agent_routes.py     # /api/agent/*（DSH 插件桥接，独立 X-DSH-Token 鉴权）
│   │   ├── api/daily_routes.py     # /api/daily/*（科技前沿日报：列表/详情/发布/音频/RSS）
│   │   ├── api/novel_routes.py     # /api/novel/*（AI 小说创作）
│   │   ├── api/inspiration_routes.py # /api/inspirations/*（灵感：列表/生成/一键创建/来源/运行记录）
│   │   ├── api/naming_routes.py    # /api/naming/*（起名：kinds/generate/ledger/ledger-names）
│   │   ├── api/drama_routes.py     # /api/drama/*（AI 漫剧：项目/集/阶段/分镜/产物）
│   │   ├── ai/
│   │   │   ├── base.py             # BaseLLMProvider / BaseTTSProvider 抽象
│   │   │   ├── factory.py          # get_llm() / get_tts()（多厂商 + ACTIVE_* 指针）
│   │   │   └── providers/
│   │   │       ├── minimax/        # MiniMax（LLM + TTS）
│   │   │       └── doubao/         # 豆包 Doubao（官方系统 TTS）
│   │   ├── services/               # 业务逻辑（全部 LLM 驱动 + 数据库 ORM）
│   │   │   ├── auth.py             # JWT + bcrypt + seed admin + ENV=prod 安全门槛
│   │   │   ├── ownership.py        # Project/Build 资源归属守卫
│   │   │   ├── drama/            # AI 漫剧：prompts/script/assets/shots/tts/video/compose/pipeline/queue
│   │   │   ├── inspiration/        # 灵感流水线：collect → dedupe → score → distill → pipeline → scheduler
│   │   │   ├── naming/             # 起名内核（零 LLM/零网络）：kinds/banks/filters/core/ledger
│   │   │   ├── project.py          # 项目 CRUD + 章节/对白/角色识别（status checkpoint 可中断恢复）
│   │   │   ├── build.py            # 构建任务（Build + BuildArtifact 三级结构）
│   │   │   ├── job_tasks.py        # 后台任务心跳、孤儿检测与恢复
│   │   │   ├── chapter.py          # 章节切分 + 合成编排
│   │   │   ├── character.py        # 角色提取 + LLM 消歧（去重）
│   │   │   ├── dialogue.py         # 对白归属（每段 speaker + confidence）
│   │   │   ├── voice_recommender.py # LLM 给角色匹配内置音色
│   │   │   ├── cover.py            # AI 封面生成 + 对象存储读写
│   │   │   ├── cover_prompt.py     # 封面 prompt（精确书名 + 类型场景）
│   │   │   ├── ximalaya_tags.py    # 喜马拉雅标签体系解析 + 候选校验
│   │   │   ├── epub_reader.py      # EPUB 解析
│   │   │   └── book_split.py       # 正则分章（兜底；LLM 分章是默认路径）
│   │   │   ├── daily/              # 科技前沿日报流水线
│   │   │   │   ├── collect.py      # RSS/Atom 采集 + 24h 窗口 + 去重
│   │   │   │   ├── cluster.py      # 事件聚类（跨源合并）
│   │   │   │   ├── score.py        # 乘法打分 + 安全一票否决 + 主题闸门
│   │   │   │   ├── script.py       # LLM 脚本（模板兜底）+ 节目简介
│   │   │   │   ├── tts.py          # 分段合成 + 拼接 + 响度标准化
│   │   │   │   ├── feed.py         # RSS 2.0 + iTunes
│   │   │   │   ├── store.py        # 每期产物目录 / 审核状态 / 运行状态
│   │   │   │   └── pipeline.py     # 编排 + 单实例运行锁
│   │   ├── db/
│   │   │   ├── models.py           # users / projects / builds / build_artifacts / project_characters / project_dialogues / project_pronunciation_rules / creation_jobs / agent_runs / name_ledger
│   │   │   └── session.py          # aiosqlite + SQLAlchemy 2.0 async
│   │   ├── resources/ximalaya_tags.json # 喜马拉雅标签原始配置
│   │   ├── resources/naming/       # 起名词库（weights.json/person_names.json 各约 61 KB + 10 个 bank json + 谐音表）
│   │   └── core/config.py          # pydantic-settings
│   ├── scripts/build_naming_weights.py # 语料 → weights.json 离线聚合（原文不入库）
│   ├── tests/                      # pytest（鉴权 + 归属 + 上传 + 任务恢复）
│   │   ├── conftest.py             # 隔离 data 目录 + Mock LLM/TTS
│   │   ├── mock_providers.py       # 离线 mock，不依赖真实 API
│   │   ├── test_auth.py            # 登录 / token / 改密 / 401 链路
│   │   ├── test_ownership_red.py   # P1 #5：跨用户归属隔离
│   │   ├── test_upload_limit_red.py # P1 #8：流式上传 413
│   │   ├── test_import_validation.py # 无效文件拒绝与导入重试
│   │   ├── test_media_auth_red.py  # /media 静态资源鉴权
│   │   ├── test_providers_api_red.py # P0 #4：API Key 脱敏
│   │   ├── test_cancel_race_red.py # Build 取消竞态
│   │   ├── test_review_fixes_red.py # 评审项回归
│   │   └── test_project_e2e.py     # 项目制流程
│   ├── pytest.ini
│   └── requirements.txt
├── agent/                          # DSH 插件：dsh-audio-book-agent
│   ├── package.json                # dsh.bundle.patch 指向 cordis.patch.yml
│   ├── cordis.patch.yml            # 把插件挂进 DSH profile
│   ├── index.js                    # 8 个 audiobook_* 工具（只调 /api/agent/*）
│   ├── skills/audiobook-pitch/     # 选题、20 字卖点、标签、封面 prompt 规范
│   └── README.md                   # 安装 / 环境变量 / 安全边界
├── .dsh/skills/                    # DSH 默认技能根（符号链接到 agent/skills/）
├── frontend/
│   ├── next.config.js              # output: 'export'
│   ├── tailwind.config.js          # 主题样式配置（当前界面固定深色）
│   ├── src/
│   │   ├── app/{layout,page,globals.css}
│   │   ├── lib/api.ts              # fetch 封装（含 token 注入）
│   │   └── components/             # ProviderModelsEditor / ToggleSwitch / DailyPage（日报）/ ...
│   └── out/                        # 构建产物，被 FastAPI StaticFiles 挂载
├── third_party/naming/             # 上游 LICENSE 原文 + SOURCE.md（Chinese-Names-Corpus / random_chinese_fantasy_names）
├── NOTICE                          # 第三方来源汇总与未取用声明
├── deploy.sh                       # 快进拉取 main、重建前端、重启并检查健康状态
├── start.sh                        # 一键启动（带 --stop / --restart / --paths 子命令）
├── .env.example
├── .gitignore
└── README.md
```

> 数据库、音频、上传文件和日志默认位于仓库外的 `$NOVEL_TTS_HOME/data/`。旧部署可能在仓库内留有 `data/`，升级前请确认实际路径，见下文「升级与数据迁移」。

---

## 数据模型 & 资源归属

```
User ──< Project ──┬──< ProjectCharacter ──< 音色 assigned_voice_id
                   ├──< ProjectDialogue
                   ├──< ProjectPronunciationRule
                   └──< Build ──< BuildArtifact (每章 MP3)
```

- `Project.owner_user_id` 显式归属：alice 创建的项目只能 alice 看到/改/删，bob 默认看不到；admin 可访问任何。
- 孤儿项目（NULL owner）启动时由 lifespan 自动归 admin。
- `/media/build_<build_id>_*` 路径通过文件名反查 build → project → owner，包括章节 MP3、整书 ZIP（兼容历史分卷）、章节预告片和时间轴 JSON。`preview_u<user_id>_*.mp3` 音色试听按用户归属校验，旧版无归属的试听文件拒绝访问。

---

## 核心业务流程（LLM 优先）

需要语义判断的步骤使用 **LLM + JSON mode + Pydantic v2 校验**；切章在本地完成，无需调用模型：

| 步骤 | LLM 做什么 | 输入 | 输出 + 自校验 |
|---|---|---|---|
| 文本纠错 | 错别字修正 + **自我评估是否合理** | 原文 | `polished_text, diff, is_reasonable, reason`。不合理 → 回退原文 + 前端 warning |
| 角色识别 | 直接提取角色（姓名/性别/年龄/性格）| 全文 | `[{name, gender, age, personality}]` |
| 角色去重 | 判断"若雪"和"林若雪"是不是同一人 | 名字对 + 上下文 | `{same_person, canonical_name}` |
| 对白归属 | 每段对白标 speaker + 置信度 | 全文 + 角色列表 | `[{anchor, speaker, confidence}]`，**禁止 narrator/unknown 兜底** |
| 切章与朗读单元 | 本地识别「第X章/节」、正文前缀、卷章合体、Markdown 和连续数字标题；无可靠标题时按段落/长度切分 | 原文 | 章节标题 + 正文；异常超长单元限制在约 3 万字符内 |
| 音色推荐 | 给每个角色匹配内置音色 | 角色 + 音色列表 | `[{character_name, suggested_voice_id, reason}]` |

合成阶段：
- 章节标题 → 旁白音色 TTS → 后插 **1.5s 静音**（直接拼静音 MP3 帧）
- 对白段之间插 **0.25s 静音**
- 段级 `segment_overrides` voice **最高优先级**
- 所有段依次合成 → 字节直接拼接 → 最终 MP3

### 对白与音质优化（M1 / M2 / M3 / M5）

- **确定性对白分段（M1）**：引号区间由本地解析器 `quote_segmenter` 按 `“”「」『』"` 等稳健切分，LLM 只负责判定「这句是谁说的」。旁白区 = 文本减去全部对白区间，**结构上不可能把对白再念一遍**，也不会因 LLM 偏移不准而漏台词；漏检的引号句用上下文就近角色名兜底音色（默认男/女声，而非旁白）。修复「旁白读一遍、对白再读一遍」与「引号不规范导致漏识别」两类问题。
- **元文本清洗（M2）**：切章后删除 `求月票/推荐票/本章完/PS/作者的话/公众号` 等非叙事行与章末抓取噪声，并识别「新书预览/公告/广告」整章跳过；只改用于合成的正文副本，不动原文件。开关 `TEXT_CLEANUP_ENABLED`（默认开）。
- **逐段情绪（M3）**：激活 MiniMax 时，prepare 用 LLM 为每句对白判定 7 类情绪（happy/sad/angry/fearful/surprised/disgusted/calm）写入 `ProjectDialogue.emotion`，合成时逐段下发；豆包仍走自然语言语音指令（`instruction`）。开关 `DIALOGUE_EMOTION_ENABLED`（默认开）。此前 MiniMax 全书固定 `calm`，是「听感平」的主因。
- **音色与响度（M5）**：角色表 `gender=未知` 时按「名字启发式（姑娘/公子…）→ 书籍分类（女频用女声）→ 男声」兜底，不再一律男声；章节成品用 ffmpeg `loudnorm` 统一到 `AUDIO_LOUDNESS_TARGET_LUFS`（默认 -16 LUFS、峰值 -1.5 dBTP），逐章同参数、章间一致，失败自动回退原音频。开关 `AUDIO_LOUDNESS_NORMALIZE_ENABLED`（默认开）。发音纠错沿用 `ProjectPronunciationRule`（项目设置可手工维护，构建时按角色应用）。
- **章级质检（M-QA）**：构建终态对**每一章**质检并给出可疑原因：时长/字数比异常（静音占位/卡带）、引号句漏识别、默认/未知说话人占比 >50%、低置信度占比 >50%。可疑章在 `quality_report.suspicious` 中带 `reasons`，前端逐章标注具体原因并可只重跑可疑章（默认音色是合法兜底，15% 阈值会大量误报）。
- **提前落盘章节**：切章+清洗后立即持久化章节与 `chapter_count`，超长书后续阶段失败也不会出现「0 章」，章节列表/进度立即可见、可断点续跑。

项目源文件可在详情页替换。替换后会清空旧章节、角色、对白和识别进度，状态回到「已导入」，必须重新识别才能启动新合成；已有 Build 与音频仍作为历史产物保留。识别或合成正在运行时，先取消任务再替换文件或删除项目；合成运行时也不能重新识别。

切章兼容小说、散文、诗集、自传等文本。带明确标题时优先保留原书结构；书首有页码索引的目录会跳过，前言保留。下载站把同一章写成连续的「第 N 节：篇名(1)/(2)」时，先合并为一个篇章；篇章超过约 3 万字符才继续沿自然边界拆分。没有可靠标题时，短于约 1.2 万字符的文本作为一个「正文」单元，更长的文本优先按完整段落组成多个「第 N 部分」；只有单段过长时才在句末或行尾切分，`CHAPTER_SPLIT_HARD_FALLBACK_MAX_CHARS`（默认 3 万字符）是单元硬上限。无法判断语义边界时，合成单元仍可能跨越自然篇章，导入前可检查识别出的单元并按需整理源文本。这些占位名称用于界面和文件标识；合成时不朗读「正文」，「第 N 部分」直接朗读，不额外加章节号。非虚构和诗歌可以没有角色或对白，纯旁白书籍仍可继续合成。源文件或切章结果变化后，旧章节编号对应的识别缓存自动失效。

默认 `ZIP_SHARD_CHAPTERS=0` 生成单个整书 ZIP；如果网络极不稳定、超大书单包上传反复超时，再考虑设成分卷（如 100）。对象存储上传 read_timeout=3600s、最多 5 次重试。

每个朗读单元单独生成一个 MP3 和对应的 LRC / SRT 字幕；字幕在**该章合成完成时即时生成**（本地写入并按章归档对象存储），不必等整本打包；最终 ZIP 仍会在打包阶段统一内嵌各章 .lrc/.srt。无标题短书只有一个单元时，单章 MP3 就是整本书；长书切成多个单元时，单章下载只包含所选部分。「下载全部 ZIP」在单卷时是一个整书 ZIP，多卷时按分卷清单分别下载；每个 ZIP 都包含对应章节的独立 MP3/LRC/SRT，不会合并成一个整书 MP3。下载文件名使用「书名_第xxx-yyy章.zip」（单卷为「书名.zip」），不暴露内部 build_id。`ZIP_SHARD_CHAPTERS` 控制新构建的分卷大小（默认 0=单整包；大书可设 100 分卷）；历史分卷仍能在旧构建详情中分别下载。

对白归属按章数与正文字符数双重限制，每次请求正文默认不超过 `DIALOGUE_BATCH_MAX_CHARS=12000`；超长单章会再分块，并把对白锚点坐标还原到原章。`DIALOGUE_BATCH_TIMEOUT_SECONDS=180` 限制单次模型调用时间。模型漏检的引号句由本地确定性引号分段补全回收（不再整批失败）；说话人判定增加**确定性纠偏**：引号内出现的人名**不等于**说话人（挑战/点名/上场类归裁判/主持/司仪，无则走默认音色）、**群众/集体**（众人、学员们、齐声高呼…）与**呼语**（“周元，你快走！”）及**低置信**一律走默认音色、**纯标点/省略号“……”等无内容引号不生成对白**（不朗读）；兜底补全只认“名字 + 说道/喊道”等提示语，避免“就近抓个名字硬配”念错人。仍无法定位的章节保留为未完成，**由看门狗自动补跑**（默认每 2 分钟自动重跑一次、最多 3 次，`PREPARE_AUTO_RETRY_FAILED_*` 可调；也可手动点「重跑」立即补）。项目只完成部分对白、角色切片或音色推荐时显示「部分完成」，再次点击识别会复用有效断点并补跑未完成部分。对**已识别完成**的项目，详情页提供「重新识别 / 全量重识别」按钮（`POST /projects/{id}/prepare` 带 `{force:true, scope:"dialogue"|"all"}`）：`dialogue` 只清对白归属+情绪 checkpoint 重跑（保留角色识别与润色，用于应用最新说话人判定修复），`all` 连角色识别/去重/音色推荐一起重做。大幅改变切章规则后重新识别《元尊》时，会重新处理新章节，产生相应 LLM 调用费用。

角色音色推荐按当前激活的 TTS 厂商分批处理。模型漏掉角色、返回无效音色或某一批失败时，系统会按角色性别从同厂商官方音色中补齐，优先选择未占用且与旁白不同的音色；未知性别优先男声。LLM 配额耗尽仍会中断识别并保留断点。旧项目已经显示“缺少音色推荐”时，部署新代码后在项目概览点击“重新识别（自动补跑失败部分）”即可重新生成角色音色。

MiniMax 官方 [速率限制](https://platform.minimax.cn/docs/guides/rate-limits)规定 T2A v2 免费账号 **10 RPM**、充值账号 **20 RPM**，主账号和子账号共享额度。`MINIMAX_TTS_RPM_LIMIT` 默认设为 10 并匀速发送；确认账号已充值后，可在设置页「限流配置」调至 20。若同一账号还有其他程序调用 T2A v2，应为本项目配置更低的请求预算。此前已在环境变量或设置页显式配置为 20 的实例不会自动改成 10，需要自行调整。

遇到 MiniMax HTTP 429 或返回体中的 RPM 限流错误时，单段先按本地策略冷却约 65 秒并短重试；若仍受限，构建停在当前章节，默认每 5 分钟探测一次，复用本章已成功合成的段，额度恢复后继续。MiniMax 即使返回 HTTP 200，也可能在 `base_resp` 中返回“Token Plan 用量上限”；该错误直接进入构建的限额等待流程，不再把后续章节逐章写成 1 秒静音占位。HTTP 429 响应体明确表示 Token Plan 用量上限时也采用同一流程。服务端提供 `Retry-After` 时优先按该时长等待；等待状态会显示在构建进度中，可随时取消。限流期间自动降低的请求速率会在成功合成后逐步恢复。连续等待默认最多 6 小时，超时后停止构建并保留已完成章节，待额度恢复可点“重试失败章节”。可通过环境变量 `MINIMAX_TTS_QUOTA_RETRY_SECONDS`（默认 `300`）和 `MINIMAX_TTS_QUOTA_WAIT_MAX_SECONDS`（默认 `21600`）调整；官方文档没有承诺固定 5 小时重置时间。音色试听会直接显示 Token Plan 用量上限错误，不会触发长时间后台等待。

旧构建中已经生成的静音占位不会自动变成语音。额度恢复后，在原构建点击“重试失败章节或打包”：新构建只重新合成失败章，并复用已成功的章节音频；源构建的失败占位不会被当作成功音频复制。若账号套餐持续提示升级或购买积分，等待期间仍无法完成合成，需要在 MiniMax 侧恢复可用额度。

识别阶段的 MiniMax LLM 区分三类错误：普通瞬时 `429` 用指数退避重试；**MiniMax 错误码 `2062`（文案含 `Token Plan 速率限制`）是「速率/并发超限」，不是额度耗尽**——provider 会**动态降并发（减半、最低 1，成功后逐步恢复）+ 更长退避重试**，不打开 5 小时熔断、也不中止整个 prepare，避免「套餐只用了一点点却报配额耗尽」；真正的计费额度耗尽 `402` 才会打开熔断并保存 checkpoint、按周期（约 5 小时）恢复后断点续跑。润色阶段的 `failed` 统计表示可补跑的网络/限流/结构化失败，`rejected` 表示模型返回了修改但本地锚点无法安全应用；两者都保留原文。`content_rejected` 才表示供应商内容审核拒绝，默认不会重复补跑。

章节 MP3 拼接时仅保留音频帧，插入的静音帧与 MiniMax 的 32 kHz 单声道保持一致。旧版 MiniMax 构建若出现浏览器 `Unsupported midstream configuration change`，部署后在原构建点击“重试失败章节”：系统会检查并重建含旧双声道静音帧的成功章，同时补跑失败章。旧构建已归档到对象存储时，需要保持原桶和前缀配置可访问；重试会回源旧音频。合成与重试可能产生 TTS 费用。**构建支持暂停/继续**：运行中点暂停会在当前章完成后的章边界停下（保留断点，不丢当前章），点继续用同一 Build 从断点续跑（已完成章自动跳过）；也可对运行中构建先取消再删除。

合成完成后按完整 MP3 帧计算章节时长并生成质检报告；章内拼接的 ID3 标签会跳过。旧构建首次打开详情时会尝试从段级时间轴或本地 MP3 回填时长。章节试听从源 MP3 逐帧截取约 15 秒并缓存为 `_preview_v2.mp3`；章节音频更新时会重新生成预告片。删除 Build 或项目会清理对应的预告片和时间轴文件。

章节 MP3 会清除各 TTS 段自带的 `Xing` / `Info` 时长索引标记，否则播放器可能把整章的拖动位置映射到首段，出现进度条前进而声音从头播放。已生成的旧章节在首次播放或单章下载时按需修复，不重新调用 TTS；本地文件原子改写，对象存储中旧文件先探测、回源修复后重新上传。保留原 MP3 帧数与时间轴；如果已下载过旧版“全部 ZIP”，其中的旧 MP3 不会被这个按需修复流程改写。

启动新构建时，默认保留此前的构建记录与产物；构建弹窗可勾选“删除此前构建及全部产物”，系统会先删除旧构建，再启动新构建。删除单次构建或整本书时，确认框会列出删除范围：构建记录、章节 MP3、LRC、ZIP 及本地预告片、时间轴；删除整本书还会清理源文件和识别结果。启用对象存储时，删除会按项目或构建目录清理桶内产物（包括上传后未落库的文件）；若远端清理失败，请求会报错并保留数据库记录和本地文件以便重试。段级 TTS 缓存不属于构建产物；本地模式按缓存策略清理，对象存储省盘模式在启动时删除旧磁盘缓存。更改过对象存储桶或前缀的历史产物仍需到旧桶或旧前缀手动清理。

音色库已从「AI有声书」的二级菜单上移为**系统级一级菜单**（`#/voices`）：它是跨内容类型共享的资源（有声书、日报、后续短剧/漫剧都共用同一套音色），旧地址 `#/audiobooks/voices` 会自动重定向。音色库、项目音色配置与新构建弹窗直接显示音色名称，不再在名称前重复放大首字。新构建弹窗中的默认男声、默认女声和旁白音色均可试听；试听使用当前设置的语速，播放与其他试听共享同一个播放器。

---

## 前端 UI 步骤

侧栏「创作中心」一级菜单固定为以下顺序：**AI小说创作 → AI有声书 → AI漫剧 → AI短剧 → 科技前沿日报**（`AI漫剧` 由原「AI漫画」更名而来；除「AI有声书」「科技前沿日报」已上线外，其余为「即将上线」状态）。

| Step | 关键组件 |
|---|---|
| **项目列表** | ProjectCard（封面 / 章节数 / 上次构建状态 / 删除按钮） |
| **Step 1 输入** | 三选一：①从书库导入（读对象存储 `library/` 下的书目索引，按分类/关键字搜索选中，服务端把原文下载到本地后建项目，名称自动填入书名）；②上传 TXT / Markdown / EPUB；③粘贴文本。上传与粘贴均按 50MB 限额（上传流式、粘贴按 UTF-8 字节数），无效文件在保存前返回 400，可在原项目中重试导入；书库首次导入要先下载原书，冷启动可能较慢，弹窗会显示已用秒数；详情页可替换源文件并重新识别 |
| **Step 2 角色+音色** | diff 对比面板 + polish_warning 黄色警告条 + 角色卡片（性格/标签 + LLM 推荐理由 + 试听） + 内置音色搜索 |
| **Step 3 生成+试听** | 「章节」页只做文本阅读与逐行对白归属校对（只高亮对白片段、正文不整行着色，不提供音频播放）；「构建」页为播放列表（每章播放、MP3、LRC；构建卡片可「字幕 ZIP」下载整本 SRT ZIP）；点击播放才签发当前章 URL；「构建信息」与「章节列表」之间是内联播放器（左：章节标题 + 来源圆点；中：后退 10 秒 / 播放 / 快进 10 秒 + 细轨进度与两端时间；右：音量、下载、关闭；窄屏折叠为单行「标题 + 时间 / 播放 / 关闭」，进度贴在卡片顶边）；离开「构建」页签时音频随组件卸载停止；概览只展示项目资料，不显示章节列表 |
| **音色库（系统级）** | 侧栏「系统 → 音色库」：全部音色可按厂商/性别/场景搜索与逐个试听（真实 TTS）；被有声书项目、日报播报音色共用 |
| **设置** | ProviderModelsEditor（多厂商卡片化：厂商开关 ToggleSwitch / API Key 输入（脱敏显示 + 「重写」）/ 模型列表） + LLM / TTS 激活厂商 + 模型指针 |
| **科技前沿日报** | 一级菜单 `#/daily`：期数列表（日期 / 标题 / 状态 / 时长 / 条目数）+ 运行状态条；详情页三个 Tab（节目简介 / 口播脚本 / 选题明细）+ 音频试听 + 自动发布（生成成功即发布，无人工确认）+ feed 地址复制 |

顶栏右上角常驻 **北京时间**（秒级走动）+ **当前日期（周几）** + **谷时/峰时（带距下次切换的实时倒计时，`|` 分隔日期）**：谷时绿色、峰时红色，悬停显示时段规则（峰时 = 工作日 09:00–12:00、14:00–18:00 北京时间，其余为谷时；依据 opencode-go 峰时用量 ×2，DeepSeek 官方错峰折扣以官网为准）。

**识别 / 构建任务队列**：两条独立串行车道（识别 1 并发、构建 1 并发，可同时各跑 1 个）。车道忙时，后到的「开始识别/开始构建」自动入队（状态 `queued`，项目/构建显示「排队中」），前面的任务完成后自动开始；顶栏显示排队数量并可查看队列，识别排队可在项目详情取消。队列持久化在 `task_queue` 表，服务重启后 `running → queued` 自动续跑（识别走 checkpoint、构建跳过已完成章）。接口：`GET /api/queue`、`DELETE /api/queue/{id}`。

章节页不再为每条渲染独立 `<audio>`，也不在展开时批量签发媒体 URL；音频只在「构建」页点击播放/下载某一章时才请求该章资源，避免对象存储产生额外的预取/缓存流量。

界面当前固定使用深色主题。

---

## DSH 创作编排（Agent 插件，P0）

仓库自带一个 DSH（DeepSeek Harness）插件 `agent/`：让 DSH 的 Agent 做「选题 → 文案/封面 →
人工确认 → 构建 → 质检 → 发布」的**编排与决策**，执行和数据仍由本后端负责。

```
DSH 会话 ── audiobook_* 工具 ──▶ agent/（薄插件）──HTTP X-DSH-Token──▶ /api/agent/*
                                                                        │
                                      DB / COS / 构建 / 发布（后端是唯一写者）
```

设计约束（这也是为什么**不**把流水线搬进 DSH）：

- **密钥不出后端**：COS AK/SK、LLM Key 只存在设置页 / `app_settings`，插件上下文里没有；
- **长任务不占 Agent 回合**：TTS 构建可能几十分钟，插件只拿 `job_id`，轮询
  `audiobook_project_status`；
- **幂等**：`audiobook_job_create` 带 `idempotency_key`，重试返回同一个 job，不会双写；
- **可复现 + 成本熔断**：每次模型调用用 `audiobook_job_report` 落账（模型 / prompt 版本 /
  tokens / 成本），累计超过 `AGENT_TASK_BUDGET_CNY` 后任务自动置 `blocked`。

### 后端接口（`/api/agent/*`，独立鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/agent/health` | 桥接自检（token / 存储 / 书库状态） |
| GET | `/api/agent/library/search` | 书库检索（分类 + 标题/作者关键字） |
| GET | `/api/agent/library/books/{uid}` | 单本元信息 + 开头试读（Range 只读几 KB） |
| GET | `/api/agent/projects/{id}/status` | 项目状态 + 最近 3 次构建 |
| GET | `/api/agent/builds/{build_id}` | 按 build_id 查构建状态 |
| GET | `/api/agent/projects/{id}/logs` | app.log 尾部中与该项目相关的行 |
| GET | `/api/agent/pricing/quote` | 字符数 → TTS 成本预估 |
| POST | `/api/agent/jobs` | 创建创作任务（幂等） |
| GET | `/api/agent/jobs`、`/api/agent/jobs/{job_id}` | 任务列表 / 详情（含调用流水） |
| POST | `/api/agent/runs` | 上报一次模型调用的成本（超预算熔断） |

鉴权：请求头 `X-DSH-Token` 必须等于 `DSH_SERVICE_TOKEN`；未配置时整个命名空间返回 503
（fail closed）。这些接口**不挂**全局 JWT 依赖，也不接受用户 token。

### 插件安装（本机）

```bash
# 1) 后端写服务 token（写入 $NOVEL_TTS_HOME/.env 后重启后端）
echo "DSH_SERVICE_TOKEN=$(openssl rand -hex 32)" >> "${NOVEL_TTS_HOME:-$HOME/.novel-tts}/.env"

# 2) 同一个值交给 DSH 进程（启动 DSH 前 export）
export AUDIO_BOOK_DSH_TOKEN=<同一个值>

# 3) 安装插件并重启 DSH web
dsh plugin --profile web add /opt/audio-book/audio-book/agent
```

插件暴露 8 个 `audiobook_*` 工具，并自带技能 `audiobook-pitch`（20 字卖点、喜马拉雅式标签、
方图封面 prompt、成本口径）；技能通过仓库根 `.dsh/skills/` 的符号链接被发现（DSH 默认技能根）。

### 数据模型

- `creation_jobs`：创作任务状态机（`draft → in_review → approved → building → ready →
  published`，另有 `failed / cancelled / blocked`），字段含 `payload_json`（阶段产物）、
  `budget_cny` / `spent_cny`；
- `agent_runs`：模型调用审计（角色、模型、prompt 版本、输入哈希、tokens、成本、输出）。

### 当前范围与后续

P0 已完成：桥接 API、两张表、插件与 8 个工具、技能、后端测试与插件端到端冒烟。
P1 待做：建项目 / 导入书库 / 启动构建 / 保存文案 / 质检 / 发布等写工具；代码化 workflow
（选题 → 文案 + 封面并行 → 人工闸门 → 构建 → 质检 → 发布）；DSH Agent 预设。

---

## AI 小说创作（novel，P0）

一级菜单「AI小说创作」（`#/novel`）：从一句主题出发，分阶段（立意 → 设定圣经 → 角色 → 分层大纲 →
逐章写作 → 质检 → 定稿）产出中文小说，定稿后可**一键转有声书**（复用现有 `Project → prepare → Build → TTS`），
或导出 md/txt。设计见 `/opt/audio-book/docs/ai-novel-creation/`。

**启用开关**：`NOVEL_ENABLED`（settings，默认 `true`）。关闭时 `/api/novel/*` 返回 404、队列不启动（回滚开关）。

**P0 数据表**（`backend/app/db/models.py`）：`novel_outline`、`novel_chapter_draft`、`novel_generation_task`、
`novel_queue_items`、`novel_llm_usage`；`CreationJob` 增加 `owner_user_id`、`progress_json`（旧库启动自动补列）。

**接口**（`backend/app/api/novel_routes.py`，浏览器 JWT）：
- `POST /api/novel/jobs` 新建；`GET /api/novel/jobs`；`GET /api/novel/jobs/{id}`
- `GET /api/novel/jobs/{id}/chapters`、`GET /api/novel/jobs/{id}/chapters/{idx}`
- `POST /api/novel/jobs/{id}/stage/{stage}`（stage: concept/names/bible/characters/outline/freeze/write/qa/finalize，异步入队）
- `POST /api/novel/jobs/{id}/to-audiobook`、`GET /api/novel/jobs/{id}/export?format=md|txt`
- `POST /api/novel/jobs/{id}/cancel|pause|resume`、`DELETE /api/novel/jobs/{id}`

**P0**：正文纯文本生成（新增 `get_llm().chat_text()`），元数据单独结构化；硬规则质检 + 质量分；最近 K 章摘要记忆。
**P1（已实现）**：故事圣经/角色状态/章节摘要/事实台账(双轨+伏笔)/质检报告落库；RAG-lite 事实锚点；检查型质检 + 定向返修循环 + 去 AI 味；按角色模型路由（`NOVEL_DEFAULT_ROLE_MODELS`）；分卷大纲 + 章纲冻结；HITL 编辑（乐观锁 409）；epub/docx 导出 + AI 标识；一键成书(run-all)；封面/元信息接入；DSH `/api/agent/novel/*` 接口；统计接口 `/api/novel/stats`；删除清理数据文件。
**生产级硬化**：队列可重跑/重试不再 500；取消/暂停协作式中断且不覆盖状态；真实成本计费+预算熔断；质检失败→人工复核、finalize 校验每章 final 否则 in_review；断点续跑+台账去重+进度；版本原子性；输入上限/NOVEL_MAX_CHAPTERS 接线；per-user 限流；越权读收紧；导出/上架包走鉴权头下载；级联删除；完整创作台（编辑/重生成/版本回滚/质检/批量/统计/上架包）；工作台 UI 对齐平台设计体系，含步骤条+进度%+过程日志+结果摘要+Toast 反馈；题材内置二级分类下拉；创作流程按 ①→⑤ 顺序校验、定稿后前置步骤锁定；质检页为全章列表（中文维度）；目标章数上限可配置（默认 10000）、每章字数上限可配置（默认 100000，超过 3500 字自动分段生成）；创建时支持「AI 推荐目标章数」（按主题/题材/受众/每章字数分析，给出推荐值、区间、理由与结构建议）；主题为多行 TXT 输入并支持「AI 润色扩写」（保留原意，补全主角/目标/冲突/世界/钩子）。
**队列**：`services/novel_queue.py` 独立串行车道（不复用 prepare/build 的 `TaskQueueItem`），支持重启续跑。

- **小说起名阶段（W405）**：小说把 `names` 正式放进阶段序列，位置在 `concept` 之后、`bible` 之前。
  灵感一键创建时把 `name_slots_json` 快照复制到 `CreationJob.name_slots_json`（旧任务该列为
  NULL → 永远跳过、不追溯、不阻塞）；`names` 阶段按槽位规格用 `services/naming` 确定性生成推荐名，
  默认自动采用并写 `name_ledger`（`owner_type='novel'`、`owner_id=job_id`），重复执行幂等、
  不覆盖已锁定/已手选名；候选不足按 `full → relax_tone → relax_era → pool` 确定性降级，
  仍不足只记 `failed_slots` 不阻塞后续阶段（`count>1` 的槽位显式 422 `UNSUPPORTED_SLOT_COUNT`）。
  `unresolved_slots` 只算**可命名槽位**（`count<=1`）里还没有名字的；`count>1` 槽位只进
  `unsupported_slots`，不算「未命名」（否则前端会一直显示「未命名」却无动作可点）。
  后续 LLM prompt（bible/characters/卷纲/章纲/正文）注入「可用名清单」硬约束（只许用清单名、
  不得自造专名），concept 书名为 `{{WORK1}}` 时用台账渲染成正式书名；`gen_characters` 校验清单里的
  人名必须出现在角色表，缺失按 role 确定性回填。
  `NAMING_ENABLED` 只关新生成，不关残留拦截。显式跳过起名（`names_skipped=true`）回退旧行为
  （进入 LLM 前把 `{{...}}` 清掉，可正常导出），取消跳过会补齐缺失槽位推荐名。
  改名（非首次选名）bump `names_version`、改 `novel_characters.name`、在 payload 记
  `names_invalidations`/`stale_after_rename` 并返回受影响章节/大纲路径供确认，**不自动替换已生成正文**
  （小说侧没有 `content_invalidation` 表，未伪造该机制）。
  W409 起 `POST .../names/{slot}/select` 是**两段式**：body `confirm` 默认 `false`；改名的槽位
  （已有不同的当前名）未确认时**不写库**（不改台账/`names_version`/`novel_characters.name`），
  返回 200 + `applied=false, requires_confirm=true` 与 `affected_chapter_idxs`/`affected_outline_paths`；
  `confirm=true` 或非改名（首次起名/同名）才生效并返回 `applied=true`。非法名/锁定/重名/角色重名
  始终先抛（锁定 409 `slot_locked` 不返回 `requires_confirm`）。旧客户端不传 `confirm` 时改名不生效，
  需与前端 W409 同步上线。
  W413 起 `POST .../names/reroll` 支持**一键重抽**所有未锁定槽位（`source` auto/manual 都算）：
  body `confirm` 默认 `false` 只返回预览（`applied=false, requires_confirm=true` + `changes`）；
  `confirm=true` 才按同一确定性 seed（`reroll|<job_id>|<slot>|<batch>|<naming_version>|<stage_version>`，
  `batch` = 重抽时刻的 `job.names_version`，不含时间/随机）复算并落库——旧名 supersede 留痕、
  `novel_characters.name` 与 `payload.characters` 同步；有变化才 bump `names_version` 并清
  `names_skipped`；仅当受影响章节/大纲或改过角色非空时才置 `stale_after_rename=true`（否则保持原值）。
  锁定槽位不动
  （`locked_skipped_slots`）、`count>1` 槽位不支持（`unsupported_slots`）、单槽候选耗尽只进
  `failed_slots` 且该槽保持原样；重名/角色重名在写前统一 409（`name_conflict`/`NAME_ASSET_CONFLICT`），
  **一个槽位都不写**（不半写）。重抽不重写已生成正文，只回受影响集供上层重生成。
  响应字段：`batch` 为重抽时刻的 `names_version`（整数，预览与确认同值）；`no_change` 为布尔
  （无未锁定槽位、新名与现名相同、全部失败或仅 `count>1` 时为 `true`，此时 `applied=true, changes=[]`
  且不 bump）；`unsupported_slots` 为 `count>1` 槽位字符串数组；`failed_slots` 为
  `[{slot, code, error}]` 数组（单槽失败不阻塞其余）。
  服务端在导出（`GET /jobs/{id}/export`）、上架包、有声书合成入口扫描残留 `{{...}}`，
  409 `PLACEHOLDER_RESIDUE`（`detail.placeholders` 带字段路径与 token），`NAMING_ENABLED=false` 同样阻断。
  前端任务级接口（新文件 `api/novel_names_routes.py`，不动 `/api/naming/*`）：
  `GET /api/novel/jobs/{id}/names?candidates=0..10`、`GET .../names/candidates?slot=&batch=&count=`、
  `POST .../names/{slot}/select`、`POST .../names/reroll`、`POST .../names/{slot}/lock`、`POST .../names/skip`；
  无槽位任务的写接口 409 `NO_NAME_SLOTS`。契约见 `verify/novel-names/report.md`。

---

## 科技前沿日报（每日播客）

一级菜单「科技前沿日报」（`#/daily`）：每天把科技资讯（AI、芯片、机器人、航天、生物科技等）
采集成一期约 12 分钟的单人口播节目，产出**口播稿 + 音频 + 节目简介**，生成成功即**自动发布**并可对公网提供播客 RSS。

内容红线（与方案一致）：只做 AI / 科技前沿；只用自己的 RSS 与官方来源；不翻译、不
大段复述外媒；不做时政 / 军事 / 外交；开头带「本节目由 AI 生成」声明。

### 流水线（`backend/app/services/daily/`）

| 阶段 | 模块 | 做什么 | 失败策略 |
|---|---|---|---|
| 采集 | `collect.py` | 多源 RSS / Atom、24h 窗口、URL 去重 | 单源失败只记录，不阻塞整期 |
| 聚类 | `cluster.py` | 标题 token Jaccard（0.34）合并同一事件 | 宁拆勿并 |
| 打分 | `score.py` | 乘法打分 + 安全一票否决 + 主题闸门 | 0 分直接淘汰 |
| 脚本 | `script.py` | LLM 可插拔；关闭/失败时模板兜底 | 模板仍可出稿 |
| 跨期去重 | `score.py` + `store.previous_topics` | 近 7 天讲过的选题：URL 相同或标题相似度 ≥0.45 排除，0.30–0.45 降权 | 宁可少一条，不重复播 |
| 中文化 | `localize.py` | 英文标题/摘要批量翻成中文（一次 LLM 调用），供脚本/简介/选题明细 | 失败保留英文，不阻塞 |
| 合成 | `tts.py` | 分段合成 + MP3 拼接 + 可选 `ffmpeg -16 LUFS` | 无 ffmpeg 跳过标准化 |
| 落盘 | `store.py` | 每期一个目录：`meta.json` / `script.md` / `shownotes.md` / `audio.mp3` | 失败不落半成品 |
| RSS | `feed.py` | RSS 2.0 + iTunes，enclosure 为绝对地址 | `?key=` 鉴权 |

三个关键设计：

1. **乘法打分**：`Score = Π(dim^w) × safety × demote`，任一项趋零整体归零；
2. **闸门分层**：标题命中主题词 → 通过；标题未命中时要求摘要命中 ≥2 个；
3. **ASCII 词边界**：`ai` / `llm` / `gpu` 按独立词匹配，不会命中 `said` / `email`。

### 信源（默认 26 个，海外为主）

科技新闻以海外信息源为主，默认信源里 **5 个中文 + 21 个海外**：

- 中文：量子位、雷峰网、爱范儿、钛媒体、开源中国
- 海外：TechCrunch AI、The Verge AI、MIT Tech Review AI、Wired AI、IEEE Spectrum AI、
  ScienceDaily AI、Ars Technica AI、Google AI Blog、DeepMind Blog、NVIDIA Blog、
  TechXplore、SyncedReview、The Decoder、MarkTechPost、Engadget、ZDNet AI、
  SiliconANGLE、The Next Web、TechRadar、AI Business、Analytics India Magazine

闸门规则：

- AI 垂类源：标题命中主题词，或摘要命中 ≥3 个主题词；
- 泛科技源（开源中国/爱范儿/钛媒体/TechXplore/NVIDIA/Engadget/TechRadar）：**只认标题命中**，
  避免摘要里的侧栏/标签把「网课系统更新」之类混进来；
- `开源` 这种过泛的词已从闸门词表移除（避免所有开源软件发版都命中）；
- 同一来源每期最多 2 条；多家外媒报道同一事件（共享 ≥2 个实体词，如 nvidia/jensen/huang）
  只保留一条。

### 跨期重复怎么办

同一件事常连续多天出现，处理分两层：

1. **当期内**：事件聚类合并（标题 token Jaccard ≥0.34 或重叠系数 ≥0.45；
   同一来源另加"标题最长公共子串 ≥5 字"规则，专门处理同一公司的两种措辞）+ 实体去重；
2. **跨期**：生成前读取近 `DAILY_DEDUPE_DAYS`（默认 7）天的 `meta.json` 选题，
   - 相同 URL 或标题相似度 ≥0.45 → **直接排除**（`run_summary.stats.duplicates_removed` 计数）；
   - 相似度 0.30–0.45 → 降权 ×0.15（最多进速览，不抢主/次话题）；
   - 每条被排除的选题都会在 `meta.topics[].reasons` 里写明「近期已讲过（日期）：标题」。

### 英文选题中文化

海外源占多数，英文标题直接进脚本容易直译生硬、选题明细也全是英文。流水线在打分选完
选题后加了一步 `localize.py`：把本期入选的英文标题/摘要**一次批量翻译成中文**（约 8 条），
然后：

- 口播脚本、节目简介、选题明细都用中文版本；
- `meta.topics[]` 同时保留 `title_original` / `summary_original`，选题明细里以
  「原文：…」小字展示，方便追溯；
- 翻译失败不影响出片：自动回退英文原文，`run_summary` 里记 warning。

成本：每期多一次很小的 LLM 调用（只翻标题+摘要，约 1–2k tokens）。

### MiniMax 额度用尽时自动等待（参考有声书构建）

MiniMax TTS 的 Token Plan 额度按 **5 小时滚动窗口**重置。日报不再"失败即熔断"：

- 合成时若命中额度上限，本次生成进入「等待 TTS 额度」状态，日志写清重试次数，
  **不记为失败、不触发熔断**；
- 每 `MINIMAX_TTS_QUOTA_RETRY_SECONDS`（默认 300 秒）重试一次，
  持续最多 `MINIMAX_TTS_QUOTA_WAIT_MAX_SECONDS`（默认 6 小时）；
- 单次合成尝试最多 `DAILY_TTS_ATTEMPT_TIMEOUT_SECONDS`（默认 420 秒），
  被有声书构建/限流拖住时超时后回到等待重试；
- 日报 TTS 不再抢有声书构建的全局并发槽（构建可能长时间占满），避免无限排队。

额度恢复后自动继续，产出与平时一致（音频 + LRC/SRT）。

### 停顿与自然度（为什么现在听起来不那么"机器"）

早期版本按 240 字切碎合成，再固定插 350ms 静音，结果是：每段语气重置、拼接点可闻、
停顿节奏像节拍器。现在改成：

- **按段落/句子打包成 ~500 字的大块**再合成（块越大，语气越连贯）；
- 块间停顿**分类型**：句间 350ms、段落间 900ms，并加 ±90ms 的确定性抖动，避免机械节拍；
- 脚本 prompt 要求短句（≤35 字）、自然过渡词（如「先说…」「这里有个细节」）、
  每 2–4 句成段；
- 语速与情绪可通过 `DAILY_TTS_*` 调整（见 `.env` 表格）。

> 取舍：块越大越连贯，但字幕只能在块内按字数比例切分，块过大字幕时间会漂移；
> 500 字是自然度与字幕精度的折中（可调）。

### 口吻：聊天感怎么来的

除了停顿，脚本本身也改了语气，目标是「像跟老朋友聊科技」，而不是念新闻稿：

- 多用「你 / 我 / 我们」，全篇 3–4 处口语过渡（其实 / 说白了 / 你看 / 我举个例子），
  1–2 处设问，但不堆砌、不用网络热词；
- **禁止**「与此同时 / 此外 / 综上所述 / 值得注意的是 / 首先其次最后」等书面连接词，
  LLM 偶尔不听话时由后处理再替换一遍（`_polish_spoken`）；
- 单句 ≤35 字、每 2–4 句一段；全篇 3700–4300 字（约 12–14 分钟）；
- LLM temperature 0.65，人设是"做了十年科技播客的主播"。
- 输出预算 **16000 tokens**（`DAILY_SCRIPT_MAX_TOKENS`）：本机 `group/book` 的 reasoning
  会把 8000 吃满（12-23/24/25/27/29 主稿连续被截断退回模板）。主稿/扩写**截断时自动升档
  24000**（`DAILY_SCRIPT_MAX_TOKENS_CEILING`）重试一次，不追加纠正段；两次仍截断才回退
  模板并照旧出片（W446）。

### 音频命名规范

- 公开 URL：`/api/daily/issues/YYYY-MM-DD/audio.mp3`（播客客户端按 URL 末段取名）；
- 上架包内音频：`科技前沿日报 YYYY-MM-DD｜<主题>.mp3`（喜马拉雅会把文件名当作节目标题，日期在前便于排序）；
- 网页下载名（`Content-Disposition`）：`科技前沿日报_YYYY-MM-DD.mp3`，ASCII 回退
  `Tech-Daily-YYYY-MM-DD.mp3`；
- 详情页播放器下方有「下载音频（科技前沿日报_日期.mp3）」入口；
- RSS enclosure 同样用 `.mp3` + `?key=` 鉴权。

### 接口（`/api/daily/*`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/daily/config` | 节目信息、信源列表、LLM/TTS 配置状态、feed 是否开放 |
| GET | `/api/daily/issues?limit=` | 期数列表（状态：draft / approved / rejected） |
| GET | `/api/daily/issues/{date}` | 单期详情（简介 / 脚本 / 选题明细） |
| GET | `/api/daily/issues/{date}/audio` | 音频（支持 Range；JWT 鉴权） |
| GET | `/api/daily/issues/{date}/export` | 上架包 ZIP（生成完成/已发布；音频+文案+元数据+说明） |
| GET | `/api/daily/issues/{date}/subtitles.srt` | 字幕 SRT（JWT 或 approved 的 feed key；老期数兜底） |
| GET | `/api/daily/issues/{date}/subtitles.lrc` | 字幕 LRC（喜马拉雅上传格式；时间轴 `[HH:MM:SS.mmm]`） |
| POST | `/api/daily/issues/{date}/review` | 人工终审（可选，`DAILY_AUTO_PUBLISH=false` 时用）：`approve` / `reject` + 备注 |
| POST | `/api/daily/run` | 触发生成（后台任务；运行中返回 409） |
| GET | `/api/daily/run/status` | 阶段 / 进度 / 错误 / 日志尾 |
| GET | `/api/daily/feed.xml?key=` | 播客 RSS（公开，`?key=` 鉴权） |

### 使用

1. 设置页确认 TTS 厂商可用（日报复用平台 TTS；建议显式配置 `DAILY_TTS_VOICE_ID`）；
2. 进入「科技前沿日报」→ 右上角「立即生成」→ 轮询进度（采集合成一般 1–3 分钟，
   取决于 TTS 速度）；
3. 生成完成后在详情页试听（音频在生成阶段一次性合成，播放走 Range 流式，
   不会边听边合成）、检查简介里的信源链接；播放器下方可直接下载
   `科技前沿日报_日期.mp3`；需要整期重做时点右上角「重生成本期」；
4. **自动发布**：生成成功即置为 `approved`（`DAILY_AUTO_PUBLISH=true` 默认）；不需要人工确认；
5. 需要对外提供播客：配置 `DAILY_FEED_KEY` + `DAILY_PUBLIC_BASE_URL`，把
   `<你的域名>/api/daily/feed.xml?key=<key>` 提交到喜马拉雅「我有音频 RSS」等通道。
   **RSS 只包含已发布（approved）的期数**；enclosure 音频同样用 `?key=` 鉴权，
   未审核期数通过订阅源访问会返回 403。

### 生成设置（页面内切换）

列表页右上角「生成设置」：

- **默认播报音色（多期稳定）**：只在这里设置一次。多期节目必须用同一音色，
  所以详情页不再提供逐期音色模块；选好后一般不需要再改。
  默认音色为「**电台男主播**」（`minimax:Chinese (Mandarin)_Radio_Host`，对话感强、不播音腔）；
  选为空 = 恢复自动（自动策略优先「电台/温润/阅历/温暖」，再回退新闻播报音色）。
  列表支持搜索/点选，并保留一个「试听所选」（新闻口播样本，约 35 字，真实 TTS）；
  **逐条试听全部音色请去系统「音色库」（`#/voices`）**。偏好保存在
  `$DAILY_OUTPUT_DIR/prefs.json`，不需要重启。
- **信源**：内置源可勾选启停，也可以添加自定义 RSS（http(s)）；至少保留 1 个启用源。
  保存的偏好只覆盖「同 URL 的启停 + 自定义源」，内置源列表跟随版本更新自动合并
  （升级新增源不会被旧偏好锁死）。
  默认信源以**中文科技媒体**为主（量子位 / 雷峰网 / 爱范儿 / 钛媒体 / 开源中国），
  英文源（TechCrunch / The Verge / MIT Tech Review）权重更低，只做补充；
  专题内同一来源最多 2 条，避免变成单家媒体通稿联播。

### 熔断与恢复

- 连续 **2 期**生成失败（含进程重启导致的未完成），自动置 `circuit_open=true`，
  此时「立即生成」返回 409，页面出现红色熔断条；
- 排查后点页面「重置熔断」（或 `POST /api/daily/reset-circuit`）恢复；
- 成功一期即自动清零计数；
- 配置 `DAILY_ALERT_WEBHOOK` 后，每次失败/熔断会推送一条告警（失败推送尽力而为，
  不影响流水线状态；无人值守时建议配置）。

### 自动发布（无人工确认）

生成成功即**自动发布**，不再有「通过/退回」这一步：

- 状态直接置为 `approved`，音频、LRC/SRT、上架包 ZIP 立即可下载；
- 播客 RSS 自动包含该期（`approved` 才会进 feed）；
- 运行日志会出现 `[publish] 已自动发布（无需人工确认）`；
- 可用 `DAILY_AUTO_PUBLISH=false` 退回人工审核模式（接口与旧流程保留）。

> 后续「生成后直接推送到喜马拉雅等平台」：目前尚未接（个人开发者无上传 API），
> 但本步骤已经是发布流的唯一入口，接入平台时在自动发布后追加一个 publish adapter 即可。

### 对象存储：本地不留任何产出

日报产物**全部归档到对象存储（COS）**，本地只做生成期间的临时暂存：

- 归档内容：`audio.mp3`、`subtitles.lrc`、`subtitles.srt`、`script.md`、
  `shownotes.md`、`meta.json`，以及生成时一次性打好的 `package.zip`；
- key：`{S3_PREFIX}/daily/{date}/{filename}`；
- 本地 `DAILY_OUTPUT_DIR` 只用于合成期间暂存音频/字幕/文稿；归档校验通过后
  **立刻删除整期目录**，`prefs.json` / `run_status.json` 这类状态文件仍保留；
- 页面与 API 的音频/字幕/上架包下载：`302` 到 COS **签名直链**（私有桶，1 小时有效），
  下载流量不经过服务器；
- 列表/详情/跨期去重需要的 meta、文稿从 COS 按需回源（60 秒内存缓存）；
- 归档失败时**保留本地副本**并在运行日志里报错，不会出现"本地删了、远端没有"。

前置条件：`STORAGE_BACKEND=s3` + `S3_ENDPOINT/S3_REGION/S3_BUCKET/S3_ACCESS_KEY/S3_SECRET_KEY`
（与有声书共用同一套配置）。切换前已有的本地期数可一次性迁移：
调用 `remote.archive_issue()` 即可（本项目已迁移 11-25 ~ 12-01 共 6 期）。

### 上架到喜马拉雅（个人开发者版）

喜马拉雅「音频批量上传」API **只对企业开发者开放**（官方文档：个人开发者仅 H5 接入），
所以个人主体没有自动上传通道。当前提供**半自动上架**：

1. 在详情页（生成完成后立即可用）点「**导出上架包**」，得到 ZIP：
   - `科技前沿日报 YYYY-MM-DD｜<本期主题>.mp3`（**文件名就是节目标题**：喜马拉雅导入音频后会拿文件名当标题；带日期便于按时间排序，超 40 字自动降级为 `日期｜主题`）
   - 同名 `.lrc` 字幕（**喜马拉雅上传用这个**，时间轴 `[00:00:00.000]`）
   - 同名 `.srt` 字幕（其他平台用，时间轴相同）
   - `标题.txt` / `简介.txt` / `标签.txt`（直接复制粘贴）
   - `节目简介.md`（含信源链接）/ `口播稿.txt` / `元数据.json`
   - `上传说明.txt`（创作中心上传步骤与注意事项）
2. 打开喜马拉雅创作中心 → 选择专辑 → 上传声音 → 标题会自动取文件名 →
   粘贴简介/标签 → 选择分类（科技/资讯附近）→「是否 AI 合成」**如实选择** →
   上传字幕 → 提交审核。单期约 1–2 分钟。
3. 首次还需要：封面 3000×3000（JPG/PNG，无二维码）、专辑分类与简介。

若后续能用企业主体入驻开放平台（`open.ximalaya.com`），把 App Key/Secret 配到服务器
`.env`，即可把「审核通过 → 自动上传」接进流水线（当前未实现，等资质）。

### 定时运行

1. 安装 systemd 单元（仓库自带模板）：

   ```bash
   cp deploy/audio-book-daily.service deploy/audio-book-daily.timer /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now audio-book-daily.timer   # 每天 03:00 Asia/Shanghai
   ```

2. 定时脚本 `deploy/daily-generate.sh` 用 `.env` 里的 `DSH_SERVICE_TOKEN`
   调 `POST /api/daily/run`（`X-DSH-Token` 鉴权），无需管理员密码；生成失败
   脚本退出码非 0，交给 systemd 记录。

> 自动任务**只生成、不发布**：发布前必须人工终审（方案 §四/§五）。若不希望无人值守
> 产生费用，跳过上面第 1 步即可，只用页面手动触发。

### 已知边界

- 服务器在国内，个别信源可能超时 / 403 / 429：`meta.stats.source_errors` 会列出来，
  可在 `DAILY_SOURCES_JSON` 里换源；
- 单期 TTS 成本约 2–5 元（按当前厂商价），音频 5–15 MB；
- 审核状态与产物在同一个目录里（`meta.json`），**不要手动删目录里的 meta**；
- 日报音频走对象存储/COS 属于 P3 范围，当前落本地盘，RSS enclosure 指向本服务；
  桶未配置公开域名时不能直接用 COS 直链（私有桶签名 1 小时会过期）。
- 海外源占比高时，主话题可能是英文报道；脚本由 LLM 译写为中文，
  人工终审时重点核对专有名词与数字（防止转述失真）。
- 跨期去重依赖历史 `meta.json`；如果手动删掉某期目录，那期的选题不再参与去重。
- 字幕：新生成期数用 TTS 分段真实时长，时间轴与音频一致；同时产出 LRC（喜马拉雅上传用）
  和 SRT（其他平台用），老期数按字数比例兜底，重生成本期可获精确时间轴。
- `:fire:` 之类的标题短代码、`【重磅】` 前缀会在采集阶段清洗掉。

---

## 产物存储（对象存储 / 本地）

开启 `STORAGE_BACKEND=s3`（腾讯 COS）后，用户需要长期保存或下载的产物会归档到对象存储；
可重建的中间缓存留在本地。**本地文件缺失时，读取接口会自动从 COS 回源到原路径**，
且回源发生在登录态与归属校验之后（不签发长期签名直链）。

| 产物 | 存放位置 | 归档 key / 本地路径 | 说明 |
|---|---|---|---|
| 有声书分章 MP3 / LRC / SRT | COS + 本地（可按开关清理） | `{prefix}/{project_id}/{build_id}/{file}` | 构建时归档，`STORAGE_CLEANUP_LOCAL=true` 时归档成功后删本地 |
| 有声书整书 ZIP（含分片） | COS + 本地（同上） | 同上 | 下载/打包时本地缺失自动回源 |
| 项目封面 | 仅 COS | `{prefix}/{project_id}/cover/…` | 通过登录态接口读取，服务端回源临时文件 |
| 每日日报（音频/字幕/文稿/meta/上架包） | 仅 COS | `{prefix}/daily/…` | 归档校验通过后删除本地，下载走回源 |
| 漫剧分镜图 / 配音 / 视频 / 定妆图 / 成片 | COS + 本地 | `drama/{drama_id}/{image\|audio\|video\|asset\|compose}/file` | 后台异步归档；DB 记 `*_key`；`POST /api/drama/projects/{id}/cleanup-local` 只删已归档本地文件 |
| 小说章节正文（多版本） | COS + 本地 | `novel/{job_id}/chapters/{file}` | 写入后后台归档，DB 记 `body_key`；导出/阅读前自动回源 |
| 小说成稿 `final.md` | COS + 本地 | `novel/{job_id}/final.md` | 定稿时归档，DB 记 `final_md_key` |
| 有声书项目源文件（TXT/EPUB） | COS + 本地 | `projects/{project_id}/source/{file}` | 导入后后台归档；重新识别前缺失自动回源 |
| TTS 段级缓存 `audio/_seg_cache/` | 仅本地 | — | 可重建；按 `TTS_SEGMENT_CACHE_TTL_DAYS`（默认 30 天）与 `TTS_SEGMENT_CACHE_MAX_SIZE_GB` 自动 GC |
| 逐章 timings sidecar（`build_*_ch*.json`） | 仅本地 | `audio/` | KB 级、重试与 LRC 需要；不归档、构建清理时刻意保留 |
| 润色 checkpoint `polish_<pid>.json` | 仅本地 | `data/` | LLM 中间结果，重跑 prepare 可补录复用；项目删除时清理，可人工定期清理 |
| 语音试听 `preview_*.mp3` | 仅本地 | `audio/` | 可重建；每次新试听时清理 24 小时前的旧文件 |
| 书库索引 `cache/library_index.json` | 仅本地 | `data/cache/` | 派生缓存，可重建 |
| 数据库备份 `backups/`、日志 `logs/` | 仅本地 | `data/` | 运维数据，不属于业务产物 |

**本地删了怎么恢复**：普通读取/下载/导出/重新识别路径在发现本地缺失时，会用 DB 记录的 key
从 COS 回源到原路径；不需要手工下载。若 COS 中也没有（归档失败时本地会保留，不会只剩远端），
接口返回 404/空内容，需重新生成该产物。归档失败只记 warning、不影响主流程，本地文件始终保留。

### 存量回填（一次性）

归档机制只覆盖「上线后的新写入」。升级前已存在的章节正文、成稿、项目源文件只有本地副本
（DB 里没有 key），需要跑一次回填：

```bash
# 1) 先看数字：只统计，不上传、不写 key
NOVEL_TTS_HOME="${NOVEL_TTS_HOME:-$HOME/.novel-tts}" \
  "$NOVEL_TTS_HOME/.venv/bin/python" backend/scripts/artifacts.py backfill --dry-run

# 2) 真实回填（可中断续跑；重复执行不会重复上传）
... backend/scripts/artifacts.py backfill

# 分批（每类本次最多上传 N 个；已归档的不计入，反复执行可推进）
... backend/scripts/artifacts.py backfill --limit 200
# 只回填某一类
... backend/scripts/artifacts.py backfill --kinds chapters,final
```

- 覆盖三类：`novel/{job}/chapters/*.txt` → `novel_chapter_draft.body_key`、
  `novel/{job}/final.md` → `creation_jobs.final_md_key`、`uploads/proj_*.txt` →
  `projects.source_file_key`。
- **幂等**：已有 key 且远端对象存在 → 跳过；上传成功才写 key；单文件失败只记日志并继续，
  结束时汇总「扫描 / 已归档跳过 / 新归档 / 失败 / 本地缺失 / 字节 / 耗时」。
- **回填不是清理**：本地文件一律保留。
- `STORAGE_BACKEND=local` 时直接跳过并提示，不会报错。

### 删除语义（删项目 = 删云端）

用户确认的语义：**删除项目/任务同时删除云端产物，不可恢复**。

| 删除入口 | 清理的对象存储前缀 |
|---|---|
| `DELETE /api/drama/projects/{id}` | `drama/{drama_id}/`（分镜图/配音/视频/定妆图/成片） |
| `DELETE /api/novel/jobs/{id}` | `novel/{job_id}/`（章节正文、成稿） |
| `DELETE /api/projects/{id}` | `{prefix}/{project_id}/`（章节 MP3/LRC/SRT/ZIP、封面、构建产物）+ `projects/{project_id}/source/`（源文件） |

- 执行顺序：**先提交数据库删除，再清对象存储**。DB 删除成功即视为用户意图确认；
  COS 清理失败只记 warning（日志含 id、前缀与失败数），**不回滚数据库**。
- 手动重试（清理失败时日志里给出同一条命令）：

```bash
... backend/scripts/artifacts.py purge --kind project --id <project_id>
... backend/scripts/artifacts.py purge --kind novel  --id <job_id>
... backend/scripts/artifacts.py purge --kind drama  --id <drama_id>
```

- 防误删：清理前缀由代码按 id 生成，id 只允许单段安全字符（禁止 `/`、`..`、空值，
  以及与 `novel`/`projects`/`drama` 等顶层前缀重名）；`STORAGE_BACKEND=local` 时整段跳过。
- 与漫剧的 `cleanup-local`（只删本地、保留 COS）相反：这里删的是云端，本地文件随删除一起清掉。

## AI 漫剧（drama）

> **创建即锁定产品形态（W111/W118）**：从灵感一键创建漫剧时，画幅固定 **9:16 竖屏**（灵感里推断出的画幅只作记录、不生效），单集目标时长默认 **120 秒**（取 `min(推断值, 120)`、下限 30；要更长请在项目设置里手动改）。「补全后创建」弹窗的 `overrides` 会并入并过同一套规则：时长 clamp 到 30–120（一键创建不能绕过 120 封顶）、集数 clamp 到 1–`DRAMA_MAX_EPISODES`、风格可为空则用推断值、画幅一律不采信。幂等命中已建项目时，响应返回**既有项目的真实** `aspect_ratio/duration_target_sec/style/episodes_target`（历史横屏项目就是 16:9/240），并说明「展示的是既有项目参数」。创建响应带 `creation_notes`，界面按响应值展示即可。已有项目不改。

大纲设定 → 剧本 → 定妆图 → 分镜图 → 配音 → 完整版 MP4（分镜视频 + 配音 + 字幕）的单集漫剧创作台；无视频模型时 compose 自动回退图文版。

- **流程（W66 起 9 步）**：`outline`（项目级四层：故事大纲/人物/场景/道具，一次 LLM）→
  `volumes`（项目级：卷纲 + 卷索引）→ `episode_outline`（项目级：按卷批量生成逐集纲）→
  `script`（每集一次 LLM 产出分场正文 + 逐镜分镜，读「上下文包」）→ `assets`（只出定妆图，不再生成设定）
  → `shots`（分镜图，一致性三锚定）→ `tts`（逐镜逐句配音；`DRAMA_TTS_ENABLED` 默认关，
  关闭时待配音镜标 `skipped` 并直接放行，成片用视频自带对白）→ `video`（magpie 通道，未配置返回 409）
  → `compose`（ffmpeg 完整版/图文版 MP4 + SRT 字幕）；依赖链校验，阶段通过
  `POST /api/drama/projects/{id}/stage/{stage}` 入队（`outline/volumes/episode_outline`
  为项目级任务、`episode_id` 可省），独立车道 `drama_queue_items` 串行执行。
- **千集结构（W66）**：创建项目即按 `episodes_target` 一次性建满空集壳（`idx` 1..N，受
  `DRAMA_MAX_EPISODES` 默认 1000 保护），按 `DRAMA_VOLUME_SIZE`（默认 20）自动分卷
  （`drama_volumes`）；`POST /api/drama/projects/{id}/episodes` 在集壳不足时补齐到 target、
  已满时追加一集（返回 `{created,total,items}`）。**三层大纲**：`volumes` 一次规划一卷卷纲
  并给后续卷标题索引；`episode_outline` 一次生成一整卷逐集纲（存 `episodes.logline/outline_json`，
  `text_status=outline_ready`），单集失败标 `degraded` 并用模板兜底、不阻塞整卷。滚动触发：
  当前卷脚本完成率 ≥80% 或剩余 ≤5 集时预生成下一卷卷纲+集纲——但**自动预生成默认关闭**
  （`DRAMA_AUTO_PREFETCH=false`，到阈值只记日志，避免建满 1000 集后越过「前 3 集试跑审核」
  闸门自动烧 LLM）；手动提交 `volumes/episode_outline` 始终可用。剧本上下文包按序拼接
  总纲硬约束 → 本卷卷纲 → 本集集纲 → 事实库（`drama_facts` 当前值，粗粒度 20–40 条/集）→
  上一集 `continuity_state_json` → 最近 2 集摘要；生成后抽取事实写 `drama_fact_usage`、
  更新事实当前值、写本集集末状态（抽取失败只 warning，不阻塞剧本）。
- **分页 API（W66 契约冻结）**：`GET /api/drama/projects/{id}/volumes` 返回卷进度
  `{items:[{id,seq,title,summary,status,episode_count,text_ready_count,media_ready_count,media_progress_count}]}`
  （`media_ready_count` 只算 `composed`；`media_progress_count` 含 `video_ready` 及以后；
  W210 起带卷主键 `id`，`seq` 保留）。
  资产接口（`GET /projects/{id}/assets` 与项目详情 `assets[]`）W210 起额外返回
  `states:[{id,state_key,label,version,image_path,image_status}]` 与 `default_state_id`；
  内容编辑接口 `GET /api/drama/content/{target_type}/{target_id}` 新增 `stale`
  （与 `drama_content_invalidation` 一致：有 pending 记录或下游已标 stale→true，算不出来给
  `null` 由前端显示「未知」）；`PATCH .../volume_outline/{id}` 另接受可选 `volume_seq`，
  `{id}` 不是卷主键时按 `(drama_id, seq)` 兜底定位（旧客户端不传该字段行为不变）。
  `GET /api/drama/projects/{id}/episodes?volume_seq=&offset=&limit=` 返回
  `{total,items:[{id,idx,title,status,text_status,media_status,logline,has_script}]}`；
  `GET /api/drama/projects/{id}` 的 `episodes` 已瘦身为 id/idx/title/status/text_status/media_status
  （完整字段走 `GET /api/drama/episodes/{ep_id}`；分镜 shot 额外透出
  `image_prompt/video_prompt` 与三段占位 `prompt_json{style_lock,content_cn,negative}`）。
- **五层剧本**：项目级 ①大纲/②人物/③场景/④道具落 `drama_projects.outline_json` +
  `drama_assets(kind=character|scene|prop)`；每集 ⑤落 `drama_episodes.script_json` /
  `scenes_json` + `drama_shots`（新增 `scene_no`）。资产按 `(drama_id, kind, name)` 业务键
  upsert，重跑保留 id；已有 `outline_json` 再次提交返回 409，需 `?force=true`；用户经
  `PATCH /api/drama/assets/{id}` 改过的字段记入 `_locked_by_user`，重跑不覆盖；道具不出定妆图。
- **音色选角（不走有声书「按性别取第一个」的低标准）**：`assets` 阶段对尚无 `voice_id` 的角色，
  先用一次轻量 LLM 把角色档案（身份/年龄/外貌/性格/`tags`）压成音色画像
  `{age_band:少年|青年|中年|老年, timbre, vibe, speed, pitch}`；LLM 失败或缺项时用关键词规则
  （老/翁/婆婆/师尊/少年/十六七岁…）兜底，**不会因 LLM 挂了就不出图/不选角**。把音色目录的
  名称/标签/官方 `age` 归一成同套标签后打分：`age_band` 权重最高，其次 `timbre`/`vibe`，
  同分优先未使用、再按 id 稳定排序（幂等）。**硬约束**：老年角色不得匹配少年/青年/萌/萝莉/童声；
  少年角色不得匹配婆婆/青叔/渊博小叔一类中老年男声；严格通道无候选时回退「按性别第一个未使用」
  并打 warning。旁白：项目 `narrator_voice_id` 为空时自动挑「沉稳/书卷气」音色写入，不覆盖已有值、
  不与角色重复。`GET /api/drama/voices`（登录态）返回 `[{id,name,gender,age_band,timbre}]`；
  `PATCH /api/drama/assets/{id}` 支持 `voice_id/voice_speed/voice_pitch`（语速倍率 0.5–2.0、音高半音 -12~12）。
  画像产出的语速/音高落 `drama_assets.voice_speed/voice_pitch`，配音时下发：豆包 v1 换算
  `pitch_ratio`、豆包 v3 `post_process.pitch`、MiniMax `voice_setting.pitch`。
  ⚠️ **局限**：豆包 2.0 官方音色库没有真正的老年男声，老年男性只能用「中年男声 + pitch 下调 2~3 半音 +
  语速 0.9」逼近，`pitch` 不是真老年音色；追求更强区分度需接入音色复刻/老年音色资源。
- **配音质量校验（只标注、不阻断）**：`tts` 阶段合成后比对音频实际时长与 `shot.duration_sec`：
  超过 90% → `drama_shots.audio_warn` 标「配音超长 X.Xs / 镜头 Ys」并 warning（**不静默截断**）；
  低于 30% → 标「配音过短 X.Xs / 镜头 Ys，可能台词缺失」。`script` 落库时校验每句
  `speaker_asset_id` 必须在本镜 `asset_ids` 或所属场景 `characters` 中（旁白 `0` 跳过），
  缺席说话人写入 `drama_shots.speaker_warn_json` 并 warning，不阻塞生成。两处标注通过
  `GET /api/drama/episodes/{id}` 的 `audio_warn` / `speaker_warnings` 字段返回。
- **完整版成片（分镜视频 + 配音 + 字幕）**：`compose` 阶段按 `drama_episodes.video_status`
  选版本——`ready` 走 `compose_video_mp4`，否则仍走 `compose_storyboard_mp4`（图文版，行为不变）。
  完整版逐镜优先用 `drama_shots.video_path`；该镜无可用视频、或视频损坏/解码失败时回退该镜
  `image_path` 静帧并记 warning，**不整集失败**。统一规格：按项目 `aspect_ratio` 缩放补边、
  24fps、yuv420p；每段时长以 `shot.duration_sec` 为准——视频短则末帧冻结补齐、长则截断。
  音轨由 `DRAMA_COMPOSE_AUDIO_MODE` 控制：`video_only`（**默认**）= 只用视频自带对白，
  不混 TTS、不做 ducking；`mix` = 环境底基础 0.35，并以 TTS 为侧链经
  `sidechaincompress` 做 **ducking**（对白出现时环境声自动下压），再与对白 `amix`；
  `tts_only` = 丢弃视频音轨只留配音。音轨检查口径跟着模式走：`video_only` 记视频音轨是否
  存在（`no_audio` 告警），其它模式才比对 TTS 时长（短于段长补静音、长于段长截断并 warning
  记 shot id）。
  拼接后统一过一遍终混 `loudnorm=I=-16:TP=-1:LRA=11`（视频流 `copy`、音频重编码），
  输出约 **-16 LUFS**、true peak ≤ **-1 dBTP**；每集合成后记一条审计日志
  （各镜音频时长 + 超长/过短标记 + 实测整体响度）。实测真实对白 2 镜：9.08s、-15.95 LUFS、
  TP -3.64 dBTP。拼接后总时长 = 各镜 `duration_sec` 之和（实测偏差 < 0.2s），产物仍为
  `ep{episode_id[:8]}_full.mp4`，SRT/sidecar/归档照旧，字幕暂不烧录。
- **台词覆盖闸门（W97）**：TTS 默认关闭后，成片唯一对白来源是视频原声，因此每镜视频取回后自动跑
  离线 ASR（faster-whisper small / int8 / CPU，模型目录 `DRAMA_ASR_MODEL_DIR`，默认 `/root/asr-models`），
  用 pypinyin 去声调后与剧本台词算「最长公共子串覆盖率」——同音误判（低劣/低裂、玉符/御夫、测灵根/侧铃根）
  不影响判定；单句低于 `DRAMA_DIALOGUE_MIN_COVERAGE`（默认 0.7）判不达标。**两档护栏（W110）**：
  低于 `DRAMA_DIALOGUE_REGEN_COVERAGE`（默认 0.45）才算「确实没说」，带纠正提示
  （W123 起为「严格保持首帧站位/视线/景别/运镜不变，不得改成正面口播或重新构图，逐句完整说出
  以下台词」；纯旁白改用「旁白完整性修正」，不要求人物口型）重生成 **1 次**（换幂等键、成本照记），
  仍不达标才 `video_status=dialogue_failed`；0.45–0.7 的灰色区（大概率 ASR 异读或叙事包装句）
  **不重生成**，标 `video_status=dialogue_warn` 并在 `preflight_warn_json` 记低覆盖句与分数，
  照常进 compose（`dialogue_warn` 与 `ready` 同等视为可用）。存在 `dialogue_failed` 镜时
  `compose` 直接拒绝并报出镜号与低覆盖台词，绝不静默出片。落库阶段会把「叙事包装 + 引号台词」
  （如「冷柜里传来一句：‘…’」）拆成旁白 + 台词两行，覆盖比对本身也只算引号内文本（`spoken_text()`）。
  无台词镜不触发 ASR（省 CPU）；模型单例 + 转写串行；转写异常只记 `dialogue_check_error` 告警不拦截。
  总开关 `DRAMA_DIALOGUE_VERIFY_ENABLED`（默认开）。部署：`pip install -r requirements.txt` 后，用
  `HF_ENDPOINT=https://hf-mirror.com` 预下载 small 模型到 `DRAMA_ASR_MODEL_DIR`（仓库外、不入 git）。
- **字幕烧录（W98）**：合成在 concat 之后、终混之前用 `-vf ass=...` 把字幕烧进画面（libx264
  `crf 20` / `veryfast` 重编码；视频无 cue 时跳过、不空跑重编码），旁挂 `.srt` 继续写、另存 `.ass`。
  样式按短剧行业标准（W102）：ASS v4.00+（Style 行严格 23 字段）、`Noto Sans CJK SC`、
  黑描边 2.5–3px + 轻阴影、底部居中。**竖屏 720×1280**：字号 54px、距底 140px、每行 ≤13 字、最多 2 行；
  **横屏 1280×720**：字号 42px、距底 85px、每行按可用宽度（封顶 20 字）。三项均可被
  `DRAMA_SUB_FONT_SIZE` / `DRAMA_SUB_MARGIN_V` / `DRAMA_SUB_MAX_CHARS`（0=按画幅自动）覆盖。
  装行先按标点分句（。！？；，），行首不落收尾标点；已含 `\N` 的文本不二次换行；
  超长台词在同一时间窗内按字数比例拆成多条 cue，不延长时长。**配色分档**：角色台词纯白 `#FFFFFF`、
  旁白/场景交代淡灰 `#D9D9D9`（`speaker_asset_id=0` 或未知说话人）；本集角色名/道具名（`drama_assets`
  资产名）命中处金色 `#FFD24A` 高亮，每句最多 2 处、匹配不到不硬凑；每条字幕 `\fad(100,80)` 淡入淡出。
  **时间轴（W105）**：不再按字数均分。每镜视频出片时 ASR 转写的段落自带起止时间，缓存到与视频同名的
  `*.asr.json`（含 size+mtime+sha256 指纹，视频重出即失效重转，不新增 DB 列）；合成时用拼音覆盖率把
  剧本台词按顺序对齐到该镜段落，得到真实起止；对不上/覆盖率低（<0.45）/无缓存时**逐镜**回退旧比例法，
  不会整集失败。整集时间基址按**实际合成片段时长**累加（`ffprobe` 实测，探测失败回退规划时长），
  避免舍入累计漂移；SRT 与 ASS 共用同一份 cue。自检：ASR 时间轴与比例法差异 >1.5 秒记 warning。
  烧录后自检：取最长 cue 中点抽帧，底部 20% 灰度方差低于阈值（120）记 warning 不阻塞。
  开关 `DRAMA_BURN_SUBTITLES`（默认开）；关闭时行为与旧版一致（只写旁挂 SRT，不重编码）。
- **结构重复风险（W107）**：`video` 阶段开始前（即 `script` 之后、`video` 之前）跑一次结构评估，
  只出指标与告警、**绝不阻断**（开关 `DRAMA_RISK_WARN` 默认开，无阻断开关）。只用现有字段能精确判定的
  四类：场景复用（同 `scene_asset_id` 连续复用次数 + 全集复用率）、机位单调（`camera_move=static` 占比）、
  描述雷同（`scene_desc` 两两 difflib 的最高分与均值）、时长分布（方差与极差）。**结论按整卷/整项目聚合**
  （一场一镜时单集只有 4 镜，n=4 的占比/方差没有统计意义），输出带 `n`，n<8 明确标注「样本不足，仅供参考」；
  **不设拍定阈值**，只给 p50/p70/p90 分位数，以项目里已通过质检的集（`video_ready/composed/exported`）
  作基线，标注本卷相对基线的位置。结果写各镜 `preflight_warn_json`（沿用现有机制，`risk_*` 规则、覆盖更新）
  与 `drama_episodes.risk_warn_json`（独立字段，**不污染 `error`**），`GET /api/drama/episodes/{id}` 透出。
- **成片体检（W106）**：合成完成、归档前对最终 MP4 跑确定性检查，结果写旁挂 `.check.json`
  并**随成片一起归档**（`.srt`、`.ass` 也一并归档，不再只传 mp4）。检查项与阈值（EP1/EP2 + 基准片标定）：
  **B1 流完整性**（h264+aac 都在、尺寸对、全程解码 0 error，任一缺失/报错即拦）；
  **B2 时长契约**（实际 vs 计划 >10% 拦、>5% 告警）；**B3 纯黑帧**（blackdetect 单段 ≥1.0s 拦、≥0.2s 告警）；
  **B4 音频**（削波 max=0.0dB 拦；总静音 >30% 或单段 ≥3s 拦；单段 1–3s、均值 >-16/< -35dB 告警——
  EP1 1.1s / EP2 1.5s 静音只会告警，绝不误杀好片）；**B5 字幕带**（首版不拦：在 **ASR 真实时间**的
  cue 中点抽 4 帧，底部字幕带 std>5 至少 3/4，否则告警）；**B6 端到端转码**（`ffmpeg -v error` 非 0 退出拦）。
  纪律：拦截级只放确定性损坏，质量启发式只告警；开关 `DRAMA_POSTCHECK_ENABLED`（默认开）与
  `DRAMA_POSTCHECK_BLOCK`（**默认关=纯报告模式**，先跑满 10 集再谈升级）。严重项写 `episode.error`
  供前端显示，但**不改集状态**，避免自动闭环卡死。
- **无视频降级**：`get_video()` 为空时 `video` stage 409「未配置视频模型」，
  集 `video_status=pending_model`；`compose` 在 `voiced` 状态直接出图文版（静帧 + 音轨 + 字幕）。
- **视频模型（magpie `/v1/videos` 通道）**：激活厂商为 `magpie`（或 base_url 含 magpie）时启用，
  走 `POST {base}/v1/videos` 异步任务制（`MagpieVideoProvider`）。实测参数格式：
  - 请求体只接受 `{model, prompt, duration, resolution, input_reference}`；
    **不要传 `ratio`**（实测单独带也 400，网关会翻译成上游 `invalid_request`），
    画幅由首帧图决定（竖屏首帧 → 720x1280 竖屏输出）；
  - 图生视频：`input_reference` **必须是对象** `{"image_url": "data:image/png;base64,..."}`，
    传字符串（data URL 或裸 base64）会被 400 拒绝；首帧图需真实尺寸，1x1 会提交成功但最终 failed；
  - `duration` 按模型能力夹取：Seedance 2.5/Flash 4–30 秒，MAGI-2 只能 4–5 秒；
  - `resolution`：Seedance Flash 720p/480p、MAGI-2 仅 1080p、Wan 2.7 720p/1080p，
    配置了模型不支持的值时自动回退该模型默认分辨率；
  - 提交带 `Idempotency-Key`，网络/5xx 同 key 重试最多 3 次，4xx 不重试并透传网关报文。

  `DRAMA_VIDEO_MODEL` 默认 `opendesign/doubao-seedance-2-5-flash-261115`（实测可用、720p、最快），
  可切换 `opendesign/magi-2` / `opendesign/wan-2.7`；置空 = 未配置（video 阶段 409）。
  实测出片：Seedance 2.5 Flash 约 40–60 秒/5 秒镜头，MAGI-2 约 3.5 分钟（远快于早期文档）。
  轮询从 `DRAMA_VIDEO_POLL_INTERVAL_SEC`（默认 10s）指数退避、封顶 30 秒；单镜上限
  `DRAMA_VIDEO_TIMEOUT_SECONDS`（默认 2100s = 35 分钟），就绪后取回 MP4 落
  `drama/{id}/video/`（约 6MB/5 秒）。
- **视频模型：以「激活视频」为唯一入口**：实际用的模型按
  `ACTIVE_VIDEO_MODEL`（设置页「模型配置 → 激活视频」）→ 为空才回退 `DRAMA_VIDEO_MODEL`
  （「AI漫剧」组，脚本/高级覆盖）→ 两者都空则 video 阶段 409「未配置视频模型」。
  通过设置页保存「激活视频」时，后端会把 `DRAMA_VIDEO_MODEL` 同步成同一个 model_id，
  保证两处不会脱节；因此**手工在「AI漫剧」组填的覆盖值，一旦有人在「模型配置」页保存，
  就会被激活值覆盖**。图片侧没有这个问题：封面、漫剧分镜图/定妆图都只读
  `active.image`（`get_image_provider()` 内部走 `get_active("image")`），不存在第二份配置。

- **单价按模型区分（W150 重做口径）**：`DRAMA_MODEL_PRICES` 保留全局 CNY 单价，
  `video_per_sec_by_model` / `image_per_call_by_model` 按 model id **精确匹配**覆盖，
  未命中才回退全局。默认：`video_per_sec` 1.3 元/秒、Seedance Flash 1.3 元/秒、
  `opendesign/wan-2.7` 0.72 元/秒；`image_per_call` 0.57 元/张。
  视频、分镜图、定妆图三个调用点统一走
  `usage.estimate_generation_cost()`，不再各自硬编码 `cost=0`。
- **LibTV 走积分账本，不套 CNY 单价**：新增 `video_credits_per_sec_by_model` /
  `image_credits_per_call_by_model`，视频 key 带分辨率（默认
  `libtv:HappyWan@480P = 7.2 积分/秒`，**估算值待校准**）。LibTV 每次生成写
  `drama_usage.credits`；单价缺失时 credits 记 **NULL 并记 warning**，绝不写 0 冒充免费。
  汇率 `LIBTV_CREDIT_CNY`（元/积分，默认 **0=未知**）为空时 `cost_cny=0` 且
  `cny_unknown=1`；不能把 0 元当免费。生产旧价格表若缺积分键，代码用内置默认兜底，
  显式写空表 `{}` 可关闭兜底。
- **图片积分 = 基础价 + 每张参考图加价（W221）**：`image_credits_per_call_by_model` 的同一个键
  支持两种写法——**旧格式数字**（每张固定 N 积分，忽略参考图张数，历史配置继续可用）或
  **新格式对象** `{"base": 6, "per_ref_image": 1}`（每张 = `base + per_ref_image × 本次实际
  发出的参考图张数`）。漫剧每镜实际送 0–4 张参考图，记账按 `refs` 的真实长度计价
  （`assert_image_cost_known(..., ref_images=len(refs))`），不按上限估算；视频仍按秒计价、
  不受影响；未配置单价维持原有 NULL/fail-closed 行为。生产 `app_settings` 里已存的固定价需
  部署后由人手工改成新格式（代码不覆盖生产配置）。
- **积分账本 fail-closed（W172）**：图片积分单价缺失时**拒绝出图**而不是记 NULL 混过去——
  一次生成多张直接拒绝；单张必须显式 override（估算积分 + 原因），写
  `drama/{id}/cost_audit.jsonl` 审计（谁/何时/为什么/估算值）。设置项
  `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL` + `DRAMA_IMAGE_CREDITS_OVERRIDE_REASON` 是该覆盖的
  应急入口（默认 0=未配置，即拒绝）。估算价（内置兜底 7.2 积分/秒、override）**不计入积分熔断**，
  只有价格表里的显式单价（`estimated=False`）才累计。
- **生成三态与退款（W193）**：`drama_usage.status` 记 `succeeded` /
  `upstream_failed` / `quality_rejected`，配套 `attempt`（第几次尝试）、`reason`、
  `refunded_credits`。上游失败（LibTV 任务失败或产物为空）说明平台自动退积分：
  `credits=0`、`refunded_credits` 记本该消耗的积分用于对账，**不计入消耗也不触发熔断**；
  质检不合格照常计费且算一次重试。判定集中在
  `usage.classify_generation_outcome()` / `settle_generation_cost()`，旧行迁移默认
  `succeeded`。退款不依赖 LibTV 回执字段（回执里没有退款标记），按「任务失败即视为已退款」
  的降级口径结算。
- **三态接线（W207）**：三个付费媒体点（分镜图 `shots.py`、定妆图 `assets.py`、视频
  `video.py`）统一调 `generation_accounting.record_media_generation()`，**成功与失败都落一行**
  `drama_usage`（提交失败/轮询失败/下载失败/产物 0 字节也记 `upstream_failed`，不再出现
  「花了钱账本 0 行」）；`object_type/object_id` 记到具体镜/资产状态，`attempt` 由该对象
  现有最大 attempt+1 得到（同一次生成重入按 `(object, kind, attempt)` 幂等，不重复记）；
  `refund_state` 区分 `terminal_confirmed`（LibTV 终态失败、单价已知 → 可对账退款）/
  `amount_unknown`（终态失败但单价缺失）/ `not_applicable`（本地失败或未确认终态，不写退款证据）。
  记账写库失败只记 warning，**不回滚已出的图/片**。注意：视频成本自 W207 起与图片同口径传
  `bill`，价格表里的显式积分单价会 `estimated=False` 计入积分熔断（此前视频行恒为 True、
  从不计入）。
- **版本基线与 AI 失效收敛（W218）**：人工 `PATCH` 保存把 `expected_version` 写进
  `base_version`（首次保存 v0→v1 记 0），回滚记被回滚的目标版本；AI 落库
  （`outline`/`volumes`/`script` 的 `record_ai_content`）与人工保存共用
  `content_invalidation.on_content_saved(...)` 这一条通道产生 `pending` 失效，禁止两套写入。
  首次生成（该对象无历史版本且下游尚无已完成产物）不建 pending，避免整季刚生成完就全标
  「待重生成」；重写（已有历史版本）或下游已有成品则一定产生失效。AI 写入没有独立 HTTP
  入口（只存在于生成阶段内部），这是设计如此；需要外部验证时用服务函数。
- **确定性图像质检（W213）**：分镜图出图后跑 `services/drama/image_qa.py`（基于 W209 规则与
  W211 OCR 评测，只接确定可用的那条窄面）：**IQ1 规格**（坏文件/无法解码/分辨率/宽高比）
  不合格 → 该镜 `blocked`，不自动重试；**IQ5 同图复用**（`dHash+MAE`，评测精确率 1.00）→ 带
  原因自动重出（新 seed + 反重复提示），超限 `blocked`；**IQ2 黑帧/过曝、IQ3 模糊、文字字面
  覆盖率**只写 `drama_shots.image_qa_json`（warn），不阻断不重试；OCR 不可用降级为 warn。
  计数：`drama_shots.image_attempt`（单镜，多人同框上限 4、其余 3）、
  `drama_episodes.quality_retry_count`（整集，默认 12），配置见
  `DRAMA_IMAGE_QA_*`；**人工重跑不增计数**但照常记账。每次成功出图写 `drama_shot_candidates`
  （按 attempt 唯一，blocked 也保留），人工入口 `GET /shots/{id}/candidates`、
  `POST .../candidates/{cid}/select`、`POST .../unblock`；W219 起候选行带 `preview_url`
  （`GET /shots/{id}/candidates/{cid}/image`，登录态+归属校验，404 兜底），镜头结构化透出
  `blocked_reason`（`qa_retry_exhausted / episode_retry_exhausted / image_qa_spec_failed /
  qa_failed_manual / budget_blocked`）与 `blocked_detail`（`error` 文本保留兼容旧前端），
  并新增 `POST /qa/episodes/{ep_id}/unblock` 整集放行质检 blocked（不碰预算 blocked、
  不重置重试计数、审计写镜头 JSON）。合成前闸门：`blocked` 或既无可用视频
  也无可用静帧的镜头直接拒绝合成，不静默丢镜。**未接**：IQ4 颜色（精确率 0.09）、IQ6 文字区
  （AUC 0.505）、视觉模型元素/位置/角色匹配（需标定）、上游失败自动重试（花费放大）。
- **版本 manifest（W172）**：每镜每次出图/出视频追加一条
  `{shot_id, kind, key_or_url, task_id, attempt, created_at, size_bytes, archived}` 到
  `drama/{drama_id}/manifest.json`（本地副本 + 异步上传，去重、atomic 写）。
  与 `progress_json` 相比，它跨阶段/跨重跑保留、与归档产物同生命周期；
  `manifest_stats()` 可统计废弃版本条数与占用字节，供后续回收期使用。
- **预算两条线**：`DRAMA_BUDGET_CNY_PER_PROJECT` 继续按 CNY 熔断；
  `DRAMA_BUDGET_CREDITS_PER_PROJECT`（默认 **0=关闭**）按项目累计 `credits` 熔断。
  **LibTV 项目要拦住积分耗尽必须启用后者**——汇率未知时 CNY 线看不到积分消耗。
  **校准方式**：拿到积分→人民币汇率后设 `LIBTV_CREDIT_CNY`；拿到实测积分/秒后改
  `DRAMA_MODEL_PRICES.video_credits_per_sec_by_model`（键名含分辨率，如
  `libtv:HappyWan@720P`）；两者都在设置页保存即对之后生成的集生效（历史行不回填）。
- ⚠️ `opendesign/magi-2` 的 0 元/秒是 7 天畅用期，**已于 2026-12-14 07:18 到期**：
  代码默认价格表已移除该 0 元条目（回退全局 1.3 元/秒，偏保守、会提前触发预算）。
  生产 `app_settings` 若仍是旧 JSON（含 0 元条目），需在设置页更新价格表。
- **产物归档与回源**：分镜图 / 配音 / 视频 / 定妆图 / 成片落盘后在后台异步归档到对象存储，
  key 规范 `drama/{drama_id}/{kind}/{filename}`（kind = image/audio/video/compose/asset），
  成功后把 key 写入 `drama_shots.image_key|audio_key|video_key`、`drama_assets.image_key`、
  `drama_episodes.compose_key`（`*_path` 仍表示本地路径）。归档失败只记 warning、不影响出片，
  本地文件保留。读取接口在本地文件缺失且 DB 有 key 时自动从 COS 回源到本地缓存再返回
  （仍走登录态与归属校验，不签发长期 URL）。清理入口
  `POST /api/drama/projects/{id}/cleanup-local` 只删「已归档且 DB 有 key」的本地文件，
  COS 对象保留；项目有 queued/running 任务时拒绝执行。它与有声书的
  `STORAGE_CLEANUP_LOCAL` 开关互不影响：漫剧本地清理始终由用户显式触发。
- **集内并发与断点续跑**：`DRAMA_VIDEO_CONCURRENCY`（默认 3，夹取 1–5）个镜同时
  提交与轮询，单镜失败不中断整批；任务进度按「每完成一镜」更新
  `{step:"video", done, total, ready, failed}`，前端不再长时间静止。服务重启/重跑时，
  已 `submitted` 且带 `video_task_id` 的镜先 poll 旧任务：ready 直接取回落盘（不重复
  提交、不重复扣费），failed 或任务失效（4xx/找不到）才用原幂等键重新提交。
- **阶段重跑与队列自愈**：`POST /api/drama/projects/{id}/stage/{stage}` 在旧任务已结束时允许重跑——
  复用同一 `task_id`，并把对应 `drama_queue_items` 复位为 `queued`（没有则新建），保证队列一定能认领；
  若同阶段任务仍在 `queued/running` 则返回 409，不重复排队。服务启动时自动修复
  「task 为 queued/running 但没有 queued 队列项」的孤儿任务（补齐队列项并 warning），避免静默卡死。
- **数据表**：`drama_projects` 扩展列 + `drama_episodes / drama_assets / drama_shots /
  drama_generation_task / drama_queue_items / drama_usage`（W375 新增 append-only
  `drama_proper_check`：专名查重记录，只 INSERT）；W66 新增 `drama_volumes /
  drama_facts / drama_fact_usage` 与 `drama_episodes` 的 `volume_id/logline/outline_json/
  continuity_state_json/text_status`；旧库启动自动补列/补索引，并按卷容量回填旧集的卷归属。
- **项目冻结（W246）**：`drama_projects.frozen_at` / `frozen_reason`（null=未冻结，启动时幂等 ALTER 补列）。
  `POST /api/drama/projects/{id}/freeze`（body `reason`，幂等，重复冻结不刷新时间）与
  `POST .../unfreeze`；项目详情/列表返回 `frozen_at`/`frozen_reason`。冻结后**一切产生费用或新媒体产物的入口**
  返回 409 + `code=PROJECT_FROZEN`（带 `frozen_reason`）且**不向上游发起任何调用**：
  `services/drama/freeze.py::ensure_project_writable` 统一守卫，服务层（分镜图/资产图/TTS/视频提交与重试/
  合成/`pipeline.run_stage`/`queue.submit`/全季文本）都拦——队列或脚本直调同样无效；API 层
  （阶段提交、单镜图片/配音/视频补跑、资产级/状态级重出图、预算放行、下载票据与下载成片）
  在起后台任务前同步早拦。**不拦**：文本编辑、内容版本/回滚、提示词 override、只读查看、统计、
  质检报告；冻结是停止投入，不是锁死整理。批量冻结脚本：
  `/opt/audio-book/scripts/freeze_projects.py --ids a,b --reason "..."`（默认 dry-run，`--apply` 才写）。
- **单镜判坏 → 整集 blocked（W315）**：`completeness.shot_defect` 读 `drama_shots.image_qa_json`
  （`status=fail/bad`、`human_label/labels/labels_v2/review_label/verdict=bad`、`overall.status=fail`）
  与 `image_status=blocked`；任一镜命中 → 该集 `blocked`，并在 inspection 新增独立 `defects[]`
  （与 `missing_items[]` 分开；纯壳集不参与）。**空 `image_qa_json` 不等于坏**，不误判。
- **授权留痕（W315）**：新表 `drama_authorizations`（create_all，append-only，无 UPDATE/DELETE 入口；
  `scope_ids` 不建外键，删项目后证据保留）。`unblock_project / cost_override / regenerate_paid /
  reset_breaker` 四类动作必须带 `reason_code` + 非空 `reason`（≤200、禁纯数字/敏感词），否则 422 且不执行；
  人工动作 actor 来自登录态，系统自动重试落 `actor_kind=system` + `system_*` 固定 reason_code；
  `authorization_id` 写入被授权任务 `progress_json.authorization_id`，授权行与被授权动作同一事务。
- **授权审计查询（W320）**：`GET /api/drama/authorizations`（只读）——`limit`(≤200,默认 50)/
  `offset`/`action`/`drama_id`（兼容 `project_id`）/`actor_user_id`/`since`/`until`
  （另兼容前端 `page`/`page_size`）；返回 `{total, items:[...]}`，每项含
  `id/action/action_label/reason_code/reason_label/reason/actor_user_id/actor_kind/scope_kind/scope_ids/created_at`。
  **权限**：owner 只看自己项目的记录（按 `scope_ids` 里的 drama_id 精确匹配），admin 看全部。
  **只读**：没有任何 PATCH/PUT/DELETE 入口（append-only）。**不接受理由全文搜索**——只支持
  action/项目/操作者/时间过滤，避免把敏感理由当查询条件。
- **放行质检与调预算也留痕（W320）**：候选页放行（`POST /shots/{id}/unblock`、
  `POST /qa/episodes/{id}/unblock`）记 `action=qa_unblock`；`PATCH /projects/{id}` 里
  `budget_cny` **值真的变化**时强制理由、记 `action=budget_raise`（传同值或改其它字段不要求理由）。
  理由校验统一收紧为 **4–200 字、单行、至少 2 个汉字**，禁纯数字/纯链接/随机串/价格数字（如 `0.57元/张`）。
  `qa_unblock` 允许省略 `reason_code`（默认 `other`，理由文本仍必填），前端当天不会 422。
- **解冻必须授权（W321）**：`POST /projects/{id}/unfreeze` 在项目**处于冻结状态**时必须带
  `reason_code` + `reason`（否则 422，**项目仍冻结、零写入**）；成功则解冻 + 同事务写
  `action=project_unfreeze` 授权行，响应带 `authorization_id`；**已解冻再解冻幂等成功、不重复记账**。
  冻结守卫只拦生成/导出，**不拦解冻**（否则永远解不开）。动作语义分开记账：候选/整集放行 =
  `qa_unblock`（质检放行），`reset_breaker` 保留给成本/熔断重置，两者不混用。
- **终检三态（W304）**：`completeness.inspect_episode` 按必备件核验单集，输出
  `pass / incomplete / blocked`（产品口径见 `docs/drama-quality/incomplete-spec-20261217.md`），
  **判定顺序「先坏后缺」**：任一适用项 `defective`（文件在但坏了 / QA blocking）→ `blocked`；
  否则 `missing` / `unverifiable` → `incomplete`；适用项齐 → `pass`。必备件 9 项：
  `script / shot_parse / shot_image / shot_video / audio_track / final_video / subtitle /
  qa_report / archive`（按 variant 与音频模式推导适用性；无台词时字幕/音轨不适用；图文版不要求镜视频）。
  存储分叉：本地模式看文件可解码（`key` 为空不是缺件）、s3 看 key + 缓存 + manifest 对账；
  旧片（切点前）缺 qa_report/manifest 判 `legacy`（历史未检），下载放行并带 `X-Drama-Legacy: 1`。
  入口：`GET/POST /api/drama/episodes/{id}/inspection`（只读计算，**没有任何接口能把状态直接写成 pass**）；
  项目列表/详情带 `qa_flags`，集视图带 `qa_state`。下载闸门 `blocked`/`incomplete` → 409，
  `pass`（含 legacy）放行；`image_qa_json` 为空不影响下载。
  分镜生成时把声明镜数快照写进 `scenes_json`（`{"schema": "drama-scenes/v2", "scenes": [...],
  "snapshot": {...}}`，零迁移），对账只读快照、不读当前脚本；API 仍返回 `scenes_json` 数组，
  另加只读 `scenes_snapshot`。
- **文武三轨影子档（W317，record_only）**：轨参数唯一权威是
  `backend/app/resources/track_profiles.json`（track×tier×model；启动校验 R1–R11，任一失败**拒绝启动**）。
  分类器 `services/drama/track_profiles.classify_track(scene_no, scene_desc)` 是确定性关键词+阈值、
  **不用 LLM**（C 需两条独立证据：`combat≥2` 或 `weapon≥1 且 impact≥1`；异常回退 `A/low`，绝不向上抛）。
  唯一设置项 `DRAMA_TRACK_SHADOW_ENABLED`（布尔，默认关）；轨参数不进设置页。
  开关打开时，剧本落库把 `shot_profile_version`（`track-shadow-1#<hash12>`）与
  `tracks_by_scene` 写进 `scenes_json.snapshot`，**不改镜数/镜号/时长/提示词、不新增表列**；
  关闭时保持 `p0-none` 且不写 `tracks_by_scene`，落库与基线一致。`shadow` 档（提示词注入）**未启用**
  （`record_only` 的 hint 必须为空）；`image_prompt_version` 紧凑后缀留给 shadow 档，本单不写。
- **文本层质量修复（W346）**：① `_precheck_correction` 按 `actual>target` 分叉——超长要求
  **减少**到 81–99 秒并把镜数**降到** 15–19 个，不足才“补满”；② 卷纲失效窗口改按
  `episode.volume_id`（旧数据退回 `(seq-1)*size < idx <= seq*size`），第 2 卷不再波及第 1 卷；
  历史 pending 用 `scripts/recompute_volume_invalidation.py`（默认 dry-run，`--apply` 才写，
  首次生成误建的按 `keep_all` 收口）清理；③ 新增 L0 `g0_dialogue_rounds`（30 秒内对白 ≤3 轮，
  超限要求「拆场不拆镜」）与 `g0_line_chars`（每镜台词 ≤ duration×4.5 字）；④ 集纲/剧本提示加
  「动机与因果」硬约束（首次出现的金手指/道具/商业行为必须有动机，禁止无铺垫奇观），并对
  `unmotivated_spectacle` 做 L1 观测（写 `risk_warn_json`，不拦）；⑤ `GET /api/drama/content/
  episode_script/{id}` 增加只读 `script_text`（按场合并分场正文 + 逐镜台词，不改表/不影响保存）；
  ⑥ 镜头语言增强失败写 `risk_warn_json.degraded`（项目 `qa_flags.degraded`、
  `fixed_language_episodes`、`episode_brief.degraded` 可见）；⑦ 批量 `season_text` 也允许
  镜头语言增强（`allow_director=True`，仅 LibTV 可用时真正调用）。
- **差一项变硬闸门（W348）**：新增三条 L0——`g0_shot_size_variety`（一集不同景别 ≥3 种）、
  `g0_camera_variety`（机位 ≥2 种且至少 1 种非 static）、`g0_desc_duplicate`（`scene_desc`
  去空白标点取前 40 字后重复），文案带数量与镜号并进纠偏；三者对**合并场镜 + 导演增强后的
  落库镜**判定（`check_after_llm(view="persisted")`，与 `shots_for_persist` 同一纯函数），
  只看 LLM 原始字段会与 `drama_shots` 实际值不一致。`shotSize` 全空（如 `shot` 模式模型未填）
  只 L1 不判死；`scene` 模式的 legacy 兜底按场正文取景别（缺省中景），因此非 LibTV 环境同样
  要求场正文写出景别。同时 **修正 W346 轮次口径**：`g0_dialogue_rounds`
  由「按场独立计数 + `3×ceil(场时长/30)` 倍额」改为**滑动 30 秒窗口**（1 秒步长、台词按镜时长
  均分、speaker 变更算一轮），与 W347 度量口径一致；3/5/6/18/27 集「每场 ≤3 轮但窗口 4 轮」由此拦截。
  风格项失败而时长已达标时，纠偏只要求改场次编排，**不再要求补满镜数**。
- **结构口径修正（W350）**：① `beats` 单项上限 60 → **120 字**（规则 18 要求每拍写
  「谁/因为什么/做了什么/结果」，60 字与之互相打架；超限报错给条号与字数，纠偏要求
  **拆成相邻两条拍**、不得删掉动机）；② 台词确定性修复（动作过滤 + 叙事包装句拆成旁白+台词）
  前移进 `rows_for_persist()`，生成端落库视图闸门与 `persist_script` 写库共用同一函数——
  拆分新增的一行会让 30 秒窗口从 3 轮变 4 轮（W349 ep29 实证），此前闸门早于修复，
  出现「存下来就超标」；③ 时长口径统一到 **±5%**（90 秒 → 85.5–94.5），删除原先
  10%–15%「按实际落库」的兜底（`allows_duration_fallback` / `_duration_adjusted` 一并移除），
  缺口超 5% 一律失败重试，不再把超标内容写库。
- **失败集可手动重跑阶段（W352）**：`POST /projects/{id}/stage/{stage}` 不再因为
  `episode.status=failed` 拒跑——失败集可以重跑**失败的那一阶段**（`season_text`
  的文本失败统一按「重跑剧本」处理：`script` 与 `shots` 文本校验失败都走 script）。
  提交时把集状态回落到该阶段前置态并清空 `error`（script→draft、assets→scripted、
  shots→assets_ready、tts→shots_ready、video→voiced），响应带 `notice` 说明已重置；
  `422`（含理由校验失败）时**零写入**。非失败态仍按原依赖链校验，错误文案点名缺什么
  （如「不能跑「设定图」：需要先完成本集剧本（可跑状态：scripted…）」）；运行中任务
  的 409 也点名阶段。失败态对照：script 批量失败→`failed`；assets/shots/tts/video/
  compose 失败**本身不改集状态**（停在各自前置态，本来就可重跑），具体失败在
  资产/分镜行的 `*_status` 与任务 `error` 上。
- **总览/详情一致（W355）**：`episode_brief` 新增 `error`（集级 `drama_episodes.error`），
  `failure.reason` **优先集级**（集 `status=failed` 且有 error 时）；`text_state` 先判 `status=failed`
  （不再出现「已就绪/已暂停 + 已失败」）。
  **季游标兜底已收紧（W364）**：非 failed 集不再回传季级 `failure`，只有「季任务当前
  `blocked` + 游标点名的正是这一集 + 这一集 `text_status` 还没到 `scripted`」时才用它
  ——整批旧记录不会挂到 30 集上（面板「就绪 30 / 失败 0」却另报「失败 1 集：第 23 集」、
  而详情页无此失败，就是这个）；单集重跑成功后**不清**旧游标（批次记录保持只读，
  事实由集级 `status/error` 承担，读侧一处判据，避免每条写路径都要记得刷新游标）。
  `submit_stage` 只在
  `_stage_is_paid_rerun`（= 前端 `stageIsPaidRerun`：失败集重跑，或集状态到达序号 > 阶段序号；
  项目级阶段与 compose 除外）时强制 `reason_code + reason`，**首跑不再需要理由**；
  带理由的提交照旧写授权行，首跑不写。
- **确定性后处理：先修，修不动才问模型（W361/W362）**：`services/drama/postprocess.py`
  在**落库行构造之后、闸门之前**插入确定性修补，生成端闸门与 `persist_script` 写库共用、
  幂等（已合规输入零变更）：① **时长归一**——总时长偏离目标 ±5% 时按比例均摊到各镜
  （镜数不变、单镜夹在 1–`DRAMA_SCENE_MAX_SECONDS`，122 秒→90 秒）；② **轮次重排**——
  把最坏 30 秒窗口「第 4 轮起」的整段台词**只挪时间轴位置**（文本/说话人/镜数/单镜时长
  不变），逐次重判；③ **机位兜底**（收窄）——仅全 static 且存在 ≥8 秒镜头时把中间那一镜改
  `pull_out`；④ 修不动返回 `unfixable_dialogue_budget`（带句数、上限、最佳轮次与 `reason`），
  **台词逐字零改动**，由纠偏要求模型删句（优先删碎句/语气填充→旁枝→保留主线）。
  W362 硬约束：重排目标镜**必须含该台词的说话人**（`asset_ids` ∪ 场次声明角色 ∪ staging
  参与者，与 `speaker_binding_warnings` 同口径），同场优先、跨场但含说话人允许并记
  `cross_scene_move`；没有任何含说话人的目标 → `reason=no_target_shot_for_speaker`，
  窗口后已无镜头 → `reason=no_target_shot_after_window`，一律不硬挪、不临时给目标镜加角色。
- **台词下限预算（W366）**：只给上限会让模型一路收敛（实测 4.0 句 / 66 字 / 0.74 字/秒，
  旧 lint 的太密/太稀两类告警 97 + 144 条说的都是这件事）。现在提示词给**区间**：
  `precheck.dialogue_floor_budget(target)` 按集时长等比——90 秒 = **6–8 句、每句 18–26 字、
  合计 108–208 字**（60 秒 = 4–5 句 / 72–139 字；120 秒 = 8–11 句；180 秒 = 12–16 句），
  与既有上限（≤8 句/90 秒、每 30 秒 ≤3 轮、每镜 ≤时长×4.5 字、时长 ±5%）同时成立；
  「少于下限即不合格，补台词但不许靠堆轮次补」写进了 SCRIPT_PROMPT，旧的「宁可少写」已删。
  新增 **L0 `g0_dialogue_floor`**（`check_after_llm` 的 raw/persisted 两视图同判）：句数或整集
  字数低于下限即拦，文案写死「现有 / 下限 / 目标区间 / 轮次上限」；纠偏走专用分支
  （补台词，不是加镜/堆轮次/把动作写成台词）。无声镜仍允许，判的是**整集总量**。
  W368 补两条执行细节：① **句数 × 字数两条轴分开计**——只补一条不算过（5 句 / 141 字
  这种「字数够、差 1 句」必须**新增一句 18–26 字**，不得把已有句子加长），纠偏里带
  「句数/字数」两轴小表；② **场次配额**（W371 新口径）：**允许 0–2 个无声场（0 句）**、
  其余场每场 1–3 句、**相邻两场不得各 ≥3 句**（例 `2,1,0,3,1`）；违规文案区分
  「无声场太多」与「相邻各 ≥3 句」两种，并写进 `risk_warn_json["text_preflight"]`。
  **W373 起句数分布违规是 L0（违规即拦）**，档位拆分见下面的 W373 段。
- **lint 口径改为整集台词密度（W368）**：旧规则（**每镜 字/镜长 ±40%**，码名 W369 已改为
  `dialogue_dense`）与 `dialogue_sparse`（每镜字数下限 + 零台词镜）**与产品预算数学上无法共存**：
  产品预算 108–208 字/90 秒 = 1.2–2.3 字/秒，而旧规则要过需 4.5×(1−40%) = **2.7 字/秒**，
  即 90 秒 ≥243 字——**243 > 208（预算上限）**，换镜数无效（字/时长是常数比）；
  「零台词镜」告警又与「允许多数镜头无声」互斥。现在两条规则统一按**整集密度**
  `1.2–2.3 字/秒 ±40%`（允许区间 **0.72–3.22 字/秒**）判：太稀 → `dialogue_sparse`、
  太密 → `dialogue_dense`，**零台词镜不再单独告警**（由整集密度负责）。
  这是把一条算不出有意义结论的规则换成能判的规则，**不是放宽阈值**。
- **场数按集时长参数化（W369）**：`precheck.scene_budget(target)`：
  **60 秒 = 4 场、90 秒 = 5 场、120 秒 = 6–7 场、180 秒 = 9–10 场**（每场约 **18 秒**），
  场数写进 SCRIPT_PROMPT 与纠偏（「本集 5 场 / 每场约 18 秒」），`scene_line_distribution`
  同时校验场数是否落在预算区间。为什么必须参数化：场数不够，句数预算就装不下——
  5 场按「每场 1–3 句、相邻不各 ≥3」最多可排 8 句、7 场 11 句（`2,1,0,3,1,2,1` 之类），
  正好覆盖 90/120 秒的预算上限；4 场则只能 6 句。
  **不改分镜/出片结构**：场数只决定剧本层场块数量，镜头仍按「每场 2 个 5–15 秒短镜、
  scene 模式合并成每场一镜」生成；5 场 × 平均 18 秒仍在 `DRAMA_SCENE_MAX_SECONDS=30`
  以内，**一场仍是一个长镜**（18 秒 < 30 秒上限），只是场间衔接点从 4 个变 5 个。
  场次配额当时保持 L1（不升 L0）：轮次闸门（L0，每 30 秒 ≤3 轮）已兜底。**W373 已升 L0**
  （只升「句数分布」那一半，见下文）——因为 W372 全季重跑里第 13/27 集就是
  「相邻两场各 2 句 → 30 秒窗口 4–5 轮」，L1 观测拦不住落库。
- **句数不足先「拆句」（W371）**：`postprocess` 在轮次重排之后、机位兜底之前做确定性拆句——
  句数低于下限、且句子里有 **同一说话人的长句（≥18 字、含 `，；、…：。！？` 可切、两侧各 ≥6 字）**时，
  把长句**按标点拆成两句**（同一个人连续说仍算 1 轮）：**句数 +1、总字数不变、说话人与轮次不变**；
  只拆到下限为止、单集最多 12 句；拆不动才回纠偏。早闸对「可拆到下限」的集**放行**（不再催模型加句，
  避免「为凑 6 句在 30 秒塞 5 轮」这种失败）。纠偏同步改成「优先拆句、不要新增句；
  新增一句只有在确认本窗口还有轮次空间时才允许」。副作用：字幕会把一句切成两条 cue（文本拼起来不变）。
  已合规输入（W370 里 ep1/ep6 那种 PASS 稿）**零变更**。
- **后处理跑到不动点 + 落库前复判（W373）**：W371 的拆句让 `postprocess.apply` 一趟不再收敛，
  而 `persist_script` 依赖「再 apply 一次等于不变」这个假设 —— 结果是**生成端判过的内容与真正写进去的
  内容不同**（W372 第 3/13/27 集：库里判 4–5 轮、页面却显示「已就绪」）。真实根因是**两处映射口径不同**：
  生成端用 `postprocess.scene_character_maps`（同一场景资产被多场复用时取**并集**），落库端手写循环是
  「后写覆盖」，13-2/13-3/13-4 共用场景资产 18/20 时会丢角色 → 落库端认为「后续镜头里没有这个说话人」
  而拒绝重排。现在：① `apply` **循环跑到内容不再变化**（趟数上限 3，未收敛写 warning 日志）；
  ② 落库端改用**同一个** `scene_character_maps`；③ `persist_script` 在**动库之前**先用最终行跑一遍
  persisted 视图 L0 闸门，与生成端记录（`result._persisted_l0_rules`）不一致就抛 → pipeline 标 `failed`，
  **绝不写比判定时刻更差的内容**（直调 persist 的测试/导入没有可比对象时跳过并记 INFO）。
- **场次配额升 L0 + 重排优先填无声场（W373）**：`g0_scene_quota` 的**句数分布**部分升 **L0**
  （无声场超过上限 / 某场 >3 句 / 相邻两场各 ≥3 句 → 拦），纠偏文案给**具体重分布方案**
  （`scene_quota_plan` 算出一版合规分布，例如「建议各场句数改成 1,1,1,1,2——把挤在相邻两场的一句
  **挪到无声场（0 句场）**」）；轮次重排也**优先把超窗台词挪进无声场**（目标镜仍须含说话人、仍有字数容量）。
  **场数不足仍是 L1**（`g0_scene_count` 观测）：W371 把配额改成「每场 1–3 句」后 3 场也装得下 8 句，
  场数不再是容量的必要条件，硬拦只会把能用的稿子判死。
- **台词上限闸门（W373）**：新增 **L0 `g0_dialogue_ceiling`**——句数 >8 或整集字数 >208（按集时长等比）
  即拦。此前超过上限只有 lint 的宽区间（0.72–3.22 字/秒）兜着（第 16 集 218 字没有任何闸门拦）。
  纠偏指向「**先并句**（同一角色相邻碎句并成一句：句数 −1、字数基本不变）再删重复信息」。
- **出图前专名查重闸门（W375）**：此前只有作品标题有同名硬信号，角色名/场景名/道具名/
  组织宗派名/功法称号名跨作品全无查重。两层（确定性、文本阶段、不碰媒体）：
  ① **本地查重（零成本）**：本项目 outline/assets 的专名与**库内其它项目**（assets 名 +
  outline 抽出的组织/功法/称号名）与 **`inspiration_items`** 的文本做归一化比对
  （归一化复用 `title_collision` 的 `title_key`：去空白标点/书名号/括号注记）；完全同名 → **warning**
  （`warnings`，不拦）；并在 **outline 生成提示词**注入「**库内已用名清单**（禁止重名）」。
  ② **检索查重（复用 originality 的搜索通道；W382 起为本地 SearXNG）**：把**每个** distinctive 专名打成一条精确
  查询（如 `“林晚” 小说 角色`、`“沈氏集团” 公司`，实测多名字打包会丢召回），候选标题/摘要做
  **逐字引用校验**（quote 必须逐字出现在候选里，防编造）。判定表：单人名命中 → **review/medium**；
  虚构专名命中 → **review/medium**；**同一作品 ≥2 个专名命中 → blocked/high**；检索失败/候选不足 →
  **unknown**（不放行、不误判成撞名）。**泛词/泛称不算专名**（便利店、办公室、旧城区天台、
  对折黑卡、陈姐、沈父、周助理…不查重、不进已用名清单）；**2 字人名是弱信号**：命中要求后接虚词/
  标点或标点隔开（「林晚晴」不算「林晚」），且全是 2 字人名时不升级 blocked。
  结构化输出写进**追加式**记录表 `drama_proper_check`（create_all；只 INSERT，无 UPDATE/DELETE；
  最新一条 = `ORDER BY id DESC`）：每条命中/告警带 `proper_collision: true` / `collision_kind`
  （`exact`）/ `matched_title`；**不把命中塞进 `error`**（`error` 只放检索失败/候选不足原因）。
  **出图前入口**：`pipeline.run_stage` 的 `assets`（定妆图）与 `shots`（分镜图）阶段开头、第一次付费出图
  之前调用 `proper_collision.ensure_proper_gate`；名称未变且 24h 内有结论（非 unknown）→ 复用不发检索；
  `settings.DRAMA_PROPER_GATE_MODE`：`off`（不跑）/`warn`（记录不拦）/`block`（**默认**：blocked 与
  unknown 抛 `ProperNameCollisionError` 拦住出图，review 只告警放行）。只读查看：
  `GET /api/drama/projects/{id}/proper-check`（最新 local/search 记录 + 合成结论）。
- **专名确定性改名脚本（W376）**：W375 闸门探测出撞名的角色/场景名后，用
  `backend/scripts/rename_drama_names.py`（默认 **dry-run**，`--apply` 才写库）把一个项目内的
  旧名确定性地替换成新名。范围白名单：`drama_projects` / `drama_assets` / `drama_asset_states` /
  `drama_episodes` / `drama_shots` / `drama_volumes` / `drama_facts` 的内容字段，以及
  `drama_content_version` 的**当前版本行**（重算 `content_hash`；历史版本行原样保留，仅审计）；
  **不动** `inspiration_items`、其它项目、`drama_generation_task` 历史日志与 `error` 诊断。
  全名 + 派生称呼（如 `林晚→林葭`、`晚晚→葭葭`）合成一个按长度降序的交替正则**单趟替换**（无级联、
  幂等）；替换前校验资产名/`fact_key` 唯一键冲突、新名不得包含旧字面量；写库单事务，写完自动复扫
  旧名残留必须为 0。保留姓氏、新名与原名等长（`林小姐/林父/老林/林叔/周助理/苏小姐` 等派生称呼与
  台词字数不受影响）。用法见脚本头注释；W376 的选定名与证据见 `verify/w376/report.md`。
- **镜头语言默认走项目 LLM（W377）**：新增 `DRAMA_SHOT_LANGUAGE_PROVIDER` 设置项（`llm` **默认** /
  `libtv` 显式 opt-in；设置页「AI漫剧」可改，`.env` 可覆盖）。`llm` 通道走 `ai.factory.get_llm()` +
  `llm_budget.chat_structured_for_stage`（模型跟当前激活 LLM、与剧本同模型），要求输出
  `{"rows":[...]}`，每行字段与 GVLM 行一致（plotDescription/shotSize/durationSeconds/
  characterAction/emotion/lightingAndAtmosphere/audioEffects/dialogue/staging/eyeline）；
  输出后**复用** `normalize_libtv_rows`、真实资产 id 校验、缓存与降级路径。畸形时用**同一个 LLM**
  做一次「只修格式、不改剧情」的重试（不再调 LibTV CVLM）；仍不可用才降级 legacy，并把可读原因写进
  `risk_warn_json.degraded.shot_language.reason`（区分未启用 / libtv 未就绪 / llm 调用失败）。
  记账：`llm` 按现有 CNY 口径记 `drama_usage`（stage=shot_language，受预算检查与 LLM 限流约束）；
  `libtv` 真被调用时把 `taskInfo.credits`（缺失时按 `shot_language_credits_per_call_by_model` 估算、
  标 `estimated`）写入 `drama_usage.credits`。缓存指纹 `_request_hash` 加入 **provider + 实际模型名**，
  切通道后旧 GVLM 缓存不复活；已有 22 集 GVLM 落库结果不覆盖（A/B 对照组）。A/B 数据、切换与回滚见
  `verify/w377/report.md`。
- **漫剧起名阶段接入（W399）**：新漫剧项目创建时从灵感 `name_slots_json` 复制一份槽位快照到
  `drama_projects.name_slots_json`（旧项目/旧灵感 NULL → 仍走 LLM 自造名的旧行为，不追溯）。
  `names` **不加入** `season_text.PHASES`、不改旧任务游标；在 `outline` 入口幂等调用
  `ensure_names`：有 slots 且台账缺名时用 `services/naming` 确定性生成推荐名并写入
  `name_ledger`（`owner_type='drama'`，seed 由 `owner|slot|batch|naming_version|stage_version`
  派生），默认自动采用（`locked=false`），不覆盖已锁定/已选名，生成失败不阻塞后续阶段。
  `NAMING_ENABLED`（设置页「AI漫剧」，默认 true）只关闭新生成，不关闭残留占位符拦截。
  占位符（`{{P1}}` 等）在进入 LLM 前按台账名单趟渲染；大纲/卷纲/集纲/分集剧本 prompt 注入
  「可用名清单」（只许用清单名、不得自造专名）；outline 落库时把命中的资产写入
  `profile_json.name_slot`。显式跳过起名（`names_skipped=true`）时仍走旧行为并在进入 LLM 前
  清掉占位符。前端项目级接口（不动 `/api/naming/*`）：
  `GET /api/drama/projects/{id}/names`、`GET .../names/candidates?slot=&batch=&count=`、
  `POST .../names/{slot}/select`、`POST .../names/{slot}/lock`、`POST .../names/skip`。
  改名（非首次起名）bump `names_version`、更新绑定该槽位的资产名与 `asset_profile` 内容版本
  hash、经 `content_invalidation` 的 `asset_profile` 路径产生 pending 失效并返回受影响集；
  **不自动替换已生成的分集剧本/分镜/台词**（`rename_names.py` 仍是离线确定性脚本，不触发失效）。
  服务端在分集剧本内容提交/回滚（`PATCH /api/drama/content/episode_script/...`）、分镜提交
  （`PATCH /episodes/{ep}/shots`）、合成提交（`stage/compose` 与 compose 服务入口）、成片下载
  （`download-ticket`/`download`）扫描残留 `{{...}}` 并返回 `PLACEHOLDER_RESIDUE` 阻断
  （`NAMING_ENABLED=false` 同样阻断）。
  项目源字段编辑（`PATCH /api/drama/projects/{id}`，W410）在 `name_slots_json` 非 NULL 时对
  改动后的整体项目文本视图做 L0 占位符校验：非法语法、引用未声明槽位、title 含占位符/书名号等
  返回 422 `PLACEHOLDER_INVALID`（`detail.errors` 逐条含字段+占位符+修正建议），坏数据不落库、
  未引用槽位不裁剪（项目槽位仍与台账绑定）；旧项目（`name_slots_json` 为 NULL）不校验、保持旧行为；
  `protagonist_json`/`script_source_text` 当前不经该接口编辑，但纳入整体校验视图。
  契约与未决项见 `verify/drama-names/report.md`。
- **lint 码改名（W369）**：原「时长不符」码改为 **`dialogue_dense`**（语义已变成「太密」，
  旧名误导），**不做双码并存**：后端、测试、README 一次性改名，全仓 grep 旧名 **0 处**；
  前端当前没有按 lint code 聚合的地方（已 grep 确认）。历史 `risk_warn_json.text_lint`
  里的旧码保持原样（历史记录不重写，新代码不再产出旧码）。
- **全季文本：单集失败不终止整季（W343）**：`season_text` 里**集级**（script/shots）失败只把该集标为
  `status=failed` + `error`（游标记 `failed_episodes`），其余集继续生成；整季任务置 `blocked`
  （`SeasonTextPartial`，可续跑）。非集级（outline/卷纲/集纲）失败仍整季 `failed`，预算耗尽仍暂停。
  续跑入口：`POST /api/drama/projects/{id}/season-text/resume-failed`（活跃失败集 → 复用同一任务从
  失败集开始，已完成集不重复调用；无失败集 409 `NO_FAILED_EPISODES`、无任务 404）。原有
  `POST /projects/{id}/season-text`（`mode=resume`）同样可从 failed/blocked 任务续跑。
- **分页与阶段错误码（W324）**：列表接口的 `page_size`（projects/tasks，上限 100）与
  `limit`（episodes 上限 200、authorizations 上限 200）**超上限静默截断**并在响应回显实际值，
  不再 422；`<=0`/非数字仍然是 422。阶段前置条件失败统一返回
  `detail={"code": "STAGE_PREREQUISITE_MISSING", "detail": "<原中文文案>"}`（`未知阶段` 仍是参数错误、裸文案）。
- **删除项目的级联（W241）**：`DELETE /api/drama/projects/{id}` 显式删除项目拥有的全部从属表
  （SQLite 未开 FK，DDL 的 `ON DELETE CASCADE` 不生效）：`drama_episodes / drama_volumes /
  drama_shots / drama_assets / drama_asset_states / drama_shot_candidates / drama_facts /
  drama_fact_usage / drama_generation_task / drama_queue_items / drama_content_version /
  drama_content_invalidation`。`drama_asset_states` 无 `drama_id`，按「本项目资产 id」在删资产前删；
  内容版本/失效表按 `drama_id` 直删（表未建时跳过）。**`drama_usage` 保留**——它是费用账本，
  删项目不抹掉已发生的花费记录（项目行删除后这些行按 `drama_id` 留存，接口不可达）。
  分镜整批重建（剧本重生成 / `PATCH /episodes/{ep}/shots`）同样会清掉旧镜的候选图行与
  `shot_prompts` 内容版本，避免 SQLite 自增 id 复用后新镜看到旧镜数据。
- **预算熔断**：每次模型调用写 `drama_usage` 明细并同事务累加 `spent_cny`；
  超 `budget_cny`（默认 8.0）任务置 `blocked`，`POST /api/drama/projects/{id}/unblock` 前需先调大预算。
- **分镜 HITL**：`PATCH /api/drama/episodes/{ep_id}/shots` 乐观锁（`shots_version`），
  改动镜的图/音置 `stale`，重跑只补 stale/failed、ready 跳过。
- **媒体访问**：分镜图/配音/视频/定妆图走 `GET /api/drama/shots/{id}/{image|audio|video}`、
  `GET /api/drama/assets/{id}/image`，多状态资产另走
  `GET /api/drama/assets/{id}/states/{state_id}/image`（W242：只读该 `state_key` 的当前版本图；
  跨资产 404 `ASSET_STATE_NOT_FOUND`，无图 404 `ASSET_STATE_IMAGE_MISSING`，在途生成 404
  `IMAGE_PENDING`；有 `image_key` 时走与资产级一致的归档回源/预签名，不暴露路径与 key）；owner/admin 校验（shot→episode→project→owner），
  本地文件 `FileResponse`，对象存储 key 或视频厂商 URL 走 302 直链，未生成/不存在 404，
  `Content-Disposition` 带可读中文名（如「分镜2.png」「剧名_第2镜.mp4」）。
- **成片下载（W91/W95）**：`POST /api/drama/episodes/{ep_id}/download-ticket?variant=storyboard|full`
  换 60 秒票据，`GET /api/drama/episodes/{ep_id}/download?variant=&ticket=` 用 ticket 或 Bearer
  二选一鉴权。成片已归档时 **302 跳到 COS 预签名直链**（60 秒有效、`attachment` 附件头、
  可读中文名「第N集_完整版.mp4」），浏览器直连对象存储下载，带进度/可续传；本地存储后端、
  对象未归档或预签名为空时回退 `FileResponse` 本地流式，本地副本已清理则回源缓存。
- **镜头语言（W86）**：`DRAMA_SHOT_MODE=scene` 下一场一镜到底。剧本阶段主 LLM 产出短镜
  `shotSize/characterAction/sceneTags/lightingAndAtmosphere/audioEffects` 作导演素材；默认整集
  调一次 LibTV `GVLM 3.1`（`node create -t script --run`）做导演增强，畸形时最多一次
  `CVLM 5.5` 修复。`services/drama/shot_language.py` 用确定性规则把短镜压成「一条景别路线 +
  至多 2–3 个动作节拍 + 唯一主运镜 + 一个光线基调 + 稀疏音效 cue」：固定表演场（如皇帝端坐）
  保持固定中景/static，需要建立空间的场才允许连续推近，禁止机械「全景→中景→近景」和跳切/反打。
  编译结果落 `drama_shots.shotSize/characterAction/sceneTags/lightingAndAtmosphere/audioEffects/
  shot_language_json`（含原始 rows、normalized、source、requestHash），`video.py`/`shots.py`
  只消费编译结果；旧数据无字段时走 `build_legacy_language()` 回退句。GVLM 超时/畸形/未配置
  一律降级主剧本，不阻断整集；同一 requestHash 重试优先复用已存结果。
- **站位与视线（W123，角色朝向修复）**：只保留**一张清晰人脸**（防角色复制约束不变），但这张脸
  必须朝交流对象而不是观众。`shot_language.classify_scene()` 由画面角色数 + 非零 speaker 数确定性
  分出 `dialogue/monologue/action/narration`；`compile_staging()/compile_eyeline()` 给默认契约——
  对话场焦点 `right_middle/朝左`、对象 `left_foreground/虚化肩背`（或画外声音），说话焦点面部
  相对镜头光轴 **20–45°（默认 35°）**、`cameraContact=forbidden`（严禁直视镜头/对观众口播）、
  `mouthVisibility=unobstructed`；单人独白看向动作目标或画外点、不虚构第二人；纯旁白不要求口型。
  契约落 `drama_shots.staging` / `drama_shots.eyeline`（JSON 投影，与
  `shot_language_json.normalized` 同源；旧库启动自动 `ALTER TABLE` 加列，老行读回 `{}` 并由编译器
  补默认值，**不迁移、不自动重跑旧产物**）。首帧 prompt 追加「定妆图仅提供五官/发型/服装/身份参考，
  不继承其正面站姿、视线方向和镜头关系」；`单清晰脸防复制` 句按场景分档，不再输出「其他在场人物
  一律虚化/只留背影」。参考图顺序在对话场改为「焦点角色 > 主场景 > 兼容的上一镜 > 道具」，
  非焦点角色的正面定妆图不进参考图；上一镜仅在同一场号、同一焦点、双方左右位置一致时才续用。
  对话场的「禁止反打」改写为可执行正句（同一机位保持相对站位、不切镜/不反打/不交换站位）。
  `PROMPT_VERSION=w122-facing-1` 使旧导演缓存自然失效；`staging/eyeline` 经
  `GET /episodes/{ep}` 的 shots 与 `PATCH` 透出（改动即让该镜图/视频 stale，音频不受影响）。
- **朝向轻量松绑 + ModelCapabilityProfile（W128）**：`cameraContact` 不再是固定洗回值，而是
  `forbidden/intent_pov/intent_fourth_wall/hitl_override` 四态推导结果——先解析视线目标与
  `cameraPerspective`（observer/character_pov/audience），再决定是否接触镜头。禁止接触时说话焦点
  仍 20–45°；POV / 第四墙 / 人工保留用 0–15°，`direction=camera`。编译优先级：
  HITL(`contactSource=hitl`) > 结构完整的 intent_pov/fourth_wall > 显式 forbidden > 推导 > 默认。
  LLM/GVLM 写 `hitl_override` 但来源不是 hitl 会被忽略；HITL 改对象导致 POV 目标失效时保留人工
  接触并降为 audience 表达（写 warning），不偷偷改回 forbidden。`compile_blocking()` 统一编译
  staging+eyeline；`validate_blocking()` 按四分支校验；`render_blocking_parts()` 用
  `allowedRangeDegrees`。首帧/视频/台词重试共用同一份 eyeline（重试只读已落库契约，不再重新推导）。
- **视频模型能力档案（W128）**：新增 `services/drama/model_capabilities.py`，不可变
  `ModelCapabilityProfile` 承接「单清晰脸、剔除非焦点正面定妆图、单场不切机位/不反打、动作节拍
  上限、参考图上限」等模型短板补丁：`happywan_v1`（LibTV 且 model 含 happywan）与
  `conservative_v1`（未识别 provider/model 的默认保守档，永不删除）。动作上限
  `min(max_action_beats, max(1,时长//seconds_per_action))`，台词密（≥40 字或 ≥2 句）再压到
  `dialogue_action_cap`。Profile id/version 纳入 `requestHash`（切档不复活旧导演缓存），并把
  `capability{profileId,provider,model,version,ruleHits}` 写进 `shot_language_json`；不新增 DB 列。
- **构图池与轴线（W128）**：6 套安全构图模板（右/左过肩、右/左画外侧身、右/左纵深对象）作为
  缺省与跨场去重模板：HITL 构图永不轮换；导演漏填时沿用同空间上一场轴线；只有同一项目、同一有序
  角色组、同一空间内连续 3 个不同场同 `compositionKey` 时才允许换到另一侧，且不得造成同场/拆段
  左右交换（否则放弃并记 `axis_preserved`）。通用禁词只保留物理防崩坏项（人物复制/越轴/换装等），
  不再把「希区柯克变焦」一类美学选择当禁词。
- **构图风险观测（W128）**：`risk.py` 新增 `compositionKey` 与 `composition_unique_ratio`、
  `composition_max_run`（同场拆段只算一次）、`over_shoulder_ratio`、`camera_contact_ratio` +
  四态 counts、`axis_override_count`、`composition_missing`。沿用整卷/整项目聚合与 n<8 样本不足
  口径，**只观测不设阈值**。
- **Prompt 轻量规则（W131）**：① 视频 prompt 中 `scene_desc` 只作画面信息——拼接时会先做
  **中性化副本**（去掉中英文引号 `“”‘’「」『』"'`、把 `：/:` 换成逗号，不修改数据库原文），并追加
  「台词只以台词时间轴为准，其余描述文字仅为画面信息，禁止朗读」；同时补「同一拍只安排一人说话，
  另一人只给身体反应；打断/齐声仅在台词时间轴明确标注时例外」，且要求台词逐字念读、不得增删改数值
  （仅 prompt 约束，**不做 L0 拦截**，场级双人长镜天然多说话人）。② 资产参考图（角色/道具定妆图）
  在「外观、服装以参考图为准」旁补「只取长相/发型/服装/材质（道具取造型/材质/细节），不复制参考图
  的站姿、手势、摆放、机位、景别与背景」；**前镜参考图不受此约束**（空间轴线连贯用）。③ 剧本 prompt
  增加收窄版专名与数值规则：台词避免数字+计量单位、长编号、生僻/方言专名、英文缩写，改用口语量级；
  但保留人物称呼、剧情序数（如「第七次了」）与关键金额（如「三百八十六块」），不搞一刀切。
- **场景文字约束（W221）**：分镜 `image_prompt` 的构图段不再要求「不加文字与标注」，改为
  「允许场景中本就存在的招牌、门牌、价目表、标语等真实文字元素，但不要出现清晰可读、内容错误的
  伪造文字；不要水印、logo、字幕、UI 浮层」。街景/店铺/牌匾场景强禁文字会让模型把招牌糊成色块，
  反而制造「假文字」缺陷；其它约束（单焦点、防角色复制、参考图分工）不变。
- **六句分镜图 prompt（W229）**：`shots.build_image_prompt` 从「10+ 个标签段、521–666 字」改为
  **一段六句**（画风 → 本镜可见瞬间 → 空间与场景 → 角色 → 景别与构图 → 防崩坏），删掉
  `空间限制` / `可复用位置` / `场景类型提示` / `情绪：` 形容词 / `镜头：` 运镜段（`CAMERA_MAP`
  只留给视频侧）；`scene_desc` 只取画内子句（画外/另一端/传来/回忆丢弃）并截断，视频 prompt 不变。
  ① **参考图分工**：每张图带图号与用途（图1=角色、图2=场景锁空间、图3=道具、图N=上一镜），
  图号由**实际发出的参考图清单**生成（`ref_manifest_json[].prompt_index`，上限裁剪后跟着实际清单走），
  模板不硬编码；参考图顺序改为 「角色 → 场景 → 道具 → 上一镜」（道具先于链式尾帧，避免场景图被挤掉）。
  ② **景别锚点**：`prompts.SHOT_SIZE_ANCHORS` 把「中景」展开成「裁切线 + 人物占高 + 机位」，
  `shot_size` 为空时退回纯景别词。③ **情绪可见体征**：`EMOTION_VISIBLE_MAP` 把「情绪：愤怒」
  换成眉/眼/下颌/肩背的可见状态（`lines.emotion` 值不变，仍喂 TTS）。④ 场景锁定句
  「背景以图N为准，不得用其它参考图的背景替换」堵住「拿定妆图背景当场景」。⑤ 长度超目标时
  按级收紧可选描述（可见瞬间/场景文字锚/光线），mandated 句不动；离线契约断言
  `shots.assert_image_prompt_contract()`（长度、图号数==清单张数、景别锚点、旧段禁用）只用于
  测试/报告，不参与生成路径。⑥ `PROMPT_VERSION=w229-sixline-1`（旧导演缓存自然失效），
  首帧生成写 `drama_shots.image_prompt_version`（旧行 NULL，不回填）。
- **场景数据闸门（W229）**：`DRAMA_SCENE_GATE_MODE=off|warn|block`，**默认 off**（灰度开关需报批）。
  `shots.generate_shot_image` 在付费提交之前、整集批量生成在批前逐镜各判一次
  （`services/drama/scene_gate.py`），结果写 `image_qa_json.scene_gate`（不新增表）：
  **L0（block 模式阻断）**＝`scene_asset_id` 为空/指向非场景卡/该卡没有 ready 场景图、参考图里出现
  ≥2 个不同场景资产（跨空间同镜）、参考图资产 status 不在 ready/imaged；**L1（任何模式都不拦）**＝
  `scene_desc` 提到另一个已登记场景名、`asset_ids` 含不在本场 characters 的角色（画外角色进参考图）、
  画外表述（画外/声音/传来/回忆）、参考图超上限被裁剪。`warn` 只记录不改出图流程，`off` 不判不写。
- **剧本侧同口径约束（W229）**：`SCRIPT_PROMPT` 新增三条硬约束——一镜只写一个空间（跨空间必须拆镜）、
  画外角色/地点不得写进 `asset_ids`（只能以「画外音/声音传来」表述）、`scene_desc` 提到的场景必须就是
  `scene_asset_id` 那个。数据缺口修复脚本（78/79 镜错绑 32 破屋小院）：
  `/opt/audio-book/verify/w229/fix_shot78_scene.py`，默认 dry-run，`--apply` 才写库。
- **资产字段化编辑（W231）**：`GET/PATCH /api/drama/content/asset_profile|asset_state/{id}` 的 JSON 块是
  **整块替换**（`profile`/`desc`/`overrides` 未提交的用户键即丢失），列字段（`name/role_type/gender/voice`）
  与 `asset_state.label/locked_prompt` 才按提交写。W231 补三条防御：① 写业务表前检查
  「`desc.locked_prompt` / `locked_prompt` 当前非空、提交为空/缺失」→ **422**（`CONTENT_INVALID`，
  错误信息点名缺哪个键）；② `_sources`/`_locked_by_user` 等技术键由服务端沿用旧值（前端隐藏也不丢），
  用户改过的键自动追加进 `_locked_by_user`；③ `asset_profile`/`asset_state` 的 GET content 改取
  **业务表当前真值**（版本/ETag 仍来自版本行），避免「某次保存没带 voice，GET 就再也不显示 voice」。
  字段清单与前端表单建议见 `/opt/audio-book/verify/w231/asset-field-schema.md`。
- **单目标/单状态出图（W231）**：`POST /api/drama/assets/{id}/regenerate-image` 仍是**资产级**（目标
  default 状态；已有图则推进 v(n+1)，旧图不覆盖），但**不再拒绝 prop**（旧代码 422「道具不出定妆图」
  与 `assets._IMAGE_KINDS` 不一致，属缺陷已修）。新增
  `POST /api/drama/assets/{id}/states/{state_id}/regenerate-image`：只对该 `state_key` 的当前版本出图，
  其它状态与资产级字段不碰；新版本落盘后旧版本文件/行保留，**失败时本次新开的空版本被撤销，
  原图不变**；非 default 状态失败不改资产整体 `status`（default 形态失败仍标 `failed` 供页面提示重试）。
  返回三态：`accepted`（已受理）/ `running`（已在进行中，未重复排任务，防重复扣费）/
  4xx+`code` 拒绝（`ASSET_STATE_NOT_FOUND` / `IMAGE_PROVIDER_MISSING` /
  `IMAGE_COST_UNKNOWN` / `BUDGET_EXCEEDED`）；去重靠进程内在途集合 + 数据库 pending 宽限（10 分钟）。
  记账与批量出图口径不变（`generation_accounting`，attempt 按 `asset_state` 记）。
- **质检「始终检测、只记录不重跑」（W234）**：`DRAMA_SCENE_GATE_MODE` 的 `off` 不再等于「不检测」——
  `off/warn/block` **三种模式都做本地检测并写入** `drama_shots.image_qa_json.scene_gate`
  （`mode`、命中规则 `rule`、级别 `kind=L0/L1`、原因 `msg`、检测时间 `at`、当时
  `image_prompt_version`、异常时的 `error`），单镜与整集批量都在付费前判一次；差异只在
  「是否影响流程」：`off` 完全不拦、`warn` 只多打一条 warning 日志、`block` 拦 L0。检测自身异常
  只记 `error`，绝不影响出图。默认值仍为 `off`。
- **质检结果与人工稿透出（W234）**：`GET /api/drama/episodes/{ep_id}` 的每个 shot 新增只读
  `image_qa`（解析后的 `image-qa/v1` + `scene_gate`）、`image_prompt_version`、
  `image_prompt_override`、`image_prompt_effective`（有 override 用 override，否则 AI 稿）。
  另新增 `GET /api/drama/episodes/{ep_id}/qa-summary`：每镜 `shot_id/idx/status/issues`
  （分类 `scene_gate_L0 / scene_gate_L1 / image_qa_warn / image_qa_fail`，字段沿用现有
  `rule/kind/msg` 与 `code/severity/detail`）+ 本集计数（`total_shots/shots_with_issues/各分类数`），
  供页面做「只看有问题的镜」筛选；纯只读，不触发检测或生成。
- **人工提示词 override（W234）**：`PUT /api/drama/shots/{shot_id}/prompt-override`
  （body `image_prompt` / `video_prompt` / `edit_note` / `expected_version`）只写该镜的
  `image_prompt_override` / `video_prompt_override`：未传字段保持、空串=清除回到 AI 稿；
  ready 的图/视频按契约 A.3-3 置 `stale`（不删产物），并落一条 `shot_prompts` 内容版本
  （`source=human`，内容=生效稿，可选 `expected_version` 并发校验）；**不触发任何自动重跑**，
  不影响其它镜，override 只在该镜下次生成时生效。
- **LibTV CLI 通道（参考图一致性，W71）**：`DRAMA_IMAGE_PROVIDER=libtv` 时漫剧分镜图/定妆图
  改走本地 `libtv` CLI 画布（`LIBTV_CLI_PATH`，默认 `/root/.libtv/libtv`）：
  `upload` 参考图 → `node create -t image --left ... --run`（同步到终态）→ `download` 取回；
  `supports_ref_images()=True` / `ref_image_channel()="libtv"`，参考图按目标画幅等比缩放+深色留白
  `#141619` 后上传。每个 drama 项目首次使用时自动 `project create` 画布并把 UUID 回写
  `drama_projects.libtv_project_uuid`（并发加锁 + 只填空字段，幂等）。CLI 参数全部用参数列表
  （不拼 shell），单图 300s、单视频 4200s 超时并 kill 进程组；`download` 按会员态断言
  `--watermark`；LibTV 消耗站内积分：成本账记 `libtv:<模型名>` 并写
  `drama_usage.credits`，汇率未配置时 CNY 记 0 且 `cny_unknown=1`。
  视频（W72 重构）：`DRAMA_VIDEO_PROVIDER=libtv` 时 `submit` **只建节点不 run**（不产生费用），
  把画布 UUID + 节点名 + 创建时间持久化到 `drama_shots.video_task_id`；随后后台对已建节点执行
  `node <名> --run`（CLI 自身阻塞轮询，提交后立刻把 taskInfo status=1 写回画布）。`poll` 只查
  `libtv node <名>` 读 `taskInfo.status`（0/1 渲染、2 成功、3/4 失败/超时），不读进程内存；
  **服务重启后从画布恢复，只有节点真不存在才 gone**；触发前先查 taskInfo，已触发绝不重复 run，
  避免同一段视频付两次钱。`download` 走 `libtv download -n <名>`。
  视频阶段启动前会先跑一次 `libtv account info` 登录探针（`status` 只读本地凭据，假阳性），
  token 失效时快速失败，不白烧额度。开发调试期默认最低画质：图片 `quality=1K`、
  视频 `resolution=480P`（`LIBTV_IMAGE_QUALITY` / `LIBTV_VIDEO_RESOLUTION`，可随时调高）。
  封面无 drama 上下文，仍走激活的 HTTP 图片厂商。
- **设置**：「AI漫剧」分组 `DRAMA_*` 与 `LIBTV_*`；「模型配置」分组 `ACTIVE_VIDEO_PROVIDER/MODEL`。

## 灵感（每日选题情报）

每天从公开网络信号（RSS / HTML 榜单 / 搜索 API）自动提炼**结构化选题卡**（W248 起默认
每轮 1–3 条，`INSPIRATION_ITEMS_PER_RUN=3`；同轮每个一级题材、每个故事引擎最多 1 条），
含公共选题字段 + 可执行的小说 payload 与漫剧 payload，支持一键创建小说项目或漫剧草稿。

### 选格驱动生成（W327）

W248 起生成侧已经只接收「需求格画像」（无书名/简介），但格子本身由当天榜单信号聚合，
路径上仍是「看榜单什么火 → 提炼个类似的」。W327 改成 **先选需求空槽、再顺着空槽造原创前提**
（`backend/app/services/inspiration/cells_target.py`）：

- 生成前先读需求地图（与 `GET /api/demand-map` 同一套计算，不另写统计），按三信号筛候选格：
  **有人在看**＝`samples ≥ 5` 或 `heat_median` 非空；**新货少**＝`new_faces` 严格低于同 form
  中位数；**不是红海**＝`turnover_top_n` 不高于同 form 中位数（高于中位数但 `new_faces` 也低时
  视为「老货轮换、新货进不来」，仍算缺口）；
- 中位数**只在同 form 内**、`samples ≥ 3` 且该指标非 null 的格子间计算；可比格子 < 3 个则该
  form 整体排除。任一指标 `null` 一律判「样本不足」排除，**不用 0 或估算替代**；`未归类` 格子
  （taxonomy 没对齐的残余桶）既不入选、也不参与中位数；
- 命中候选 → 生成侧**完全不读榜单条目内容**（跳过 tagging / score 两次 LLM 调用），提示词里
  只有形态、题材 L1/L2、三信号数值、同 form 中位数，以及**按该格实际数值生成的反证条件**；
  并要求「不得提及、复述、影射任何已有作品」，`recommended_type` 与形态一致（漫剧/短剧→drama、
  小说→novel）；
- 没有候选 → 退回原有画像路径，并在 `inspiration_runs.query_plan_json` 记
  `target_source="fallback"`（有候选记 `"cells"`，同时写 `target_cells` 快照），运行详情可核对；
  两条路径的阶段序列一致（tagging/score 在格子路径记「跳过」），`stage_timings_json` 仍是
  六个阶段键；
- 每条的 `inspiration_items.demand_cell_id`：格子路径写 `form|l1|l2` 稳定 id（如
  `manju|言情`，截断 32 字符），画像路径仍是既有的 `c_<hash>`；
- 格子路径**不产生来源证据行**（`inspiration_item_sources` 为空）：选题不是从某条作品提炼来的，
  没有可引用的原始条目，这也是本改造的原创性收益。

### 反同质化：选格冷却 + 母题闸门（W441）

12-27 用户反馈「最近生成的灵感非常糟糕」的根因是**选格连庄**：12-20 起每天目标格都落在
`manju|L2 主题|都市`/悬疑，而格子驱动路径没有画像路径那套「近 7 天同题材 ≥2 条降备选」的配额；
跨天去重（`dedupe.find_cross_day_duplicate`）只比 theme/logline 文本相似度与要素**字面**重合，
换措辞就漏；`DISTILL_PROMPT` 又从不告诉模型近 7 天已经产出过什么，模型反复复用它对「都市异能」
的默认套路（偏门感知查旧案 + 拆迁黑幕 + 听证会收尾）。结果 #39–#44 六条同一母题、全 male、全竖屏漫剧。
W441 加了三道约束（确定性部分在 `services/inspiration/diversity.py`）：

- **选格冷却（两条路径统一）**：同一 `genre_major` 近 7 天已有 2 条、或同一目标格 7 天内出现过
  → 该格不入选（`select_from_map(..., excluded_cells=, genre_counts=)`，`select_target_cells`
  从 `recent_items` 自动取）；**冷却永不放宽**。候选不足时按 `RELAX_LEVELS=(0,1,2)` 逐级放宽
  **选格条件**（1：连带放宽「新货少」；2：再放宽「不是红海」），未归类 / 缺数据 / 同形态中位数
  不可得 / 没人在看四类**永不入选**；全部格被冷却 → `fallback_reason` 说明并回退画像路径，
  宁少出也不靠同一格硬凑。`query_plan_json` 增记 `relax_level` 与 `cooled_cells`；
- **反重复清单注入**：近 7 天条目的「标题 + 卖点 + 主角职业 + 能力来源 + 反派结构 + 收尾」
  （W444 起最多 **8 条**、每段截断 **24 字**、标题 20 字、收尾只取主题尾 160 字，
  原为 12 条 × 32 字；12-27 那次 distill 的输入约 7100 token，这份清单占约 2800 字）
  渲染成「已用过、禁止重复」段（`diversity.render_used_block`）
  写进 `DISTILL_PROMPT`，并把「5 项里至少 4 项与清单每条都不同、同套路换说法也算相同」写进
  第 13 条硬性要求；画像路径与格子路径**都注入**，`PROMPT_VERSION` 递增为 `inspire-v3`；
- **落库前闸门**（`pipeline._check_card`，既有三通道之后再加两道）：
  1) **母题指纹**：把卡拆成「主角职业 / 能力来源 / 反派结构 / 核心冲突 / 结局走向」5 维按关键词
     归类；W444 校准后**同类维度 ≥2 且必须含「主角职业/能力来源」之一**才判同一母题
     （只撞反派/冲突/结局这类通用桶一律不硬拒，交语义闸门；理由见下节）；判不出的维度不算同类；
  2) **语义闸门**：`INSPIRATION_MOTIF_LLM_GATE`（默认开）时再花一次轻量 fast 档判定
     （`use_fast_model=True`、temperature 0、**W444 起 max_tokens 2000，截断时升档 4000 重试一次**），
     确定性指纹已命中时**不调**；判定异常/不可用**一律放行**（fail-open），不把当日生成卡死在
     去重服务上（注意：旧的 300 token 在本机 `group/book` 上被 reasoning 吃满，实测每次判定都
     截断 → 闸门一直静默 fail-open，等于没开，见 W444 一节）；
  撞车 → 带「撞车维度 + 至少换掉 2 项」的纠正段**重写一次**，仍撞 → **拒收：不落库**
  （与三通道「落 `duplicate_of_id`」口径不同；日志 `[distill] 可见 N 条（… 题材/母题拒收 M 条…）`
  留痕，运行详情可核对）；
- **一轮内多样性**：同一 `genre_major` 一轮只留 1 条（硬拒）；同受众**优先唯一**，候选耗尽再补齐
  并写日志（硬卡会让男频候选池一轮只剩 1 条）；「7 天内同一题材 ≤2 条」由选格配额与落库前配额
  双重保证。
- **「重新生成」豁免（W442）**：`POST /api/inspirations/{id}/regenerate` 是用户主动重抽，
  **豁免**「7 天内同一题材 ≤2 条」与目标格冷却（选格 `exempt_cooling=True` 且原条目目标格排在
  候选首位；画像路径不把原题材降备选、并把原题材排前面），否则按钮会被配额直接拒收报错；
  反重复清单仍注入（被重抽的那条从清单里剔除，替换品不该被自己挡住）、三通道/母题指纹/语义闸门
  照旧生效，所以重抽出来还是「同类但不同故事」。运行详情 `query_plan_json` 记
  `regen_exempt=true`（附 `regen_preferred_cell` / `regen_exempt_cells`）；自动日更路径不受影响。

### 误杀校准 / 截断升档 / 「无新增不算失败」（W444）

W441/W442 上线的次日（12-27 05:00 自动运行 `run_20261227050011_783e3b`）**0 条产出、耗时 31 分钟**，
并记了 1 次连续失败（再失败一次就熔断 2 天）。三处根因与修法：

- **母题指纹误杀（主因）**：3 张新卡（《休书破口处的反击》《陪跑三年，我自己上场》
  《婚宴配方被抢后我一口尝出伪劣》）被确定性指纹拒收。事后核对生产 44 条的指纹：它们与旧条目
  同类的维度**只有反派结构/核心冲突/结局走向**（多为 2 维、最多 3 维），从未撞主角职业或能力
  来源——这三个维度是粗粒度通用桶（机构组织 / 旧案真相 / 公开清算在 44 条里各出现十几次），
  跨题材必然撞。校准后 `is_same_motif` 改为 **同类维度 ≥2 且至少一维属
  `MOTIF_CORE_DIMENSIONS=("role","ability")`**（即「破局方式」必须同类）；只撞通用桶一律不硬拒，
  交给语义闸门。"≥3 维但无 role/ability" 的口径被否掉，因为休书↔夜间抢修工正好 3 维仍会误杀，
  而 4 维无核心在 5 维体系里不可能出现（等于空条件）。回归锚点：3 张误杀卡必须放行、
  #39–#44 仍被拦（`tests/test_inspiration_w444.py` 里硬编码了生产 44 条的真实指纹）；
- **语义闸门实测一直没生效**：闸门原 `max_tokens=300`，本机 `group/book` 会把输出预算全给
  reasoning（实测 `finish_reason=length tok_c=300 resp_chars=0`），每次判定都抛
  `LLMTruncatedError`，而闸门「异常即放行」⇒ fail-open 静默通过。现在 2000 起判、**截断升档
  4000 重试一次**；prompt 也收紧为「破局方式实质相同 **且** 压迫方/核心冲突实质相同」两条同时
  满足，并写入反例（检修工 vs 被休的商户女）与「通用收尾仪式不算」。9 次真实 fast 档判定回放
  见交付报告（#39–#44 中 5 条判 same、1 条判不同但确定性层已拦，3 个负对照全部判不同）；
- **截断 + 单条占位符错误**：`DistilledInspiration` 的 `max_tokens` 6000→10000→**16000**
  （W459：W452 加 `story_arc` 后输出变大，2027-01-02 实测 14000 仍截断），截断重试
  **升档到 24000**（同值重发只会再截断一次），内容校验失败才追加纠正段且不改预算；反重复清单
  瘦身（见 W441 一节）。正文引用了未在 `name_slots` 声明的槽位（如 `{{WORK1}}`）**不再整条丢弃**：
  当唯一错误就是这一类时自动补一个契约合法的中性槽（kind 取前缀、`P1`→`protagonist`、
  `P≥2`→`supporting`、gender/era 留空），真规格错（role 非法、kind 与前缀不符、`{{p1}}` 语法错、
  title 违规）仍抛 `PlaceholderRuleError` 走纠正重试；
- **「今日没有可出的新题材」≠ 失败**：「0 条通过且没有 LLM/系统错误」（候选全部被冷却/跨天去重/
  母题拒收）记 `status="skipped"`、`stage="skipped"`、progress=100，`error` 存一句缘由，
  日志 `[skipped]`；**不计连续失败、不告警、不熔断**，页面运行记录显示「无新增」、详情弹窗有
  「今日无新增选题（不是故障）」提示。LLM/系统异常照旧记 `failed` 并计数。`skipped` 与 `failed`
  一样占当天 `run_date` 坑位（`ux_inspiration_runs_auto_date` 未改动，唯一键仍只按
  `run_date + trigger∈{auto,auto_catchup}`），所以当天不会为「无新增」再自动补跑。

### 内容规范与质量审校（W452）

12-27 用户反馈「灵感很糟糕」的根因不只是选格/重复，而是**生成侧没有内容规范**：模板句式
（theme 以「被」开头、identity `{{P1}}——`、hook「前3秒」）、正文是梗概没场景对白、占位符
25–44 个/卡、标题党、单点事件标 52 集、`<a>` 标签、八年/十年数值冲突。W452 起分两层把关：

- **① 确定性层**（`services/inspiration/quality.py`，零 LLM 成本）：HTML 剥离/复检、
  禁用句式（`被…` 起笔、`前3秒`、`每N集`、口号/梗概总结）、内部统计词与 snake_case 键名、
  占位符密度（**W458：全卡 ≤32**、任意两个之间 ≥3 汉字、同句 ≤2、每字段
  `max(3, ⌈汉字/40⌉)`，logline/hook 固定 ≤4）、字段长度（标题 6–20、logline 30–90、
  hook 20–60、`novel_payload.theme` **300–800**、`visual_refs` ≥3 类画面元素；
  **W458：一律按 ±10% 容差判定**，只超 1–2 字不再拒）、数值一致性（**W458：只在同一字段的
  同一句/相邻句按单位比较**，跨字段「三天 vs 十五天」不再判矛盾）、标题党词/感叹号/
  「被X的Y」/「被X那日」形态、近 7 天连续同开头（≥2 条才判）。
  **story_arc** 是新增的硬结构：`endgame_goal/stakes/stages(3–5)/escalation/why_this_length`，
  阶段区间必须无缝、合计=集数、每段目标/对手手段/代价/转折非空且不重复、endgame≠首段 goal、
  `why_this_length` 必须写出集数与章数（**W458：接受「三十集」「六十章」等中文数字**，
  不要求字面 `episodes_target`/`target_chapters`）、`rhythm` 必须按阶段写「第N–M集」。
  校验失败 → 复用 distill 已有 2 次纠正重试（**不增加调用**），仍失败则拒收该候选；
- **② LLM 审校层**（`quality.audit_card/rewrite_card/reaudit_card`）：首审（**W458：budget
  `8000`，截断/空回复/reasoning 吃满都升 `12000` 一次**）→ **仅 must_fix 时**重写 1 次
  （**W458：`12000`/`16000`**）→ 重写后先跑确定性+结构复检、再复审 1 次（`8000`/`12000`）；
  每卡最多 3 次调用、最多重写 1 次
  （`MAX_QA_CALLS`）。重写后复审仍不达标 → 内容不合格（`qa_skipped`）；QA 调用异常/截断
  → `qa_error`。**两种都只拒收该候选、不写 `last_error`、不计连续失败、不熔断**；若一轮
  全部候选都被 QA 跳过则记一次告警（`[qa] … 全部被质量审校跳过`），run 状态不变
  （沿用 W444 的 `skipped` 语义，`ux_inspiration_runs_auto_date` 未改）；
- **配置**：「系统设置 → 灵感」新增 `INSPIRATION_QA_ENABLED`（默认开；关掉只跑确定性层）、
  `INSPIRATION_QA_MODEL`（空=沿用提炼模型，再空=当前激活模型）。运行详情日志出现
  `QA 首审 N 条、重写 M 条、跳过 X 条、异常 Y 条`；
- **轮换**（`diversity.build_style_choice`）：每轮从 6 种叙事口吻 / 5 种标题形态 / 4 种开场
  里按 `(日期, 格, 受众, 题材)` 确定性抽取，`{style_block}` 注入 `DISTILL_PROMPT`；母题重写
  （`bump=1`）强制换一套，避免「改词不改腔调」。`PROMPT_VERSION` 递增为 `inspire-v4`；
- **`story_arc` 落库**：`inspiration_items.story_arc_json`（可空，启动时自动 ALTER，旧行
  `NULL` → 详情接口按 `{}` 兜底，不回填）；详情响应新增 `story_arc` 对象，前端按空对象兜底；
- **旧卡兼容**：新口径只在生成路径（pipeline 传 `style_meta`）启用，离线复检/历史回放/
  `validate_distilled` 在线校验接口不传 → 走旧口径，不会把已落库的旧卡判成不合规。
- **被拒候选可回放**（W458）：每轮把被拒/失败候选的**卡片正文 + 违规字段列表 + 拒收原因**
  写入 `LOG_FILE` 同级的 `inspiration_rejects/<run_id>.json`（不进 `inspiration_items`，
  写盘失败只告警）；同轮已取满目标条数而未尝试的目标格也记 `not_attempted`。内容质量
  拒收（`QualityError`）与 QA 异常都只算「本轮无新增」，不再误记 `failed`/连续失败。

### 占位符与起名解耦（W398）

新生成的灵感**一律不写实名**：人名 / 宗门 / 组织 / 宠物 / 妖兽 / 地名 / 功法 / 法宝 /
称号 / 书名都用 ASCII 双花括号占位符 `{{KINDn}}`（10 类：`P/SECT/ORG/PET/BEAST/PLACE/
SKILL/ITEM/TITLE/WORK`，同类从 1 编号、≤99）。契约与纯函数集中在
`backend/app/services/naming/placeholders.py`（只新建该文件，未改 naming 包其它文件）。

- **`inspiration_items.name_slots_json`**（可空）：新生成必写，存槽位规格数组
  `[{slot, kind, role, gender, era, tone, count}]`（无具名实体写 `[]`，字段仍必须在）；
  旧 31 条为 `NULL`：跳过占位符校验、不显示、不回溯、不回填。
  - `role` 固定枚举（按 kind）：P `protagonist/antagonist/supporting/functional`；
    SECT `protagonist_faction/antagonist_faction/neutral_faction`；
    ORG `protagonist_org/antagonist_org/neutral_org`；
    PET `companion/mascot/antagonist_pet`；BEAST `ally/enemy/mount/monster`；
    PLACE `core_scene/recurring_scene/backdrop`；
    SKILL `protagonist_skill/antagonist_skill/support_skill`；
    ITEM `key_item/clue_item/macguffin`；
    TITLE `protagonist_title/antagonist_title/honorific`；
    WORK `core_work/referenced_work`（中英映射见 `ROLE_LABELS`）。
  - `gender` ∈ `male/female/unknown` → 起名筛选值 `男/女/中性`；`era` ∈
    `modern/ancient/xianxia` → `现代/古风/古风`；`null` 表示不限。
    `slots_to_naming_params(slot)` 可直接产出 `/api/naming/generate` 的
    `{kind, count, gender?, era?, tone?}` 参数：`tone` 按 `naming.kinds.filter_options`
    / `TONE_VOCAB` 动态过滤，只取该 kind 词表内**第一个合法值**（单个字符串）；
    槽位 tone 无合法值或未提供时不传 tone（不把灵感里的「孤绝」这类词直接喂给 generate）。
- **`title` 保持工作标题语义**：零占位符、不得含人名/宗门/书名号《》；需要书名时在正文
  用 `{{WORK1}}`，起名阶段再选；`theme` 仍是情绪短语。
- **L0 硬校验**（`distill.validate_distilled`）：占位符语法；文本引用的 slot 必须在
  `name_slots` 中声明（未声明 → 拒）；未被正文引用的 slot 自动裁掉、不整条拒；
  slot 前缀与 kind 一致；role/gender/era/count 枚举合法；title 规则；W388 惯用名禁词表
  仍扫整个 payload。不合法带纠正段重试（沿用 W388 重试链路），两次不干净不落库。
- **L2 软告警**（只警告不拦）：`proper_collision.extract_names_from_text` 的结构性专名
  抽取 + 常见姓启发式查未占位专名；写 warning 日志并随详情接口 `name_warnings` 返回。
  中文无词边界，**不宣称 100%**；title 硬校验只用结构性抽取（姓氏启发式留给 L2，避免
  「王牌」这类合法主题词被误杀）。
- **比对归一化**：dedupe / originality 在标题、logline、theme、要素、elements_hash 比对
  前把占位符替换为不可比 token（`normalize_for_comparison` → 空串），避免不同新条目因
  `{{P1}}` 文本相同而全撞；纯占位符要素归一化为空、不参与重合。
- **`novel_payload.theme` 长度**：按渲染后估算 `len − 3 × 占位符出现次数` 判 200–4000 字。
- **详情接口**：`GET /api/inspirations/{item_id}` 追加 `name_slots`（解析后的规格数组；
  旧行 `null`、新条目无专名 `[]`）与 `name_warnings`（L2 告警数组）；列表接口不变。
- **编辑接口占位符保护（W402）**：`PATCH /api/inspirations/{item_id}` 对
  `name_slots_json` 非 NULL 的新条目在保存前跑 L0（非法 `{{...}}`、引用未声明 slot、
  slot 规格/前缀与 kind、title 规则）→ **422** 可读中文错误且不落库；编辑后文本不再
  引用的 slot 自动从 `name_slots_json` 裁掉（与 distill 一致，不整条拒）；文本新增
  `{{X9}}` 但 slots 未声明 → 拒；旧条目（`name_slots_json` 为 NULL）编辑保持旧行为、
  不校验；PATCH 不提供 `name_slots` 写入口（UI 仍不可回写规格）。
- **下游渲染**：起名完成后用 `render_text` / `render_payload` 把 `{{SLOT}}` 替换为真名；
  下游 LLM 改写用 `check_slots_preserved(before, after)` 校验槽位不丢不增。

### 调度

- 进程内调度器每 30 秒检查一次，每天 `INSPIRATION_DAILY_TIME`（默认 `05:00`，
  时区 `INSPIRATION_TIMEZONE`，默认 `Asia/Shanghai`）自动运行一次；
- 服务重启补跑：当天已过 `INSPIRATION_DAILY_TIME` 且当天无 `auto/auto_catchup` 记录时补跑
  `auto_catchup`；当天已有记录（含失败与「无新增」的 `skipped`，W444）不补跑，失败运行由用户
  在运行记录里手动重试；`skipped` 不允许 retry（要重出稿走手动生成或重新生成）；
- 同一天最多一条自动运行（数据库唯一索引 `ux_inspiration_runs_auto_date` 兜底）；连续失败达到
  `INSPIRATION_CIRCUIT_FAILURES`（默认 2）后熔断，需在页面「重置熔断」；
- 失败运行在「运行记录」里手动重试时是**原地重跑**：复用原 run_id / trigger，只重置状态与阶段；
- 进程重启时，所有残留的 `running` 运行会被置为 `failed`（新进程里不可能还有旧任务在跑）。

### 来源配置

- **内置 N 条搜索来源（N = 默认查询词数；W382 起检索走本地 SearXNG）**：首次启动时若
  `inspiration_sources` 表为空则自动 seed（每条名称「灵感搜索 · {词}」、`query` 为对应词、
  owner 取 seed admin）。W248 起运行时搜索词由**日期矩阵**决定（见下文「采集多样性」），
  `config_json.query` 只在旧调用/单源测试里作回退；矩阵每轮只发 **3 次搜索**，优先给前
  3 个 api 源各 1 条，其余 api 源本轮显式跳过（不会按源数 × 默认词放大调用）。选题
  **不按来源数量设门槛**（单来源也能生成），仅在采集/去重后 0 条信号时失败；
- **另内置 2 条 HTML 榜单来源**（实测可稳定抓取）：
  - 起点月票榜（移动端）`https://m.qidian.com/rank/yuepiao/`，移动端 User-Agent 写在来源
    headers_json；实测稳定提取 20 本书名 + 链接 + ≤300 字简介（选择器 `[class*="..."]`
    适配 CSS Module 哈希后缀）。W248 起按日期轮转 **月票总榜 / 新书榜 / 分类榜**
    （`/rank/yuepiao/`、`/rank/newbook/`、`/rank/yuepiao/catid{分类}/{YYYYMM}/`，
    分类在玄幻/仙侠/都市/奇幻/武侠/科幻/悬疑/现实之间轮转），并解析名次、月票数、
    分类、字数、作者（作者只留库内溯源，不进 LLM）；
  - 原生短剧热播榜（zongyimi）`https://www.zongyimi.com/drama/rankings/native/`，
    两步来源：先抓入口页取最新一期榜单链接（`a.rank-date-card` 第一个），再抓榜单页
    （`ol.rank-list li.rank-row`，剧名 `div.rank-work-title h2 a`）；历史上实测 100 部
    全命中。**当前（2026-12-16）源站 TCP `ConnectTimeout`（DNS 正常、未发出 HTTP），
    代码无法修复，按退避自动降频；实际可达的启用源按 3 个计**（起点 + 2 个 api）；
- 表已有任意来源（含手动插入的）则不重复 seed；用户可自行新增/删除来源；
- `rss`：复用 `services/daily/collect.py` 的 RSS 解析；
- `html`：`config_json` 指定 `item_selector` / `title_selector` / `link_selector` /
  `date_selector` / `summary_selector` 选择器（摘录统一截 300 字）；选择器支持
  `[class*="..."]` 这种「class 包含」写法，页面按 Content-Type/meta charset 解码
  （GBK/GB18030 均可）；可选 `entry_url` + `entry_selector` 实现「先取最新一期入口
  再抓榜单页」的两步榜单来源；
- `api`：**W382 起走本地 SearXNG 实例**——`GET {SEARXNG_BASE_URL}/search`，
  参数 `q=<query>&format=json&language=<SEARXNG_LANGUAGE>&categories=general`，返回
  `results[]`（`url/title/content/engine/score/publishedDate`）。**直接用接口返回的
  `title`/`content` 当标题与摘要**（摘录按同一套规则截 300 字），不再对每条 URL 补抓整页，
  因此消灭了旧路 46–53s 的慢尾巴（实测单查询 0.65–1.4s）；`content` 为空的条目保留
  url + 空摘要（打分时按「无摘录」降权），不再逐条补抓。仅当**摘要为空**时，
  `search_candidates`（原创性/专名查重）才做一次 SSRF 防护的兜底补抓（逐字引用必须有摘要
  可比对）；采集侧不补抓。
  配置项（**只从 `.env` 覆盖，不进「系统设置 → 灵感」页面**）：
  `SEARXNG_BASE_URL`（默认 `http://127.0.0.1:8080`）、`SEARXNG_TIMEOUT_SECONDS`（默认 15s）、
  `SEARXNG_LANGUAGE`（默认 `zh-CN`）、`INSPIRATION_SEARCH_PROVIDER`（默认 `searxng`；
  填 `magpie` 才回滚到旧的 `/responses` + `web_search` 工具路，**不会自动回退**：
  SearXNG 失败就按下面的失败分类报错，避免「本地实例挂了悄悄退回烧网关额度」）。
  单轮对同一批查询词并发 3 路（`QUERY_CONCURRENCY`），上游 429/5xx 按退避处理。
  `config_json` 仍约定 `{ "query": "...", "max_results": 20 }`。W248 起正式运行由
  `plan_queries(run_date)` 生成 3 条「{渠道} {时间窗} {题材} 热榜」并分给前 3 个 api 源；
  `config.query` / `INSPIRATION_SEARCH_QUERIES_JSON` 只作旧入口回退，不再一轮跑全部词；
- **搜索失败分类（W382）**：`timeout`（SearXNG 超时）、`network`（连接失败）、
  `http_4xx`/`http_5xx`（带 `status`，429 另带 `retry_after`）、`json_error`（响应不是合法
  JSON）、`config_error`（`SEARXNG_BASE_URL` 为空）、`no_results`（查询执行成功但一条候选
  都没有）。多查询合并为一轮时按「轮转」取数并去重截断 `max_results`；全部查询失败时报
  第一个失败的 kind/status/retry_after，保证来源退避能按真实原因记账。
- **来源列表透出「实际请求地址」（W385）**：`GET /api/inspirations/sources`，以及
  `POST`/`PATCH /api/inspirations/sources[/{id}]` 的单条返回，每条 item **追加**两个只读
  字段，原有字段（含 `url`）一律保持原值、不做改名/删除：
  - `effective_url`：该来源当前**实际会请求/抓取**的地址——`api` 源在 `searxng` 通道下是
    `{SEARXNG_BASE_URL}/search`（去尾斜杠后拼，与 `searx_search` 逐字一致），在
    `magpie` 回滚路下等于 DB 的 `url`；`html`/`rss` 恒等于 `url`；
  - `search_provider`：仅 `api` 源有值（`searxng` | `magpie`），其它类型为 `""`。

  通道名只从 `services/inspiration/searxng.py::provider_name()` 取，与检索侧同一口径
  （不另写一份判空/回退逻辑）。`url` 仍是 DB 原值——W382 之后 api 源已不再使用它，库里
  那条 `https://magpie.ls-lh.cn/v1/responses` 是历史值，页面应展示 `effective_url`，
  否则会继续显示一个根本不会被请求的地址。`SEARXNG_BASE_URL` 被配成空时
  `effective_url` 返回 `""`（检索侧同时抛 `config_error`），不拿旧 magpie 地址顶替。
- **抓取超时按来源类型分开**：`INSPIRATION_FETCH_TIMEOUT_SECONDS`（默认 20s）
  只用于 `html`/`rss` 榜单源，可在「系统设置 → 灵感」改。`api` 源 W382 起用
  `SEARXNG_TIMEOUT_SECONDS`（默认 **15s**，只读 `.env`）；旧的
  `INSPIRATION_API_FETCH_TIMEOUT_SECONDS`（默认 120s，设置页可改）**只对
  `INSPIRATION_SEARCH_PROVIDER=magpie` 的旧路生效**（旧路单次实测 46–53s，共用 20s 会
  每次都 `ReadTimeout` 并被退避推到 6 天）。
  搜索结果里的 `#1`/`#2` 引用序号后缀会在入库前去掉（`#section` 这类真实锚点保留），
  存证 URL 更干净（SearXNG 与 magpie 两路共用同一套清洗）；
- SSRF 防护：仅 http/https、拒绝私有/回环/链路本地 IP、重定向后重新校验、
  响应体 ≤2MB、只取文本不执行脚本。搜索请求本身的目标是**固定地址**（SearXNG 本机实例，
  或 `provider=magpie` 时的网关），不做 SSRF 校验；但任何对「结果 URL」的兜底补抓
  （原创性通道的空摘要补抓）同样走 SSRF 校验。

### 采集多样性与输入端隔离（W248）

**输入端隔离**：LLM 不再读逐条信号的标题/简介，只读「需求画像」。采集期把榜单页真实
存在的元数据写进 `Signal.meta_json`，派生值全部由规则计算：

| 进入 LLM 的白名单键（`to_llm_view()`） | 含义 |
|---|---|
| `rank_pos` / `list_size` | 名次 / 榜单条数 |
| `votes` | 月票等票数（起点） |
| `category_path` | 榜单分类路径 |
| `word_count` | 字数（起点） |
| `source_kind` | `rank`（榜单）/ `search`（搜索） |
| `platform` | `qidian` / `zongyimi` / 搜索域名 |
| `audience_channel` | `male_qidian` / `short_drama` / `web_search` |
| `heat_percentile` | `1 - rank_pos/list_size` |
| `newness` | `new`/`rising`/`established`/`unknown`（按榜单类型与字数规则） |
| `tags` | 封闭词表爽点标签（≤24 个） |
| `query` | api 源的本轮搜索词（市场信号） |

**永不进入**：`title`、`excerpt`、`url`、作者、封面、人物名。作者只在 `meta_json` 里
留库内溯源。渲染后的提炼 prompt 还会做**标题零泄漏扫描**（本批所有标题整体 + ≥4 字
连续片段子串比对，命中即失败），并有「同 meta 不同 title → prompt 完全相同」回归测试。

- **爽点标签**：唯一一次读标题+简介的 LLM 调用是批分类器（每批 ≤40 条），输出必须
  落在封闭词表（逆袭/复仇/系统/年代/规则怪谈/职场/重生/穿越/打脸/装逼/无敌/种田/美食/
  日常/悬疑/灵异/宫斗/宅斗/甜宠/虐恋/热血/升级/群像/脑洞 24 个）；任一条越界、超过 3
  个、或直接等于本批书名/作者名 → **整批作废**返回空标签，本轮继续跑，不重试、不失败。
- **需求格**：`题材 × 主标签 × 受众 × 渠道` 聚合，一条信号只进主标签格；打分/提炼都
  只喂 `DemandCell.to_view()`（含条目数、来源数、平均热度分位、上新比例、票数、query），
  没有标题可打。

**采集多样性（P0 规则）**：

1. 单轮目标 `INSPIRATION_TARGET_SIGNALS=60`，单源配额 `ceil(目标/参与采集的启用源数)`；
   近 7 天某源占比 ≥40% 时再夹到 `floor(目标×0.4)`（至少 1）。
2. 起点每日按日期在 **月票总榜 / 新书榜 / 分类榜** 轮转；分类按玄幻/仙侠/都市/奇幻/
   武侠/科幻/悬疑/现实轮转，月份取运行月。
3. api query 用日期矩阵：每轮 3 条 `"{渠道} {时间窗} {题材} 热榜"`；渠道 6 选 1、题材
   （24 个一级题材）按 ordinal 轮转、时间窗按周轮转；连续 7 天 21 条 `(渠道, 题材)`
   组合不重复，同日可复算。
4. 入库前同 `genre_major` 近 7 天已有 ≥2 条 → 本轮降备选；`gap>85` 或手动 `force`
   才放行；所有候选都被降则本轮明确失败。
5. 跨天三通道去重：标题 `SequenceMatcher ≥0.85`、logline/theme `≥0.65`（零成本替代
   embedding）、主角四要素+细分题材重合 ≥3；命中条目写 `duplicate_of_id` 指向最早条目，
   `status` 仍为 `new`（`superseded` 只表示「被重新生成覆盖」），**保留最早、不删条**。
6. `INSPIRATION_ITEMS_PER_RUN=3`；同轮每个一级题材、每个 `story_engine` 各 ≤1 条，
   引擎为「其他」（标签失败兜底）时不参与引擎限流。

**阈值与当前依据**：源集中度 ≤40%、7 天题材覆盖 ≥8/24 且 top1 ≤30%、7 天重复率 ≤10%、
跨天同书名复现 ≤20%、新条目 30 天未见 cell 100%、api 矩阵周覆盖 ≥80%。zongyimi 当前
TCP 不可达，实际可达启用源按 3 个计：按 3 源等额配额可把单源占比压到 33%，满足 40%
上限；60 条名义目标在 4 个配置源下配额为每源 15 条（实际可达上限约 45 条），因此**不
按 3 源继续下调 target**（下调会让配额更小并掩盖源故障），验收按实际采集条数计算比例。

**指标脚本（只读）**：

```bash
cd backend
python scripts/inspiration_diversity.py --db /root/.novel-tts/data/app.db --days 7   --as-of 2026-12-16          # 加 --json 输出机器可读结果
```

输出源集中度、各源贡献、7 天题材覆盖、7 天重复率（有 `duplicate_of_id` 时用标记率，
历史库回退同标题 ≥0.85 近似）、跨天同书名复现、30 天未见 cell、api 矩阵周覆盖及逐项
PASS/FAIL；脚本以 `mode=ro` 打开 SQLite，不写库、不启应用、不调用 LLM。

### 历史榜单快照（W255）

每日榜单只在当天存在，**今天不采就永久缺失**。W255 增加独立的原始快照层，只存
「当天抓到的结构化字段」，不算业务指标、不画需求地图、不进生成提示词：

- `inspiration_snapshots`：每源每日每条一行；唯一键 `(source_key, snapshot_date,
  item_key)`，重复采集只更新名次/热度/字段，不新增行。默认 `item_key =
  sha256(platform + ':' + normalized_url)[:16]`（去 fragment、utm、默认端口，query 排序）；
  爱奇艺优先 `iqiyi:{aid}`，无 aid 才退化 URL hash。`source_key` 是自由字符串，不做
  枚举/CHECK；每源 `fields_json` 允许不同 schema。
- `inspiration_snapshot_runs`：每源每日一行状态（`ok / empty / failed`），失败或 0 行也留痕；
  没有用假 `item_key` 占位，避免污染快照唯一键。
- 只存解析后的白名单字段 JSON（`title/summary/url/author/category/heat/votes/...`）+
  响应体 `raw_hash`，**不存整页 HTML**，避免存储成本和版权风险。
- `title/summary/author` 仅库内溯源；测试断言提示词构造函数不读取本表，
  `to_llm_view()` 白名单不可绕过。

默认采集 9 个源、串行且源间 ≥1.2s：起点月票总榜 / 新书榜 / 分类月票（catid21，月份取
批次日期）、红果热播 AI 短剧榜、百度实时热搜、爱奇艺漫剧榜（4 子榜）、爱奇艺短剧榜
（12 子榜，热搜为空壳）、红果 sitemap 日差分（第 8 源）、红果「体裁×题材」路径切片
日差分（第 9 源，试水 12 路径）。后两者口径见下文「sitemap 新出现条目」与「题材级切片新出现」两节。
源由 `snapshots.SOURCE_BLUEPRINTS` 注册表生成，新增源只加一条 `SourceBlueprint`；
子榜 id 每天从 `.rtab__sub__link` 现取，**禁止硬编码**。多请求/跨天状态的源用
`SourceBlueprint(..., runner=...)` 挂自己的执行器（当前是 `hongguo_sitemap` 与
`hongguo_cat`），其余源仍是单页 parser。
爱奇艺标题取 `rvi__tit1` 的 `title` 属性（`get_text` 会带名次），指标必须
`metric_name + metric_raw + metric_value` 成对存；题材榜按 `rvi__type1` 的类型词
二次过滤并记录 `fields.boards`；`cover_host` 只留封面 host，不存完整 URL/二进制，
不存 `rvi__des2` 正文。爱奇艺 4+12=16 次/日，加原有 5 源共 21 次/日；比探测建议的
单日 ≤15 多 1 次，完整性优先，定时化时需运维确认。短剧侧实际过滤后 584 条（探测
基线 636 与本实现按题材过滤后的口径不完全相同，不能直接当验收值）。

红果页面**没有日期字段**，快照写 `published=null`；`episode_links` 只是分集容器里
观测到的链接数，不是集数（页面没有「集/话/更新」单位，实测 24 个链接也不能当 24 集）。
百度首条无排名 hero 不入库。搜索源（W382 起 SearXNG）是「按 query 生成的结果」而非稳定日榜，不进入
快照；番茄/晋江分页不完整，也不进 MVP。

```bash
cd backend
# 默认 dry-run：真实抓取，只打印将写入行数，不写库
python scripts/collect_snapshots.py --db /tmp/app-copy.db
# 只采一个源、指定批次日期、输出机器可读摘要
python scripts/collect_snapshots.py --db /tmp/app-copy.db --source iqiyi_short --date 2026-12-17 --json
# 写库：只允许在 /tmp 副本上执行
python scripts/collect_snapshots.py --db /tmp/app-copy.db --apply
```

`--date` 只标记抓取批次和起点分类榜月份，**不能回填历史页**；历史只能从开始采集那天
累积。403/429 不重试，单源失败不阻塞其它源，全部源失败 exit 2。单源失败/空源不写入
快照行，只写 `inspiration_snapshot_runs` 状态。保留期建议原始快照 180 天；本单未实现
清理任务，定时化也未接 systemd，由运维后续决定。

zongyimi 复诊（2026-12-16）：http/https、带/不带 UA、域名与解析 IP 直连各 2 次，
10 次全部 TCP 连接超时（10s，无 HTTP 状态码）。结论为当前不可用，疑似站点下线或网络层
封锁，本机无法区分；不纳入默认快照源。

### 红果 sitemap 日差分（W267/W332）：两个口径分开叫 ——「新出现条目」与「近一日更新」

第 8 源 `hongguo_sitemap` 解决「上新速度」：每天拉红果 sitemap 的 33 个分片，取全集
detail ID 与上一日做差集，新出现的 ID 写入 `inspiration_snapshots`
（`source_key='hongguo_sitemap_new'`，`fields_json = {detail_url, id, series_id,
genre, detail_status}`）。**口径必须读对**：

> 这里有两个数，**必须分开叫，谁都不许叫「上新」**：
> - `new(appeared)` = **sitemap 新出现条目**：两次全集的差集。它会被分片窗口位移与上游
>   批量重写放大 —— W331 查实，12-18 的 11,246 条里，id 号段比昨日最大 id 还大的只有
>   **52 条（0.5%）**，其余是回补。
> - `new(lastmod)` = **近一日更新/新增条目**：`<lastmod>` 晚于「上次抓取时刻」的条目。
>   注意红果的 lastmod 是**批量写时间戳**（12-18 那 11,246 条只落在 86 秒内、46 个取值），
>   所以它测的是「上游批量作业写过多少条」，同样不是「新上架多少部」。
> 三条局限写死在文档和页面文案里：①「新出现」可能是回填/下架重上/反爬抖动，不等于新发布；
> ②不含题材（详情页被字节跳动 acrawler JS 墙拦，`genre=null`、`detail_blocked=true`）；
> ③与平台自称在架量无法对齐（分类页可见面仅 800×85，sitemap 有 68.7 万 detail ID）。

实现要点：

- 只认 `robots.txt` 允许的路径：sitemap 可拉，`/detail?series_id=` 可探；
  `Disallow: /player/*/*`、`/series/`、`/query/` 与 `?topic=/?sort_type=/?time=/
  ?gender=/?background=/?setting=` 一律不碰（`assert_robots_allowed` 是代码闸门，
  命中直接抛错）。分片里 detail 与 player 是成对 URL，**player 一个都不取**。
  20–33 分片只有 `/player/`，故其 ID 数为 0，全集只来自 1–19 分片。
- 成本：34 次请求/日（index + 33 分片，约 18MB gzip / 169MB 解压，串行 ≥1.2s）；
  详情页每 run **最多探 3 个**（1.5s 间隔），命中 JS 墙即熔断，不为凑字段重试，
  不下载封面、不存正文/整页 HTML。
- 新增上限 200（**没调大**）：超出时按 **ID 降序取最新 200 个**（W332 修：旧实现是
  `new_ids[:200]`，而 `new_ids` 升序 → 落库的永远是最小的 200 个 id，也就是最老的回补
  条目，方向反了）。不按 `lastmod` 排序的原因同上：lastmod 是批量写时间戳，同一秒几百条，
  按它排等于随机挑。run 记 `truncated=true`；`item_key = sha256('hongguo:' + detail_url)[:16]`。
- 运行摘要：`inspiration_snapshot_runs.error` 复用成一行 note（不改 schema），形如
  `sitemap total=… new(appeared)=… new(lastmod)=… basis=prev_crawl|prev_day|no_prev gone=…
  selected=… truncated=… shards=…/… prev=… gap=… detail=ok|challenge`。
  `gone=` 是当天消失的 ID 数（同样会被窗口位移影响，突增说明上游大批下架或生成异常）。
  `lastmod` 切点：优先用上次抓取时刻（`runs-<上一日>.json` 里的 `fetched_at`，精确到秒；
  老状态文件没有该字段时退回文件 mtime），拿不到时刻就退「上一日 00:00」并按天算，这时
  `basis=prev_day`、数值是**上界**。
- 跨天状态：`$DATA_DIR/snapshots/hongguo_sitemap/` 下 `ids-YYYY-MM-DD.json.gz`
  （约 5MB/日）+ `runs-YYYY-MM-DD.json`（总 ID 数/sha256/新增数/truncated/每分片
  状态/探测记录），**只留 3 天**、**不进 git 仓库**。状态缺失或损坏 → 该次 run 判
  「无上一日」，写 0 行并记 `state_missing=true`，**绝不误报上新、不重建历史**。
- 库里不改 schema：`inspiration_snapshot_runs` 仍只记 status / 新增条数 / 延迟 /
  error；全量 ID 集合只以「总数 + sha256」入 run 元信息文件，**68 万行不进库**。
- 首次运行没有上一日：`hongguo_sitemap_new` 写 0 行，从第二天开始才有差值。
- 用法：`--source hongguo_sitemap` 单跑；`--state-dir` 指定状态目录（默认
  `$DATA_DIR/snapshots/hongguo_sitemap`）。**dry-run 不写状态文件**，只有
  `--apply` 写库成功后才落状态，避免 dry-run 污染次日差分。

```bash
cd backend
# 单跑第 8 源，看 33 分片是否全成功、全集 ID 数（dry-run 不写库也不写状态）
python scripts/collect_snapshots.py --db /tmp/app-copy.db --source hongguo_sitemap --state-dir /tmp/w267-state
# 次日：同一状态目录下再跑 --apply（只在 /tmp 副本上）
python scripts/collect_snapshots.py --db /tmp/app-copy.db --source hongguo_sitemap --state-dir /tmp/w267-state --date 2026-12-18 --apply
```

实测（2026-12-17，只读 dry-run）：33/33 分片 200，detail ID 并集 **686,918**（探测
估算的 6.6 万错了约 10 倍），耗时约 60s，`state_missing=true`、0 行。分片形状：1–15
各 40,959 个 detail ID，16/17/18/19 分别为 17,085 / 28,047 / 26,459 / 1,125，
20–33 为 0（只有 player）。详情页 `/detail?series_id=` 实测 HTTP 200、72KB，但正文是
acrawler 挑战页（`byted_acrawler`/`__ac_signature`/`__ac_nonce` + reload），无
`<title>`/meta/题材，故题材维度另派一单用红果「体裁×题材」**路径式**分类页
切片差分来做，本源不承担。定时化时这 34 次/日需运维确认。

### 红果「体裁×题材」路径切片日差分（W300）：题材级「切片新出现」

第 9 源 `hongguo_cat` 回答「某个题材最近有没有新面孔」。做法：对红果分类页的
**路径式**切片 `/category/{体裁}/{题材}`（robots 允许，query 式筛选被 Disallow），
每天抓试水范围的 **2 体裁 × 6 题材 = 12 个路径、每路径前 5 页（120 条）**，
每个路径各自与上一份全集求差，新出现的 ID 写入 `inspiration_snapshots`
（`source_key='hongguo_cat_new'`，`fields_json = {genre, topic, topic_name, path,
detail_url, series_id, rank_in_slice, page}`）。

**口径必须读对，写死在代码注释与页面文案里**：

> 这是「该题材**切片前 120 名**里的新面孔数（切片新出现）」，**不是该题材全部新增**，
> 更不是全站题材新增。站点每个切片硬上限 800 条（`page=35` → 404），5 页只看到
> 榜单面；12 个切片的数字**不能相加**（同一部剧会同时出现在多个题材/体裁下，
> `item_key` 故意按路径构造，各记各的）。

实现要点：

- 合规：URL 只允许 `/category/{genre}/{topic}?page=N`，构造后用
  `assert_robots_allowed` 闸门兜底；测试断言 URL 里不出现
  `topic=/sort_type=/time=/gender=/background=/setting=`。不做任何重试。
- **失败隔离**：单路径 HTTP 失败/异常只影响该路径（不产行、不写状态），其它路径照常；
  404（翻过该切片封顶）或 200 空列表即停该路径后续页，记 `page_404` / `empty_page`。
- 新增上限 500/run（防首日无基线或大换血写爆），超出记 `truncated=true`；
  `item_key = sha256("hongguo_cat:{genre}/{topic}:{series_id}")[:16]`。
- 状态：`$DATA_DIR/snapshots/hongguo_cat/{genre}__{topic}/` 下每路径独立
  `ids-YYYY-MM-DD.json.gz` + `runs-YYYY-MM-DD.json`，**只留 3 天**、不进 git；
  **失败路径不写状态**，避免残缺全集让次日把存量误判成新增。
- 不改 schema：`inspiration_snapshot_runs` 没有 meta 列，运行摘要（总路径数/每路径
  状态/新增数/请求数/耗时/404/truncated）压成一行 ≤512 字符复用现有 `error` 列；
  完整 per-path 元信息在各路径 `runs-YYYY-MM-DD.json`。失败时 `error` 优先。
- 首次运行（含上线首日）没有上一份全集：写 0 行、`state_missing=true`，
  **第二天才第一次有差值**；缺失/损坏超过 3 天也判「无上一日」，绝不误报。
- 成本：12×5=60 次请求/日，串行 ≥1.5s，实测约 114s；加上 sitemap 34 次，两源合计
  约 94 次/日。定时化时这 60 次/日需运维确认。

```bash
cd backend
# 单跑第 9 源（dry-run：只读，不写库也不写状态）
python scripts/collect_snapshots.py --db /tmp/app-copy.db --source hongguo_cat --state-dir /tmp/w300-state --json
# 次日：同一状态目录再跑 --apply（只在 /tmp 副本上），差分出该题材切片的新面孔
python scripts/collect_snapshots.py --db /tmp/app-copy.db --source hongguo_cat --state-dir /tmp/w300-state --date 2026-12-18 --apply
```

实测（2026-12-17，只读 dry-run）：12/12 路径、60/60 请求全 200，每路径解析 120 个
series_id，无 404，总耗时 113.8s；首日无基线 0 行，12 个路径都 `more_pages_possible=true`
（第 5 页仍是满 24 条，说明切片后面还有）。扩到全量 85 个组合（probe2 口径；
taxonomy 实测 81，差 4 无法复现，不影响本单）的估算：85×5=425 次请求约 13.5
分钟；若按探测口径翻到 800 封顶（85×34≈2,890 次）约 91 分钟，且仍只是「每题材
≤800 的切片 topN」，不是题材总量。


### 需求地图统计接口（W302）：题材×形式的「热度 / 换手 / 新面孔」

`GET /api/demand-map?days=7`（登录态、只读；`days` 1–30，默认 7，越界 422）。
一次查询返回三个形式（`manju` 漫剧 / `short_drama` 短剧 / `novel` 小说）的题材格子，
供页面直接渲染；**没有数据就是 `null`，不填 0、不估算**，原因写在 `quality.note`。

响应顶层：`generated_at`、`window{days,from,to}`、
`sufficiency{days_available,days_required_for_turnover:2,ready}`、
`forms[{form,label,sources,cells}]`、固定的 `unavailable` 四项与 `legend` 两条。
每个 cell：`genre_l1`、`genre_l2`、
`metrics{top_n,turnover_top_n,new_faces,heat_median,rank_churn,samples,days}`、
`quality{approx,note}`、`items`。`items` 是该格子**最新有数据日**按排名升序的最多 20 条
真实条目 `{title,platform,url,rank,heat,date}`；没有就空数组，不编造。`title` 只做只读
展示，**不得进入任何生成提示词**（与历史快照的输入端隔离红线一致）。
同一份明细同时以 `entries` 别名返回（内容与 `items` 完全相同），兼容当前前端已实现的
扩展点读取；前端切到 `items` 后别名可删。
空库（窗口内 0 条可用记录）→ `forms: []`，不是 500。

**指标算法（写死在 `backend/app/services/demand_map.py` 顶部与这里）**：

- `turnover_top_n` = 相邻两日「前 N 名（N=20）」集合的**对称差 / 2N**。
  多源同一个 cell 时**按源各算一条再取算术平均**，绝不跨源重新排名次。
- `new_faces` = 今日 topN 中，该源该格子在历史（最多近 7 个有数据日）从未出现的条目数。
  历史不足 2 天 → `null`；历史 2–6 天按实际天数缩窗并在 note 写明。
- `rank_churn` = 两日都在 topN 的条目平均绝对名次变动（按源再平均）；无共同条目 → null。
- `heat_median` = 该 cell 最新有数据日、去重条目热度中位数。热度口径按源：
  红果/爱奇艺 `heat`/`metric_name='实时热度'`、起点 `votes`；同 cell 混合多源时 note
  标注「热度口径跨源不可比」。
- `samples` = 窗口内该 cell 去重条目数；`days` = 该 cell 有数据的日期数。
- `sufficiency.days_available` = 所用源在窗口内有数据的日期并集；`ready = >=2`。
  只有 1 天时三类「跨日」指标一律 null，页面显示「数据不足」。

**数据来源与排除**：`manju=iqiyi_anime`；`short_drama=iqiyi_short + hongguo_hot_ai`；
`novel=qidian_yuepiao + qidian_newbook + qidian_category:catid21`。
`baidu_hot`（不是内容榜单）与 `hongguo_sitemap_new`（无排名/题材）**不参与**。
一次 SQL 取窗口内全部行后内存聚合，无 N+1；真实库 875 行实测 119.8ms（<500ms）。

**题材归类（只认 `backend/app/resources/taxonomy-map.csv`，按 mtime 失效的进程内缓存）**：

- 爱奇艺：`board_filter > genre_tags > list_name(去「榜」)`，按 `short/` 或 `anime/`
  命名空间查字典；红果热播：`genre`（缺失取 `category` 首段）走 `ai-drama/`。
- 字典 v0.1 里 L1（番茄主分类 + bridge）与 L2（番茄主题）是**两个正交维度**，没有父子
  关系。因此命中 L1 → `genre_l1=节点名, genre_l2=""`；命中 L2 →
  `genre_l1="L2 主题"`（**分组标签，不是题材**）、`genre_l2=节点名`；映射不上 →
  `genre_l1="未归类"`。不硬造父级。
- 起点分类不在 v0.1 字典三源范围（`taxonomy.md` §3.5「新增源只加行」），所以
  `novel` 今天全部落「未归类」；这是**字典覆盖缺口**，不是数据缺失。补字典需要按
  §3.5 增加 qidian 行，本单未做。
- CSV 不可读/解析失败 → 本次全部按「未归类」处理并 warning，**不抛 500**。

**当前数据现状与页面预期**：截至 2026-12-17 只有 1 天快照（875 行），所以
`turnover_top_n` / `new_faces` / `rank_churn` 全为 null，页面应显示「数据不足」；
第二天 05:15 采集后自动变为真实值。红果「题材×体裁」路径切片（W300）的
`hongguo_cat_new` 是「切片新出现」条目流，不含名次，暂不并入本接口。

### 原创闸门与存量语义（W250）

原创闸门分两层，**低成本层每层可跑，外部检索层只挂两个入口**：

1. **库内检查（毫秒级、无外部调用）**：标题规整后 `SequenceMatcher ≥0.85`；`logline`
   或 `theme` `≥0.65`；六要素（E1 身份 / E3 冲突 / E4 世界规则 / E5 关键道具 /
   E6 独特组合）重合 ≥3。`dedupe_key` 保留，新增 `elements_hash` 作第二索引。
   **要素通道 ≥3 直接写 `blocked/high` 并跳过外部检索**（`error` 记
   `library_elements_match`）；标题/文本通道只作候选证据，仍交给外部检索复核，避免
   同名不同故事误杀。
2. **外部检索（6 条查询 + LLM 判定）**：两个时机——生成完成后的后台自动检查（见第 9 条）
   与 `item → create_project` 建项目闸门；`premise → inspiration_item` 的挂点因仓库暂无
   `inspiration_premises` 表未接线，留待该表落地。若 `is_current=1`、`elements_hash` 未变、
   `prompt_version` 与当前模板相同、且在 **24 小时**内 → 直接复用（日志一行
   `originality_reuse`），不重跑检索与判定；要素或模板版本变了、或超过 24 小时才重查。

   **W289 查询构造**：六条查询不再是要素长句拼接，而是短关键词式（2–4 个词块、
   词块 ≤14 字、关键词部分 ≤20 字、含平台后缀整体 ≤25 字）：
   `{标题} 小说`、`{题材} {冲突词} 小说`、`{身份词} {规则词} 小说`、
   `{独特组合} 设定`、`{冲突词} 短剧`、`{作品核心} 作品`；不足 6 条用专有名词/年代/
   道具补齐，关键词为空则该条查询不出（不会退化成「小说」两个字）。原因：40–60 字
   长句查询实测 **0 次 `web_search`**（模型直接作答，5/6 条零召回）；短查询 + 强指令
   （`instructions` 要求先检索）+ `tool_choice:"required"` 实测 6/6 触发。每次调用若
   `web_search_call` 仍为 0，先以 `检索：{查询}` 重试 **1 次**，仍为 0 记
   `no_tool_call`（不再记成「搜了 0 结果」）。检索结果的标题先去掉站点后缀/章节尾巴
   （`candidate_title`）再算标题相似度，否则同名作品被后缀稀释到 0.48、永远送不进判定。
   **W289 送判路由**：判定只看得到被路由的候选。除「≥2 要素词面重合」外，标题
   （`candidate_title` 后）相似度 ≥0.5 也送判——同名作品被站点后缀稀释后只有 0.48、
   改名照搬（短剧《工科状元：金殿复试》→《工科生的金殿复试》）约 0.55，原 0.85 门槛
   会让它们永远进不了判定；排名前 3 且简介有实质内容（≥100 字、非平台样板话术）的
   候选同样送判，样板简介（`QQ阅读提供…在线阅读服务`）不送——判定要逐字 quote，
   样板简介判了也只能给 low。**只放宽「判定能看到哪些证据」，`blocked≥3 要素 /
   review≥2 / 逐字 quote` 的判据一个字没动。**
   成本量级：并发 3、约 **60–70 秒/条、5–7 万 token/条**（旧长查询约 0.9 万 token
   但一半以上查询是空检索）。
   **W292 正文补强**：检索到 ≠ 有证据——平台候选的 300 字简介里九成是样板话术
   （`QQ阅读提供…在线阅读服务`），逐字 quote 引不出剧情，判定只能给 low。所以判定前
   对「标题（`candidate_title` 后）≥0.5」或「排名前 2」的候选抓约 **2000 字正文**
   （`services/inspiration/fulltext.py`），再用正文判定；抓不到就退回摘要，证据行用
   `evidence_source=fulltext|snippet` 标明这次引的是正文还是摘要。抓取规矩：串行、
   间隔 **≥1.5s**、普通浏览器 UA、遵守 robots（`robots_disallow` 直接放弃）；403/429/
   验证码/JS 墙**一次即放弃（`fetch_blocked`），不重试**；正文只在内存里参与判定，
   **不入库、不落盘、不进日志**，证据行只留 ≤200 字 quote 与来源 URL。候选按 URL
   （忽略 query）去重，同一页只算一个候选。送判路由：`ROUTE_RICH_TOP=3` 不动，但
   **前 2 名一律送判**（它们会被抓正文）；标题命中时额外送判第 4–6 名（只用摘要）。
   18 条回放实测判定阶段 **8.7 秒/5.9k token 中位**（另加每条 0–3 次串行抓取），
   15 条已知照搬复现 **10/15 blocked+review**。
3. **判定规则**：检索可用候选 <3、检索失败、判定失败 → `unknown`；命中一作品
   ≥3 个要素且有逐字 quote → `blocked/high`；恰好 2 个 → `review/medium`；否则
   `passed/low`。`high` 不接受模型自报，quote 必须逐字出现在**该候选的实际
   证据文本**中（W292 起：抓到正文用 ≈2000 字正文判定，抓不到退回 ≤300 字摘要；
   证据行以 `evidence_source=fulltext|snippet` 标明来源，quote 截 ≤200 字），
   未知要素 code 丢弃；temperature 0，两次判定不一致降 `review`。**`unknown` 不放行，
   页面文案与 `unchecked` 可辨，不显示「通过」。** W288 起 `unknown` 的 `error` 不再
   无故为空：候选不足写 `insufficient_candidates:<可用候选数>/<检索结果总数>`，附带
   `zero_result_queries=<零召回查询数>/<查询数>`、`search_not_triggered=<未触发检索
   查询数>/<查询数>`；查询计划本身不足 6 条时写 `query_plan_incomplete`。
   **W289：0 次 `web_search_call` 的查询即使凑够 3 个可用候选也算检索失败**
   （`SearchResult.no_tool_calls`），只会把结论推向 `unknown`，不会放宽任何阈值。
   检索/判定异常仍写原有 error 文本。
   **W336 标题硬信号（同名即撞车，确定性规则、不经过 LLM）**：候选标题先过
   `title_key()` 归一化（去书名号、站点/章节尾巴、`有声小说|全集|第X章` 这类平台后缀、
   「(共127集)」「(作者)」注记），再与本条**灵感标题与 `elements.title_core` 两路**
   比较：整名一致 → `exact`；一方是另一方子串且短边 ≥4 字 → `contains`。短边剥掉
   题材泛词后只剩空/单字（`_GENERIC_TITLE_TOKENS`，「规则怪谈」「重生」「修仙系统」
   这类前缀）不算撞名，长标题近名（《穿成异界废柴后我靠脑洞封神》vs《我在界靠脑洞封神了》）
   也不算——避免「同题材」被误杀。命中 → 结论**至少 `review/medium/score 2.0`**，
   不可能再是 `passed`；**故意不取 `blocked`**：`gate_item` 里 `blocked` 永远 409、
   `force`/`allow_review` 都越不过，而「同名不同故事」（同名 IP 改编、同名不同题材）
   是会长久出现的形态，blocked 会把正常建项锁死；review 才能走第 4 条的
   `force=true + force_reason`（≤200 字、留痕）放行。`unknown` 不动（保住重查通道）。
   24 小时复用路径同样离线复算：老 `passed` 证据命中同名时 append-only 追加一条
   `review` 证据并切 `is_current`，历史行不动；已翻好的 review 再被闸门试探不会
   重复追加（幂等）。背景：W292 的要素判定只看六要素，item 23《剑骨焚天》与懒人听书
   同名作品（`www.lanrentingshu.com/book/88031533`）实质撞车，却因只有 1 个要素被判
   `passed/low`，理由还写着「未出现…实质性要素」。
4. **入口拦截**：`POST /api/inspirations/{id}/create` 在真正新建项目前调用闸门；
   已有同类型项目仍走幂等分支，不重复收费。`blocked` → `ITEM_ORIGINALITY_HIGH`，
   `review` → `ITEM_ORIGINALITY_REVIEW`，`unknown` → `ORIGINALITY_UNKNOWN`，
   重复条目 → `ITEM_DUPLICATE`，均 409 且 body 带 `item_id/originality_status/
   risk_level/check_id/duplicate_of_id`。项目级付费入口由
   `ensure_project_originality` 拦截 `originality_risk=high`（`PROJECT_ORIGINALITY_HIGH`），
   与 W246 的 `PROJECT_FROZEN` 并存，两条都拦。
   **W258 人工放行**：`review` 不是死路——建项目请求可带 `force=true` +
   `force_reason`（必填、非空、≤200 字，否则 422 `ORIGINALITY_FORCE_REASON_REQUIRED` /
   `_TOO_LONG`）。`force` 只能越过 `review`，对 `blocked` / `unknown` / 重复条目**仍然 409**
   （不能越过 high）；放行后项目写 `originality_risk=review` + `originality_check_id`，
   并记 `originality_force_override` 日志（project_id / check_id / reason），不静默放行。
   **W272 人工结论优先，自动重检只升不降**：证据为人工来源（`model` 以 `-manual`
   结尾 / `gate_scope=manual` / `hits_json` 带 `manual:true`，证据表暂无 `source` 列）
   且 `blocked/high` → 直接 409 `ITEM_ORIGINALITY_HIGH`，**不重跑实时检查、不写新证据**，
   `force` 无效；人工 `review/passed` 是下限，机器更弱时只追加 `is_current=0` 追溯行
   （`error` 以 `shadow:` 开头），有效状态与 `is_current` 仍是人工那条，force 按人工
   `review` 判定；机器检出更高风险时按高的处理（fail-closed）。闸门通过后的写入包在
   同一事务里，中途失败回滚并返回 500 `PROJECT_CREATE_FAILED`（不留半截行）。
   `scripts/mark_originality_risk.py` 写人工证据用 `model="w250-manual"` 并带
   `source="manual"` 标记。
   注意：直连 `POST /api/drama/projects` 目前不过原创闸门，闸门入口只有灵感建项目这一条。
   **W295 机器 passed 人工确认（产品口径，依据 W292 回放）**：`passed` 不再自动等于可建。
   当前证据是**机器来源**的 `passed`（`gate_scope` ∈ auto/recheck/item/project 且 `model`
   不以 `-manual` 结尾）→ 建项目必须 `force=true` + `force_reason`，否则 409
   **`ITEM_ORIGINALITY_CONFIRM_REQUIRED`**（body 带 `needs_human_confirm=true`）；
   放行后项目 `originality_risk=passed` + `originality_check_id`，日志
   `originality_force_override` 带 `basis=machine_passed`。人工来源的 `passed`
   （`model` 以 `-manual` 结尾 / `gate_scope=manual`）已确认过，**直接放行**。
   `blocked`/`unknown` 不受影响：即使 force 仍 409（不许任何松动），`review` 仍返回
   旧 code `ITEM_ORIGINALITY_REVIEW`。条目 payload（详情与列表）新增
   `needs_human_confirm: bool`：`review` 恒 `true`；有效 `passed` 且机器来源为 `true`
   （开关关闭时 `false`）；人工 `passed` 为 `false`；`blocked/unknown/unchecked` 为 `false`。
   详情 `originality` 新增
   `evidence_basis: {"fulltext": N, "snippet": M}`（从证据 `error` 的
   `evidence=fulltext:N/snippet:M` 解析，旧证据回退 `hits_json.evidence_source`，
   解析不到返回 `null`，不报错、不加表列）。
   **W336 结构化撞名字段**：`originality` 追加 `title_collision`
   `{count, summary, items}`（无撞名为 `null`；`summary` 形如
   `同名作品：剑骨焚天（www.lanrentingshu.com）`，`items` 每行带
   `url/title/platform/matched_title/kind`，`title` 是候选原始串）。`hits_json` 里被命中的
   候选行同时打 `title_collision: true` + `collision_kind` + `collision_title`。`error`
   里的 `title_collision:<平台>` 只给日志与排障，**前端不得从诊断串里抠信息**。
5. **证据表**：`inspiration_originality_check`（与 `inspiration_item_sources` 分离），
   逐次追加，`is_current=1` 为最新；字段含 `gate_scope`（premise/item/project/manual/auto/recheck）、
   `status/risk_level/score`、`elements_hash/elements_json`、`queries_json/hits_json`、
   `model/prompt_version/latency_ms/cost_cny/error`。命中作品标题/平台/链接/抓取时间/
   命中要素/双方 quote 都在 `hits_json`。
6. **存量字段**：`inspiration_items.originality_status`（`unchecked/passed/review/
   blocked/unknown`，默认 `unchecked`）+ `duplicate_of_id`；`drama_projects.
   originality_risk` + `originality_check_id`。项目原有 `status` 不复用为风险标记，
   冻结仍由 `frozen_at/frozen_reason` 表达。
7. **重新生成**：`adopted` 条目必须显式 `force=true` 且 `reason` 非空，否则
   409 `REGENERATE_FORCE_REQUIRED`；原因写 `InspirationRun.regenerate_reason`，
   不再静默把 `adopted` 改成 `superseded`。
8. **开关**：`ORIGINALITY_GATE_ENABLED` 默认 `true`；测试夹具关闭以免触发真实检索，
   线上不要关。`INSPIRATION_AUTO_ORIGINALITY_CHECK` 默认 `true`，控制「生成后自动检查」，
   关闭后退回「建项目时才查」；它同时受 `ORIGINALITY_GATE_ENABLED` 总闸约束。
   `ORIGINALITY_CONFIRM_MACHINE_PASSED` 默认 `true`：控制「机器 passed 必须人工确认一次」；
   设为 `false` 回退旧口径（机器 passed 可直接建项目，仅应急/回退用）。
   存量标记脚本默认 dry-run，`--apply` 才写库，且只改
   `duplicate_of_id/originality_status` 与项目两列，不删条、不改 `status`：

```bash
cd backend
python scripts/mark_originality_risk.py --db /root/.novel-tts/data/app.db          # dry-run
python scripts/mark_originality_risk.py --db /root/.novel-tts/data/app.db --apply  # 写库
```

   **W336 存量重判**（同名口径上线后翻已存在的 `passed`）：`scripts/originality_title_impact.py`
   默认只读复算并逐条打印「会翻的 / 不动的」与撞名证据；`--apply` 才写库，规则是
   **只翻非人工的 `passed`**（`model` 带 `-manual`、`gate_scope=manual`、`hits_json` 带
   `manual:true` 三处判定的任意一处成立即跳过并在输出里列出），append-only 写新证据
   （`gate_scope=recheck`、旧 `is_current` 置 0）、同步 item 的 `originality_status/updated_at`，
   写库前备份 `<db>.<YYYYMMDD-HHMMSS>.preauth-title`，重跑 0 变更。迁移写出的证据行
   `error` 只带 `title_collision:<平台>`、**不带** `evidence=fulltext:N/snippet:M` 串
   （证据统计从 `hits_json.evidence_source` 回退算，与旧行一致；运行时复用路径仍保留旧串）：

   ```bash
   cd backend
   python scripts/originality_title_impact.py --db /root/.novel-tts/data/app.db          # dry-run
   python scripts/originality_title_impact.py --db /root/.novel-tts/data/app.db --apply  # 写库
   ```

9. **生成后自动检查（W283）**：每日生成流程在 `progress.finish`（run 置 success）之后，
   把本轮新条目交给后台任务逐条串行检查：只查 `duplicate_of_id IS NULL` 且仍为
   `unchecked` 的可见条目，每条一次 6 查询检索（现有并发 3，约 100 秒/条），条目之间
   间隔 2 秒；**不 await、不阻塞生成 run 的 finalize**。结论直接写
   `inspiration_items.originality_status`（`passed/review/blocked/unknown`），证据
   `gate_scope="auto"`。已有任意人工证据（`-manual`）的条目整条跳过，状态不动（W272
   人工结论优先）。检索/判定异常写 `unknown` 并记 `error`，**绝不停在 `unchecked`**；
   进程重启会丢掉在跑的后台任务，对应条目停在 `unchecked`，建项目闸门仍会实时检查，
   不会漏拦。成本量级：每天 3 条 × 6 次检索（并发 3，约 2 波）≈ 5–6 分钟后台时间，
   不占用户等待。

10. **`unknown` 的显式重查（W288）**：`POST /api/inspirations/{id}/originality/recheck`
    （登录态、owner 校验）用于「自动检查落成 `unknown`、闸门又复用结论 24 小时」造成的
    产品死路。规则：
    - **只允许有效结论是 `unknown` / `unchecked`**（有效结论取当前 `is_current=1`
      证据，没证据取条目的 `originality_status`）；`blocked`/`review` 一律 409
      `ORIGINALITY_RECHECK_NOT_ALLOWED`（reason=`status_not_recheckable`），
      **不发起外部检索、不写证据**；`review` 走建项目 `force`，`blocked` 只能人工改判。
    - **有人工证据的条目一律 409**（reason=`manual_evidence`，带 `check_id`）；
      重复条目 409 `ITEM_DUPLICATE`。
    - 重查**跳过 24 小时复用**，跑完整检查（含外部检索），写新证据、旧行
      `is_current=0`，`gate_scope="recheck"`。
    - 同一进程内同一条目并发重查 → 409 `ORIGINALITY_RECHECK_IN_PROGRESS`；60 秒内
      重复 → **429** `ORIGINALITY_RECHECK_TOO_FREQUENT`（带 `Retry-After` 与
      `retry_after_seconds`）。限流状态在内存里，多 worker 部署只挡本进程，需要跨进程
      限流时再上 Redis/DB。
    - 返回 200：`{item_id, originality_status, risk_level, check_id, elapsed_ms,
      candidates, error, gate_scope, min_interval_seconds}`；`candidates` 是本次可用
      外部候选数（库内命中不算）。
    - 已知边界：若检索对这条内容本身召回差（查询构造过长、搜索模型不触发 web_search），
      重查会再次得到 `unknown`；接口负责「允许重试并如实报失败」，不保证每次重查都有结论。

### 来源退避（403 / 429 / 超时自动降频）

源站有反爬，失败后**不会**按原周期重试，而是按连续失败次数推迟下一轮抓取：

- 1 个周期 = 24 小时（一次每日调度窗口）；连续失败 n 次 → 推迟 `min(n, 6)` 个周期
  （1、2、3、4、5、6 周期，最多 6 天）；任意一次成功 → 该来源退避状态清零；
- 429 带 `Retry-After`（秒数或 HTTP-date）时**优先按它**，夹在 `[60s, 6 天]` 内；
  没有该头则按上面的周期曲线；
- 退避期内的来源在自动/补跑运行中**直接跳过、不发起请求**（频率只会更低，不会更高）。
  运行日志里分别写 `[inspiration] 退避跳过来源 ...`（跳过）与
  `[inspiration] 来源失败 ...`（真失败），便于区分「被降频」和「真抓不到」；
- 手动触发（「立即生成」/「重新生成」/运行记录的「重试」）**强制重试**退避中的来源，
  响应体带 `backoff_bypassed`（来源 id/名称/连续失败次数/下次可抓时间）与
  `backoff_notice` 说明，运行日志同时写「手动强制重试：绕过 N 个退避中的来源」；
- 全部启用来源都在退避中时，本轮直接失败并给出「最早 X 可再抓」的说明，不再空打源站；
- 状态持久化在 `app_settings`（key=`inspiration_source_backoff`）的单行 JSON，
  进程重启不丢，也不新增表/列，旧库无需迁移；来源被删除时状态会被顺手清理；
- 来源列表接口在原字段之后追加 `consecutive_failures`、`next_fetch_at`（下次可抓
  时间，UTC，格式同其它时间字段）、`in_backoff`、`last_error_kind`
  （`http_429`/`http_403`/`http_5xx`/`http_4xx`/`timeout`/`network`/`config`/`other`），
  既有字段不变，前端不改也不会坏；手动「测试抓取」成功会清掉该来源的退避状态
  （证明站点已恢复，下一轮自动运行重新纳入）。W145 起：失败但未分类时来源行落
  `other`（不再留空被旧退避类型覆盖）；来源当前为 `ok` 时不回退显示退避 JSON 的
  历史失败类型。

### 尺度字段按内容推断（W79）

选题卡里的**集数 / 时长 / 视觉风格 / 画幅 / 小说章数与单章字数**不允许写死：
`DISTILL_PROMPT` 不再给「默认值」措辞，示例 JSON 的值全部改成占位符（形如
`"<按叙事容量推断>"`）并明确写「只是格式示意、禁止照抄」，另要求模型在
`inference_notes` 里逐项写明推断依据（题材叙事容量、爽点密度、投放平台与受众、
同类密度等）。代码侧（`services/inspiration/distill.py`）再加一道自检：

- 命中示例占位符、四项中 ≥3 项等于旧版写死默认（10 / 90 / 2D国漫厚涂 / 9:16；
  单项 9:16 是竖屏短剧的合法结论，不单独判罚）、数值越界（集数 5–200、时长
  30–600 秒、画幅限 `9:16/16:9/1:1/4:3/3:4`）或 `inference_notes` 缺失/未覆盖 →
  先按原有机制重试（最多 2 次）；
- 重试后仍不合格则**放行但标记**：`inference_missing=True` + `inference_missing_fields`
  清单（不因一个数字废掉整次付费运行）；占位符/非数值会被清掉、越界值夹到边界，
  绝不让 `"<按内容推断>"` 这类字符串落库（一键创建会 `int()` 它）；
- 推断依据与标记作为附加键写进 `inspiration_items.drama_payload_json`
  （`inference_notes` / `inference_missing` / `inference_missing_fields`），创建侧只读
  固定键，既有字段与接口不变。

**两个 `theme` 不是一回事**（W84）：顶层 `theme` 是「核心情绪价值」，一句话、≤40 字；
`novel_payload.theme` 是「小说主题正文」，300–800 字完整段落（人物处境 + 核心冲突 +
走向）。prompt 里显式分列两者并用不同占位符（`"<300-800 字小说主题正文，不是一句话>"`），
校验失败信息也点明「是主题正文，不是顶层一句话」——此前仅写 43/51 字导致的失败即源于
这个同名歧义。

### api 搜索源的「有证据才算成功」（W139，仅 magpie 旧路）

> W382 起默认通道是本地 SearXNG（`INSPIRATION_SEARCH_PROVIDER=searxng`），本节描述的
> `web_search_call`/`no_tool_call`/`no_sources`/`provider_quota` 语义**只对
> `INSPIRATION_SEARCH_PROVIDER=magpie` 的回滚路生效**；SearXNG 通道没有「模型有没有调工具」
> 这层不确定性，失败按上文的 `timeout/network/http_json_error/config_error/no_results` 分类。

magpie 的 web_search 是网关内置工具，**失败时也返回 HTTP 200**（`error=null`），只把
reasoning + 模型正文返回、不带任何 `web_search_call`。实测到的上游原因形如
`search failed: deepseek/deepseek-flash: out of its allowance until 05:30 UTC+0`
（搜索后端额度耗尽，网关不把它当 HTTP 错误）。因此采集层按**结构**判定，不把模型正文当结果：

| 网关返回 | 判定 |
|---|---|
| 有 `web_search_call.action.sources` → 有 URL | 成功（经标题补抓后入库） |
| 有 `web_search_call` 但 `sources` 为空 | 失败 `no_sources`（执行了搜索但没有来源） |
| 完全没有 `web_search_call` | 失败 `no_tool_call` / `provider_quota`（正文含额度/限流字样时） |

失败信息会附上网关侧正文摘要（≤160 字），运维在来源列表 `last_error` 里能直接看到上游原因。
`tool_choice` 实测**不被网关采纳**（响应里恒为 `auto`），所以无法强制模型调用工具，只能按上述
结构判定并在上游恢复后重试。

`no_tool_call` / `no_sources` / `provider_quota` 属**网关侧失败**：不计入来源的连续失败次数，
只做 30 分钟短间隔重试（`backoff.PROVIDER_RETRY_SECONDS`），避免一次上游故障把来源推到 6 天退避。
实测（2026-12-11）上游原始错误为 `search failed: deepseek/deepseek-flash: out of its allowance
until 07:32 UTC+0, not asked`——搜索后端是 gateway 侧的共享额度池，**滚动恢复**（同一天内从
05:30 变到 07:32），不是固定日切；额度耗尽期间我们无法用改代码修好，只能如实报错等其恢复。
手动「测试抓取」与自动运行**同一套**状态回写（`last_fetch_at/last_status/last_error`），
失败只记实况、不累计次数也不清退避；**只有真抓到条目才清退避**。

### 接口（`/api/inspirations/*`、`/api/drama/*`）

| 接口 | 说明 |
|---|---|
| `GET /api/inspirations` | 灵感库列表（分页/筛选/排序） |
| `GET /api/inspirations/stats` | 灵感计数（顶栏胶囊用；口径见下「灵感计数口径」） |
| `GET /api/inspirations/status` | 当前状态（是否运行/熔断/下次运行时间） |
| `POST /api/inspirations/generate` | 手动立即生成 |
| `GET /api/inspirations/{id}` | 灵感详情（含来源证据） |
| `PATCH /api/inspirations/{id}` | 编辑灵感 |
| `POST /api/inspirations/{id}/reject` | 淘汰 |
| `POST /api/inspirations/{id}/originality/recheck` | 对 `unknown`/`unchecked` 条目显式重查原创（W288，60 秒限流） |
| `POST /api/inspirations/{id}/regenerate` | 重新生成 |
| `POST /api/inspirations/{id}/create` | 一键创建小说/漫剧（`target_type=novel|drama`） |
| `GET/POST /api/inspirations/sources`、`PATCH/DELETE .../{id}`、`POST .../{id}/test` | 来源 CRUD + 测试抓取 |
| `GET /api/inspirations/runs`、`GET/POST .../{run_id}`、`POST .../{run_id}/retry` | 运行记录 + 重试 |
| `POST /api/inspirations/reset-circuit` | 重置熔断 |
| `POST /api/drama/projects`、`GET /api/drama/projects/{id}` | 漫剧草稿创建/查询 |

`GET /api/inspirations` 与 `GET /api/inspirations/runs` 的分页参数 `page_size` 默认 20、
上限 100：**传 >100 时静默按 100 返回**并在响应回显实际 `page_size`（W325，避免前端多传
导致 422、顶栏计数不显示）；`<=0` 或非数字仍 422。

所有 `INSPIRATION_*` 配置项在「系统 → 设置 → 灵感」分组中管理。

#### 灵感计数口径（`GET /api/inspirations/stats`，W277）

只读聚合：一次请求跑 4 个 `COUNT`，**不拉行、不拉列表**；权限与 `GET /api/inspirations`
同源（普通用户按 `owner_user_id` 隔离，admin 统计全部）。返回
`{"total", "pending", "adopted", "duplicate_count"}`。

| 字段 | 口径 | 与列表接口的关系 |
|---|---|---|
| `total` | 当前用户、`duplicate_of_id IS NULL` 的条数（状态不限） | 等于 `GET /api/inspirations` 不带参数时的 `total` |
| `pending` | 「待评估」：`status='new'` 且 `duplicate_of_id IS NULL` | 等于列表页筛选「待评估」（`?status=new`、`include_duplicates` 默认 false）的 `total` |
| `adopted` | `status='adopted'`，**含被合并的重复项** | 列表默认视图不含重复项，故该值**可能大于**列表里可见的「已采用」行数 |
| `duplicate_count` | `duplicate_of_id IS NOT NULL` 的条数 | 对应列表 `include_duplicates=true` 相对默认视图多出的行数 |

`adopted` 含重复项是明确取舍：一条灵感若已被合并但状态是 `adopted`，仍应计入「已采用」，
不能被合并口径吞掉。`pending` 则相反——它必须与列表页「待评估」筛选**逐条一致**，所以重复项不计。
`backend/tests/test_inspiration_stats.py` 锁住以上四条，外加跨用户零泄漏、空库返回 200 全 0。

### 数据表（`backend/app/db/models.py`，旧库启动时自动建表/补索引）

`inspiration_sources`、`inspiration_runs`、`inspiration_items`、`inspiration_item_sources`、
`drama_projects`，以及 W255 的 `inspiration_snapshots`、`inspiration_snapshot_runs`。
相比 `docs/inspiration-ps.md` §6 的 DDL，实现时额外加了七列
（均为可空/带默认，纯增量，旧库启动时自动 `ALTER TABLE` 补列，存量行为空）：

| 表.列 | 用途 |
|---|---|
| `inspiration_runs.stage_timings_json` | 各阶段耗时，供运行详情弹窗展示 |
| `inspiration_runs.llm_model` | 本次运行使用的模型名，供灵感详情「生成信息」展示 |
| `inspiration_runs.regenerate_from_item_id` | 「重新生成」时指向被替代的旧条目 |
| `inspiration_runs.query_plan_json` | W248 每轮 query 矩阵（`{date, queries:[{query,channel,window,genre}]}`），供指标脚本复算周覆盖 |
| `inspiration_items.demand_cell_id` | W248 该条目来自哪个需求格（题材×主标签×受众×渠道）；W327 格子驱动路径写 `form|l1|l2`（如 `manju|言情`） |
| `inspiration_items.duplicate_of_id` | W248 跨天三通道命中的更早条目 id；保留最早、不删条，`status` 仍为 `new`（`superseded` 只表示被重新生成覆盖） |
| `inspiration_sources.last_error_kind` | 最近一次失败的机器可读类型（W143）：`timeout`/`http_429`/`no_tool_call`/`no_sources`/`provider_quota`…；失败但未分类落 `other`，**成功清空为 `''`**。手动「测试抓取」与自动采集两条路径都写它；`GET /api/inspirations/sources` 的 `last_error_kind` **优先读本列**，为空且来源当前非 `ok` 时才回退退避 JSON（兼容升级前的老数据）；列类型 `VARCHAR(32) NULL`，无默认值，旧库启动自动补列、存量行保持 NULL（不按错误文本猜类型） |

### 已知边界

- 「一键创建小说」只创建小说任务（`CreationJob`，状态 `draft`），不会自动开始写作；
- 抓取只保存标题 / 链接 / ≤300 字摘录，不存全文；无发布时间或无摘录的信号保留但在打分时降权；
- 「主题去重」按 `sha256(题材大类 + 核心主题词)` 比对近 `INSPIRATION_DEDUPE_DAYS` 天的灵感；
  编辑题材后 `dedupe_key` 不重算；
- 来源站返回 403/429/超时按「来源退避」降频（见上文），退避状态推进时不额外烧 LLM；
  退避只推迟**抓取**，不改变选题/打分逻辑；手动「测试抓取」不计入退避失败次数
  （避免连续点测试把来源推到更长的退避期）；
- **搜索结果的标题/摘要来源**（W382）：SearXNG 通道**自带** `title`/`content`，直接入库，
  不补抓整页——采集侧没有补抓慢尾巴；只有原创性/专名查重通道在**摘要为空**时才做一次
  受 SSRF 防护的兜底补抓（逐字引用必须有摘要可比对）。
  `provider=magpie` 的旧路不同：web_search 只返回结果 URL、不带标题/摘要，因此会对每条
  结果 URL 做一次轻量抓取（只取 `<title>` + meta description，单条 10s、并发 5、全程 60s
  预算），失败或超预算时回退为「URL 当标题、摘录为空」。两条路的共同结果是：摘录可能为空、
  标题可能是链接，打分时这类信号会因「无摘录」降权。

---

## 起名（naming，P0）

确定性起名内核：**零 LLM、零网络**，只跑本地词库 + `random.Random(sha256 seed)`。
接口契约见下文「API」，前端组件是 `frontend/src/components/NamingTab.tsx`
（W396，只调用 `kinds` / `generate` 两个端点，不读台账接口）。

### 技术文档

起名内核、占位符契约、`name_ledger`、小说 / 漫剧接入与前端落地的权威说明见
[`docs/naming-module.md`](docs/naming-module.md)（含 10 类词库与许可、确定性 seed、
L0/L2 校验、台账唯一性口径、导出/合成闸门、验收命令）。本 README 只保留面向使用者的摘要。

### 10 类 kind

| kind | 含义 | 质量档 | 可用候选（快照） | `valid_filters` |
|---|---|---|---|---|
| `P` | 人名 | core | 20000（组合上界，cap 值） | `gender, era, tone, surname, length` |
| `SECT` | 宗门/门派 | core | 637 | `era, tone, length` |
| `ORG` | 组织/公司 | core | 575 | `era, tone, length` |
| `PET` | 宠物 | core | 378 | `tone, length` |
| `BEAST` | 妖兽/怪兽 | core | 480 | `tone, length` |
| `PLACE` | 地名 | core | 808 | `era, tone, length` |
| `SKILL` | 功法/技能 | trial | 9047 | `tone, length` |
| `ITEM` | 法宝/道具 | trial | 1044 | `tone, length` |
| `TITLE` | 称号 | trial | 1002 | `tone, length` |
| `WORK` | 书名/剧名 | trial | 3477 | `tone, length` |

core = 每类过滤后可用候选 ≥200（`GET /api/naming/kinds` 实时算，改了词库就变）；
trial = 先可用后扩。`available_count`：`P` 给组合上界（封顶 20000），模板类给过滤后真实条数。

### 确定性

- **禁用 Python `hash()`**：seed = `sha256` 派生。显式传 `seed`（数字/字符串都收，对外回显
  32 位以内 int）时用该值；不传则 `sha256(owner|slot|batch|naming_version|stage_version)`。
- 全部候选排序显式（不靠 dict 序/随机顺序），`random.Random(seed)` 单流。
- `naming_version` = 全部词库文件（`weights.json` + `person_names.json` + 10 个 bank json + `homophones.json`）
  按 `name\x00sha256` 排序后再 sha256；随 `kinds`/`generate` 返回并写入台账。
  P0 **不存历史词库快照**，所以跨版本只能保证「同版本可复现」；台账里的 `naming_version`
  是 P1 复现的锚点。

### P（人名）：真实名字组合驱动

- 给定名不再是「逐字按边际字频独立抽样」：`person_names.json` 存的是语料里**整条出现过的**
  名字组合（1 字名池 / 2 字名池，按性别与年代分池，只存组合 + 聚合频次、不含语料原文）。
  现代池来自 Gender 120W 语料剥姓后的组合，古风池来自 Ancient 25W 语料剥姓后的组合；
  两字名必须是语料里真实出现过的双字组合，不再由两个独立的字拼出来。
- 抽样权重 `freq**0.5` × 性别权重（主池 1.0 / 中性 0.6，无性别时 male/female 1.0、neutral 0.8）
  × 年代权重；候选分 = 0.5×组合分 + 0.5×姓氏分，再叠加气质/年代/多音字/已用名调整。
- 同批多样性（硬上限）：同一给定名 ≤ `max(2, ceil(count/5))`（10→2、20→4、30→6、50→10）；
  同一姓氏 ≤ 2（count≥40 时 3），因为姓氏池比给定名池大得多。**用户显式指定姓氏时上限放开为
  count**（否则「史×4」之后就凑不满）。
- 随机取姓只用 `weights.json` 里 `freq>=30` 的 267 个姓 + 30 个复姓白名单（`SURNAME_MIN_FREQ` /
  `COMPOUND_SURNAMES`）。语料姓氏表 1074 条，尾部 freq=5 多是分词噪声（蕾/京/藤/飞），不过滤会
  起出「蕾晨光」；复姓在语料里几乎全是 freq=5，靠白名单补回。
- `person_names.json` 与 `weights.json` 一样 fail closed：sha256 硬编码在 `banks.py`，
  文件被改动即加载失败（`banks_unavailable` / 503）。

### 六级过滤

| 级 | 规则 |
|---|---|
| ① 常用字 | 只作用 `P` 的用字池（语料自动派生是唯一带进生僻字的入口）。官方 3500 字表离线拿不到，**改用 120 万语料派生的 2437 字常用集**（偏离已在 report 写明）；其余 9 类词根 100% 人工词库，不做字表闸 |
| ② 多音字 | `pypinyin(heteronym=True)`，命中降权（`-8`），**不删**；`polyphone` 是候选上的**恒定布尔字段**（命中 true、未命中 false），不进公开 `tags` |
| ③ 谐音/歧义 | 84 条手写黑名单，整名无声调音节 2–3 音节滑窗匹配，命中即弃 |
| ④ 禁词 | 复用 W388 `inspiration/cliche_names.py`，生成侧**整名相等**（不误杀 `陆沉舟`/`林晚晴`/`楚风吟`）；自由文本才子串。另把 青/玄/天/云/霄/辰/轩/凡/婉/雪 从 `P` 主用字池剔除 |
| ⑤ 已用名 | 跨项目只软降权（`-25` + `used_name_avoided`），不阻断；`exclude`/`used_names` 才是硬排除 |
| ⑥ 去重 | 同批归一化去重；同项目重名由台账硬拦（`name_conflict`） |

公开 `tags` 只放语义标签（`tone:*` / `era:*`）；内部备注（`polyphone`、`used_name_avoided`、
`tone_mismatch`）只写进 `why`，前端不用再过滤兜底。

模板类（除 P 外 9 类）同批多样性由**选择阶段的硬限量**保证：每个 part（词根/后缀）在同一批里
出现次数 ≤ `max(floor, ceil(count/该 part 条目数))`；`count≤30` 时 `floor=1`（同一批不会出现
紫府×2、剑骨×2、霜岚×2），`count≥40` 放宽到 2（SECT 这种「词根数≈count」的库否则会卡在 49 个）。
相邻 part 直接拼接且首尾同字（空山+山→空山山、经+经→霜经经）在**枚举阶段**就被剔除；
叠字模板 `{char}{char}`（咕咕/啾啾）是同一 part 重复，不受该规则影响。

`PET`（W403）另外做了两条同批上限（只对 `PET` 生效）：叠字（两字且首尾同字，含别名里的糖糖/球球）
整批 ≤ 约 `count/3`（非叠字不够填满时才补）；首字/尾字各 ≤1（`count≤30`）或 ≤2（`count` 49/50），
词库池小到 `< 3×count` 时自动放宽。词库有 8 个模板（叠字、整体别名、`小X`、`阿X`、`X宝`、`X崽`、
`X球`、`X儿`）加食物/物件类两字别名，`available_count` 378（W397 时 225）。

拼音（W403）：候选的 `pinyin` / `tone_pattern` 不再直接取 `pypinyin` 默认音。
- 姓氏位用人工核对的 `SURNAME_TONE_UNIT`（24 个单字多音姓：单 shàn、解 xiè、曾 zēng、仇 qiú、
  区 ōu、查 zhā、乐 yuè、盖 gě、召 shào、种 chóng、繁 pó、朴 piáo、缪 miào、覃 qín、翟 zhái、
  秘 bì、任 rén、华 huà、应 yìng、卜 bǔ、过 guō、藏 zàng、祭 zhài、燕 yān）+
  `COMPOUND_SURNAME_TONE_UNIT`（尉迟 yù chí、令狐 líng hú、长孙 zhǎng sūn、澹台 tán tái），
  只覆盖姓氏位，名字部分仍按词语读音（`曾长风` = zēng cháng fēng）。
- 词库/名字位用 `WORD_TONE_UNIT`（长 X 系列、重楼/重阳、朝阳/朝辉/朝晖/朝霞、无相 wú xiàng、
  旋风 xuàn fēng 等）+ `GIVEN_CHAR_TONE_UNIT`（名字位 长=cháng、朝=zhāo），最长词优先匹配；
  未覆盖的词仍走 `pypinyin`。
- `polyphone` 语义不变：只表示**名字部分**有多音字；姓氏位多音（覃/仇）不抬高该布尔（读音已由姓氏表确定）。

`era`/`tone` 是**软筛选但有硬收窄**：用字池收窄后不足 12 字就放弃收窄（候选打
`era_mismatch`/`tone_mismatch`），宁可给近似结果也不报错；数量凑不够 `count` 则抛
`insufficient_candidates`（**不静默少给**）。`PET`/`ITEM` 等模板类按过滤后真实条目数判断。

### 名称台账 `name_ledger`

- 表：`backend/app/db/models.py` 的 `NameLedger`（`create_all` 建表 + 启动时幂等建索引，**零迁移**）。
- 唯一性：`(owner_type, owner_id, slot)`（`ux_name_ledger_slot`）+ 部分唯一
  `(owner_type, owner_id, normalized_name) WHERE superseded = 0 AND name IS NOT NULL`
  （`ux_name_ledger_active_name`）。DB 侧兜底，service 侧先判再写。
- 写入幂等：同槽同名只同步 `locked`/展示字段，不产生新行；换名把旧行标 `superseded=1` 留痕；
  锁定槽位换名 → `slot_locked`（错误文案带当前名字）；`clear` 把槽位回成未定名（`name=NULL`，历史留痕）。
- 手填名只拒 `{{` / `}}` / 控制字符（`invalid_name`）——**台账不再查禁词**
  （整词子串会误杀正常名字）。台账不提供「某名是否被全局用过」的查询：`owner_user_id` + 项目过滤，
  跨用户/跨项目不阻断。
- `normalized_name` 只在库里比对，**不对外返回**。
- `inspiration_items.name_slots_json TEXT NULL`（槽位规格预留，UI 不可写）；加进
  `db/session.py` 的补列清单，旧库启动自动补列、存量 NULL，`init_db()` 连跑两次幂等。
- 旧 31 条灵感（`name_slots_json` NULL）与新表无关，行为不变。

### API（`backend/app/api/naming_routes.py`，前缀 `/api/naming`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/naming/kinds` | `{items:[{kind,label,valid_filters,quality_tier,available_count,length_range}], naming_version}` |
| POST | `/api/naming/generate` | body `{kind,count,gender?,era?,tone?,surname?,length?,exclude?,seed?}` → `{candidates,seed,naming_version,quality_tier}`，**不写库** |
| GET | `/api/naming/ledger?owner_type=&owner_id=` | 读台账（可 `include_superseded=true`） |
| PUT | `/api/naming/ledger/{owner_type}/{owner_id}` | body `{slot,kind,name?,tone?,tags?,locked?,source?,seed?,naming_version?,stage_version?,action?}`，`action` = `write`(默认)/`lock`/`unlock`/`clear` |
| GET | `/api/naming/ledger-names?owner_type=&owner_id=` | 本项目活跃名字列表（给「优先避开」用） |

- `count` 1–50（前端固定 10/20/30）；`length` 按 kind 校验（`P` 2–3，模板类各异，见 `kinds` 的
  `length_range`）。越界报**中文可读文案**（如「人名的字数只能是 2–3 字」「姓氏「欧阳」放不下
  2 字的名字」），不出现 `P`/`SECT` 这类类别代码；机器错误码（`invalid_filter_value` /
  `invalid_surname`）保持不变。
- 性别/年代英文别名归一：`male/female` → 男/女；`modern/ancient/xianxia` → 现代/古风（`xianxia` 走古风）。
- 错误码 → HTTP：`invalid_kind`/`invalid_filter`/`invalid_filter_value`/`invalid_name`/`invalid_surname`/`invalid_count` = 400；
  `insufficient_candidates`/`name_conflict`/`slot_locked` = 409；`banks_unavailable` = 503。
  body 形状 `{"detail":{"code":...,"detail":...}}`。
- 归属：`inspiration` 校验条目 `owner_user_id`（admin 放行，404 不存在 / 403 越权）；
  `novel`/`drama` 复用 `get_project_for_user`。

### 词库与许可

- `backend/app/resources/naming/weights.json` 约 61 KB + `person_names.json` 约 61 KB，只存
  **聚合统计**（姓氏频率、单字权重、气质/年代标注，以及真实名字组合 + 频次），
  **语料原文不进仓库、不进 SQLite**；生成脚本 `backend/scripts/build_naming_weights.py`
  记录源 URL/commit/取用文件（`--names-out` 产出 person_names.json）。
- 来源：`Chinese-Names-Corpus`（Apache-2.0）+ `random_chinese_fantasy_names`（MIT）词根作种子 + 手补。
  `gushi_namer` / `funNLP` 无 LICENSE，只借抽象规则（取字位/声调），条目与代码一律未取用。
- 许可载体：`third_party/naming/<repo>/LICENSE` 原文 + `SOURCE.md`（URL、commit、取用日期、取用文件）；
  根 `NOTICE` 汇总。`weights.json` 伴随说明标 "Derived from Chinese-Names-Corpus (Apache-2.0)"，不挂自有产权。
- **fail closed**：`weights.json` 与 `person_names.json` 的 sha256 硬编码在
  `services/naming/banks.py`，不符即加载失败（503）。
- 诗词出处字段 P0 未做（需逐字核验，前端 `source` 仅诗词类展示）。

### P0 明确不做

- 三才五格、纯随机拼字、LLM 起名、诗词整句硬截两字、语料原文入库；
- 跨版本词库快照复现（P1）、`force` 覆盖锁定、全局「这名字被用过吗」查询；
- 灵感占位符与小说/漫剧的自动接入（后续单）。

### 测试

`backend/tests/test_naming_core_w393.py`（19）、`test_naming_ledger_w393.py`（15）、
`test_naming_api_w393.py`（11）：跨 `PYTHONHASHSEED` 逐字节一致、10 类各能出候选、
core 类 `available_count ≥200`、禁词不误杀三字名、多音字标注、谐音拦截、`insufficient`、
台账冲突/幂等/锁定/归属隔离、旧库迁移连跑两次、weights sha 篡改即失败、许可文件存在。
已知粗糙点：`TITLE` 的 `{mod}{role}` 组合会出「九真人/魔真人」这类偏生硬的称号（trial 可接受）；
`P` 偶有叠字名（`芬芬`）；`PET` 的憨系/`length=3` 池小，count 较大时首尾字会放宽重复，
`萌`/`凶萌` 配 `length=3` 会报 `insufficient_candidates`（词库里三字别名只有 12 个且全标憨）。
拼音覆盖是人工白名单，新增多音词（长/重/朝/行/乐/藏 等）要同步登记进 `filters.py`，否则会退回默认音。

---

## 安全策略摘要（生产环境必须满足）

| 策略 | 检查时机 | 行为 |
|---|---|---|
| `JWT_SECRET` 仍是 `change-me*` | 启动 + ENV=prod | 启动失败 |
| `SEED_ADMIN_USER=PASS == admin/admin` | 启动 + ENV=prod | 启动失败 |
| `DISABLE_AUTH=true` | 启动 + ENV=prod | 启动失败 |
| 默认 admin 密码登录 | 请求 + ENV=prod | 403 |
| `GET /api/providers` 返回明文 API Key | 响应 | 全部脱敏为 `***LAST4` |
| 日志写明文密码 / API Key | 日志 | 绝不写（仅写 username + 已创建事件） |
| 跨用户访问项目 / build / 媒体 | 请求 | 403 |
| 任意登录用户列项目 | 请求 | 按 owner 过滤（admin 例外） |
| `await file.read()` 后再判大小 | 请求 | 改为分块累加，超限立即 413 |
| ZIP-bomb / 异常解压比 | 请求 | declared/actual > 100x 时 400 |
| 未配置 / 错误 `X-DSH-Token` 访问 `/api/agent/*` | 请求 | 503（未配置）/ 401 |
| 插件密钥泄漏 | 响应 | `/api/agent/*` 只返回业务字段，绝不回显 S3/LLM Key |

---

## 验收项对照

- ✅ **一条命令启动**：`./start.sh`，监听 `127.0.0.1:28000`
- ✅ 浏览器可跑完"输入 → 识别 → 生成 → 试听 → 下载"全流程
- ✅ 后端单进程 Python：`ps aux` 只看到 1 个 uvicorn，前端用 StaticFiles 挂载（无 Node 进程）
- ✅ 多厂商并存：MiniMax / Doubao / OpenAI 兼容 / 自定义 OpenAI 兼容端点
- ✅ 多用户隔离：alice 看不到 bob 的项目 / build / 媒体
- ✅ API Key 全链路脱敏：响应一律 `***LAST4`，占位符写入保留原 key
- ✅ 生产环境启动门槛：默认凭据直接阻断，不靠标志位
- ✅ 段级 TTS 缓存（跨 Build / 跨段复用）
- ✅ 后台任务 checkpoint 可中断恢复（prepare_project 写到 `progress_json`）
- ✅ Build 取消幂等：重复取消不会破坏状态
- ✅ 生成 MP3 / ZIP 可下载：`/media/build_<id>_ch<NNNN>.mp3` 或 `_all.zip`
- ✅ 质检按完整章节 MP3 时长计算：可跨段跳过 ID3 标签；旧构建首次打开详情时用段级时间轴或本地 MP3 修正时长、总时长和质检报告，无需重新合成
- ✅ `data/**` 完全 `.gitignored`（含 db / 上传文本 / ZIP / cache）
- ✅ 后端测试覆盖文件导入校验与后台任务恢复；运行命令见「启动步骤」

---

## 已知限制

1. **TTS 音频按帧拼接**：章节 MP3 会剔除段内 ID3 标签及尾部元数据，清除失效的段级时长索引，并保持同一厂商预期的采样率和声道模式。若上游返回不同音频配置，MiniMax 构建会明确失败，避免交付浏览器无法播放的音频。
2. **LLM JSON mode 鲁棒性**：LLM + 3 次重试 + 温度递增，在 100+ 测试中成功率约 97%；极端失败时会抛 HTTP 500（前端弹窗），无自动降级。
3. **不做流式合成**：所有段 TTS 完成后才返回最终 MP3（单请求 600s 超时足够）。如需体验更好可以加 WebSocket / SSE，本 v1 不做。
4. **后台任务仍按单进程部署**：`JobTask` 在数据库中记录心跳，重启后会检测过期任务并尝试从 checkpoint 恢复；当前没有跨多实例共享的任务队列。
5. **角色去重只两两组合**：N 个角色产生 N(N-1)/2 对。超过 30 角色时单次调用 token 会较大，可以后续拆批。
6. **官方音色清单**：豆包内置清单位于 `backend/app/ai/providers/doubao/tts.py`；MiniMax 普通话音色清单位于 `backend/app/ai/providers/minimax/system_voices_zh.json`，并结合官方系统音色查询接口补充。加载与动态补充都会过滤掉粤语等非普通话音色，保证音色库只含普通话。
7. **依赖策略**：运行依赖见 `requirements.txt` 和 `requirements.lock`，开发测试依赖见 `requirements-dev.txt`；CI、Dependabot 与依赖审计配置位于 `.github/`。

---

## 成本预估（参考 MiniMax / 豆包官网公开定价）

### LLM（按 ~¥15/百万 tokens 粗略估算）
以一段 3000 字小说为例：
- 纠错 1 次：in ~4k / out ~4k → 8k tokens
- 角色 1 次：in 4k / out 0.3k → 4.3k
- 去重 1 次（8 角色 28 对）：in 2k / out 0.5k → 2.5k
- 对白归属 1 次：in 6k / out 2k → 8k
- 切章在本地执行，不消耗 LLM tokens
- 音色推荐 1 次：in 3k / out 0.5k → 3.5k
- **合计 ≈ 26k tokens × ¥15/1e6 ≈ ¥0.39**（每章，仅供粗估）

### TTS（以官方实时价格为准）

豆包估算按约 **0.0003 元/字**；MiniMax `speech-2.8-hd` / `speech-2.8-turbo` 分别约 **¥3.5 / ¥2.0 每万计费字符**，汉字按两个计费字符估算。构建弹窗仅对豆包展示原有费用估算；MiniMax 请以官方账单为准。
按「文本字符数（含标点）」计费，基数就是实际下发给 TTS 的正文/对白/标题文本：
- 3000 字小说 ≈ **¥0.9**
- 10 万字中篇 ≈ **¥30**

> - 逐段**语音指令**（`context_texts`）的文字官方明确**不计费**，写多长都不涨钱。
> - 单价可在 `DOUBAO_TTS_PRICE_PER_CHAR` 调整；「合成预估」面板会直接显示预估费用。
> - 段级缓存命中的段落不重复调用上游，实际费用只会更低。

**合计 3000 字约 ¥1.3**（LLM 粗估 ¥0.39 + TTS 粗估 ¥0.9）。长文建议：
- 识别前检查章节标题；异常长的单元会按段落拆到约 3 万字符以内
- 同一章音色试听后再合成，避免反复重跑
- 保存 project_id，重跑合成（不重跑 prepare）能省 LLM 费

---

## 升级与数据迁移（不会丢数据）

`start.sh` 默认把运行时产物放在项目目录外的 `$NOVEL_TTS_HOME`
（默认 `~/.novel-tts/`）。`git pull` 不会覆盖该目录中的数据和配置；旧部署若仍把数据放在仓库内，请先按下文迁移。

```
项目目录                              运行时产物（保留）
├── deploy.sh                         ~/.novel-tts/
├── start.sh                          ├── .env               ← API Key、JWT_SECRET
├── backend/                          ├── .venv/             ← Python 依赖（venv）
├── frontend/                         └── data/
└── ...                                   ├── app.db          ← SQLite 主库
                                          ├── audio/         ← 生成的有声书
                                          ├── logs/          ← app.log / stdout
```

### 查看当前生效路径
```bash
./start.sh --paths
# 输出示例：
#   NOVEL_TTS_HOME : /home/yourname/.novel-tts
#   DATA_DIR       : /home/yourname/.novel-tts/data
#   ...
```

### 升级流程（推荐）

代码提交并推送到 `main` 后，运行中的服务不会自动更新。这台服务器由用户在准备好时手动执行：

```bash
bash /opt/audio-book/reinstall.sh
```

其他部署环境可在项目目录中运行：

```bash
cd /path/to/audio-book
./deploy.sh
```

`deploy.sh` 要求工作区没有未提交修改，只接受 `origin/main` 的快进更新；随后执行 `npm ci`、`npm run build`。如果 `audio-book.service` 已启用，它会先停 systemd 服务、安装后端依赖、再启动服务；未启用 systemd 时回退到 `start.sh --restart`。最后按 `.env` 中的监听地址和端口轮询 `/api/health`。这台服务器的 `/opt/audio-book/reinstall.sh` 是调用仓库内 `deploy.sh` 的本地入口。

手动升级时也要重建前端；systemd 托管时用 `systemctl restart`：

```bash
git pull --ff-only origin main
(cd frontend && npm ci && npm run build)
sudo systemctl restart audio-book
# 未使用 systemd 时： ./start.sh --restart
```

`.env`、数据库、音频和训练样本默认在 `$NOVEL_TTS_HOME` 下，不受仓库内的快进拉取影响。

### 把数据放到别的盘
```bash
export NOVEL_TTS_HOME=/mnt/ssd/.novel-tts
mkdir -p "$NOVEL_TTS_HOME"
./start.sh
```
把这个 export 加到 `~/.bashrc` / `~/.zshrc` 让它每次登录都生效。

### 从旧部署迁移（一次性）

旧版本的数据全在项目根的 `./data` 和 `./.env`。这次升级已经做了自动兼容：
**首次启动新版 `start.sh` 时**，如果 `$NOVEL_TTS_HOME/.env` 不存在、但项目根的
`.env` 存在，会自动复制过去（项目根 `.env` 保留为 `.env.local-backup`，可手动删）。

如果你的旧数据在项目内 `./data/`，想顺手挪出去（推荐，让 `rm -rf` 项目目录也安全）：

```bash
./start.sh --stop
export NOVEL_TTS_HOME=$HOME/.novel-tts
mkdir -p "$NOVEL_TTS_HOME"

# 一次性搬运
mv ./data "$NOVEL_TTS_HOME/data"
if [ -f .env ]; then mv .env "$NOVEL_TTS_HOME/.env"; fi

# 数据迁移完成后，后续升级运行：
./deploy.sh
```

> 搬运前**务必**先 `./start.sh --stop` 停服，避免数据库写入中移动文件。
> 数据库文件 `data/app.db` 正在被写时 `mv` 可能导致 SQLite 损坏。

### 旧版"先删项目目录再 git clone"的危险操作
升级不需要删除项目目录。直接运行 `./deploy.sh`，既能保留当前仓库的 SSH 远端设置，也能重建前端。旧部署若将数据保存在项目目录内，删除目录还会丢失数据库、API Key 和训练样本。

如果只是想换部署位置（机器迁移、换硬盘），用上面"把数据放到别的盘"那一段。

---

## 停服 / 重启 / 状态

### systemd 托管（推荐，支持崩溃自愈与开机自启）

仓库自带 `deploy/audio-book.service`，使用 `Restart=always` 和
`WantedBy=multi-user.target`：

```bash
sudo cp deploy/audio-book.service /etc/systemd/system/audio-book.service
sudo systemctl daemon-reload
sudo systemctl enable --now audio-book

systemctl status audio-book          # 当前状态 / 最近日志
journalctl -u audio-book -f          # 实时日志
sudo systemctl restart audio-book    # 重启
sudo systemctl stop audio-book       # 停止
```

`ExecStart` 使用 `start.sh --systemd`：前台 `exec` uvicorn，跳过
`pip install` 和前端构建（升级时由 `deploy.sh` 负责），也不写
`uvicorn.pid`。启用 systemd 后请优先使用 `systemctl` 管理，
不要再用 `./start.sh --stop/--restart`，避免和 `Restart=always` 互相打架。

### 直接使用 start.sh（未启用 systemd 时）

```bash
./start.sh              # 后台启动（默认）
./start.sh --foreground # 前台启动（Ctrl+C 停止）
./start.sh --systemd    # 供 systemd 调用：前台运行，跳过安装/构建
./start.sh --stop       # 停后台进程
./start.sh --restart    # 停止旧进程并在后台启动；不会自动重建已有前端产物
./start.sh --status     # 看运行状态、PID 和日志位置
./start.sh --paths      # 看所有路径
./start.sh --help       # 帮助
```

> ⚠️ 不要在外层 `nohup ... &` 套娃跑 `start.sh`（会留下僵尸脚本进程）。
> 直接 `./start.sh` 默认就是后台模式，启动后立刻退出，PID 写到
> `$NOVEL_TTS_HOME/data/uvicorn.pid`。Linux 上使用 `setsid` 将进程与调用终端分离。

---

## 常见问题

**Q: ModuleNotFoundError: No module named 'backend'**
→ 确认从项目根运行 start.sh，不要从 backend/ 里直接跑 uvicorn。

**Q: ENV=prod 启动直接报错 "JWT_SECRET 仍为默认值"**
→ 改 `.env`：`JWT_SECRET=一个 ≥32 字符的随机串`（`openssl rand -hex 32` 即可），并设 `SEED_ADMIN_PASS=强密码`。

**Q: 一个登录用户看不到自己刚创的项目**
→ 当前为多用户隔离设计。`admin` 可见所有；普通用户只能看到自己 own 的项目。如需分享，请创建独立账号或开放 admin。

**Q: 音色列表与预期不同**
→ 音色库只显示当前激活 TTS 的官方中文系统音色（MiniMax 仅保留普通话；粤语等非普通话音色已被过滤）。请先确认「设置 → 激活 TTS」中的厂商和模型；MiniMax 接口暂不可用时会显示仓库附带的普通话音色清单。

**Q: 前端打开 404**
→ 若 `frontend/out/index.html` 不存在，首次运行 `./start.sh` 会自动构建。升级后前端显示旧版本时运行 `./deploy.sh`，它会重新安装依赖并构建静态产物。

**Q: 升级后数据没了 / API Key 失效 / 数据库被重建**
→ 先运行 `./start.sh --paths`，核对 `$NOVEL_TTS_HOME` 是否指向原来的数据目录。新部署将数据库、音频和配置放在仓库外；旧部署若仍使用仓库内的 `data/`，请按「升级与数据迁移」迁移。后续升级运行 `./deploy.sh`。

**Q: 怎么把数据库 / 音频挪到别的盘**
→ `export NOVEL_TTS_HOME=/mnt/ssd/.novel-tts && ./start.sh --stop && mv ~/.novel-tts/* /mnt/ssd/.novel-tts/ && ./start.sh`。
→ 写进 `~/.bashrc` 让 export 持久生效。

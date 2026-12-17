# 漫剧 P0：全季文本编排（season_text）与质检闸门

**版本：** v1.0 · 2026-12-15
**代码基线：** `/opt/audio-book/audio-book`，工作区**未提交**（改动都在树里）
**契约依据：** `/opt/audio-book/docs/research/drama-2026-12/contracts.md`（`drama-contracts/v1`、`season-text/v1`、`drama-qa/v1`）
**方案依据：** 同目录 `plan-v2.md`；标定数据 `qa-calibration.md`；断电演练 `/opt/audio-book/docs/ops/season_text-rehearsal.md`

> 本文只描述**代码现在实际做什么**。每条结论后面都给了 `文件:行号`，读的人可以逐条去核。
> 契约要求但代码还没做到的地方，统一收在 §5.5「已知缺口」，不混在正常描述里。

**先看这三条**

1. 「一键创建漫剧」不再是只建壳：建完项目会**自动**按 `resume` 提交一次 `season_text`，把全季大纲/卷纲/集纲/每集剧本跑完（`backend/app/api/inspiration_routes.py:865-885`、`:1003-1007`）。
2. `season_text` 是**独立任务类型**，不是九阶段之一；它的进度存在 `progress_json.season_text` 里的游标对象，重启后按数据库产物**跳读**，已提交单元不重跑（`backend/app/services/drama/season_text.py:460-503`）。
3. 终检三态（W304，产品口径 `docs/drama-quality/incomplete-spec-20261217.md`）：`pass / incomplete / blocked`，
   **判定顺序「先坏后缺」**；必备件 9 项（剧本/分镜解析/分镜图/每镜视频/音轨/成片/字幕/质检报告/归档对账），
   按 variant 与音频模式决定适用性。下载闸门：`blocked` / `incomplete` → 409；`pass` 放行，
   旧片缺 qa_report/manifest 记 `legacy`（历史未检）→ **放行**并带 `X-Drama-Inspection` / `X-Drama-Legacy` 响应头。
   核验入口 `GET/POST /api/drama/episodes/{id}/inspection`；实现 `backend/app/services/drama/completeness.py`。

**速查**

| 我要… | 命令 / 位置 |
|---|---|
| 续跑全季文本 | `POST /api/drama/projects/{drama_id}/season-text` body `{"mode":"resume"}` |
| 看任务游标 | `sqlite3 ~/.novel-tts/data/app.db "SELECT status,progress_json FROM drama_generation_task WHERE stage='season_text';"` |
| 看质检报告 | `curl -s -b cookie.txt http://127.0.0.1:28000/api/drama/episodes/$EP/qa-report \| jq` |
| 手工造一次「断电」 | `DRAMA_SEASON_TEXT_FAULT=kill:script:2 …` |
| 跑 P0 全部测试 | 见 §7 |

---

## 1. 一键创建现在到底做什么

### 1.1 调用链

```
灵感详情「创建漫剧草稿」
  → POST /api/inspirations/{id}/create  {"target_type":"drama"}
    脚本 backend/app/api/inspiration_routes.py:889-1016
    ① create_drama_project(...)            # 建项目 + 一次性建满集壳
    ② item.status = adopted，写 created_project_type/id，commit
    ③ _ensure_season_text(project.id, ...) # 提交全季文本编排（resume，幂等）
```

- 建项目：`backend/app/services/drama/__init__.py:455-536`，其中 `ensure_episode_shells(...)`（`:361`）**按 `episodes_target` 一次性建满全季集壳**，不按需追加。
- 提交编排：`backend/app/api/inspiration_routes.py:865-885` 的 `_ensure_season_text()`；**在创建事务提交之后**调用，异常只 `warning`，不会回滚已建项目（`:877-884`）。
- 重复点击：`source_inspiration_id` 唯一索引幂等命中，返回既有项目真实参数，并**再 resume 一次编排**（`:957-980`）；已完成时只回既有任务，不重复工作（`season_text.py:233-236`）。

一键创建的参数不是任意的（`backend/app/api/inspiration_routes.py:61-87`）：

| 参数 | 取值规则 |
|---|---|
| `aspect_ratio` | **固定 `9:16`**，overrides 传什么都不采信 |
| `duration_target_sec` | `clamp(推断值或 overrides, 30, 120)` |
| `episodes_target` | `clamp(推断值或 overrides, 1, DRAMA_MAX_EPISODES=1000)`，缺省 10（`backend/app/core/config.py:517`） |
| `style` | overrides 优先，缺省 `2D国漫厚涂` |

### 1.2 `season_text` 的五个 phase，各干什么

`PHASES` 定义在 `backend/app/services/drama/season_text.py:44`，执行顺序由 `plan_units()` 决定（`:460-503`）：

| phase | 业务动作 | 落地代码 | 是否付费媒体 |
|---|---|---|---|
| `outline` | 全局大纲 + 文本资产（人物/场景/道具设定） | `outline.generate_outline / persist_outline`（`season_text.py:537-541`） | 否，纯 LLM |
| `volume_outline` | 逐卷卷纲，按 `seq` 升序 | `volumes.generate_volume_plan / persist_volume_plan`（`:543-552`） | 否 |
| `episode_outline` | 该卷全部集纲（**一次一卷**） | `volumes.generate_episode_outlines / persist_episode_outlines`（`:555-573`） | 否 |
| `script` | 单集剧本 + 事实抽取 + 连续性状态 | `script.generate_script(..., allow_director=False)`（`:581-602`） | 否，显式跳过 GVLM |
| `shots` | **只校验**本集 `drama_shots` 已落库且结构合法，不生成图 | `_shots_ok()`（`:406-442`）；unit 执行体在 `:604-607` | 否 |

`script` 之后同一个单元内还会跑事实抽取：成功写连续性状态，失败只标 `continuity_unknown` 并继续（`season_text.py:596-602`、`:612-627`）。

### 1.3 明确不做的事（默认跳过）

- **GVLM / 导演增强**：`generate_script(allow_director=False)`（`backend/app/services/drama/script.py:614-621`、`:681`）。普通单集手动跑剧本仍走 `allow_director=True`，行为不变。
- **定妆图 / 分镜图 / 视频 / TTS**：`season_text` 只调 `outline / volumes / script / facts` 四个模块（`season_text.py:33-36`），不 import、不调用 `assets_mod / shots_mod / video_mod / tts_mod`。
- **媒体阶段仍要手动触发**：`assets / shots / tts / video / compose` 仍是原来的独立阶段任务，走 `POST /api/drama/projects/{drama_id}/stages/{stage}`（`backend/app/api/drama_routes.py` 既有端点），`season_text` 不推进也不回写它们。

> 容易写错：`phase="shots"` **不是出图**，只是「本集分镜行已落库且结构合法」的校验标记。看到游标 `phase=shots` 不代表有图。

### 1.4 失败时停在哪儿

| 失败点 | 行为 |
|---|---|
| 集纲 `degraded > 0` | 直接 `SeasonTextFailure`，停该卷及后续（`season_text.py:568-572`）。旧的「降级后继续」在 `season_text` 里被拒绝。 |
| 某集 `script` 失败 | 记 `failed`，停本集 `shots`、后续所有集与卷；已写内容保留可读（`:780-798`） |
| `shots` 校验不过 | `episode_shots_invalid`，停后续（`:604-607`） |
| 事实抽取失败 | **不停**，标 `continuity_unknown`（`:600-601`、`:612-627`） |
| token 预算到点 | 任务 `blocked`、原因 `text_token_budget`，调大预算后 resume 同单元（`:768-776`） |
| resume 会覆盖已有文本/媒体产物 | 停在 `rewrite_requires_confirmation`，不静默覆盖（`:506-527`、`:757-763`） |

---

## 2. 游标与恢复

### 2.1 任务行语义（`drama_generation_task`，不新增表列）

| 字段 | 冻结语义 |
|---|---|
| `stage` | **恒为 `season_text`**（`season_text.py:41`）；仅作任务类型判别，**不是当前子阶段**。通用 `pipeline._progress` 会覆写 `task.stage`，所以 `season_text` 绝不调用它（`season_text.py:6-7`）。 |
| `episode_id` | **恒为 `NULL`**（项目级编排，`season_text.py:245`） |
| `status` | `queued / running / success / failed / blocked / cancelled`；预算暂停用 `blocked`（`queue.py:268-272`），页面上投影成 `paused` |
| `error` | 与游标 `failed.reason` 同值，便于任务列表直接显示（`season_text.py:116-117`） |

### 2.2 `progress_json.season_text` 结构

写入点只有 `_write_cursor()`（`season_text.py:99-119`）：**只改 `progress_json.season_text`，保留其它顶层键**。初值 `initial_cursor()`（`:75-85`）：

```json
{
  "schema_version": "season-text/v1",
  "kind": "season_text",
  "phase": "script",
  "volume_index": 1,
  "episode_id": "ep_c57a8796740547a7",
  "completed_episodes": ["ep_001", "ep_002"],
  "failed": null,
  "updated_at": "2026-12-15T02:10:03Z"
}
```

| 字段 | 可空 | 语义（以代码为准） |
|---|---:|---|
| `schema_version` | 否 | 固定 `season-text/v1`（`season_text.py:43`） |
| `kind` | 否 | 固定 `season_text` |
| `phase` | 否 | `outline / volume_outline / episode_outline / script / shots` |
| `volume_index` | 是 | 1-based 卷序号；全局阶段与终态为 `null` |
| `episode_id` | 是 | 仅 `script/shots` 指向当前集；其它为 `null` |
| `completed_episodes` | 否（可为 `[]`） | **只记 script + shots 都已提交成功的集**，按集号升序（`:453-457`、`:820-826`） |
| `failed` | 是 | 当前停止点，含 `episode_id / phase / reason / since`；`since` 是**首次**进入该失败点的时间，重试不刷新（`:853-867`） |
| `updated_at` | 否 | writer 每次成功推进的时间，**不代表上游任务完成回执** |

终态：全部目标集在 `completed_episodes`、`phase="shots"`、`volume_index=null`、`episode_id=null`、`failed=null`、`task.status="success"`（`:732-754`）。

另有一个**辅助摘要键** `progress_json.season_text_meta`（`season_text.py:122-137`）：存 `mode / usage_start_id / requested_at / restart_done`。它不是游标，不要用它判断完成。

### 2.3 写入顺序（恢复正确性的根）

```
执行单元 → 业务事务提交 → 【故障注入点在这里】 → 校验产物已落库 → 推进游标
```

- 单元执行在 `:779`，产物由各 `persist_*` 自己 commit；
- 故障注入点在 `:800-806`，**在业务提交之后、游标推进之前**；
- 提交后还要用 `_unit_done_after()` 复核一次，产物没落库就报 `unit_not_committed`，不推进游标（`:809-814`）。

两条一致性规则（`:723-754` 用 `plan_units(state)` 实现，`state` 全部来自数据库）：

- 游标落后但业务已提交 → 只补游标，**不重新调用外部服务**（`plan_units` 判 `done_in_db` 时跳过，`:464-503`）；
- 游标领先但业务未提交 → 以业务库为准，回退到首个未完成单元（它根本不读游标判断完成度）。

### 2.4 幂等：`resume` / `restart`

入口 `submit_season_text()`（`season_text.py:197-314`），HTTP 端点 `POST /api/drama/projects/{id}/season-text`（`backend/app/api/drama_routes.py:732-752`，请求体 `extra="forbid"`，只认 `mode`、`confirm_rewrite`）。

| 最新任务状态 | `mode=resume` | 说明 |
|---|---|---|
| `queued` / `running` | 返回同一 `task_id`，`reused=true`，不插新任务/队列项 | `:289-292` |
| `success` | 直接返回，`reused=true`，不重跑 | `:233-236` |
| `failed` / `blocked` / `cancelled` | 复位**同一行**为 `queued`，清 `error/started_at/finished_at`，**保留游标与首次 `failed`** | `:293-304` |

- `mode=restart` 必须 `confirm_rewrite=true`，否则 409（`season_text.py:208-209`、`drama_routes.py:747-748`）；restart 会重置游标并**强制每个单元重跑一次**（`:271-282`、`plan_units(..., restart_done)`）。
- 同一项目历史多条 `season_text` 行：取 `created_at` 最新一条，其余 `active` 的标 `cancelled`（`:226-231`）。
- 同一项目串行：`_RUNNING_DRAMAS` 保证一个项目同时只跑一个 drama 任务（`queue.py:28`、`:191-196`），所以恢复**不能**用「新建子任务并同步等待」实现。

### 2.5 重启后怎么跳读

1. 进程启动 → `ensure_drama_queue_started()` 把残留 `running` 的队列项与任务一律复位 `queued`（`queue.py:298-332`），并 `_heal_orphan_tasks()` 给没有队列项的任务补一条（`:87-117`）。
2. worker 认领到 `stage=season_text` → **独立 runner** `run_season_text()`，不走 `run_stage()`（`queue.py:254-266`）。
3. runner 每轮重新 `_load_state()` 读库，`plan_units()` 用**数据库产物**判断哪些单元已完成 → 已完成单元直接跳过，只补游标。

演练证据（`/opt/audio-book/docs/ops/season_text-rehearsal.md`）：三场景硬杀后重启，`stage` 恒为 `season_text`、任务行恒 1 条、mock 用量行数与「每个已完成 schema 一条」一致——即**没有重复扣费、没有重跑已完成单元**。

### 2.6 故障注入开关 `DRAMA_SEASON_TEXT_FAULT`

只用于测试/演练，默认关闭（`season_text.py:47-52`、`:691-698`）。格式 `mode:unit_key`：

| mode | 行为 |
|---|---|
| `kill:<unit_key>` | 在「业务已提交、游标未推进」处 `os._exit(137)`，模拟 `kill -9` / 断电（`:801-804`） |
| `fail:<unit_key>` | 同位置抛 `SeasonTextFailure("injected_fault:<unit_key>")`，模拟上游失败（`:805-806`） |

`unit_key` 的拼法（`Unit.key`，`season_text.py:328-334`）：

| 单元 | key 形如 | 例 |
|---|---|---|
| 全局大纲 | `outline` | `kill:outline` |
| 第 N 卷卷纲 | `volume_outline:N` | `kill:volume_outline:2` |
| 第 N 卷集纲 | `episode_outline:N` | `kill:episode_outline:1` |
| 第 K 集剧本 | `script:K`（K 是集序号 `idx`，不是主键） | `kill:script:2` |
| 第 K 集分镜校验 | `shots:K` | `fail:shots:1` |

```bash
# 装置在仓库外：/opt/audio-book/verify/w176_rehearsal/runner.py
# 子命令只有 seed / run / state；drama_id 记在 $W176_EVID/ids.json（默认 /tmp/w176）
export W176_EVID=/tmp/w176            # 证据目录
export DATABASE_URL="sqlite+aiosqlite:////tmp/w176/rehearsal.db"   # 库副本，不是生产库

PY=/root/.novel-tts/.venv/bin/python
R=/opt/audio-book/verify/w176_rehearsal/runner.py

$PY "$R" seed                                    # 建 3 集项目 + 提交 season_text
DRAMA_SEASON_TEXT_FAULT=kill:script:2 $PY "$R" run   # 跑到第 2 集剧本时 os._exit(137)
$PY "$R" state                                   # kill 后：stage/status/cursor/usage 行数
$PY "$R" run                                     # 重启：应从第 3 集续跑，前两集不重跑
$PY "$R" state                                   # 重启后：status=success、usage 行数不再增长
```

> **不要在生产服务里设这个变量**：`kill` 会让整个 uvicorn 进程 `os._exit(137)`。演练必须用隔离库（`sqlite3 .backup` 复制 + `DATABASE_URL`/`AUDIO_DIR` 指向 `/tmp`），做法见 rehearsal 文档 §1。

### 2.7 常见卡点与处置

| 现象 | 原因 | 处置 |
|---|---|---|
| 页面显示暂停，`task.status=blocked`，`failed.reason=text_token_budget` | 达到 `DRAMA_SEASON_TEXT_TOKEN_BUDGET`（默认 0=不限，`config.py:619`） | 调大预算 → `POST .../season-text {"mode":"resume"}` |
| `failed.reason=rewrite_requires_confirmation` | resume 会覆盖已有分镜/媒体产物 | 确认可覆盖后 `{"mode":"restart","confirm_rewrite":true}`；否则先人工处理产物 |
| 启动后任务一直 `queued` 不动 | 队列项缺失 | `_heal_orphan_tasks()` 只补缺失项；仍不动则查 `drama_queue_items`，或用 resume 复位（`_ensure_queued_item(force=True)`，`queue.py:56-80`） |
| 部署脚本报「存在在途纯文本任务」 | 见 §6.1，仅告警 | 不必等；要收尾可 resume |
| 任务卡在 `running` 且进程已死 | `DRAMA_TASK_TIMEOUT_HOURS` 只在存活进程内生效（`queue.py:253`），跨重启不清理 | **重启服务**即复位；仅当确认是文本任务时可临时 `UPDATE drama_generation_task SET status='queued' WHERE stage='season_text' AND status='running';` 再重启 |

---

## 3. 质检（G1 / G2 / G3 / G5）

实现是纯函数库 `backend/app/services/drama/qa_gates.py`（无 DB、无网络、无文件 IO），生产接线在 `backend/app/services/drama/compose.py:306-351`（组装）与 `backend/app/services/drama/postcheck.py:578-660`（构建/落盘）。

### 3.1 四个 Gate 各查什么

| Gate | metric | 输入 | 判据 | 阈值 | 最高级别（P0） |
|---|---|---|---|---|---|
| **G1** 字幕-语音漂移 | `shot_monotonic_v1` | 整集 cue（`start_ms` + 归属镜）+ 每镜 ASR 段 + 每镜基址 | **镜内**按顺序单调对齐：每句只从当前指针起试 1–3 段，拼音覆盖 ≥0.45 才算「可比」；偏差 = `abs(cue 起点 − (镜基址 + 匹配段起点))` | `warn_ms=1500` / `block_ms=3000` / `block_min_comparable_ratio=0.8` | `warn`（`allow_block=False`，`qa_gates.py:12`、`:343-349`） |
| **G2** scene_desc 被念 | `scene_desc_misread_v1` | ASR 段 + 台词 + `scene_desc` | 某段与中性化 `scene_desc` 覆盖 ≥0.55 **且**与全部台词覆盖 ≤0.45 → 误念 | `scene_desc_cov=0.55` / `line_cov=0.45` | `warn`（永不 block，`qa_gates.py:396-398`） |
| **G3** 音画规格 | `av_duration_delta_seconds` | ffprobe 纯数据（`video_seconds`/`audio_seconds`） | 两条流各自 duration 之差；另查音轨存在、分辨率/码率（给了期望值才查） | `warn=0.3s` / `block=1.0s`；无音轨 → `block` | `block`（`qa_gates.py:450-534`） |
| **G5** 帧数/静帧 | `frame_freeze_v1` | ffprobe 帧数 + `freezedetect` 段 | `abs(nb_read_frames − round(时长×fps)) > 1` 记 warn；任一静帧段 ≥2.0s 记 warn | `frame_delta_warn=1` / `freeze_warn_seconds=2.0` | `warn`（永不 block，`qa_gates.py:575-646`） |

`level` 四态：`ok / warn / block / unknown`（`qa_gates.py:52-55`）。unknown 必须带 `error_kind`，且 `measured=null`（`:119-133` 强制校验）。

**`overall` 的聚合规则（W304 起：`{status, missing_items}`，`qa_gates.py:702-740`）**

`status` 三态（产品口径 2026-12-17 定稿），**判定顺序「先坏后缺」**：

| 优先级 | status | 条件 |
|---|---|---|
| 1 | `blocked` | 任一适用必备件 `defective`（文件在但坏了/解不开）**或**闸门 `level=block`（G3 unknown 按 blocked） |
| 2 | `incomplete` | 无 defective，但有 `missing`（缺件）或 `unverifiable`（无法确认，原因 `verify_error`） |
| 3 | `pass` | 适用项全部 present，或 `not_applicable` / `legacy`（历史未检不判缺件） |

- 必备件 9 项（`completeness.KIND_LABELS`）：`script / shot_parse / shot_image / shot_video / audio_track /
  final_video / subtitle / qa_report / archive`；单项状态 `present | missing | defective | unverifiable |
  not_applicable | legacy`，每项形状 `{kind, label, required, state, reason, message, source_of_truth, evidence, action}`。
- 适用性由 variant 与音频模式推导：`shot_video` 仅 full；full 不要求 `shot_image`；无台词时 `subtitle/audio_track`
  为 `not_applicable`；`video_only + storyboard` 的 `audio_track` 不适用；`archive` 仅 s3。
- **存储模式分叉**：本地模式（`local`）看**文件可解码**（ffprobe）——`key` 为空**不是**缺件；s3 看
  `key + 本地缓存 + manifest` 对账（DB key 空 = `archive` 的 `not_archived`；对象缺失/大小不符 → incomplete；
  HEAD 失败 → `unverifiable`）。**`image_qa_json` 为空不会卡下载**（它不是必备件）。
- **老片**：切点（`completeness.LEGACY_CUTOFF`，暂按 2026-12-17 00:00 UTC，待运维定）前完成的成片缺
  `qa_report`/`archive` manifest 判 `legacy`，不判 incomplete；下载放行并标「历史未检」。
- `comparable_ratio` 在**报告顶层**（只认 G1，按 cue 数加权）；`overall` 只含 `{status, missing_items}`。
  旧报告（W304 之前 `{blocking, unknown, comparable_ratio}`）读取走 `overall_status()` 兼容映射。
- **分镜解析 0 条**：`shot_parse` 为 `missing`（有剧本没拆出分镜）→ incomplete；
  声明镜数 > 落库数是**告警**（`warnings`），不判缺件（只读生成时快照，不读当前脚本）。

### 3.2 L1 与 L0 的区别

| | L1（P0 现网） | L0（未启用） |
|---|---|---|
| 触发 | 单 cue 偏差 > **1.5s** | 单 cue 偏差 > **3.0s** 且 `comparable_ratio ≥ 0.8` |
| 后果 | 记 `warn`，`overall.status` 保持 pass/unknown，**放行** | 记 `block`，`overall.status=blocked`（无缺件时） |
| 开关 | 默认（`allow_block=False`） | `gate_g1_subtitle_drift(allow_block=True)` 显式开启（`qa_gates.py:343-349`） |
| 现状 | 已接线、观测中 | **未启用**；`build_qa_report` 不传 `allow_block`（`postcheck.py:621-625`） |

**升 L0 的四个条件**（`qa-calibration.md:149-164`，四条全满足才升，任一不满足继续 L1）：

1. 每个待判集 `comparable_ratio ≥ 0.8`（当前千秋契 0.792，差 1 条）；
2. 样本 ≥ **10 集**，且每集 `eligible_cue_count ≥ 10`（当前 4 集，工科状元仅 5 条 cue）；
3. 人工听片确认 **≥80%** 的 `>3s` cue 是真错位（当前 14 条全部未听片）；
4. 误报率 **<5%**，需要 ≥20 条 warn cue 的人工 ground truth。

> 契约层的硬条件只有一条：**>3s 且可比率 ≥0.8**。但仅有算法指纹不算证据；`qa-calibration.md:151-164` 的四条是升 L0 的准入前置，不要跳过。

### 3.3 报告结构与可空规则

`schema_version = "drama-qa/v1"`（`postcheck.py:429`、`qa_gates.py:50`）。下面是形状示例（只截了一条闸门；真实报告**必含 G3**，因为它每次都会跑 ffprobe）：

```json
{
  "schema_version": "drama-qa/v1",
  "report_id": "qa_7e9a8e31d2b44e07",
  "episode_id": "ep_c57a8796740547a7",
  "created_at": "2026-12-15T02:30:00Z",
  "compose_key": "drama/<drama_id>/compose/<name>.mp4",
  "media_sha256": "9a1f…",
  "comparable_ratio": 0.8,
  "shots_snapshot": {"expected_shots": 8, "declared_shots": 8,
                     "declared_by_scene": {"1-1": 3, "1-2": 5},
                     "scripts_version": "p0-none", "shot_profile_version": "p0-none"},
  "gates": [ { "id": "G1", "level": "warn", "metric": "shot_monotonic_v1",
               "threshold": {"warn_ms":1500,"block_ms":3000,"block_min_comparable_ratio":0.8},
               "measured": {"eligible_cue_count":5,"comparable_cue_count":4,
                            "max_deviation_ms":1900,"median_deviation_ms":1100,
                            "p95_deviation_ms":1800,"warn_cue_count":1,
                            "block_cue_count":0,"unmatched_cue_count":1,"comparable_ratio":0.8},
               "evidence_path": "…/ep.qa.json", "error_kind": null } ],
  "overall": { "status": "pass", "missing_items": [] }
}
```

缺件时（例）：

```json
"overall": {
  "status": "incomplete",
  "missing_items": [
    {"kind": "shot_video", "label": "每镜视频段", "expected": 8, "actual": 6,
     "source_of_truth": "完整版每镜视频段（本地：video_path 文件存在且状态 ready；远端：video_key/manifest + 对象存在）"}
  ]
}
```

可空规则：`compose_key` / `media_sha256` / `comparable_ratio` 可为 `null`；`measured` 仅在 unknown 时为 `null` 且此时 `error_kind` 必填；**没有执行的闸门不写进 `gates[]`，更不许写 `pass`**（`_keep()`，`postcheck.py:604-619`；`gate_g1_subtitle_drift` 的 `applicable=False` 只在「确认无口播」时丢弃整条，见 `qa_gates.py:288-314`）。

`measured` 里几个**契约外诊断字段**（`warn_cue_count / block_cue_count / unmatched_cue_count`）是给 L0 判定和修复排序用的，页面展示可以忽略。

### 3.4 报告存在哪

| 载体 | 位置 | 写入点 |
|---|---|---|
| **sidecar（归档用）** | 与成片同目录的 `<成片名>.qa.json`，随旁挂产物一起上传 COS | `postcheck.write_qa_report()`（`postcheck.py:661-670`，临时文件 + `os.replace` 原子替换）；`compose.py:443-447` 把 `.qa.json` 加进 `extra_files` |
| **库中（下载依据）** | 本次 compose 任务的 `progress_json.qa_report` | `postcheck.attach_qa_report()`（`:672-701`）；`compose.py:306-351` 调用 |
| 只读接口 | `GET /api/drama/episodes/{ep_id}/qa-report` | `drama_routes.py:1374-1390` |

只读接口响应（`:1386-1390`）：有报告 `{"status":"ok","report":{…}}`；历史无报告 `{"status":"missing","report":null}`——**不是 404**。

`progress_json.qa_report` 有被覆盖的风险，所以 compose 阶段的最终进度改用**合并写入** `_progress_merge()`（`backend/app/services/drama/pipeline.py:50-72`），把 `{step, output, qa_report_missing, qa_report_id, qa_report_reason}` 合并进已有 progress，而不是整体覆写（`:207-212`）。

### 3.5 合成侧硬要求：报告不全不得标 composed

`pipeline.run_stage` 在 compose 之后调 `postcheck.qa_report_state()`（`pipeline.py:195-198`）：

- sidecar 存在、可解析、有 `report_id`、且 `compose_key` 等于本次归档 key；
- 库中某条 compose 任务的 `progress_json.qa_report.report_id` **与之相同**；
- 三条全过才 `ep.status = "composed"`；否则产物保留（已归档、可下载），但状态不推进，并写
  `ep.error = "qa_report_missing: <reason>"`（`pipeline.py:199-206`；判定实现在 `postcheck.py:703-749`）。

> 这意味着：**报告写失败时，集不会变成 composed**。看到 `qa_report_missing` 先查 sidecar 与库、再重跑 compose（只重跑 ffmpeg，不产生付费生成）。

### 3.6 三个已经踩过的坑（接线人必须照做）

1. **G3 的 `video_seconds / audio_seconds` 必须取各流 `duration`**，不能用容器 `format=duration`——容器时长两边相同，会算出 `delta=0`，闸门形同没跑（`postcheck.py:451-495`；`qa-calibration.md:284`）。
2. **G5 的 `duration_seconds` 必须取视频流时长**，容器时长含音频补齐，实测会把 0 帧差虚报成 3 帧（`postcheck.py:498-540`；`qa-calibration.md:285`）。
3. **G2 的两个覆盖率都以「该 ASR 段」为分母**（`coverage_ratio(段, 参考文本)`）。反过来用长 `scene_desc` 当分母，尾部误念恒测不出（`qa_gates.py:427-432`；`qa-calibration.md:283`）。

另外：**G1 的 `median_deviation_ms` 不能当质量指标**。镜级对齐下，凡当时用同一套 ASR 生成的 cue 偏差恒为 0，正常集的中位数就是 0；判断好坏只看 `comparable_ratio + max_deviation_ms + block_cue_count`（`qa-calibration.md:222-224`）。

---

## 4. 下载闸门

### 4.1 判定逻辑

```
取 ep.compose_key（当前成片）
  → 在 stage='compose' 的任务里倒序找 progress_json.qa_report
  → 只认 report.compose_key == ep.compose_key 的那份（旧片报告不追溯）
  → inspect_episode(variant, report)：9 项必备件「先坏后缺」
  → blocked（defective / QA blocking）→ 409 DRAMA_QA_BLOCKED
  → incomplete（缺件 / 无法确认）→ 409 DRAMA_QA_INCOMPLETE
  → pass → 放行（有 legacy 项 → 响应头 X-Drama-Legacy: 1，写「历史未检」）
```

实现：`_current_qa_report()`（`drama_routes.py:1602`）、`_inspect_for_download()`（`:1641`）、
`_raise_if_qa_blocked()`（`:1653`）、`_apply_inspection_header()`（`:1689`）。

**两条下载路径都检查**：

| 路径 | 位置 |
|---|---|
| `POST /api/drama/episodes/{ep_id}/download-ticket` | `drama_routes.py:1251-1262`（闸门在 `:1260`） |
| `GET /api/drama/episodes/{ep_id}/download`（ticket 或 Bearer 二选一） | `drama_routes.py:1389-1413`（闸门在 `:1411`） |

不看 `DRAMA_POSTCHECK_BLOCK`（默认 `False`，`config.py:560`、`postcheck.py:59-61`）；旧 `.check.json` 不是本契约的 `qa_report`。

### 4.2 409 响应形状

```json
{
  "detail": {
    "code": "DRAMA_QA_BLOCKED",
    "report_id": "qa_7e9a8e31d2b44e07",
    "compose_key": "drama/<drama_id>/compose/<name>.mp4",
    "message": "成片质检阻断，禁止下载：av_delta_block"
  }
}
```

`_qa_blocked_detail()` 在 `drama_routes.py:1228-1240`。

```bash
# 复现（先在库里造一条 blocking 报告或等真实阻断）
curl -s -X POST -b cookie.txt \
  "http://127.0.0.1:28000/api/drama/episodes/$EP/download-ticket?variant=full" | jq
# 期望：{"detail":{"code":"DRAMA_QA_BLOCKED", …}}
```

### 4.3 什么情况放行

| 情况 | 结果 | 依据 |
|---|---|---|
| 有任何适用项 `defective`（成片损坏 / 行坏 / QA blocking） | **409 `DRAMA_QA_BLOCKED`**（带 `items`） | `drama_routes.py:1653` |
| 缺件（`missing`/`unverifiable`） | **409 `DRAMA_QA_INCOMPLETE`**（带 `items`/`missing_items`） | 同上 |
| `pass` + `legacy`（切点前旧片缺 qa_report/manifest） | **放行**，响应头 `X-Drama-Legacy: 1`（历史未检） | `:1689` |
| `pass` | 放行（`X-Drama-Inspection: pass`） | `:1689` |

**页面提示出口（仅页面，不发 webhook）**：`episode_brief` 带 `qa_state`（`{status, missing_items, report_id, has_report}`）与
`media_state`（`incomplete`/`blocked` 等）；单集完整清单走 `GET /api/drama/episodes/{id}/inspection`
（`POST .../inspect` 免费重检）；项目列表与详情带 `qa_flags`（`{incomplete, blocked, unknown, pass, attention}`），
`attention=true` 即有 incomplete/blocked 的集 → 项目列表红点 / 项目页红条。

---

## 5. 成本保护

### 5.1 图片积分价缺失 → fail-closed

判定在 `usage.estimate_generation_cost()` / `_cost_without_price()`（`backend/app/services/drama/usage.py:319-352`），异常类型 `DramaCostUnknownError`（`:52-53`）：

| 情形 | 行为 |
|---|---|
| 一次生成 **多张**，任一单价缺失 | **整批拒绝**（即使传了 override 也拒绝，`calls>1` 直接抛，`:328-332`） |
| 一次生成 **单张**，单价缺失且无 override | 拒绝并提示补价格表或设 `DRAMA_IMAGE_CREDITS_OVERRIDE_*`（`:333-340`） |
| 单张 + 显式 `CostOverride(credits, reason)` 或设置项 override | 允许，记账 `credits=估算值`、`estimated=true`、`override_used=true`（`:341-352`） |
| 视频单价缺失 | 不拒绝，记 `credits=NULL`/`cny_unknown=true`/`estimated=true`（`:351`） |

「显式价格」的判定：价格表里**真的存在该键**才算 `estimated=False`；内置兜底价（视频 7.2 积分/秒）与 override 一律 `estimated=True`（`credit_price_source()`，`:127-149`）。

### 5.2 单张 override 必须留审计

设置项（`config.py:585-587`，可在「系统 → 设置 → AI漫剧」改，`backend/app/api/routes.py:2540-2549`）：

```env
DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL=2.0   # 估算积分/张，0=未配置
DRAMA_IMAGE_CREDITS_OVERRIDE_REASON=按 2 积分/张 临时估算
```

审计记录（`_write_cost_audit()`，`usage.py:354-368`）：先打 `[drama][cost-audit]` warning 日志，再追加到项目内 JSONL：

```bash
~/.novel-tts/data/drama/<drama_id>/cost_audit.jsonl
```

每行字段：`at / drama_id / episode_id / stage / kind / model / calls / credits_estimate / reason / owner_user_id`（`record_usage(..., bill=...)` 写入，`usage.py:370-430`）。落盘失败只 warning，不影响记账。

### 5.3 `estimated` 不计入积分熔断

`_spent_credits()` 只统计 `estimated IS FALSE` 的行（`usage.py:432-450`）：

```sql
-- 熔断口径（等价）
SELECT COALESCE(SUM(credits),0) FROM drama_usage
 WHERE drama_id = ? AND estimated = 0;
```

- `credits IS NULL` 的行被 `SUM` 自然忽略；
- 估算价（内置兜底、override）**不进熔断**，否则一个估算数就能提前拦死项目；
- 历史行（W150 时期全部 `estimated=True`）不回填，因此也不计入——刻意取舍。

熔断阈值 `DRAMA_BUDGET_CREDITS_PER_PROJECT` 默认 0=关闭（`config.py:582`）。

### 5.4 版本 manifest

| 项 | 值 |
|---|---|
| 本地（权威副本） | `~/.novel-tts/data/drama/<drama_id>/manifest.json`（`manifest.py:47-48`） |
| 远端 | `drama/<drama_id>/manifest.json`（`:51-52`，`storage.put_bytes` 异步上传，失败只 warning） |
| 结构 | `{"schema_version":1,"entries":[{shot_id,kind,key_or_url,task_id,attempt,created_at,size_bytes,archived}]}`（`:69-70`、`:176-196`） |
| 幂等 | 按 `(kind, shot_id, key_or_url, task_id)` 去重；重复回调只留一条（`:144-150`、`:183-185`） |
| 写入时机 | 归档后台任务里，**归档成功与否都记**（失败时 `key_or_url` 退化为本地路径、`archived=false`），`archive.py:92-120` |
| 统计 | `manifest_stats(drama_id)` 输出 `total_entries / total_bytes / superseded_entries / superseded_bytes / local_only_entries / by_kind`（`manifest.py:202-261`） |

> **与契约 §6 的差异**（写代码的人常搞混）：契约写的是「每对象一份 manifest + `drama-object-manifest/v1` + `current_key/versions[]`」；实现是**每项目一份** `manifest.json`、`schema_version=1`、平铺 `entries[]`，当前版本靠 `drama_shots.image_key/video_key` 反查。做版本 UI 前先读 `manifest.py:1-19` 的取舍说明。

### 5.5 已知缺口（**必读**）

`assert_image_cost_known()`（`usage.py:255-268`）**已挂预检，位置见 `shots.py` / `assets.py`**（W181）：

- 单张：`generate_shot_image`（`shots.py:559`）、`generate_asset_image`（`assets.py:240`）都在 `image_provider.generate`（`:565` / `:246`）**之前**预检，账单结果直接交给 `record_usage(bill=…)`，不再事后再算；
- 批量：`generate_episode_shots`（`shots.py:634`）、`generate_episode_assets`（`assets.py:320`）用 `calls=len(todo)` 整批预检，多张 + 单价缺失 → 整批拒绝（override 也不放行，见 §5.1）；
- 预检失败 = 抛 `DramaCostUnknownError` → **零上游调用、零 `drama_usage` 行、零扣费**；单张失败会把该镜/资产标 `failed` 并写原因（不再停在 `pending` 或"付了钱、没记账"）。
- 因此图片积分价仍未校准时，单张出图必须显式配 `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL` + `_REASON`；不配则出图整体被拒绝（这是有意的 fail-closed）。

---

## 6. 运维注意

### 6.1 部署脚本怎么对待纯文本阶段

`/opt/audio-book/deploy-audio-book.sh` 的在途检查已拆成两类（`:64-108`）：

| 类别 | 范围 | 处置 |
|---|---|---|
| 媒体在途 | 媒体状态列 + `drama_generation_task` 中 `stage NOT IN TEXT_STAGES` + 队列项 join 后同样排除 | **`[FAIL]` 阻断部署**（重启会切断上游已付费任务轮询） |
| 纯文本在途 | `TEXT_STAGES="'season_text','outline','volumes','episode_outline','script','facts'"` | **`[WARN]` 仅告警**（游标幂等，可 resume 续跑） |

```bash
bash /opt/audio-book/deploy-audio-book.sh --check     # 只检查，不部署
```

预期输出：

```
  [OK]   无在途媒体任务
  [WARN] 存在在途纯文本任务（仅告警，不阻断）：… drama_generation_task.status=running stage=season_text
```

**不要**因为看到文本 WARN 就手工改库；**也不要**指望 `DRAMA_TASK_TIMEOUT_HOURS=6` 跨重启自动回收——它只在存活进程内由 `asyncio.wait_for` 生效（`queue.py:253`），进程一死计时器就没了，跨重启清理靠下一次启动的 `running→queued` 复位。

### 6.2 部署流程的三条硬约束

1. **工作区必须干净**：`deploy.sh:7-11` 检测到未提交改动直接退出；`deploy-audio-book.sh` 在步骤 1 同样 `bad`（`:45-52`）。所以本轮未提交的改动**不能直接部署**。
2. **必须 `git pull`**：`deploy.sh:12` 是 `git pull --ff-only origin main`，本地未 push 的提交不会被部署。
3. **前端必须重建**：`deploy.sh:15` 执行 `npm ci && npm run build`；后端用 `StaticFiles` 挂 `./frontend/out`（`backend/app/main.py:522-532`）。`start.sh` 只在产物缺失时构建，**改前端后不重建 = 页面还是旧的**。重建失败时后端照跑，只是页面没更新。

```bash
# 标准动作（提交后由用户执行）
cd /opt/audio-book && bash reinstall.sh      # → 跑 deploy.sh（干净检查 + pull + 前端构建 + 重启）
bash /opt/audio-book/deploy-audio-book.sh    # 要备份/在途检查/健康校验时用这个
```

### 6.3 图片积分价校准之前

- 未做价格校准 → 单张出图必须设 `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL`（>0）并填 `DRAMA_IMAGE_CREDITS_OVERRIDE_REASON`，否则按 §5.5 会「付费后抛错」；
- 有了 override 之后，账本行是 `credits=估算值, estimated=1`，**不会**计入积分熔断——不要以为它能拦住超支；
- 价格校准完成后把 override 归零，让价格表里的显式价进入硬熔断。

### 6.4 其它默认值现状（别擅自改）

| 配置 | 默认 | 位置 |
|---|---|---|
| `DRAMA_SEASON_TEXT_TOKEN_BUDGET` | `0`（不限） | `config.py:619` |
| `DRAMA_POSTCHECK_BLOCK` | `False` | `config.py:560` |
| `DRAMA_BUDGET_CREDITS_PER_PROJECT` | `0`（关闭） | `config.py:582` |
| `DRAMA_COMPOSE_AUDIO_MODE` | `video_only` | `config.py:537` |
| `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL` | `0`（未配置） | `config.py:585` |

### 6.5 前端 P0 的边界

P0 只做**只读**：全季总览（`frontend/src/components/DramaSeasonOverview.tsx`）、分镜行镜头语言标签（`DramaShotChips.tsx`）、详情抽屉沿用既有 `DramaEpisodeDrawer`。
**没有**「恢复编排」按钮、**没有** QA 报告面板：`frontend/src/` 里搜不到 `season-text` 或 `qa-report` 的调用。恢复只能走 API（§2.4），看报告只能走 §3.4 的 curl。前端字段缺失一律显示 unknown，不拿旧字段臆测（`frontend/src/lib/api.ts` 的 `DramaEpisodeBrief` 注释）。

---

## 7. 自查命令清单

```bash
PY=/root/.novel-tts/.venv/bin/python
cd /opt/audio-book/audio-book

# 1) P0 全部相关测试（121 项，约 14s，本文件写作时全部通过）
env -u ENV -u SEED_ADMIN_PASS -u SEED_ADMIN_USER $PY -m pytest -q \
  backend/tests/test_drama_season_text.py \
  backend/tests/test_drama_season_text_recovery.py \
  backend/tests/test_drama_season_text_budget.py \
  backend/tests/qa_gates \
  backend/tests/test_drama_qa_w174.py \
  backend/tests/test_drama_brief_w175.py \
  backend/tests/test_drama_cost_guard.py \
  backend/tests/test_drama_manifest.py

# 2) 全量后端回归
env -u ENV -u SEED_ADMIN_PASS -u SEED_ADMIN_USER $PY -m pytest backend/tests -q

# 3) 前端构建（改过前端就必须过）
cd frontend && npm run build
```

**不要**在生产库上做：`DRAMA_SEASON_TEXT_FAULT=kill:*`、`mode=restart`（会重写 HITL/已付费产物）、`UPDATE drama_generation_task ... stage='season_text'` 之外的批量改任务状态。

---

## 8. 本文与其它文档的关系

| 文档 | 关系 |
|---|---|
| `/opt/audio-book/docs/research/drama-2026-12/contracts.md` | 冻结契约（字段/枚举/不变量）；本文是实现现状，冲突处以契约 + §5.5 缺口标注为准 |
| `/opt/audio-book/docs/research/drama-2026-12/plan-v2.md` | 方案与 P0/P1 边界；其中 6/18、4/20 的 G1 数字已被 `qa-calibration.md` §2.9 取代 |
| `/opt/audio-book/docs/research/drama-2026-12/qa-calibration.md` | G1 五参数标定、L0 准入、最终可比率表；阈值改动必须在这里留新证据 |
| `/opt/audio-book/docs/ops/season_text-rehearsal.md` | 断电演练装置与证据；§2.6 的故障注入用法以它为准 |
| `docs/quality-optimization.md` | 有声书/小说质量流水线（另一条线），与本文的漫剧 QA 无重叠 |
| `README.md` | 面向用户的功能说明；本文不重复操作手册内容 |

**P1 未做**（不要按本文去验收）：三栏工作台、多版本胶片条与选用、G2/G4/G5/G6 接生产链路、G1 L0 启用、图片积分价校准、对象级 manifest、TTS。
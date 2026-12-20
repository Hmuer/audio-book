# 起名模块（naming）技术文档

**版本：** v1.3 · 2026-12-21
**代码基线：** `/opt/audio-book/audio-book`，HEAD=origin `cb243ec`；W408（小说前端起名步骤）/ W409（小说改名两段式确认）/ W410（漫剧项目源字段 PATCH 占位符校验）/ W411（本文档）已于 2026-12-20 23:05 部署（提交 `775fbf8`、`ae796d3`、`b8effa6`，部署报告 `verify/w412/report.md`）。W413（小说一键重抽后端）/ W414（前端重抽按钮/确认框）/ W416（`unresolved_slots` 口径）/ W417（前端未命名与 `count>1` 计数）随 2026-12-21 凌晨批次部署上线；W420（前端时间线「② 起名」状态由 `GET names` 驱动、摘要去重）已于 2026-12-21 01:18–01:23 部署（`cb243ec`，`verify/w421/report.md`）。
**范围：** 起名内核 `services/naming/`、灵感占位符契约、小说 / 漫剧起名接入、前端展示
**依据：** 以仓库代码为准（每条结论附 `文件:行号`）；`verify/` 下各报告的出入记在 `/opt/audio-book/verify/docs-naming/report.md`

> 一句话：**灵感阶段只写占位符、不写实名；起名阶段用本地词库 + 确定性 seed 把占位符换成真名，并记进 `name_ledger`；小说 / 漫剧消费时渲染，残留 `{{...}}` 在所有出口被拦。**

---

## 0. 术语与总览

| 术语 | 含义 |
|---|---|
| kind | 名字类型代码：`P / SECT / ORG / PET / BEAST / PLACE / SKILL / ITEM / TITLE / WORK`（`services/naming/kinds.py:11-22`） |
| slot | 槽位名 `KIND+序号`，如 `P1`、`SECT2`；也是占位符里的大写串 |
| 占位符 | 文本里的 `{{KINDn}}`，如 `{{P1}}`；10 类、同类从 1 编号、`n ≤ 99` |
| `name_slots` | 槽位规格数组（只存规格，不存候选）：`slot/kind/role/gender/era/tone/count` 七字段 |
| `name_ledger` | 名称台账（`name_ledger` 表）：`(owner_type, owner_id, slot)` → 已定名记录 + 改名历史 |
| `naming_version` | 词库集合的 sha256；词库一变，版本必变 |
| seed | 32 位整数随机种子；显式传入或由 `owner_id / slot / batch / naming_version / stage_version` 派生（`\x1f` 分隔拼接） |
| L0 / L2 | 占位符 L0 = 确定性硬校验（不过则重试/拒绝）；L2 = 启发式软告警（只提示） |

**数据流（零 LLM 运行时）**

```
灵感 distill（LLM，唯一花钱环节）
  └─ 产出 {{P1}}/{{SECT1}}… + name_slots（只存规格）→ inspiration_items.name_slots_json
       ├─ 灵感详情：按 name_slots 显示占位符 chip；用户在台账里选名/手填（PUT /api/naming/ledger）
       └─ 一键创建小说 / 漫剧：把 name_slots_json 原样复制到 CreationJob / DramaProject
            ├─ 小说 names 阶段（concept→names→bible）：ensure_names_for_job 自动采用推荐名
            │    └─ bible/characters/outline/chapter… prompt 注入「可用名清单」，消费时渲染
            └─ 漫剧 outline 入口：ensure_names_for_project 自动采用推荐名
                 └─ 大纲/卷纲/集纲/剧本 prompt 与项目源字段消费时渲染
纯文本生成（naming.generate）：pypinyin 读音 + random.Random(sha256 seed)
  零网络、零 LLM、零 DB 写入（只有台账 API 写库）
```

**已落地 / 未验收边界（不要越界写）**

| 项 | 状态 |
|---|---|
| 起名内核 10 类 + 台账 + `/api/naming/*` | 已实现并部署（W393 / W397 / W403，HEAD 已含） |
| 灵感占位符契约与旧数据兼容 | 已实现并部署（W398 / W402） |
| 小说起名阶段（后端） | 已实现并部署（W405，`4224832`）；改名两段式确认（W409）已部署（`775fbf8`） |
| 小说 names 步骤 UI（W408，含两段式确认弹窗） | 已实现并部署（`ae796d3`） |
| 漫剧起名接入（后端）+ 起名标签 UI | 已实现并部署（W399 / W401 / W406，`0e8a4a8`）；项目源字段 PATCH 占位符校验（W410）已部署（`775fbf8`） |
| 小说一键重抽（后端 W413） | 已实现，随 2026-12-21 凌晨批次部署上线；契约见 §7.7 |
| 小说一键重抽前端（W414） | 已实现，随 2026-12-21 凌晨批次部署上线；见 §9 |
| `unresolved_slots` / `unsupported_slots` 口径（W416） | 已实现，随 2026-12-21 凌晨批次部署上线；见 §7.8 |
| 前端未命名计数 / `count>1` 单列（W417） | 已实现，随 2026-12-21 凌晨批次部署上线；见 §9 |
| 前端时间线「② 起名」状态 / 摘要去重（W420） | 已实现并部署（`cb243ec`，2026-12-21 01:18–01:23，`verify/w421/report.md`）；见 §9 |
| 人工抽检 | **core 6 类尚未完成人工抽检验收**；`trial` 4 类（SKILL/ITEM/TITLE/WORK）标注「试运行」 |
| 真实 LLM 全链路效果验收 | 未做（报告均为 stub LLM / 夹具） |

---

## 1. 名字类型、可用数、词库与许可

### 1.1 10 类与质量分档

`kinds.py:37-49` 定义 `QUALITY_TIER`：`core` = 每类可用候选 ≥200、优先进生产；`trial` = 试运行。

当前实测（`naming_version = ac4225d8d0b78cf27bcb467fa01d96a74ed92e410c9e7cf6e98053a4dd54f920`，2026-12-20）：

| kind | 名称 | tier | 可用数 | 长度范围（整名） | 可传筛选键 | 词库文件 |
|---|---|---|---|---|---|---|
| `P` | 人名 | core | 20000（cap，见下） | 2–3 | gender, era, tone, surname, length | `weights.json` + `person_names.json` + `person.json` |
| `SECT` | 宗门/门派 | core | 637 | 2–4 | era, tone, length | `sect.json` |
| `ORG` | 组织/公司 | core | 575 | 3–6 | era, tone, length | `org.json` |
| `PET` | 宠物 | core | 378 | 2–3 | tone, length | `pet.json` |
| `BEAST` | 妖兽/怪兽 | core | 480 | 3–4 | tone, length | `beast.json` |
| `PLACE` | 地名 | core | 808 | 2–4 | era, tone, length | `place.json` |
| `SKILL` | 功法/技能 | trial | 9047 | 2–4 | tone, length | `skill.json` |
| `ITEM` | 法宝/道具 | trial | 1044 | 2–4 | tone, length | `item.json` |
| `TITLE` | 称号 | trial | 1002 | 2–4 | tone, length | `title.json` |
| `WORK` | 书名/剧名 | trial | 3477 | 4–4 | tone, length | `work.json` |

- 可用数由 `available_count()` 实时算（`core.py:795-826`）：**模板类是去重/去禁词/去谐音后的真实条数**；**`P` 是「姓氏池 × 合格组合池」的组合空间上界，封顶 `AVAILABLE_CAP=20000`**（`core.py:63`、`:808-813`），不是「加任意筛选都一定能凑出的数」。前端当展示数用，不要当精确可生成数。
- 这些数随 `naming_version` 变（改词库、改过滤都变）；`GET /api/naming/kinds` 按版本缓存（`core.py:844-849`），页面显示以接口为准。
- 角色 / 气质词表按 kind 各说各话（`kinds.py:88-99`）：`P` 清冷/温润/锋利/沉稳/灵动；`SECT` 正道/邪道/中立/隐世；`ORG` 正统/黑灰/新潮；`PET` 萌/憨/凶萌；`BEAST` 火/冰/雷/风/土/毒/光/暗/水/金/木；`PLACE` 仙/幽/荒/市/秘境；`SKILL` 刚/柔/奇/毒/阵；`ITEM` 攻/守/辅/邪/正；`TITLE` 尊/邪/隐/战/文；`WORK` 热血/悬疑/甜宠/虐/爽。
- 别名归一：gender `male/female/unknown|m/f|neutral/*` → 男/女/中性；era `modern/ancient/xianxia/古代…` → 现代/古风（另有「民国」见 `kinds.py:71-85`）。

### 1.2 词库文件与格式

目录：`backend/app/resources/naming/`（`banks.py:25`）。13 个文件参与 `naming_version`：9 个模板类 bank（`BANK_FILES`，`banks.py:28`）+ `weights.json` + `person_names.json` + `person.json` + `homophones.json`（`banks.py:74`）。

| 文件 | 内容 | 关键约束 |
|---|---|---|
| `weights.json`（61,890 B） | 语料聚合：姓氏频次 1074 条、男女/中性用字权重、`common_chars` 2437 字 | **sha256 硬编码锁** `WEIGHTS_SHA256`（`banks.py:39`），不符即 `naming_banks_unavailable` |
| `person_names.json`（62,036 B） | 真实名字组合池（按 era × 性别 × 1/2 字，只存组合 + 聚合频次） | **sha256 硬编码锁** `PERSON_NAMES_SHA256`（`banks.py:41`） |
| 9 个 `*.json` | 模板类词库：`templates[]` + `parts{part:{items:[{t,w,tags}]}}` | 加载时校验 schema/kind/模板引用的 part（`banks.py:127-158`） |
| `person.json` | 人名补充：性别补充字、用字气质标注 `char_tags` | `banks.py:169-182` |
| `homophones.json` | 谐音/歧义黑名单（85 条），无声调音节串 → 说明 | 少于 50 条直接拒绝加载（`banks.py:232`） |

**许可与署名（`NOTICE`、`third_party/naming/`）**

| 来源 | 许可 | 用法 | 仓库里的义务文件 |
|---|---|---|---|
| `wainshine/Chinese-Names-Corpus`（commit `47d4af8d…`） | Apache-2.0 | 离线聚合为 `weights.json` + `person_names.json`；**只存聚合统计/组合频次，不搬原文** | `third_party/naming/Chinese-Names-Corpus/{LICENSE,SOURCE.md}`、`NOTICE` §1 |
| `hythl0day/random_chinese_fantasy_names`（commit `be593f93…`） | MIT（`Copyright (c) 2021 Hetu`） | 玄幻词根种子，经清洗/改写标签/人工增补进入 9 个 bank | `third_party/naming/random_chinese_fantasy_names/{LICENSE,SOURCE.md}`、`NOTICE` §2 |
| `gushi_namer` / `funNLP` | 无 / 许可不明 | **不取用**（代码与数据均未用） | `NOTICE` §3 逐字声明 |
| `PiPiName` | MIT | **只参考抽象思路**（分类型取字位），未取用代码/数据 | `NOTICE` §3 |

- 生成脚本：`backend/scripts/build_naming_weights.py`（记录源 URL / commit / 取用文件 / 推导方式；改 `weights.json` / `person_names.json` 必须同步改 `banks.py` 里的 sha256）。
- 产物里的 `source` 字段直接给出许可说明（`banks.py:249-260`）。
- 语料实际取用的三个文件（`Chinese_Names_Corpus_Gender（120W）.txt`、`Ancient_Names_Corpus（25W）.txt`、`Chinese_Family_Name（1k）.xlsx`）记录在 `person_names.json` 的 `source.files` 与 `third_party/.../SOURCE.md`。

**fail-closed**：`weights.json` / `person_names.json` 被改一个字节，加载即抛 `NamingError(naming_banks_unavailable)` → `/api/naming/*` 与起名阶段返回 503 / 记 warning 走旧行为（`banks.py:85-110`、`:185-223`）。测试用篡改临时副本断言抛错。

---

## 2. 确定性

### 2.1 seed 派生（`core.py:90-119`）

| 输入 | 结果 |
|---|---|
| 显式 int（含 bool） | `abs(seed) % 2**32`，原样回显 |
| 显式非空字符串 | `sha256("explicit\x1f" + str)` 前 8 字节转 int，再 `% 2**32`（`_digest`，`core.py:85-87`） |
| 不传 | `sha256("derived\x1f" + owner_id + "\x1f" + slot + "\x1f" + batch + "\x1f" + naming_version + "\x1f" + stage_version)` 前 8 字节转 int，再 `% 2**32`（`_digest`，`core.py:85-87`、`:112-119`）；`stage_version` 默认 `"1"`（`core.py:97`） |

- **显式 seed 不掺 `naming_version`**：同一 seed 在同一版词库下永远得到同一批候选；换词库版本后同一 seed 会得到新一批（不保证跨版本复现，P0 不存历史词库快照）。
- 派生 seed **带 `naming_version`**：同一槽位重新生成时版本变化自然换一批。
- 只用 `random.Random(seed)`；排序键显式（`(-score, name)`），**禁用 `hash()`**；测试跨 `PYTHONHASHSEED=0/12345` 子进程逐字节比对（`test_naming_quality_w397.py`）。
- 候选输出回显 `seed` / `naming_version`（`core.py:785-792`），前端可回填再生成。

### 2.2 `naming_version`（`banks.py:69-78`）

```
lines = [f"{name}\0{sha256(file)}" for name in sorted(13 个词库文件名)]
naming_version = sha256("\n".join(lines))
```

- 当前值：`ac4225d8d0b78cf27bcb467fa01d96a74ed92e410c9e7cf6e98053a4dd54f920`。
- **只跟词库资源走**：改 `filters.py`（拼音表、过滤逻辑）或 `kinds.py` **不会**改 `naming_version`；改任何 JSON 词库必变。
- 已保存的台账行 / 灵感字段记录的是写入当时的 `naming_version` 与名字本身，**不因版本变化而变**；只有「换一批 / 重新生成」会按新版本产新候选（台账更新见 §5）。
- 缓存随版本失效：`banks._CACHE`、`filters._STATE`、`core._cache` 都按 `naming_version` 重置（`banks.py:71-78`、`filters.py:114-129`、`core.py:68-81`）。

---

## 3. 生成与过滤

### 3.1 `P`（人名）：真实组合池

- 池：`person_names.json` 按 era（`modern`/`ancient`，`民国` 复用 modern 池但标签写「民国」`core.py:169`）× 性别（male/female/neutral；中性按主池 1.0、中性 0.6 / 未指定性别 0.8 混入 `core.py:172-176`）× 名字 1 字 / 2 字分池（`:189-233`）。
- 抽样权重 = `freq**0.5 × 性别权重 × 年代权重`；两字名必须是语料里**整条出现过的组合**，不再逐字独立抽样（`core.py:216-227`）。
- 候选分 = `0.5 × 名字组合分 + 0.5 × 姓氏分`（`name_pct` + `100-40*min(rank,1000)/1000`）；气质命中 +18、年代命中 +14、多音字 -8、劝退复姓 -15（`core.py:264-295`）。
- 姓氏池：语料 1074 条里取 `freq≥30` 的 267 条 + 30 个复姓白名单（`COMPOUND_SURNAMES`，`core.py:239-244`）= **296 条随机姓氏池**（`core.py:247-256`）；防止「蕾晨光」这类分词噪声姓。显式 `surname` 不受池限制。
- **同批硬上限**（`core.py:311-322`、`:325-371`、`:421-426`）：同一给定名 ≤ `max(2, ceil(count/5))`（count 10→2、20→4、30→6、50→10）；同一姓氏 count<40 时 ≤2、≥40 时 ≤3；**显式指定姓氏时姓氏上限放开为 count**。
- `length` 是整名长度（含姓）：`P` 2–3（`kinds.py:103`）。复姓 + 单字名 = 3 字可生成；「复姓 + 2 字整名」放不下时抛中文 `姓氏「欧阳」放不下 2 字的名字`（`core.py:154-159`，错误码仍是 `invalid_filter_value`）。

### 3.2 模板类 9 种

- 枚举：`templates × itertools.product(parts)`，按词库文件顺序完全确定；枚举期跳过**相邻 part 直接拼接且首尾同字**的冗余组合（`_redundant_join`，`core.py:466-489`；仅不同 part 之间，叠字模板 `{char}{char}` 不拦）。
- 同批 part 限量：`cap = max(floor, ceil(count / 该 part 条目数))`，`floor = 1 if count≤30 else 2`（`_template_caps`，`core.py:590-602`）。
- 选取：按 `(-score, name)` 排序后，`1/(rank+1)` 权重无放回抽样，并乘 `1/(1+2×已用 part 次数)`；候选池不截断（`core.py:605-661`）。
- `PET` 额外两道同批上限（只对 `kind=="PET"`，`core.py:775-782`）：叠字整批上限 `max(1, min(n_doubled, max(count//3, need)))`（优先 ≤1/3，非叠字不够时才补足计数）；首字/尾字各 ≤1（count≤30）或 ≤2（count≥40），且仅当池 ≥ `3×count` 时启用（`core.py:664-683`）。
- 凑不满直接抛 `insufficient_candidates`，**不静默少给**（`core.py:366-370`、`:656-660`、`:582-586`）。

### 3.3 六级过滤（`filters.py:1-11`）

| 级 | 实现 | 作用面 |
|---|---|---|
| ① 常用字 | `common_chars` 2437 字（语料派生） | **只作用 `P` 用字池**；其余 9 类不做字表闸 |
| ② 多音字 | `pypinyin(heteronym=True)` → 标 `polyphone:true` 并 -8 降权，**不删** | `P` 名字部分 |
| ③ 谐音 | 无声调音节序列 2–3 音节滑窗匹配 85 条黑名单，命中即拦（`filters.py:289-304`） | 全 10 类 |
| ④ 惯用名禁词 | 复用 W388 `cliche_names`；生成侧**整名相等 / 正则 fullmatch**（`filters.py:308-315`），不误杀「陆沉舟/林晚晴/楚风吟」；自由文本仍子串 | 全 10 类；`青/玄/天/云/霄/辰/轩/凡/婉/雪` 从 `P` 用字池剔除，其余 kind -12 并打 `universal_char` |
| ⑤ 库内已用名 | 归一化后命中 → -25 降权 + `used_name_avoided` 写进 `why`；`exclude` / `used_names` 硬排除 | 全 10 类 |
| ⑥ 去重 | 同批按 `normalize_name` 去重；同项目重名由台账硬拦（`name_conflict`） | 全 10 类 |

- `era` / `tone` 软筛选：模板类先过滤，命中不足 `count` 时退回全量（只降权+打 `tone_mismatch`/`era_mismatch`，`core.py:560-564`）；`P` 的 era 硬筛池、tone 只加分。
- 归一化 `normalize_name`：NFKC + 去空白 + `casefold()`（`filters.py:132-139`）。

### 3.4 拼音与多音字表（`filters.py:46-109`、`:202-285`）

| 表 | 规模 | 作用位置 |
|---|---|---|
| `SURNAME_TONE_UNIT` | 26 个单字多音姓（单/解/仇/区/查/曾/乐/燕/盖/召/种/繁/朴/缪/覃/翟/秘/任/华/应/卜/过/藏/祭/肖/纪） | 仅姓氏位（`surname_mode=True`，即 `P`） |
| `COMPOUND_SURNAME_TONE_UNIT` | 4 个复姓整词（尉迟 yù chí、令狐 líng hú、长孙 zhǎng sūn、澹台 tán tái） | 仅姓氏位，长度优先 |
| `WORD_TONE_UNIT` | 27 个词（长风/长明/…/重楼/朝阳/无相/旋风 等），最长词优先 | 任意位置 |
| `GIVEN_CHAR_TONE_UNIT` | 3 个名字位单字（长 cháng、朝 zhāo、子 zǐ） | `P` 名字位 |

- 调用：`pinyin_info(name, surname_mode=(kind=="P"))`（`core.py:687-691`），返回 `(带调拼音, 声调串如 4-2-1)`；`polyphone` 只看**名字部分**是否多音（姓氏位多音不抬高该布尔，`:692`）。
- 已知口径 / 偏差（报告已记，代码保持）：
  - 「朴」作姓保持 `piáo`（词典口径；另一派读 `pǔ`，未改，改表需同步改测试断言）。
  - 「墨行」（ORG 词根）保持 `mò xíng`，商行义理论应 `háng`，作者意图无法确定，未强改。
  - 表是**人工维护白名单**：词库新增多音词没登记就会退回 pypinyin 默认读音，靠 `test_naming_pinyin_w403.py` / `w405` 与抽检防回归。

### 3.5 长度范围与报错文案

`LENGTH_RANGE`（`kinds.py:102-113`）与校验（`core.py:154-159`）：

| 错误 | 触发 | 文案示例 | code |
|---|---|---|---|
| 长度越界 | `length` 不在该 kind 范围 | `人名的字数只能是 2–3 字` | `invalid_filter_value` |
| 姓氏放不下 | `length < len(surname)+1` | `姓氏「欧阳」放不下 2 字的名字` | `invalid_filter_value` |
| count 越界 | 不在 1–50 | `count 必须是 1–50 的整数` | `invalid_count` |
| 候选不足 | 过滤/上限后不足 | `可用候选不足（要 N 个，…只能凑出 M 个）` | `insufficient_candidates` |

### 3.6 候选输出字段（`core.py:687-712`）

```json
{"name":"王亚文","kind":"P","pinyin":"wáng yà wén","tone_pattern":"2-4-2",
 "era":"现代","tone":["温润"],"length":3,"tags":["era:现代","tone:温润"],
 "source":{"bank":"weights.json+person_names.json+person.json","license":"Apache-2.0 (weights/person_names, Chinese-Names-Corpus) / 本项目手写标注"},
 "score":78.5,"why":"…","polyphone":false,"gender":"女"}
```

- `polyphone` 恒定为布尔（不是缺省字段）；`tags` 只放 `tone:*` / `era:*` 语义标签，内部备注（`used_name_avoided` / `tone_mismatch` 等）只进 `why`；`normalized_name` 不对外返回。
- `score` 是展示/排序用的分（0–100），不是可复现的「质量分」。

---

## 4. 占位符契约

实现是纯函数 `backend/app/services/naming/placeholders.py`（不碰 DB / 网络 / LLM）。

### 4.1 语法

- 合法：`{{<KIND><n>}}`，ASCII 双花括号；KIND ∈ 10 类；`n` 1–99、不以 0 开头（`placeholders.py:49-51`）。
- 其它任何 `{{...}}`（小写 kind、`P0`、`P100`、带空格、孤立 `{{`/`}}`）都算语法错（`find_bad_placeholders`，`:161-176`）。
- 与灵感既有示例占位符（`<…>` 文案）无关，不要混。

### 4.2 `name_slots` 规格字段

存 `inspiration_items.name_slots_json`（可空 Text）→ 创建时复制到 `CreationJob.name_slots_json` / `DramaProject.name_slots_json`。每条只允许七个字段，多/少都报错（`slot_spec_errors`，`placeholders.py:241-293`；`SLOT_FIELDS`，`:59-61`）：

| 字段 | 类型 / 可空 | 规则 |
|---|---|---|
| `slot` | string，必填 | `KIND+序号`（`P1`/`SECT2`），前缀须与 `kind` 一致；同数组不得重复 |
| `kind` | string，必填 | 10 类之一 |
| `role` | string，必填 | 该 kind 的固定枚举（见下表） |
| `gender` | string 或 null | `male / female / unknown` |
| `era` | string 或 null | `modern / ancient / xianxia` |
| `tone` | string[] 或 null | 每项非空字符串（灵感 LLM 写 1–3 个气质词） |
| `count` | int ≥1，默认 1 | 同槽位要几个名字；**`count>1` 下游显式不支持**（见 §7/§8） |

**role 枚举（按 kind；31 个值，`placeholders.py:67-112`）**

| kind | role（英文 = 中文） |
|---|---|
| `P` | `protagonist`=主角 / `antagonist`=反派 / `supporting`=配角 / `functional`=功能角色 |
| `SECT` | `protagonist_faction`=主角阵营 / `antagonist_faction`=反派阵营 / `neutral_faction`=中立势力 |
| `ORG` | `protagonist_org`=主角组织 / `antagonist_org`=反派组织 / `neutral_org`=中立组织 |
| `PET` | `companion`=伙伴宠物 / `mascot`=萌宠 / `antagonist_pet`=敌方灵宠 |
| `BEAST` | `ally`=友方妖兽 / `enemy`=敌对妖兽 / `mount`=坐骑 / `monster`=凶兽 |
| `PLACE` | `core_scene`=核心场景 / `recurring_scene`=常驻场景 / `backdrop`=背景地点 |
| `SKILL` | `protagonist_skill`=主角功法 / `antagonist_skill`=反派功法 / `support_skill`=辅助功法 |
| `ITEM` | `key_item`=关键道具 / `clue_item`=线索道具 / `macguffin`=核心宝物 |
| `TITLE` | `protagonist_title`=主角称号 / `antagonist_title`=反派称号 / `honorific`=尊称 |
| `WORK` | `core_work`=核心作品 / `referenced_work`=引用作品 |

**枚举 → 起名筛选值映射**（`placeholders.py:122-123`；`slots_to_naming_params`，`:595-625`）

| 槽位字段 | 起名 API 值 |
|---|---|
| `gender` | `male→男`、`female→女`、`unknown→中性`；`null` = 不传（不限） |
| `era` | `modern→现代`、`ancient→古风`、`xianxia→古风`；`null` = 不传 |
| `tone` | 只取该 kind 词表内**第一个合法值**作为**单个字符串**；无合法值/未提供 → 不传（避免 `generate` 400） |

> 为什么 tone 只传一个：`POST /api/naming/generate` 的 `tone` 是单个字符串且必须在 kind 词表内（`core.py:143-147`）；灵感 LLM 写的「孤绝」之类不在词表，必须过滤。

### 4.3 `title` / `theme` 规则

- `title` = 工作标题：**零占位符**、不得含书名号 `《》`、不得命中结构性专名抽取（后缀型：宗/派/诀/公司/真人…、引号内专名）→ 否则 L0 拒绝（`validate_title`，`placeholders.py:303-318`）。需要书名时正文用 `{{WORK1}}`。
- 常见姓 + 2–3 字的姓氏启发式**只进 L2 告警、不进 title 硬校验**（`suspected_unplaced_names(include_surname=False)`，`:340-373`）——「王牌」「江南」这类合法主题词会命中姓氏表，放进 L0 会误杀整次付费生成。
- `theme` 是一句话情绪短语（prompt 约束 ≤40 字，`prompts.py:190`）；`novel_payload.theme` 才是 200–4000 字主题正文（按**渲染后长度估算**校验，见 §4.4）。

### 4.4 L0 / L2 与裁剪

**L0 硬校验**（`validate_payload`，`placeholders.py:398-457`；由 `distill._validate_placeholders` 调用）：

1. 文本中所有 `{{...}}` 语法合法；
2. 文本引用的 slot 必须在 `name_slots` 声明（未声明 → 拒绝）；
3. **未被正文引用的 slot 自动裁掉**（不整条拒，写回 `kept_slots`）；
4. 每个 slot 的字段/枚举/类型合法、无多余字段、role 属于该 kind；
5. `title` 规则（§4.3）；
6. W388 禁词（`check_cliche_names` 扫整个 payload，子串/整名口径沿用，见 `distill.py:99-100`）。

失败抛 `PlaceholderRuleError`（同时继承 `PlaceholderValidationError` 与 `InspirationError`，`distill.py:25`）→ 走 distill 重试链（见 §6）。

**L2 软告警**（`lint_payload`，`placeholders.py:376-391`）：用 `drama.proper_collision.extract_names_from_text` 抽「后缀型专名/引号名」+ 常见姓 Top120 的 2–3 字启发式；只 `warning` 日志，详情接口按存量字段现算返回 `name_warnings`（不新增 DB 列）。`slots is None`（旧行）直接返回 `[]`。

**下游保留校验**：`check_slots_preserved(before, after)`（`:512-535`）比对改写前后占位符集合，抓「丢失 / 凭空新增 / 语法坏」；供下游消费端校验用。

### 4.5 比对归一与长度估算

- `normalize_for_comparison(text)`（`placeholders.py:542-553`）：把合法占位符替换成不可比 token 后删除（等价空串）。已用于灵感去重 `dedupe._norm_title` / `topic_dedupe_key` 与原创闸门 `originality.normalize_text` / `local_elements`——不同新条目的 `{{P1}}` 文本不再互相撞 elements_hash/要素重合。全占位符文本归一化为空串；极端「全占位符主题」的 dedupe key 退回去花括号原串避免空 key（报告 §6.4）。
- `estimate_rendered_length(text)`（`:556-560`）：`len(text) − 3 × 占位符出现次数`（`{{P1}}` 6 字符按 3 字名折算）。`novel_payload.theme` 的 200–4000 字校验按此估算（`distill.py:107-119`）。
- `render_text(text, mapping, missing="keep"|"empty"|"raise")` / `render_payload`（`:472-509`）：单趟替换，真名原样插入，不做二次 `format()`；mapping key 同时接受 `P1` 与 `{{P1}}`。

---

## 5. 名称台账 `name_ledger`

### 5.1 表结构

定义：`backend/app/db/models.py:1649-1702`；`create_all` 建表，**19 列**：

`id` / `owner_user_id`（FK users SET NULL, index）/ `owner_type` / `owner_id` / `slot` / `kind` / `name` / `normalized_name` / `name_pinyin` / `tone_json` / `tags_json` / `source` / `locked` / `superseded` / `seed` / `naming_version` / `stage_version` / `created_at` / `updated_at`。

**5 个索引**（`models.py:1659-1680` + `owner_user_id` 列级 index）：

- `ix_name_ledger_owner(owner_type, owner_id)`
- `ix_name_ledger_name(owner_type, owner_id, normalized_name)`
- **部分唯一** `ux_name_ledger_slot(owner_type, owner_id, slot) WHERE superseded = 0`
- **部分唯一** `ux_name_ledger_active_name(owner_type, owner_id, normalized_name) WHERE superseded = 0 AND name IS NOT NULL`

旧库补索引在 `backend/app/db/session.py:310-321`（`_NEW_INDEXES` 幂等 `CREATE UNIQUE INDEX IF NOT EXISTS`，WHERE 条件与模型逐字一致）。

### 5.2 归属与唯一性口径

- `owner_type` ∈ `inspiration / novel / drama`（`ledger.py:40`）；`owner_id` 统一存字符串（灵感条目是 int 转字符串，小说/漫剧是项目 id）。
- **唯一性不含 `owner_user_id`**：唯一键是 `(owner_type, owner_id, slot)` 与 `(owner_type, owner_id, normalized_name)`（与 W393 设计一致）；「跨项目放行」靠不同 `owner_id` 表达。查询/写入都按 `owner_user_id + owner_type + owner_id` 过滤（`_active`，`ledger.py:124-155`），跨用户不可见。
- **同项目不重名**：另一槽位已用归一化后同名 → `name_conflict`（`ledger.py:304-312`），DB 部分唯一索引兜底并发（`:326-330`）。
- **跨项目只降权不拦**：查重只在同项目内；生成侧「已用名」来自调用方传入的 `used_names`，命中 -25 降权不排除。**没有全局「这个名字有没有人用过」查询接口**。
- 源 `source` ∈ `auto / manual`（`ledger.py:43`）。手填名只拒 `{{`、`}}`、控制字符、超 24 字 → `invalid_name`（`filters.py:141-154`），**不查禁词**（整词子串会误杀正常名）。

### 5.3 状态与生命周期

状态由三个字段表达：`superseded`（旧行留痕）、`locked`（锁定）、`name=NULL`（未定名）；**没有 DELETE**。

```
（无行）
  ├─ 生成/采用 → 活跃行 name=候选, source=auto|manual, locked=false（自动采用）/ true（adopt_entry 默认）
  ├─ 相同 slot 同名重写 → 幂等：不新增行，只同步 locked/source/pinyin/tone/tags/seed/naming_version
  ├─ 换名/改手填 → 旧行 superseded=1，新增活跃行（同项目重名/锁定先拦）
  ├─ 锁定（lock）→ locked=true；锁定后换名 → slot_locked 409（先 unlock）
  ├─ 解除（clear）→ 旧行 superseded=1，新增活跃行 name=NULL, locked=false
  └─ 锁/清除不存在的槽位 → 400（先写名字）
```

- 幂等：同槽同名重写只更新展示字段，返回 `{created:false, changed}`，**id 不变**（`ledger.py:267-295`）。
- `set_lock` 槽位不存在 → `invalid_filter_value` 400（`:354-377`）；`clear_slot` 槽位不存在同样 400（`:380-408`）。
- `adopt_entry`（`:411-436`）是「自动流程采用候选」的便捷入口：只落采用的那一个，默认 `locked=True`；漫剧自动采用时传 `locked=False`（见 §8）。

### 5.4 API `/api/naming/*`（`backend/app/api/naming_routes.py`，前缀 `:60`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/naming/kinds` | `{items:[{kind,label,valid_filters,quality_tier,available_count,length_range,filter_options}], naming_version}`（`core.py:829-849`） |
| POST | `/api/naming/generate` | 体 `{kind,count,gender?,era?,tone?,surname?,length?,exclude?,seed?}`，默认 `count=10`；**不写库**；返回 `{candidates,seed,naming_version,quality_tier,kind,count}` |
| GET | `/api/naming/ledger?owner_type=&owner_id=[&include_superseded=true]` | 读台账 `{owner_type,owner_id,items}` |
| PUT | `/api/naming/ledger/{owner_type}/{owner_id}` | 体 `{slot,kind,name?,tone?,tags?,locked?,source?,seed?,naming_version?,stage_version?,action?}`；`action` = `write`（默认）/`lock`/`unlock`/`clear` |
| GET | `/api/naming/ledger-names?owner_type=&owner_id=` | `{owner_type,owner_id,names}` 活跃名字列表 |

- 错误映射（`naming_routes.py:63-79`，body 恒为 `{"detail":{"code":..,"detail":..}}`）：400 = `invalid_kind / invalid_filter / invalid_filter_value / invalid_name / invalid_surname / invalid_count`；409 = `insufficient_candidates / name_conflict / slot_locked`；503 = `naming_banks_unavailable`。
- 归属校验（`_check_owner`，`:118-135`）：`inspiration` 走 `int(owner_id)` 查 `InspirationItem`（不存在 404；非 admin 且 owner 不匹配 403）；`novel` / `drama` 走 `get_project_for_user`。
- **已知边界（代码实际行为）**：`admin` 能通过归属校验，但 `list_entries` / `write_entry` 仍按 `current_user.id` 过滤 owner_user_id（`naming_routes.py:196`、`:234`），因此 admin 读他人项目台账会得到空列表、写会记到 admin 名下。非 admin 无此问题。由 `test_naming_api_w393.py:286-306` 只断言 200，未断言内容。
- 前端 contract：`PUT` 必须带 `slot` + `kind`（Lock/Unlock 也要带 kind）；`LedgerWriteReq` **没有 `pinyin` 字段**，选名后台账的 `name_pinyin` 为 null（前端不需要拼音显示）。

---

## 6. 灵感侧

### 6.1 Prompt（`backend/app/services/inspiration/prompts.py`）

- 第 11 条：保留 W388 命名条款与禁词块（`prompts.py:142-150`）。
- 第 12 条：**所有具名实体一律用占位符，不写实名**（`:151-171`）：10 类 KIND 清单、`{{KINDn}}` 写法、同一实体全卡复用同一占位符、`title` 零占位符/无《》、必须输出 `name_slots` 数组（每槽七字段、role 用该 kind 允许值、gender/era/tone/count 规则）、slot 与正文一一对应、无具名实体输出 `[]`。
- `render_slot_roles()`（`:13-18`）把 10 类 kind 的 role 允许值注入 prompt；JSON 格式示意里也带 `name_slots` 样例与占位符写法（`:183-196`）。
- `DistilledInspiration.name_slots: list`（`types.py:148-149`，默认 `[]`）。

### 6.2 distill 校验与重试

- `validate_distilled(d, cell)`（`distill.py:63`）顺序：标题复述检查 → `check_cliche_names`（W388）→ `_validate_placeholders(d)`（W398）→ source_ids 回填 → `novel_payload.theme` 按渲染后长度校验（`:99-119`）。
- `_validate_placeholders`（`:122-149`）：`parse_name_slots` → `validate_payload`（L0）→ 不通过抛 `PlaceholderRuleError`；未引用 slot 自动裁掉并写日志；`apply_validation` 写回；L2 `lint_payload` 只 warning。
- 重试：`distill()` 循环 `range(DISTILL_RETRIES + 1)`，`DISTILL_RETRIES=2`（`:28`、`:470-497`）；每次重试从基准 prompt 重建 + `CORRECTION_HEADER` + 针对性纠正段（`build_correction` 占位符分支）；两次仍不过 → 抛错不落库。
- 落库：`_build_item` 写 `name_slots_json`（新生成始终写 `[]` 或规格数组；旧行 NULL 不回填）（`services/inspiration/pipeline.py:1059-1062`）。

### 6.3 详情 API 与列表

- `GET /api/inspirations/{id}` 的 `_item_detail`（`inspiration_routes.py:281-367`）追加：
  - `name_slots`：`parse_name_slots(name_slots_json)` 解析结果；**旧行 NULL → `null`**；新条目无具名实体 → `[]`；坏数据兜底为 `null`；
  - `name_warnings`：按存量字段现算的 L2 告警（字符串数组）；旧行 `[]`。
- 列表接口未加字段（不破坏既有前端）。

### 6.4 PATCH 编辑校验（W402，`inspiration_routes.py:1063-1099`）

- 仅对 `name_slots_json IS NOT NULL` 的新条目：在赋值/commit 前，用 `_placeholder_patch_view`（`:237-263`，改了取新值、没改取旧值）跑 `validate_payload`：
  - 语法错 / 引用未声明 slot / role·gender·era·count·tone 非法 / title 违规 → **422**，`_placeholder_errors_text` 给可读中文；**不落库**。
  - 编辑后不再引用的 slot 自动从 `name_slots_json` 裁掉写回（与 distill 一致）。
  - 新条目 `name_slots=[]` 且文本写占位符 → 未声明 → 422；去掉占位符可存。
- 旧条目 `name_slots_json IS NULL`：跳过校验（保持旧行为）。
- 局限：`PatchItemReq` 不含 `name_slots`，**UI/接口都不能回写槽位规格**。

### 6.5 旧数据兼容

- 旧 31 条（`name_slots_json IS NULL`）：列表/详情正常；详情 `name_slots: null`、`name_warnings: []`；不显示占位符 chip、不跑 L0/L2、不追溯不回填。
- 新条目必须带 slots（`[]` 表示无具名实体）。
- 部署后实测（W407）：`inspiration_items` 31 行 `name_slots_json` 全 NULL，数据零改写。

---

## 7. 小说接入（W405）

### 7.1 阶段位置与迁移

- 阶段序列：`concept → names → bible → characters → outline → freeze → write → qa → finalize`；`STAGE_HANDLERS` 里 `"names": gen_names`（`services/novel/orchestrator.py:1520-1531`），`gen_names` 在 `:381-435`；`names` 已进 `EARLY_LOCK_STAGES`（`:1473`），`names` 依赖 `payload.concept`（`:1481`）。
- 可单独触发 `POST /api/novel/jobs/{id}/stage/names`，也在 run-all 顺序里。
- 槽位来源：灵感一键创建（`inspiration_routes.py:1418` 把 `name_slots_json` 传给 `create_job_row`，`services/novel/create_job.py:41/57`）落到 `CreationJob.name_slots_json`（**只存规格，不存候选**，不塞 `payload_json`）；手填创建不带槽位（旧行为）。
- 迁移：`CreationJob` 新增 3 列——`name_slots_json TEXT NULL`（旧行 NULL）、`names_version INTEGER DEFAULT 0`、`names_skipped BOOLEAN DEFAULT 0`（`models.py:549-553`）；`session.py:135-137` 的 `_CREATION_JOB_NEW_COLUMNS` 幂等 `ALTER TABLE` 补列，**没有新表**。

### 7.2 `ensure_names_for_job`（`services/novel/names.py`）

- 旧任务 `name_slots_json IS NULL`：`gen_names` 记 `reason=no_slots, skipped=true` 并把 stage 推到 `names` 后继续，不追溯、不阻塞（`orchestrator.py:388-399`）。
- 每个槽位按 `full → relax_tone（丢 tone）→ relax_era（丢 tone+era）→ pool（不传筛选）` 确定性降级链生成（`names.py:421-468`），**仅对 `insufficient_candidates` 降级**；其余错误不降。仍不足 → 记 `failed_slots` + `error`，**不抛、不阻塞**。
- 幂等：已锁定（`locked=true`）或已手选（`source=manual`）的槽位不覆盖；重跑只补缺名槽位。首次生成默认采用（`locked=false`）。自动采用名字写 `name_ledger`（`owner_type='novel'`、`owner_id=str(job_id)`）。
- `count>1` 槽位显式不支持：候选/选名/锁定 422 `UNSUPPORTED_SLOT_COUNT`，`names` 状态里 `count_supported=false` + 中文 warning。
- `concept` 阶段若 LLM 输出了 `{{WORK1}}` 书名，`gen_names` 用台账渲染后的书名回填 `job.title`（`render_concept_title`，`names.py:676`）；仍有残留则保持建项目时的标题。

### 7.3 渲染与 prompt 注入

- 渲染在**消费处**做，不改 `payload_json` 原文：`render_job_fields`（`names.py:629`）默认 `preserve_missing=False` → 进 LLM 的文本用 `sanitize_for_prompt` 清掉未解析占位符；导出闸门用 `preserve_missing=True` 保留残留供扫描阻断。
- 「可用名清单」块 `available_names_block`（`:689`）注入 7 个 prompt 模板：`bible.md / characters.md / outline_chunk.md / outline_single.md / outline_repair.md / chapter_prose.md / chapter_segment.md`（各含 `${available_names}`）；要求「只用清单里的名字、不得自造专名、不得改名」；跳过起名时该块为空串。
- `concept.md` 补「占位符原样保留」硬规则；`gen_concept` 的 slot 保留检查只诊断（写 `payload.concept_slot_warnings`，不阻断，`orchestrator.py:361-370`）。
- `gen_characters`：清单人名必须出现在角色表，缺失先重试、重试耗尽做确定性回填（替换同名分量角色，不新建角色）；台账来源的名字不再按「模板名/跨书重名」硬拦（降级为 soft 提示）。

### 7.4 跳过 / 取消跳过 / 改名

- 跳过（`names_skipped=true`）：回退旧行为（LLM 自造名），进 LLM 前清 `{{...}}`，导出可正常；台账不动（`names.py:1115-1126`）。
- 取消跳过：`POST .../names/skip {skipped:false}` → 先把 `names_skipped=0`，再幂等 `ensure_names_for_job` 补齐缺失槽位。
- 改名（非首次选名，`select_name`，`:1197-1365`）：
  1. `job.names_version += 1`；
  2. 同步 `NovelCharacter.name`（带同书同名冲突检查，409 `NAME_CONFLICT`）与 `payload.characters[i].name`；
  3. 扫描已生成大纲（`volume[..]` / `chapter[..]` / `outline.main_line`）与章节标题/正文（读 `body_path`），返回 `affected_chapter_idxs` / `affected_outline_paths`；
  4. payload 追加 `names_invalidations[]`（只留最近 20 条）与 `stale_after_rename=true`；
  5. **不自动替换已生成正文**。
- **改名两段式确认（W409，已部署 `775fbf8`）**：`select_name(..., confirm=True)` 服务函数默认 `True`（内部调用/旧测试保持语义），**HTTP 层默认 `confirm=false`**（`novel_names_routes.py:97-101`）。规则：
  - **错误优先**：非法名 / 槽位锁定 / 台账重名 / 角色重名，无论 `confirm` 是什么都在写入前抛出（返回码不变，不返回 `requires_confirm`）；
  - 槽位已有不同的当前名（改名）且 `confirm!=true` → **不写库**（不改台账、不 bump `names_version`、不改角色），HTTP 200 返回 `{applied:false, requires_confirm:true, affected_chapter_idxs, affected_outline_paths, renamed:true, entry:<旧行>}`（预览，`names.py:1267-1288`）；
  - `confirm=true`（或首次起名/同名）→ 走生效路径，返回 `applied:true`（`:1355`），才 bump / 改角色 / 写 `names_invalidations`；
  - 预览与生效用同一个 `_rename_impact` 扫描函数（`names.py:1143-1194`），受影响列表口径一致；
  - 旧客户端不传 `confirm` 时改名不会生效——这是有意的行为变化。
  - 前端 `NovelNamesTab.tsx` 按此实现：先发 `{name}`，若 `applied=false && requires_confirm` 弹「确认改名影响」，点「确定改名」才发同一请求 + `confirm:true`；取消不发（`NovelNamesTab.tsx:43-120`、`:228-252`）。
- **没有 `content_versions` / `content_invalidation`**：小说侧不存在这套表，**不伪造**；用 `names_version` + `payload.names_invalidations` + `stale_after_rename` 表达失效，不自动替换正文。

### 7.5 导出闸门（4 个入口，全部 409 `PLACEHOLDER_RESIDUE`）

| 入口 | 扫描实现 | 位置 |
|---|---|---|
| `GET /api/novel/jobs/{id}/export` | `chapter_text_residues(chapters, title)`（最新版本正文 + 书名） | `novel_routes.py:734-760`、`names.py:1786` |
| `GET /api/novel/jobs/{id}/publish-package` | `job_placeholder_residue(session, job)`（concept/角色/大纲/章节/标题全字段） | `novel_routes.py:771-783`、`names.py:1841` |
| `POST /api/novel/jobs/{id}/to-audiobook` | `audiobook_bridge.to_audiobook` → `build_full_text` 抛 `PlaceholderResidueError` | `novel_routes.py:719-731`、`audiobook_bridge.py:24-53` |
| `POST /api/agent/novel/jobs/{id}/to-audiobook` | 同上 | `agent_routes.py:702-710` |

- 返回体：`{"detail": {"detail": "<可读中文>", "code": "PLACEHOLDER_RESIDUE", "placeholders": [{"path","token"}…][:20]}}`（`novel_routes.py:194-200`）。
- 不受 `NAMING_ENABLED` 影响（关只关新生成；已落库残留照样拦）。
- 粒度：`export` 只扫书名 + 最新章节正文；`publish-package` / 有声书扫全字段；历史版本残留不拦导出（只取最新版本）。

### 7.6 接口契约（`api/novel_names_routes.py`，prefix `/api/novel`，`:57`；鉴权同小说路由）

| 方法 | 路径 | 参数 / 说明 |
|---|---|---|
| GET | `/api/novel/jobs/{job_id}/names` | `candidates` 0..10 默认 3；返回槽位 + 当前名 + 候选 + 跳过/锁定状态 |
| GET | `/api/novel/jobs/{job_id}/names/candidates` | `slot` 必填 ≤32、`batch` ≥0、`count` 1..20 默认 5；不写库 |
| POST | `/api/novel/jobs/{job_id}/names/{slot}/select` | `{name:1..64, locked?:bool, confirm?:bool=false}`；首次起名/同名直接生效；改名不传 `confirm:true` 只返回预览（`applied=false, requires_confirm=true`），不写库（W409） |
| POST | `/api/novel/jobs/{job_id}/names/reroll` | `{confirm?:bool=false}`；对所有未锁定槽位一键重抽，默认只预览、`confirm:true` 才生效（W413，随 2026-12-21 凌晨批次部署上线；契约见 §7.7） |
| POST | `/api/novel/jobs/{job_id}/names/{slot}/lock` | `{locked:bool=true}` |
| POST | `/api/novel/jobs/{job_id}/names/skip` | `{skipped:bool=true}` |

`GET .../names` 顶层字段（`names_state`，`names.py:1058-1074`）：`novel_job_id / stage / status / naming_enabled / has_slots / skipped / names_skipped / names_version / naming_version / slots[] / entries / unresolved_slots / unsupported_slots / available_names / job_placeholders`。`slots[]` 每项：`slot / kind(upper code 如 P) / kind_label / role / role_label / label / gender / era / tone / count / count_supported / name / current / locked / source / missing / candidates / next_batch`，异常时带 `candidate_error`，`count>1` 时带 `warning`。**`unresolved_slots` / `unsupported_slots` 的口径见 §7.8（W416）；`slots[].missing` 未随 W416 改口径。**
（注：W405 报告示例里把 `kind` 写成 `"person"`，**实际返回大写 kind 代码**，如 `"P"`，中文在 `kind_label`。）

- `POST select` 返回：`novel_job_id, slot, kind, name, old_name, renamed, applied, names_version, locked, entry, affected_chapter_idxs, affected_outline_paths, updated_characters, invalidations, requires_confirm, stale_after_rename`（预览分支 `names.py:1267-1288`，生效分支 `:1349-1365`）。**以 `applied=true` 为成功信号**；生效分支里的 `requires_confirm` 仍表示 `bool(affected_chapters)`，不要用它判断是否已改。
- `GET /api/novel/jobs/{id}` 的 `_job_public` 新增 `has_name_slots / names_skipped / names_version`（`novel_routes.py:160-162`），旧任务 `has_name_slots=false`。
- 错误码：404 `NAME_SLOT_NOT_FOUND`；409 `NO_NAME_SLOTS`（旧任务无 slots 调候选/选名/锁定/重抽）、`NAME_CONFLICT`、`NAME_ASSET_CONFLICT`、`SLOT_LOCKED`、`INSUFFICIENT`、`PLACEHOLDER_RESIDUE`；422 `UNSUPPORTED_SLOT_COUNT`；400/503 复用命名内核码。

### 7.7 一键重抽（W413，随 2026-12-21 凌晨批次部署上线）

`ensure_names_for_job` 只补缺失槽位、不碰已有名；重抽会把**所有未锁定槽位**（`source=auto` 与 `source=manual` 都算）的当前名换成新推荐名，旧名在台账留 supersede 记录。入口 `POST /api/novel/jobs/{job_id}/names/reroll`（`api/novel_names_routes.py:274-315`），请求体 `NameRerollReq`（`novel_names_routes.py:112-114`，`confirm` 默认 `false`）；服务层 `reroll_names`（`services/novel/names.py:1385-1701`）与 `_reroll_seed`（`novel/names.py:1369-1383`）；**HTTP 层默认预览，服务层 `confirm` 默认 `True`**（内部调用沿用直接生效语义）。

| 场景 | `confirm` | 行为 | HTTP / 响应关键字段 |
|---|---|---|---|
| 有未锁定槽位、新名与现名不同 | 缺省 / `false` | **不写库**：不换台账、不 bump `names_version`、不改 `NovelCharacter.name`；只算新名 + 受影响集 | 200 `applied=false, requires_confirm=true, batch=<当前 names_version>, names_version=<当前>, changes[], locked_skipped_slots[], unsupported_slots[], failed_slots[], affected_chapter_idxs, affected_outline_paths, updated_characters=[], invalidations=[], no_change=false` |
| 同上 | `true` | 按同一 seed 复算并落库 | 200 `applied=true, requires_confirm=false, names_version=<旧+1>, changes[], updated_characters[], invalidations[], stale_after_rename, affected_chapter_idxs, affected_outline_paths` |
| 无未锁定槽位 / 算出的名字与现名相同 / 全是失败或 `count>1` | 任意 | 不改名、不 bump、不清 `names_skipped` | 200 `applied=true, requires_confirm=false, changes=[], no_change=true`（仍回 `locked_skipped_slots` / `unsupported_slots` / `failed_slots`） |
| `NAMING_ENABLED=false` | 任意 | 不生成 | 200 `applied=true, changes=[], no_change=true, naming_enabled=false` |
| 任务没有起名槽位（`name_slots_json` 为空） | 任意 | 路由先判 `job_slots(job)` | 409 `detail.code="NO_NAME_SLOTS"`（`novel_names_routes.py:296-297`、`:93-94`） |
| 重名（变更之间 / 撞未重抽槽位现名） | 任意 | 写前全量预检，**一个槽位都不写** | 409 `detail.code="name_conflict"`（`novel/names.py:1529-1556`） |
| 撞已有角色名（非该槽位旧名对应角色） | 任意 | 同上，不写 | 409 `detail.code="NAME_ASSET_CONFLICT"`（`novel/names.py:1556-1565`；路由 `novel_names_routes.py:303-305`） |
| 未登录 / 非本人任务 | 任意 | 与既有 names 路由一致（`writable=True`） | 401 / 403 / 404（`_job_for_user`，`novel_names_routes.py:82-91`） |

响应顶层固定带 `novel_job_id`，其余字段即服务层 `result`（路由 `novel_names_routes.py:315`）。

`changes[]` 单项（预览与生效同一视图，`novel/names.py:1587-1603`）：

```json
{"slot": "P1", "kind": "P", "kind_label": "主角", "label": "待命名·主角（女·古代）",
 "role": "protagonist", "role_label": "主角",
 "old_name": "沈砚舟", "new_name": "陆子虞",
 "tier": "full", "degraded": false, "dropped_filters": []}
```

- `old_name=null` = 该槽位原本没有名字（重抽等同首次起名，不产生 supersede 行）；`tier != "full"` 表示命中了既有降级链（`relax_tone` / `relax_era` / `pool`），`dropped_filters` 列出被放弃的筛选。
- `failed_slots[]` 每项 `{slot, code, error}`；单槽异常 / 候选为空只进这里、该槽保持原样，**不阻塞其余槽位**（`novel/names.py:1474-1496`）。`count>1` 槽位进 `unsupported_slots`（不是 422），锁定槽位进 `locked_skipped_slots`（`novel/names.py:1459-1467`）。
- **未锁定即重抽**：`source=manual` 的手选/手填名只要没锁也会被换掉（旧名留 supersede）；要保住某个名字先 `POST .../{slot}/lock`。锁定槽位的现名仍算「占位名」，其它槽位的新名不许撞它（409）。
- **确定性 seed**（`_reroll_seed`，`novel/names.py:1369-1383`）：`reroll|<job_id>|<slot>|<batch>|<naming_version>|<NAMES_STAGE_VERSION>`，其中 `batch` = **重抽时刻的 `job.names_version`**、`naming_version` = 当前词库版本、`NAMES_STAGE_VERSION="1"`（`novel/names.py:59`）；不含时间/随机数。预览与确认在同一 `names_version` 下派生同一组名字；确认成功后 `names_version+1`，下一次预览自然换一批。**预览→确认之间若版本被别的操作 bump（如 `select` 改名），确认结果可能与预览不同**——前端 W414 会对比并提示「确认结果与预览不一致」。
- **生效动作**（`novel/names.py:1613-1701`）：逐槽位 `write_entry(source="auto", locked=False, …)`（旧行 supersede 由 `write_entry` 自带）→ 有变化才 `names_version = base+1`、才清 `names_skipped` → 把该 job 下**旧名等于 `old_name`** 的 `NovelCharacter.name` 改成新名（`updated_characters[]` 含 `{id, name, slot}`）→ 同步 `payload["characters"][].name` → 追加 `payload["names_invalidations"]`（含 `source="reroll"`、`names_version`、受影响集、`updated_characters`、`at`，保留 `[-20:]`）→ 受影响章节/大纲或改过角色才置 `stale_after_rename=true`。**不自动替换已写正文**，`affected_*` 只是提示。
- **写入「全有或全无」**：所有槽位先算完 + 内存预检（变更之间重名、撞未重抽槽位现名、撞角色名）通过才写；冲突/异常回滚，一个槽位都不写。候选耗尽是按槽位粒度的非致命失败（`failed_slots`），其余槽位照常生效。
- **错误映射**：`NamingError(name_conflict)` 经 `_fail` → 409（`novel_names_routes.py:59-80`）；`NameAssetConflict` → 409 `NAME_ASSET_CONFLICT`；`NameSlotUnsupported` → 422（重抽当前不抛，`count>1` 走 `unsupported_slots`）。
- **测试**：`backend/tests/test_novel_names.py:848-1112` 共 7 个 `reroll` 用例（预览不写库、确认与预览同组、锁槽不动、清 `names_skipped`、全锁无操作、冲突不半写、同 seed 可复现）。

### 7.8 `unresolved_slots` / `unsupported_slots` 口径（W416，随 2026-12-21 凌晨批次部署上线）

`load_name_context`（`services/novel/names.py:523-601`）按槽位数与台账映射计算两个字段（`:578-581`）：

- `unsupported_slots` = 所有 `count>1` 的槽位（`[s["slot"] for s in slots if _slot_count(s) > 1]`，`:578-579`）；这类槽位一个 slot 只能维护 1 个名字，起名/选名/重抽/锁定都不支持（`_ensure_supported_slot` 抛 422 `UNSUPPORTED_SLOT_COUNT`，`:357-365`）。
- `unresolved_slots` = `count<=1` 且**没有当前名**（不在 `mapping`）的槽位（`:580-581`）。`count>1` 槽位即使没有名字也**不进** `unresolved_slots`。
- 两者**互斥**：同一槽位不会同时出现在两个数组里；任务只有 `count>1` 槽位时 `has_slots=true`、`unresolved_slots=[]`、`unsupported_slots=[...]`。
- `unresolved_slots` 自动跟随：`load_name_context` 写入 ctx（`:592-593`），`names_state` 直接回 `ctx["unresolved_slots"]` / `ctx.get("unsupported_slots")`（`:1070-1071`）；`POST .../names/skip` 取自 `state`（`novel_names_routes.py:269`）；小说 `gen_names` 的返回值与 `payload["names"]["unresolved_slots"]` 同样取 `ctx.get(...)`（`services/novel/orchestrator.py:419`、`:434`）。没有第二处计算点。
- **`slots[].missing` 未改**（`names_state` 中仍是 `"missing": not bool(current_name)`，`names.py:1019`）：`count>1` 且无名时 `missing=true` 仍成立。前端计数不要直接用 `missing`，用 `unresolved_slots` 或 `count_supported !== false` 过滤（§9 W417）。
- `names_skipped=true`：`load_name_context` 不建 `mapping`（`:560` 条件为 `not skipped`），因此 `unresolved_slots` 等于全部 `count<=1` 槽位（跳过时前端显示「已跳过」，不渲染未命名提示）；导出/上架闸门不看 `unresolved_slots`（仍扫 `{{...}}` 残留）。

---

## 8. 漫剧接入（W399 / W401）

### 8.1 `ensure_names` 位置与幂等

- `names` **不是**一个阶段：`season_text.PHASES` 仍是 `("outline","volume_outline","episode_outline","script","shots")`（`services/drama/season_text.py:46`），`pipeline.STAGES` 不含 names（`services/drama/pipeline.py:74`）；**游标/task/`content_version` 不动**。
- 入口调用（幂等、永不抛）：
  - 普通阶段：`pipeline.run_stage` 的 `outline` 分支开头 `await ensure_names_for_project(drama_id)`（`services/drama/pipeline.py:139-141`）；
  - 全季文本：`season_text._run_unit` 的 `outline` 单元开头（`season_text.py:566-570`）——**旧游标停在 outline 也照样补**。
  - 入口函数 `ensure_names_for_project`（`services/drama/names.py:956-972`），内部 try/except 记 warning 返回空 ctx。
- 规则：无 slots → 旧行为；`NAMING_ENABLED=false` → 不生成新名（已有台账仍可用于渲染/注入）；`names_skipped=true` → 不生成也不注入；台账已有活跃名或已锁定 → 不覆盖；缺失槽位用 `naming.generate` 生成 1 个并 `adopt_entry(..., source="auto", locked=False)`；seed 派生同 `owner_id=项目id|slot|batch=0|naming_version|stage_version="1"`；重复调用第二次 `generated=[]`、台账行数不变。
- 候选不足走与小说同样的 `full → relax_tone → relax_era → pool` 降级链（`drama/names.py:595-636` 附近 `_generate_with_fallback`）；仍不足 → 记 `failed_slots` 只 warning，**不阻塞 outline**；`degraded_slots` / `tier` / `dropped_filters` 记录。
- `count>1` 槽位：自动起名跳过并记 `unsupported_slots`；候选/选名/锁定 422 `UNSUPPORTED_SLOT_COUNT`。
- `outline.persist_outline` 按活跃台账匹配资产，写 `profile_json.name_slot = slot`（`outline.py` persist 部分）。

### 8.2 迁移

- `DramaProject` 新增 3 列：`name_slots_json TEXT NULL`、`names_version INTEGER DEFAULT 0`、`names_skipped BOOLEAN DEFAULT 0`（`models.py:1127-1131`）；`session.py:162-164` 的 `_DRAMA_PROJECT_NEW_COLUMNS` 幂等补列；无新表。
- 创建项目从灵感复制槽位快照（`services/drama/__init__.py:656-695`，旧灵感 NULL 保持 NULL）；`drama_public` 返回 `name_slots / names_version / names_skipped`（`:746-747`）。
- `name_ledger` 只写 `owner_type='drama'` 行；`drama_content_version` / `drama_content_invalidation` 复用既有表。

### 8.3 渲染（DB 保留模板，消费时渲染）

- 项目源字段（`title / logline / theme / hook / protagonist_json / script_source_text`）在进入 LLM 前渲染：大纲 `outline.build_outline_prompt`（`outline.py:48-81`）、卷纲/集纲 `volumes._outline_block`（`volumes.py:44-61`）、剧本 `script`（outline/context/assets/原著节选）、导演增强 prompt 清占位符（`shot_language.py`）。
- 未解析/非法 `{{...}}` 在 prompt 中一律清掉（`missing="empty"` + 去残留 `{{`），不把占位符交给 LLM；跳过后 `available_names_block` 返回空串，走旧行为。
- 可用名清单注入：`available_names_block`（`drama/names.py:795`）进 `OUTLINE_PROMPT / VOLUME_PROMPT / EPISODE_OUTLINE_PROMPT / SCRIPT_PROMPT` 的 `{available_names_block}`。
- **落库形态**：`drama_projects.title/logline/theme/hook/protagonist_json/script_source_text` 仍是 `{{P1}}` 模板（`drama_public` 返回原始模板字段）；导出文件名、prompt 用渲染后文本。前端用 `GET .../names` 的 `project_placeholders` / `slots[].label` 渲染展示。
- 项目源字段编辑校验（W410，已部署 `775fbf8`）：`PATCH /api/drama/projects/{id}` 在 `name_slots_json` 非 NULL 且请求改了文本字段（`title/logline/audience/genre_major/genre_minor/theme/hook/style`，`PROJECT_PATCH_TEXT_FIELDS`，`drama/names.py:74-78`）时，对「改动后的整体文本视图」（含 `protagonist_json`/`script_source_text`，`PROJECT_VALIDATION_FIELDS`，`:80-84`；JSON 字段先解析避免嵌套 `}}` 误报）跑占位符 L0 校验；不通过 → 422 `PLACEHOLDER_INVALID`（`detail.errors` 逐条含字段+占位符+修正建议，`drama_routes.py:445-463`）。**未引用槽位不裁剪**（项目槽位与台账绑定）；旧项目不校验；只改非文本字段（预算/集数等）不触发。

### 8.4 改名失效

`select_name`（`drama/names.py:1141` 起）：首次起名只写台账、不 bump、不失效；改名时：

1. `project.names_version += 1`；
2. 找绑定该槽位的资产（`profile_json.name_slot == slot` 或 `asset.name == old_name`），更新 `asset.name = new_name`（同 kind 重名 409 `NAME_ASSET_CONFLICT`），保留/补写 `profile_json.name_slot`；
3. 对被更新资产追加 `asset_profile` 内容版本并更新 `content_hash`，调 `content_invalidation.on_content_saved(...)` 产生 pending 失效（受影响集/镜来自 `compute_affected` 的 `asset_profile` 路径）；
4. 返回 `invalidations / affected_episode_ids / affected_shot_ids / required_confirm`；
5. **不改**分集剧本 `script_json/scenes_json`、`drama_shots` 文本/台词、资产 `desc_json` 或 `drama_asset_states` 文本；不调离线 `rename_names.py`。

- 前端确认同样是**提交后确认**：`POST select` 已改名并产生 pending 失效，弹窗「确认改名影响」让你三选一（keep_all / discard_all / discard_selected）逐条 `POST /api/drama/content-invalidations/{id}/resolve`；「稍后处理」只是不立即 resolve（`DramaNamesTab.tsx:49-112`）。
- 改名的失效范围只覆盖「已物化为资产」的槽位（如 `WORK/SKILL/ITEM` 没变成资产时只 bump `names_version`，不产生失效）。

### 8.5 残留占位符阻断

扫描实现 `scan_content_value`（`drama/names.py:1311`）/ `project_placeholder_residue`（`:1363`）/ `episode_placeholder_residue`（`:1398`）：识别合法 `{{KINDn}}`、非法 `{{...}}` 与残留 `{{`；不把 JSON 嵌套结尾的 `}}` 误判为占位符。`NAMING_ENABLED=false` 只关新生成，**残留扫描照常拦**；显式跳过起名时项目源字段清掉占位符按旧行为放行。

| 入口 | HTTP / code | 位置 |
|---|---|---|
| `PATCH /api/drama/projects/{id}` 改源字段（仅 `name_slots_json` 非 NULL） | 422 `PLACEHOLDER_INVALID`（`errors[]` 逐条） | `drama_routes.py:445-463`、`drama/names.py:353-460` |
| `PATCH /api/drama/content/episode_script/{ep}` 与回滚到带占位符旧版本 | 422 `PLACEHOLDER_RESIDUE` | `drama_content_routes.py:312`、`:402` |
| `PATCH /api/drama/episodes/{ep}/shots` | 422 `PLACEHOLDER_RESIDUE` | `drama_routes.py:1606-1622` |
| `POST /api/drama/projects/{id}/stage/{stage}` 且 `stage=compose` | 409 `PLACEHOLDER_RESIDUE` | `drama_routes.py:1406-1415` |
| `compose_storyboard_mp4` / `compose_video_mp4` 服务入口 | 抛 `PlaceholderResidue` | `compose.py:560-564`、`:1238-1242` |
| `POST /api/drama/episodes/{ep}/download-ticket` | 409 `PLACEHOLDER_RESIDUE`（先于 QA 闸门） | `drama_routes.py:2228`（调用 `:2243`）、helper `:2322-2332` |
| `GET /api/drama/episodes/{ep}/download`（ticket / Bearer 两条） | 409 `PLACEHOLDER_RESIDUE`（先于 QA） | `drama_routes.py:2390`（调用 `:2412`、`:2424`） |

错误 detail：`{"detail":"<中文>","code":"PLACEHOLDER_RESIDUE","placeholders":[{"path","token"}]}`（最多 20 条）；下载文件名使用渲染后的项目标题（`drama_routes.py:2416`、`:2428`）。

### 8.6 接口契约（`api/drama_names_routes.py`，prefix `/api/drama`，`:39`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/drama/projects/{drama_id}/names?candidates=3` | 槽位 + 当前名 + 候选（`candidates` 0..10，`candidates=0` 关候选）；无槽位项目 `has_slots=false`、`slots=[]` 不报错 |
| GET | `/api/drama/projects/{drama_id}/names/candidates?slot=&batch=0&count=5` | `slot` 必填、`batch` ≥0、`count` 1..20；同 batch 同参数确定性 |
| POST | `/api/drama/projects/{drama_id}/names/{slot}/select` | 体 `{name, locked?}`；写 `source="manual"`；首次起名不 bump，改名 bump + 失效 |
| POST | `/api/drama/projects/{drama_id}/names/{slot}/lock` | 体 `{locked:true}`；无台账记录 400 |
| POST | `/api/drama/projects/{drama_id}/names/skip` | 体 `{skipped:true}`；`false` 取消跳过并立即幂等 `ensure_names` |

`GET .../names` 顶层（`drama/names.py:1033` 起）：`drama_id / naming_enabled / has_slots / skipped / names_skipped / names_version / naming_version / slots[] / entries / unresolved_slots / unsupported_slots / available_names / project_placeholders`。`slots[]` 项：`slot / kind / kind_label / role / role_label / label / gender / era / tone / count / count_supported / name / current / locked / source / missing / candidates / next_batch`（`count_supported=false` 时带 `warning` 且候选为空）。

- `slot.label` 可直接作 chip 文案，如 `待命名·主角（女·古风）`（`placeholders.slot_label`，`:628-641`）。
- 错误码（`detail.code`）：409 `NO_NAME_SLOTS` / `slot_locked` / `name_conflict` / `NAME_ASSET_CONFLICT` / `insufficient_candidates`；404 `NAME_SLOT_NOT_FOUND`；422 `UNSUPPORTED_SLOT_COUNT`；400 `invalid_name` 等命名内核码；503 `naming_banks_unavailable`；`PLACEHOLDER_RESIDUE` 见 §8.5。
- **改名必须走 `POST select`**，不要用通用 `PUT /api/naming/ledger/drama/{id}`（不会 bump / 不产生失效）。
- `POST skip {skipped:true}` 后 `project_placeholder_residue == []`（导出闸门放行），台账保留不删。

---

## 9. 前端

| 位置 | 落地内容 |
|---|---|
| 灵感页标签（`InspirationPage.tsx:176-184`） | `library / demand-map / naming / sources / runs`，中间新增「起名」；`NamingTab.tsx` 调 `/api/naming/kinds` + `/api/naming/generate`，按 `length_range` 渲染字数输入（`naming.ts`），候选标签过滤内部命名空间 `era:/tone:/gender:/kind:/length:` 与 `polyphone`/`used_name_avoided` |
| 灵感详情（`InspirationDetailPage.tsx`） | `name_slots !== null` 时按槽位显示占位符 chip（`InspirationRichText.tsx`）：已解析=实名实底 chip，未解析=虚线 chip + 语义标签（`主角·女·古风`），tooltip 含槽位与要求；`name_warnings` 一行软提示；chip 点击开选名弹层（`NameSlotPopover.tsx`：portal 到 body、桌面锚定/窄屏底部抽屉、8 个候选、换一批、手填、锁定/解锁、错误可读）；台账 GET 失败显示可读错误 + 重试，全部按未命名 |
| 灵感详情操作 | 新增「复制为成稿」（已解析→实名，未解析→保留 `{{SLOT}}`；旁显示「还有 N 个未命名」+ toast）与「复制为占位符」两个按钮（桌面操作区 + 移动「⋯」菜单）；旧条目 `name_slots=null` 不渲染 chip、不读台账 |
| 创建弹窗预填 | `CreateNovelDialog`（补全后创建）的 `theme/notes` 走 `prefillSafeText`；`CreateDramaDialog`（灵感导入）的 `title/logline/theme/style` 走 `prefillSafeText`；未解析占位符替换为「待命名·主角（女·古风）」语义标签，**不留 `{{...}}`**；仅 `name_slots !== null` 才 GET 台账 |
| 小说（W408 已部署 `ae796d3`；W414 重抽交互随 2026-12-21 凌晨批次部署上线） | 工作台步骤条新增 `② 起名`（`NovelPage.tsx:272-279`）；`NovelNamesTab.tsx`：槽位/当前名/候选（换一批、手填、锁定/解锁）、跳过/取消跳过、「采用推荐名」（逐槽 `select` 首候选）、**改名两段式确认弹窗**（先预览受影响集，再 `confirm:true`）；任务标题/概念字段用 `NovelNameText` 渲染占位符 chip（已解析=实名；未解析/读取失败=占位标签；`names_skipped=true` 时一律只显示标签 `useLedgerNames=false`，`NovelPage.tsx:820-821`、`:1093-1103`）；`api.ts` 新增 `novelNames/novelNameCandidates/novelNameSelect/novelNameLock/novelNameSkip`（`:1132-1158`） |
| 小说重抽按钮（W414，随 2026-12-21 凌晨批次部署上线） | 主按钮按后端真实状态分流：无槽位/关闭→禁用；已跳过或全部可命名槽位已定名→reroll；未生成或仍有可命名缺名→fill（`novelNames.ts:241-273`、`NovelNamesTab.tsx:183-184`、`:408-419`）。点「重新起名」先 `api.novelNameReroll(jobId, false)` 预览（`api.ts:1160-1164`、`NovelPage.tsx:853-878`）；有 `changes` 才弹 `NovelRerollDialog`：逐槽「旧名 → 新名」、降级标记、受影响章/大纲、锁/count>1/失败槽位说明、已跳过会恢复提示（`NovelPage.tsx:150-234`）；点「确定重抽」才发 `{confirm:true}`（`NovelPage.tsx:881-914`），按返回刷新 names/台账/占位符；无变化/关闭给可读提示（`novelNames.ts:527-532`）；确认结果与预览不一致时提示「已按本次结果刷新」（`novelNames.ts:535-548`、`:585-594`） |
| 未命名 / `count>1` 计数（W417，随 2026-12-21 凌晨批次部署上线） | 面板摘要第一段「槽位 N」**仍含 `count>1` 槽位**；「已命名 / 未命名 / 采用推荐名」只算可命名槽位（`count_supported !== false`；W420 起摘要只保留一处「· 未命名 N」，重复的「还有 N 个未命名」chip 已删，见下行）；`count>1` 单列 warn 标签「不支持多名字槽位（count>1）：N 个，已跳过」（`NovelNamesTab.tsx:179-184`、`:471-477`），行内 `count_supported=false` 的禁用/说明保持。函数口径：`novelUnsupportedSlots` 以后端 `unsupported_slots` 为主、再合并 `slots[].count_supported===false` 去重（`novelNames.ts:98-111`）；`novelUnresolvedSlots` 以后端 `unresolved_slots` 为主但过滤 `count>1`，字段缺失或过滤后为空时回退推断（`:116-128`）；`novelNamedCount` 只算可命名槽位（`:130-132`）；`novelNamesDone` 把「仅 `count>1` 槽位」判为完成（`:134-141`）；动作/文案用 `novelNameableSlots` / `novelActionableUnresolved`（`:241-248`） |
| 时间线「② 起名」状态 / 摘要去重（W420，已部署 `cb243ec`） | 顶部步骤条「② 起名」由 `GET .../names` 真实状态驱动，不再前端猜测：`novelNamesStepView`（`novelNames.ts:163-182`）按 `has_slots=false` → `skipped`（旧任务灰色、title「旧任务未带槽位，跳过起名」）、`skipped`/`names_skipped` 或可命名槽位全部定名 → `done`、仍有可命名槽位未命名 → `active`、`GET names` 未返回 → `pending`（中性，不闪错）；`stepState`（`NovelPage.tsx:345-378`）对 `names` 优先用该视图，节点带 `data-flow-step`/`data-step-state`/`title`；`RunPanel`（`NovelPage.tsx:421-427`）进度把 `done/skipped` 记 1 个单元。**后端 `steps.names` 仍未返回**（`api/novel_routes.py:962-970` 只有 `concept/bible/characters/outline/freeze/writing/qa`）；未来若返回，`stepState` 优先用它（旧任务 `has_name_slots=false` 仍按跳过）。摘要删掉重复的「还有 N 个未命名」chip，只保留一处「槽位 N · 已命名 X · 未命名 Y」（`NovelNamesTab.tsx:450-454`） |
| 漫剧 | 全局工作区标签新增「起名」（`#/drama/:id/global/names`，`drama.ts:453-461`），`DramaNamesTab.tsx`：`has_slots=false` 文案、`names_skipped` 横幅 + 取消跳过、`naming_enabled=false` 禁用生成、`count_supported=false` 提示、「采用推荐名」只点击才写（逐槽 `select` 首候选）、换一批用 `next_batch`、手填、锁定/解锁、改名确认弹窗（`RenameConfirmDialog`） |
| 漫剧项目文本 | 项目源字段/列表标题/卖点/总纲默认按已选名渲染（`DramaNameText.tsx`、`DramaInlineContent.tsx`、`DramaPage.tsx`），未解析/读取失败回退占位标签，不留 `{{`；「编辑原文」才显示 `{{...}}` 模板（保存保留模板）；`names_skipped=true` 时 `useLedgerNames=false` 一律只显示占位标签（`DramaNameText.tsx:14-19`、`DramaInlineContent.tsx:67`） |
| 编辑弹窗的限制 | 灵感 `EditInspirationDialog` 仍按原始字符串回显占位符（未做编辑期保护）；服务端 PATCH 才会校验（§6.4） |

---

## 10. 状态机与生命周期

```mermaid
flowchart TB
  A[灵感 distill] -->|"{{P1}} + name_slots"| B[inspiration_items.name_slots_json]
  B --> C[灵感 detail：chip / 选名 / 手填]
  C -->|"PUT /api/naming/ledger/inspiration/{id}"| L[(name_ledger)]
  B -->|"一键创建复制"| D[CreationJob.name_slots_json]
  B -->|"一键创建复制"| E[DramaProject.name_slots_json]
  D --> F[names 阶段 ensure_names_for_job]
  E --> G[outline 入口 ensure_names_for_project]
  F -->|"input.source auto"| L
  G -->|"source auto, locked=false"| L
  L --> H[消费时渲染：小说 payload/prompt；漫剧项目字段/prompt]
  L --> I[改名 select：names_version+1]
  I --> J[小说：names_invalidations / stale_after_rename]
  I --> K[漫剧：asset_profile 新版本 + content_invalidation]
  H --> M{导出/合成前扫描 {{...}}?}
  M -->|有残留| N[409/422 PLACEHOLDER_RESIDUE]
  M -->|干净 / 已显式跳过| O[放行]
```

- 灵感侧：`name_slots_json` 三态——`null`（旧条，不显示不校验）/ `[]`（新条无具名实体）/ 数组（有槽位）。
- 小说 / 漫剧侧：`name_slots_json IS NULL` = 旧任务/旧项目（永远跳过，不追溯）；非空数组 = 按槽位起名；`names_skipped=true` = 显式跳过（旧行为，导出放行，台账保留）。
- 小说一键重抽（W413）：所有未锁定槽位（含 `source=manual`）按同一确定性 seed 重新推荐 → 旧名 supersede → 有变化才 `names_version+1`、清 `names_skipped` → 角色名/payload 同步、记 `names_invalidations`、标 stale；锁定 / `count>1` / 候选耗尽槽位原样保留（分别回 `locked_skipped_slots` / `unsupported_slots` / `failed_slots`）。
- `NAMING_ENABLED=false`：只关闭自动生成新名（候选/选名接口仍可用？——`generate` 与 `/api/naming/*` 不受开关影响；小说/漫剧 `ensure_names` 不生成），**残留占位符拦截照常生效**（`novel/names.py:18`、`drama/names.py:15`）。

---

## 11. 迁移与回滚、已知限制

### 11.1 迁移（全部幂等，无手工脚本）

| 表 | 变更 | 幂等补列/建索引位置 |
|---|---|---|
| `name_ledger` | 新表 19 列 + 5 索引（含 2 个部分唯一） | `create_all` + `session.py:310-321` 补两个部分唯一索引 |
| `inspiration_items` | `name_slots_json TEXT NULL` | `models.py:944`；`session.py:195-201` |
| `creation_jobs` | `name_slots_json TEXT NULL` / `names_version INTEGER DEFAULT 0` / `names_skipped BOOLEAN DEFAULT 0` | `models.py:549-553`；`session.py:135-137` |
| `drama_projects` | 同上 3 列 | `models.py:1127-1131`；`session.py:162-164` |

旧行取值：`NULL / 0 / 0`（W404/W407 部署副本验证两次 `init_db()` 幂等、表数不变、数据零改写）。
W413 重抽、W414 前端、W416/W417 口径对齐只复用既有列/接口，**无新列、无新表、无迁移**（`verify/novel-names/report.md` §8.4、§9；`verify/fe-reroll/report.md` §9）。

### 11.2 回滚

- 代码回滚：`git revert` 注意依赖顺序——`aac7619`（前端）、`6cab887`（起名全链路后端）、`4224832`（W405 小说 + 拼音）、`0e8a4a8`（W406 漫剧 UI）、`775fbf8`（W409/W410）、`ae796d3`（W408 小说 UI）、`b8effa6`（W411 文档）；回滚前端后要重新 `next build`。W413/W414/W416/W417 随 2026-12-21 凌晨批次上线；上线后要退回按对应提交 revert 并重建前端（后端改动只涉及只读口径与重抽接口，无 schema 迁移）。
- 迁移只加列/建表：回滚代码可保留列；要彻底回到迁移前用部署前备份（`/root/db-backup/app.db.<时间戳>.predeploy-<hash>`，停服务后替换并清 `-wal/-shm`）。
- 开关：`NAMING_ENABLED=false`（设置页「系统 → 设置 → AI漫剧」或 `.env`，`config.py:531`、`api/routes.py:2433`）可立即停自动生成；项目级 `names_skipped=true` 让单个项目走旧行为。

### 11.3 已知限制与未决

| 项 | 现状 |
|---|---|
| 人工抽检 | **core 6 类（P/SECT/ORG/PET/BEAST/PLACE）未完成人工抽检验收**；`audit-samples/` 只给了样本，不能写成「已验收」 |
| trial 4 类（SKILL/ITEM/TITLE/WORK） | 标注「试运行」；词库语义有生硬组合（如 ITEM `上枪`、TITLE `九真人`），同批去重只保证不重复 |
| 古风性别 | `Ancient_Names_Corpus` 无性别字段，按现代 1 字名性别频推断（`th=0.8`）；`李惠文/张锦棠/钟子思` 等标签可能偏，确定性无法修 |
| 拼音多音表 | 人工白名单：26 多音姓 + 4 复姓 + 27 词 + 3 名字位单字；新词漏登会退回默认读音；「墨行」`mò xíng`、朴姓 `piáo` 存疑未改 |
| 复姓白名单 | 30 个（`core.py:240-244`）；不在表里的复姓（羊舌/东郭）随机起不出，显式指定不受影响 |
| `count>1` 槽位 | 显式不支持（小说/漫剧均 422 `UNSUPPORTED_SLOT_COUNT` + 状态标记），因台账一槽一行 |
| 同批上限 / 降级 | 同批同姓/同名/同词根有硬上限；候选不足直接报错不静默少给；`ensure_names` 走降级链，候选接口仍严格 409 |
| `P` 可用数 | 组合空间上界封顶 20000，不是精确数量；`available_count` 是展示口径 |
| 古风/现代池裁剪 | 现代感弱的低频真实组合仍可能出（`蔡象/马述/孔冬`），要更强现代感需按年代/频次再调参（未做） |
| 台账 admin 读 | admin 通过归属校验但按自身 user id 过滤（§5.4） |
| 手填名拼音 | `LedgerWriteReq` 无 `pinyin` 字段，手填/选名后 `name_pinyin` 为 null |
| L2 启发式 | 常见姓 Top120 + 结构性后缀/引号抽取，漏报误报都可能；不宣称 100%，只告警不拦；title 硬校验不含姓氏启发式 |
| 旧数据 | 灵感 31 条、小说 6 条、漫剧 1 条均 `name_slots_json NULL`，不追溯不回填（W407 实测） |
| 改名确认不对称 | 小说为**两段式**（W409：不 confirm 不写库）；漫剧仍是**提交后确认**（`select` 立即生效并产生 pending 失效，弹窗只决定失效处理，`DramaNamesTab.tsx:49-112`）。两者前端流程不同，别按同一套写文档/用例 |
| 漫剧项目源字段编辑校验（W410） | 只校验占位符语法/未声明槽位/title 规则，不裁剪槽位、不做语义校验；旧项目（`name_slots_json IS NULL`）不校验 |
| 归一化去重 | 删除占位符后文本相同的短 logline/theme 仍可能按 0.65 相似度判重（未上调阈值） |
| 一键重抽（W413，随 2026-12-21 凌晨批次部署上线） | **未锁定即重抽**：`source=manual` 手选/手填名只要没锁也会被换（旧名留 supersede）；要保护先锁定。候选耗尽按槽位放行（`failed_slots`），其余槽位照常生效；重抽不校验新名与书名的语义匹配；预览→确认间若 `names_version` 被别的操作 bump，确认结果可能与预览不同 |
| 重抽前端（W414，随 2026-12-21 凌晨批次部署上线） | 尚无「手选名默认锁定」策略；无变化/全锁给提示不弹框；确认结果与预览不一致时以后端本次结果为准并提示 |
| `unresolved_slots` 口径（W416，随 2026-12-21 凌晨批次部署上线） | `count>1` 只进 `unsupported_slots`，不再算「未命名」；`slots[].missing` **未改**（`count>1` 无名仍 `true`），依赖 `missing` 计数的地方仍会把 `count>1` 当未命名；`names_skipped=true` 时 `unresolved_slots` 等于全部可命名槽位（跳过语义） |
| 前端计数与动作（W417，随 2026-12-21 凌晨批次部署上线） | 面板摘要「槽位 N」仍含 `count>1`（与「已命名+未命名」之差即不支持数）；纯 `count>1` 任务没有可命名槽位，主按钮 `none`（无提示文案）；行内 `count>1` 禁用/说明保持；「未命名/已命名/采用推荐名/完成判定」已按可命名槽位过滤 |

---

## 12. 验收命令

```bash
# 解释器与目录
PY=/root/.novel-tts/.venv/bin/python
REPO=/opt/audio-book/audio-book

# 1) 命名 + 占位符 + 小说/漫剧起名 相关后端测试（约 2–3 分钟；stub LLM，不触网）
cd "$REPO"
NOVEL_TTS_HOME=/tmp/naming-test-home \
  env -u ENV -u SEED_ADMIN_PASS -u SEED_ADMIN_USER $PY -m pytest -q \
  backend/tests/test_naming_core_w393.py \
  backend/tests/test_naming_ledger_w393.py \
  backend/tests/test_naming_api_w393.py \
  backend/tests/test_naming_quality_w397.py \
  backend/tests/test_naming_pinyin_w403.py \
  backend/tests/test_naming_pinyin_w405.py \
  backend/tests/test_inspiration_placeholders.py \
  backend/tests/test_novel_names.py \
  backend/tests/test_drama_w399_names.py

# 1b) 仅 W413 一键重抽用例（7 个，约 30s；stub naming，不触网）
cd "$REPO"
NOVEL_TTS_HOME=/tmp/naming-test-home \
  env -u ENV -u SEED_ADMIN_PASS -u SEED_ADMIN_USER $PY -m pytest -q \
  backend/tests/test_novel_names.py -k reroll

# 1c) 仅 W416 unresolved/count>1 口径用例（4 个，约 10s）
cd "$REPO"
NOVEL_TTS_HOME=/tmp/naming-test-home \
  env -u ENV -u SEED_ADMIN_PASS -u SEED_ADMIN_USER $PY -m pytest -q \
  backend/tests/test_novel_names.py -k "unresolved or count_gt_one"

# 2) 全量后端回归（生产 .env 是 ENV=prod，直接 source 会污染认证/设置相关用例）
cd "$REPO/backend"
NOVEL_TTS_HOME=/tmp/naming-test-home \
  env -u ENV -u DISABLE_AUTH -u SEED_ADMIN_PASS -u SEED_ADMIN_USER \
  $PY -m pytest -q

# 3) 前端静态检查 + 单测 + 构建
cd "$REPO/frontend"
node --test tests/*.test.mjs
npx tsc --noEmit
npm run build        # 改过前端必须重建 frontend/out（生产由 StaticFiles 挂载）

# 4) 只读核对：版本 / 类型表 / 可用数（不写库、不调 LLM）
cd "$REPO/backend"
$PY - <<'PY'
from app.services.naming import banks
from app.services.naming.core import kinds_info
print(banks.current_naming_version())
for k in kinds_info():
    print(k["kind"], k["quality_tier"], k["available_count"], k["length_range"])
PY

# 5) 只读样本（固定 seed，可复现；用于人工抽检，不代表质量结论）
cd "$REPO/backend"
$PY - <<'PY'
from app.services.naming import generate
for k in ("P", "SECT", "ORG", "PET", "BEAST", "PLACE"):
    r = generate(k, 50, seed=20261220)
    print(k, [c["name"] for c in r["candidates"]][:12])
PY

# 6) 线上只读 smoke（需登录 token；只调 GET 与 generate，不写台账）
# GET /api/naming/kinds
# POST /api/naming/generate {"kind":"P","count":5,"seed":"smoke"}
# GET /api/inspirations/{id}            # name_slots / name_warnings
# GET /api/drama/projects/{id}/names    # has_slots / slots / project_placeholders
# GET /api/novel/jobs/{id}/names        # has_slots / slots / job_placeholders
```

> 不要在生产上调用任何 `PUT/POST .../select|lock|skip|ledger` 做验证；台账写入是业务写操作。起名测试全部离线（stub LLM、确定性词库），不产生费用。

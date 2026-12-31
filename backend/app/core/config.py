from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

# ============================================================
# 敏感设置键（W147）：凭据只允许来自 .env / 环境变量
# ============================================================
#: 键名后缀（按大写匹配）。用「结尾」判断，避免把 NOVEL_CHAPTER_MAX_TOKENS
#: 这类以 _TOKENS 结尾的额度参数误判成凭据。
_SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "_KEY", "_TOKEN", "_SECRET", "_SECRET_KEY", "_ACCESS_KEY",
    "_PASSWORD", "_PASSWD", "_WEBHOOK", "_CREDENTIAL", "_CREDENTIALS",
)


def is_sensitive_setting_key(key: str | None) -> bool:
    """是否为敏感凭据键：命中即不得明文回显、不得写入 app_settings、不得覆盖 .env。

    规则（与安全审计一致，不引入加密方案，白名单/后缀物理排除）：
    - 显式名单：JWT_SECRET / SEED_ADMIN_PASS；
    - 键名含 `_SECRET`（S3_SECRET_KEY、XXX_SECRET_YYY…）；
    - 键名以 `_KEY` / `_TOKEN` / `_SECRET` / `_PASSWORD` / `_WEBHOOK` / `_CREDENTIAL(S)` 结尾
      （S3_ACCESS_KEY、LLM_API_KEY、TTS_API_KEY、DAILY_FEED_KEY、INSPIRATION_ALERT_WEBHOOK…）。
    """
    name = str(key or "").strip().upper()
    if not name:
        return False
    if name in ("JWT_SECRET", "SEED_ADMIN_PASS", "SEED_ADMIN_PASSWORD"):
        return True
    if "_SECRET" in name:
        return True
    return name.endswith(_SENSITIVE_KEY_SUFFIXES)


# ============================================================
# 默认厂商模板（前端新建厂商时可参考；settings.PROVIDERS_CONFIG 初值）
# ============================================================
DEFAULT_PROVIDERS_TEMPLATE: list[dict[str, Any]] = [
    {
        "id": "minimax",
        "label": "MiniMax",
        "enabled": True,
        "api_key": "",
        "base_url": "https://api.minimaxi.com/v1",
        "extra_headers": {},
        "models": [
            {"id": "MiniMax-M3", "label": "MiniMax-M3", "kind": "llm"},
            {"id": "speech-2.8-hd", "label": "MiniMax Speech 2.8 HD", "kind": "tts"},
            {"id": "speech-2.8-turbo", "label": "MiniMax Speech 2.8 Turbo", "kind": "tts"},
            {"id": "image-01", "label": "MiniMax Image 01", "kind": "image"},
            {"id": "image-01-live", "label": "MiniMax Image 01 Live", "kind": "image"},
        ],
    },
    {
        "id": "doubao",
        "label": "火山引擎豆包语音",
        "enabled": False,
        # ---- 鉴权凭据 ----
        # api_key     : 通用 AK
        # secret      : 通用 SK（与 api_key 配套）
        # app_id      : 纯数字 APP_ID（旧版控制台必填；新版用 X-Api-Key 模式可空）
        "api_key": "",
        "secret": "",
        "app_id": "",
        # ---- 端点（运行时仍可走 settings.* 兜底）----
        # base_url + tts_endpoint 拼出完整 tts URL
        "base_url": "https://openspeech.bytedance.com",
        "tts_endpoint": "/api/v1/tts",
        "tts_v3_endpoint": "/api/v3/tts/unidirectional",
        "extra_headers": {},
        "models": [
            {"id": "volcano_tts", "label": "豆包语音合成 2.0", "kind": "tts"},
            {"id": "Doubao-pro-32k", "label": "Doubao-pro-32k", "kind": "llm"},
        ],
    },
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.minimaxi.com/v1"
    LLM_MODEL_PRO: str = "MiniMax-M3"
    # fast 模型也用 M3：M2.x 的 thinking 无法关闭，会偶发陷入循环耗尽 token；
    # M3 可通过 thinking:{type:disabled} 真正关闭 thinking，反而更快更稳。
    LLM_MODEL_FAST: str = "MiniMax-M3"

    # ============ 多厂商 TTS 路由 ============
    # 全局默认 TTS 厂商；设置页激活项优先。
    TTS_PROVIDER: str = "doubao"

    # ============ 豆包语音全家桶 ============
    # 凭据：留空表示不启用豆包能力，系统降级仅用 MiniMax 且不报错。
    DOUBAO_AK: str = ""
    DOUBAO_SK: str = ""
    DOUBAO_APP_ID: str = ""

    # 服务端点（使用豆包直连域名时，可按需覆写）
    DOUBAO_TTS_BASE_URL: str = "https://openspeech.bytedance.com/api/v1/tts"

    # ===== P1-1: v3 单向流式 TTS =====
    # DOUBAO_TTS_USE_V3 = False 时 factory 路由到 v1 (DoubaoTTSProvider)；
    # = True 时路由到 v3 (DoubaoTTSProviderV3)。
    #
    # 默认 True（2026-09-18 改）：v1 端点发出去的请求体是坏的 —— `app.appid`
    # / `app.token` 恒为空串（见 tts.py `_build_payload`），只带一个
    # `Authorization: Bearer;<key>` 头，新版控制台的单一 API Key 按这个契约
    # 调 /api/v1/tts 必然被上游拒（表现为 HTTP 500 + logid）。
    # 实测：BV158_streaming（1.0 小模型音色，现已下线）在 v1 下稳定 500；同一套凭据走 v3
    # （X-Api-Key + X-Api-Resource-Id）才是新版控制台的正规用法。
    # v1 仅保留为显式兜底（手动改 False）。
    DOUBAO_TTS_USE_V3: bool = True
    # v3 端点覆写（生产/测试可指代理/沙箱）
    DOUBAO_TTS_V3_BASE_URL: str = ""

    # ===== v3 `req_params.model`：决定「语音指令 / 语音标签」是否生效 =====
    # ⚠️ 这是「逐段语音指令（context_texts）」能不能起作用的总闸门。
    # 官方《模型列表》写明：豆包语音合成大模型 2.0 有两个版本，能力不同：
    #   - seed-tts-2.0-standard（接口默认）：延时更优、表现稳定，
    #     **不支持语音指令 QA 和语音标签 CoT**；
    #   - seed-tts-2.0-expressive：表现力较强，**支持语音指令 QA 和语音标签 CoT**，
    #     但官方提示「生成效果稳定性存在波动，可能需多次尝试以获得理想结果」。
    # 本项目此前从不传 model → 一律落在 standard → 逐段指令发出去也被**静默忽略**
    # （2026-09-20 用户反馈「指令不生效」的根因）。故默认切 expressive。
    # 想回到更稳但无情绪控制的行为：设为 "seed-tts-2.0-standard"；
    # 设为空串 "" 则完全不下发该字段（等价于旧行为）。
    DOUBAO_TTS_MODEL: str = "seed-tts-2.0-expressive"

    # ===== 合成费用预估 =====
    # 豆包语音合成（字符版）按「文本字符数（含标点）」计费，官方价 0.0003 元/字。
    # 只用于 /estimate 的**预估展示**，不参与任何计费口径计算（真实用量由上游 sidecar
    # 的 usage.text_words 决定）。语音指令 context_texts 的文字官方明确**不计费**，
    # 因此预估基数只取实际下发给 TTS 的正文/对白/标题文本。
    # 价格调整时改这里即可（前端展示的单位价也走接口返回，不写死）。
    DOUBAO_TTS_PRICE_PER_CHAR: float = 0.0003

    # ===== P1-4: 合成期采样率/响度统一（所有段在合成时统一 sample_rate/loudness） =====
    # 默认 24000Hz 与豆包 v3 audio_params 默认值一致
    DOUBAO_AUDIO_SAMPLE_RATE: int = 24000
    # loudness_rate [-50, 100]，0=原响度；与 v3 audio_params.loudness_rate 字段对齐
    DOUBAO_AUDIO_LOUDNESS_RATE: int = 0

    # ===== 章节成品响度归一（M5）=====
    # 合成完一章后，用 ffmpeg loudnorm 统一响度到目标值（默认 -16 LUFS，峰值 -1.5 dBTP），
    # 避免整书偏轻（《元尊》实测约 -22.3 LUFS）。逐章同参数归一，章间响度一致。
    # 无 ffmpeg / 归一失败时自动回退原音频，绝不因此让构建失败。
    AUDIO_LOUDNESS_NORMALIZE_ENABLED: bool = True
    AUDIO_LOUDNESS_TARGET_LUFS: float = -16.0
    AUDIO_LOUDNESS_TRUE_PEAK: float = -1.5

    # RPM 限流（多厂商独立桶）
    DOUBAO_TTS_RPM_LIMIT: int = 60
    # 官方 T2A v2：免费账号 10 RPM、充值账号 20 RPM；默认按免费额度匀速发送。
    MINIMAX_TTS_RPM_LIMIT: int = 10
    # 短时 RPM 重试耗尽后，构建每隔多久探测一次额度；连续等待上限默认 6 小时。
    MINIMAX_TTS_QUOTA_RETRY_SECONDS: int = 300
    MINIMAX_TTS_QUOTA_WAIT_MAX_SECONDS: int = 21600

    # =====================================================================
    # 多厂商模型配置（PROVIDERS_CONFIG）
    # 顶层 JSON 持久化结构；前端设置页按此渲染"厂商卡片"。
    # schema:
    #   {
    #     "providers": [
    #       {"id": "doubao", "label": "火山引擎豆包语音", "enabled": true,
    #        "api_key": "...", "base_url": "https://openspeech.bytedance.com",
    #        "tts_endpoint": "/api/v1/tts",
    #        "extra_headers": {"X-Trace": "1"},
    #        "models": [
    #          {"id": "volcano_tts", "label": "豆包语音合成 2.0", "kind": "tts"},
    #          {"id": "Doubao-pro-32k", "label": "Doubao-pro-32k", "kind": "llm"},
    #        ]
    #       }, ...
    #     ],
    #     "active": {
    #       "tts": {"provider_id": "doubao", "model_id": "volcano_tts"},
    #       "llm": {"provider_id": "minimax", "model_id": "MiniMax-M3"},
    #     }
    #   }
    # 注：初值从 .env 的扁平 TTS_/LLM_ 字段一次性迁移；
    # 改 PROVIDERS_CONFIG 会原地覆盖（不重置）。
    # =====================================================================
    PROVIDERS_CONFIG: str = ""

    # 当前激活模型（指向 PROVIDERS_CONFIG 中的某个 provider.model）；
    # 用扁平字段便于 settings page 直接绑定与回填。
    ACTIVE_TTS_PROVIDER: str = "doubao"
    # 兼容旧安装的豆包默认模型；设置页可改为 MiniMax 语音模型。
    ACTIVE_TTS_MODEL: str = "volcano_tts"
    ACTIVE_LLM_PROVIDER: str = "minimax"
    ACTIVE_LLM_MODEL: str = "MiniMax-M3"
    # 视频模型（AI 漫剧）：默认无激活，用户配好厂商 key 后在设置页激活。
    ACTIVE_VIDEO_PROVIDER: str = ""
    ACTIVE_VIDEO_MODEL: str = ""

    # Server
    ENV: str = "dev"  # dev / test / prod / stage
    BIND_HOST: str = "127.0.0.1"
    PORT: int = 28000

    # Paths
    DATA_DIR: Path = Path("./data")
    AUDIO_DIR: Path = Path("./data/audio")
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/app.db"

    # Timeouts (sec)
    LLM_TIMEOUT: int = 600
    TTS_TIMEOUT: int = 600
    UVICORN_TIMEOUT: int = 600

    # LLM 限流：同时最多 N 个请求在飞（按量套餐 RPM 严格时建议 1=串行）
    # 业务层可能并发调用（如每章对白归属 asyncio.gather），这里在 provider 层强制串行
    LLM_MAX_CONCURRENCY: int = 1

    # LLM 配额/套餐级限流熔断时长（秒）：MiniMax Token Plan 等按周期计费套餐额度
    # 用完时（HTTP 402 或 2062 Token Plan 429），窗口内重试毫无意义只会刷日志。收到后该时长
    # 内的所有 LLM 调用**不发 HTTP、瞬间失败**（LLMQuotaExhaustedError）；
    # 到期后放一次真实调用探测——配额已重置则自动恢复，仍未重置则重新熔断。
    # 周期未知（Token Plan 约 5h/窗口），默认 300s 意味着窗口内最多 ~60 次
    # 探测调用，代价可忽略。改后立即生效，无需重启。
    LLM_QUOTA_RETRY_SECS: int = 300

    # prepare 看门狗自动恢复的最大次数（H-23 幽灵消耗防护）：prepare 中途崩溃/
    # 被杀（状态卡 preparing）时，看门狗（15s 轮询）和启动恢复会自动从
    # checkpoint 续跑。旧实现 restart_count 只增不查 → 进程反复死亡（OOM 等）
    # 时形成**无限恢复死循环**：每次恢复重跑未 checkpoint 的阶段，LLM 配额
    # 按 5h 滚动窗口释放多少吃多少——用户看到「任务已停止 token 还在烧」
    # （实测无任务时段 7M tokens/小时连续 4 小时）。达到本上限后不再自动
    # 恢复：置 failed + last_error 明确指引，由用户排查（内存/日志）后手动
    # 重新触发。改后立即生效，无需重启。
    PREPARE_RECOVERY_MAX_RESTARTS: int = 3

    # prepare 因 402 配额耗尽失败后的自动重试间隔（分钟，H-28）。
    # 背景（用户实测）：凌晨 3 点配额耗尽 → prepare 置 failed 后**无人拉起**，
    # 看门狗只扫 preparing——直到早上用户手动触发才续跑，整个配额窗口
    # （约 5 小时）白白浪费。与 H-23 崩溃恢复不同，402 重试**没有幽灵消耗**：
    # provider 熔断窗口（LLM_QUOTA_RETRY_SECS，默认同为 300s）内所有调用
    # 不发 HTTP 瞬间失败；到期后的重试恰好放一次真实探测——配额已重置则
    # 自动断点续跑至完成，仍未重置则重新 402 中止、再等下一轮。即每个
    # 间隔至多 1 次 402 探测调用（不消耗 token），可以放心常开。
    # 默认 5 分钟与 LLM_QUOTA_RETRY_SECS 对齐；设 0 或负数关闭自动重试
    # （恢复旧行为：等用户手动触发）。改后立即生效，无需重启。
    PREPARE_QUOTA_RETRY_MINUTES: float = 5

    # 角色识别切片大小（字符）：整本小说角色识别时，按该大小切块后
    # **全量**调用 LLM（不抽样、不截断），最后对所有切块结果做一次
    # 跨切块合并 + dedup。50k 是 MiniMax 角色识别 prompt 的比较稳妥上限，
    # 既保证上下文足够又不会因超长输出导致 JSON 解析失败。
    # 估算：3000 字/章 × 1000 章 = 300 万字 → 60 个切片
    LLM_CHAR_EXTRACT_SLICE_SIZE: int = 50_000

    # 角色识别切片并发度：同时在飞的切片 LLM 调用数（H-11，此前逐片串行是
    # prepare 阶段最大的串行热点——60 片 × 数十秒/片纯串行，调高
    # LLM_MAX_CONCURRENCY 也无法提速）。实际并发 = min(本值, LLM_MAX_CONCURRENCY)，
    # 全局 LLM sem 是安全阀：LLM_MAX_CONCURRENCY=1 时这里多高都会被串行。
    # 逐片 checkpoint 语义不变（断点续跑/失败补跑与串行版完全一致）。
    CHAR_EXTRACT_CONCURRENCY: int = 4

    # 注意：角色识别 **已移除"前 N 字抽样"策略**（LLM_CHAR_EXTRACT_LIMIT 已不再使用）。
    # 现在无论小说多长，都会按 SLICE_SIZE 全量切片跑完后合并去重；
    # 否则后半本书的新角色会被整本书漏掉，后续对白归属全部失败。

    # 对白归属批大小（章/批）：一次 LLM 请求同时处理 N 章的对白归属，
    # 能显著降低 HTTP 开销和 LLM 调度耗时。M2.7-highspeed 1M 上下文
    # 3000 字/章 × 14 章 ≈ 42k 字 + prompt ≈ 50k，远低于上限。
    DIALOGUE_BATCH_CHAPTERS: int = 14
    # 单次对白归属请求的正文字符上限；超长单章在 dialogue.py 内再分块。
    DIALOGUE_BATCH_MAX_CHARS: int = 12_000
    DIALOGUE_BATCH_TIMEOUT_SECONDS: int = 180

    # 对白归属批并发度：同时在飞的批数量。LLM_MAX_CONCURRENCY=1 时这里多高都
    # 会被 provider semaphore 串行，但大于 1 时可在多个"批"之间让 HTTP/响应解析
    # 和下一批的语义处理重叠，总体更快。
    DIALOGUE_BATCH_CONCURRENCY: int = 2
    # 对白归属单批 LLM 调用失败后的业务层重试次数（0=不重试，provider 层另有兜底 3 次）
    DIALOGUE_BATCH_RETRY_COUNT: int = 2

    # ===== 逐段语音指令（豆包 2.0 的 context_texts）=====
    # 用 LLM 为每一句对白生成「语音指令」（情绪/语气/节奏/音色质感的自然语言描述），
    # 参与逐段合成，让同一角色的不同情绪段落听感更贴合原文。
    # 成本含义：官方明确「该字段文字不参与计费」，但**生成指令的 LLM 调用会计费**——
    # 调用次数 ≈ ceil(有对白的章节数 / VOICE_INSTRUCTION_BATCH_CHAPTERS)，
    # 与对白归属同量级；关掉可退回「只用角色级 emotion/instruction」的旧行为。
    VOICE_INSTRUCTION_ENABLED: bool = True
    # 一次 LLM 调用最多处理几章（与 DIALOGUE_BATCH_CHAPTERS 同思路，按章切批）
    VOICE_INSTRUCTION_BATCH_CHAPTERS: int = 6
    # 批并发度：同时在飞的批数量（provider 层 LLM semaphore 会再行串行兜底）
    VOICE_INSTRUCTION_BATCH_CONCURRENCY: int = 2

    # ===== 逐段情绪标签（MiniMax 等按 emotion 参数合成的厂商）=====
    # 与豆包语音指令互补：MiniMax 只认 7 类 emotion 枚举，不认自然语言指令。
    # 开启后 prepare 会为每句对白用 LLM 判定情绪标签并落库，合成时逐段下发，
    # 解决「激活 MiniMax 时整本书都用 calm 平读」的质量问题。
    DIALOGUE_EMOTION_ENABLED: bool = True

    # ===== 元文本清洗（拉票 / 作者注释 / 本章完 / 广告预览页）=====
    # 切章后、落库前清洗每章正文：删除「求月票/求推荐票/本章完/PS/公众号」等
    # 非叙事行，并识别「新书预览/公告/广告」整章跳过（不朗读）。默认开启；
    # 清洗只作用于用于合成的正文副本，不修改用户上传的原文件。
    TEXT_CLEANUP_ENABLED: bool = True

    # TTS 并发限流（全局，段级）：同时最多 N 个 TTS synthesize 调用在飞。
    # 现在已经改成 **段级** semaphore（不是"每章并发"），默认 100 段并行是
    # 相对保守的值：短对白 1s/TTS，100 并发 ≈ 100 段/秒的吞吐。
    # 如果调用方遇到 TTS RPM 429，可下调到 50 / 20。
    TTS_MAX_CONCURRENCY: int = 200
    # TTS 段缓存：内存 LRU 上限（条）；超上限淘汰最旧。
    # 对象存储 + 本地清理模式最多保留 512 条内存段缓存，不再持久化到磁盘。
    TTS_SEGMENT_CACHE_MAX_ENTRIES: int = 20_000
    # TTS 段缓存磁盘过期天数（启动 GC 时 mtime 超过此天数字段被删）
    TTS_SEGMENT_CACHE_TTL_DAYS: int = 30
    # TTS 段缓存磁盘总大小上限（GB）；启动 GC 超上限时按 mtime 从旧到新删除
    TTS_SEGMENT_CACHE_MAX_SIZE_GB: int = 20

    # 单段最大字符数：超长旁白/对白段自动按句读边界切分。
    # 动机：无对白章节原本会生成一整段数千字的旁白请求，超出 TTS 厂商长文本
    # 上限即整章失败（1 秒静音占位）。切分后单段失败只影响一小段。
    TTS_MAX_SEGMENT_CHARS: int = 600

    # prepare 阶段接入 LLM 润色纠错（polish）：按章调用，修正错别字/同音字。
    # 默认关闭 —— 每章一次 LLM 调用，会显著增加 prepare 费用与时长；
    # 在 设置页「合成质量」中开启。
    POLISH_ENABLED: bool = False

    # 润色模式（H-18）：
    # - diff（默认）：LLM 只输出「锚点 → 替换」错字清单，本地应用。输出 token
    #   ≈ 整章重写的 1/10~1/30（383 章实测 4h11m → 分钟级），且不存在
    #   「誊写漂移」—— rewrite 模式下 LLM 抄写全文时顺手改写干净句子，触发
    #   is_reasonable/长度比校验拒收（实测 51/383 章被拒，~33min LLM 时间白烧）。
    # - rewrite：旧行为（整章重写 + is_reasonable 自评 + 长度比校验），diff
    #   出问题时的回退通道。
    POLISH_MODE: str = "diff"

    # 润色批并发度：同时在飞的章节 LLM 调用数（H-17，此前逐章串行是 prepare
    # 最大热点 —— 383 章实测 4h11m，占总时长 75%+）。实际并发仍受全局 LLM sem
    # 约束（min(两者) 生效）—— LLM_MAX_CONCURRENCY=1 时这里多高都会被串行。
    # 逐章 checkpoint 语义不变；H-18 起 checkpoint（sidecar）跨 prepare 成功
    # 保留且带章节指纹 —— 重跑只补录上次 rejected/failed 的章。
    POLISH_CONCURRENCY: int = 4

    # 整书 ZIP 分卷大小（章/卷）；0=单整包。大书（>3GB）建议 100，避免单包上传超时。
    ZIP_SHARD_CHAPTERS: int = 0

    # ============ 对象存储（腾讯云 COS，走 S3 兼容协议）============
    # 交付物（章节 MP3 / 每章 LRC / 整书 ZIP）归档到对象存储并直连下载。
    # local：默认，产物只落本地盘（行为与接入前完全一致，便于回滚）。
    STORAGE_BACKEND: str = "local"
    S3_ENDPOINT: str = ""          # 地域端点或含桶名的访问域名（会归一化）
    S3_REGION: str = ""            # 例：ap-guangzhou
    S3_BUCKET: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    S3_PREFIX: str = ""            # key 前缀（可为空）
    # 公开 CDN 下载域名；留空时使用 COS 私有桶签名链接。
    S3_PUBLIC_BASE_URL: str = ""
    S3_PATH_STYLE: bool = False
    # 归档成功后删除本地副本（决策 6）。关掉可保留本地双份以便回滚排查。
    STORAGE_CLEANUP_LOCAL: bool = True

    # ============ 公共书库（导入书目）============
    # 书库与交付物同桶，根前缀默认为 `library`；get-book 归档器负责写入。
    LIBRARY_PREFIX: str = "library"
    # `index.json` 本地缓存的存活时间（秒）。书库由归档任务批量更新，
    # 不需要实时刷新；过期后下一次请求会重新拉取。
    LIBRARY_INDEX_TTL_SECONDS: int = 1800

    # ============ DSH Agent 桥接（插件 → 后端）============
    # DSH 插件通过 /api/agent/* 调用后端；这些接口**不使用**用户 JWT，
    # 而是校验请求头 X-DSH-Token。
    #
    # 为什么单列一个 token：插件运行在本机、以"服务身份"调用，不应持有
    # 用户密码/长时 JWT；同时用户 JWT 会随浏览器登出失效，Agent 任务
    # 可能跨天跑。
    #
    # 安全边界：
    # - 留空 = 整个 /api/agent/* 拒服务（fail closed），不会默认放开；
    # - 只在 .env / systemd Environment 里配置，不进入 app_settings、
    #   不回显给前端（/api/settings 不暴露该字段）；
    # - 插件只拿到 token，拿不到 S3/LLM 密钥 —— 密钥永远只存在后端。
    DSH_SERVICE_TOKEN: str = ""
    # 单个创作任务的 LLM 成本上限（元）。上报的 agent_runs.cost_cny 累加超过
    # 该值后，任务状态置 blocked，插件侧应停止继续调用模型。
    # 仅作熔断阈值，不参与计费口径计算。
    AGENT_TASK_BUDGET_CNY: float = 2.0

    # ============ 科技前沿日报（每日播客流水线）============
    # 产物目录；留空 = DATA_DIR/daily（跟随运行时数据目录）。
    # 每期一个子目录：meta.json / script.md / shownotes.md / audio.mp3。
    DAILY_OUTPUT_DIR: Path | None = None
    # 节目信息（页面与 RSS 共用）
    DAILY_SHOW_TITLE: str = "科技前沿日报"
    DAILY_SHOW_DESCRIPTION: str = "每天 12 分钟，听懂科技前沿：AI、芯片、机器人、航天、生物科技。"
    DAILY_SHOW_AUTHOR: str = "小布"
    # 信源（JSON 数组：[{"name","url","enabled"}]）；留空用内置默认源
    DAILY_SOURCES_JSON: str = ""
    # 采集窗口（小时）与单期候选上限
    DAILY_WINDOW_HOURS: int = 26
    DAILY_MAX_ITEMS: int = 120
    # 目标时长（分钟）与脚本字数上限（12 分钟中文口播约 3000–3600 字）
    DAILY_TARGET_MINUTES: int = 12
    DAILY_MAX_SCRIPT_CHARS: int = 4800
    # 低于该字数视为没写够，自动让 LLM 扩写一次
    DAILY_SCRIPT_MIN_CHARS: int = 3400
    # TTS 音色；为空 → 取当前 TTS 厂商的第一个可用音色
    DAILY_TTS_VOICE_ID: str = ""
    # 单段 TTS 字符上限（越大越连贯、越少"拼接感"；MiniMax 单次上限 10000）
    DAILY_TTS_SEGMENT_CHARS: int = 240
    DAILY_TTS_CHUNK_CHARS: int = 500
    # 停顿时长（毫秒）：句间短停、段落间长停；合成后按标点/段落插入
    DAILY_TTS_SENTENCE_GAP_MS: int = 350
    DAILY_TTS_PARAGRAPH_GAP_MS: int = 900
    # 语速与情绪（MiniMax 支持 happy/sad/angry/fearful/disgusted/surprised/calm）
    DAILY_TTS_SPEED: float = 1.0
    DAILY_TTS_EMOTION: str = "calm"
    # 单次整期 TTS 尝试的超时：被有声书构建/限流拖住时，超时后进入额度等待再试
    DAILY_TTS_ATTEMPT_TIMEOUT_SECONDS: int = 420
    # 是否用 LLM 写口播稿；关闭后用离线模板（无 Key 环境也能出稿）
    DAILY_LLM_ENABLED: bool = True
    # RSS 对外地址；留空 = 按请求的 scheme://host 推导
    DAILY_PUBLIC_BASE_URL: str = ""
    # RSS 订阅密钥：播客客户端无法带 JWT，用 ?key= 鉴权；留空 = 不开放 feed
    DAILY_FEED_KEY: str = ""
    # 跨期去重窗口（天）：同一事件在多天内重复出现时，n 天内讲过的选题会被
    # 排除（URL 相同或标题相似度 ≥0.45），相似度 0.3–0.45 的降权。
    DAILY_DEDUPE_DAYS: int = 7
    # 生成成功即自动发布（无人工审核）；关闭则回到人工审核流程
    DAILY_AUTO_PUBLISH: bool = True
    # 失败/熔断告警 webhook（可选）：POST JSON，兼容企业微信/飞书/Slack 的 text 格式。
    # 留空 = 只写日志。定时任务无人值守时建议配置。
    DAILY_ALERT_WEBHOOK: str = ""


    # =====================================================================
    # AI 小说创作（novel）— P0
    # =====================================================================
    NOVEL_ENABLED: bool = True  # 功能开关（灰度/回滚；关闭时路由各端点返回 404、队列不启动）
    NOVEL_DEFAULT_ROLE_MODELS: str = ""  # JSON 字符串（P1 按角色路由用；P0 用当前激活模型）
    NOVEL_LLM_CONCURRENCY: int = 1  # P0 不生效（受全局 LLM_MAX_CONCURRENCY 约束）
    NOVEL_CONTEXT_TOKEN_BUDGET: int = 24000
    NOVEL_CHAPTER_WORDS: int = 2500
    NOVEL_MAX_CHAPTERS: int = 10000
    NOVEL_CHAPTER_MAX_TOKENS: int = 6000
    NOVEL_CHAPTER_META_MAX_TOKENS: int = 3000
    NOVEL_MAX_WORDS_PER_CHAPTER: int = 100000
    NOVEL_CHAPTER_SEGMENT_WORDS: int = 3500
    NOVEL_OUTLINE_CHUNK: int = 10
    NOVEL_MAX_REVISIONS: int = 3
    # 质检不通过后的自动重生成轮数；不要求人工复核
    NOVEL_QA_AUTO_RETRIES: int = 3
    NOVEL_QUALITY_THRESHOLD: float = 75.0
    NOVEL_AI_FLAVOR_THRESHOLD: float = 0.3
    NOVEL_SUMMARY_LAST_K: int = 8
    NOVEL_RAG_TOP_K: int = 6
    NOVEL_BUDGET_CNY_PER_BOOK: float = 50.0
    NOVEL_JOB_MAX_HOURS: int = 24
    NOVEL_LLM_TIMEOUT: int = 600
    NOVEL_VOLUME_RULES_JSON: str = '{"lt100":0,"100_999":50,"gte1000":100}'
    NOVEL_AUTO_APPROVE_STAGES: str = ""  # 逗号分隔的阶段名（批量自动过闸门）
    NOVEL_RETENTION_DAYS: int = 30
    NOVEL_TASK_TIMEOUT_SECONDS: int = 86400
    # 小说队列并发：不同书可并行，同一本书内部仍串行（受全局 LLM_MAX_CONCURRENCY 约束）
    NOVEL_QUEUE_CONCURRENCY: int = 3
    # 大纲质量未达标时自动重试次数（不要求人工补大纲）
    NOVEL_OUTLINE_AUTO_RETRIES: int = 5
    # 模型单价（元/千 token）JSON：{"model": {"in":0.001,"out":0.002}}；空=不折算成本
    NOVEL_MODEL_PRICES: str = '{"default": {"in": 0.002, "out": 0.006}}'


    # =====================================================================
    # 「灵感」功能（inspiration）—— 每日选题情报，见 docs/inspiration-ps.md §5.7
    # =====================================================================
    INSPIRATION_ENABLED: bool = True  # 总开关；关闭后不自动运行，手动也禁用
    # W250 原创闸门总开关（默认开；关掉后 create_project 不做原创拦截，仅测试/应急用）
    ORIGINALITY_GATE_ENABLED: bool = True
    # W295 机器判 passed 是否必须人工确认一次才能建项目（默认开）。
    # 依据 W292 回放：机器分不清「照搬到同名书」与「查到自己已发布作品」，passed 不能独立放行。
    # 关闭后退回「机器 passed 可直接建项目」的旧口径（仅应急/回退用）。
    ORIGINALITY_CONFIRM_MACHINE_PASSED: bool = True
    # W283 生成后自动原创检查（默认开）：每日生成 finalize 后后台逐条检查新条目，
    # 结论直接写 originality_status；关闭则退回「建项目时才查」。受上面的总闸约束。
    INSPIRATION_AUTO_ORIGINALITY_CHECK: bool = True
    INSPIRATION_DAILY_TIME: str = "05:00"  # 每日运行时间 HH:MM（非法回退 05:00 并告警）
    INSPIRATION_TIMEZONE: str = "Asia/Shanghai"  # 调度时区（非法回退 Asia/Shanghai 并告警）
    INSPIRATION_ITEMS_PER_RUN: int = 3  # 每次生成条数（同轮每题材/每引擎最多 1 条）
    # W441：落库前的母题语义闸门（一次轻量判定，fast 档）。关掉后只剩确定性指纹。
    INSPIRATION_MOTIF_LLM_GATE: bool = True
    # W452：质量审校（首审→最多重写 1 次→复审，见 services/inspiration/quality.py）。
    # 关掉后退回纯确定性校验；QA 跳过不算失败（不影响熔断）。
    INSPIRATION_QA_ENABLED: bool = True
    # 质量审校用的模型（空 = 沿用 INSPIRATION_LLM_MODEL；再空 = 当前激活模型）
    INSPIRATION_QA_MODEL: str = ""
    INSPIRATION_TARGET_SIGNALS: int = 60  # 单轮目标信号数；单源配额 = ceil(目标/启用源数)
    INSPIRATION_DEDUPE_DAYS: int = 30  # 主题去重窗口（天）
    INSPIRATION_SIGNAL_WINDOW_HOURS: int = 72  # 信号时间窗口（小时）
    INSPIRATION_MAX_SIGNALS: int = 200  # 单次最多处理信号数
    INSPIRATION_FETCH_TIMEOUT_SECONDS: int = 20  # 单来源抓取超时（秒；html/rss 用）
    # api（magpie web_search）单独的抓取超时：实测 46–53s，20s 必 ReadTimeout，
    # 而 html/rss 榜单来源通常几秒内返回，两者不该共用一个超时。
    INSPIRATION_API_FETCH_TIMEOUT_SECONDS: int = 120
    # W382：本地 SearXNG 检索（默认通道），替代 magpie `/responses` 的 web_search 工具。
    # 单查询实测 0.7–1.1s，15s 已是很宽的余量；失败按 SourceFetchError.kind 分类。
    SEARXNG_BASE_URL: str = "http://127.0.0.1:8080"
    SEARXNG_TIMEOUT_SECONDS: int = 15
    SEARXNG_LANGUAGE: str = "zh-CN"
    # W423：检索结果垃圾域名黑名单（逗号/空白分隔，非空则**替换**代码内默认名单；
    # `none` 关闭拉黑）。默认名单见 services/inspiration/searxng.py
    # `DEFAULT_BLOCKED_DOMAINS`，取证过程见 verify/w423/report.md。
    SEARXNG_BLOCKED_DOMAINS: str = ""
    # 搜索通道回滚开关（只走 .env / 环境变量，不进设置页）：
    # `searxng`（默认）| `magpie`（旧路，仅排障时显式指定）。
    INSPIRATION_SEARCH_PROVIDER: str = "searxng"
    INSPIRATION_LLM_MODEL: str = ""  # 空 = 使用当前激活 LLM
    # 搜索查询词列表（JSON 数组字符串）；api 来源复用激活 LLM（magpie）的 web_search
    INSPIRATION_SEARCH_QUERIES_JSON: str = _json.dumps(
        [
            "漫剧 爆款 题材 2026",
            "短剧 分账 热门 题材",
            "网文 新书榜 上升 题材",
            "有声书 畅销榜 题材",
            "小说 改编 漫剧 趋势",
        ],
        ensure_ascii=False,
    )
    INSPIRATION_CIRCUIT_FAILURES: int = 2  # 连续失败熔断阈值
    INSPIRATION_ALERT_WEBHOOK: str = ""  # 告警 webhook，空则用 DAILY_ALERT_WEBHOOK
    INSPIRATION_RETENTION_DAYS: int = 90  # 运行记录保留天数


    # =====================================================================
    # AI 漫剧（drama）—— 见 docs/ai-manga-ps.md §5.5
    # =====================================================================
    DRAMA_ENABLED: bool = True  # 总开关（关闭后生成类接口 404、队列不启动）
    # W399：起名阶段开关。false = 只关闭「自动生成推荐名」，不关闭残留占位符拦截。
    NAMING_ENABLED: bool = True
    DRAMA_QUEUE_CONCURRENCY: int = 1  # 漫剧车道并发（同一项目内串行）
    DRAMA_SHOT_SECONDS: int = 5  # 默认单镜时长（秒），用于推导镜数
    DRAMA_SHOT_MODE: str = "scene"  # 分镜粒度：scene=一场一镜（默认）/ shot=逐镜（旧行为）
    # W229 场景数据闸门（付费出图前）：off=不判 / warn=判并记录 / block=L0 阻断。
    # 灰度默认 off；打开由项目负责人另行报批，不要在这里改默认值。
    DRAMA_SCENE_GATE_MODE: str = "off"
    # W375 专名查重闸门（出图前，付费前）：off=不跑 / warn=跑并记录不拦 / block=命中即拦。
    # 默认 block：出图前拦住与已存在作品撞名的专名（本地查重 warning；检索查重 blocked/unknown 拦截）。
    DRAMA_PROPER_GATE_MODE: str = "block"
    DRAMA_SCENE_MAX_SECONDS: int = 30  # scene 模式单段视频时长上限（秒），超出按该上限均分
    # W317 文武三轨影子档（record_only）：只分类 + 只记版本，不改镜数/时长/提示词。
    # 唯一轨相关设置项；轨参数只在 backend/app/resources/track_profiles.json。默认关。
    DRAMA_TRACK_SHADOW_ENABLED: bool = False
    DRAMA_MAX_SHOTS_PER_EPISODE: int = 24  # 单集镜数硬上限
    DRAMA_MAX_EPISODES: int = 1000  # 单项目集数上限（千集规模）
    DRAMA_VOLUME_SIZE: int = 20  # 每卷集数（卷容量，生成/分页按此分卷）
    # 滚动预生成开关：默认关，避免越过「前 3 集试跑审核」闸门自动烧额度；
    # 关闭时只记日志，手动提交 volumes/episode_outline 始终可用。
    DRAMA_AUTO_PREFETCH: bool = False
    # 镜头语言（W86）：整集一次导演增强，失败自动降级。
    # W377：默认走项目自己的 LLM（纯文本，与剧本同模型，按 CNY 记账）；
    # 显式设 DRAMA_SHOT_LANGUAGE_PROVIDER=libtv 才走 LibTV GVLM/CVLM（积分）。
    DRAMA_SHOT_LANGUAGE_ENABLED: bool = True
    DRAMA_SHOT_LANGUAGE_PROVIDER: str = "llm"
    DRAMA_SHOT_LANGUAGE_MODEL: str = "GVLM 3.1"
    DRAMA_SHOT_LANGUAGE_REPAIR_MODEL: str = "CVLM 5.5"
    DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS: int = 180
    DRAMA_IMAGE_CONCURRENCY: int = 2  # 分镜图 / 资产图生成并发
    DRAMA_IMAGE_TIMEOUT_SECONDS: int = 240  # 单图生成超时（与封面一致）
    DRAMA_VIDEO_TIMEOUT_SECONDS: int = 4500  # 单镜视频轮询超时（75 分钟，覆盖 LibTV 长任务）
    # 视频模型 id（经 magpie /v1/videos 通道）；空 = 未配置，video 阶段返回 409
    DRAMA_VIDEO_MODEL: str = "opendesign/doubao-seedance-2-5-flash-261115"
    DRAMA_VIDEO_POLL_INTERVAL_SEC: int = 10  # 首轮轮询间隔（指数退避，封顶 30 秒）
    DRAMA_VIDEO_RESOLUTION: str = "720p"  # 输出分辨率（模型不支持时回退该模型默认值）
    DRAMA_VIDEO_CONCURRENCY: int = 3  # 单集视频并发镜数（1–5，越界夹取）
    # 完整版成片音轨策略：video_only=仅视频原音（默认，视频自带对白）；
    # mix=视频环境声0.2+TTS对白1.0；tts_only=丢弃视频音轨只留 TTS。
    DRAMA_COMPOSE_AUDIO_MODE: str = "video_only"
    # TTS 阶段开关：默认关（成片直接用视频自带对白），关闭时 tts 阶段只标 skipped 不合成。
    # 显式打开后仍按旧逻辑逐镜配音；已生成过 TTS 的旧集不受影响。
    DRAMA_TTS_ENABLED: bool = False
    # 台词覆盖闸门（W97）：每镜出片后离线 ASR 转写视频对白，按拼音覆盖率比对剧本；
    # 不达标重生成 1 次，仍不达标标 dialogue_failed 并拒绝合成。
    DRAMA_DIALOGUE_VERIFY_ENABLED: bool = True
    DRAMA_ASR_MODEL_DIR: str = "/root/asr-models"  # faster-whisper small 模型目录（仓库外）
    DRAMA_DIALOGUE_MIN_COVERAGE: float = 0.7  # 单句拼音覆盖率下限（低于即判不达标）
    # 两档护栏（W110）：< 该值才算「确实没说」→ 重生成；该值到 MIN_COVERAGE 之间只标
    # dialogue_warn（大概率 ASR 异读/叙事包装句），不花钱重拍，照常进 compose。
    DRAMA_DIALOGUE_REGEN_COVERAGE: float = 0.45
    # 字幕烧录（W98）：合成后把 ASS 字幕烧进画面（Noto Sans CJK SC + 黑描边 + 底居中）；
    # 关闭时行为与旧版一致（只写旁挂 .srt）。
    DRAMA_BURN_SUBTITLES: bool = True
    # 字幕排版（W102 短剧行业标准）：默认按画幅自动——竖屏 54px/距底 140px/每行 13 字，
    # 横屏 42px/距底 85px；填 >0 则强制覆盖。
    DRAMA_SUB_FONT_SIZE: int = 0
    DRAMA_SUB_MARGIN_V: int = 0
    DRAMA_SUB_MAX_CHARS: int = 0
    # 成片体检（W106）：合成完成后做结构确定性检查（流/时长/黑帧/音频/字幕带/转码），
    # 结果写旁挂 .check.json 并随成片归档。默认「纯报告」——只写 episode.error 不拦。
    DRAMA_POSTCHECK_ENABLED: bool = True
    DRAMA_POSTCHECK_BLOCK: bool = False
    # 结构重复风险（W107）：只出指标与告警，不阻断；分位数对比项目内已通过质检的集
    DRAMA_RISK_WARN: bool = True

    # 漫剧图片/视频走哪个 provider：magpie（HTTP，默认）或 libtv（本地 CLI 画布，支持参考图）
    DRAMA_IMAGE_PROVIDER: str = "magpie"
    DRAMA_VIDEO_PROVIDER: str = "magpie"
    LIBTV_CLI_PATH: str = "/root/.libtv/libtv"
    # 文本阶段 LLM 的单次 max_tokens 上限（W188）：magpie group/book → 千帆
    # deepseek-v4.1-flash 会先产长思考，8000 会让大纲/剧本被截断（finish_reason=length）。
    # 32768 ≈ 实测需要（5–6k）的 4–6 倍余量；升档逻辑见 services/drama/llm_budget.py。
    DRAMA_LLM_MAX_TOKENS: int = 32768
    LIBTV_IMAGE_MODEL: str = "General Image 3"   # 必须是 CLI 的 modelName 显示名
    LIBTV_VIDEO_MODEL: str = "HappyWan"
    LIBTV_IMAGE_QUALITY: str = "1K"        # 开发调试期最低画质（省钱）
    LIBTV_VIDEO_RESOLUTION: str = "480P"   # 开发调试期最低分辨率（省钱）
    LIBTV_IMAGE_TIMEOUT_SECONDS: int = 300
    LIBTV_VIDEO_TIMEOUT_SECONDS: int = 4200  # 单个视频 70 分钟上限
    LIBTV_TTS_TIMEOUT_SECONDS: int = 600    # 单句 Seed Audio 合成超时（秒）
    # W150：LibTV 积分→人民币汇率（元/积分）。0 = 未知（默认）。
    # 未知时 LibTV 生成仍写 credits，但 cost_cny=0 且 cny_unknown=1，不作"免费"处理。
    LIBTV_CREDIT_CNY: float = 0.0
    # 画幅不单独配置：网关不接受 ratio（带即 400），由首帧图比例决定
    DRAMA_BUDGET_CNY_PER_PROJECT: float = 8.0  # 单项目成本熔断阈值（元）
    # W150：项目积分预算上限（LibTV 用）。0 = 未启用（默认，兼容旧行为）。
    # 启用后按 drama_usage.credits 累计判定；汇率未知时它才是唯一有效的保护线。
    DRAMA_BUDGET_CREDITS_PER_PROJECT: float = 0.0
    # W172：图片积分单价缺失时的应急估算（仅单张可用，且写审计）。
    # 0 = 未配置（默认）：LibTV 单张出图会 fail-closed 拒绝，直到补价格表或开这个覆盖。
    DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL: float = 0.0
    # 为什么用这个估算值（写进 cost_audit.jsonl；为空会记 "(未填写原因)"）
    DRAMA_IMAGE_CREDITS_OVERRIDE_REASON: str = ""
    # W213：确定性图像质检（W195/W211 评测后只接 IQ1/IQ5 阻断，其余只 warn）。
    # 关闭时全部 skipped，不计任何重试次数。
    DRAMA_IMAGE_QA_ENABLED: bool = True
    # 单镜自动质量重试上限（多人同框用 MULTI）；只统计 quality_rejected 引起的重试。
    DRAMA_IMAGE_QA_MAX_RETRIES_PER_SHOT: int = 3
    DRAMA_IMAGE_QA_MAX_RETRIES_PER_SHOT_MULTI: int = 4
    # 每集自动质量重试总数上限（所有镜累计；人工重跑不计）。
    DRAMA_IMAGE_QA_MAX_RETRIES_PER_EPISODE: int = 12
    # 连续上游失败止损（W213 本轮未接自动重试，仅保留配置位，见交付报告）。
    DRAMA_IMAGE_QA_MAX_UPSTREAM_FAILURES: int = 3
    # 单价表（元 / 千token、元 / 张、元 / 千字、元 / 秒；LibTV 另有积分表）
    # 图片 / 视频支持按模型覆盖：*_by_model 里按 model id 精确匹配，未命中回退全局值。
    # W150：`opendesign/magi-2` 的 0 元/秒是 7 天畅用期，已于 2026-12-14 07:18 到期，
    # 因此不再保留 0 元条目（切回该模型会回退全局 1.3 元/秒，偏保守、会提前触发预算）。
    DRAMA_MODEL_PRICES: str = _json.dumps({
        "llm_per_1k_tokens_in": 0.004,
        "llm_per_1k_tokens_out": 0.012,
        "image_per_call": 0.57,
        "image_per_call_by_model": {
            "opendesign/nano-banana-2": 0.57,
        },
        "tts_per_1k_chars": 2.0,
        "video_per_sec": 1.3,
        "video_per_sec_by_model": {
            "opendesign/doubao-seedance-2-5-flash-261115": 1.3,
            "opendesign/wan-2.7": 0.72,
        },
        # LibTV 走站内积分，按「积分/秒」计价（key 带分辨率；CNY 表不适用）
        "video_credits_per_sec_by_model": {
            # W148 口径 480P HappyWan≈7.2 积分/秒；估算值，校准后改设置页即可
            "libtv:HappyWan@480P": 7.2,
        },
        # LibTV 图片积分单价暂未测得：留空 = credits 记 NULL + warning，绝不写 0
        "image_credits_per_call_by_model": {},
    }, ensure_ascii=False)
    DRAMA_LLM_TIMEOUT: int = 300  # 单次剧本 / 设定 LLM 调用超时
    DRAMA_PROMPT_VERSION: str = "v1"  # Prompt 版本号（写入账本）
    DRAMA_TASK_TIMEOUT_HOURS: int = 6  # 单阶段任务超时（孤儿判定）
    # W174：全季文本编排（season_text）的 LLM token 预算（0=不限）。
    # token 按 drama_usage.chars 的保守近似统计；到点暂停任务（blocked），
    # 调大后 resume 同一单元继续（contracts.md §1.4）。
    DRAMA_SEASON_TEXT_TOKEN_BUDGET: int = 0


    # Build running 超时（小时）：如果 start_build 命中的 running build
    # started_at 距离现在超过该值，认为是被 kill 的孤儿，直接改 status 回 queued
    # 并起新 worker。避免"重启后端后 Build 永远合成中"。
    BUILD_RUNNING_TIMEOUT_HOURS: int = 6

    # B-4：Build queued 超时（分钟）。若进程在「提交 Build(queued) 之后、
    # 注册 worker 之前」被杀，该 build 会永远停在 queued：内存锁里没有它的
    # worker，DB 活跃检查又只对 running 做超时兜底 → 之后每次 start_build 都
    # 返回它，项目永久无法合成。这里基于 created_at 做兜底。
    BUILD_QUEUED_TIMEOUT_MINUTES: int = 30

    # Auth (JWT)
    JWT_SECRET: str = "change-me-in-production-please-use-a-long-random-string"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXP_DAYS: int = 7
    SEED_ADMIN_USER: str = "admin"
    SEED_ADMIN_PASS: str = "admin"
    # 测试/本地调试用：DISABLE_AUTH=1 时所有 /api/* 不校验 token
    DISABLE_AUTH: bool = False
    # ENV=prod 时必须把默认 admin/admin 改掉；如果仍使用默认密码，则
    # - 登录成功 must_change_password 强制 true
    # - 或者（严格模式）直接拒绝登录
    STRICT_PROD_SECURITY: bool = False

    # =====================================================================
    # 日志：默认同时输出到 stdout 和文件（按天滚动 + gzip 压缩 + 按天清理）
    # - LOG_FILE 为相对路径时，相对进程工作目录（即 start.sh 的 PROJ_DIR）
    # - 置空字符串 → 不落盘，只走 stdout
    # - LOG_LEVEL 支持 DEBUG / INFO / WARNING / ERROR
    #   （INFO=阶段级摘要；DEBUG 才有逐次 LLM 调用明细 —— 大书 prepare 期间
    #    逐调用日志数千行，正是 app.log 刷屏的主因，默认必须安静）
    # - 滚动：每天 0 点（首个写入触发）→ app.log.YYYY-MM-DD.gz
    # - 清理：归档保留最近 LOG_RETENTION_DAYS 天（启动时 + 每次滚动时清理；
    #   文件名日期解析，解析失败回退 mtime。修改后无需重启即生效）
    # =====================================================================
    LOG_FILE: str = "./data/logs/app.log"
    LOG_LEVEL: str = "INFO"
    LOG_RETENTION_DAYS: int = 14

    # =====================================================================
    # 章节切分（正则驱动，完全不调 LLM）
    # =====================================================================

    # 章节标题正则列表：按顺序逐条匹配，每条均以 re.MULTILINE 编译。
    # 命中后整行作为章节标题（原文不改动）；不同模式命中同一位置会自动去重。
    # 可在 .env 中用 JSON 数组覆盖；也可直接在下方 DEFAULT 值里加自定义规则。
    # 提示：行首请用 ^[ \t]* 匹配前导空格/制表，避免正文内同名短语误命中。
    CHAPTER_SPLIT_PATTERNS: list[str] = [
        # 中文常见：第X章 / 第X回 / 第X节 / 第X卷 / 第X篇 / 第X部
        # X 支持汉字数字（一二三四五十百千万〇）、阿拉伯数字
        # 卷/篇/部级（H-20）：纯卷行在全书存在章级标题时不作为章节（分组头）；
        # 『第一卷 笼中雀 第一章 惊蛰』合体行按章处理，标题归一为『第一章 惊蛰』
        r"^[ \t\u3000]*(?:正文[ \t\u3000]+)?第[ \t]*([零〇一二三四五六七八九十百千两0-9]+)[ \t]*(章|回|节|卷|篇|部|集)[ \t]*[:：、\.]*[ \t]*([^\n]*)$",
        # 网文下载本常见的「第一集 XXX 第一章 YYY」「正文 第一章 YYY」。
        r"^[ \t\u3000]*(?:正文[ \t\u3000]+)?第[零〇一二三四五六七八九十百千两0-9]+[ \t]*(?:卷|篇|部|集)[^\n]{0,40}?[ \t\u3000]+第[零〇一二三四五六七八九十百千两0-9]+[ \t]*(?:章|回|节)[^\n]{0,90}$",
        # 半角变体：Ep.X / Vol.X / Ch.X
        r"^[ \t]*(Ep|Episode|Vol|Volume|Ch|Chapter)[ \t]*[\.\-:：]?[ \t]*([0-9IVXLCDM]+)[\.\t \-:：]*([^\n]*)$",
        # 英文小说通用：Chapter X Title / CHAPTER I. Title
        r"^[ \t]*Chapter[ \t]+([0-9IVXLCDM]+)[\.\t \-:：]*([^\n]*)$",
        # 关键词标题：序章 / 楔子 / 引子 / 前言 / 序言 / 尾声 / 终章 / 后记 / 番外篇? / 番外 / 缘起 / 题辞 / 自叙
        # H-21 防正文误命中（实测『    序章正文。』『前言不搭后语』整行被当成标题
        # → 正文被切成幽灵章、章节错位）：
        # - 关键词后可带编号串（番外一 / 附录3），编号后再不允许直接跟汉字或
        #   顿号/逗号/叹号等流式标点 →『番外一：东京』是标题、『番外一提』
        #   『写在最后，感谢…』是正文
        # - 余文限 40 字：关键词标题行不会太长，拦掉以『写在最后：』开头
        #   的长句正文
        r"^[ \t]*(序章|楔子|引子|前言|序言|尾声|终章|后记|缘起|题辞|自叙|番外篇|番外|结尾语|写在最后|附录)[0-9零〇一二三四五六七八九十百千]*(?![\u4e00-\u9fff，、！？；])[ \t]*[:：]?[ \t]*([^\n]{0,40})$",
    ]

    # 正则命中的最少章节数：低于该数量判定为"切章失败"。
    # 通常 2 即可（证明文本中至少存在两个独立标题段）。
    CHAPTER_SPLIT_MIN_MATCHES: int = 2

    # 旧版兼容项：无明确标题时现始终按段落切分，不再用本开关拒绝书籍。
    CHAPTER_SPLIT_HARD_FALLBACK_ENABLED: bool = False

    # 无可靠标题时每个朗读单元的字符上限
    CHAPTER_SPLIT_HARD_FALLBACK_MAX_CHARS: int = 30_000


settings = Settings()


# ============================================================
# 启动期迁移：如果 PROVIDERS_CONFIG 为空（首次启动 / 老配置），
# 将扁平 LLM_API_KEY 等一次性迁移到厂商结构。
# 老字段保留为兜底（兼容未来回滚 / 未迁移代码）。
# MiniMax LLM 与 TTS 共用厂商卡片中的 API Key。
# ============================================================
def _migrate_legacy_providers() -> None:
    if settings.PROVIDERS_CONFIG:
        return  # 已有结构化配置，跳过迁移
    providers = []
    for tmpl in DEFAULT_PROVIDERS_TEMPLATE:
        prov = dict(tmpl)
        prov["models"] = [dict(m) for m in tmpl["models"]]
        providers.append(prov)
    # 注入 MiniMax 老凭据（LLM 与 TTS 共用 API Key）。
    for prov in providers:
        if prov["id"] == "minimax":
            prov["api_key"] = settings.LLM_API_KEY
            prov["base_url"] = settings.LLM_BASE_URL
            # 找到 LLM 模型
            for m in prov["models"]:
                if m["kind"] == "llm":
                    m["id"] = settings.LLM_MODEL_PRO or "MiniMax-M3"
    # 注入 doubao 老凭据（如有）— 把扁平 DOUBAO_AK/SK/APP_ID + DOUBAO_TTS_BASE_URL
    # 一次性迁到结构化字段（_migrate_legacy_doubao_fields）。
    for prov in providers:
        if prov["id"] == "doubao":
            prov["enabled"] = bool(settings.DOUBAO_AK)
            prov["api_key"] = settings.DOUBAO_AK or prov.get("api_key", "")
            prov["secret"] = settings.DOUBAO_SK or prov.get("secret", "")
            prov["app_id"] = settings.DOUBAO_APP_ID or prov.get("app_id", "")
            # 端点：留空时保持模板默认；非空才覆盖
            if settings.DOUBAO_TTS_BASE_URL:
                # 把完整 URL 拆成 base_url + tts_endpoint（若能识别已知域名）
                prov["tts_endpoint"] = settings.DOUBAO_TTS_BASE_URL
            # tts_v3_endpoint 旧 env 无对应项，保留模板默认
    payload = {
        "providers": providers,
        "active": {
            "tts": {"provider_id": "doubao", "model_id": "volcano_tts"},
            "llm": {"provider_id": "minimax", "model_id": settings.LLM_MODEL_PRO or "MiniMax-M3"},
        },
    }
    settings.PROVIDERS_CONFIG = _json.dumps(payload, ensure_ascii=False)


_migrate_legacy_providers()


# ============================================================
# 厂商查询助手
# ============================================================
def _parse_providers_config() -> dict[str, Any]:
    """解析 PROVIDERS_CONFIG JSON；解析失败回退空结构。"""
    try:
        cfg = _json.loads(settings.PROVIDERS_CONFIG or "{}")
        if not isinstance(cfg, dict):
            return {"providers": [], "active": {"tts": {}, "llm": {}, "image": {}, "video": {}}}
        cfg.setdefault("providers", [])
        cfg.setdefault("active", {"tts": {}, "llm": {}, "image": {}, "video": {}})
        cfg["active"].setdefault("image", {})
        cfg["active"].setdefault("video", {})
        return cfg
    except Exception:
        return {"providers": [], "active": {"tts": {}, "llm": {}, "image": {}, "video": {}}}


def list_providers() -> list[dict[str, Any]]:
    """返回所有已配置的厂商（含未启用）。"""
    return list(_parse_providers_config().get("providers", []))


def get_provider(provider_id: str) -> dict[str, Any] | None:
    for p in list_providers():
        if p.get("id") == provider_id:
            return p
    return None


def get_active(kind: str) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """返回 (provider_id, model_id, provider_dict)；找不到则 (None, None, None)。

    kind ∈ {"tts", "llm", "image", "video"}。
    优先读 PROVIDERS_CONFIG.active[kind]；缺失时回退扁平 ACTIVE_*_PROVIDER/MODEL
    （tts/llm/video 有扁平字段；image 无扁平字段，缺失即空）。
    """
    cfg = _parse_providers_config()
    active = cfg.get("active", {}).get(kind, {}) or {}
    flat_provider = {
        "tts": settings.ACTIVE_TTS_PROVIDER,
        "llm": settings.ACTIVE_LLM_PROVIDER,
        "video": settings.ACTIVE_VIDEO_PROVIDER,
    }.get(kind, "")
    flat_model = {
        "tts": settings.ACTIVE_TTS_MODEL,
        "llm": settings.ACTIVE_LLM_MODEL,
        "video": settings.ACTIVE_VIDEO_MODEL,
    }.get(kind, "")
    pid = (active.get("provider_id") or flat_provider) or None
    mid = (active.get("model_id") or flat_model) or None
    prov = get_provider(pid) if pid else None
    return pid, mid, prov


def get_active_tts_provider() -> dict[str, Any] | None:
    _, _, prov = get_active("tts")
    return prov


def get_active_llm_provider() -> dict[str, Any] | None:
    _, _, prov = get_active("llm")
    return prov


def get_active_video_provider() -> dict[str, Any] | None:
    """当前激活视频厂商的 provider dict；未激活返回 None。"""
    _, _, prov = get_active("video")
    return prov


def save_providers_config(cfg: dict[str, Any]) -> None:
    """原样写回 PROVIDERS_CONFIG（前端 PUT /settings 入口调用）。

    P2 #14：同步落盘到 data/providers_config.json，服务重启后回填，
    避免「重启后丢失自定义 API Key / base_url」。
    """
    for provider in cfg.get("providers", []):
        if isinstance(provider, dict):
            for obsolete in ("icl_api_key", "icl_access_key", "icl_endpoint"):
                provider.pop(obsolete, None)
    settings.PROVIDERS_CONFIG = _json.dumps(cfg, ensure_ascii=False)
    try:
        import os as _os
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = settings.DATA_DIR / "providers_config.json"
        # 文件权限 600：包含明文 api_key，避免被同机其他用户读取
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            _json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            _os.chmod(tmp, 0o600)
        except Exception:
            pass
        tmp.replace(path)
    except Exception as e:
        # 落盘失败只警告；下次重启从 app_settings 表回填会缺这一项
        import logging
        logging.getLogger(__name__).warning(
            f"[providers_config] 落盘失败: {type(e).__name__}: {e}"
        )


def load_providers_config_from_disk() -> bool:
    """P2 #14：启动时从 data/providers_config.json 回填到 PROVIDERS_CONFIG。

    文件存在 + 解析成功 + 是 dict → 替换 settings.PROVIDERS_CONFIG；
    其它情况返回 False（保持 _migrate_legacy_providers 推出来的初始结构）。
    """
    try:
        path = settings.DATA_DIR / "providers_config.json"
        if not path.is_file():
            return False
        raw = path.read_text(encoding="utf-8")
        parsed = _json.loads(raw)
        if not isinstance(parsed, dict) or "providers" not in parsed:
            return False
        settings.PROVIDERS_CONFIG = _json.dumps(parsed, ensure_ascii=False)
        import logging
        logging.getLogger(__name__).info(
            f"[providers_config] 从 {path} 回填（providers={len(parsed.get('providers', []))}）"
        )
        return True
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(
            f"[providers_config] 从磁盘回填失败: {type(e).__name__}: {e}"
        )
        return False


# 键名白名单：仅这部分键可被 PUT /settings 持久化；
# 其它键（如 ENV / SECRET / API Key 等）即使前端 PUT 也不写盘。
_PERSISTABLE_EDITABLE_KEYS: set[str] = set()  # 在 _init_persistable_keys() 里填充


def _init_persistable_keys() -> None:
    """扫描 _EDITABLE_SETTINGS（来自 routes 模块），把 int / str / bool / list[str] /
    json 类的**非敏感**键加入白名单。运行时配置由 routes._EDITABLE_SETTINGS 集中维护。

    W147：敏感凭据（API Key / Token / Secret / Webhook…）**一律不入白名单**——
    它们的唯一来源是 .env / 环境变量，绝不写进 app_settings（避免随库备份扩散，
    也避免 DB 旧值把 .env 压回去）。
    """
    try:
        from ..api.routes import _EDITABLE_SETTINGS  # type: ignore
    except Exception:
        return
    for key, info in _EDITABLE_SETTINGS.items():
        if is_sensitive_setting_key(key):
            continue
        typ = info[0] if isinstance(info, tuple) and info else None
        if typ in ("int", "str", "bool", "list[str]", "json"):
            _PERSISTABLE_EDITABLE_KEYS.add(key)


def save_runtime_settings_to_disk(updates: dict[str, Any]) -> dict[str, Any]:
    """P2 #14：同步包装的 save。路由 handler 已在 async 上下文里，应直接用
    save_runtime_settings_async；本函数仅供测试 / 同步脚本调用。

    仅白名单内的键被落盘。允许持久化敏感字段（如 API Key），因为 app.db
    已在 init_db 后 chmod 0600。
    返回 {"saved": [...], "skipped": [...]}。
    """
    import asyncio as _asyncio
    return _asyncio.run(save_runtime_settings_async(updates))


async def save_runtime_settings_async(updates: dict[str, Any]) -> dict[str, Any]:
    """异步版 save（路由 handler 调用）。"""
    import logging
    logger = logging.getLogger(__name__)
    saved: list[str] = []
    skipped: list[str] = []
    if not updates:
        return {"saved": saved, "skipped": skipped}
    try:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from ..db.session import get_session_factory
        from ..db.models import AppSetting

        factory = get_session_factory()
        rows: list[dict[str, Any]] = []
        for key, val in updates.items():
            if not isinstance(key, str):
                skipped.append(f"{key}(非字符串键)")
                continue
            if is_sensitive_setting_key(key):
                # 双保险：即使有人把敏感键加进白名单，这里也绝不落库
                skipped.append(f"{key}(敏感键不入库，只认 .env/环境变量)")
                continue
            if key not in _PERSISTABLE_EDITABLE_KEYS:
                skipped.append(f"{key}(不在白名单)")
                continue
            try:
                serialized = _json.dumps(val, ensure_ascii=False)
            except (TypeError, ValueError) as e:
                skipped.append(f"{key}(序列化失败:{type(e).__name__})")
                continue
            rows.append({"key": key, "value": serialized})
            saved.append(key)

        if rows:
            async with factory() as s:
                async with s.begin():
                    for row in rows:
                        stmt = sqlite_insert(AppSetting).values(**row)
                        stmt = stmt.on_conflict_do_update(
                            index_elements=[AppSetting.key],
                            set_={"value": stmt.excluded.value},
                        )
                        await s.execute(stmt)
            logger.info(f"[runtime_settings] 持久化 {len(rows)} 个键到 app_settings 表")
    except Exception as e:
        logger.warning(f"[runtime_settings] 持久化失败: {type(e).__name__}: {e}")
    return {"saved": saved, "skipped": skipped}


def load_runtime_settings_from_disk() -> int:
    """P2 #14：同步包装的 load。仅供测试 / 同步脚本调用。

    lifespan 里应直接用 load_runtime_settings_async（已在 event loop 内）。
    """
    import asyncio as _asyncio
    return _asyncio.run(load_runtime_settings_async())


async def load_runtime_settings_async() -> int:
    """异步版 load（lifespan 调用）。返回恢复的键数。"""
    import logging
    logger = logging.getLogger(__name__)
    try:
        from sqlalchemy import select
        from ..db.session import get_session_factory
        from ..db.models import AppSetting

        factory = get_session_factory()
        async with factory() as s:
            result = await s.execute(select(AppSetting.key, AppSetting.value))
            rows = [(k, v) for k, v in result.all()]

        n = 0
        sensitive_rows: list[str] = []
        for key, raw in rows:
            if not isinstance(key, str) or not hasattr(settings, key):
                continue
            if is_sensitive_setting_key(key):
                # W147：敏感值只认 .env/环境变量；DB 旧值不得覆盖，也不得加载进内存
                sensitive_rows.append(key)
                continue
            try:
                val = _json.loads(raw)
                current = getattr(settings, key)
                if isinstance(current, bool):
                    if isinstance(val, str):
                        val = val.lower() in ("1", "true", "yes", "on")
                    val = bool(val)
                elif isinstance(current, int):
                    val = int(val)
                elif isinstance(current, str):
                    val = str(val)
                elif isinstance(current, list):
                    if isinstance(val, str):
                        val = [
                            ln.strip() for ln in val.splitlines()
                            if ln.strip()
                        ]
                    elif not isinstance(val, list):
                        raise ValueError("list expected")
                setattr(settings, key, val)
                n += 1
            except Exception as e:
                logger.warning(
                    f"[runtime_settings] 跳过 {key}: {type(e).__name__}: {e}"
                )
        if sensitive_rows:
            # 只报键名，不打印任何值；给运维明确的可执行下一步
            logger.warning(
                "[runtime_settings] app_settings 里仍有 %d 个敏感键明文（%s），"
                "已跳过不加载（.env/环境变量优先）；请用 "
                "backend/scripts/purge_plaintext_settings.py --apply 清理明文行",
                len(sensitive_rows), ",".join(sorted(sensitive_rows)),
            )
        if n:
            logger.info(f"[runtime_settings] 从 app_settings 恢复 {n} 个键")
        return n
    except Exception as e:
        logger.warning(f"[runtime_settings] 从 DB 恢复失败: {type(e).__name__}: {e}")
        return 0


async def migrate_legacy_runtime_settings_json_once() -> int:
    """首次启动时把 data/runtime_settings.json 导入 app_settings 表，导入成功后删除 JSON。

    返回导入的键数。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        json_path = settings.DATA_DIR / "runtime_settings.json"
        if not json_path.is_file():
            return 0
        try:
            data = _json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"[migrate] runtime_settings.json 解析失败，跳过: {e}")
            return 0
        if not isinstance(data, dict) or not data:
            # 即便为空也删掉，避免每次启动都白跑
            try:
                json_path.unlink()
            except Exception:
                pass
            return 0

        n = await save_runtime_settings_async(data)
        # save_runtime_settings_async 已经过滤了非白名单；这里只看实际入库数
        saved_n = len(n.get("saved", []))
        if saved_n:
            logger.info(
                f"[migrate] 从 runtime_settings.json 导入 {saved_n} 个键到 app_settings"
            )
        # 无论 saved_n 多少都删 JSON（用户要求"迁移后删除"）
        try:
            json_path.unlink()
            logger.info(f"[migrate] 已删除旧 {json_path}")
        except Exception as e:
            logger.warning(f"[migrate] 删除旧 JSON 失败: {e}")
        return saved_n
    except Exception as e:
        logger.warning(f"[migrate] 迁移失败: {type(e).__name__}: {e}")
        return 0


def is_provider_enabled(provider_id: str) -> bool:
    p = get_provider(provider_id)
    return bool(p and p.get("enabled") and p.get("api_key"))


# ============================================================
# 豆包凭据 / 端点统一读取 helper
# 设计：tts.py / tts_async.py
# 统一从这里读豆包字段，优先从 provider 字典（页面配置）取，
# 没设时回退到 settings.*（老 .env 兜底）。
# 这样页面配了就走页面，没配仍能跑（向后兼容）。
# ============================================================
def doubao_field(name: str) -> str:
    """统一读取豆包 provider 字段（页面配置优先，回退 settings）。

    name ∈ {
      "api_key" / "secret" / "app_id", "tts_endpoint" / "tts_v3_endpoint",
    }
    """
    p = get_provider("doubao") or {}
    raw = (p.get(name) or "").strip()
    if raw:
        # 端点类字段：若只是 path（以 / 开头），自动拼上 base_url
        if name in ("tts_endpoint", "tts_v3_endpoint") and raw.startswith("/"):
            base = (p.get("base_url") or "https://openspeech.bytedance.com").rstrip("/")
            return f"{base}{raw}"
        return raw
    # 回退 settings（老 .env 字段）
    fallback_map = {
        "api_key": settings.DOUBAO_AK,
        "secret": settings.DOUBAO_SK,
        "app_id": settings.DOUBAO_APP_ID,
        "tts_endpoint": settings.DOUBAO_TTS_BASE_URL or "https://openspeech.bytedance.com/api/v1/tts",
        "tts_v3_endpoint": settings.DOUBAO_TTS_V3_BASE_URL or "https://openspeech.bytedance.com/api/v3/tts/unidirectional",
    }
    return (fallback_map.get(name) or "").strip()


def doubao_is_legacy_auth() -> bool:
    """判断豆包控制台版本：APP_ID 是纯数字 → 旧版走 X-Api-App-Id / X-Api-Access-Key；
    否则按新版走 X-Api-Key。"""
    app_id = doubao_field("app_id")
    return bool(app_id) and app_id.isdigit()

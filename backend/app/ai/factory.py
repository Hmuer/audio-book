import asyncio
import hashlib
import logging
import time as _time
from typing import Callable, Optional

from .base import BaseLLMProvider, BaseTTSProvider, BaseVideoProvider, BaseImageProvider
from .providers.minimax.llm import MiniMaxLLMProvider

logger = logging.getLogger(__name__)

_llm_instance: BaseLLMProvider | None = None
# C-3：provider 名 → (配置指纹, 实例)。缓存键带上配置指纹，运行中改端点/模型/
# key/DOUBAO_TTS_USE_V3 等会自然命中「指纹不同」→ 重建实例，无需重启后端。
_tts_instances: dict[str, tuple[str, BaseTTSProvider]] = {}
# 遗留单例引用：conftest._isolate_data_dir 通过它注入 mock；保持对外属性一致。
_tts_instance: BaseTTSProvider | None = None
_tts_default_instance: BaseTTSProvider | None = None

# 全局 TTS 并发限流 semaphore（单例）。
# 所有 worker（整本合成、单章合成、项目 Build）共用同一计数，
# 防止多任务分别开 4 并发 → 实际并发叠加爆 TTS 供应商 RPM 限制（429）。
_tts_sem: asyncio.Semaphore | None = None
# H-1：记录创建 sem 时的并发值；与当前 settings 不一致则重建（热更新）
_tts_sem_value: int = 0


def _build_tts_sem() -> asyncio.Semaphore:
    from ..core.config import settings
    n = max(1, int(settings.TTS_MAX_CONCURRENCY))
    return asyncio.Semaphore(n)


def get_llm() -> BaseLLMProvider:
    global _llm_instance
    if _llm_instance is None:
        _llm_instance = MiniMaxLLMProvider()
    return _llm_instance


def invalidate_llm_cache() -> None:
    """清空 LLM 单例缓存（改激活厂商/模型/base_url/key/thinking 后立即生效）。"""
    global _llm_instance
    _llm_instance = None


# =====================================================================
# 视频模型（AI 漫剧 §8.6）：magpie 通道内置 + 其它厂商可注册
# =====================================================================
# magpie /v1/videos 通道内置；接入可灵/即梦/Runway 等其它厂商时往 _VIDEO_REGISTRY
# 注册工厂函数即可。get_video() 在「未激活 / 未配置模型 / 无对应 adapter」时返回 None
# （前端据此显示「待配置视频模型」）。
_VIDEO_REGISTRY: dict[str, Callable[[], BaseVideoProvider]] = {}


def register_video_provider(provider_name: str, factory_fn: Callable[[], BaseVideoProvider]) -> None:
    """注册视频厂商工厂（未来接入具体 adapter 时调用）。provider_name 为小写命名空间。"""
    _VIDEO_REGISTRY[provider_name.lower()] = factory_fn


def _magpie_video_factory() -> BaseVideoProvider | None:
    """magpie 视频通道：需能解析出模型 + magpie base_url/api_key 可解析。

    模型优先级（W54）：`ACTIVE_VIDEO_MODEL`（设置页「激活视频」，唯一用户入口）
    优先；它为空时才回退 `DRAMA_VIDEO_MODEL`（AI漫剧组的脚本/高级覆盖值）；
    两者都空 → None（video 阶段 409「未配置视频模型」）。
    """
    from ..core.config import get_active, settings
    from .providers.magpie_video import MagpieVideoProvider, resolve_magpie_credentials

    # 注意：必须经 get_active("video") 取激活模型，而不是只读扁平 settings.ACTIVE_VIDEO_MODEL。
    # 后者只在 PUT /providers 时写内存、重启后不像 PROVIDERS_CONFIG.active.video 那样必然回填，
    # 直接读它会出现「重启后视频模型丢失」。
    _pid, active_model, _prov = get_active("video")
    model = (active_model or "").strip() or \
        (settings.DRAMA_VIDEO_MODEL or "").strip()
    if not model:
        return None
    creds = resolve_magpie_credentials()
    if creds is None:
        return None
    return MagpieVideoProvider(
        model=model, api_key=creds["api_key"], base_url=creds["base_url"],
    )


def get_video() -> BaseVideoProvider | None:
    """返回激活视频厂商的 provider 实例；未激活 / 未配置模型 / 无 adapter 时返回 None。

    - `DRAMA_VIDEO_PROVIDER=libtv`：走 LibTV CLI 画布通道（不依赖 magpie 激活状态）；
    - 否则激活厂商 provider id 为 `magpie`/`opendesign`（或 base_url 含 magpie）→
      MagpieVideoProvider；模型取 `ACTIVE_VIDEO_MODEL`，为空再回退 `DRAMA_VIDEO_MODEL`
      （两者都空 = 未配置），并需解析到 magpie base_url/api_key；
    - 其它厂商走 `_VIDEO_REGISTRY` 注册的工厂。
    """
    from ..core.config import get_active
    from ..core.config import settings as _settings

    if str(getattr(_settings, "DRAMA_VIDEO_PROVIDER", "magpie") or "magpie").lower() == "libtv":
        from .image_context import current_drama_id
        from .providers.libtv_video import LibTVVideoProvider
        return LibTVVideoProvider(
            str(_settings.LIBTV_VIDEO_MODEL or "HappyWan"),
            drama_id=current_drama_id(),
        )

    pid, _mid, prov = get_active("video")
    if not pid or prov is None:
        return None
    base = str(prov.get("base_url") or "").lower()
    # magpie 通道（实测：provider id 可能是 magpie，也可能是 opendesign 且 base_url 指向 magpie）
    if pid.lower() in ("magpie", "opendesign") or "magpie" in base:
        return _magpie_video_factory()
    factory_fn = _VIDEO_REGISTRY.get(pid.lower())
    if factory_fn is None:
        return None
    return factory_fn()


# =====================================================================
# 图片模型（封面 / 漫剧分镜图共用）
# =====================================================================
def get_image_provider() -> BaseImageProvider | None:
    """返回激活图片厂商的 provider 实例；未激活 / 缺 key 返回 None。

    `DRAMA_IMAGE_PROVIDER=libtv` 且有 drama 上下文时走 LibTV CLI 画布通道
    （参考图一致性）；封面等无 drama 上下文的调用回退到激活的 HTTP 图片厂商。
    """
    from ..core.config import get_active
    from ..core.config import settings as _settings
    from .image_context import current_drama_id, current_request_key

    if str(getattr(_settings, "DRAMA_IMAGE_PROVIDER", "magpie") or "magpie").lower() == "libtv":
        drama_id = current_drama_id()
        if drama_id:
            from .providers.libtv_image import LibTVImageProvider
            return LibTVImageProvider(
                str(_settings.LIBTV_IMAGE_MODEL or "General Image 3"),
                drama_id=drama_id, request_key=current_request_key(),
            )
        logger.warning("[image] DRAMA_IMAGE_PROVIDER=libtv 但无 drama 上下文，回退激活图片厂商")

    pid, mid, prov = get_active("image")
    if not pid or not mid or prov is None or not prov.get("enabled"):
        return None
    if not prov.get("api_key") or not prov.get("base_url"):
        return None
    from .providers.image import build_image_provider

    return build_image_provider(pid, mid, dict(prov))


# =====================================================================
# TTS 多厂商 Registry：音色 ID 前缀 → provider 工厂函数
# =====================================================================
# 延迟导入避免循环依赖；工厂函数返回 **新实例**，但 get_tts/provided 会按 provider 名缓存。
def _factory_doubao() -> BaseTTSProvider:
    # 延迟导入避免循环依赖
    from ..core.config import settings
    # P1-1：settings.DOUBAO_TTS_USE_V3=True 时路由到 v3 单向流式 provider；
    # 否则沿用 v1（端点 /api/v1/tts，业务码 JSON 协议）
    if getattr(settings, "DOUBAO_TTS_USE_V3", False):
        from .providers.doubao.tts import DoubaoTTSProviderV3
        return DoubaoTTSProviderV3()
    from .providers.doubao.tts import DoubaoTTSProvider  # type: ignore
    return DoubaoTTSProvider()


def _factory_minimax() -> BaseTTSProvider:
    from .providers.minimax.tts import MiniMaxTTSProvider
    return MiniMaxTTSProvider()


def _factory_libtv() -> BaseTTSProvider:
    from .providers.libtv_tts import LibTVTTSProvider
    return LibTVTTSProvider()


# 前缀命名空间 -> (provider 标识, 工厂函数)
TTSRegistry: dict[str, tuple[str, Callable[[], BaseTTSProvider]]] = {
    "doubao": ("doubao", _factory_doubao),
    "minimax": ("minimax", _factory_minimax),
    # LibTV Seed Audio：无配置表条目，靠 settings.TTS_PROVIDER=libtv 显式启用
    "libtv": ("libtv", _factory_libtv),
}


def _resolve_provider_name(provider: Optional[str]) -> str:
    """解析用户给出的 provider 名称。
    None → 读 settings.TTS_PROVIDER；小写化处理。
    """
    if provider:
        return provider.lower()
    from ..core.config import settings
    from ..core.config import get_active
    # LibTV 是 CLI 通道，不进 PROVIDERS_CONFIG 激活表；显式 TTS_PROVIDER=libtv 时
    # 必须优先于激活表里的旧厂商（否则永远路由到 doubao/minimax）。
    env = (settings.TTS_PROVIDER or "").strip().lower()
    if env == "libtv":
        return "libtv"
    return (get_active("tts")[0] or env or "doubao").lower()


def _tts_config_fingerprint() -> str:
    """C-3：TTS 实例缓存的配置指纹。

    TTS provider 实例在构造时快照了端点/模型/key/超时/v3 开关等配置。若缓存只按
    provider 名索引，运行中改这些配置后会继续复用旧实例，必须重启才生效。

    这里把「会影响 provider 构造的配置」一起哈希：所有 `DOUBAO_*` / `TTS_*` /
    `ACTIVE_TTS_*` 字段 + 结构化 `PROVIDERS_CONFIG`。只在这些字段变化时指纹才变，
    因此不会因无关配置（如日志级别）抖动而频繁重建。
    """
    from ..core.config import settings

    parts: list[str] = []
    for name in sorted(dir(settings)):
        if not (
            name.startswith("DOUBAO_")
            or name.startswith("TTS_")
            or name.startswith("ACTIVE_TTS_")
            or name.startswith("LIBTV_")
        ):
            continue
        try:
            parts.append(f"{name}={getattr(settings, name)}")
        except Exception:
            continue
    parts.append(f"PROVIDERS_CONFIG={settings.PROVIDERS_CONFIG or ''}")
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def invalidate_tts_cache() -> None:
    """清空 TTS 实例缓存（改配置后如需立即强制重建可调用）。"""
    _tts_instances.clear()


def get_tts(provider: Optional[str] = None) -> BaseTTSProvider:
    """按厂商名获取 TTS 实例（按 provider 名缓存单例）。

    provider=None 时读全局 settings.TTS_PROVIDER；实例按 provider 名缓存：
    不同厂商分别缓存实例。

    当 `_tts_instance` 被显式设置（如 conftest.monkeypatch 注入 MockTTSProvider）时：
      - provider=None → 直接返回 _tts_instance（经典行为）
      - provider=pname → 若 _tts_instance.provider 与目标 provider 标识匹配，则优先返回 mock
        （保证测试注入在显式指定 provider 时也生效）
    任何显式指定 provider 最终都会走 Registry 正常路由或 mock 路由。
    """
    global _tts_default_instance, _tts_instances
    # 若存在注入 mock：匹配 provider 标签时直接返回
    if _tts_instance is not None:
        if provider is None:
            _tts_default_instance = _tts_instance
            return _tts_instance
        target_name = _resolve_provider_name(provider)
        target_id = TTSRegistry.get(target_name, (None, None))[0] or target_name
        if getattr(_tts_instance, "provider", None) == target_id:
            return _tts_instance
    pname = _resolve_provider_name(provider)

    # 在 Registry 里找一个能匹配到该 provider 标识的入口
    if pname in TTSRegistry:
        key, factory_fn = TTSRegistry[pname]
    else:
        raise ValueError(f"不支持的 TTS 厂商: {pname}")

    # C-3：缓存键附带配置指纹 → 配置变更后自动重建实例（不必重启后端）
    fp = _tts_config_fingerprint()
    entry = _tts_instances.get(key)
    if entry is None or entry[0] != fp:
        cached = factory_fn()
        _tts_instances[key] = (fp, cached)
    else:
        cached = entry[1]

    if provider is None:
        _tts_default_instance = cached
    return cached


def get_tts_by_voice_id(voice_id: str) -> BaseTTSProvider:
    """仅路由当前激活厂商的音色。"""
    active = _resolve_provider_name(None)
    if voice_id and ":" in voice_id:
        prefix = voice_id.split(":", 1)[0].lower()
        if prefix in TTSRegistry:
            pname, _ = TTSRegistry[prefix]
            if pname != active:
                raise ValueError(f"音色 {voice_id} 不属于当前激活 TTS {active}")
        else:
            raise ValueError(f"不支持的音色厂商: {prefix}")
    return get_tts(active)


def get_tts_sem() -> asyncio.Semaphore:
    """惰性初始化全局 TTS semaphore（事件循环内创建）。

    H-1 热更新：settings.TTS_MAX_CONCURRENCY 变化时立即重建（不需要重启后端）。
    旧 sem 由在飞请求的持有者自然释放；新请求立即按新并发度限流。
    """
    global _tts_sem, _tts_sem_value
    from ..core.config import settings
    n = max(1, int(settings.TTS_MAX_CONCURRENCY))
    if _tts_sem is None or _tts_sem_value != n:
        _tts_sem = asyncio.Semaphore(n)
        _tts_sem_value = n
    return _tts_sem


# =====================================================================
# 豆包 TTS RPM 限流桶（固定间隔 token bucket）
# 与 MiniMax 同款算法，保证任意两个请求最小间隔 60/RPM_LIMIT 秒。
# 实现一个通用工厂以避免在每个 provider 内重复代码。
# =====================================================================

class _RPMBucket:
    def __init__(self, rpm_limit_getter: Callable[[], int]):
        self._rpm_limit_getter = rpm_limit_getter
        self._next_allowed: float = 0.0
        self._lock: Optional[asyncio.Lock] = None

    @property
    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @property
    def _interval(self) -> float:
        limit = max(1, int(self._rpm_limit_getter()))
        return 60.0 / float(limit)

    async def acquire(self) -> None:
        interval = self._interval
        async with self.lock:
            now = _time.monotonic()
            if now >= self._next_allowed:
                self._next_allowed = now + interval
                return
            wait_s = self._next_allowed - now
            self._next_allowed += interval
        # 释放锁后再 sleep，允许其他协程计算自己的 wait_time
        await asyncio.sleep(wait_s)

    def remaining_secs(self) -> float:
        now = _time.monotonic()
        return max(0.0, self._next_allowed - now)

    def reset(self) -> None:
        self._next_allowed = 0.0


def _doubao_tts_rpm() -> int:
    from ..core.config import settings
    return max(1, int(settings.DOUBAO_TTS_RPM_LIMIT))


_doubao_tts_bucket = _RPMBucket(_doubao_tts_rpm)


async def _doubao_rpm_wait_acquire(bucket: str = "tts") -> None:
    """豆包 TTS RPM 限流入口。"""
    await _doubao_tts_bucket.acquire()


def _doubao_rpm_remaining_secs(bucket: str = "tts") -> float:
    """距离下一次放行还剩多少秒（429 兜底等待用）。"""
    return _doubao_tts_bucket.remaining_secs()


def _reset_doubao_rpm_bucket_for_tests(bucket: str | None = None) -> None:
    """pytest 用：重置豆包 RPM 桶（避免单测串扰）。"""
    _doubao_tts_bucket.reset()

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar, Type, Optional
from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMUsage:
    """一次 LLM 调用的用量与成本（供小说创作预算/审计使用）。

    P0：`chat_text` 精确回传；`chat_structured` 通过可选 `usage_sink` 回调回传。
    `cost_cny` 由调用方按 `NOVEL_MODEL_PRICES` 折算（provider 不持有定价）。
    """
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    cost_cny: float = 0.0
    estimated: bool = False


@dataclass
class LLMTextResult:
    """纯文本生成结果（正文生成用）。"""
    text: str
    usage: LLMUsage = field(default_factory=LLMUsage)
    finish_reason: Optional[str] = None


class LLMQuotaExhaustedError(RuntimeError):
    """LLM 计费配额耗尽（HTTP 402，套餐周期内额度用完）。

    注意：MiniMax **错误码 2062「Token Plan 速率限制」不是本错误**——那是速率/并发
    超限（可退避 + 动态降并发后重试），provider 按瞬时限流处理，绝不熔断 5 小时、
    绝不中止整个 prepare。本错误只用于真正的计费额度耗尽 402：重试无用，按周期重置。
    """
    pass


class LLMContentRejectedError(RuntimeError):
    """LLM 内容审核拒绝（HTTP 422，MiniMax 错误码 1026=input 敏感 / 1027=output 敏感）。

    H-24：与瞬时错误同理**重试无用**——input 敏感是确定性的（同一段原文
    重发 100 次还是 422，实测剑来 4 章 × 3 次重试全 422；每个 50k 字符的
    角色识别切片重试 ×3 全 422），output 敏感在同一段强约束 prompt 下也
    几乎必然复现。provider 层不重试、只记一行 WARNING；
    业务层把它当"该片段跳过"处理（润色保留原文 / 切片记 failed 补跑），
    绝不因重试拖慢阶段或刷日志。
    """
    pass


class LLMImageUnsupportedError(RuntimeError):
    """当前 LLM 模型/通道不支持图片输入（或网关拒绝 image_url 消息）。

    单独成类 + 错误码 `code`，让调用方能把「模型不支持视觉」与网络/解析错误区分开，
    而不是在业务侧静默返回 unknown。
    """

    code = "llm_image_unsupported"

    def __init__(self, message: str = "", *, model: str = "") -> None:
        self.model = str(model or "")
        super().__init__(message or f"模型 {self.model or '(当前激活)'} 不支持图片输入")


class LLMTruncatedError(RuntimeError):
    """LLM 输出被 max_tokens 截断（`finish_reason == "length"`）。

    单独成类而不是混进 ValueError/JSONDecodeError：调用方据此**升档重试**
    （同一个截断换模型照样截断），并在最终报错里带阶段与当前上限。
    `tokens_in/tokens_out` 是这次被截断调用的真实消耗，供失败也记账。
    """

    def __init__(self, *, max_tokens: int, resp_chars: int = 0,
                 tokens_in: int = 0, tokens_out: int = 0,
                 finish_reason: str = "length", model: str = "") -> None:
        self.max_tokens = int(max_tokens)
        self.resp_chars = int(resp_chars)
        self.tokens_in = int(tokens_in)
        self.tokens_out = int(tokens_out)
        self.finish_reason = str(finish_reason)
        self.model = str(model)
        super().__init__(
            f"LLM 输出被截断（finish_reason={finish_reason}，max_tokens={self.max_tokens}，"
            f"resp_chars={self.resp_chars}，tok_c={self.tokens_out}）"
        )


#: 已知支持图片输入的多模态模型家族（模型 id 子串）。只做「正向提示」，
#: 命中不保证网关真的支持；未命中返回 unknown，由真实请求的 400 兜底判定。
_VISION_MODEL_HINTS = (
    "gpt-4o", "gpt-4.1", "gpt-5", "claude-3", "claude-4", "gemini",
    "qwen-vl", "qwen2-vl", "-vl-", "vision", "multimodal", "glm-4v",
    "step-1v", "kimi-vl", "doubao-1.5-vision",
)


def image_input_capability(model: Optional[str] = None) -> Optional[bool]:
    """当前 LLM 是否支持图片输入：True / False / None（未知）。

    判定顺序：
    1) 激活厂商的模型条目上显式 `vision: true/false`（用户在设置里的声明）优先；
    2) 模型 id 命中多模态家族 → True；
    3) 其余 → None：允许尝试一次真实调用；网关若拒绝图片消息，provider 会抛
       `LLMImageUnsupportedError`（明确错误码），不会静默返回 unknown。
    """
    mid = str(model or "").strip()
    try:
        from ..core.config import get_active

        _pid, active_mid, prov = get_active("llm")
        mid = mid or str(active_mid or "")
        entry = next(
            (m for m in ((prov or {}).get("models") or []) if m.get("id") == mid), None,
        )
        if isinstance(entry, dict) and isinstance(entry.get("vision"), bool):
            return bool(entry["vision"])
    except Exception:  # noqa: BLE001  配置读取失败不影响判定，退回启发式
        pass
    lowered = mid.lower()
    if lowered and any(h in lowered for h in _VISION_MODEL_HINTS):
        return True
    return None


class BaseLLMProvider(ABC):
    name: str = "base"

    @abstractmethod
    async def chat_structured(
        self,
        prompt: str,
        output_schema: Type[T],
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 8000,
        use_fast_model: bool = False,
        max_retries: int = 3,
        usage_sink: Optional[Callable[["LLMUsage"], None]] = None,
        model: Optional[str] = None,
    ) -> T:
        """
        调用 LLM 并返回 Pydantic 结构化对象。
        校验失败自动重试（默认3次），温度逐次 +0.1。
        usage_sink：可选回调，成功时回传一次调用用量（tokens/model），供成本核算。
        """
        ...

    async def chat_structured_with_images(
        self,
        prompt: str,
        images: list[str],
        output_schema: Type[T],
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        max_retries: int = 3,
        usage_sink: Optional[Callable[["LLMUsage"], None]] = None,
        model: Optional[str] = None,
    ) -> T:
        """多模态结构化调用（W197）：图片 + 文本 → Pydantic 结构化结果。

        `images`：1–2 张图片，本地路径或 `data:image/...;base64,...`（见 `ai.vision`）；
        不支持图片的 provider / 模型必须抛 `LLMImageUnsupportedError`，不能静默降级。

        默认实现抛 NotImplementedError，保证既有只实现 `chat_structured` 的 Mock 仍可实例化。
        """
        raise NotImplementedError(
            f"{type(self).__name__} 未实现 chat_structured_with_images()"
        )

    async def chat_text(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.8,
        max_tokens: int = 4000,
        model: Optional[str] = None,
        max_retries: int = 3,
        usage_sink: Optional[Callable[["LLMUsage"], None]] = None,
    ) -> "LLMTextResult":
        """纯文本生成（不要求 JSON）。正文写作使用。

        默认实现抛 NotImplementedError；具体 provider 必须实现。设计为非抽象方法，
        以保证既有的测试 Mock（只实现 chat_structured）仍可实例化。
        """
        raise NotImplementedError(f"{type(self).__name__} 未实现 chat_text()")


class BaseTTSProvider(ABC):
    name: str = "base"
    provider: str = "base"  # minimax / doubao 命名空间标识

    @abstractmethod
    async def list_voices(self) -> list[dict[str, Any]]:
        """返回音色列表（元数据 dict，含 id/name/gender/description）"""
        ...

    @abstractmethod
    async def synthesize_to_bytes(
        self,
        text: str,
        voice_id: str,
        *,
        emotion: str = "calm",
        speed: float = 1.0,
        pitch: float = 0.0,
        instruction_text: str | None = None,
        speaker_style: str | None = None,
    ) -> tuple[bytes, int]:
        """同步合成音频，返回 (MP3 bytes, duration_ms)。

        - instruction_text: 风格/情绪描述指令（豆包 TTS 2.0 支持，MiniMax 可选）
        - speaker_style: 官方音色预置风格 id（部分豆包音色支持，如"亲切""热情"）
        - pitch: 音高，单位半音（-12~+12，0=不变）。豆包 v1 内部换算为 pitch_ratio，
          豆包 v3 映射到 post_process.pitch，MiniMax 映射到 voice_setting.pitch。
        """
        ...

    @abstractmethod
    async def synthesize_to_file(
        self,
        text: str,
        voice_id: str,
        output_path: str,
        *,
        emotion: str = "calm",
        speed: float = 1.0,
        pitch: float = 0.0,
        instruction_text: str | None = None,
        speaker_style: str | None = None,
    ) -> tuple[str, int]:
        """
        合成音频并写入文件。
        返回 (output_path, duration_ms)
        """
        ...


class BaseVideoProvider(ABC):
    """视频生成厂商抽象（AI 漫剧 §8.6 预留接口）。

    对齐 OpenAI 兼容 / 可灵（Kling）异步任务制：`submit` 提交生成任务返回
    `task_id`，`poll` 轮询任务状态直至 ready/failed。`cancel` 为可选取消。

    本抽象只定义接口，不落地任何具体厂商 adapter（等用户提供 key 后另起任务）。
    """

    name: str = "base"
    provider: str = "base"  # 命名空间标识，如 kling / seedance / runway

    @abstractmethod
    async def submit(
        self,
        prompt: str,
        image_path: str | None = None,
        seconds: int = 5,
    ) -> str:
        """提交图生视频任务，返回 task_id。image_path 为首帧图（可空）。"""
        ...

    @abstractmethod
    async def poll(self, task_id: str) -> dict[str, Any]:
        """轮询任务状态，返回 {"status": "pending|rendering|ready|failed", "url"?, "error"?}。"""
        ...

    async def cancel(self, task_id: str) -> None:
        """取消任务（可选；默认 no-op，厂商支持时覆写）。"""
        return None


class BaseImageProvider(ABC):
    """图片生成厂商抽象（从 cover.py 图片调用核心抽出，§8.3）。

    封面与漫剧分镜图共用；画幅与参考图输入通道参数化：
    - `aspect_ratio`：Gemini `imageConfig.aspectRatio`、MiniMax `aspect_ratio`、
      OpenAI 兼容 `size` 映射（封面保持 "1:1"/1024x1024 原值）；
    - `ref_images`：参考图输入（一致性锚），仅 Gemini inlineData 多图支持，
      其余厂商自动降级纯文字 + seed。
    """

    name: str = "base"
    provider: str = "base"

    @abstractmethod
    async def generate(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "1:1",
        negative_prompt: str = "",
        ref_images: list[bytes] | None = None,
    ) -> bytes:
        """文生图，返回图片 bytes。失败抛 RuntimeError（中文可执行 detail）。"""
        ...

    def supports_ref_images(self) -> bool:
        return False

    # ---- LibTV 参考图通道（预留，未接实现）--------------------------------
    # 约定：返回 (endpoint, payload) 由子类自行实现真实调用；返回 None 表示不具备该通道。
    # 目前 magpie 网关层没有参考图能力（/v1/images/edits 实测 404），所以默认不提供；
    # 接入 LibTV 时只加 override，不改调用方。
    def ref_image_channel(self) -> str | None:
        """参考图通道标识：None=不可用；"inline"=随生成请求内联；"uploads"=先传后用 URL。"""
        return None

    def supports_libtv_refs(self) -> bool:
        """是否已接入 LibTV 图生图（edits）参考图通道。"""
        return self.ref_image_channel() is not None

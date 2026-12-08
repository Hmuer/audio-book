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

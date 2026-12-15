"""文本阶段 LLM 预算（W188）：统一 max_tokens、截断升档、失败也落账。

背景（实测）：项目实际模型是 magpie `group/book`（千帆 deepseek-v4.1-flash），
即便请求里 `thinking:{type:disabled}` 也仍会先产长思考；`max_tokens=8000` 时大纲
连续 3 次 `finish_reason=length`（响应 5031/5669/153 字符），任务失败但**真实 token
已消耗**。因此：

- 预算读设置 `DRAMA_LLM_MAX_TOKENS`（默认 32768 ≈ 实测需求 5–6k 的 4–6 倍余量）；
- 截断（`LLMTruncatedError`）时升到 `ESCALATED_MAX_TOKENS=65536` 重试**一次**，
  仍截断则抛 `StageLLMBudgetError`，信息里带**阶段**与**当前上限**；
- 任何最终失败都把各次尝试的真实 token 用量写成一条 `drama_usage`（kind=llm），
  不让「花了钱、账本 0 行」再发生。
"""
from __future__ import annotations

import inspect
import logging
from typing import Any, Callable, Type, TypeVar

from pydantic import BaseModel

from ...ai.base import LLMTruncatedError, LLMUsage
from ...core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

#: 默认预算（设置缺失/非法时的兜底）
DEFAULT_MAX_TOKENS = 32768
#: 截断后升档的第二次预算（只试一次）
ESCALATED_MAX_TOKENS = 65536


class StageLLMBudgetError(RuntimeError):
    """文本阶段 LLM 因输出截断失败；信息必须带阶段与当前上限。"""

    def __init__(self, stage: str, max_tokens: int, *, attempts: int = 1,
                 detail: str = "") -> None:
        self.stage = stage
        self.max_tokens = int(max_tokens)
        self.attempts = int(attempts)
        super().__init__(
            f"{stage} 阶段 LLM 输出仍被截断（阶段={stage}，当前 max_tokens={self.max_tokens}，"
            f"已尝试 {self.attempts} 次）"
            + (f"：{detail}" if detail else "")
        )


def llm_max_tokens() -> int:
    """当前文本阶段单次预算（设置项 DRAMA_LLM_MAX_TOKENS，非法时回退默认）。"""
    try:
        value = int(getattr(settings, "DRAMA_LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS) or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value >= 1024 else DEFAULT_MAX_TOKENS


async def _record_failure_usage(
    *, stage: str, drama_id: str | None, episode_id: str | None,
    owner_user_id: int | None, usages: list[LLMUsage], max_tokens: int,
    reason: str,
) -> None:
    """把失败调用的真实 token 用量写入 drama_usage（kind=llm），并留 warning。

    没有取到 token（如 HTTP 连不上）时不写假账，只记 warning。
    """
    tokens_in = sum(int(u.tokens_in or 0) for u in usages)
    tokens_out = sum(int(u.tokens_out or 0) for u in usages)
    total = tokens_in + tokens_out
    if total <= 0:
        logger.warning(
            "[drama] %s 阶段 LLM 失败（max_tokens=%d），未取到 token 用量，无法记账：%s",
            stage, max_tokens, reason,
        )
        return
    if not drama_id:
        logger.warning(
            "[drama] %s 阶段 LLM 失败（max_tokens=%d）消耗 tok=%d，缺少 drama_id 无法记账",
            stage, max_tokens, total,
        )
        return
    from .usage import estimate_cost, record_usage
    from ...db.session import get_session_factory

    try:
        async with get_session_factory()() as s:
            cost = estimate_cost("llm", chars=total)
            await record_usage(
                s, drama_id=drama_id, episode_id=episode_id, stage=stage,
                model="llm", kind="llm", calls=1, chars=max(1, int(total)),
                cost_cny=cost, owner_user_id=owner_user_id,
            )
            await s.commit()
        logger.warning(
            "[drama] %s 阶段 LLM 失败但已记账：tok_in=%d tok_out=%d max_tokens=%d reason=%s",
            stage, tokens_in, tokens_out, max_tokens, reason,
        )
    except Exception as e:  # noqa: BLE001  记账失败绝不影响主流程
        logger.warning(
            "[drama] %s 阶段失败用量记账失败（tok=%d）：%s: %s",
            stage, total, type(e).__name__, e,
        )


async def chat_structured_for_stage(
    *,
    stage: str,
    llm: Any,
    prompt: str,
    schema: Type[T],
    system_prompt: str | None = None,
    temperature: float = 0.6,
    max_retries: int = 1,
    drama_id: str | None = None,
    episode_id: str | None = None,
    owner_user_id: int | None = None,
    budget: int | None = None,
) -> T:
    """文本阶段的统一 structured 调用（预算 + 截断升档 + 失败落账）。

    - `max_tokens` 用 `DRAMA_LLM_MAX_TOKENS`（或显式 budget）；
    - 截断时升到 65536 重试一次；仍截断 → `StageLLMBudgetError`（带阶段与上限）；
    - 其它异常原样抛给调用方（它们有自己的校验重试/纠正逻辑），但**失败前**已把
      每次尝试的 token 写入 usage。
    """
    base_budget = int(budget or llm_max_tokens())
    usages: list[LLMUsage] = []

    def _sink(usage: LLMUsage) -> None:
        usages.append(usage)

    # 测试/第三方 provider 可能没有 usage_sink 参数：有才传，别把它们的假 LLM 弄崩
    try:
        params = inspect.signature(llm.chat_structured).parameters
        supports_sink = (
            "usage_sink" in params
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
    except (TypeError, ValueError):
        supports_sink = False

    async def _call(tokens: int) -> T:
        kwargs: dict[str, Any] = {
            "system_prompt": system_prompt,
            "temperature": temperature,
            "max_tokens": int(tokens),
            "max_retries": max_retries,
        }
        if supports_sink:
            kwargs["usage_sink"] = _sink
        return await llm.chat_structured(prompt, schema, **kwargs)

    try:
        try:
            return await _call(base_budget)
        except LLMTruncatedError as e:
            if base_budget >= ESCALATED_MAX_TOKENS:
                await _record_failure_usage(
                    stage=stage, drama_id=drama_id, episode_id=episode_id,
                    owner_user_id=owner_user_id, usages=usages,
                    max_tokens=base_budget, reason=f"truncated@{base_budget}",
                )
                raise StageLLMBudgetError(
                    stage, base_budget, attempts=1, detail=str(e),
                ) from e
            logger.warning(
                "[drama] %s 阶段 LLM 输出被截断（max_tokens=%d，tok_c=%d），"
                "升档到 %d 重试一次",
                stage, base_budget, int(getattr(e, "tokens_out", 0) or 0),
                ESCALATED_MAX_TOKENS,
            )
            try:
                return await _call(ESCALATED_MAX_TOKENS)
            except LLMTruncatedError as e2:
                await _record_failure_usage(
                    stage=stage, drama_id=drama_id, episode_id=episode_id,
                    owner_user_id=owner_user_id, usages=usages,
                    max_tokens=ESCALATED_MAX_TOKENS,
                    reason=f"truncated@{ESCALATED_MAX_TOKENS}",
                )
                raise StageLLMBudgetError(
                    stage, ESCALATED_MAX_TOKENS, attempts=2, detail=str(e2),
                ) from e2
    except StageLLMBudgetError:
        raise
    except Exception as e:  # noqa: BLE001  其它失败：先落账再原样抛给调用方
        await _record_failure_usage(
            stage=stage, drama_id=drama_id, episode_id=episode_id,
            owner_user_id=owner_user_id, usages=usages, max_tokens=base_budget,
            reason=f"{type(e).__name__}: {str(e)[:160]}",
        )
        raise
"""W248 A2：爽点标签批分类器（唯一允许读标题+简介的 LLM 调用）。

- 一次调用处理整批（≤40 条/批），失败或越界**不重试**：记日志、返回 {}，本轮按
  「无标签」继续跑（标签是增强项，不能因它把整轮拖失败，也不能放大 LLM 成本）；
- 输出校验见 `profile.validate_tag_batch`：必须 ⊆ 24 词封闭词表、≤3 个/条、
  不得等于本批书名/作者，任一越界整批作废。
"""
from __future__ import annotations

import logging

from ...ai.base import BaseLLMProvider
from .profile import TAG_VOCAB, validate_tag_batch
from .prompts import TAG_SYSTEM, render_tag_prompt
from .types import Signal, TagBatchResult

logger = logging.getLogger(__name__)

#: 单批信号条数（提示词体积与成本的上限）
TAG_BATCH_SIZE = 40


def _tag_input(signal: Signal) -> dict:
    """标签分类器输入：只给 id/标题/简介（它必须读，但输出只能是封闭词）。"""
    return {
        "id": signal.sid,
        "title": signal.title,
        "excerpt": (signal.excerpt or "")[:300],
    }


async def classify_tags(
    signals: list[Signal],
    llm: BaseLLMProvider,
    *,
    model: str | None = None,
) -> dict[str, list[str]]:
    """返回 sid -> 标签列表；失败/越界返回 {}（整批作废，不重试）。"""
    if not signals:
        return {}
    extra = {"model": model} if model else {}
    parsed = None
    for start in range(0, len(signals), TAG_BATCH_SIZE):
        batch = signals[start:start + TAG_BATCH_SIZE]
        prompt = render_tag_prompt([_tag_input(s) for s in batch], TAG_VOCAB)
        try:
            result = await llm.chat_structured(
                prompt,
                TagBatchResult,
                system_prompt=TAG_SYSTEM,
                temperature=0.1,
                max_tokens=2000,
                **extra,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[inspiration] 爽点标签批分类失败，本轮按无标签继续: %s", e)
            return {}
        tags_by_sid = {item.id: list(item.tags or []) for item in result.items}
        clean = validate_tag_batch(batch, tags_by_sid)
        if not clean:
            logger.warning("[inspiration] 爽点标签越界/为空，整批作废（不重试）")
            return {}
        if parsed is None:
            parsed = {}
        parsed.update(clean)
    return parsed or {}

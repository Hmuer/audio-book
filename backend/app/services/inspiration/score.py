"""打分与选题：LLM 批量打分 → 综合分 → 聚类选题。"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
from typing import Any

from ...ai.base import BaseLLMProvider
from .constants import genre_hint
from .prompts import SCORE_SYSTEM, render_score_prompt
from .types import (
    InspirationError,
    ScoreBatchResult,
    ScoredSignal,
    Signal,
    TopicCluster,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 20


async def call_structured_with_retry(
    llm: BaseLLMProvider,
    prompt: str,
    schema: Any,
    *,
    system_prompt: str,
    temperature: float,
    max_tokens: int,
    retries: int = 2,
    backoff: tuple[float, ...] = (2.0, 8.0),
    model: str | None = None,
):
    """LLM 结构化输出 + 指数退避重试（校验失败重试 2 次，2s/8s）。

    `model` 为空时不向 provider 传该参数（沿用激活模型）。
    """
    extra = {"model": model} if model else {}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return await llm.chat_structured(
                prompt,
                schema,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                **extra,
            )
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= retries:
                break
            delay = backoff[attempt] if attempt < len(backoff) else backoff[-1]
            logger.warning(
                "[inspiration] LLM 结构化输出失败（第 %d 次重试）: %s",
                attempt + 1, type(e).__name__,
            )
            await asyncio.sleep(delay)
    assert last is not None
    raise last


def _signal_public(s: Signal) -> dict[str, Any]:
    return {
        "id": s.sid,
        "title": s.title,
        "excerpt": s.excerpt or "（无摘录）",
        "source": s.source_name,
        "published": s.published.isoformat() if s.published else None,
    }


async def score_signals(
    signals: list[Signal],
    llm: BaseLLMProvider,
    *,
    model: str | None = None,
) -> dict[str, ScoredSignal]:
    """LLM 批量打分（每批 20 条）。返回 sid -> ScoredSignal。"""
    by_sid = {s.sid: s for s in signals}
    result: dict[str, ScoredSignal] = {}
    for i in range(0, len(signals), BATCH_SIZE):
        batch = signals[i:i + BATCH_SIZE]
        parsed = await call_structured_with_retry(
            llm,
            render_score_prompt([_signal_public(s) for s in batch]),
            ScoreBatchResult,
            system_prompt=SCORE_SYSTEM,
            temperature=0.3,
            max_tokens=4000,
            model=model,
        )
        for item in parsed.items:
            sig = by_sid.get(item.id)
            if sig is None:
                continue
            result[sig.sid] = ScoredSignal(
                sig,
                heat=item.heat,
                gap=item.gap,
                competition=item.competition,
                feasibility=item.feasibility,
                reason=item.reason,
            )
    return result


def _norm_title(title: str) -> str:
    text = re.sub(r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】]+", "", title or "")
    return text.lower()


def _belongs(seed: Signal, other: Signal, hint: str) -> bool:
    """判断 other 是否与 seed 属同一主题簇。"""
    other_hint = genre_hint(other.title + " " + other.excerpt)
    if hint:
        return other_hint == hint
    # 无题材关键词时按标题相似度兜底
    a, b = _norm_title(seed.title), _norm_title(other.title)
    if not a or not b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.5


def select_topic(
    scored: list[ScoredSignal],
    min_sources: int,
) -> TopicCluster:
    """按综合分降序，取「来源数 ≥ min_sources」的最高分主题簇。"""
    ordered = sorted(
        scored,
        key=lambda x: (x.total, len(x.signal.excerpt)),
        reverse=True,
    )
    for seed in ordered:
        hint = genre_hint(seed.signal.title + " " + seed.signal.excerpt)
        members = [seed.signal]
        for other in ordered:
            if other is seed:
                continue
            if _belongs(seed.signal, other.signal, hint):
                members.append(other.signal)
        cluster = TopicCluster(signals=members)
        if len(cluster.source_ids) >= min_sources:
            return cluster

    distinct = len({s.signal.source_id for s in ordered if s.signal.source_id is not None})
    raise InspirationError(
        f"有效信号不足（去重后 {distinct} 个来源），请检查来源配置"
    )


def total_score(heat: int, gap: int, competition: int, feasibility: int) -> int:
    """综合分：0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility。"""
    return round(
        0.35 * int(heat)
        + 0.30 * int(gap)
        + 0.20 * (100 - int(competition))
        + 0.15 * int(feasibility)
    )

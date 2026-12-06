"""提炼：LLM 输出完整灵感 JSON + Pydantic 校验 + 字段归一化。"""
from __future__ import annotations

import asyncio
import difflib
import logging

from ...ai.base import BaseLLMProvider
from .constants import AUDIENCES, NOVEL_GENRES, RECOMMENDED_TYPES, genre_hint
from .prompts import DISTILL_SYSTEM, render_distill_prompt, render_genre_map
from .score import _signal_public
from .types import DistilledInspiration, InspirationError, TopicCluster

logger = logging.getLogger(__name__)

DISTILL_RETRIES = 2
DISTILL_BACKOFF = (2.0, 8.0)


def _normalize_genre(d: DistilledInspiration) -> None:
    """题材兜底修正：LLM 措辞波动不应让整次生成失败。

    - genre_major 非法（一级不在题材库）：从标题/主题/卖点/钩子文本扫描合法
      一级题材（genre_hint），扫不到取第一个题材大类；
    - genre_minor 非法或为空：从（修正后）genre_major 的合法 subs 里挑一个，
      优先 difflib 相似度匹配 LLM 原输出，匹配不到取第一个 subs；
    - 修正后的值写回 d.genre_major / d.genre_minor，并记 warning，不 raise。
    """
    major = (d.genre_major or "").strip()
    if major not in NOVEL_GENRES:
        text = " ".join([
            d.title or "", d.theme or "", d.logline or "", d.hook or "",
        ])
        hint = genre_hint(text)
        fixed_major = hint or next(iter(NOVEL_GENRES))
        logger.warning(
            "[inspiration] 一级题材 %r 非法，修正为 %r", d.genre_major, fixed_major,
        )
        d.genre_major = fixed_major
        major = fixed_major

    minor = (d.genre_minor or "").strip()
    subs = NOVEL_GENRES[major]
    if minor not in subs:
        close = difflib.get_close_matches(minor, subs, n=1, cutoff=0.0) if minor else []
        fixed_minor = close[0] if close else subs[0]
        logger.warning(
            "[inspiration] 细分题材 %r 非法，修正为 %r", d.genre_minor, fixed_minor,
        )
        d.genre_minor = fixed_minor


def validate_distilled(
    d: DistilledInspiration, cluster: TopicCluster, min_sources: int,
) -> None:
    """校验提炼结果，非法则抛 InspirationError（触发重试）。"""
    audience = (d.audience or "").strip()
    if audience not in AUDIENCES:
        raise InspirationError(f"audience 非法：{audience or '（空）'}")

    rec = (d.recommended_type or "").strip()
    if rec not in RECOMMENDED_TYPES:
        raise InspirationError(f"recommended_type 非法：{rec or '（空）'}")

    _normalize_genre(d)

    if not (d.title or "").strip():
        raise InspirationError("title 为空")
    if not (d.theme or "").strip():
        raise InspirationError("theme 为空")

    # source_ids 必须引用簇内信号，且数量 ≥ min_sources
    valid_sids = {s.sid for s in cluster.signals}
    cited = [str(x) for x in (d.source_ids or []) if str(x) in valid_sids]
    if len(cited) < min_sources:
        raise InspirationError(
            f"source_ids 引用不足（{len(cited)} < {min_sources}）"
        )
    d.source_ids = cited

    # novel_payload.theme 必须 200–4000 字
    np_theme = (d.novel_payload or {}).get("theme") or ""
    if len(np_theme.strip()) < 200 or len(np_theme.strip()) > 4000:
        raise InspirationError(
            f"novel_payload.theme 需 200–4000 字（当前 {len(np_theme.strip())} 字）"
        )


async def distill(
    cluster: TopicCluster,
    llm: BaseLLMProvider,
    *,
    min_sources: int,
    model: str | None = None,
    genre_pref: str = "",
) -> DistilledInspiration:
    """LLM 提炼（校验失败重试 2 次，指数退避 2s/8s）。"""
    prompt = render_distill_prompt(
        [_signal_public(s) for s in cluster.signals],
        min_sources=min_sources,
        genre_map=render_genre_map(),
        genre_pref=genre_pref,
    )
    extra = {"model": model} if model else {}
    last: Exception | None = None
    for attempt in range(DISTILL_RETRIES + 1):
        try:
            parsed = await llm.chat_structured(
                prompt,
                DistilledInspiration,
                system_prompt=DISTILL_SYSTEM,
                temperature=0.6,
                max_tokens=6000,
                **extra,
            )
            validate_distilled(parsed, cluster, min_sources)
            return parsed
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= DISTILL_RETRIES:
                break
            delay = DISTILL_BACKOFF[attempt] if attempt < len(DISTILL_BACKOFF) else DISTILL_BACKOFF[-1]
            logger.warning(
                "[inspiration] 提炼校验失败（第 %d 次重试）: %s",
                attempt + 1, type(e).__name__,
            )
            await asyncio.sleep(delay)
    assert last is not None
    raise InspirationError(f"提炼失败：{type(last).__name__}: {last}")

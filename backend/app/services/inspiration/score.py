"""需求格打分与选题：LLM 批量打分 → 综合分 → 选 3 个需求格。

W248 起没有「逐条信号」打分：信号标题/摘录不进提示词，打分对象是
`DemandCell.to_view()`（题材×爽点×受众×渠道 + 统计量）。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ...ai.base import BaseLLMProvider
from .profile import DemandCell
from .prompts import CELL_SCORE_SYSTEM, render_cell_score_prompt
from .types import CellScoreBatchResult, InspirationError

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


@dataclass(slots=True)
class ScoredCell:
    cell: DemandCell
    heat: int
    gap: int
    competition: int
    feasibility: int
    reason: str = ""

    @property
    def total(self) -> int:
        return total_score(self.heat, self.gap, self.competition, self.feasibility)


async def score_cells(
    cells: list[DemandCell],
    llm: BaseLLMProvider,
    *,
    model: str | None = None,
) -> list[ScoredCell]:
    """LLM 批量打分（每批 20 格），返回按综合分降序的 ScoredCell 列表。"""
    by_id = {c.cell_id: c for c in cells}
    scored: list[ScoredCell] = []
    for i in range(0, len(cells), BATCH_SIZE):
        batch = cells[i:i + BATCH_SIZE]
        parsed = await call_structured_with_retry(
            llm,
            render_cell_score_prompt([c.to_view() for c in batch]),
            CellScoreBatchResult,
            system_prompt=CELL_SCORE_SYSTEM,
            temperature=0.3,
            max_tokens=4000,
            model=model,
        )
        for item in parsed.items:
            cell = by_id.get(item.id)
            if cell is None:
                continue
            scored.append(ScoredCell(
                cell=cell, heat=item.heat, gap=item.gap,
                competition=item.competition, feasibility=item.feasibility,
                reason=item.reason,
            ))
    if not scored:
        raise InspirationError("本次没有可用的需求格打分结果，请检查来源与 LLM 输出")
    return sorted(scored, key=lambda s: (s.total, s.cell.count), reverse=True)


def select_cells(
    scored: list[ScoredCell],
    *,
    count: int = 3,
    exclude_genres: set[str] | None = None,
) -> list[ScoredCell]:
    """按综合分降序选格：同轮每题材、每故事引擎各 ≤1。

    `exclude_genres` 是「近 7 天已出过 ≥2 条」的题材（C4 降备选）；gap>85 的格子
    允许例外放行（人工 override 另由 pipeline 的 force 处理）。
    """
    excluded = set(exclude_genres or set())
    seen_genres: set[str] = set()
    seen_engines: set[str] = set()
    picked: list[ScoredCell] = []
    for item in scored:
        genre = item.cell.genre_major
        engine = item.cell.story_engine
        # 「其他」是标签失败/无标签时的兜底引擎，不当作一个引擎限流，
        # 否则标签批分类一失败本轮就只能出 1 条。
        engine_blocked = engine != "其他" and engine in seen_engines
        if genre in seen_genres or engine_blocked:
            continue
        if genre in excluded and item.gap <= 85:
            continue
        picked.append(item)
        seen_genres.add(genre)
        if engine != "其他":
            seen_engines.add(engine)
        if len(picked) >= count:
            break
    return picked


def total_score(heat: int, gap: int, competition: int, feasibility: int) -> int:
    """综合分：0.35*heat + 0.30*gap + 0.20*(100-competition) + 0.15*feasibility。"""
    return round(
        0.35 * int(heat)
        + 0.30 * int(gap)
        + 0.20 * (100 - int(competition))
        + 0.15 * int(feasibility)
    )

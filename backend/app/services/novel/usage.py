"""小说创作 LLM 用量与成本记账。

现有 UsageEvent 只有 calls/chars，无 token/cost；novel 单独记 NovelLlmUsage，
并累加 CreationJob.spent_cny 用于预算熔断。
"""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from ...db.session import get_session_factory
from ...db.models import CreationJob, NovelLlmUsage
from ...core.config import settings
from ...ai.base import LLMUsage


logger = logging.getLogger("novel.usage")


class NovelBudgetExceeded(RuntimeError):
    """单书预算耗尽（已置 CreationJob.status=blocked）。"""


def _parse_prices() -> dict:
    raw = getattr(settings, "NOVEL_MODEL_PRICES", "") or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _price_for(model: str) -> tuple[float, float]:
    """返回 (输入元/千token, 输出元/千token)。未配置时 (0,0)。"""
    prices = _parse_prices()
    entry = prices.get(model) or prices.get("default") or {}
    try:
        return float(entry.get("in", 0.0)), float(entry.get("out", 0.0))
    except Exception:
        return 0.0, 0.0


def cost_of(usage: LLMUsage) -> float:
    pin, pout = _price_for(usage.model)
    return (usage.tokens_in / 1000.0) * pin + (usage.tokens_out / 1000.0) * pout


async def record_usage(
    job_id: str,
    *,
    chapter_idx: int = 0,
    stage: str = "",
    usage: LLMUsage | None = None,
    estimated: bool = False,
) -> float:
    """写入一条 NovelLlmUsage 并累加 CreationJob.spent_cny；返回本次成本（元）。"""
    if usage is None:
        return 0.0
    cost = cost_of(usage)
    factory = get_session_factory()

    async def _write_once() -> None:
        async with factory() as s:
            s.add(NovelLlmUsage(
                job_id=job_id,
                chapter_idx=int(chapter_idx or 0),
                stage=stage or "",
                model=usage.model or "",
                tokens_in=int(usage.tokens_in or 0),
                tokens_out=int(usage.tokens_out or 0),
                cost_cny=cost,
                estimated=bool(estimated or usage.estimated),
            ))
            job = await s.get(CreationJob, job_id)
            if job is not None:
                job.spent_cny = float(job.spent_cny or 0.0) + cost
            await s.commit()

    # SQLite 并发写入偶发 locked；记账不能因为瞬时锁把整章写作打断。
    for attempt in range(5):
        try:
            await _write_once()
            return cost
        except OperationalError as e:
            if "database is locked" not in str(e).lower() or attempt == 4:
                raise
            await asyncio.sleep(0.2 * (2 ** attempt))
    return cost


async def check_budget(job_id: str) -> None:
    """超预算 → 置 blocked 并抛 NovelBudgetExceeded。budget<=0 表示不限制。"""
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job is None:
            return
        budget = float(job.budget_cny or 0.0)
        spent = float(job.spent_cny or 0.0)
        if budget > 0 and spent > budget:
            job.status = "blocked"
            job.error = f"预算熔断：spent={spent:.4f} > budget={budget:.2f}"
            await s.commit()
            logger.warning(f"[novel] budget blocked job={job_id[:8]} spent={spent:.4f} budget={budget:.2f}")
            raise NovelBudgetExceeded(job.error)

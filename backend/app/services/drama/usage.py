"""漫剧成本账本与预算熔断（§8.5）。"""
from __future__ import annotations

import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import DramaProject, DramaUsage

logger = logging.getLogger(__name__)


class DramaBudgetExceeded(RuntimeError):
    """项目预算用尽（spent_cny >= budget_cny）。"""


def model_prices() -> dict:
    try:
        prices = json.loads(settings.DRAMA_MODEL_PRICES or "{}")
    except (TypeError, ValueError):
        return {}
    return prices if isinstance(prices, dict) else {}


def estimate_cost(kind: str, chars: int, calls: int = 1) -> float:
    """按 DRAMA_MODEL_PRICES 单价估算成本（元）。缺单价按 0 估。"""
    prices = model_prices()
    if kind == "llm":
        # chars 取 token 量纲近似：入+出合并，用 in 价估算
        return round(chars / 1000.0 * float(prices.get("llm_per_1k_tokens_in", 0) or 0), 6)
    if kind == "image":
        return round(calls * float(prices.get("image_per_call", 0) or 0), 6)
    if kind == "tts":
        return round(chars / 1000.0 * float(prices.get("tts_per_1k_chars", 0) or 0), 6)
    if kind == "video":
        return round(chars * float(prices.get("video_per_sec", 0) or 0), 6)
    return 0.0


async def record_usage(
    session: AsyncSession,
    *,
    drama_id: str,
    episode_id: str | None,
    stage: str,
    model: str,
    kind: str,
    calls: int = 1,
    chars: int = 0,
    cost_cny: float = 0.0,
    owner_user_id: int | None = None,
    estimated: bool = True,
) -> None:
    """写一条 drama_usage 明细并同事务累加 drama_projects.spent_cny（调用方负责 commit）。"""
    session.add(DramaUsage(
        owner_user_id=owner_user_id,
        drama_id=drama_id,
        episode_id=episode_id,
        stage=stage,
        model=model or "",
        kind=kind,
        calls=int(calls),
        chars=int(chars),
        cost_cny=float(cost_cny),
        estimated=bool(estimated),
    ))
    project = await session.get(DramaProject, drama_id)
    if project is not None:
        project.spent_cny = round(float(project.spent_cny or 0.0) + float(cost_cny), 6)


async def check_budget(session: AsyncSession, drama_id: str) -> None:
    """预算熔断检查：spent_cny >= budget_cny → raise DramaBudgetExceeded。"""
    project = await session.get(DramaProject, drama_id)
    if project is None:
        return
    budget = float(project.budget_cny or 0.0)
    spent = float(project.spent_cny or 0.0)
    if budget > 0 and spent >= budget:
        raise DramaBudgetExceeded(
            f"本项目预算已用尽（已花费 ¥{spent:.2f} / ¥{budget:.2f}），请调大预算后解除"
        )

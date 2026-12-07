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


def _by_model_price(prices: dict, table_key: str, model: str | None) -> float | None:
    """按 model id 精确匹配 `*_by_model` 覆盖表；没命中/表不合法返回 None。"""
    table = prices.get(table_key)
    if not isinstance(table, dict) or not model:
        return None
    if model not in table:
        return None
    try:
        return float(table[model])
    except (TypeError, ValueError):
        return None


def estimate_cost(kind: str, chars: int, calls: int = 1, model: str | None = None) -> float:
    """按 DRAMA_MODEL_PRICES 单价估算成本（元）。缺单价按 0 估。

    图片/视频支持按模型覆盖：先查 `image_per_call_by_model` / `video_per_sec_by_model`
    里 model id 的精确匹配，未命中再回退全局 `image_per_call` / `video_per_sec`。
    不同模型差价很大（MAGI-2 畅用期 0 元/秒、Seedance 1.3 元/秒），一刀切会算错账。
    """
    prices = model_prices()
    if kind == "llm":
        # chars 取 token 量纲近似：入+出合并，用 in 价估算
        return round(chars / 1000.0 * float(prices.get("llm_per_1k_tokens_in", 0) or 0), 6)
    if kind == "image":
        per_call = _by_model_price(prices, "image_per_call_by_model", model)
        if per_call is None:
            per_call = float(prices.get("image_per_call", 0) or 0)
        return round(calls * per_call, 6)
    if kind == "tts":
        return round(chars / 1000.0 * float(prices.get("tts_per_1k_chars", 0) or 0), 6)
    if kind == "video":
        per_sec = _by_model_price(prices, "video_per_sec_by_model", model)
        if per_sec is None:
            per_sec = float(prices.get("video_per_sec", 0) or 0)
        return round(chars * per_sec, 6)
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

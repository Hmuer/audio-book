"""漫剧成本账本与预算熔断（§8.5）。

W150 起分两套口径：
- **CNY 口径**：非 LibTV 通道按 `DRAMA_MODEL_PRICES` 的元/秒、元/张估算，
  写 `drama_usage.cost_cny` 并累加 `drama_projects.spent_cny`；
- **积分口径**：LibTV 消耗站内积分，按 `*_credits_*_by_model` 单价写
  `drama_usage.credits`。汇率（`LIBTV_CREDIT_CNY`）未知时 CNY 记 0 并置
  `cny_unknown=1`，绝不把「未知」伪装成「免费」；价格缺失时 credits 写 NULL
  并记 warning。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import DramaProject, DramaUsage

logger = logging.getLogger(__name__)


class DramaBudgetExceeded(RuntimeError):
    """项目预算用尽（CNY 或积分）。"""


#: 价格表里「按积分计价」的表名：LibTV 不走 CNY 全局单价，避免误回落到 1.3 元/秒。
_CREDIT_TABLE_BY_KIND = {
    "video": "video_credits_per_sec_by_model",
    "image": "image_credits_per_call_by_model",
}

#: 生产 app_settings 里的旧价格表可能没有积分键（W150 之前保存过 DRAMA_MODEL_PRICES）。
#: 缺整个键时用内置默认兜底；显式写 `"video_credits_per_sec_by_model": {}` 可关闭兜底。
#: 7.2 积分/秒来自 W148 口径，仍是估算，校准后改设置页价格表即可（有单测锁定与
#: config.DRAMA_MODEL_PRICES 默认值一致）。
_DEFAULT_CREDIT_PRICES: dict[str, dict[str, float]] = {
    "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    "image_credits_per_call_by_model": {},
}

_ZERO_PRICE_WARNED: set[str] = set()
_MISSING_CREDIT_WARNED: set[str] = set()
_FALLBACK_WARNED: set[str] = set()


@dataclass(frozen=True)
class MediaCost:
    """一次媒体生成的成本估算结果。

    - `credits`：LibTV 积分消耗；None = 单价缺失，未知（绝不写 0 冒充）；
    - `cost_cny`：估算人民币；LibTV 且汇率未知时为 0；
    - `cny_unknown`：True = 这次生成的 CNY 未知（不要当成免费）。
    """

    cost_cny: float
    credits: float | None = None
    cny_unknown: bool = False


def model_prices() -> dict:
    try:
        prices = json.loads(settings.DRAMA_MODEL_PRICES or "{}")
    except (TypeError, ValueError):
        return {}
    return prices if isinstance(prices, dict) else {}


def prices_with_defaults() -> dict:
    """价格表 + 积分键兜底（只补「整个键缺失」的情况，显式空表不覆盖）。"""
    prices = model_prices()
    for table_name, defaults in _DEFAULT_CREDIT_PRICES.items():
        if table_name in prices:
            continue
        prices[table_name] = dict(defaults)
        if table_name not in _FALLBACK_WARNED:
            _FALLBACK_WARNED.add(table_name)
            logger.warning(
                "[drama] 价格表缺少 %s，使用内置默认（估算价，待校准）：%s",
                table_name, defaults,
            )
    return prices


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


def credit_unit_price(kind: str, key: str | None) -> float | None:
    """查积分单价（元/秒 或 积分/张）；缺表/缺键/值非法一律返回 None。"""
    table_name = _CREDIT_TABLE_BY_KIND.get(kind)
    if table_name is None or not key:
        return None
    table = prices_with_defaults().get(table_name)
    if not isinstance(table, dict):
        return None
    if key not in table:
        return None
    try:
        return float(table[key])
    except (TypeError, ValueError):
        return None


def credit_cny_rate() -> float:
    """积分→人民币汇率（元/积分）。<=0 表示未知（默认）。"""
    try:
        rate = float(getattr(settings, "LIBTV_CREDIT_CNY", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return rate if rate > 0 else 0.0


def credit_budget_cap() -> float:
    """项目积分预算上限（0 或负 = 未启用）。"""
    try:
        cap = float(getattr(settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return cap if cap > 0 else 0.0


def _warn_zero_price(kind: str, model: str | None) -> None:
    key = f"{kind}:{model or ''}"
    if key in _ZERO_PRICE_WARNED:
        return
    _ZERO_PRICE_WARNED.add(key)
    logger.warning(
        "[drama] 单价表里 %s 的 %s 单价为 0，可能是已过期的畅用期价；"
        "账本会低估实际支出，预算熔断也可能不触发",
        kind, model or "(全局)",
    )


def _warn_missing_credit(kind: str, key: str) -> None:
    tag = f"{kind}:{key}"
    if tag in _MISSING_CREDIT_WARNED:
        return
    _MISSING_CREDIT_WARNED.add(tag)
    logger.warning(
        "[drama] 缺少积分单价 %s/%s：credits 记 NULL（未知），CNY 记 0 且标 cny_unknown",
        kind, key,
    )


def estimate_cost(kind: str, chars: int, calls: int = 1, model: str | None = None) -> float:
    """按 DRAMA_MODEL_PRICES 单价估算成本（元）。缺单价按 0 估。

    图片/视频支持按模型覆盖：先查 `image_per_call_by_model` / `video_per_sec_by_model`
    里 model id 的精确匹配，未命中再回退全局 `image_per_call` / `video_per_sec`。
    不同模型差价很大（Seedance 1.3 元/秒、Wan-2.7 0.72 元/秒），一刀切会算错账。

    注意：**LibTV 通道不要走这里**（它按积分计价），请用 `estimate_generation_cost`；
    否则会回落到全局 `video_per_sec`，把「积分消耗」错写成高额人民币。
    """
    prices = model_prices()
    if kind == "llm":
        # chars 取 token 量纲近似：入+出合并，用 in 价估算
        return round(chars / 1000.0 * float(prices.get("llm_per_1k_tokens_in", 0) or 0), 6)
    if kind == "image":
        per_call = _by_model_price(prices, "image_per_call_by_model", model)
        if per_call is None:
            per_call = float(prices.get("image_per_call", 0) or 0)
        if per_call == 0 and calls > 0:
            _warn_zero_price("image", model)
        return round(calls * per_call, 6)
    if kind == "tts":
        return round(chars / 1000.0 * float(prices.get("tts_per_1k_chars", 0) or 0), 6)
    if kind == "video":
        per_sec = _by_model_price(prices, "video_per_sec_by_model", model)
        if per_sec is None:
            per_sec = float(prices.get("video_per_sec", 0) or 0)
        if per_sec == 0 and chars > 0:
            _warn_zero_price("video", model)
        return round(chars * per_sec, 6)
    return 0.0


def estimate_generation_cost(
    kind: str,
    model: str,
    *,
    provider: str = "",
    seconds: int = 0,
    calls: int = 1,
    credit_key: str | None = None,
) -> MediaCost:
    """视频/图片生成的统一计费入口（三个调用点共用，W150）。

    - LibTV：按积分单价算 `credits`，汇率已知才折算 CNY；价格缺失 → credits=None；
    - 其他通道：沿用 CNY 单价表，不回落到任何积分/汇率逻辑。
    """
    provider_name = str(provider or "").strip().lower()
    is_libtv = provider_name == "libtv" or str(model or "").startswith("libtv:")
    if not is_libtv:
        if kind == "video":
            cost = estimate_cost("video", chars=seconds, calls=calls, model=model)
        elif kind == "image":
            cost = estimate_cost("image", chars=0, calls=calls, model=model)
        else:
            cost = estimate_cost(kind, chars=seconds, calls=calls, model=model)
        return MediaCost(cost_cny=round(float(cost or 0.0), 6))

    quantity = max(0, int(seconds if kind == "video" else calls))
    key = str(credit_key or model or "")
    per_unit = credit_unit_price(kind, key)
    if per_unit is None:
        _warn_missing_credit(kind, key or "(空)")
        return MediaCost(cost_cny=0.0, credits=None, cny_unknown=True)
    credits = round(quantity * float(per_unit), 6)
    rate = credit_cny_rate()
    if rate <= 0:
        return MediaCost(cost_cny=0.0, credits=credits, cny_unknown=True)
    return MediaCost(cost_cny=round(credits * rate, 6), credits=credits, cny_unknown=False)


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
    credits: float | None = None,
    cny_unknown: bool = False,
    owner_user_id: int | None = None,
    estimated: bool = True,
) -> None:
    """写一条 drama_usage 明细并同事务累加 drama_projects.spent_cny（调用方负责 commit）。

    `credits` 只记 LibTV 积分；`cny_unknown=True` 表示这次生成的 CNY 未知，
    调用方/页面不得把它当免费。
    """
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
        credits=None if credits is None else float(credits),
        cny_unknown=bool(cny_unknown),
        estimated=bool(estimated),
    ))
    project = await session.get(DramaProject, drama_id)
    if project is not None:
        project.spent_cny = round(float(project.spent_cny or 0.0) + float(cost_cny), 6)


async def _spent_credits(session: AsyncSession, drama_id: str) -> float:
    """项目累计积分（credits 为 NULL 的行不计入；旧行不回填，自然忽略）。"""
    total = await session.scalar(
        select(func.coalesce(func.sum(DramaUsage.credits), 0.0)).where(
            DramaUsage.drama_id == drama_id,
        )
    )
    try:
        return float(total or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def check_budget(session: AsyncSession, drama_id: str) -> None:
    """预算熔断检查：CNY 预算与积分预算分别判定。

    - `drama_projects.budget_cny` > 0 且 spent_cny 达到上限 → 拦；
    - `DRAMA_BUDGET_CREDITS_PER_PROJECT` > 0 且项目累计积分达到上限 → 拦。
      这是 LibTV 项目的保护线：汇率未知时 CNY 账本看不到积分消耗，必须靠它。
    """
    project = await session.get(DramaProject, drama_id)
    if project is None:
        return
    budget = float(project.budget_cny or 0.0)
    spent = float(project.spent_cny or 0.0)
    if budget > 0 and spent >= budget:
        raise DramaBudgetExceeded(
            f"本项目预算已用尽（已花费 ¥{spent:.2f} / ¥{budget:.2f}），请调大预算后解除"
        )
    credit_cap = credit_budget_cap()
    if credit_cap > 0:
        spent_credits = await _spent_credits(session, drama_id)
        if spent_credits >= credit_cap:
            raise DramaBudgetExceeded(
                f"本项目积分预算已用尽（已消耗 {spent_credits:.2f} / "
                f"{credit_cap:.2f} 积分），请调大 DRAMA_BUDGET_CREDITS_PER_PROJECT 后解除"
            )
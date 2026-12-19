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
from datetime import UTC, datetime
from pathlib import Path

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
    # W377：LibTV 镜头语言（GVLM/CVLM）是纯文本节点，按次扣积分。
    # 默认值来自 2026-12-19 账单反推（GVLM 3.1 142 次≈4254 → 30/次；CVLM 5.5 3 次≈440 → 146.67/次），
    # 仅作 taskInfo.credits 缺失时的估算兜底，标 estimated；实测校准后在价格表覆盖。
    "shot_language_credits_per_call_by_model": {
        "libtv:GVLM 3.1": 30.0,
        "libtv:CVLM 5.5": 146.67,
    },
}

_ZERO_PRICE_WARNED: set[str] = set()
_MISSING_CREDIT_WARNED: set[str] = set()
_FALLBACK_WARNED: set[str] = set()


class DramaCostUnknownError(RuntimeError):
    """媒体生成单价缺失且不允许估算：拒绝生成（fail-closed），不能把未知消耗记成 0/NULL。"""


@dataclass(frozen=True)
class CostOverride:
    """人工估算覆盖（W172）：单价缺失时唯一允许的记账方式，必须可审计。

    - `credits`：本次每张/每条的估算积分（>0）；
    - `reason`：为什么用这个估算值（写进审计，必填）；
    - `actor`：谁给的（settings 表示来自设置项；调用方可传操作人）。
    """

    credits: float
    reason: str
    actor: str = ""


@dataclass(frozen=True)
class MediaCost:
    """一次媒体生成的成本估算结果。

    - `credits`：LibTV 积分消耗；None = 单价缺失，未知（绝不写 0 冒充）；
    - `cost_cny`：估算人民币；LibTV 且汇率未知时为 0；
    - `cny_unknown`：True = 这次生成的 CNY 未知（不要当成免费）；
    - `estimated`：True = 价格来自估算（内置兜底价 / override），**不计入积分熔断**；
      False = 价格来自显式配置的积分价格表（视为已知价）；
    - `override_used` / `override_reason`：本次是否用了 override、为什么。
    """

    cost_cny: float
    credits: float | None = None
    cny_unknown: bool = False
    estimated: bool = False
    override_used: bool = False
    override_reason: str = ""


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


def credit_price_components(
    kind: str, key: str | None,
) -> tuple[float | None, float, bool]:
    """返回 `(基础积分, 每张参考图加价积分, 是否显式配置)`（W221）。

    图片价格表同一键支持两种写法（向后兼容）：

    - **旧格式（数字）**：每张固定 N 积分，忽略参考图张数；
    - **新格式（对象）**：`{"base": 6, "per_ref_image": 1}` →
      每张积分 = base + per_ref_image × 本次实际参考图张数。

    显式 = 用户价格表里真的存在该键；内置兜底价（`_DEFAULT_CREDIT_PRICES`）与
    值非法的条目一律 `explicit=False`（估算，不计入熔断）。视频只用基础价。
    """
    table_name = _CREDIT_TABLE_BY_KIND.get(kind)
    if table_name is None or not key:
        return None, 0.0, False
    raw_table = model_prices().get(table_name)
    explicit = isinstance(raw_table, dict) and key in raw_table
    table = prices_with_defaults().get(table_name)
    if not isinstance(table, dict) or key not in table:
        return None, 0.0, False
    raw = table[key]
    if isinstance(raw, dict):
        try:
            base = float(raw.get("base"))
        except (TypeError, ValueError):
            return None, 0.0, False
        try:
            per_ref = float(raw.get("per_ref_image", 0) or 0)
        except (TypeError, ValueError):
            per_ref = 0.0
        return base, max(0.0, per_ref), bool(explicit)
    try:
        return float(raw), 0.0, bool(explicit)
    except (TypeError, ValueError):
        return None, 0.0, False


def credit_price_source(kind: str, key: str | None) -> tuple[float | None, bool]:
    """兼容旧调用：返回 (基础积分单价, 是否显式配置)。"""
    base, _per_ref, explicit = credit_price_components(kind, key)
    return base, explicit


def credit_unit_price(kind: str, key: str | None) -> float | None:
    """查积分单价（元/秒 或 积分/张）；缺表/缺键/值非法一律返回 None。"""
    return credit_price_source(kind, key)[0]


def image_cost_override() -> CostOverride | None:
    """设置项里的图片估算覆盖（未配置返回 None）。

    W172 定案：图片积分价缺失时只允许「单张 + override」，并且必须留审计。
    """
    try:
        per_call = float(getattr(settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if per_call <= 0:
        return None
    reason = str(getattr(settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "") or "").strip()
    return CostOverride(credits=per_call, reason=reason or "(未填写原因)", actor="settings")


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


def image_billing_key(image_provider) -> tuple[str, str]:
    """从图片 provider 实例解析 (计费模型 key, provider 名)。

    LibTV 的模型名与价格表键一致（`libtv:<modelName>`），三个调用点共用这一处，
    避免「预检」和「记账」各算一套导致键不一致。
    """
    model = str(getattr(image_provider, "model", "") or "") or "image"
    provider = str(getattr(image_provider, "provider", "") or "")
    if provider == "libtv":
        model = f"libtv:{model}"
    return model, provider


def assert_image_cost_known(
    image_provider,
    *,
    calls: int = 1,
    ref_images: int = 0,
    override: CostOverride | None = None,
) -> MediaCost:
    """出图前的成本预检（W172）：单价缺失/多张无法记账时**在生成前**抛出。

    这是 `shots.py` 生成前的唯一挂点；与记账入口共用同一套判定，避免
    「先花钱出图、再在记账处抛异常」。
    """
    model, provider = image_billing_key(image_provider)
    return estimate_generation_cost(
        "image", model, provider=provider, calls=calls,
        ref_images=ref_images, override=override,
    )


def estimate_generation_cost(
    kind: str,
    model: str,
    *,
    provider: str = "",
    seconds: int = 0,
    calls: int = 1,
    ref_images: int = 0,
    credit_key: str | None = None,
    override: CostOverride | None = None,
) -> MediaCost:
    """视频/图片生成的统一计费入口（三个调用点共用，W150 / W172）。

    - LibTV：按积分单价算 `credits`，汇率已知才折算 CNY；
    - 其他通道：沿用 CNY 单价表，不回落到任何积分/汇率逻辑；
    - **积分单价缺失（W172）**：图片多张直接拒绝（fail-closed），图片单张必须显式
      `override`（或设置 `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL`），视频仍记 NULL 并标
      `estimated=True`；估算价不参与积分熔断。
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
        # CNY 口径：价格来自单价表（元/秒、元/张），与积分熔断无关。
        return MediaCost(cost_cny=round(float(cost or 0.0), 6), estimated=False)

    quantity = max(0, int(seconds if kind == "video" else calls))
    key = str(credit_key or model or "")
    base, per_ref, explicit = credit_price_components(kind, key)
    if base is None:
        return _cost_without_price(kind=kind, model=model, key=key, calls=calls,
                                   quantity=quantity, override=override)
    # W221：图片 = 基础价 + 每张参考图加价 × **本次实际发出的张数**（视频不受影响）
    ref_count = max(0, int(ref_images or 0)) if kind == "image" else 0
    per_unit = float(base) + float(per_ref) * ref_count
    credits = round(quantity * per_unit, 6)
    rate = credit_cny_rate()
    # W172：只有显式价格表里的单价才算「已知价」；内置兜底 7.2 仍是估算。
    return MediaCost(
        cost_cny=round(credits * rate, 6) if rate > 0 else 0.0,
        credits=credits,
        cny_unknown=rate <= 0,
        estimated=not explicit,
    )


def _cost_without_price(*, kind: str, model: str, key: str, calls: int,
                        quantity: int, override: CostOverride | None) -> MediaCost:
    """积分单价缺失时的处置（W172 fail-closed）。

    - 图片：calls>1 直接拒绝；calls==1 必须显式 override（估算值 + 原因），否则拒绝；
    - 视频：维持「记 NULL + 标未知」，但标 `estimated=True`（不计入熔断）。
    """
    _warn_missing_credit(kind, key or "(空)")
    ov = override or (image_cost_override() if kind == "image" else None)
    if kind == "image":
        if calls > 1:
            raise DramaCostUnknownError(
                f"图片积分单价缺失（{key}）：本次一次生成 {calls} 张无法记账，已拒绝（fail-closed）。"
                "请先在价格表 image_credits_per_call_by_model 补单价；多张生成不接受 override 估算。"
            )
        if ov is None:
            raise DramaCostUnknownError(
                f"图片积分单价缺失（{key}）：单张生成必须显式提供 override（估算值 + 原因）才允许继续，"
                "否则拒绝——不能把未知消耗记成 0/NULL。"
                "补价格表 image_credits_per_call_by_model，或设置 "
                "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL 与 DRAMA_IMAGE_CREDITS_OVERRIDE_REASON。"
            )
        credits = round(max(0, calls) * float(ov.credits), 6)
        rate = credit_cny_rate()
        return MediaCost(
            cost_cny=round(credits * rate, 6) if rate > 0 else 0.0,
            credits=credits,
            cny_unknown=rate <= 0,
            estimated=True,
            override_used=True,
            override_reason=f"{ov.actor or 'unknown'}: {ov.reason}",
        )
    return MediaCost(cost_cny=0.0, credits=None, cny_unknown=True, estimated=True)


def _write_cost_audit(record: dict) -> None:
    """写 override 审计（W172）：结构化 warning 日志 + 项目内 JSONL 落盘。

    「谁、何时、为什么、估算值」四项齐全；落盘失败只 warning，不影响记账主流程。
    """
    line = json.dumps(record, ensure_ascii=False, default=str)
    logger.warning("[drama][cost-audit] %s", line)
    try:
        path = Path(settings.DATA_DIR) / "drama" / str(record.get("drama_id") or "") / "cost_audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        logger.warning("[drama][cost-audit] 审计落盘失败: %s: %s", type(e).__name__, e)


# =============================================================================
# W193：生成三态（是否真实消耗）与退款判定
#
# 与 `estimated`（价格准不准）互相独立：estimated 管「单价来源可信度」，
# status 管「这次生成到底扣没扣积分」。
#   succeeded        成功出片/出图（产物可下载）→ 按实际积分记账
#   upstream_failed  LibTV 任务失败/产物为空 → 平台自动退积分，credits 记 0
#   quality_rejected 产物成功但本地质检不合格 → 照常计费，算作一次重试
# =============================================================================
GENERATION_SUCCEEDED = "succeeded"
GENERATION_UPSTREAM_FAILED = "upstream_failed"
GENERATION_QUALITY_REJECTED = "quality_rejected"
GENERATION_STATUSES = (
    GENERATION_SUCCEEDED, GENERATION_UPSTREAM_FAILED, GENERATION_QUALITY_REJECTED,
)

#: 任务终态里视作「上游失败」的取值（LibTV CLI/轮询可能出现的写法）。
_UPSTREAM_FAILED_STATES = frozenset(
    {"failed", "error", "cancelled", "canceled", "timeout", "timedout", "gone"}
)


def classify_generation_outcome(
    *,
    output_ok: bool,
    upstream_status: str | None = None,
    quality_ok: bool | None = None,
) -> str:
    """唯一判定入口（W193）：把「任务终态 + 产物是否可用 + 本地质检」归一成三态。

    口径（用户已定）：
    - 以 LibTV 任务终态为准：**有产物且下载成功 = 成功**；任务失败/产物为空 = 上游失败；
    - `quality_ok is False` 才判质检不合格（`None` = 本次未做质检，不影响判定）。
    """
    if not output_ok:
        return GENERATION_UPSTREAM_FAILED
    if str(upstream_status or "").strip().lower() in _UPSTREAM_FAILED_STATES:
        return GENERATION_UPSTREAM_FAILED
    if quality_ok is False:
        return GENERATION_QUALITY_REJECTED
    return GENERATION_SUCCEEDED


@dataclass(frozen=True)
class GenerationSettlement:
    """三态定案后的记账金额（credits=0 表示不计消耗）。"""

    status: str
    credits: float | None
    refunded_credits: float | None
    reason: str | None
    #: W207：退款证据是否已被上游终态确认（not_applicable / terminal_confirmed / amount_unknown）
    refund_state: str = "not_applicable"


def settle_generation_cost(
    *,
    status: str,
    bill: MediaCost | None = None,
    would_be_credits: float | None = None,
    reason: str = "",
) -> GenerationSettlement:
    """按三态决定写多少积分、是否记退款（纯函数，集中在一处）。

    退款**不依赖 LibTV 回执字段**（CLI/轮询回执里没有退款字段可用）：上游失败时
    平台按任务失败自动退积分，我们按「本该消耗的积分」记 `refunded_credits` 作为
    对账证据，`credits` 记 0；退款额未知（单价本身缺失）时 `refunded_credits=None`。
    """
    if status not in GENERATION_STATUSES:
        raise ValueError(f"未知生成状态: {status!r}")
    expected = bill.credits if bill is not None else would_be_credits
    if status == GENERATION_UPSTREAM_FAILED:
        return GenerationSettlement(
            status=status, credits=0.0, refunded_credits=expected,
            reason=reason or "上游失败（LibTV 未出结果），平台自动退积分，本次不计消耗",
        )
    if status == GENERATION_QUALITY_REJECTED:
        return GenerationSettlement(
            status=status, credits=expected, refunded_credits=None,
            reason=reason or "本地质检不合格：照常计费，计入重试",
        )
    return GenerationSettlement(
        status=status, credits=expected, refunded_credits=None, reason=reason or None,
    )


def _refund_evidence(
    status: str, bill: MediaCost | None, model: str, terminal: bool,
) -> tuple[str, float | None]:
    """W207（契约 §C.4）：把「退款是否已被上游终态确认」显式记下来。

    只对 LibTV 通道成立——平台按任务失败自动退积分，CLI/轮询回执里没有退款字段，
    所以只能用「任务终态」当依据；`terminal=False`（提交/下载等本地失败，或轮询超时
    这类我们单方面放弃）不写退款，避免把「估算应退」说成「平台已退」。

    返回 `(refund_state, refunded_credits)`；非上游失败一律 `not_applicable`。
    """
    if status != GENERATION_UPSTREAM_FAILED:
        return "not_applicable", None
    if not terminal or not str(model or "").lower().startswith("libtv:"):
        return "not_applicable", None
    expected = bill.credits if bill is not None else None
    if expected is None:
        return "amount_unknown", None
    return "terminal_confirmed", float(expected)


async def record_generation_usage(
    session: AsyncSession,
    *,
    drama_id: str,
    episode_id: str | None,
    stage: str,
    kind: str,
    model: str,
    bill: MediaCost | None,
    output_ok: bool,
    upstream_status: str | None = None,
    quality_ok: bool | None = None,
    attempt: int = 1,
    owner_user_id: int | None = None,
    calls: int = 1,
    chars: int = 0,
    reason: str = "",
    object_type: str | None = None,
    object_id: str | None = None,
    terminal: bool = True,
) -> GenerationSettlement:
    """一次性完成「判定三态 → 结算积分 → 写账本」，供 media 调用点直接复用。

    这是 call site 唯一需要调用的函数：判定口径不会散落回各个阶段代码里。

    W207：补 `object_type/object_id`（按对象追溯 attempt 与对账）与 `terminal`
    （上游终态是否已确认；只有确认过才写退款证据，见 `_refund_evidence`）。
    """
    status = classify_generation_outcome(
        output_ok=output_ok, upstream_status=upstream_status, quality_ok=quality_ok,
    )
    settlement = settle_generation_cost(status=status, bill=bill, reason=reason)
    refund_state, refunded = _refund_evidence(status, bill, model, terminal)
    common = dict(
        drama_id=drama_id, episode_id=episode_id, stage=stage, model=model, kind=kind,
        calls=calls, chars=chars, owner_user_id=owner_user_id,
        status=settlement.status, attempt=max(1, int(attempt)),
        reason=settlement.reason, refunded_credits=refunded,
        refund_state=refund_state, object_type=object_type,
        object_id=(str(object_id) if object_id is not None else None),
    )
    if settlement.status == GENERATION_UPSTREAM_FAILED:
        # 上游失败：确定没有消耗，CNY=0 是已知事实（不是「未知」），credits 记 0。
        await record_usage(
            session, cost_cny=0.0, credits=0.0, cny_unknown=False,
            estimated=(bill.estimated if bill is not None else True), **common,
        )
    else:
        await record_usage(session, bill=bill, **common)
    return GenerationSettlement(
        status=settlement.status, credits=settlement.credits,
        refunded_credits=refunded, reason=settlement.reason,
        refund_state=refund_state,
    )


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
    bill: MediaCost | None = None,
    status: str = GENERATION_SUCCEEDED,
    attempt: int = 1,
    reason: str | None = None,
    refunded_credits: float | None = None,
    refund_state: str = "not_applicable",
    object_type: str | None = None,
    object_id: str | None = None,
) -> None:
    """写一条 drama_usage 明细并同事务累加 drama_projects.spent_cny（调用方负责 commit）。

    `credits` 只记 LibTV 积分；`cny_unknown=True` 表示这次生成的 CNY 未知，
    调用方/页面不得把它当免费。

    W172：传 `bill` 时，`cost_cny/credits/cny_unknown/estimated` 一律以 bill 为准
    （estimated=False 才计入积分熔断）；bill 用了 override 则写审计记录。

    W193：`status/attempt/reason/refunded_credits` 记录生成三态；一般调用
    `record_generation_usage()`（判定 + 结算 + 记账一次完成），不要手算 credits。
    """
    if bill is not None:
        cost_cny = bill.cost_cny
        credits = bill.credits
        cny_unknown = bill.cny_unknown
        estimated = bill.estimated
        if bill.override_used:
            _write_cost_audit({
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "drama_id": drama_id,
                "episode_id": episode_id,
                "stage": stage,
                "kind": kind,
                "model": model,
                "calls": int(calls),
                "credits_estimate": credits,
                "reason": bill.override_reason,
                "owner_user_id": owner_user_id,
            })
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
        status=str(status or GENERATION_SUCCEEDED),
        attempt=max(1, int(attempt or 1)),
        reason=(str(reason)[:256] if reason else None),
        refunded_credits=(None if refunded_credits is None else float(refunded_credits)),
        refund_state=str(refund_state or "not_applicable"),
        object_type=(str(object_type)[:16] if object_type else None),
        object_id=(str(object_id)[:64] if object_id else None),
    ))
    project = await session.get(DramaProject, drama_id)
    if project is not None:
        project.spent_cny = round(float(project.spent_cny or 0.0) + float(cost_cny), 6)


async def _spent_credits(session: AsyncSession, drama_id: str) -> float:
    """项目累计积分（已计入熔断的口径）。

    W172：只统计 `estimated=False`（价格来自显式价格表）的行。
    - `credits IS NULL`（单价缺失）由 SUM 自然忽略；
    - 估算价（内置兜底 7.2、override 估算）**不进熔断判断**，否则一个估算数就能
      提前拦死项目或让预算看起来已用尽；
    - 历史行（W150 全部 estimated=True）不回填，因此也不计入——这是刻意取舍。
    """
    total = await session.scalar(
        select(func.coalesce(func.sum(DramaUsage.credits), 0.0)).where(
            DramaUsage.drama_id == drama_id,
            DramaUsage.estimated.is_(False),
            DramaUsage.status != GENERATION_UPSTREAM_FAILED,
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
"""W207（契约 §C / §F.2 P3）：媒体生成三态记账的唯一调用层。

三个付费媒体调用点（分镜图 `shots.py`、定妆图 `assets.py`、视频 `video.py`）统一
调 `record_media_generation()`，由它：

1. 按**对象**算本次是该对象第几次生成（`attempt`，同 `(drama_id, object_type,
   object_id, kind)` 现有最大 attempt + 1）——判定与金额仍走 `usage.py` 的
   `classify_generation_outcome / settle_generation_cost`，这里只做「对象维度」的
   编排，不重复实现三态口径；
2. 用 `(object_type, object_id, kind, attempt)` 做幂等：同一次生成被重复记录
   （例如续跑、重入）不会写第二行；
3. 落 `object_type/object_id/refund_state`，供候选表（P4）与按镜对账复用。

注意：`attempt` 只由本模块计算一次，调用点必须把**同一个 attempt** 同时用于成功
与失败记账；否则同一次生成会变成两行不同 attempt。
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import DramaUsage
from .usage import (
    GENERATION_UPSTREAM_FAILED,
    GenerationSettlement,
    MediaCost,
    record_generation_usage,
)

logger = logging.getLogger(__name__)

#: 可追溯的生成对象类型（契约 §C.2）；与 P4 候选表的挂接维度一致。
OBJECT_TYPES = ("shot", "asset_state", "episode", "project")


def normalize_object_id(object_id) -> str:
    """对象主键统一成字符串（DB 列 VARCHAR(64)），None 转空串。"""
    return "" if object_id is None else str(object_id)


async def next_attempt(
    session: AsyncSession, *, drama_id: str, object_type: str, object_id: str, kind: str,
) -> int:
    """同对象同 kind 的下一次生成序号（≥1）。

    读 `drama_usage` 里带 object 维度的历史行；升级前的旧行 `object_type` 为
    NULL，本就无法按对象归属，因此不参与计算（契约 §C.2「旧行不回填」）。
    """
    if object_type not in OBJECT_TYPES:
        raise ValueError(f"未知 object_type: {object_type!r}")
    current = await session.scalar(
        select(DramaUsage.attempt).where(
            DramaUsage.drama_id == drama_id,
            DramaUsage.object_type == object_type,
            DramaUsage.object_id == normalize_object_id(object_id),
            DramaUsage.kind == kind,
        ).order_by(DramaUsage.attempt.desc()).limit(1)
    )
    return int(current or 0) + 1


def settlement_from_row(row: DramaUsage) -> GenerationSettlement:
    """把已落库的行还原成结算对象（幂等命中时返回，不重复写库）。"""
    return GenerationSettlement(
        status=str(row.status or "succeeded"),
        credits=(None if row.credits is None else float(row.credits)),
        refunded_credits=(
            None if row.refunded_credits is None else float(row.refunded_credits)
        ),
        reason=row.reason,
        refund_state=str(row.refund_state or "not_applicable"),
    )


async def record_media_generation(
    session: AsyncSession,
    *,
    drama_id: str,
    episode_id: str | None,
    stage: str,
    kind: str,
    model: str,
    bill: MediaCost | None,
    object_type: str,
    object_id: str | int,
    output_ok: bool,
    upstream_status: str | None = None,
    quality_ok: bool | None = None,
    terminal: bool = True,
    attempt: int | None = None,
    owner_user_id: int | None = None,
    calls: int = 1,
    chars: int = 0,
    reason: str = "",
) -> GenerationSettlement:
    """记录一次媒体生成（成功/上游失败/质检不合格），失败也必须落一行。

    - `output_ok=False` → 上游失败（优先级最高，契约 §C.3）；
    - `quality_ok=True/False/None` → 只有 `image_qa` 能给出 True/False（P4 接入）；
    - `attempt` 省略时自动按对象递增；显式传入时以传入值为幂等键；
    - `terminal=False` 表示「上游终态未确认」（提交/下载失败、轮询超时），
      此时不写退款证据（§C.4）。
    """
    oid = normalize_object_id(object_id)
    if object_type not in OBJECT_TYPES:
        raise ValueError(f"未知 object_type: {object_type!r}")
    if attempt is None:
        attempt = await next_attempt(
            session, drama_id=drama_id, object_type=object_type,
            object_id=oid, kind=kind,
        )
    attempt = max(1, int(attempt))

    existing = await session.scalar(
        select(DramaUsage).where(
            DramaUsage.drama_id == drama_id,
            DramaUsage.object_type == object_type,
            DramaUsage.object_id == oid,
            DramaUsage.kind == kind,
            DramaUsage.attempt == attempt,
        ).limit(1)
    )
    if existing is not None:
        # 同一次生成被重复记录（续跑/重入）：不写第二行，返回已有结论。
        logger.info(
            "[drama] 生成记账幂等命中 drama=%s %s=%s kind=%s attempt=%s",
            drama_id, object_type, oid, kind, attempt,
        )
        return settlement_from_row(existing)

    logger.info(
        "[drama] 生成记账 drama=%s %s=%s kind=%s attempt=%s output_ok=%s status=%s",
        drama_id, object_type, oid, kind, attempt, output_ok, upstream_status,
    )
    return await record_generation_usage(
        session,
        drama_id=drama_id, episode_id=episode_id, stage=stage, kind=kind,
        model=model, bill=bill, output_ok=output_ok,
        upstream_status=upstream_status, quality_ok=quality_ok,
        attempt=attempt, owner_user_id=owner_user_id, calls=calls, chars=chars,
        reason=reason, object_type=object_type, object_id=oid, terminal=terminal,
    )


def is_upstream_failure(settlement: GenerationSettlement) -> bool:
    return settlement.status == GENERATION_UPSTREAM_FAILED
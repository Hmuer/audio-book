"""调度：每日 INSPIRATION_DAILY_TIME（目标时区）自动运行 + 启动补跑 + 恢复。

单 uvicorn worker 部署，进程内异步任务每 30 秒检查一次（与 job_tasks 看门狗一致）。
run_date 取目标时区日期，唯一索引按该 run_date 占坑；当天 auto/auto_catchup
已失败不自动补跑（占坑即视为「当天已尝试」，由用户手动重试）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time

from sqlalchemy import select

from ...core.config import settings
from ...db.models import InspirationRun, User
from ...db.session import get_session_factory
from . import pipeline
from .constants import parse_daily_time, resolve_timezone
from .types import InspirationError

logger = logging.getLogger(__name__)

TICK_SECONDS = 30

_started = False
_task: asyncio.Task | None = None


def ensure_scheduler_started() -> None:
    """启动调度后台任务（幂等）。必须在事件循环内调用。"""
    global _started, _task
    if _started:
        return
    _started = True
    _task = asyncio.create_task(_loop())
    logger.info("[inspiration] 调度器已启动（每 %d 秒检查一次）", TICK_SECONDS)


async def stop_scheduler() -> None:
    """停止调度后台任务（lifespan 退出时调用）。"""
    global _started, _task
    _started = False
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _task = None


async def _loop() -> None:
    # 启动即做一次补跑判断（recover_stale_runs 由 main.py 在此前调用）
    try:
        await run_catchup_check()
    except Exception as e:  # noqa: BLE001
        logger.warning("[inspiration] 启动补跑判断异常: %s: %s", type(e).__name__, e)
    while True:
        try:
            await _tick()
        except Exception as e:  # noqa: BLE001
            logger.warning("[inspiration] 调度 tick 异常: %s: %s", type(e).__name__, e)
        await asyncio.sleep(TICK_SECONDS)


async def _tick() -> None:
    if not settings.INSPIRATION_ENABLED:
        return
    tz = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    now = datetime.now(tz)
    hour, minute = parse_daily_time(settings.INSPIRATION_DAILY_TIME)
    if now < datetime.combine(now.date(), time(hour, minute), tzinfo=tz):
        return
    await _try_auto("auto", now.date())


async def run_catchup_check() -> dict | None:
    """启动补跑：当天已过 DAILY_TIME 且当天无 auto/auto_catchup 记录则补跑 auto_catchup。"""
    if not settings.INSPIRATION_ENABLED:
        return None
    tz = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    now = datetime.now(tz)
    hour, minute = parse_daily_time(settings.INSPIRATION_DAILY_TIME)
    if now < datetime.combine(now.date(), time(hour, minute), tzinfo=tz):
        return None
    return await _try_auto("auto_catchup", now.date())


async def _try_auto(trigger: str, run_date) -> dict | None:
    """尝试创建当天自动运行；任何「不应跑」的情况静默跳过。"""
    if pipeline.is_running():
        return None
    if await pipeline.circuit_open():
        return None
    if await _auto_exists(run_date):
        return None
    owner = await _resolve_owner_id()
    try:
        started = await pipeline.start_run(
            trigger, owner_user_id=owner, run_date=run_date,
        )
        logger.info("[inspiration] 已触发 %s（run_id=%s）", trigger, started["run_id"])
        return started
    except InspirationError as e:
        logger.info("[inspiration] 未触发 %s：%s", trigger, e)
        return None


async def _auto_exists(run_date) -> bool:
    factory = get_session_factory()
    async with factory() as s:
        row = (
            await s.execute(
                select(InspirationRun.id).where(
                    InspirationRun.run_date == run_date,
                    InspirationRun.trigger.in_(("auto", "auto_catchup")),
                )
            )
        ).first()
        return row is not None


async def _resolve_owner_id() -> int | None:
    """调度触发的运行归属到 seed admin（单用户系统）。"""
    factory = get_session_factory()
    async with factory() as s:
        row = (
            await s.execute(
                select(User.id).where(User.username == settings.SEED_ADMIN_USER)
            )
        ).first()
        return row[0] if row else None

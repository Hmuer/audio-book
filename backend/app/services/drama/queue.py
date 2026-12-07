"""漫剧独立车道：submit 幂等 / claim 锁 / 启动恢复 / 看门狗（§8.8）。"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from ...core.config import settings
from ...db.models import (
    DramaGenerationTask,
    DramaProject,
    DramaQueueItem,
)
from ...db.session import get_session_factory
from .pipeline import run_stage
from .usage import DramaBudgetExceeded

logger = logging.getLogger("drama.queue")

_STARTED = False
_TASKS: list[asyncio.Task] = []
_EVENT: asyncio.Event | None = None
_CLAIM_LOCK: asyncio.Lock | None = None
_RUNNING_DRAMAS: set[str] = set()


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _wf() -> asyncio.Event:
    global _EVENT
    if _EVENT is None:
        _EVENT = asyncio.Event()
    return _EVENT


def _wake() -> None:
    try:
        _wf().set()
    except Exception:
        pass


def _claim_guard() -> asyncio.Lock:
    global _CLAIM_LOCK
    if _CLAIM_LOCK is None:
        _CLAIM_LOCK = asyncio.Lock()
    return _CLAIM_LOCK


async def submit(
    drama_id: str, episode_id: str | None, stage: str, owner_user_id: int | None,
) -> dict:
    """入队（幂等）：同 drama+episode+stage 有 queued/running 复用；终态重置为 queued 重跑。

    `episode_id=None` 表示项目级任务（如 outline），与集级任务互不冲突。
    """
    factory = get_session_factory()
    async with factory() as s:
        episode_match = (
            DramaGenerationTask.episode_id.is_(None) if episode_id is None
            else DramaGenerationTask.episode_id == episode_id
        )
        row = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                episode_match,
                DramaGenerationTask.stage == stage,
            ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
        )).scalar_one_or_none()
        if row is not None:
            if row.status in ("queued", "running"):
                return {"task_id": row.id, "status": row.status}
            row.status = "queued"
            row.error = None
            row.started_at = None
            row.finished_at = None
            row.updated_at = _utcnow()
            await s.commit()
            task_id = row.id
        else:
            task = DramaGenerationTask(
                id=f"drama_task_{uuid.uuid4().hex[:16]}",
                owner_user_id=owner_user_id,
                drama_id=drama_id,
                episode_id=episode_id,
                stage=stage,
                status="queued",
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            s.add(task)
            await s.flush()
            s.add(DramaQueueItem(
                task_id=task.id, drama_id=drama_id, status="queued",
                created_at=_utcnow(),
            ))
            await s.commit()
            task_id = task.id
    _wake()
    logger.info("[drama.queue] enqueue drama=%s episode=%s stage=%s",
                drama_id[:8], (episode_id or "-")[:8], stage)
    return {"task_id": task_id, "status": "queued"}


async def _claim_next() -> DramaQueueItem | None:
    async with _claim_guard():
        factory = get_session_factory()
        async with factory() as s:
            rows = (await s.execute(
                select(DramaQueueItem).where(DramaQueueItem.status == "queued")
                .order_by(DramaQueueItem.id)
            )).scalars().all()
            item = next((x for x in rows if x.drama_id not in _RUNNING_DRAMAS), None)
            if item is None:
                return None
            item.status = "running"
            item.started_at = _utcnow()
            _RUNNING_DRAMAS.add(item.drama_id)
            task = await s.get(DramaGenerationTask, item.task_id)
            if task is not None:
                task.status = "running"
                task.started_at = _utcnow()
                task.updated_at = _utcnow()
            await s.commit()
            await s.refresh(item)
            return item


async def _finish(item_id: int, task_id: str, status: str, error: str | None = None) -> None:
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(DramaQueueItem, item_id)
        if item is not None:
            item.status = "done"
            item.finished_at = _utcnow()
        task = await s.get(DramaGenerationTask, task_id)
        if task is not None:
            task.status = status
            task.error = (error or "")[:2000]
            task.finished_at = _utcnow()
            task.updated_at = _utcnow()
        await s.commit()


async def _mark_project_blocked(drama_id: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        if project is not None:
            project.status = "blocked"
            await s.commit()


async def _loop() -> None:
    logger.info("[drama.queue] lane started")
    ev = _wf()
    while True:
        try:
            item = await _claim_next()
            if item is None:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                ev.clear()
                continue
            try:
                task = None
                factory = get_session_factory()
                async with factory() as s:
                    task = await s.get(DramaGenerationTask, item.task_id)
                if task is None:
                    await _finish(item.id, item.task_id, "failed", "任务不存在")
                    continue
                timeout_hours = max(1, int(settings.DRAMA_TASK_TIMEOUT_HOURS))
                await asyncio.wait_for(
                    run_stage(task.id, task.drama_id, task.episode_id, task.stage,
                              task.owner_user_id),
                    timeout=timeout_hours * 3600,
                )
                await _finish(item.id, task.id, "success")
            except DramaBudgetExceeded as e:
                await _finish(item.id, item.task_id, "blocked", str(e))
                await _mark_project_blocked(item.drama_id)
                logger.warning("[drama.queue] budget blocked drama=%s: %s", item.drama_id[:8], e)
            except asyncio.TimeoutError:
                await _finish(item.id, item.task_id, "failed", f"阶段执行超时（>{timeout_hours}h）")
            except Exception as e:  # noqa: BLE001
                logger.error("[drama.queue] task=%s stage=%s failed: %s: %s",
                             item.task_id[:8], item.task_id, type(e).__name__, e, exc_info=True)
                await _finish(item.id, item.task_id, "failed", f"{type(e).__name__}: {e}")
            finally:
                _RUNNING_DRAMAS.discard(item.drama_id)
            ev.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("[drama.queue] loop error: %s", e, exc_info=True)
            await asyncio.sleep(3)


async def ensure_drama_queue_started() -> None:
    global _STARTED, _TASKS
    if _STARTED:
        return
    _STARTED = True
    # 启动恢复：残留 running → queued
    factory = get_session_factory()
    async with factory() as s:
        items = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.status == "running")
        )).scalars().all()
        for it in items:
            it.status = "queued"
            it.started_at = None
        if items:
            await s.commit()
            logger.info("[drama.queue] 启动恢复：%d 个 running → queued", len(items))
        tasks = (await s.execute(
            select(DramaGenerationTask).where(DramaGenerationTask.status == "running")
        )).scalars().all()
        for t in tasks:
            t.status = "queued"
            t.started_at = None
            t.updated_at = _utcnow()
        if tasks:
            await s.commit()
    n = max(1, min(8, int(settings.DRAMA_QUEUE_CONCURRENCY)))
    _TASKS = [asyncio.create_task(_loop(), name=f"drama_queue:{i}") for i in range(n)]
    logger.info("[drama.queue] dispatcher started workers=%d", n)


async def stop_drama_queue() -> None:
    global _TASKS
    for task in _TASKS:
        task.cancel()
    _TASKS.clear()

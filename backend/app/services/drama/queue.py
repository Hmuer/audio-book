"""漫剧独立车道：submit 幂等 / claim 锁 / 启动恢复 / 看门狗（§8.8）。"""
from __future__ import annotations

import asyncio
import json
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
from .freeze import ensure_project_writable
from .pipeline import run_stage
from .season_text import SEASON_TEXT_STAGE, SeasonTextFailure, SeasonTextPaused, run_season_text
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


async def _ensure_queued_item(s, task: DramaGenerationTask, *, force: bool = False) -> str:
    """确保 task 有一条 queued 队列项；返回 created/reset/unchanged/skipped-running。

    Bug 1 根因：重跑已完成阶段时只把 task 置回 queued，没复位/新建 queue item，
    `_claim_next()` 永远认领不到。这里统一保证「task queued ⇒ 必有 queued item」。
    """
    items = (await s.execute(
        select(DramaQueueItem).where(DramaQueueItem.task_id == task.id)
        .order_by(DramaQueueItem.id.desc())
    )).scalars().all()
    if not items:
        s.add(DramaQueueItem(
            task_id=task.id, drama_id=task.drama_id, status="queued", created_at=_utcnow(),
        ))
        return "created"
    if any(x.status == "queued" for x in items):
        return "unchanged"  # 已有 queued 项，claim 能拿到，不再制造重复项
    item = items[0]
    if item.status == "running":
        if not force:
            logger.warning(
                "[drama.queue] task=%s 的队列项仍在 running，跳过复位", task.id[:8],
            )
            return "skipped-running"
        # 任务本身已是终态，残留 running 的队列项是历史脏数据，直接复位
    item.status = "queued"
    item.started_at = None
    item.finished_at = None
    return "reset"


async def _heal_orphan_tasks() -> int:
    """启动自愈：task 处于 queued/running 但没有任何 queued 队列项时补齐。

    覆盖「旧 bug 重跑后 task=queued、item=done」与崩溃残留，避免任务静默卡死。
    """
    factory = get_session_factory()
    healed = 0
    async with factory() as s:
        tasks = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.status.in_(("queued", "running"))
            )
        )).scalars().all()
        for task in tasks:
            if task.status == "running":
                task.status = "queued"
                task.started_at = None
                task.updated_at = _utcnow()
            action = await _ensure_queued_item(s, task)
            if action in ("created", "reset"):
                healed += 1
                logger.warning(
                    "[drama.queue] 启动自愈：孤儿任务 task=%s drama=%s stage=%s action=%s",
                    task.id[:8], task.drama_id[:8], task.stage, action,
                )
        await s.commit()
    return healed


async def submit(
    drama_id: str, episode_id: str | None, stage: str, owner_user_id: int | None,
    *, authorization: dict | None = None,
) -> dict:
    """入队（幂等）：同 drama+episode+stage 有 queued/running 复用；终态重置为 queued 重跑。

    `episode_id=None` 表示项目级任务（如 outline），与集级任务互不冲突。
    """
    factory = get_session_factory()
    async with factory() as s:
        # W246：冻结守卫（入队即拒，不产生任务/队列行）
        await ensure_project_writable(s, drama_id, f"阶段排队 {stage}")
        # W315：授权留痕与任务创建同一事务（append-only；理由不合法直接抛，动作不执行）
        auth_row = None
        if authorization:
            from . import authorizations as auth_mod

            auth_row = auth_mod.build_authorization_row(
                action=str(authorization.get("action") or "regenerate_paid"),
                reason_code=str(authorization.get("reason_code") or ""),
                reason=str(authorization.get("reason") or ""),
                actor_user_id=authorization.get("actor_user_id"),
                scope_kind=str(authorization.get("scope_kind") or "project"),
                scope_ids=[drama_id] + ([episode_id] if episode_id else []),
            )
            s.add(auth_row)
            await s.flush()
            authorization = {**authorization, "id": int(auth_row.id)}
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
                # 幂等：仍在排队/运行 → 复用（接口层会返回 409）；顺手修复历史孤儿队列项
                action = await _ensure_queued_item(s, row)
                if authorization:
                    _stamp_authorization(row, authorization.get("id"))
                if action in ("created", "reset"):
                    logger.warning(
                        "[drama.queue] 修复队列项 task=%s action=%s", row.id[:8], action,
                    )
                    await s.commit()
                elif authorization:
                    await s.commit()
                return {"task_id": row.id, "status": row.status}
            row.status = "queued"
            if authorization:
                _stamp_authorization(row, authorization.get("id"))
            row.error = None
            row.started_at = None
            row.finished_at = None
            row.updated_at = _utcnow()
            # 关键：重跑终态任务时必须复位/新建 queued 队列项，否则 claim 认领不到
            action = await _ensure_queued_item(s, row, force=True)
            await s.commit()
            logger.info(
                "[drama.queue] 重跑终态阶段 task=%s action=%s", row.id[:8], action,
            )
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
            if authorization:
                _stamp_authorization(task, authorization.get("id"))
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


def _stamp_authorization(task, authorization_id: int | None) -> None:
    """把 authorization_id 写进任务 progress_json（同一事务内，不改其它进度键）。"""
    if not authorization_id or task is None:
        return
    try:
        progress = json.loads(task.progress_json or "{}")
    except (TypeError, ValueError):
        progress = {}
    if not isinstance(progress, dict):
        progress = {}
    progress["authorization_id"] = int(authorization_id)
    task.progress_json = json.dumps(progress, ensure_ascii=False)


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
                if task.stage == SEASON_TEXT_STAGE:
                    # season_text 是独立编排：固定身份、独立 runner、独立游标 writer；
                    # 绝不走 run_stage（后者按九阶段分发并会覆写 task.stage）。
                    await asyncio.wait_for(
                        run_season_text(task.id, task.drama_id, task.owner_user_id),
                        timeout=timeout_hours * 3600,
                    )
                else:
                    await asyncio.wait_for(
                        run_stage(task.id, task.drama_id, task.episode_id, task.stage,
                                  task.owner_user_id),
                        timeout=timeout_hours * 3600,
                    )
                await _finish(item.id, task.id, "success")
            except SeasonTextPaused as e:
                # 文本编排暂停（预算/需人工确认）：任务 blocked，但不把项目全局标 blocked，
                # 已排队的媒体任务照常执行。
                await _finish(item.id, item.task_id, "blocked", str(e))
                logger.warning("[drama.queue] season_text paused drama=%s: %s",
                               item.drama_id[:8], e)
            except SeasonTextFailure as e:
                await _finish(item.id, item.task_id, "failed", str(e))
                logger.warning("[drama.queue] season_text failed drama=%s: %s",
                               item.drama_id[:8], e)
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
    # Bug 1 自愈：task 是 queued/running 但没有 queued 队列项的孤儿任务，启动时补齐
    healed = await _heal_orphan_tasks()
    if healed:
        logger.info("[drama.queue] 启动自愈补齐 %d 个孤儿队列项", healed)
    n = max(1, min(8, int(settings.DRAMA_QUEUE_CONCURRENCY)))
    _TASKS = [asyncio.create_task(_loop(), name=f"drama_queue:{i}") for i in range(n)]
    logger.info("[drama.queue] dispatcher started workers=%d", n)


async def stop_drama_queue() -> None:
    global _TASKS
    for task in _TASKS:
        task.cancel()
    _TASKS.clear()

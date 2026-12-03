"""小说创作独立队列（串行 1 并发）。

不复用 TaskQueueItem（其 project_id 非空、车道硬编码 prepare/build）。
- 持久化在 novel_queue_items；启动时 running→queued 续跑；
- 由 orchestrator.run_stage 执行具体阶段；
- 失败置 failed 并同步 CreationJob.status=failed（预算熔断除外）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, UTC

from sqlalchemy import select

from ..db.session import get_session_factory
from ..db.models import NovelQueueItem, CreationJob, NovelChapterDraft
from ..core.config import settings
from .novel import orchestrator
from .novel.usage import NovelBudgetExceeded

logger = logging.getLogger("novel.queue")

_STARTED = False
_TASKS: list[asyncio.Task] = []
_EVENT: asyncio.Event | None = None
_CLAIM_LOCK: asyncio.Lock | None = None
_RUNNING_JOBS: set[str] = set()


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


async def submit(job_id: str, stage: str, chapter_idx: int = 0, params_hash: str = "") -> dict:
    """入队（幂等）：同键 queued/running 复用；已终态则重置该行为 queued 重新执行，
    避免唯一约束冲突（重跑 / 失败重试不再 500）。"""
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(NovelQueueItem).where(
                NovelQueueItem.job_id == job_id,
                NovelQueueItem.chapter_idx == int(chapter_idx or 0),
                NovelQueueItem.stage == stage,
                NovelQueueItem.params_hash == (params_hash or ""),
            ).order_by(NovelQueueItem.id.desc()).limit(1)
        )).scalar_one_or_none()
        if row is not None:
            if row.status in ("queued", "running"):
                return {"id": row.id, "status": row.status}
            row.status = "queued"
            row.error = None
            row.attempts = int(row.attempts or 0) + 1
            row.started_at = None
            row.finished_at = None
            row.updated_at = _utcnow()
            await s.commit()
            item_id = row.id
        else:
            item = NovelQueueItem(
                job_id=job_id, chapter_idx=int(chapter_idx or 0), stage=stage,
                status="queued", params_hash=params_hash or "",
                created_at=_utcnow(), updated_at=_utcnow(),
            )
            s.add(item)
            await s.commit()
            await s.refresh(item)
            item_id = item.id
    _wake()
    logger.info(f"[novel.queue] enqueue job={job_id[:8]} stage={stage} ch={chapter_idx}")
    return {"id": item_id, "status": "queued"}


def _claim_guard() -> asyncio.Lock:
    global _CLAIM_LOCK
    if _CLAIM_LOCK is None:
        _CLAIM_LOCK = asyncio.Lock()
    return _CLAIM_LOCK


async def _claim_next() -> NovelQueueItem | None:
    """取一个可执行队列项：同一本书同一时刻只允许一个队列项运行，不同书可并行。"""
    async with _claim_guard():
        factory = get_session_factory()
        async with factory() as s:
            rows = (await s.execute(
                select(NovelQueueItem).where(NovelQueueItem.status == "queued")
                .order_by(NovelQueueItem.id)
            )).scalars().all()
            item = next((x for x in rows if x.job_id not in _RUNNING_JOBS), None)
            if not item:
                return None
            item.status = "running"
            item.started_at = _utcnow()
            item.updated_at = _utcnow()
            _RUNNING_JOBS.add(item.job_id)
            await s.commit()
            await s.refresh(item)
            return item


async def _finish(item_id: int, status: str, error: str | None = None) -> None:
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(NovelQueueItem, item_id)
        if item:
            item.status = status
            item.error = error
            item.finished_at = _utcnow()
            item.updated_at = _utcnow()
            await s.commit()


async def _mark_job_needs_human(job_id: str, error: str) -> None:
    """大纲/质量门禁失败：停在人工处理，不把任务伪装成可继续。"""
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job and job.status not in ("blocked", "ready", "published", "cancelled", "paused"):
            job.status = "needs_human"
            job.error = error[:2000]
            await s.commit()


async def _mark_job_failed(job_id: str, error: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job and job.status not in ("blocked", "ready", "published", "cancelled", "paused"):
            job.status = "failed"
            job.error = error[:2000]
            await s.commit()


async def _requeue_outline_quality(item_id: int, job_id: str, error: str) -> bool:
    """大纲质量未达标：自动重排同一任务，最多 N 次；不要求人工补大纲。"""
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(NovelQueueItem, item_id)
        job = await s.get(CreationJob, job_id)
        if item is None or job is None:
            return False
        item.attempts = int(item.attempts or 0) + 1
        limit = max(1, int(getattr(settings, "NOVEL_OUTLINE_AUTO_RETRIES", 5) or 5))
        if item.attempts > limit:
            item.status = "failed"
            item.error = f"{error}（自动优化 {limit} 次仍未通过）"
            item.finished_at = _utcnow()
            item.updated_at = _utcnow()
            job.status = "failed"
            job.error = f"{error}（自动优化 {limit} 次仍未通过，可再次继续）"
            await s.commit()
            return False
        item.status = "queued"
        item.error = error
        item.started_at = None
        item.finished_at = None
        item.updated_at = _utcnow()
        job.status = "running"
        job.error = f"大纲质量未达标，正在自动优化（第 {item.attempts}/{limit} 次）"
        await s.commit()
        logger.warning(f"[novel.queue] outline auto-retry job={job_id[:8]} attempt={item.attempts}/{limit}")
        return True


async def _loop() -> None:
    logger.info("[novel.queue] lane started")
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
                _timeout = int(getattr(settings, "NOVEL_TASK_TIMEOUT_SECONDS", 86400) or 86400)
                await asyncio.wait_for(
                    orchestrator.run_stage(item.job_id, item.stage, item.chapter_idx),
                    timeout=_timeout,
                )
                await _finish(item.id, "success")
            except NovelBudgetExceeded as e:
                await _finish(item.id, "failed", str(e))
                # job 已由 check_budget 置 blocked
            except orchestrator.OutlineQualityError as e:
                logger.warning(f"[novel.queue] outline quality gate job={item.job_id[:8]} stage={item.stage}: {e}")
                await _finish(item.id, "failed", str(e))
                await _requeue_outline_quality(item.id, item.job_id, str(e))
            except Exception as e:  # noqa: BLE001
                logger.error(f"[novel.queue] item={item.id} stage={item.stage} failed: {type(e).__name__}: {e}", exc_info=True)
                await _finish(item.id, "failed", f"{type(e).__name__}: {e}")
                await _mark_job_failed(item.job_id, f"{type(e).__name__}: {e}")
            finally:
                _RUNNING_JOBS.discard(item.job_id)
            ev.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"[novel.queue] loop error: {e}", exc_info=True)
            await asyncio.sleep(3)


async def ensure_novel_queue_started() -> None:
    global _STARTED, _TASKS
    if _STARTED:
        return
    _STARTED = True
    # 启动恢复：残留 running → queued
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelQueueItem).where(NovelQueueItem.status == "running")
        )).scalars().all()
        for r in rows:
            r.status = "queued"
            r.started_at = None
            r.updated_at = _utcnow()
        if rows:
            await s.commit()
            logger.info(f"[novel.queue] 启动恢复：{len(rows)} 个 running → queued")
        # 归一化「任务 status=running 但已无任何队列项」的僵尸状态
        jobs = (await s.execute(
            select(CreationJob).where(CreationJob.content_type == "novel", CreationJob.status == "running")
        )).scalars().all()
        for j in jobs:
            active = (await s.execute(
                select(NovelQueueItem.id).where(
                    NovelQueueItem.job_id == j.job_id,
                    NovelQueueItem.status.in_(("queued", "running")),
                ).limit(1)
            )).scalar_one_or_none()
            if active is not None:
                continue
            drafts = (await s.execute(
                select(NovelChapterDraft).where(NovelChapterDraft.job_id == j.job_id)
            )).scalars().all()
            latest = {}
            for d in drafts:
                if d.chapter_idx not in latest or d.version > latest[d.chapter_idx].version:
                    latest[d.chapter_idx] = d
            try:
                payload = json.loads(j.payload_json or "{}")
            except Exception:
                payload = {}
            target = int((payload.get("params", {}) or {}).get("target_chapters") or 0)
            finals = [d for d in latest.values() if d.status == "final"]
            j.status = "ready" if target > 0 and len(latest) >= target and len(finals) >= target else "draft"
            j.updated_at = _utcnow()
            logger.info(f"[novel.queue] 僵尸任务归一化 job={j.job_id[:8]} → {j.status}")
        await s.commit()
    _wf()
    n = max(1, min(16, int(getattr(settings, "NOVEL_QUEUE_CONCURRENCY", 3) or 3)))
    _TASKS = [asyncio.create_task(_loop(), name=f"novel_queue:{i}") for i in range(n)]
    logger.info(f"[novel.queue] dispatcher started workers={n}")


async def stop_novel_queue() -> None:
    global _TASKS
    for task in _TASKS:
        task.cancel()
    _TASKS.clear()

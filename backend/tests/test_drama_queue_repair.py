"""漫剧队列修复（W64）：重跑已完成阶段可被认领、运行中拒绝重复、启动自愈孤儿。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_resubmit_finished_stage_creates_claimable_item(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaGenerationTask, DramaQueueItem
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import queue as dq

    first = await dq.submit("dq1", "ep1", "tts", None)
    tid = first["task_id"]

    # 模拟该阶段已跑完：task=success、queue item=done
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, tid)
        task.status = "success"
        task.finished_at = _now()
        item = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == tid)
        )).scalars().one()
        item.status = "done"
        item.finished_at = _now()
        await s.commit()

    # 重跑同阶段：复用 task_id，但必须复位出可被 claim 的 queued 队列项
    second = await dq.submit("dq1", "ep1", "tts", None)
    assert second["task_id"] == tid

    async with factory() as s:
        task = await s.get(DramaGenerationTask, tid)
        assert task.status == "queued"
        items = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == tid)
        )).scalars().all()
        queued = [x for x in items if x.status == "queued"]
        assert len(queued) == 1, [(x.id, x.status) for x in items]

    claimed = await dq._claim_next()
    try:
        assert claimed is not None
        assert claimed.task_id == tid
    finally:
        if claimed is not None:
            dq._RUNNING_DRAMAS.discard(claimed.drama_id)


@pytest.mark.asyncio
async def test_submit_while_queued_reuses_single_item(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaQueueItem
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import queue as dq

    first = await dq.submit("dq2", "ep1", "assets", None)
    second = await dq.submit("dq2", "ep1", "assets", None)
    assert first["task_id"] == second["task_id"]

    async with get_session_factory()() as s:
        items = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == first["task_id"])
        )).scalars().all()
    assert len(items) == 1 and items[0].status == "queued"


@pytest.mark.asyncio
async def test_startup_heal_orphan_task_with_done_item(_isolate_data_dir, db_session):
    """旧 bug 现场：task=queued 但唯一队列项=done → 启动自愈补 queued。"""
    from backend.app.db.models import DramaGenerationTask, DramaQueueItem
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import queue as dq

    task = DramaGenerationTask(
        id="drama_task_orphan01", drama_id="dq3", episode_id="ep1", stage="tts",
        status="queued", created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    db_session.add(DramaQueueItem(
        task_id=task.id, drama_id="dq3", status="done",
        created_at=_now(), finished_at=_now(),
    ))
    await db_session.commit()

    healed = await dq._heal_orphan_tasks()
    assert healed == 1

    factory = get_session_factory()
    async with factory() as s:
        item = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == task.id)
        )).scalars().one()
        assert item.status == "queued"
        assert item.started_at is None
    claimed = await dq._claim_next()
    try:
        assert claimed is not None and claimed.task_id == task.id
    finally:
        if claimed is not None:
            dq._RUNNING_DRAMAS.discard(claimed.drama_id)


@pytest.mark.asyncio
async def test_resubmit_while_running_returns_409(_isolate_data_dir, db_session, admin_token):
    from backend.app.db.models import DramaEpisode, DramaGenerationTask, DramaProject
    from backend.app.db.session import get_session_factory

    factory = get_session_factory()
    async with factory() as s:
        s.add(DramaProject(id="dq4", title="t", owner_user_id=1))
        s.add(DramaEpisode(id="dq4e1", drama_id="dq4", idx=1, status="shots_ready"))
        s.add(DramaGenerationTask(
            id="drama_task_running01", owner_user_id=1, drama_id="dq4",
            episode_id="dq4e1", stage="tts", status="queued",
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/dq4/stage/tts", json={"reason_code": "test", "reason": "自动化测试", "episode_id": "dq4e1"})
    assert r.status_code == 409
    assert "已有任务在运行" in r.json()["detail"]

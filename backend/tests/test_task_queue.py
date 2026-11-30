"""任务队列（识别 / 构建两条独立车道）单元测试。"""
from __future__ import annotations

import pytest

from backend.app.db.models import Project, TaskQueueItem
from backend.app.services import task_queue


async def _mk_project(s, pid: str, status: str = "ready"):
    p = Project(project_id=pid, name=f"书-{pid[:6]}", status=status)
    s.add(p)
    await s.commit()


async def test_submit_prepare_idempotent_and_position(db_session):
    s = db_session
    await _mk_project(s, "p1")
    await _mk_project(s, "p2")

    r1 = await task_queue.submit_prepare_item("p1", force=False, scope="dialogue", prev_status="ready")
    assert r1["status"] == "queued" and r1["position"] == 1
    # 同项目重复提交 → 复用，不重复入队
    r1b = await task_queue.submit_prepare_item("p1", force=False, scope="dialogue", prev_status="ready")
    assert r1b["id"] == r1["id"] and r1b["position"] == 1

    r2 = await task_queue.submit_prepare_item("p2", force=True, scope="all", prev_status="ready")
    assert r2["id"] != r1["id"] and r2["position"] == 2

    q = await task_queue.list_queue()
    assert q["counts"]["prepare_queued"] == 2
    assert q["counts"]["build_queued"] == 0


async def test_cancel_queued_prepare_restores_project_status(db_session):
    s = db_session
    await _mk_project(s, "p3", status="queued")
    r = await task_queue.submit_prepare_item("p3", force=False, scope="dialogue", prev_status="ready")
    ok = await task_queue.cancel_item(r["id"])
    assert ok is True
    item = await s.get(TaskQueueItem, r["id"])
    assert item.status == "cancelled"
    proj = await s.get(Project, "p3")
    assert proj.status == "ready"


async def test_submit_build_idempotent_by_build_id(db_session):
    await _mk_project(db_session, "p4")
    r1 = await task_queue.submit_build_item("b1", "p4")
    r2 = await task_queue.submit_build_item("b1", "p4")
    assert r1["id"] == r2["id"] and r1["position"] == 1
    q = await task_queue.list_queue()
    assert q["counts"]["build_queued"] == 1
    assert q["counts"]["prepare_queued"] == 0


async def test_trigger_prepare_enqueues_when_lane_busy(monkeypatch, tmp_path, db_session):
    """识别车道忙时，trigger_prepare_project(enqueue_only=True) 应入队并把项目置 queued。"""
    from backend.app.services import project as project_svc

    s = db_session
    src = tmp_path / "book.txt"
    src.write_text("第一章 开端\n正文\n", encoding="utf-8")
    p = Project(project_id="pbusy", name="忙时书", status="imported", source_file_path=str(src))
    s.add(p)
    await s.commit()

    monkeypatch.setattr(project_svc, "is_prepare_running_any", lambda: True)
    resp = await project_svc.trigger_prepare_project("pbusy", enqueue_only=True)
    assert resp.status == "queued"
    q = await task_queue.list_queue()
    assert q["counts"]["prepare_queued"] == 1
    proj = await s.get(Project, "pbusy")
    await s.refresh(proj)
    assert proj.status == "queued"

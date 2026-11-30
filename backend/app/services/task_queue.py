"""识别 / 构建 任务队列（两条独立串行车道）。

设计：
- kind='prepare' 与 kind='build' 各一条车道，各自最多同时运行 1 个任务；
  两条车道互不阻塞 → 可以同时跑 1 个识别 + 1 个构建。
- 持久化在 task_queue 表；服务重启后把 running 复位为 queued，调度器自动续跑
  （prepare 有 checkpoint / build 有已完成章节跳过，均支持断点续跑）。
- 入队幂等：同一 prepare 项目 / 同一 build_id 已有 queued/running 时复用，不重复入队。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, UTC

from sqlalchemy import select

from ..db.session import get_session_factory
from ..db.models import TaskQueueItem, Project, Build

logger = logging.getLogger("novel-tts.task_queue")

_LANE_EVENTS: dict[str, asyncio.Event] = {}
_LANE_TASKS: dict[str, asyncio.Task] = {}
_STARTED = False


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _wake(kind: str) -> None:
    ev = _LANE_EVENTS.get(kind)
    if ev:
        ev.set()


async def _position(kind: str, item_id: int) -> int:
    """1-based 位置：同车道里 id 更小且仍 queued/running 的条目数 + 1。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(TaskQueueItem.id).where(
                TaskQueueItem.kind == kind,
                TaskQueueItem.status.in_(("queued", "running")),
                TaskQueueItem.id < item_id,
            )
        )).scalars().all()
        return len(rows) + 1


async def _find_active(kind: str, *, project_id: str | None = None,
                       build_id: str | None = None) -> TaskQueueItem | None:
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(TaskQueueItem).where(
            TaskQueueItem.kind == kind,
            TaskQueueItem.status.in_(("queued", "running")),
        )
        if project_id:
            stmt = stmt.where(TaskQueueItem.project_id == project_id)
        if build_id:
            stmt = stmt.where(TaskQueueItem.build_id == build_id)
        return (await s.execute(stmt.order_by(TaskQueueItem.id).limit(1))).scalar_one_or_none()


async def has_active(kind: str) -> bool:
    """该车道是否已有 queued/running 条目。"""
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(TaskQueueItem.id).where(
                TaskQueueItem.kind == kind,
                TaskQueueItem.status.in_(("queued", "running")),
            ).limit(1)
        )).scalar_one_or_none()
        return row is not None


async def has_active_prepare() -> bool:
    return await has_active("prepare")


async def has_active_build() -> bool:
    return await has_active("build")


async def submit_prepare_item(project_id: str, *, force: bool, scope: str,
                              prev_status: str) -> dict:
    """识别任务入队（幂等）。返回 {id, position, status}。"""
    existing = await _find_active("prepare", project_id=project_id)
    if existing:
        pos = await _position("prepare", existing.id)
        return {"id": existing.id, "position": pos, "status": existing.status}
    now = _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        item = TaskQueueItem(
            kind="prepare", project_id=project_id, build_id=None, status="queued",
            payload_json=json.dumps(
                {"force": bool(force), "scope": scope, "prev_status": prev_status},
                ensure_ascii=False,
            ),
            created_at=now, updated_at=now,
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)
        item_id = item.id
    _wake("prepare")
    pos = await _position("prepare", item_id)
    logger.info(f"[task_queue] prepare enqueue project_id={project_id[:8]}... pos={pos}")
    return {"id": item_id, "position": pos, "status": "queued"}


async def submit_build_item(build_id: str, project_id: str) -> dict:
    """构建任务入队（幂等，按 build_id）。返回 {id, position, status}。"""
    existing = await _find_active("build", build_id=build_id)
    if existing:
        pos = await _position("build", existing.id)
        return {"id": existing.id, "position": pos, "status": existing.status}
    now = _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        item = TaskQueueItem(
            kind="build", project_id=project_id, build_id=build_id, status="queued",
            payload_json=json.dumps({}, ensure_ascii=False),
            created_at=now, updated_at=now,
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)
        item_id = item.id
    _wake("build")
    pos = await _position("build", item_id)
    logger.info(f"[task_queue] build enqueue build_id={build_id[:8]}... pos={pos}")
    return {"id": item_id, "position": pos, "status": "queued"}


async def set_build_queue_message(build_id: str, msg: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        b = await s.get(Build, build_id)
        if b and b.status == "queued":
            b.progress_msg = msg[:200]
            await s.commit()


async def cancel_item(item_id: int) -> bool:
    """取消排队中的条目（仅 queued）。运行中的请用各自的 cancel 接口。"""
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(TaskQueueItem, item_id)
        if not item or item.status != "queued":
            return False
        item.status = "cancelled"
        item.finished_at = _utcnow()
        item.updated_at = _utcnow()
        payload = {}
        try:
            payload = json.loads(item.payload_json or "{}")
        except Exception:
            payload = {}
        # prepare：把项目从 queued 还原回原状态
        if item.kind == "prepare":
            p = await s.get(Project, item.project_id)
            if p and p.status == "queued":
                p.status = payload.get("prev_status") or "ready"
        # build：把 queued Build 置为 cancelled
        if item.kind == "build" and item.build_id:
            b = await s.get(Build, item.build_id)
            if b and b.status == "queued":
                b.status = "cancelled"
                b.progress_msg = "已取消（排队中）"
                b.completed_at = _utcnow()
        await s.commit()
    _wake("prepare")
    _wake("build")
    logger.info(f"[task_queue] cancel item_id={item_id}")
    return True


async def list_queue() -> dict:
    """当前活跃队列：running + queued（按车道分组）。"""
    factory = get_session_factory()
    async with factory() as s:
        items = (await s.execute(
            select(TaskQueueItem).where(
                TaskQueueItem.status.in_(("queued", "running"))
            ).order_by(TaskQueueItem.id)
        )).scalars().all()
        pids = {it.project_id for it in items}
        names: dict[str, str] = {}
        if pids:
            for p in (await s.execute(select(Project).where(Project.project_id.in_(pids)))).scalars():
                names[p.project_id] = p.name
    out = []
    for it in items:
        payload = {}
        try:
            payload = json.loads(it.payload_json or "{}")
        except Exception:
            payload = {}
        pos = 0
        if it.status == "queued":
            pos = await _position(it.kind, it.id)
        out.append({
            "id": it.id,
            "kind": it.kind,
            "project_id": it.project_id,
            "project_name": names.get(it.project_id, it.project_id[:8]),
            "build_id": it.build_id,
            "status": it.status,
            "position": pos,
            "queued_force": payload.get("force"),
            "queued_scope": payload.get("scope"),
            "created_at": it.created_at.isoformat(sep=" ", timespec="seconds") if it.created_at else None,
            "started_at": it.started_at.isoformat(sep=" ", timespec="seconds") if it.started_at else None,
        })
    counts = {
        "prepare_running": sum(1 for x in out if x["kind"] == "prepare" and x["status"] == "running"),
        "prepare_queued": sum(1 for x in out if x["kind"] == "prepare" and x["status"] == "queued"),
        "build_running": sum(1 for x in out if x["kind"] == "build" and x["status"] == "running"),
        "build_queued": sum(1 for x in out if x["kind"] == "build" and x["status"] == "queued"),
    }
    return {"items": out, "counts": counts}


# ---------------- 调度器 ----------------

def _prepare_busy() -> bool:
    from .project import is_prepare_running_any
    return is_prepare_running_any()


def _build_busy() -> bool:
    from .build import is_build_running_any
    return is_build_running_any()


async def _claim_next(kind: str) -> TaskQueueItem | None:
    factory = get_session_factory()
    async with factory() as s:
        item = (await s.execute(
            select(TaskQueueItem).where(
                TaskQueueItem.kind == kind,
                TaskQueueItem.status == "queued",
            ).order_by(TaskQueueItem.id).limit(1)
        )).scalar_one_or_none()
        if not item:
            return None
        item.status = "running"
        item.started_at = _utcnow()
        item.updated_at = _utcnow()
        await s.commit()
        await s.refresh(item)
        return item


async def _finish(item_id: int, status: str, error: str | None = None) -> None:
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(TaskQueueItem, item_id)
        if not item:
            return
        item.status = status
        item.error_msg = error
        item.finished_at = _utcnow()
        item.updated_at = _utcnow()
        await s.commit()
    logger.info(f"[task_queue] item_id={item_id} finished status={status}" + (f" err={error}" if error else ""))


async def _exec_prepare(item: TaskQueueItem) -> tuple[str, str | None]:
    from .project import trigger_prepare_project, _is_prepare_running_for
    payload = {}
    try:
        payload = json.loads(item.payload_json or "{}")
    except Exception:
        payload = {}
    try:
        await trigger_prepare_project(
            item.project_id,
            force=bool(payload.get("force", False)),
            scope=str(payload.get("scope") or "dialogue"),
        )
    except Exception:
        # 启动失败（源文件丢失 / 同项目正在构建等）：把项目从 queued 还原，避免卡死
        factory = get_session_factory()
        async with factory() as s:
            proj = await s.get(Project, item.project_id)
            if proj and proj.status == "queued":
                proj.status = payload.get("prev_status") or "ready"
                await s.commit()
        raise
    # trigger 已把 prepare 作为后台 task 启动；等它跑完
    while True:
        await asyncio.sleep(2)
        if not _is_prepare_running_for(item.project_id):
            break
    factory = get_session_factory()
    async with factory() as s:
        p = await s.get(Project, item.project_id)
        if not p:
            return "failed", "项目不存在"
        if p.status in ("ready", "done", "partial_success"):
            return "success", None
        if p.status == "failed":
            err = None
            try:
                prog = json.loads(p.progress_json or "{}")
                err = prog.get("last_error")
            except Exception:
                pass
            return "failed", err or "识别失败"
        return "cancelled", f"识别未完成（status={p.status}）"


async def _exec_build(item: TaskQueueItem) -> tuple[str, str | None]:
    from .build import _launch_build_worker, _is_worker_active
    if not item.build_id:
        return "failed", "缺少 build_id"
    factory = get_session_factory()
    async with factory() as s:
        b = await s.get(Build, item.build_id)
        if not b:
            return "cancelled", "Build 已删除"
        if b.status not in ("queued", "running"):
            # 已被取消/暂停/完成
            return ("success" if b.status in ("success", "partial_success") else "cancelled"), None
        voice_assignments = json.loads(b.voice_assignments_json or "{}")
        narrator = b.narrator_voice_id or ""
        speed = float(b.speed or 1.0)
        project_id = b.project_id
        build_id = b.build_id
    await _launch_build_worker(
        build_id, project_id, voice_assignments, narrator, speed, trigger="queue"
    )
    while True:
        await asyncio.sleep(3)
        async with factory() as s:
            b = await s.get(Build, build_id)
            st = b.status if b else "cancelled"
        if st not in ("queued", "running"):
            break
    # 等 worker 完全注销活跃标记，避免同车道下一条抢跑
    while _is_worker_active(build_id):
        await asyncio.sleep(0.5)
    if st in ("success", "partial_success"):
        return "success", None
    if st == "failed":
        return "failed", "构建失败（详见构建详情）"
    return "cancelled", f"构建结束（status={st}）"


async def _lane_loop(kind: str) -> None:
    ev = _LANE_EVENTS[kind]
    logger.info(f"[task_queue] lane started kind={kind}")
    while True:
        try:
            busy = _prepare_busy() if kind == "prepare" else _build_busy()
            if busy:
                await asyncio.sleep(3)
                continue
            item = await _claim_next(kind)
            if item is None:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                ev.clear()
                continue
            try:
                if kind == "prepare":
                    status, err = await _exec_prepare(item)
                else:
                    status, err = await _exec_build(item)
            except asyncio.CancelledError:
                # 调度器随进程停止：保留 running，启动时统一 running→queued 续跑
                raise
            except Exception as e:
                logger.error(f"[task_queue] {kind} item={item.id} 执行异常: {e}", exc_info=True)
                await _finish(item.id, "failed", f"{type(e).__name__}: {e}")
            else:
                await _finish(item.id, status, err)
            ev.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[task_queue] lane {kind} loop 异常: {e}", exc_info=True)
            await asyncio.sleep(3)


async def ensure_task_queue_started() -> None:
    global _STARTED
    if _STARTED:
        return
    _STARTED = True
    # 启动恢复：上次进程残留的 running → queued（断点续跑）
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(TaskQueueItem).where(TaskQueueItem.status == "running")
        )).scalars().all()
        for r in rows:
            r.status = "queued"
            r.started_at = None
            r.updated_at = _utcnow()
        if rows:
            await s.commit()
            logger.info(f"[task_queue] 启动恢复：{len(rows)} 个 running → queued")
    for kind in ("prepare", "build"):
        _LANE_EVENTS[kind] = asyncio.Event()
        _LANE_TASKS[kind] = asyncio.create_task(_lane_loop(kind), name=f"task_queue:{kind}")
    logger.info("[task_queue] dispatchers started (prepare/build lanes)")


async def stop_task_queue() -> None:
    for t in _LANE_TASKS.values():
        t.cancel()
    _LANE_TASKS.clear()

"""
P1 #7 后台任务持久化（JobTask 表 + 心跳 + 启动恢复 + 看门狗）。

设计目标：服务重启 / 进程崩溃 / OOM 后，
- 已经"没在跑"但 DB 还显示 running/pending 的孤儿任务能被自动恢复（带 checkpoint），
- 恢复失败的孤儿任务会被标记为 failed 并写 last_error，避免 UI 永远卡"合成中"。

与现有进程级 dict（_prepare_running_tasks / _ACTIVE_BUILDS）的关系：
- 进程 dict 仅在进程内有效，重启就丢；
- JobTask 表是持久层，看门狗负责把"DB 还有 + 进程 dict 没有"的孤儿重新 enqueue 一次。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, UTC
from typing import Any

from sqlalchemy import select

from ..db.models import JobTask
from ..db.session import get_session_factory

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------
# 配置（settings 可覆盖；兜底默认）
# ---------------------------------------------------------------------

def _settings_int(name: str, default: int) -> int:
    try:
        from ..core.config import settings
        v = getattr(settings, name, None)
        if v is None or v == "":
            return default
        return int(v)
    except Exception:
        return default


def _settings_float(name: str, default: float) -> float:
    try:
        from ..core.config import settings
        v = getattr(settings, name, None)
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


# 单次心跳间隔：worker 跑 asyncio 循环里每 N 秒 touch 一下
JOB_TASK_HEARTBEAT_INTERVAL_SECONDS: float = _settings_float(
    "JOB_TASK_HEARTBEAT_INTERVAL_SECONDS", 10.0
)
# 孤儿阈值：last_heartbeat_at 距离现在超过这个秒数视为"上次进程崩了，task 丢了"
JOB_TASK_ORPHAN_THRESHOLD_SECONDS: float = _settings_float(
    "JOB_TASK_ORPHAN_THRESHOLD_SECONDS", 30.0
)
# 启动恢复延迟：lifespan 起来后等几秒再扫，让事件循环/连接池就绪
JOB_TASK_STARTUP_SCAN_DELAY_SECONDS: float = _settings_float(
    "JOB_TASK_STARTUP_SCAN_DELAY_SECONDS", 5.0
)
# 看门狗轮询间隔
JOB_TASK_WATCHDOG_INTERVAL_SECONDS: float = _settings_float(
    "JOB_TASK_WATCHDOG_INTERVAL_SECONDS", 30.0
)


# ---------------------------------------------------------------------
# 基础 CRUD
# ---------------------------------------------------------------------

def _new_task_id(kind: str) -> str:
    """task_id 前缀用 kind，便于日志/调试一眼分清（实际唯一性靠 uuid4 hex）。"""
    return f"{kind}-{uuid.uuid4().hex}"


async def register_task(
    kind: str,
    target_id: str,
    *,
    trigger: str = "api",
) -> JobTask:
    """
    后台 worker 启动时调用：写一行 JobTask (pending → running 一次提交)。
    返回 JobTask 对象（包含 task_id）。
    """
    factory = get_session_factory()
    task_id = _new_task_id(kind)
    now = _utcnow()
    async with factory() as s:
        row = JobTask(
            task_id=task_id,
            kind=kind,
            target_id=target_id,
            status="running",
            trigger=trigger,
            restart_count=0,
            last_heartbeat_at=now,
            started_at=now,
            finished_at=None,
            error_msg=None,
            progress_json=None,
            created_at=now,
            updated_at=now,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
    logger.info(
        f"[job_task] register kind={kind} target={target_id[:16]}... "
        f"task_id={task_id} trigger={trigger}"
    )
    return row


async def heartbeat_task(task_id: str) -> None:
    """worker 每 N 秒调一次：刷新 last_heartbeat_at + updated_at。"""
    factory = get_session_factory()
    now = _utcnow()
    try:
        async with factory() as s:
            row = await s.get(JobTask, task_id)
            if not row:
                return
            row.last_heartbeat_at = now
            row.updated_at = now
            await s.commit()
    except Exception as e:
        # 心跳失败只警告：DB 短暂不可用时不应阻塞 worker
        logger.debug(f"[job_task] heartbeat fail task_id={task_id[:16]}...: {type(e).__name__}: {e}")


async def update_task_progress(task_id: str, progress: dict[str, Any] | None) -> None:
    """worker 把"白名单进度"写进 progress_json（前端/恢复时读取）。"""
    if progress is None:
        return
    factory = get_session_factory()
    now = _utcnow()
    try:
        async with factory() as s:
            row = await s.get(JobTask, task_id)
            if not row:
                return
            try:
                row.progress_json = json.dumps(progress, ensure_ascii=False, default=str)
            except Exception:
                row.progress_json = json.dumps({}, ensure_ascii=False)
            row.last_heartbeat_at = now
            row.updated_at = now
            await s.commit()
    except Exception as e:
        logger.debug(f"[job_task] update_progress fail task_id={task_id[:16]}...: {type(e).__name__}: {e}")


async def finish_task(
    task_id: str,
    *,
    status: str,
    error_msg: str | None = None,
) -> None:
    """worker 终止：写终态 + finished_at + 失败时记 error_msg。"""
    if status not in ("success", "failed", "cancelled"):
        raise ValueError(f"非法终态: {status}")
    factory = get_session_factory()
    now = _utcnow()
    async with factory() as s:
        row = await s.get(JobTask, task_id)
        if not row:
            logger.debug(f"[job_task] finish_task 已不存在 task_id={task_id[:16]}...")
            return
        row.status = status
        row.finished_at = now
        row.error_msg = (error_msg or "")[:2000] if error_msg else None
        row.updated_at = now
        await s.commit()
    logger.info(
        f"[job_task] finish kind={_kind_of_task_id(task_id)} task_id={task_id} "
        f"status={status}" + (f" err={error_msg[:120]}" if error_msg else "")
    )


def _kind_of_task_id(task_id: str) -> str:
    """从 task_id 前缀还原 kind（"prepare-abc..." → "prepare"）；解析失败返回 "unknown"。"""
    try:
        return task_id.split("-", 1)[0]
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------
# 心跳协程（worker 用 try/finally 包起来）
# ---------------------------------------------------------------------

class HeartbeatContext:
    """
    上下文管理器 / 异步上下文管理器：在 with 块内周期性 heartbeat task。

    用法：
        async with HeartbeatContext(task_id) as hb:
            ... 真正的工作 ...

    cancel 时会先 flush 一次"最后一次 heartbeat"再退出，确保 DB 不被误判为孤儿。
    """

    def __init__(self, task_id: str | None, interval: float | None = None) -> None:
        self.task_id = task_id
        self.interval = (
            float(interval) if interval is not None
            else JOB_TASK_HEARTBEAT_INTERVAL_SECONDS
        )
        self._task: asyncio.Task | None = None
        self._stop_evt: asyncio.Event | None = None
        # 未注册成功的 task_id → 整个上下文就是 no-op（仍可正常 __aenter__/__aexit__）
        self._enabled: bool = bool(task_id)

    async def __aenter__(self) -> "HeartbeatContext":
        if not self._enabled:
            return self
        self._stop_evt = asyncio.Event()
        self._task = asyncio.create_task(
            self._loop(), name=f"job_task_heartbeat:{self.task_id[:16]}"
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if not self._enabled:
            return
        if self._stop_evt is not None:
            self._stop_evt.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except asyncio.TimeoutError:
                self._task.cancel()
            except Exception:
                pass
            self._task = None
        # 退出前再 heartbeat 一次（即使正在 cancelled，确保最后一次心跳尽量接近 now）
        try:
            await heartbeat_task(self.task_id)
        except Exception:
            pass

    async def _loop(self) -> None:
        # 第一次 sleep 后再开始 heartbeat，避免刚 register 完就空跑一轮
        try:
            while not (self._stop_evt and self._stop_evt.is_set()):
                try:
                    await asyncio.wait_for(
                        self._stop_evt.wait(), timeout=self.interval,
                    )
                    return  # stop 触发
                except asyncio.TimeoutError:
                    pass
                await heartbeat_task(self.task_id)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.debug(
                f"[job_task] heartbeat loop exit err={type(e).__name__}: {e}"
            )


# ---------------------------------------------------------------------
# 启动恢复 + 看门狗
# ---------------------------------------------------------------------

async def list_orphans() -> list[JobTask]:
    """
    列出当前孤儿任务：
      status = running AND
      (last_heartbeat_at IS NULL OR last_heartbeat_at < now - ORPHAN_THRESHOLD)
    """
    factory = get_session_factory()
    now = _utcnow()
    # _utcnow 返回无时区的 UTC；naive datetime.timestamp() 会按本地时区解释，
    # 使非 UTC 部署的孤儿判定阈值偏移数小时。
    cutoff_dt = now - timedelta(seconds=JOB_TASK_ORPHAN_THRESHOLD_SECONDS)
    async with factory() as s:
        q = select(JobTask).where(
            JobTask.status == "running",
        ).order_by(JobTask.created_at.asc())
        rows = list((await s.execute(q)).scalars().all())
    result: list[JobTask] = []
    for r in rows:
        if r.last_heartbeat_at is None:
            result.append(r)
            continue
        if r.last_heartbeat_at < cutoff_dt:
            result.append(r)
    return result


async def list_pending_tasks() -> list[JobTask]:
    """status=pending 的任务（理论上很少 —— 留作占位，目前都是 register 时直接 running）。"""
    factory = get_session_factory()
    async with factory() as s:
        q = select(JobTask).where(JobTask.status == "pending").order_by(
            JobTask.created_at.asc()
        )
        return list((await s.execute(q)).scalars().all())


async def mark_orphans_failed(err_prefix: str) -> int:
    """
    把已超过 ORPHAN_THRESHOLD 且没有恢复逻辑的孤儿置为 failed，
    避免未知 kind 的任务在 UI 中一直显示运行中。

    返回置为 failed 的数量。
    """
    orphans = await list_orphans()
    if not orphans:
        return 0
    factory = get_session_factory()
    now = _utcnow()
    n = 0
    async with factory() as s:
        for r in orphans:
            # recover_orphans 会先把 restart_count 加一；未知 kind 没有恢复流程，
            # 不能因此跳过兜底，否则它会永久保持 running。
            if r.kind not in RECOVERY_KINDS:
                # r 是 list_orphans() 的另一个 session 取出来的对象，本 session 不知情；
                # 用 merge 把它 attach 进来再改属性，否则 s.commit() 不会写库。
                r_attached = await s.merge(r)
                r_attached.status = "failed"
                r_attached.finished_at = now
                r_attached.error_msg = (
                    f"{err_prefix}: 任务心跳超过 {int(JOB_TASK_ORPHAN_THRESHOLD_SECONDS)}s "
                    f"未更新，且未匹配到任何恢复流程，置为 failed。请重试或联系管理员。"
                )[:2000]
                r_attached.updated_at = now
                n += 1
        if n:
            await s.commit()
    if n:
        logger.warning(
            f"[job_task] 孤儿兜底置 failed {n} 条 (threshold={int(JOB_TASK_ORPHAN_THRESHOLD_SECONDS)}s)"
        )
    return n


# 支持恢复的 kind；其它 kind 走 mark_orphans_failed 兜底
RECOVERY_KINDS: tuple[str, ...] = ("prepare", "build")


async def recover_orphans() -> dict[str, int]:
    """
    lifespan 启动 / 看门狗 周期调用：扫一遍孤儿，按 kind 调用各自的恢复函数。

    返回 {kind: re_enqueued_count}（用于日志/测试断言）。
    """
    orphans = await list_orphans()
    if not orphans:
        return {}

    by_kind: dict[str, list[JobTask]] = {}
    for o in orphans:
        by_kind.setdefault(o.kind, []).append(o)

    factory = get_session_factory()
    re_counts: dict[str, int] = {}

    async with factory() as s:
        # 标记 restart_count++ 并保持 running（直到 enqueue 内部真正接手）
        for o in orphans:
            if o.kind not in RECOVERY_KINDS:
                # 交给紧随其后的 mark_orphans_failed；不要刷新心跳，
                # 否则未知任务要再等一个孤儿阈值周期才能退出 running。
                continue
            o_attached = await s.merge(o)
            o_attached.restart_count = int(o_attached.restart_count or 0) + 1
            # 更新一次 heartbeat，避免恢复函数还没启动就被二次判为孤儿
            o_attached.last_heartbeat_at = _utcnow()
            o_attached.updated_at = _utcnow()
        await s.commit()

    for kind, rows in by_kind.items():
        n_re = 0
        if kind == "prepare":
            for o in rows:
                try:
                    if await _recover_prepare_orphan(o):
                        n_re += 1
                except Exception as e:
                    logger.warning(
                        f"[job_task] 恢复 prepare 孤儿失败 task_id={o.task_id[:16]}...: "
                        f"{type(e).__name__}: {e}"
                    )
        elif kind == "build":
            for o in rows:
                try:
                    if await _recover_build_orphan(o):
                        n_re += 1
                except Exception as e:
                    logger.warning(
                        f"[job_task] 恢复 build 孤儿失败 task_id={o.task_id[:16]}...: "
                        f"{type(e).__name__}: {e}"
                    )
        else:
            # 不在 RECOVERY_KINDS → 启动扫描/看门狗随后走 mark_orphans_failed 兜底
            n_re = 0
        if n_re:
            re_counts[kind] = n_re

    if re_counts:
        logger.info(
            f"[job_task] 孤儿恢复结果: {re_counts} (total scanned={len(orphans)})"
        )
    return re_counts


async def _recover_prepare_orphan(job: JobTask) -> bool:
    """
    恢复一个 prepare 孤儿：
      1) 取最新 Project 状态；若不是 preparing 直接置 cancelled（说明用户已手动修改）
      2) 走既有 _recover_one_preparing_project（看 DB checkpoint 自动续跑）
    返回 True 表示已 enqueue 新 task，False 表示跳过。
    """
    from .project import (
        _is_prepare_running_for,
        _recover_one_preparing_project,
        _parse_progress,
    )
    pid = job.target_id
    if _is_prepare_running_for(pid):
        logger.info(
            f"[job_task][prepare] 本进程已有 {pid[:8]}... 的 prepare 在跑，跳过恢复 task_id={job.task_id[:16]}"
        )
        return False

    factory = get_session_factory()
    async with factory() as sess:
        from ..db.models import Project
        proj = await sess.get(Project, pid)
        # job 是外部传进来的孤儿 JobTask（可能来自另一 session）；merge 后改属性才会被 commit
        j_attached = await sess.merge(job)
        if not proj:
            # 项目被删了，把这条 JobTask 置 cancelled（失败兜底）
            j_attached.status = "cancelled"
            j_attached.finished_at = _utcnow()
            j_attached.error_msg = "项目已不存在，无法恢复"
            j_attached.updated_at = _utcnow()
            await sess.commit()
            return False
        if proj.status != "preparing":
            j_attached.status = "cancelled"
            j_attached.finished_at = _utcnow()
            j_attached.error_msg = (
                f"项目当前 status={proj.status}，不是 preparing，无需恢复 prepare"
            )
            j_attached.updated_at = _utcnow()
            await sess.commit()
            return False
        prog = _parse_progress(proj)
    # 触发恢复：既有的 _recover_one_preparing_project 会 _enqueue_prepare_task
    # （进程锁 + 看门狗双重覆盖）。H-23：传播其返回值 —— 恢复上限拦截（防
    # 幽灵消耗死循环）时返回 False，不计入「已恢复」。
    return await _recover_one_preparing_project(
        proj, prog, trigger="job_task_recover"
    )


async def _recover_build_orphan(job: JobTask) -> bool:
    """
    恢复一个 build 孤儿：
      1) 取 Build 状态；终态直接覆盖 JobTask
      2) 进程内 _ACTIVE_BUILDS 没持有 → 注册后重新跑既有 _run_build_inner（已 done 章会 skip）
    返回 True 表示已 enqueue 新 task。

    B-1：旧实现只用 `build_id in _ACTIVE_BUILDS` 判断"是否已在跑"，却**从不把恢复出
    的 runner 注册进 _ACTIVE_BUILDS**，且恢复 runner 不刷新该 JobTask 心跳。于是
    JobTask 心跳持续过期 → 每个看门狗周期（默认 30s）都再次判定为孤儿 → 反复 spawn
    同一 build 的 worker：并发重复 TTS 调用与用量、章节文件 .tmp 同名互写、状态互相
    覆盖。修复：判断与注册放进同一临界区，runner 内用 HeartbeatContext 维持心跳，
    并在退出时释放锁 + 写 JobTask 终态。
    """
    from .build import (
        _ACTIVE_BUILDS,
        _RUNNING_LOCK,
        _run_build_inner,
        _unregister_active_build,
    )
    factory = get_session_factory()
    async with factory() as sess:
        from ..db.models import Build
        b = await sess.get(Build, job.target_id)
        j_attached = await sess.merge(job)
        if not b:
            j_attached.status = "cancelled"
            j_attached.finished_at = _utcnow()
            j_attached.error_msg = "Build 已不存在，无法恢复"
            j_attached.updated_at = _utcnow()
            await sess.commit()
            return False
        if b.status not in ("queued", "running"):
            j_attached.status = "cancelled"
            j_attached.finished_at = _utcnow()
            j_attached.error_msg = (
                f"Build 当前 status={b.status}，无需恢复（终态）"
            )
            j_attached.updated_at = _utcnow()
            await sess.commit()
            return False
        # 复制所需字段，session 关闭后仍可用
        build_snapshot = {
            "build_id": b.build_id,
            "project_id": b.project_id,
            "narrator_voice_id": b.narrator_voice_id,
            "speed": b.speed,
            "voice_assignments_json": b.voice_assignments_json or "",
        }
        job_task_id = job.task_id

    # 进程锁内已有同 build_id 的活跃 worker → 跳过（避免双跑）。
    # 判断与注册必须在同一临界区，否则并发/频繁的看门狗仍可能双重 spawn（B-1）。
    async with _RUNNING_LOCK:
        if build_snapshot["build_id"] in _ACTIVE_BUILDS:
            logger.info(
                f"[job_task][build] 本进程已有 build_id={build_snapshot['build_id'][:8]}... 在跑，跳过恢复"
            )
            return False
        _ACTIVE_BUILDS[build_snapshot["build_id"]] = build_snapshot["project_id"]

    # 重新跑（已 done 的 BuildArtifact 会自动跳过；cancelled 标志继续生效）
    try:
        voice_assignments = json.loads(build_snapshot["voice_assignments_json"] or "{}")
    except Exception:
        voice_assignments = {}

    async def _runner() -> None:
        final_status = "failed"
        final_error: str | None = None
        try:
            # B-1：恢复出的 runner 必须持续心跳，否则 JobTask 又被判为孤儿 → 反复 spawn
            async with HeartbeatContext(job_task_id):
                try:
                    await _run_build_inner(
                        build_id=build_snapshot["build_id"],
                        project_id=build_snapshot["project_id"],
                        voice_assignments=voice_assignments,
                        narrator_voice_id=build_snapshot["narrator_voice_id"],
                        speed=build_snapshot["speed"],
                        only_chapter_idxs=None,
                        source_build_id=None,
                    )
                    f1 = get_session_factory()
                    async with f1() as s1:
                        b_after = await s1.get(Build, build_snapshot["build_id"])
                        if b_after and b_after.status in ("success", "partial_success"):
                            final_status = "success"
                        elif b_after and b_after.status == "cancelled":
                            final_status = "cancelled"
                        elif b_after and b_after.status == "failed":
                            final_status = "failed"
                except Exception as e:
                    logger.error(
                        f"[job_task][build][runner] FAIL build_id={build_snapshot['build_id'][:8]}...: "
                        f"{type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    final_error = f"{type(e).__name__}: {e}"
                    final_status = "failed"
                    # 关键：恢复 runner 失败时也要把 Build 落成 failed，
                    # 否则 Build 会永远停在 running/packaging（前端一直显示合成中）。
                    try:
                        f2 = get_session_factory()
                        async with f2() as s2:
                            b2 = await s2.get(Build, build_snapshot["build_id"])
                            if b2 and b2.status not in (
                                "success", "partial_success", "failed", "cancelled", "paused"
                            ):
                                b2.status = "failed"
                                b2.progress_msg = (
                                    f"合成失败: {type(e).__name__}: {e}"
                                )[:200]
                                b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                                await s2.commit()
                    except Exception as e2:
                        logger.error(
                            f"[job_task][build][runner] 写 Build 失败状态失败: {e2}"
                        )
        except asyncio.CancelledError:
            final_status = "cancelled"
            final_error = "build recover worker cancelled"
            raise
        finally:
            try:
                await finish_task(job_task_id, status=final_status, error_msg=final_error)
            except Exception as e:
                logger.warning(
                    f"[job_task][build][runner] 写 JobTask 终态失败 task_id={job_task_id}: {e}"
                )
            await _unregister_active_build(
                build_snapshot["build_id"], build_snapshot["project_id"],
            )

    asyncio.create_task(_runner(), name=f"build_recover_{build_snapshot['build_id'][:8]}")
    logger.info(
        f"[job_task][build] 恢复孤儿 build_id={build_snapshot['build_id'][:8]}... "
        f"restart_count={job.restart_count}"
    )
    return True


# ---------------------------------------------------------------------
# 启动入口（lifespan 调用）
# ---------------------------------------------------------------------

_watchdog_started = False


async def _watchdog_loop() -> None:
    logger.info(
        f"[job_task][watchdog] 启动 interval={JOB_TASK_WATCHDOG_INTERVAL_SECONDS}s "
        f"orphan_threshold={JOB_TASK_ORPHAN_THRESHOLD_SECONDS}s "
        f"heartbeat_interval={JOB_TASK_HEARTBEAT_INTERVAL_SECONDS}s"
    )
    while True:
        try:
            await asyncio.sleep(JOB_TASK_WATCHDOG_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            logger.info("[job_task][watchdog] 被 Cancelled，退出。")
            return
        try:
            await recover_orphans()
        except Exception as e:
            logger.warning(
                f"[job_task][watchdog] recover 异常: {type(e).__name__}: {e}"
            )
        try:
            # 兜底：未知 kind 孤儿直接置 failed
            await mark_orphans_failed(
                err_prefix="P1 #7 watchdog"
            )
        except Exception as e:
            logger.warning(
                f"[job_task][watchdog] mark_orphans_failed 异常: {type(e).__name__}: {e}"
            )


async def _delayed_startup_scan() -> None:
    try:
        await asyncio.sleep(JOB_TASK_STARTUP_SCAN_DELAY_SECONDS)
    except asyncio.CancelledError:
        return
    try:
        re = await recover_orphans()
        if re:
            logger.info(f"[job_task][startup] 恢复孤儿任务: {re}")
    except Exception as e:
        logger.warning(
            f"[job_task][startup] recover 异常: {type(e).__name__}: {e}"
        )
    try:
        await mark_orphans_failed(err_prefix="P1 #7 startup")
    except Exception as e:
        logger.warning(
            f"[job_task][startup] mark_orphans_failed 异常: {type(e).__name__}: {e}"
        )


def ensure_job_task_watchdog_started() -> None:
    """
    lifespan startup 调用一次：起一个启动扫描 + 一个周期性看门狗协程。
    同进程内只起一次。
    """
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True
    try:
        asyncio.create_task(_delayed_startup_scan(), name="job_task-startup-scan")
        asyncio.create_task(_watchdog_loop(), name="job_task-watchdog")
        logger.info(
            f"[job_task] 启动恢复/看门狗已安排: "
            f"startup_delay={JOB_TASK_STARTUP_SCAN_DELAY_SECONDS}s "
            f"watchdog_interval={JOB_TASK_WATCHDOG_INTERVAL_SECONDS}s"
        )
    except RuntimeError:
        # 极早期调用（无事件循环）→ 静默失败，lifespan 兜底
        _watchdog_started = False
        logger.debug("[job_task] ensure_job_task_watchdog_started: 无事件循环，跳过")

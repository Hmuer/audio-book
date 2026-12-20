# -*- coding: utf-8 -*-
"""W405：小说「起名阶段」任务级接口（给前端；不动 api/naming_routes.py）。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/novel/jobs/{job_id}/names` | 槽位 + 当前名 + 候选（默认每个槽位 3 个）+ 跳过/锁定状态 |
| GET  | `/api/novel/jobs/{job_id}/names/candidates` | 候选生成（换一个/换一批；`batch` 递增；不写库） |
| POST | `/api/novel/jobs/{job_id}/names/{slot}/select` | 选名/改名（W409 两段式：改名需 `confirm=true` 才生效） |
| POST | `/api/novel/jobs/{job_id}/names/reroll` | 一键重抽（W413 两段式：默认只预览所有未锁定槽位的新名） |
| POST | `/api/novel/jobs/{job_id}/names/{slot}/lock` | 锁定/解锁槽位 |
| POST | `/api/novel/jobs/{job_id}/names/skip` | 跳过/取消跳过起名 |

候选生成复用 `services/naming`（与 `/api/naming/generate` 同一内核），不另写生成逻辑；
归属校验与 `api/novel_routes.py` 一致（owner 或 admin）。旧任务无 `name_slots_json`
时所有读写接口都走「无槽位」分支（读接口返回 `has_slots=false`，写接口 409）。

W409 两段式确认（`select`）：body `confirm` 默认 `false`。槽位已有不同的当前名
（即改名）而 `confirm != true` 时**不写库**，返回 200 + `applied=false,
requires_confirm=true` + 受影响集供前端确认；`confirm=true`（或非改名）才生效并返回
`applied=true`。非法名/锁定/重名/角色重名等错误仍在写入前抛出（错误优先，不返回
`requires_confirm`）。旧客户端不传 `confirm` 时改名不会生效，这是有意的行为变化。

W413 一键重抽（`reroll`）：`POST .../names/reroll`，body `{confirm: false}`。
对所有 `locked=false` 的槽位（`source` auto/manual 都算）按确定性 seed 重新生成推荐名
（排除当前名与项目内已有名，候选不足走既有降级链），锁定/`count>1`/生成失败的槽位
原样保留（分别回 `locked_skipped_slots` / `unsupported_slots` / `failed_slots`）。
`confirm != true` 只返回预览（`applied=false, requires_confirm=true` + `changes`）；
`confirm=true` 落库：旧名 supersede、角色名同步、有变化才 bump `names_version`、
清 `names_skipped`。重名冲突等错误在写前抛出（409 `name_conflict` /
`NAME_ASSET_CONFLICT`），**一个槽位都不写**。没有可重抽的槽位或名字无变化 →
200 `applied=true, changes=[], no_change=true`。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..db.models import CreationJob, User
from ..db.session import get_session_factory
from ..services.naming import NamingError
from ..services.naming.kinds import (
    ERROR_BANKS,
    ERROR_COUNT_RANGE,
    ERROR_INSUFFICIENT,
    ERROR_INVALID_FILTER,
    ERROR_INVALID_KIND,
    ERROR_INVALID_NAME,
    ERROR_INVALID_VALUE,
    ERROR_NAME_CONFLICT,
    ERROR_SLOT_LOCKED,
    ERROR_SURNAME,
)
from ..services.novel import names as names_mod
from ..services.ownership import is_admin_user
from .routes import get_current_user

router = APIRouter(prefix="/api/novel", tags=["novel-names"])

_STATUS_BY_CODE = {
    ERROR_INVALID_KIND: 400,
    ERROR_INVALID_FILTER: 400,
    ERROR_INVALID_VALUE: 400,
    ERROR_INVALID_NAME: 400,
    ERROR_SURNAME: 400,
    ERROR_COUNT_RANGE: 400,
    ERROR_INSUFFICIENT: 409,
    ERROR_NAME_CONFLICT: 409,
    ERROR_SLOT_LOCKED: 409,
    ERROR_BANKS: 503,
}


def _fail(exc: Exception) -> HTTPException:
    code = str(getattr(exc, "code", "") or "NAMING_ERROR")
    detail = str(getattr(exc, "detail", None) or exc)
    return HTTPException(
        status_code=_STATUS_BY_CODE.get(code, 400),
        detail={"code": code, "detail": detail},
    )


async def _job_for_user(session, job_id: str, user: User, *, writable: bool = False) -> CreationJob:
    job = await session.get(CreationJob, job_id)
    if job is None or job.content_type != "novel":
        raise HTTPException(404, "创作任务不存在")
    if is_admin_user(user):
        return job
    if job.owner_user_id != user.id:
        raise HTTPException(403, "无权操作该创作任务" if writable else "无权访问该创作任务")
    return job


def _no_slots(detail: str = "该任务没有起名槽位（旧任务走旧行为）") -> HTTPException:
    return HTTPException(409, detail={"code": "NO_NAME_SLOTS", "detail": detail})


class NameSelectReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    locked: bool | None = None
    #: W409 两段式：改名时默认只预览受影响集，显式 confirm=true 才写库生效
    confirm: bool = False


class NameLockReq(BaseModel):
    locked: bool = True


class NameSkipReq(BaseModel):
    skipped: bool = True


class NameRerollReq(BaseModel):
    #: W413 两段式：默认只预览所有未锁定槽位将要换成的名字，显式 confirm=true 才写库
    confirm: bool = False


@router.get("/jobs/{job_id}/names")
async def get_job_names(
    job_id: str,
    candidates: int = Query(default=3, ge=0, le=10),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user)
        return await names_mod.names_state(
            s, job, candidate_count=int(candidates),
            owner_user_id=job.owner_user_id,
        )


@router.get("/jobs/{job_id}/names/candidates")
async def get_slot_candidates(
    job_id: str,
    slot: str = Query(..., min_length=1, max_length=32),
    batch: int = Query(default=0, ge=0),
    count: int = Query(default=5, ge=1, le=20),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user)
        if not names_mod.job_slots(job):
            raise _no_slots()
        ctx = await names_mod.load_name_context(s, job)
        existing = [str(e.get("name")) for e in ctx["entries"] if e.get("name")]
        entry = ctx["by_slot"].get(slot)
        current = entry.get("name") if entry else None
        try:
            result = names_mod.candidates_for_slot(
                job, slot, existing_names=existing,
                batch=int(batch), count=int(count), current=current,
            )
        except names_mod.NameSlotNotFound:
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"任务没有槽位「{slot}」",
            })
        except names_mod.NameSlotUnsupported as exc:
            raise HTTPException(422, detail={"code": exc.code, "detail": str(exc)})
        except NamingError as exc:
            raise _fail(exc) from exc
    return {
        "novel_job_id": job_id,
        "naming_enabled": ctx["naming_enabled"],
        "skipped": ctx["skipped"],
        "names_version": ctx["names_version"],
        **result,
    }


@router.post("/jobs/{job_id}/names/{slot}/select")
async def select_slot_name(
    job_id: str, slot: str, req: NameSelectReq,
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user, writable=True)
        if not names_mod.job_slots(job):
            raise _no_slots()
        try:
            result = await names_mod.select_name(
                s, job, slot, req.name, locked=req.locked,
                actor_user_id=user.id, confirm=bool(req.confirm),
            )
        except names_mod.NameSlotNotFound:
            await s.rollback()
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"任务没有槽位「{slot}」",
            })
        except names_mod.NameAssetConflict as exc:
            await s.rollback()
            raise HTTPException(409, detail={"code": exc.code, "detail": str(exc)})
        except names_mod.NameSlotUnsupported as exc:
            await s.rollback()
            raise HTTPException(422, detail={"code": exc.code, "detail": str(exc)})
        except NamingError as exc:
            await s.rollback()
            raise _fail(exc) from exc
        except Exception:
            await s.rollback()
            raise
    return {"novel_job_id": job_id, **result}


@router.post("/jobs/{job_id}/names/{slot}/lock")
async def lock_slot_name(
    job_id: str, slot: str, req: NameLockReq,
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user, writable=True)
        if not names_mod.job_slots(job):
            raise _no_slots()
        try:
            result = await names_mod.lock_name(
                s, job, slot, bool(req.locked),
                owner_user_id=job.owner_user_id,
            )
        except names_mod.NameSlotNotFound:
            await s.rollback()
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"任务没有槽位「{slot}」",
            })
        except names_mod.NameSlotUnsupported as exc:
            await s.rollback()
            raise HTTPException(422, detail={"code": exc.code, "detail": str(exc)})
        except NamingError as exc:
            await s.rollback()
            raise _fail(exc) from exc
        except Exception:
            await s.rollback()
            raise
    return {"novel_job_id": job_id, **result}


@router.post("/jobs/{job_id}/names/skip")
async def skip_job_names(
    job_id: str, req: NameSkipReq,
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user, writable=True)
        if not names_mod.job_slots(job):
            raise _no_slots()
        await names_mod.skip_names(s, job, bool(req.skipped), commit=True)
        skipped = bool(req.skipped)
    # 取消跳过且起名开启时，立刻补齐缺失槽位的推荐名（幂等；不阻塞）
    if not skipped:
        await names_mod.ensure_names_for_job(job_id)
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user)
        state = await names_mod.names_state(
            s, job, candidate_count=0,
            owner_user_id=job.owner_user_id,
        )
    return {
        "novel_job_id": job_id,
        "names_skipped": state["names_skipped"],
        "skipped": state["skipped"],
        "names_version": state["names_version"],
        "slots": state["slots"],
        "unresolved_slots": state["unresolved_slots"],
        "unsupported_slots": state["unsupported_slots"],
    }


@router.post("/jobs/{job_id}/names/reroll")
async def reroll_job_names(
    job_id: str, req: NameRerollReq | None = None,
    user: User = Depends(get_current_user),
):
    """W413 一键重抽：所有未锁定槽位重新生成推荐名（两段式确认）。

    body `{confirm: false}`（可省，默认 false）：

    - `confirm != true` → 200 预览：`applied=false, requires_confirm=true`，
      `changes[{slot,kind,kind_label,label,role,old_name,new_name,...}]`、
      `locked_skipped_slots`、`unsupported_slots`、`failed_slots`、
      `affected_chapter_idxs`、`affected_outline_paths`（**不写库、不 bump**）；
    - `confirm=true` → 按同一 seed 复算并落库：`applied=true`、`names_version` 新值、
      `updated_characters`、`invalidations`、`stale_after_rename`；
    - 没有可重抽的槽位 / 名字无变化 → 200 `applied=true, changes=[], no_change=true`；
    - 重名冲突（含角色重名）→ 409（`name_conflict` / `NAME_ASSET_CONFLICT`），
      **一个槽位都不写**；锁定槽位不参与重抽，不会因此 409。
    """
    factory = get_session_factory()
    async with factory() as s:
        job = await _job_for_user(s, job_id, user, writable=True)
        if not names_mod.job_slots(job):
            raise _no_slots()
        try:
            result = await names_mod.reroll_names(
                s, job, confirm=bool(req.confirm) if req is not None else False,
                actor_user_id=user.id, owner_user_id=job.owner_user_id,
            )
        except names_mod.NameAssetConflict as exc:
            await s.rollback()
            raise HTTPException(409, detail={"code": exc.code, "detail": str(exc)})
        except names_mod.NameSlotUnsupported as exc:
            await s.rollback()
            raise HTTPException(422, detail={"code": exc.code, "detail": str(exc)})
        except NamingError as exc:
            await s.rollback()
            raise _fail(exc) from exc
        except Exception:
            await s.rollback()
            raise
    return {"novel_job_id": job_id, **result}

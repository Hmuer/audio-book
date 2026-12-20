# -*- coding: utf-8 -*-
"""W399：漫剧「起名阶段」项目级接口（给前端；不动 api/naming_routes.py）。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/drama/projects/{drama_id}/names` | 槽位 + 当前名 + 候选（默认每个槽位 3 个）+ 跳过/锁定状态 |
| GET  | `/api/drama/projects/{drama_id}/names/candidates` | 候选生成（换一个/换一批；`batch` 递增；不写库） |
| POST | `/api/drama/projects/{drama_id}/names/{slot}/select` | 选名/改名（写台账；改名 bump names_version + 失效） |
| POST | `/api/drama/projects/{drama_id}/names/{slot}/lock` | 锁定/解锁槽位 |
| POST | `/api/drama/projects/{drama_id}/names/skip` | 跳过/取消跳过起名 |

候选生成直接复用 `services/naming`（与 `/api/naming/generate` 同一内核/Kinds），
不另写一套生成逻辑；归属校验与 `drama_routes` 一致（owner 或 admin）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..db.models import DramaProject, User
from ..db.session import get_session_factory
from ..services.drama import names as names_mod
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
from ..services.ownership import is_admin_user
from .routes import get_current_user

router = APIRouter(prefix="/api/drama", tags=["drama-names"])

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


async def _project_for_user(session, drama_id: str, user: User) -> DramaProject:
    project = await session.get(DramaProject, drama_id)
    if project is None:
        raise HTTPException(404, "漫剧项目不存在")
    if is_admin_user(user) or project.owner_user_id == user.id:
        return project
    raise HTTPException(403, "无权访问该漫剧项目")


class NameSelectReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    locked: bool | None = None


class NameLockReq(BaseModel):
    locked: bool = True


class NameSkipReq(BaseModel):
    skipped: bool = True


@router.get("/projects/{drama_id}/names")
async def get_project_names(
    drama_id: str,
    candidates: int = Query(default=3, ge=0, le=10),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        return await names_mod.names_state(
            s, project, candidate_count=int(candidates),
            owner_user_id=project.owner_user_id,
        )


@router.get("/projects/{drama_id}/names/candidates")
async def get_slot_candidates(
    drama_id: str,
    slot: str = Query(..., min_length=1, max_length=32),
    batch: int = Query(default=0, ge=0),
    count: int = Query(default=5, ge=1, le=20),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        if not names_mod.project_slots(project):
            raise HTTPException(409, detail={
                "code": "NO_NAME_SLOTS",
                "detail": "该项目没有起名槽位（旧项目走旧行为）",
            })
        ctx = await names_mod.load_name_context(s, project)
        existing = [str(e.get("name")) for e in ctx["entries"] if e.get("name")]
        entry = ctx["by_slot"].get(slot)
        current = entry.get("name") if entry else None
        try:
            result = names_mod.candidates_for_slot(
                project, slot, existing_names=existing,
                batch=int(batch), count=int(count), current=current,
            )
        except names_mod.NameSlotNotFound:
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"项目没有槽位「{slot}」",
            })
        except names_mod.NameSlotUnsupported as exc:
            raise HTTPException(422, detail={
                "code": exc.code, "detail": str(exc),
            })
        except NamingError as exc:
            raise _fail(exc) from exc
    return {
        "drama_id": drama_id,
        "naming_enabled": ctx["naming_enabled"],
        "skipped": ctx["skipped"],
        "names_version": ctx["names_version"],
        **result,
    }


@router.post("/projects/{drama_id}/names/{slot}/select")
async def select_slot_name(
    drama_id: str, slot: str, req: NameSelectReq,
    user: User = Depends(get_current_user),
):
    from ..services.drama import content_versions as versions_mod

    # W231 口径：先在事务外幂等补齐内容版本/失效表，避免与业务写事务抢 SQLite 写锁
    await versions_mod.ensure_content_schema()
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        if not names_mod.project_slots(project):
            raise HTTPException(409, detail={
                "code": "NO_NAME_SLOTS",
                "detail": "该项目没有起名槽位（旧项目走旧行为）",
            })
        try:
            result = await names_mod.select_name(
                s, project, slot, req.name, locked=req.locked,
                actor_user_id=user.id,
            )
        except names_mod.NameSlotNotFound:
            await s.rollback()
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"项目没有槽位「{slot}」",
            })
        except names_mod.NameAssetConflict as exc:
            await s.rollback()
            raise HTTPException(409, detail={
                "code": exc.code, "detail": str(exc),
            })
        except names_mod.NameSlotUnsupported as exc:
            await s.rollback()
            raise HTTPException(422, detail={
                "code": exc.code, "detail": str(exc),
            })
        except NamingError as exc:
            await s.rollback()
            raise _fail(exc) from exc
        except Exception:
            await s.rollback()
            raise
    return {"drama_id": drama_id, **result}


@router.post("/projects/{drama_id}/names/{slot}/lock")
async def lock_slot_name(
    drama_id: str, slot: str, req: NameLockReq,
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        try:
            result = await names_mod.lock_name(
                s, project, slot, bool(req.locked),
                owner_user_id=project.owner_user_id,
            )
        except names_mod.NameSlotNotFound:
            await s.rollback()
            raise HTTPException(404, detail={
                "code": "NAME_SLOT_NOT_FOUND",
                "detail": f"项目没有槽位「{slot}」",
            })
        except names_mod.NameSlotUnsupported as exc:
            await s.rollback()
            raise HTTPException(422, detail={
                "code": exc.code, "detail": str(exc),
            })
        except NamingError as exc:
            await s.rollback()
            raise _fail(exc) from exc
        except Exception:
            await s.rollback()
            raise
    return {"drama_id": drama_id, **result}


@router.post("/projects/{drama_id}/names/skip")
async def skip_project_names(
    drama_id: str, req: NameSkipReq,
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        await names_mod.skip_names(s, project, bool(req.skipped), commit=True)
        skipped = bool(req.skipped)
    # 取消跳过且起名开启时，立刻补齐缺失槽位的推荐名（幂等；不阻塞）
    if not skipped:
        await names_mod.ensure_names_for_project(drama_id)
    factory = get_session_factory()
    async with factory() as s:
        project = await _project_for_user(s, drama_id, user)
        state = await names_mod.names_state(
            s, project, candidate_count=0,
            owner_user_id=project.owner_user_id,
        )
    return {
        "drama_id": drama_id,
        "names_skipped": state["names_skipped"],
        "skipped": state["skipped"],
        "names_version": state["names_version"],
        "slots": state["slots"],
        "unresolved_slots": state["unresolved_slots"],
        "unsupported_slots": state["unsupported_slots"],
    }

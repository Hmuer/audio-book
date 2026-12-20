"""漫剧内容编辑 / 版本 / 失效接口（P1+P2 · 后端·漫剧 A）。

契约：`docs/research/drama-2026-12/contracts-editing-versioning-qa.md` §A.2/§B.3/§A.5

端点（前端只用这一套）：
    GET    /api/drama/content/{target_type}/{target_id}               当前内容 + ETag
    PATCH  /api/drama/content/{target_type}/{target_id}               保存新版本（409 并发）
    GET    /api/drama/content/{target_type}/{target_id}/versions      版本列表
    GET    /api/drama/content/{target_type}/{target_id}/versions/{v}  某一版正文
    POST   /api/drama/content/{target_type}/{target_id}/rollback      回滚（生成新版本）
    GET    /api/drama/projects/{drama_id}/invalidations               待处理失效
    POST   /api/drama/content-invalidations/{id}/resolve              三选一决定
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..db.models import (
    DramaAsset,
    DramaAssetState,
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaVolume,
    User,
)
from ..db.session import get_session_factory
from ..services.drama import content_invalidation as invalidation_mod
from ..services.drama import content_versions as versions_mod
from ..services.drama.content_versions import (
    ContentError,
    ContentInvalid,
    ContentLocked,
    ContentNotFound,
    ContentVersionConflict,
    ContentVersionRequired,
    TARGET_TYPES,
)
from .routes import get_current_user, is_admin_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/drama", tags=["drama"])


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------

class ContentPatchReq(BaseModel):
    # 契约写 ≥1，但「首次保存」当前版本就是 0；0 必须合法（否则新建内容无法保存）
    expected_version: int | None = Field(default=None, ge=0)
    content: dict[str, Any]
    edit_note: str | None = Field(default=None, max_length=512)
    lock: bool | None = None
    # W210：target_id 不是卷主键时的降级定位（前端已按契约切真接口，这里是兜底）
    volume_seq: int | None = Field(default=None, ge=1)
    drama_id: str | None = Field(default=None, max_length=64)


class RollbackReq(BaseModel):
    to_version: int = Field(..., ge=1)
    expected_version: int | None = Field(default=None, ge=1)
    edit_note: str | None = Field(default=None, max_length=512)


class ResolveReq(BaseModel):
    decision: str
    episode_ids: list[str] | None = None
    note: str | None = Field(default=None, max_length=512)


# ---------------------------------------------------------------------------
# 目标解析 + 鉴权
# ---------------------------------------------------------------------------

def _http_of(exc: ContentError) -> HTTPException:
    detail: dict[str, Any] = {"detail": str(exc), "code": exc.code}
    if isinstance(exc, ContentVersionConflict):
        detail.update({
            "current_version": exc.current_version,
            "current_content_hash": exc.current_hash,
            "current_updated_at": exc.current_updated_at,
            "etag": versions_mod.make_etag(exc.current_version, exc.current_hash or ""),
        })
    elif isinstance(exc, ContentLocked):
        detail["current_version"] = exc.current_version
        detail["locked_by"] = "human"
    return HTTPException(status_code=exc.status, detail=detail)


def _check_owner(user: User, owner_user_id: int | None) -> None:
    if is_admin_user(user):
        return
    if owner_user_id == user.id:
        return
    raise HTTPException(403, "无权访问该漫剧内容")


async def _resolve_target(
    s, target_type: str, target_id: str, user: User, *,
    volume_seq: int | None = None, drama_id_hint: str | None = None,
) -> tuple[str, str]:
    """按 target_type 定位对象，校验归属，返回 `(drama_id, 生效 target_id)`。

    W210 补两条降级路径（前端拿不到主键时的兜底，旧调用不受影响）：

    - `volume_outline`：target_id 不是卷主键时，用 `volume_seq` 按 `(drama_id, seq)`
      定位；`drama_id_hint` 缺失且多项目同序号时 422，要求带 `drama_id`（不猜）。
    - `asset_state`：target_id 不是状态主键时按资产 id 兜底，取其 default 状态
      （没有就懒建 v1），返回的生效 id 是**状态主键**（版本表才一致）。
    """
    if target_type not in TARGET_TYPES:
        raise HTTPException(422, f"未知 target_type：{target_type}")
    try:
        tid = int(target_id)
    except (TypeError, ValueError):
        tid = 0

    if target_type == "project_outline":
        p = await s.get(DramaProject, target_id)
        if p is None:
            raise HTTPException(404, detail={
                "detail": "漫剧项目不存在", "code": "CONTENT_NOT_FOUND"})
        _check_owner(user, p.owner_user_id)
        return p.id, str(p.id)

    if target_type == "asset_profile":
        a = await s.get(DramaAsset, tid)
        if a is None:
            raise HTTPException(404, detail={
                "detail": "资产不存在", "code": "CONTENT_NOT_FOUND"})
        _check_owner(user, a.owner_user_id)
        return a.drama_id, str(a.id)

    if target_type == "asset_state":
        from ..services.drama import asset_states as asset_states_mod

        st = await s.get(DramaAssetState, tid) if tid else None
        if st is not None:
            asset = await s.get(DramaAsset, int(st.asset_id))
            if asset is None:
                raise HTTPException(404, detail={
                    "detail": "资产不存在", "code": "CONTENT_NOT_FOUND"})
            _check_owner(user, asset.owner_user_id)
            return asset.drama_id, str(st.id)
        asset = await s.get(DramaAsset, tid) if tid else None
        if asset is not None:
            _check_owner(user, asset.owner_user_id)
            # 无 states 的资产：按 default 状态懒建一行（与出图链路同一函数），
            # 保证 GET/PATCH 用同一个稳定主键（否则 GET 拿到的 id 存不进去）。
            st = await asset_states_mod.ensure_default_state(s, asset)
            await s.commit()
            return asset.drama_id, str(st.id)
        raise HTTPException(404, detail={
            "detail": "角色状态不存在", "code": "CONTENT_NOT_FOUND"})

    if target_type == "volume_outline":
        v = await s.get(DramaVolume, target_id)
        if v is None and volume_seq is not None:
            q = select(DramaVolume).where(DramaVolume.seq == int(volume_seq))
            if drama_id_hint:
                q = q.where(DramaVolume.drama_id == str(drama_id_hint))
            rows = list((await s.execute(q)).scalars().all())
            if len(rows) > 1:
                raise HTTPException(422, detail={
                    "detail": "同卷序号命中多个项目，请带 drama_id 再请求",
                    "code": "CONTENT_TARGET_AMBIGUOUS",
                })
            if not rows:
                raise HTTPException(404, detail={
                    "detail": f"卷不存在（seq={volume_seq}）",
                    "code": "CONTENT_NOT_FOUND"})
            v = rows[0]
        if v is None:
            raise HTTPException(404, detail={
                "detail": "卷不存在", "code": "CONTENT_NOT_FOUND"})
        project = await s.get(DramaProject, v.drama_id)
        _check_owner(user, project.owner_user_id if project else None)
        return v.drama_id, str(v.id)

    if target_type in ("episode_outline", "episode_script"):
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise HTTPException(404, detail={
                "detail": "集不存在", "code": "CONTENT_NOT_FOUND"})
        _check_owner(user, ep.owner_user_id)
        return ep.drama_id, str(ep.id)

    if target_type == "shot_prompts":
        shot = await s.get(DramaShot, tid)
        if shot is None:
            raise HTTPException(404, detail={
                "detail": "分镜不存在", "code": "CONTENT_NOT_FOUND"})
        _check_owner(user, shot.owner_user_id)
        return shot.drama_id, str(shot.id)

    raise HTTPException(422, f"未知 target_type：{target_type}")


def _require_version(result: dict | None):
    """版本表缺失时 append 会降级返回 None；路由层明确 503 而不是 500。"""
    if result is None:
        raise HTTPException(
            503, detail={"detail": "内容版本表未就绪", "code": "CONTENT_SCHEMA_MISSING"},
        )
    return result


def _expected_from_request(req_expected: int | None, request: Request) -> int:
    """expected_version 或 If-Match 必须给一个（契约 B.3）。"""
    if req_expected is not None:
        return int(req_expected)
    if_match = (request.headers.get("if-match") or "").strip().strip('"')
    if if_match.startswith("v") and "-" in if_match:
        try:
            return int(if_match.split("-", 1)[0][1:])
        except ValueError:
            pass
    raise ContentVersionRequired(
        "保存必须带 expected_version 或 If-Match（不接受无条件覆盖）"
    )


# ---------------------------------------------------------------------------
# GET 当前内容
# ---------------------------------------------------------------------------

@router.get("/content/{target_type}/{target_id}")
async def get_content(target_type: str, target_id: str, response: Response,
                      volume_seq: int | None = Query(default=None, ge=1),
                      drama_id: str | None = Query(default=None, max_length=64),
                      user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        drama, tid = await _resolve_target(
            s, target_type, target_id, user,
            volume_seq=volume_seq, drama_id_hint=drama_id,
        )
        try:
            cur = await versions_mod.get_current(s, drama, target_type, tid)
        except ContentError as e:
            raise _http_of(e) from e
        if target_type in ("asset_profile", "asset_state"):
            # W231：资产的 GET 以**业务表当前值**为准（版本快照只记录被提交过的键；
            # 例如某次保存没带 voice，快照就缺 voice，但业务表仍是完整真值）。
            # ETag/version 仍来自版本行，语义不变：内容=当前真值、version=最后落库版本。
            try:
                current_business = await versions_mod.read_business_content(
                    s, drama, target_type, tid,
                )
                cur = {**cur, "content": current_business}
            except ContentError:
                pass
        try:
            stale = await invalidation_mod.stale_state(s, drama, target_type, tid)
        except Exception as e:  # noqa: BLE001 - 徽标算不出来不能拖垮读内容
            logger.warning("[drama.content] stale 计算失败 %s/%s: %s: %s",
                           target_type, tid, type(e).__name__, e)
            stale = None
        response.headers["ETag"] = cur["etag"]
        payload = {
            "target_type": target_type, "target_id": tid,
            "drama_id": drama, "stale": stale, **cur,
        }
        if target_type == "episode_script":
            # W346：可读剧本投影（分场正文 + 逐镜台词），只读字段，不进版本/不影响保存
            try:
                from ..services.drama import script_view

                payload["script_text"] = await script_view.render_episode_script(
                    s, drama, tid,
                )
            except Exception as e:  # noqa: BLE001 - 投影失败不能拖垮读内容
                logger.warning("[drama.content] script_text 投影失败 %s: %s: %s",
                               tid, type(e).__name__, e)
        return payload


# ---------------------------------------------------------------------------
# PATCH 保存
# ---------------------------------------------------------------------------

@router.patch("/content/{target_type}/{target_id}")
async def patch_content(target_type: str, target_id: str, req: ContentPatchReq,
                        request: Request, user: User = Depends(get_current_user)):
    # W231：先在事务外补齐内容版本/失效表（幂等）。否则首次保存时 on_content_saved
    # 会另开一条连接 CREATE INDEX，与本请求未提交的写事务抢 SQLite 写锁。
    await versions_mod.ensure_content_schema()
    factory = get_session_factory()
    async with factory() as s:
        drama, tid = await _resolve_target(
            s, target_type, target_id, user,
            volume_seq=req.volume_seq, drama_id_hint=req.drama_id,
        )
        try:
            expected = _expected_from_request(req.expected_version, request)
            # W399：分集剧本提交入口拦截残留占位符（NAMING_ENABLED=false 同样拦）
            if target_type == "episode_script":
                from ..services.drama import names as names_mod

                residues = names_mod.scan_content_value(req.content)
                if residues:
                    raise HTTPException(status_code=422, detail={
                        "detail": names_mod.residue_message(residues),
                        "code": "PLACEHOLDER_RESIDUE",
                        "placeholders": residues[:20],
                    })
            result = await versions_mod.append_content_version(
                s, drama_id=drama, target_type=target_type,
                target_id=tid, content=req.content,
                source="human", expected_version=expected,
                # W218：人工保存记录「基于哪一版」（v0 首次保存 base=0 也是合法值）
                base_version=int(expected),
                edit_note=req.edit_note, actor_user_id=user.id,
                locked=True if req.lock is None else bool(req.lock),
            )
            result = _require_version(result)
            invalidation = await invalidation_mod.on_content_saved(
                s, drama_id=drama, target_type=target_type, target_id=tid,
                version_id=int(result["version"] or 0),
            )
            await s.commit()
        except ContentError as e:
            await s.rollback()
            raise _http_of(e) from e
        except HTTPException:
            await s.rollback()
            raise
        return {
            "target_type": target_type, "target_id": tid,
            "stale": True,
            "version": result["version"],
            "content_hash": result["content_hash"],
            "etag": result["etag"],
            "source": "human",
            "locked": bool(result["locked"]),
            "invalidation": invalidation,
        }


# ---------------------------------------------------------------------------
# 版本列表 / 单版 / 回滚
# ---------------------------------------------------------------------------

@router.get("/content/{target_type}/{target_id}/versions")
async def list_versions(target_type: str, target_id: str,
                        page: int = Query(1, ge=1),
                        page_size: int = Query(20, ge=1, le=100),
                        user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        drama, tid = await _resolve_target(s, target_type, target_id, user)
        data = await versions_mod.list_versions(
            s, drama, target_type, tid,
            page=page, page_size=page_size,
        )
        return {"target_type": target_type, "target_id": tid, **data}


@router.get("/content/{target_type}/{target_id}/versions/{version}")
async def get_version(target_type: str, target_id: str, version: int,
                      user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        drama, tid = await _resolve_target(s, target_type, target_id, user)
        try:
            data = await versions_mod.get_version(
                s, drama, target_type, tid, version,
            )
        except ContentError as e:
            raise _http_of(e) from e
        return {"target_type": target_type, "target_id": tid, **data}


@router.post("/content/{target_type}/{target_id}/rollback")
async def rollback_content(target_type: str, target_id: str, req: RollbackReq,
                           request: Request, user: User = Depends(get_current_user)):
    await versions_mod.ensure_content_schema()
    factory = get_session_factory()
    async with factory() as s:
        drama, tid = await _resolve_target(s, target_type, target_id, user)
        try:
            expected = _expected_from_request(req.expected_version, request)
            # W399：回滚到的旧版本同样不得带残留占位符（仅分集剧本）
            if target_type == "episode_script":
                from ..services.drama import names as names_mod

                target = await versions_mod.get_version(
                    s, drama, target_type, tid, int(req.to_version),
                )
                residues = names_mod.scan_content_value(target.get("content"))
                if residues:
                    raise HTTPException(status_code=422, detail={
                        "detail": names_mod.residue_message(residues),
                        "code": "PLACEHOLDER_RESIDUE",
                        "placeholders": residues[:20],
                    })
            result = await versions_mod.rollback_content(
                s, drama_id=drama, target_type=target_type,
                target_id=tid, to_version=int(req.to_version),
                expected_version=expected, actor_user_id=user.id,
                edit_note=req.edit_note,
            )
            result = _require_version(result)
            invalidation = await invalidation_mod.on_content_saved(
                s, drama_id=drama, target_type=target_type, target_id=tid,
                version_id=int(result["version"] or 0),
            )
            await s.commit()
        except ContentError as e:
            await s.rollback()
            raise _http_of(e) from e
        except HTTPException:
            await s.rollback()
            raise
        return {
            "target_type": target_type, "target_id": tid,
            "version": result["version"], "content_hash": result["content_hash"],
            "etag": result["etag"], "source": "rollback",
            "base_version": req.to_version,
            "invalidation": invalidation,
        }


# ---------------------------------------------------------------------------
# 失效：列表 + 三选一
# ---------------------------------------------------------------------------

@router.get("/projects/{drama_id}/invalidations")
async def list_invalidations(drama_id: str, status: str = Query("pending"),
                             user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        if project is None:
            raise HTTPException(404, "漫剧项目不存在")
        _check_owner(user, project.owner_user_id)
        items = await invalidation_mod.list_pending(s, drama_id, status=status)
        return {"drama_id": drama_id, "status": status, "items": items}


@router.post("/content-invalidations/{invalidation_id}/resolve")
async def resolve_invalidation(invalidation_id: int, req: ResolveReq,
                               user: User = Depends(get_current_user)):
    await versions_mod.ensure_content_schema()
    factory = get_session_factory()
    async with factory() as s:
        try:
            inv = await invalidation_mod.get_invalidation(s, invalidation_id)
            project = await s.get(DramaProject, inv["drama_id"])
            if project is None:
                raise HTTPException(404, "漫剧项目不存在")
            _check_owner(user, project.owner_user_id)
            result = await invalidation_mod.resolve_invalidation(
                s, invalidation_id, decision=req.decision,
                episode_ids=req.episode_ids, note=req.note, user_id=user.id,
            )
            await s.commit()
        except invalidation_mod.InvalidationError as e:
            await s.rollback()
            raise HTTPException(status_code=e.status,
                                detail={"detail": str(e), "code": e.code}) from e
        except HTTPException:
            await s.rollback()
            raise
        return result

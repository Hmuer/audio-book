"""AI 漫剧 REST 路由（§7 全部 13 组接口）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import shutil
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, model_validator, Field
from sqlalchemy import delete, func, select, text, update

from ..core.config import get_active, settings
from ..db.models import (
    DramaAsset,
    DramaAssetState,
    DramaAuthorization,
    DramaEpisode,
    DramaFact,
    DramaFactUsage,
    DramaGenerationTask,
    DramaProject,
    DramaQueueItem,
    DramaShot,
    DramaShotCandidate,
    DramaUsage,
    DramaVolume,
    User,
)
from ..db.session import get_session_factory
from ..services import drama as drama_service
from ..services.drama import archive as drama_archive
from ..services.drama import completeness
from ..services.drama import scenes as scenes_mod
from ..services.drama import queue as drama_queue
from ..services.drama import volumes as volumes_service
from ..services.drama.shots import shot_blocked_fields
from ..services.drama.util import jdump, jload
from ..services.ownership import is_admin_user
from ..services.storage import get_storage, media_key
from ..services.purge import purge_drama
from .routes import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/drama", tags=["drama"], dependencies=[Depends(get_current_user)]
)
# 下载路由单独挂：浏览器 <a href> 无法带 Authorization 头，入口自己校验 ticket 或 Bearer。
# 其余 /api/drama 路由仍由上面 router 的全局登录依赖保护。
ticket_router = APIRouter(prefix="/api/drama", tags=["drama"])
_optional_bearer = HTTPBearer(auto_error=False)

_DOWNLOAD_TICKET_TTL = 60
_DOWNLOAD_VARIANTS = ("storyboard", "full")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _dt(v) -> str | None:
    return v.isoformat(sep=" ", timespec="seconds") if v else None


async def _get_checked(session, drama_id: str, user: User) -> DramaProject:
    project = await session.get(DramaProject, drama_id)
    if project is None:
        raise HTTPException(404, "漫剧项目不存在")
    if is_admin_user(user):
        return project
    if project.owner_user_id == user.id:
        return project
    raise HTTPException(403, "无权访问该漫剧项目")


async def _get_episode_checked(session, ep_id: str, user: User) -> DramaEpisode:
    ep = await session.get(DramaEpisode, ep_id)
    if ep is None:
        raise HTTPException(404, "集不存在")
    if is_admin_user(user):
        return ep
    if ep.owner_user_id == user.id:
        return ep
    raise HTTPException(403, "无权访问该集")


async def _get_asset_checked(session, asset_id: int, user: User) -> DramaAsset:
    a = await session.get(DramaAsset, asset_id)
    if a is None:
        raise HTTPException(404, "资产不存在")
    if is_admin_user(user):
        return a
    if a.owner_user_id == user.id:
        return a
    raise HTTPException(403, "无权访问该资产")


async def _get_shot_checked(session, shot_id: int, user: User) -> DramaShot:
    s = await session.get(DramaShot, shot_id)
    if s is None:
        raise HTTPException(404, "分镜不存在")
    if is_admin_user(user):
        return s
    if s.owner_user_id == user.id:
        return s
    raise HTTPException(403, "无权访问该分镜")


def _drama_enabled() -> None:
    if not settings.DRAMA_ENABLED:
        raise HTTPException(404, "AI 漫剧功能未启用")


def _json_or_none(raw: str | None):
    if not raw:
        return None
    try:
        import json as _json

        return _json.loads(raw)
    except (TypeError, ValueError):
        return None


_EMPTY_QA_FLAGS = {
    "incomplete": 0, "blocked": 0, "unknown": 0, "pass": 0, "attention": False,
}


def _episode_public(ep: DramaEpisode) -> dict:
    return {
        "id": ep.id, "idx": ep.idx, "title": ep.title, "status": ep.status,
        "duration_actual_sec": ep.duration_actual_sec, "video_status": ep.video_status,
        "shots_version": ep.shots_version, "error": ep.error,
        "synopsis": ep.synopsis, "prev_summary": ep.prev_summary,
        "script_json": _json_or_none(ep.script_json),
        # W304：scenes_json 落库为 v2 包装（scenes + 生成时快照）；API 仍返回数组给前端，
        # 快照另用 scenes_snapshot 透出（只读）
        "scenes_json": scenes_mod.load_scenes(ep.scenes_json) or None,
        "scenes_snapshot": scenes_mod.load_snapshot(ep.scenes_json) or None,
        # 三层大纲 / 千集结构（W66，附加字段）
        "volume_id": getattr(ep, "volume_id", None),
        "logline": getattr(ep, "logline", None),
        "text_status": getattr(ep, "text_status", "draft") or "draft",
        "media_status": drama_service.episode_media_status(ep),
        "outline_json": _json_or_none(getattr(ep, "outline_json", None)),
        "continuity_state_json": _json_or_none(getattr(ep, "continuity_state_json", None)),
        # W107：结构重复风险报告（只读，与 error 分开）
        "risk_warn_json": _json_or_none(getattr(ep, "risk_warn_json", None)),
    }


def _shot_public(s: DramaShot, overrides: tuple[str, str] = ("", "")) -> dict:
    """分镜公开字段。`overrides=(image_override, video_override)` 由调用方批量查好传入。

    W234：新增只读 `image_qa` / `image_prompt_version` / `image_prompt_override` /
    `image_prompt_effective`——页面据此显示质检结论与「人工稿是否生效」，不改任何旧字段。
    """
    image_override, _video_override = overrides
    ai_prompt = s.image_prompt or ""
    return {
        "id": s.id, "idx": s.idx, "scene_no": s.scene_no, "scene_desc": s.scene_desc,
        "asset_ids": jload(s.asset_ids_json, []), "scene_asset_id": s.scene_asset_id,
        "emotion": s.emotion, "camera_move": s.camera_move, "duration_sec": s.duration_sec,
        "lines": jload(s.lines_json, []),
        "image_path": s.image_path, "image_status": s.image_status, "image_seed": s.image_seed,
        # 双语 prompt 三段容器（阶段 1 只透出，不改 prompt 生成逻辑）
        "image_prompt": s.image_prompt,
        "video_prompt": getattr(s, "video_prompt", None),
        "prompt_json": {"style_lock": "", "content_cn": "", "negative": ""},
        # W86 镜头语言
        "shot_size": getattr(s, "shot_size", ""),
        "character_action": getattr(s, "character_action", ""),
        "scene_tags": jload(getattr(s, "scene_tags", "[]"), []),
        "lighting_and_atmosphere": getattr(s, "lighting_and_atmosphere", ""),
        "audio_effects": getattr(s, "audio_effects", ""),
        "shot_language_json": jload(getattr(s, "shot_language_json", "{}"), {}),
        # W123 站位与视线（顶层列是 normalized 的 JSON 投影；老数据 {} 由渲染期补默认）
        "staging": jload(getattr(s, "staging", "{}"), {}),
        "eyeline": jload(getattr(s, "eyeline", "{}"), {}),
        "audio_path": s.audio_path, "audio_status": s.audio_status,
        "audio_warn": s.audio_warn,
        "speaker_warnings": jload(s.speaker_warn_json, []),
        "video_path": s.video_path, "video_status": s.video_status, "video_task_id": s.video_task_id,
        "error": s.error,
        # W219：结构化 blocked 原因（新前端只认这两个字段；error 保留兼容）
        **shot_blocked_fields(s),
        # W234：质检与提示词只读视图
        "image_qa": jload(getattr(s, "image_qa_json", "") or "{}", {}),
        "image_prompt_version": getattr(s, "image_prompt_version", None),
        "image_prompt_override": image_override or "",
        "image_prompt_effective": (image_override.strip() or ai_prompt),
    }


# =====================================================================
# 7.1 / 7.2 项目列表、创建、编辑
# =====================================================================

class CreateDramaReq(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    logline: str = Field(default="", max_length=512)
    audience: str | None = Field(default=None, max_length=32)
    genre_major: str | None = Field(default=None, max_length=64)
    genre_minor: str | None = Field(default=None, max_length=64)
    theme: str | None = Field(default=None, max_length=8000)
    hook: str | None = Field(default=None, max_length=1024)
    protagonist_json: str = Field(default="{}", max_length=8000)
    style: str = Field(default="2D国漫厚涂", max_length=128)
    episodes_target: int = Field(default=10, ge=1, le=1000)
    duration_target_sec: int = Field(default=90, ge=30, le=600)
    aspect_ratio: str = Field(default="9:16", pattern="^(9:16|16:9)$")
    source_inspiration_id: int | None = Field(default=None)
    source_type: str = Field(default="manual", pattern="^(manual|inspiration|novel)$")
    script_source_text: str | None = Field(default=None, max_length=50000)
    narrator_voice_id: str | None = Field(default=None, max_length=64)


async def _ensure_writable(s, drama_id: str, action: str = "") -> None:
    """W246：冻结项目拒绝生成/导出（路由层早拦；服务层另有守卫兜底）。

    后台任务型入口（create_task）必须在**提交任务前**同步判一次，否则用户看到 202
    而后台静默失败。
    """
    from ..services.drama.freeze import ProjectFrozen, ensure_project_writable
    from ..services.inspiration.originality import (
        ProjectOriginalityHigh,
        ensure_project_originality,
    )

    try:
        await ensure_project_writable(s, drama_id, action)
    except ProjectFrozen as e:
        raise HTTPException(409, detail={
            "detail": str(e), "code": e.code,
            "frozen_reason": e.reason, "drama_id": e.drama_id,
        }) from e
    # W250 D：原创高风险项目同样拦付费/生成入口；与冻结守卫并存，两条都拦得住
    try:
        await ensure_project_originality(s, drama_id, action)
    except ProjectOriginalityHigh as e:
        raise HTTPException(409, detail={
            "detail": str(e), "code": e.code,
            "drama_id": e.drama_id, "originality_check_id": e.check_id,
        }) from e


class FreezeReq(BaseModel):
    reason: str = Field(default="", max_length=512)


@router.post("/projects/{drama_id}/freeze")
async def freeze_drama_project(
    drama_id: str, req: FreezeReq | None = None,
    user: User = Depends(get_current_user),
):
    """冻结项目（W246，幂等）：停止一切生成与导出，保留产物；重复冻结不刷新时间。"""
    from ..services.drama import freeze as freeze_mod

    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        await freeze_mod.freeze_project(
            s, project, reason=(req.reason if req is not None else ""), user_id=user.id,
        )
        await s.commit()
        return {"ok": True, **drama_service.drama_public(project)}


@router.post("/projects/{drama_id}/unfreeze")
async def unfreeze_drama_project(
    drama_id: str, req: AuthorizationReq | None = None,
    user: User = Depends(get_current_user),
):
    """解冻项目（W246）：显式调用才恢复生成能力。

    W321：解冻 = 恢复花钱，必须落 `project_unfreeze` 授权行：
    - 项目当前**已冻结**且理由缺失/不合法 → **422，项目仍冻结、零写入**；
    - 合法 → 解冻 + 同事务写授权行，`authorization_id` 随响应返回（可回溯）；
    - **幂等**：本来就没冻结 → 仍返回 200 成功，但**不重复写授权行**（没有可恢复的花钱能力）。
    - 冻结守卫不拦本入口（否则永远解不开）。
    """
    from ..services.drama import freeze as freeze_mod

    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        was_frozen = bool(freeze_mod.is_frozen(project)
                          or getattr(project, "frozen_reason", None))
        auth_id = None
        if was_frozen:
            auth_id = await _authorize(
                s, action="project_unfreeze", req=req, user=user,
                scope_kind="project", scope_ids=[drama_id],
            )
        await freeze_mod.unfreeze_project(s, project, user_id=user.id)
        await s.commit()
        body = {"ok": True, **drama_service.drama_public(project)}
        if auth_id is not None:
            body["authorization_id"] = auth_id
        return body


@router.get("/projects")
async def list_projects(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1),
    status: str | None = Query(default=None),
    genre_major: str | None = Query(default=None),
    q: str | None = Query(default=None),
    user: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(DramaProject)
        if not is_admin_user(user):
            stmt = stmt.where(DramaProject.owner_user_id == user.id)
        if status:
            stmt = stmt.where(DramaProject.status == status)
        if genre_major:
            stmt = stmt.where(DramaProject.genre_major == genre_major)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(DramaProject.title.like(like) | DramaProject.logline.like(like))
        total = (await s.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        page_size = min(page_size, 100)   # W324：超上限静默截断，不 422
        rows = (await s.execute(
            stmt.order_by(DramaProject.updated_at.desc())
            .offset((page - 1) * page_size).limit(page_size)
        )).scalars().all()
        ids = [r.id for r in rows]
        done_map: dict[str, int] = {}
        if ids:
            done_rows = (await s.execute(
                select(DramaEpisode.drama_id, func.count()).where(
                    DramaEpisode.drama_id.in_(ids),
                    DramaEpisode.status.in_(("composed", "exported")),
                ).group_by(DramaEpisode.drama_id)
            )).all()
            done_map = {r[0]: r[1] for r in done_rows}
            # W304：项目列表标记（三态完备性；页面列表红点用）
            qa_flags_map = await completeness.project_qa_flags(s, ids)
    items = []
    for r in rows:
        pub = drama_service.drama_public(r)
        pub["episodes_done"] = done_map.get(r.id, 0)
        pub["qa_flags"] = qa_flags_map.get(r.id, _EMPTY_QA_FLAGS)
        items.append(pub)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/projects")
async def api_create_drama_project(req: CreateDramaReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        project, existed = await drama_service.create_drama_project(
            s, owner_user_id=user.id, title=req.title, logline=req.logline,
            audience=req.audience, genre_major=req.genre_major, genre_minor=req.genre_minor,
            theme=req.theme, hook=req.hook, protagonist_json=req.protagonist_json,
            style=req.style, episodes_target=req.episodes_target,
            duration_target_sec=req.duration_target_sec, aspect_ratio=req.aspect_ratio,
            source_inspiration_id=req.source_inspiration_id, source_type=req.source_type,
            script_source_text=req.script_source_text, narrator_voice_id=req.narrator_voice_id,
        )
        await s.commit()
        await s.refresh(project)
        return {**drama_service.drama_public(project), "idempotent": existed}


class AuthorizationReq(BaseModel):
    """W315：消费式授权（人工动作必须显式给理由，否则 422 且不执行）。

    `reason_text` 是产品规格里的字段名（docs/drama-quality/authorization-spec-20261217.md），
    `reason` 是历史字段名；两者都给时以 `reason_text` 为准，避免两版前端 422。
    """
    reason_code: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=200)
    reason_text: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def _merge_reason_text(self):
        if self.reason_text:
            self.reason = self.reason_text
        return self


async def _authorize(s, *, action: str, req: AuthorizationReq | None,
                     user: User, scope_kind: str, scope_ids: list) -> int:
    """同一事务写授权行（append-only）；不合法 → 422，动作不执行。"""
    from ..services.drama import authorizations as auth_mod

    try:
        row = await auth_mod.authorize_user(
            s, action=action, reason_code=(req.reason_code if req else ""),
            reason=(req.reason if req else ""), actor_user_id=int(user.id),
            scope_kind=scope_kind, scope_ids=scope_ids,
        )
    except auth_mod.AuthorizationInvalid as e:
        raise HTTPException(422, detail={"code": e.code, "detail": str(e)}) from e
    except TypeError as e:  # 允许测试注入 int 之外的 user 替身
        raise HTTPException(422, detail={"code": "AUTHORIZATION_INVALID",
                                         "detail": str(e)}) from e
    return int(row.id)


class PatchDramaReq(BaseModel):
    reason_code: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=200)
    reason_text: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def _merge_reason_text(self):
        if self.reason_text:
            self.reason = self.reason_text
        return self
    title: str | None = Field(default=None, max_length=256)
    logline: str | None = Field(default=None, max_length=512)
    audience: str | None = Field(default=None, max_length=32)
    genre_major: str | None = Field(default=None, max_length=64)
    genre_minor: str | None = Field(default=None, max_length=64)
    theme: str | None = Field(default=None, max_length=8000)
    hook: str | None = Field(default=None, max_length=1024)
    style: str | None = Field(default=None, max_length=128)
    episodes_target: int | None = Field(default=None, ge=1, le=1000)
    duration_target_sec: int | None = Field(default=None, ge=30, le=600)
    aspect_ratio: str | None = Field(default=None, pattern="^(9:16|16:9)$")
    narrator_voice_id: str | None = Field(default=None, max_length=64)
    budget_cny: float | None = Field(default=None, ge=0.0)


@router.patch("/projects/{drama_id}")
async def patch_project(drama_id: str, req: PatchDramaReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        # W410：有槽位项目的源字段编辑先做占位符 L0 校验（坏数据不落库；
        # 旧项目 name_slots_json IS NULL 完全不校验、保持旧行为）。只改非文本字段
        # （预算/集数等）时不触发，既有行为不变。
        if getattr(project, "name_slots_json", None) is not None:
            from ..services.drama import names as names_mod

            updates = {
                field: getattr(req, field)
                for field in names_mod.PROJECT_PATCH_TEXT_FIELDS
                if getattr(req, field) is not None
            }
            if updates:
                errors = names_mod.validate_project_source_patch(project, updates)
                if errors:
                    raise HTTPException(422, detail={
                        "code": "PLACEHOLDER_INVALID",
                        "detail": names_mod.project_placeholder_invalid_message(errors),
                        "errors": errors,
                    })
        auth_id = None
        # W320：调高预算必须留痕（action=budget_raise）——不记预算就能「先涨再解冻」绕过留痕。
        # 只在值**真的变化**时要求理由；传同值不算调预算，编辑标题等其它字段完全不要求。
        if req.budget_cny is not None and float(req.budget_cny) != float(project.budget_cny or 0.0):
            auth_id = await _authorize(
                s, action="budget_raise",
                req=AuthorizationReq(reason_code=req.reason_code, reason=req.reason),
                user=user, scope_kind="project", scope_ids=[drama_id],
            )
        if req.episodes_target is not None:
            if req.episodes_target < project.episodes_target:
                max_idx = (await s.execute(
                    select(func.max(DramaEpisode.idx)).where(DramaEpisode.drama_id == drama_id)
                )).scalar_one()
                if max_idx and req.episodes_target < max_idx:
                    raise HTTPException(422, "集数只能调大或维持；已有更高集号")
            project.episodes_target = req.episodes_target
        for field in ("title", "logline", "audience", "genre_major", "genre_minor",
                      "theme", "hook", "style", "duration_target_sec", "aspect_ratio",
                      "narrator_voice_id", "budget_cny"):
            val = getattr(req, field)
            if val is not None:
                setattr(project, field, val)
        # 集数调大时同步补齐空集壳（一键建满）
        if req.episodes_target is not None:
            await drama_service.ensure_episode_shells(
                s, project, owner_user_id=user.id, target=int(project.episodes_target or 1),
            )
        await s.commit()
        body = drama_service.drama_public(project)
        if auth_id is not None:
            body["authorization_id"] = auth_id
        return body


def _scope_ids_of(row: DramaAuthorization) -> list[str]:
    try:
        data = json.loads(row.scope_ids_json or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if str(x).strip()]


def _auth_public(row: DramaAuthorization) -> dict:
    """审计列表项；字段名按产品规格，另带 action_label/reason_label（前端不硬编码中文）。"""
    from ..services.drama.authorizations import ACTION_LABELS, REASON_CODE_LABELS

    created = getattr(row, "created_at", None)
    return {
        "id": int(row.id),
        "action": row.action,
        "action_label": ACTION_LABELS.get(row.action, row.action),
        "reason_code": row.reason_code,
        "reason_label": REASON_CODE_LABELS.get(row.reason_code, row.reason_code),
        "reason": row.reason,
        "actor_user_id": row.actor_user_id,
        "actor_kind": row.actor_kind,
        "scope_kind": row.scope_kind,
        "scope_ids": _scope_ids_of(row),
        "created_at": (created.isoformat(sep=" ", timespec="seconds")
                       if created else None),
    }


def _parse_when(value: str, *, end: bool = False) -> datetime:
    """解析 `since`/`until`（ISO 日期或日期时间，无时区按 UTC 理解）。"""
    text = str(value or "").strip()
    try:
        if len(text) == 10:                     # YYYY-MM-DD：until 取当日末尾
            dt = datetime.fromisoformat(text)
            if end:
                dt = dt + timedelta(days=1)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(422, detail={
            "code": "AUTH_QUERY_INVALID", "detail": f"时间格式不合法：{text}"}) from e
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


@router.get("/authorizations")
async def list_authorizations(
    limit: int = Query(50, ge=1),
    offset: int = Query(0, ge=0),
    action: str | None = Query(None, max_length=32),
    drama_id: str | None = Query(None, max_length=64),
    project_id: str | None = Query(None, max_length=64),   # 前端兼容别名（= drama_id）
    actor_user_id: int | None = Query(None, ge=1),
    since: str | None = Query(None, max_length=40),
    until: str | None = Query(None, max_length=40),
    page: int | None = Query(None, ge=1),                 # 前端兼容别名（= offset 分页）
    page_size: int | None = Query(None, ge=1),              # 前端兼容别名（= limit）
    user: User = Depends(get_current_user),
):
    """只读审计：人工操作记录（W320）。

    - 权限：owner 只看**自己项目**的记录；admin 看全部；
    - 项目过滤按 `scope_ids` 里的 drama_id 精确匹配（scope_kind 为 project/episode/shot/asset 都带 drama_id）；
    - **不接受理由全文搜索**（避免把敏感理由当查询条件），只支持 action/项目/操作者/时间过滤；
    - **只读**：本路由没有任何 PATCH/PUT/DELETE 写入口，append-only 由测试锁定。
    """
    limit = min(int(limit), 200)       # W324：超上限静默截断，不 422
    if page_size is not None:
        limit = min(int(page_size), 200)
    if page is not None:
        offset = (int(page) - 1) * limit
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(DramaAuthorization)
        if action:
            stmt = stmt.where(DramaAuthorization.action == str(action))
        if actor_user_id is not None:
            stmt = stmt.where(DramaAuthorization.actor_user_id == int(actor_user_id))
        if since:
            stmt = stmt.where(DramaAuthorization.created_at >= _parse_when(since))
        if until:
            end_of_day = len(str(until).strip()) == 10
            dt = _parse_when(until, end=end_of_day)
            stmt = (stmt.where(DramaAuthorization.created_at < dt) if end_of_day
                    else stmt.where(DramaAuthorization.created_at <= dt))
        stmt = stmt.order_by(
            DramaAuthorization.created_at.desc(), DramaAuthorization.id.desc(),
        )
        rows = list((await s.execute(stmt)).scalars().all())
        admin = is_admin_user(user)
        own_ids: set[str] = set()
        if not admin:
            own_ids = {str(x) for x in (await s.execute(
                select(DramaProject.id).where(DramaProject.owner_user_id == user.id)
            )).scalars().all()}
        wanted = str(drama_id or project_id or "").strip()
        filtered: list[DramaAuthorization] = []
        for row in rows:
            ids = _scope_ids_of(row)
            if not admin and not (own_ids & set(ids)):
                continue
            if wanted and wanted not in ids:
                continue
            filtered.append(row)
        total = len(filtered)
        items = [_auth_public(r) for r in filtered[offset: offset + limit]]
    return {"total": total, "items": items, "limit": limit, "offset": offset}


@router.post("/projects/{drama_id}/episodes")
async def add_episode(drama_id: str, user: User = Depends(get_current_user)):
    """一键建满集壳：不足 target 时补齐；已满 target 时追加一集（超过 target 的能力）。

    返回 `{"created": n, "total": total, "items": [瘦身集视图...]}`（契约变更，前端同步）。
    """
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        max_idx = (await s.execute(
            select(func.max(DramaEpisode.idx)).where(DramaEpisode.drama_id == drama_id)
        )).scalar_one() or 0
        created_ids: list[str] = []
        if max_idx < int(project.episodes_target or 1):
            res = await drama_service.ensure_episode_shells(
                s, project, owner_user_id=user.id, target=int(project.episodes_target or 1),
            )
            created_ids = list(res.get("episode_ids") or [])
        else:
            ep = await drama_service.append_episode(s, project, owner_user_id=user.id)
            if ep is None:
                raise HTTPException(422, f"单项目集数上限 {settings.DRAMA_MAX_EPISODES}")
            created_ids = [ep.id]
        await s.commit()
        rows = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.id.in_(created_ids)).order_by(DramaEpisode.idx)
        )).scalars().all()) if created_ids else []
        total = int((await s.execute(
            select(func.count()).select_from(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        )).scalar_one())
        brief_ctx = await drama_service.load_episode_brief_context(s, drama_id)
    return {
        "created": len(created_ids),
        "total": total,
        "items": [drama_service.episode_brief(e, brief_ctx) for e in rows],
    }


@router.delete("/projects/{drama_id}")
async def delete_project(drama_id: str, user: User = Depends(get_current_user)):
    """删除漫剧项目：显式级联删项目拥有的全部从属表 + 项目（SQLite 未开 FK）。

    W241 补齐：资产状态版本（`drama_asset_states`，无 drama_id，按项目资产删）、
    候选图行（`drama_shot_candidates`）、内容版本/失效（`drama_content_version` /
    `drama_content_invalidation`，ORM 未映射，按 drama_id 直接删）。
    `drama_usage` **保留**（花钱账本，删除项目不该抹掉已发生的费用记录）；未完成的
    队列项/任务先置 cancelled 再删除，避免 worker 继续跑已删项目。
    本地目录清理失败只记 warning，不回滚已提交的数据库删除。
    """
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        now = _utcnow()
        # 1) 让车道停止推进已删项目
        await s.execute(
            update(DramaQueueItem).where(
                DramaQueueItem.drama_id == drama_id,
                DramaQueueItem.status.in_(("queued", "running")),
            ).values(status="cancelled", finished_at=now)
        )
        await s.execute(
            update(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.status.in_(("queued", "running", "blocked")),
            ).values(status="cancelled", finished_at=now, updated_at=now)
        )
        # 2) 显式级联删除（先子后父；shots 依赖 episodes，故在前）
        # 事实使用记录只有 episode_id，先按本项目集清掉（W66）
        ep_ids = select(DramaEpisode.id).where(DramaEpisode.drama_id == drama_id)
        await s.execute(delete(DramaFactUsage).where(DramaFactUsage.episode_id.in_(ep_ids)))
        # W241：资产状态版本没有 drama_id，必须按「本项目资产」先删（在 assets 之前）
        asset_ids = select(DramaAsset.id).where(DramaAsset.drama_id == drama_id)
        await s.execute(
            delete(DramaAssetState).where(DramaAssetState.asset_id.in_(asset_ids)))
        for model in (
            DramaShotCandidate, DramaShot, DramaAsset, DramaEpisode,
            DramaGenerationTask, DramaQueueItem,
            DramaVolume, DramaFact,
        ):
            await s.execute(delete(model).where(model.drama_id == drama_id))
        # W241：内容版本/失效是独立表（ORM 未映射），按 drama_id 删；旧库可能还没建表
        from sqlalchemy import inspect as _inspect

        table_names = set(await s.run_sync(
            lambda sync_s: set(_inspect(sync_s.connection()).get_table_names())))
        for table in ("drama_content_invalidation", "drama_content_version"):
            if table in table_names:
                await s.execute(
                    text(f"DELETE FROM {table} WHERE drama_id = :d"),
                    {"d": drama_id},
                )
        # drama_usage 故意保留（费用账本）；删项目不改已发生的花费记录
        retained_usage = int((await s.execute(
            select(func.count()).select_from(DramaUsage).where(
                DramaUsage.drama_id == drama_id)
        )).scalar_one() or 0)
        await s.delete(project)
        await s.commit()
        if retained_usage:
            logger.info("[drama] 删除项目保留账本行 drama=%s usage=%d",
                        drama_id[:8], retained_usage)

    # 3) 本地产物目录（shots/audio/assets/compose 都在这里）
    base = Path(settings.DATA_DIR) / "drama" / drama_id
    try:
        if base.is_dir():
            shutil.rmtree(base)
    except OSError as e:  # noqa: BLE001
        logger.warning("[drama] 删除本地产物目录失败 path=%s: %s", base, e)
    # 归档产物随之清理；对象存储失败不阻塞项目删除（本地已删，DB 已提交）。
    # 与小说任务 / 有声书项目共用同一套 purge（前缀由代码生成、失败可重试）。
    purge_failed = 0
    try:
        purge_res = await purge_drama(drama_id)
        purge_failed = int(purge_res.get("failed") or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 清理对象存储产物失败 drama=%s: %s", drama_id[:8], e)
        purge_failed = 1
    logger.info("[drama] 已删除项目 drama=%s by user=%s cloud_failed=%d",
                drama_id[:8], user.id, purge_failed)
    return {"ok": True, "drama_id": drama_id}


# =====================================================================
# 7.3 工作台读取
# =====================================================================

@router.get("/projects/{drama_id}")
async def get_project(drama_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        episodes = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id).order_by(DramaEpisode.idx)
        )).scalars().all()
        assets = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id).order_by(DramaAsset.id)
        )).scalars().all()
        running = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.status.in_(("queued", "running")),
            ).order_by(DramaGenerationTask.created_at.desc())
        )).scalars().all()
        pub = drama_service.drama_public(project)
        pub["outline_json"] = _json_or_none(project.outline_json)
        # 项目详情：原有六字段 + 契约 §4 派生字段（text_state/media_state/cursor/...）
        brief_ctx = await drama_service.load_episode_brief_context(s, drama_id, project=project)
        pub["episodes"] = [drama_service.episode_brief(e, brief_ctx) for e in episodes]
        states_by_asset = await _asset_states_by_asset(s, drama_id)
        pub["assets"] = [
            _asset_public(a, states_by_asset.get(int(a.id))) for a in assets
        ]
        pub["episodes_done"] = sum(1 for e in episodes if e.status in ("composed", "exported"))
        # W304：项目页红条（三态计数 + attention）
        pub["qa_flags"] = (await completeness.project_qa_flags(s, [drama_id])).get(
            drama_id, _EMPTY_QA_FLAGS)
        pub["queue"] = [
            {"task_id": t.id, "stage": t.stage, "status": t.status, "episode_id": t.episode_id}
            for t in running
        ]
        return pub


@router.get("/projects/{drama_id}/proper-check")
async def get_proper_check(drama_id: str, user: User = Depends(get_current_user)):
    """W375：专名查重记录（只读；append-only 表，最新在 search/local 字段里）。

    出图前闸门（assets / shots 阶段）写的就是这份记录：
    `status ∈ passed|review|blocked|unknown`、`hits`（检索命中）、`warnings`（本地重名）、
    每条命中带 `proper_collision` / `collision_kind` / `matched_title`（不解析 error）。
    """
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        from ..services.drama import proper_collision as proper_mod

        return await proper_mod.proper_gate_view(s, drama_id)


@router.get("/projects/{drama_id}/volumes")
async def list_volumes(drama_id: str, user: User = Depends(get_current_user)):
    """卷进度：{items:[{seq,title,summary,status,episode_count,text_ready_count,
    media_ready_count,media_progress_count}]}（ready 只算 composed；progress 含 video_ready+）"""
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        # W246：冻结项目不得再投入 LLM 编排（路由层早拦）
        await _ensure_writable(s, drama_id, "全季文本编排")
    items = await volumes_service.volume_progress(drama_id)
    return {"items": items}


@router.get("/projects/{drama_id}/episodes")
async def list_episodes(
    drama_id: str,
    volume_seq: int | None = Query(default=None, ge=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1),
    user: User = Depends(get_current_user),
):
    """集分页（契约冻结）：total/items；volume_seq 为空表示全项目。"""
    limit = min(limit, 200)   # W324：超上限静默截断，不 422
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        volume_id: str | None = None
        if volume_seq is not None:
            vol = (await s.execute(
                select(DramaVolume).where(
                    DramaVolume.drama_id == drama_id, DramaVolume.seq == volume_seq,
                )
            )).scalar_one_or_none()
            if vol is None:
                return {"total": 0, "items": []}
            volume_id = vol.id
        base = select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        if volume_id is not None:
            base = base.where(DramaEpisode.volume_id == volume_id)
        total = int((await s.execute(
            select(func.count()).select_from(base.subquery())
        )).scalar_one())
        rows = (await s.execute(
            base.order_by(DramaEpisode.idx).offset(offset).limit(limit)
        )).scalars().all()
        brief_ctx = await drama_service.load_episode_brief_context(s, drama_id)
    items = [
        {**drama_service.episode_brief(e, brief_ctx),
         "logline": e.logline or "",
         "has_script": bool((e.script_json or "").strip())}
        for e in rows
    ]
    return {"total": total, "items": items}


def _asset_state_public(st: DramaAssetState) -> dict:
    """角色状态版本的公开字段（W210：前端按 states[].id 定位 asset_state 内容）。"""
    return {
        "id": st.id, "state_key": st.state_key, "label": st.label or "",
        "version": st.version, "image_path": st.image_path,
        "image_status": st.image_status,
    }


def _asset_current_states(states: list[DramaAssetState]) -> list[DramaAssetState]:
    """每个 `state_key` 只留当前版本（MAX(version)），状态历史不塞进列表接口。

    行是「不可变图片版本」（`state_key` + `version`），把历史版本也返回会让前端
    按 `states[0].id` 拿到 v1 去编辑，写进旧快照。
    """
    current: dict[str, DramaAssetState] = {}
    for st in states or []:
        key = str(getattr(st, "state_key", "") or "")
        old = current.get(key)
        if old is None or int(getattr(st, "version", 0) or 0) >= int(
                getattr(old, "version", 0) or 0):
            current[key] = st
    return [current[k] for k in sorted(current)]


def _asset_public(a: DramaAsset,
                  states: list[DramaAssetState] | None = None) -> dict:
    """资产公开字段；`states/default_state_id` 是加法字段（W210），旧字段一字不改。"""
    rows = _asset_current_states(list(states or []))
    default = next(
        (st for st in rows
         if str(getattr(st, "state_key", "") or "") == "default"),
        None,
    )
    return {
        "id": a.id, "kind": a.kind, "name": a.name, "gender": a.gender,
        "role_type": a.role_type, "drama_function": a.drama_function,
        "desc_json": jload(a.desc_json, {}), "profile_json": jload(a.profile_json, {}),
        "voice_id": a.voice_id, "voice_speed": a.voice_speed, "voice_pitch": a.voice_pitch,
        "first_episode": a.first_episode,
        "key_episodes": jload(a.key_episodes_json, []),
        "image_path": a.image_path, "image_seed": a.image_seed, "status": a.status,
        "default_state_id": default.id if default is not None else None,
        "states": [_asset_state_public(st) for st in rows],
    }


async def _asset_states_by_asset(s, drama_id: str) -> dict[int, list[DramaAssetState]]:
    """一次查全项目状态版本，按 asset_id 分组（列表接口不逐资产查询）。"""
    rows = (await s.execute(
        select(DramaAssetState).join(
            DramaAsset, DramaAsset.id == DramaAssetState.asset_id,
        ).where(DramaAsset.drama_id == drama_id).order_by(
            DramaAssetState.asset_id, DramaAssetState.state_key, DramaAssetState.version,
        )
    )).scalars().all()
    grouped: dict[int, list[DramaAssetState]] = {}
    for st in rows:
        grouped.setdefault(int(st.asset_id), []).append(st)
    return grouped


@router.get("/episodes/{ep_id}")
async def get_episode(ep_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id).order_by(DramaShot.idx)
        )).scalars().all()
        pub = _episode_public(ep)
        from ..services.drama import content_versions as _cv

        overrides = await _cv.load_prompt_overrides_bulk(
            s, [int(x.id) for x in shots])
        pub["shots"] = [_shot_public(x, overrides.get(int(x.id), ("", "")))
                        for x in shots]
        return pub


QA_CATEGORIES = ("scene_gate_L0", "scene_gate_L1", "image_qa_warn", "image_qa_fail")


def _shot_qa_issues(shot: DramaShot) -> list[dict]:
    """把一镜的两类质检结论统一成问题列表（不造新 schema：
    `scene_gate` 用 rule/kind/msg，图像质检用 code/severity/detail）。"""
    qa = jload(getattr(shot, "image_qa_json", "") or "{}", {})
    if not isinstance(qa, dict):
        qa = {}
    issues: list[dict] = []
    gate = qa.get("scene_gate") if isinstance(qa.get("scene_gate"), dict) else {}
    for item in gate.get("issues") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").upper()
        issues.append({
            "category": f"scene_gate_{kind}" if kind else "scene_gate",
            "code": item.get("rule"),
            "severity": kind.lower() or None,
            "detail": item.get("msg"),
            "rule": item.get("rule"),
        })
    for item in qa.get("issues") or []:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "").lower()
        if severity not in ("warn", "fail"):
            continue
        issues.append({
            "category": f"image_qa_{severity}",
            "code": item.get("code"),
            "severity": severity,
            "detail": item.get("detail"),
            "rule": item.get("rule"),
        })
    return issues


@router.get("/episodes/{ep_id}/qa-summary")
async def get_episode_qa_summary(ep_id: str, user: User = Depends(get_current_user)):
    """按集汇总质检问题（W234）：页面用 `shots_with_issues` / 分类计数做「只看有问题的镜」筛选。

    只读；数据来自该镜 `image_qa_json`（`scene_gate` + `image-qa/v1`），不触发任何检测或生成。
    类别固定为 `scene_gate_L0 / scene_gate_L1 / image_qa_warn / image_qa_fail`。
    """
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id)
            .order_by(DramaShot.idx)
        )).scalars().all()
        items: list[dict] = []
        # 分类计数按「镜」去重：同一镜有两条同类问题也只算 1 镜（页面文案是「x 镜」）
        cat_shots: dict[str, set[int]] = {c: set() for c in QA_CATEGORIES}
        counts = {"total_shots": len(shots), "shots_with_issues": 0,
                  **{category: 0 for category in QA_CATEGORIES}}
        for shot in shots:
            issues = _shot_qa_issues(shot)
            for item in issues:
                category = str(item.get("category") or "")
                if category in cat_shots:
                    cat_shots[category].add(int(shot.id))
            if issues:
                counts["shots_with_issues"] += 1
            gate = jload(getattr(shot, "image_qa_json", "") or "{}", {})
            gate = gate.get("scene_gate") if isinstance(gate, dict) else {}
            items.append({
                "shot_id": int(shot.id), "idx": int(shot.idx or 0),
                "status": shot.image_status,
                "image_prompt_version": getattr(shot, "image_prompt_version", None),
                "scene_gate_mode": (gate or {}).get("mode"),
                "issues": issues,
            })
        for category, shot_ids in cat_shots.items():
            counts[category] = len(shot_ids)
        return {"episode_id": ep_id, "episode_idx": ep.idx,
                "items": items, "counts": counts}


@router.get("/episodes/{ep_id}/inspection")
async def get_episode_inspection(
    ep_id: str, variant: str | None = Query(default=None, pattern="^(full|storyboard)$"),
    user: User = Depends(get_current_user),
):
    """W304：单集终检（完整 9 项必备件 + 单项状态；只读，状态由系统计算）。

    产品口径 `incomplete-spec-20261217`：pass/incomplete/blocked，先坏后缺；
    没有任何入口能直接把状态写成 pass。`variant` 缺省按本集已有视频推导。
    """
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id).order_by(DramaShot.idx)
        )).scalars().all()
        report = await _current_qa_report(s, ep)
    chosen = variant
    if not chosen:
        ready = any(
            str(getattr(x, "video_status", "") or "") in ("ready", "dialogue_warn")
            and (getattr(x, "video_path", None) or getattr(x, "video_key", None))
            for x in shots
        )
        chosen = "full" if ready else "storyboard"
    return await completeness.inspect_episode(
        drama_id=ep.drama_id, episode=ep, shots=shots, variant=chosen, report=report,
    )


@router.post("/episodes/{ep_id}/inspect")
async def inspect_episode_endpoint(
    ep_id: str, variant: str | None = Query(default=None, pattern="^(full|storyboard)$"),
    user: User = Depends(get_current_user),
):
    """W304：主动重检（免费、无副作用；结果与 GET inspection 相同）。"""
    return await get_episode_inspection(ep_id, variant, user)


@router.get("/projects/{drama_id}/assets")
async def list_assets(drama_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id).order_by(DramaAsset.id)
        )).scalars().all()
        states_by_asset = await _asset_states_by_asset(s, drama_id)
        return {"items": [
            _asset_public(a, states_by_asset.get(int(a.id))) for a in rows
        ]}


@router.get("/voices")
async def list_drama_voices():
    """漫剧可选音色（登录态，router 已挂鉴权）：[{id,name,gender,age_band,timbre}]。"""
    from ..ai.factory import get_tts
    from ..services.drama.voice_casting import describe_voice

    active = get_active("tts")[0] or "doubao"
    try:
        voices = await get_tts(active).list_voices()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"音色库不可用：{type(e).__name__}: {e}") from e
    items: list[dict] = []
    for v in voices:
        meta = describe_voice(v)
        if not meta.id:
            continue
        items.append({
            "id": meta.id, "name": meta.name, "gender": meta.gender,
            "age_band": meta.age_band, "timbre": meta.timbre,
        })
    return items


class PatchAssetReq(BaseModel):
    """资产编辑：顶层额外字段（如 speech_style / memory_hook）合并进 profile_json。

    被写入的字段名记入 `profile_json._locked_by_user`，重跑 outline 时不会覆盖。
    """

    name: str | None = Field(default=None, max_length=128)
    desc_json: dict | None = None
    voice_id: str | None = Field(default=None, max_length=64)
    voice_speed: float | None = Field(default=None, ge=0.5, le=2.0)
    voice_pitch: float | None = Field(default=None, ge=-12.0, le=12.0)
    profile_json: dict | None = None

    model_config = {"extra": "allow"}


@router.patch("/assets/{asset_id}")
async def patch_asset(asset_id: int, req: PatchAssetReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        asset = await _get_asset_checked(s, asset_id, user)
        if req.name is not None:
            asset.name = req.name[:128]
        if req.desc_json is not None:
            merged = jload(asset.desc_json, {})
            merged.update(req.desc_json)
            asset.desc_json = jdump(merged)

        updates: dict = {}
        if req.profile_json:
            updates.update({
                k: v for k, v in req.profile_json.items()
                if not str(k).startswith("_")
            })
        for key, value in (req.model_extra or {}).items():
            if key in ("name", "desc_json", "voice_id", "profile_json"):
                continue
            updates[key] = value
        if updates:
            profile = jload(asset.profile_json, {})
            locked = {str(x) for x in (profile.get("_locked_by_user") or []) if isinstance(x, str)}
            profile.update(updates)
            locked |= set(updates)
            profile["_locked_by_user"] = sorted(locked)
            asset.profile_json = jdump(profile)
            # 出图文字锚同步：角色 memory_hook / 场景与道具 locked_prompt
            anchor = "memory_hook" if asset.kind == "character" else "locked_prompt"
            if isinstance(updates.get(anchor), str) and updates[anchor].strip():
                desc = jload(asset.desc_json, {})
                desc["locked_prompt"] = updates[anchor].strip()
                asset.desc_json = jdump(desc)
            if asset.kind == "character" and isinstance(updates.get("role_type"), str):
                asset.role_type = updates["role_type"]
            if asset.kind in ("scene", "prop") and isinstance(
                updates.get("scene_type" if asset.kind == "scene" else "prop_type"), str
            ):
                asset.role_type = updates[
                    "scene_type" if asset.kind == "scene" else "prop_type"
                ]
        if req.voice_id is not None:
            asset.voice_id = req.voice_id or None
        if req.voice_speed is not None:
            asset.voice_speed = float(req.voice_speed)
        if req.voice_pitch is not None:
            asset.voice_pitch = float(req.voice_pitch)
        # W205 契约 A.2 兼容层：旧入口也必须落内容版本（否则「旧入口编辑不落版本」双轨）
        invalidation = None
        try:
            from ..services.drama.content_versions import (
                ContentError, append_content_version, read_business_content,
            )
            from ..services.drama import content_invalidation as _inv_mod

            await s.flush()
            content = await read_business_content(
                s, asset.drama_id, "asset_profile", str(asset.id),
            )
            version = await append_content_version(
                s, drama_id=asset.drama_id, target_type="asset_profile",
                target_id=str(asset.id), content=content, source="human",
                expected_version=None, actor_user_id=user.id, locked=True,
                write_business=False,
            )
            if version is not None:
                # W218：与内容编辑接口共用同一条失效收敛通道
                invalidation = await _inv_mod.on_content_saved(
                    s, drama_id=asset.drama_id, target_type="asset_profile",
                    target_id=str(asset.id),
                    version_id=int(version["version"]),
                )
        except ContentError as e:  # 版本冲突/锁定：旧入口不能静默丢编辑，直接报错
            await s.rollback()
            raise HTTPException(status_code=e.status,
                                detail={"detail": str(e), "code": e.code}) from e
        except Exception as e:  # noqa: BLE001  版本表缺失等：不阻断旧编辑入口
            logger.warning("[drama] 资产编辑版本写入失败 asset=%s: %s: %s",
                           asset_id, type(e).__name__, e)
        await s.commit()
        await s.refresh(asset)
        states = (await s.execute(
            select(DramaAssetState).where(
                DramaAssetState.asset_id == int(asset.id),
            ).order_by(DramaAssetState.state_key, DramaAssetState.version)
        )).scalars().all()
        out = _asset_public(asset, list(states))
        if invalidation is not None:
            out["invalidation"] = invalidation
        return out


# =====================================================================
# 7.4 阶段执行
# =====================================================================

_STAGE_ORDER = ("outline", "volumes", "episode_outline", "script", "assets",
                "shots", "tts", "video", "compose")
_PROJECT_STAGES = ("outline", "volumes", "episode_outline")


def _stage_422(message: str) -> HTTPException:
    """W324：阶段前置条件不满足的 422 统一错误码。

    `detail` 仍是**原中文文案**（前端兜底文案与日志都在用），另带机器可判的 `code`。
    """
    return HTTPException(422, detail={
        "code": "STAGE_PREREQUISITE_MISSING", "detail": message})


#: W352：各阶段正常推进时要求的集状态（前一阶段产物就绪）。
_STAGE_ALLOWED_STATUS = {
    "script": ("draft",),
    "assets": ("scripted",),
    "shots": ("assets_ready",),
    "tts": ("shots_ready",),
    "video": ("voiced",),
    "compose": ("voiced", "video_ready"),
}
#: W352：失败态重跑时把集状态回落到该阶段的前置值（并清空 error）。
_STAGE_RETRY_TO = {
    "script": "draft",
    "assets": "scripted",
    "shots": "assets_ready",
    "tts": "shots_ready",
    "video": "voiced",
}
#: W355：与前端 `stageIsPaidRerun` 同口径——阶段序号 + 集状态到达序号。
#: 只有「已有产物再提交」才算付费重跑、才强制理由；首跑不需要。
_STAGE_INDEX = {
    "script": 1, "assets": 2, "shots": 3, "tts": 4, "video": 5, "compose": 6,
}
_STATUS_REACHED = {
    "draft": 1, "scripted": 2, "assets_ready": 3, "shots_ready": 4,
    "voiced": 5, "video_ready": 6, "composed": 7, "exported": 7, "failed": 1,
}


def _stage_is_paid_rerun(ep, stage: str) -> bool:
    """W355：该阶段是不是「已有产物再提交」。

    - 项目级阶段（outline/volumes/episode_outline）与 compose（本地 ffmpeg）不算；
    - 失败集重跑失败阶段算（重新调用付费模型，与前端一致）；
    - 其余按「集状态到达序号 > 阶段序号」判断，首跑（draft + 大纲就绪）不需要理由。
    """
    if stage in _PROJECT_STAGES or stage == "compose":
        return False
    idx = _STAGE_INDEX.get(stage)
    if idx is None:
        return False
    status = str(getattr(ep, "status", "") or "")
    if status == "failed":
        return True
    return _STATUS_REACHED.get(status, 1) > idx


#: W352：阶段中文名（提示文案用，前端不硬编码中文）。
STAGE_LABELS = {
    "outline": "大纲", "volumes": "卷纲", "episode_outline": "集纲",
    "script": "剧本", "assets": "设定图", "shots": "分镜图",
    "tts": "配音", "video": "分镜视频", "compose": "成片",
}
#: W352：失败集里「需要先完成哪个阶段」的提示（每阶段缺什么）。
_STAGE_MISSING_HINT = {
    "script": "需要先有项目大纲与设定",
    "assets": "需要先完成本集剧本",
    "shots": "需要先完成本集设定图",
    "tts": "需要先完成本集分镜图",
    "video": "需要先完成本集配音",
    "compose": "需要先完成本集配音或分镜视频",
}


async def _episode_failure_stage(session, ep: DramaEpisode) -> str | None:
    """W352：判断 failed 集是哪个阶段失败的（决定允许重跑哪一段）。

    优先看该集最近一条 failed 的生成任务；没有任务记录时退回 `episode.error`：
    `season_text` 是唯一会把集状态写成 failed 的批量入口，它只跑文本阶段
    （script / shots 文本校验），所以无任务记录时一律按「重跑剧本」处理。
    文本层的 `episode_shots_invalid` 也归到 script（重跑剧本会重新做分镜校验）。
    """
    row = (await session.execute(
        select(DramaGenerationTask.stage).where(
            DramaGenerationTask.drama_id == ep.drama_id,
            DramaGenerationTask.episode_id == ep.id,
            DramaGenerationTask.status == "failed",
        ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
    )).first()
    if row and row[0]:
        return str(row[0])
    reason = str(ep.error or "").strip()
    if reason:
        return "script"
    return None


async def _check_stage_dep(session, project: DramaProject, ep: DramaEpisode, stage: str) -> None:
    """阶段依赖链校验（§7.4，7 步）：outline → script → assets → shots → tts → video → compose。

    W352：`failed` 是**可重跑**状态，不再是死锁——只有失败阶段本身（或能修复它的
    上游文本阶段）可以重跑；其它阶段 422 并点名「先重跑哪个阶段」。
    """
    if stage == "script":
        if not (project.outline_json or "").strip():
            raise _stage_422("请先生成大纲与设定：本项目还没有 outline")
    if stage == "video":
        pid, _mid, _prov = get_active("video")
        if not pid:
            raise HTTPException(409, "未配置视频模型：请先在「设置」里选一个可用的视频模型")

    if ep.status == "failed":
        retry_stage = await _episode_failure_stage(session, ep)
        if retry_stage is None:
            # 无任何失败痕迹：只放行剧本重跑（safe），其它阶段要求先重跑剧本。
            if stage != "script":
                raise _stage_422(
                    f"本集被标记为失败但找不到失败阶段记录，请先重跑剧本，再跑「"
                    f"{STAGE_LABELS.get(stage, stage)}」"
                )
            return
        if retry_stage != stage:
            raise _stage_422(
                f"本集是「{STAGE_LABELS.get(retry_stage, retry_stage)}」阶段失败，"
                f"请先重跑{STAGE_LABELS.get(retry_stage, retry_stage)}；"
                f"「{STAGE_LABELS.get(stage, stage)}」需要它的产物"
            )
        # 失败阶段本身可重跑：非剧本阶段仍要求剧本内容存在（避免空跑）
        if stage != "script" and not (ep.script_json or "").strip():
            raise _stage_422(
                f"本集还没有剧本内容，{_STAGE_MISSING_HINT.get(stage, '')}；请先重跑剧本"
            )
        return

    allowed = _STAGE_ALLOWED_STATUS.get(stage)
    if allowed is None:
        return
    if ep.status in allowed:
        return
    label = STAGE_LABELS.get(stage, stage)
    raise _stage_422(
        f"当前集状态为 {ep.status}，不能跑「{label}」：{_STAGE_MISSING_HINT.get(stage, '')}"
        f"（可跑状态：{'/'.join(allowed)}；失败集请重跑失败阶段）"
    )


@router.post("/projects/{drama_id}/stage/{stage}", status_code=202)
async def submit_stage(
    drama_id: str, stage: str, body: dict | None = None,
    force: bool = Query(default=False),
    user: User = Depends(get_current_user),
):
    _drama_enabled()
    if stage not in _STAGE_ORDER:
        raise HTTPException(422, "未知阶段")
    episode_id = str((body or {}).get("episode_id") or "") or None
    # W315：整集重跑/阶段重跑属于付费动作，必须带理由（422 且不执行）。
    # W355：只有「已有产物再提交」才强制（与前端 stageIsPaidRerun 同口径），首跑不拦。
    auth_req = AuthorizationReq(
        reason_code=str((body or {}).get("reason_code") or ""),
        reason=str((body or {}).get("reason") or ""),
    )
    has_reason = bool(auth_req.reason_code.strip() or auth_req.reason.strip())
    paid_rerun = False
    factory = get_session_factory()
    notice: str | None = None
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        # W246：冻结优先于阶段依赖检查 —— 冻结项目任何阶段都不该被受理
        await _ensure_writable(s, drama_id, f"阶段 {stage}")
        if stage in _PROJECT_STAGES:
            episode_id = None
            if stage == "outline":
                # 人工闸门：已有 outline 需显式 force
                if project.outline_json and not force:
                    raise HTTPException(409, "项目设定已存在，如需重新生成请显式确认")
                if not project.outline_json:
                    legacy = (await s.execute(
                        select(DramaShot.id).where(DramaShot.drama_id == drama_id).limit(1)
                    )).first()
                    if legacy:
                        notice = "该项目为旧结构：生成大纲后需重新生成本集剧本，旧分镜将被覆盖"
            elif stage in ("volumes", "episode_outline"):
                if not (project.outline_json or "").strip():
                    raise _stage_422("请先生成大纲与设定")
            running = (await s.execute(
                select(DramaGenerationTask.id).where(
                    DramaGenerationTask.drama_id == drama_id,
                    DramaGenerationTask.episode_id.is_(None),
                    DramaGenerationTask.stage == stage,
                    DramaGenerationTask.status.in_(("queued", "running")),
                )
            )).first()
            if running:
                raise HTTPException(
                    409,
                    f"「{STAGE_LABELS.get(stage, stage)}」阶段正在生成中，请稍后再试",
                )
        else:
            if not episode_id:
                raise HTTPException(422, "episode_id 必填")
            ep = await _get_episode_checked(s, episode_id, user)
            if ep.drama_id != drama_id:
                raise HTTPException(422, "该集不属于此项目")
            await _check_stage_dep(s, project, ep, stage)
            # W399：合成提交入口拦截残留占位符（NAMING_ENABLED=false 同样拦）
            if stage == "compose":
                from ..services.drama import names as names_mod

                residues = await names_mod.episode_placeholder_residue(s, project, ep)
                if residues:
                    raise HTTPException(409, detail={
                        "detail": names_mod.residue_message(residues),
                        "code": "PLACEHOLDER_RESIDUE",
                        "placeholders": residues[:20],
                    })
            paid_rerun = _stage_is_paid_rerun(ep, stage)
            running = (await s.execute(
                select(DramaGenerationTask.id).where(
                    DramaGenerationTask.drama_id == drama_id,
                    DramaGenerationTask.episode_id == episode_id,
                    DramaGenerationTask.stage == stage,
                    DramaGenerationTask.status.in_(("queued", "running")),
                )
            )).first()
            if running:
                raise HTTPException(
                    409,
                    f"本集「{STAGE_LABELS.get(stage, stage)}」阶段已有任务在运行，"
                    "请等它结束后再试",
                )
    from ..services.drama import authorizations as auth_mod

    if has_reason:
        try:
            auth_mod.normalize_reason_code(auth_req.reason_code)
            auth_mod.normalize_reason(auth_req.reason)
        except auth_mod.AuthorizationInvalid as e:
            raise HTTPException(422, detail={"code": e.code, "detail": str(e)}) from e
    elif paid_rerun:
        raise HTTPException(422, detail={
            "code": "AUTHORIZATION_CODE_REQUIRED",
            "detail": ("该阶段已有产物（或本集为失败重跑），重新提交会调用付费模型，"
                       "需要填写授权理由（reason_code + reason）；首次生成不需要"),
        })
    # W352：失败集允许重跑——理由校验通过后，把状态回落到该阶段前置态并清空 error。
    # 放在所有 422 校验之后，保证「422 时零写入」（W315 语义）。
    if episode_id and stage in _STAGE_RETRY_TO:
        async with factory() as s:
            ep_row = await s.get(DramaEpisode, episode_id)
            if ep_row is not None and ep_row.status == "failed":
                ep_row.status = _STAGE_RETRY_TO[stage]
                ep_row.error = None
                await s.commit()
                notice = (f"本集上次「{STAGE_LABELS.get(stage, stage)}」失败，已重置为 "
                          f"{_STAGE_RETRY_TO[stage]} 并清空错误，开始重跑")
    res = await drama_queue.submit(
        drama_id, episode_id, stage, user.id,
        # W355：首跑不写授权行（不是重跑）；带了理由的提交照常留痕。
        authorization=(
            {"action": "regenerate_paid", "reason_code": auth_req.reason_code,
             "reason": auth_req.reason, "actor_user_id": int(user.id),
             "scope_kind": "episode" if episode_id else "project"}
            if has_reason else None
        ),
    )
    if notice:
        res = {**res, "notice": notice}
    return res


# =====================================================================
# 7.4.1 全季纯文本编排（season_text，契约 season-text/v1）
# =====================================================================

class SeasonTextReq(BaseModel):
    # 契约 §1.1：除 mode / confirm_rewrite 外拒绝其它字段
    model_config = {"extra": "forbid"}

    mode: str = Field(default="resume", pattern="^(resume|restart)$")
    confirm_rewrite: bool = False


@router.post("/projects/{drama_id}/season-text", status_code=202)
async def submit_season_text_endpoint(
    drama_id: str, req: SeasonTextReq | None = None,
    user: User = Depends(get_current_user),
):
    """全季文本编排：一成不变地跑 outline→卷纲→集纲→逐集剧本→shots 校验。

    纯 LLM，不调用 GVLM / 图片 / 视频 / TTS；任务身份固定 stage=season_text。
    """
    _drama_enabled()
    body = req or SeasonTextReq()
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
    from ..services.drama.season_text import (
        SeasonTextConfirmRequired,
        submit_season_text,
    )

    try:
        return await submit_season_text(
            drama_id, user.id, mode=body.mode,
            confirm_rewrite=bool(body.confirm_rewrite),
        )
    except SeasonTextConfirmRequired as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/projects/{drama_id}/season-text/resume-failed", status_code=202)
async def resume_failed_season_text_endpoint(
    drama_id: str, user: User = Depends(get_current_user),
):
    """W343：从失败集续跑（最小入口）。

    语义：上一轮 `season_text` 有**集级失败**（单集剧本失败不影响其它集）时，
    复位同一任务从失败集继续；没有失败集 → 409；没有全季任务 → 404。
    """
    _drama_enabled()
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        latest = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.stage == "season_text",
            ).order_by(
                DramaGenerationTask.created_at.desc(),
                DramaGenerationTask.id.desc(),
            ).limit(1)
        )).scalar_one_or_none()
        if latest is None:
            raise HTTPException(404, "没有全季文本任务，请先提交 season-text")
        progress = jload(latest.progress_json, {}) or {}
        cursor = progress.get("season_text") if isinstance(progress, dict) else None
        failed = (cursor or {}).get("failed_episodes") if isinstance(cursor, dict) else None
        if not isinstance(failed, list) or not failed:
            # 兜底：没有游标清单时按集状态收（failed 集）
            rows = list((await s.execute(
                select(DramaEpisode).where(
                    DramaEpisode.drama_id == drama_id,
                    DramaEpisode.status == "failed",
                ).order_by(DramaEpisode.idx)
            )).scalars().all())
            failed = [{
                "episode_id": str(e.id), "episode_idx": int(e.idx or 0),
                "phase": "script", "reason": str(e.error or "")[:200],
            } for e in rows]
        if not failed:
            raise HTTPException(409, detail={
                "code": "NO_FAILED_EPISODES",
                "detail": "上一轮没有失败集，无需从失败集续跑",
            })
    from ..services.drama.season_text import submit_season_text

    res = await submit_season_text(drama_id, user.id, mode="resume")
    return {**res, "failed_episodes": failed}


# =====================================================================
# 7.5 分镜编辑（HITL 乐观锁）
# =====================================================================

class ShotPatch(BaseModel):
    id: int | None = None
    idx: int = 0
    scene_no: str | None = None
    scene_desc: str = ""
    lines: list = Field(default_factory=list)
    emotion: str = "calm"
    camera_move: str = "static"
    duration_sec: int = 5
    asset_ids: list = Field(default_factory=list)
    scene_asset_id: int | None = None
    # W86 镜头语言（None/空 = 沿用旧值，避免旧前端提交把新字段清空）
    shot_size: str | None = None
    character_action: str | None = None
    scene_tags: list | None = None
    lighting_and_atmosphere: str | None = None
    audio_effects: str | None = None
    shot_language_json: dict | None = None
    # W123 站位与视线（None = 沿用旧值，避免旧前端提交把新字段清空）
    staging: dict | None = None
    eyeline: dict | None = None


class ShotsPatchReq(BaseModel):
    shots_version: int
    shots: list[ShotPatch]


@router.patch("/episodes/{ep_id}/shots")
async def patch_shots(ep_id: str, req: ShotsPatchReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        if int(ep.shots_version or 0) != int(req.shots_version):
            raise HTTPException(409, "分镜表已被修改，请刷新后重试")
        # W399：分镜文本提交同样不得残留占位符（NAMING_ENABLED=false 也拦）
        from ..services.drama import names as names_mod

        for idx, spec in enumerate(req.shots, 1):
            residues = names_mod.scan_content_value({
                "scene_desc": spec.scene_desc,
                "lines": spec.lines,
                "character_action": spec.character_action,
                "scene_tags": spec.scene_tags,
                "lighting_and_atmosphere": spec.lighting_and_atmosphere,
                "audio_effects": spec.audio_effects,
                "shot_language_json": spec.shot_language_json,
                "staging": spec.staging,
                "eyeline": spec.eyeline,
            }, path=f"shot[{idx}]")
            if residues:
                raise HTTPException(422, detail={
                    "detail": names_mod.residue_message(residues),
                    "code": "PLACEHOLDER_RESIDUE",
                    "placeholders": residues[:20],
                })
        existing = {x.id: x for x in (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id)
        )).scalars().all()}
        old_by_id = dict(existing)
        # W123：只有显式提交站位/视线时才做编译+校验，旧前端提交不受影响
        blocking_requested = any(
            x.staging is not None or x.eyeline is not None for x in req.shots
        )
        character_ids: set[int] = set()
        if blocking_requested:
            character_ids = {int(x) for x in (await s.execute(
                select(DramaAsset.id).where(
                    DramaAsset.drama_id == ep.drama_id, DramaAsset.kind == "character",
                )
            )).scalars().all()}
        # 整批重建：先删旧镜并 flush 释放 (episode_id, idx) 唯一索引，再按请求重建。
        # W241：连同候选图行与 shot_prompts 版本一起删，防自增 id 复用后新镜看到旧镜数据。
        from ..services.drama.shots import delete_shots_cascade

        await delete_shots_cascade(s, [int(x.id) for x in existing.values()])
        await s.flush()
        for i, spec in enumerate(req.shots, 1):
            old = old_by_id.get(spec.id) if spec.id else None
            staging_val, eyeline_val = _normalized_shot_blocking(
                spec, old, character_ids) if blocking_requested else (
                spec.staging if spec.staging is not None
                else jload(getattr(old, "staging", "{}"), {}),
                spec.eyeline if spec.eyeline is not None
                else jload(getattr(old, "eyeline", "{}"), {}),
            )
            shot = DramaShot(
                owner_user_id=user.id, drama_id=ep.drama_id, episode_id=ep_id, idx=i,
                scene_no=(spec.scene_no or None),
                scene_desc=(spec.scene_desc or "")[:1024],
                asset_ids_json=jdump(spec.asset_ids or []),
                scene_asset_id=spec.scene_asset_id,
                emotion=spec.emotion,
                camera_move=spec.camera_move,
                duration_sec=int(spec.duration_sec or 5),
                lines_json=jdump(spec.lines or []),
                shot_size=(spec.shot_size if spec.shot_size is not None
                           else getattr(old, "shot_size", ""))[:16] if old is not None
                else (spec.shot_size or "")[:16],
                character_action=(spec.character_action if spec.character_action is not None
                                  else getattr(old, "character_action", "")),
                scene_tags=jdump(spec.scene_tags if spec.scene_tags is not None
                                 else jload(getattr(old, "scene_tags", "[]"), [])),
                lighting_and_atmosphere=(spec.lighting_and_atmosphere
                                         if spec.lighting_and_atmosphere is not None
                                         else getattr(old, "lighting_and_atmosphere", "")),
                audio_effects=(spec.audio_effects if spec.audio_effects is not None
                               else getattr(old, "audio_effects", "")),
                shot_language_json=jdump(spec.shot_language_json
                                         if spec.shot_language_json is not None
                                         else jload(getattr(old, "shot_language_json", "{}"), {})),
                staging=jdump(staging_val or {}),
                eyeline=jdump(eyeline_val or {}),
            )
            # 继承旧产物；改动过的镜图/音置 stale（产物保留，黄点提示重新生成）
            if old is not None:
                shot.image_path = old.image_path
                shot.image_seed = old.image_seed
                shot.audio_path = old.audio_path
                shot.video_path = old.video_path
                shot.video_task_id = old.video_task_id
                shot.video_status = old.video_status
                audio_changed = _audio_changed(old, spec)
                visual_changed = _visual_changed(old, spec)
                shot.image_status = "stale" if visual_changed else old.image_status
                shot.audio_status = "stale" if audio_changed else old.audio_status
                if visual_changed:
                    # 画面/表演变了，已生成视频必须重做；音频不受影响
                    shot.video_status = "stale"
            s.add(shot)
        ep.shots_version = int(ep.shots_version or 0) + 1
        await s.commit()
        return {"shots_version": ep.shots_version}


def _audio_changed(old: DramaShot, spec: ShotPatch) -> bool:
    """只有台词变化才让音频 stale（镜头语言/表演变化不影响 TTS 输入）。"""
    return (old.lines_json or "[]") != jdump(spec.lines or [])


def _normalized_shot_blocking(
    spec: ShotPatch, old: DramaShot | None, character_ids: set[int],
) -> tuple[dict, dict]:
    """HITL 提交的站位/视线：按真实角色 id 编译并逐项降级，非法字段绝不落库。

    与设计 §5.7「ShotPatch 复用 schema 校验」对应：结构非法不报错阻断编辑，
    而是回落到确定性默认值（用户可再次修改）。
    """
    from ..services.drama import model_capabilities as cap_mod
    from ..services.drama import shot_language as lang

    lines = [x for x in (spec.lines or []) if isinstance(x, dict)]
    speakers = [
        int(ln.get("speaker_asset_id") or 0) for ln in lines
        if ln.get("speaker_asset_id") is not None
    ]
    chars: list[int] = []
    for raw in spec.asset_ids or []:
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            continue
        if aid in character_ids and aid not in chars:
            chars.append(aid)
    scene_type = lang.classify_scene(chars, speakers)
    existing_staging = spec.staging if spec.staging is not None else jload(
        getattr(old, "staging", "{}"), {})
    existing_eyeline = spec.eyeline if spec.eyeline is not None else jload(
        getattr(old, "eyeline", "{}"), {})
    # W128：HITL 明确要求镜头接触时打上 contactSource=hitl；后续编译/拆段/重试
    # 不得洗掉。普通编辑不动来源（保持 generated，避免误给特权）。
    if isinstance(existing_eyeline, dict):
        contact = str(existing_eyeline.get("cameraContact") or "")
        if contact == "hitl_override" or existing_eyeline.get("contactSource") == "hitl":
            existing_eyeline = dict(existing_eyeline)
            existing_eyeline["contactSource"] = "hitl"
            if contact not in lang.CAMERA_CONTACTS:
                existing_eyeline["cameraContact"] = "hitl_override"
    profile = cap_mod.resolve_video_profile()
    warnings: list[str] = []
    blocking = lang.compile_blocking(
        scene_type=scene_type, focus_id=chars[0] if chars else None,
        character_ids=chars, speaker_ids=speakers,
        staging=existing_staging or None, eyeline=existing_eyeline or None,
        capability=profile,
        # HITL 提交了 staging 才视为人工构图（永不轮换）；只改 eyeline 时允许
        # 编译器按 contact 收敛构图（如 hitl_override 自动转为正视镜头）。
        preserve_composition=spec.staging is not None, warnings=warnings,
    )
    staging = blocking["staging"]
    eyeline = blocking["eyeline"]
    if lang.validate_blocking(staging, eyeline, chars, speakers):
        staging = lang.default_staging(
            scene_type, chars[0] if chars else None, chars, speakers)
        eyeline = lang.default_eyeline(scene_type, staging)
    return staging, eyeline


def _blocking_differs(old: DramaShot, spec: ShotPatch) -> bool:
    """站位/视线变化同样属于视觉变化：图与视频 stale，音频不受影响。"""
    for col, field in (("staging", "staging"), ("eyeline", "eyeline")):
        new_val = getattr(spec, field, None)
        if new_val is None:      # None = 沿用旧值；{} 是显式重置，同样算变化
            continue
        if jload(getattr(old, col, "{}"), {}) != new_val:
            return True
    return False


def _visual_changed(old: DramaShot, spec: ShotPatch) -> bool:
    """画面/表演/镜头语言变化 → 图与视频 stale。"""
    return (
        (old.scene_desc or "") != (spec.scene_desc or "")
        or (old.emotion or "") != (spec.emotion or "")
        or (old.camera_move or "") != (spec.camera_move or "")
        or int(old.duration_sec or 5) != int(spec.duration_sec or 5)
        or jload(old.asset_ids_json, []) != list(spec.asset_ids or [])
        or _blocking_differs(old, spec)
        or (getattr(old, "shot_size", "") or "") != (
            spec.shot_size if spec.shot_size is not None else (getattr(old, "shot_size", "") or ""))
        or (getattr(old, "character_action", "") or "") != (
            spec.character_action if spec.character_action is not None
            else (getattr(old, "character_action", "") or ""))
        or jload(getattr(old, "scene_tags", "[]"), []) != (
            list(spec.scene_tags) if spec.scene_tags is not None
            else jload(getattr(old, "scene_tags", "[]"), []))
        or (getattr(old, "lighting_and_atmosphere", "") or "") != (
            spec.lighting_and_atmosphere if spec.lighting_and_atmosphere is not None
            else (getattr(old, "lighting_and_atmosphere", "") or ""))
        or (getattr(old, "audio_effects", "") or "") != (
            spec.audio_effects if spec.audio_effects is not None
            else (getattr(old, "audio_effects", "") or ""))
        or jload(getattr(old, "shot_language_json", "{}"), {}) != (
            spec.shot_language_json if spec.shot_language_json is not None
            else jload(getattr(old, "shot_language_json", "{}"), {}))
    )


# =====================================================================
# 7.6 单元重试
# =====================================================================

class PromptOverrideReq(BaseModel):
    # None = 不修改这一项；空串 = 清除 override 回到 AI 稿
    image_prompt: str | None = Field(default=None, max_length=8000)
    video_prompt: str | None = Field(default=None, max_length=8000)
    edit_note: str | None = Field(default=None, max_length=512)
    expected_version: int | None = Field(default=None, ge=0)


@router.put("/shots/{shot_id}/prompt-override")
async def put_shot_prompt_override(
    shot_id: int, req: PromptOverrideReq, user: User = Depends(get_current_user),
):
    """人工提示词 override 的写入口（W234）。

    - 只写 `image_prompt_override` / `video_prompt_override` 两列；未传的字段保持原值，
      传空串 = **清除 override 回到 AI 稿**；
    - 落一条内容版本（`target_type=shot_prompts`、`source=human`、带 note），并发沿用版本机制
      （可选 `expected_version`，不匹配 409）；
    - ready 的图/视频按契约 A.3-3 置 `stale`（不删产物）；**不触发任何自动重跑**，
      也不影响其它镜；override 只影响该镜下次生成。
    """
    from ..services.drama import content_versions as _cv

    # 先补齐 override 列/版本表（幂等，事务外），避免首次写入时报缺列
    await _cv.ensure_content_schema()
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        current_img, current_vid = await _cv.load_prompt_overrides(s, int(shot.id))
        new_img = (current_img if req.image_prompt is None
                   else str(req.image_prompt).strip())
        new_vid = (current_vid if req.video_prompt is None
                   else str(req.video_prompt).strip())
        try:
            await _cv.write_prompt_overrides(
                s, shot_id=int(shot.id), image_prompt=new_img, video_prompt=new_vid,
            )
            # 版本内容 = 本次修改后的**生效稿**（write_business=False：避免把 AI 稿固化成 override）
            effective = await _cv.read_business_content(
                s, shot.drama_id, "shot_prompts", str(shot.id),
            )
            result = await _cv.append_content_version(
                s, drama_id=shot.drama_id, target_type="shot_prompts",
                target_id=str(shot.id), content=effective, source="human",
                expected_version=req.expected_version,
                edit_note=(req.edit_note or "人工提示词 override"),
                actor_user_id=user.id, locked=True, write_business=False,
            )
            await s.commit()
        except _cv.ContentError as e:
            await s.rollback()
            detail = {"detail": str(e), "code": e.code}
            if isinstance(e, _cv.ContentVersionConflict):
                detail.update({
                    "current_version": e.current_version,
                    "current_content_hash": e.current_hash,
                    "etag": _cv.make_etag(e.current_version, e.current_hash or ""),
                })
            raise HTTPException(status_code=e.status, detail=detail) from e
        result = result or {}
        return {
            "shot_id": int(shot.id),
            "image_prompt_override": new_img,
            "video_prompt_override": new_vid,
            "image_prompt_effective": effective.get("image_prompt", ""),
            "video_prompt_effective": effective.get("video_prompt", ""),
            "version": result.get("version"),
            "content_hash": result.get("content_hash"),
            "etag": result.get("etag"),
            "stale": True,
            "note": req.edit_note or "人工提示词 override",
        }


@router.post("/shots/{shot_id}/regenerate-image", status_code=202)
async def regen_shot_image(shot_id: int, req: AuthorizationReq | None = None,
                           trigger: str = Query("manual"),
                           user: User = Depends(get_current_user)):
    """人工重跑一镜（契约 §E.4）：`trigger=manual` 只出一张、不增质量重试计数。

    管理员/脚本可用 `?trigger=auto` 走自动质检重试链（仍计预算）。
    """
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        await _ensure_writable(s, shot.drama_id, "分镜图重生成")
        auth_id = await _authorize(s, action="regenerate_paid", req=req, user=user,
                                   scope_kind="shot", scope_ids=[shot_id, shot.drama_id])
        project = await s.get(DramaProject, shot.drama_id)
        shot.image_status = "pending"
        await s.commit()
    import asyncio

    from ..services.drama import shots as shots_mod

    manual = str(trigger or "").strip().lower() != "auto"
    asyncio.create_task(shots_mod.generate_shot_image(
        shot.drama_id, shot.owner_user_id, shot_id, project, seed_offset=1,
        manual=manual,
    ))
    return {"shot_id": shot_id, "status": "queued",
            "trigger": "manual" if manual else "auto", "authorization_id": auth_id}


@router.post("/shots/{shot_id}/regenerate-audio", status_code=202)
async def regen_shot_audio(shot_id: int, req: AuthorizationReq | None = None,
                           user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        await _ensure_writable(s, shot.drama_id, "配音重生成")
        auth_id = await _authorize(s, action="regenerate_paid", req=req, user=user,
                                   scope_kind="shot", scope_ids=[shot_id, shot.drama_id])
        project = await s.get(DramaProject, shot.drama_id)
        shot.audio_status = "pending"
        await s.commit()
    import asyncio

    from ..services.drama import tts as tts_mod

    asyncio.create_task(tts_mod.synthesize_shot(
        shot.drama_id, shot.owner_user_id, shot_id, project.narrator_voice_id,
    ))
    return {"shot_id": shot_id, "status": "queued", "authorization_id": auth_id}


@router.post("/shots/{shot_id}/regenerate-video", status_code=202)
async def regen_shot_video(shot_id: int, req: AuthorizationReq | None = None,
                           user: User = Depends(get_current_user)):
    _drama_enabled()
    pid, _mid, _prov = get_active("video")
    if not pid:
        raise HTTPException(409, "未配置视频模型")
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        await _ensure_writable(s, shot.drama_id, "视频重生成")
        auth_id = await _authorize(s, action="regenerate_paid", req=req, user=user,
                                   scope_kind="shot", scope_ids=[shot_id, shot.drama_id])
        shot.video_status = "pending"
        await s.commit()
        drama_id, owner_user_id = shot.drama_id, shot.owner_user_id
    # 与图片/配音补跑一致：必须真的起后台任务，否则状态永远停在 pending
    import asyncio

    from ..services.drama import video as video_mod

    asyncio.create_task(video_mod.generate_shot_video(drama_id, owner_user_id, shot_id))
    return {"shot_id": shot_id, "status": "queued", "authorization_id": auth_id}


@router.post("/shots/{shot_id}/skip-video")
async def skip_shot_video(shot_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        shot.video_status = "skipped"
        await s.commit()
    return {"shot_id": shot_id, "video_status": "skipped"}


# =====================================================================
# 7.7 状态、队列与成本
# =====================================================================

@router.get("/status")
async def drama_status(user: User = Depends(get_current_user)):
    pid, _mid, _prov = get_active("video")
    ipid, _imid, _iprov = get_active("image")
    factory = get_session_factory()
    async with factory() as s:
        queued = (await s.execute(
            select(func.count()).select_from(DramaGenerationTask)
            .where(DramaGenerationTask.status.in_(("queued", "running")))
        )).scalar_one()
        running = (await s.execute(
            select(DramaGenerationTask).where(DramaGenerationTask.status == "running")
            .order_by(DramaGenerationTask.updated_at.desc()).limit(1)
        )).scalars().first()
    return {
        "enabled": bool(settings.DRAMA_ENABLED),
        "video_active": bool(pid),
        "image_active": bool(ipid),
        "queued": queued,
        "running": running[0] if running else None,
    }


@router.get("/projects/{drama_id}/tasks")
async def list_tasks(drama_id: str, page: int = Query(default=1, ge=1),
                     page_size: int = Query(default=20, ge=1),
                     user: User = Depends(get_current_user)):
    page_size = min(page_size, 100)   # W324：超上限静默截断，不 422
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        stmt = select(DramaGenerationTask).where(DramaGenerationTask.drama_id == drama_id)
        total = (await s.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        rows = (await s.execute(
            stmt.order_by(DramaGenerationTask.created_at.desc())
            .offset((page - 1) * page_size).limit(page_size)
        )).scalars().all()
    return {"items": [_task_public(t) for t in rows], "total": total, "page": page, "page_size": page_size}


def _task_public(t: DramaGenerationTask) -> dict:
    return {
        "task_id": t.id, "drama_id": t.drama_id, "episode_id": t.episode_id,
        "stage": t.stage, "status": t.status, "cost_cny": t.cost_cny, "error": t.error,
        "progress": jload(t.progress_json, {}),
        "started_at": _dt(t.started_at), "finished_at": _dt(t.finished_at),
        "created_at": _dt(t.created_at),
    }


@router.get("/projects/{drama_id}/usage")
async def project_usage(drama_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        rows = (await s.execute(
            select(DramaUsage.stage, func.sum(DramaUsage.calls), func.sum(DramaUsage.chars),
                   func.sum(DramaUsage.cost_cny), func.sum(DramaUsage.credits),
                   func.max(DramaUsage.cny_unknown), DramaUsage.estimated)
            .where(DramaUsage.drama_id == drama_id).group_by(DramaUsage.stage, DramaUsage.estimated)
        )).all()
    out = []
    for stage, calls, chars, cost, credits, cny_unknown, estimated in rows:
        # W150：credits 为 NULL（老行/单价缺失）时返回 None，不用 0 冒充；
        # cny_unknown=True 表示该阶段存在 CNY 未知的生成（不能当免费）。
        out.append({
            "stage": stage, "calls": int(calls or 0), "chars": int(chars or 0),
            "cost_cny": round(float(cost or 0), 6),
            "credits": None if credits is None else round(float(credits), 6),
            "cny_unknown": bool(cny_unknown or 0),
            "estimated": bool(estimated),
        })
    return {"items": out}


@router.post("/projects/{drama_id}/unblock")
async def unblock_project(drama_id: str, req: AuthorizationReq | None = None,
                           user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        project = await _get_checked(s, drama_id, user)
        # W246：预算放行可能让冻结项目继续生成 —— 同样拦
        await _ensure_writable(s, drama_id, "预算放行")
        if float(project.spent_cny or 0) >= float(project.budget_cny or 0):
            raise HTTPException(409, "预算仍不满足（spent >= budget），请先调大 budget_cny")
        # W315：预算放行必须带理由，留痕与状态变更同一事务
        auth_id = await _authorize(s, action="unblock_project", req=req, user=user,
                                   scope_kind="project", scope_ids=[drama_id])
        if project.status == "blocked":
            project.status = "in_production" if any_episode(s, drama_id) else "draft"
        await s.commit()
        return {**drama_service.drama_public(project), "authorization_id": auth_id}


def any_episode(s, drama_id: str) -> bool:
    return True  # 简化：项目有集则 in_production（调用方已持有 session，这里避免嵌套查询）


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is None:
            raise HTTPException(404, "任务不存在")
        if not is_admin_user(user) and task.owner_user_id != user.id:
            raise HTTPException(403, "无权操作该任务")
        if task.status in ("queued", "running", "blocked"):
            task.status = "cancelled"
            task.finished_at = _utcnow()
            await s.commit()
        return {"task_id": task_id, "status": task.status}


# =====================================================================
# 7.8 产物访问
# =====================================================================

def _ticket_key() -> bytes:
    """下载票据 HMAC 密钥：复用 JWT_SECRET，派生专用 key，不硬编码。"""
    secret = str(getattr(settings, "JWT_SECRET", "") or "")
    if not secret:
        raise HTTPException(500, "服务端未配置 JWT_SECRET，无法签发下载票据")
    return hashlib.sha256(("drama-download-ticket:" + secret).encode("utf-8")).digest()


def _make_download_ticket(ep_id: str, variant: str, ttl: int = _DOWNLOAD_TICKET_TTL) -> str:
    payload = json.dumps(
        {"ep": ep_id, "v": variant, "exp": int(time.time()) + int(ttl)},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_ticket_key(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _validate_download_ticket(ticket: str, ep_id: str, variant: str) -> None:
    try:
        body, sig = (ticket or "").split(".", 1)
    except ValueError:
        raise HTTPException(403, "下载票据无效") from None
    expected = hmac.new(_ticket_key(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(403, "下载票据签名不符")
    try:
        padded = body + "=" * (-len(body) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, TypeError):
        raise HTTPException(403, "下载票据内容无效") from None
    if data.get("ep") != ep_id or data.get("v") != variant:
        raise HTTPException(403, "下载票据与目标集/版本不匹配")
    if int(data.get("exp") or 0) < int(time.time()):
        raise HTTPException(403, "下载票据已过期")


async def _current_qa_report(session, ep: DramaEpisode) -> dict | None:
    """取与**当前** compose_key 一致的最近 qa_report；无报告或旧 key 均返回 None。

    契约 §3.3/§3.4：下载只看当前报告 `overall.blocking`，历史无报告一律放行。
    """
    compose_key = (getattr(ep, "compose_key", None) or "").strip()
    if not compose_key:
        return None
    rows = list((await session.execute(
        select(DramaGenerationTask).where(
            DramaGenerationTask.episode_id == ep.id,
            DramaGenerationTask.stage == "compose",
        ).order_by(DramaGenerationTask.created_at.desc()).limit(20)
    )).scalars().all())
    for task in rows:
        try:
            progress = json.loads(task.progress_json or "{}")
        except (TypeError, ValueError):
            continue
        report = progress.get("qa_report") if isinstance(progress, dict) else None
        if isinstance(report, dict) and report.get("compose_key") == compose_key:
            return report
    return None


def _qa_blocked_detail(report: dict) -> dict:
    reasons = []
    for gate in report.get("gates") or []:
        if isinstance(gate, dict) and gate.get("level") == "block":
            measured = gate.get("measured") or {}
            reasons.append(str(measured.get("reasons") or gate.get("error_kind") or gate.get("id")))
    return {
        "code": "DRAMA_QA_BLOCKED",
        "report_id": report.get("report_id"),
        "compose_key": report.get("compose_key"),
        "message": "成片质检阻断，禁止下载：" + ("；".join(reasons) or "客观音画缺陷"),
    }


async def _inspect_for_download(session, ep: DramaEpisode, variant: str) -> dict:
    """W304：下载前完整核验（9 项必备件，产品口径「先坏后缺」；只读）。"""
    shots = (await session.execute(
        select(DramaShot).where(DramaShot.episode_id == ep.id).order_by(DramaShot.idx)
    )).scalars().all()
    report = await _current_qa_report(session, ep)
    return await completeness.inspect_episode(
        drama_id=ep.drama_id, episode=ep, shots=shots, variant=variant,
        report=report,
    )


async def _raise_if_qa_blocked(session, ep: DramaEpisode, variant: str = "storyboard") -> dict:
    """W304 下载闸门：三态（pass/incomplete/blocked）+ 缺件清单。

    产品口径（incomplete-spec-20261217）：
    - `blocked`（有 defective / QA blocking）→ 409 `DRAMA_QA_BLOCKED`；
    - `incomplete`（缺件 / 无法确认）→ 409 `DRAMA_QA_INCOMPLETE`（带 items）；
    - `pass` + 有 `legacy` 项（旧片缺 qa_report/manifest）→ **放行**，响应头标「历史未检」；
    - `pass` → 放行。**没有任何入口能把状态改成 pass**。
    """
    inspection = await _inspect_for_download(session, ep, variant)
    status = str(inspection.get("status") or "incomplete")
    items = list(inspection.get("items") or [])
    defective = [x for x in items if x.get("state") == "defective"]
    lacking = [x for x in items if x.get("state") in ("missing", "unverifiable")]
    if status == "blocked":
        reasons = "；".join(str(x.get("message") or x.get("kind")) for x in defective[:5])
        raise HTTPException(status_code=409, detail={
            "code": "DRAMA_QA_BLOCKED",
            "status": "blocked",
            "items": defective,
            "checker_version": inspection.get("checker_version"),
            "message": "成片有阻断项，禁止下载：" + (reasons or "客观缺陷"),
        })
    if status == "incomplete":
        labels = "、".join(str(x.get("label") or x.get("kind")) for x in lacking)
        raise HTTPException(status_code=409, detail={
            "code": "DRAMA_QA_INCOMPLETE",
            "status": "incomplete",
            "items": lacking,
            "missing_items": lacking,
            "checker_version": inspection.get("checker_version"),
            "message": f"成片未齐件（{labels or '必备件缺失'}），禁止下载",
        })
    return inspection


def _apply_inspection_header(response, inspection: dict):
    """下载响应标三态/历史未检（前端/用户可见；不改响应体）。"""
    try:
        response.headers["X-Drama-Inspection"] = str(inspection.get("status") or "")
        if bool(inspection.get("legacy")):
            # 响应头只能 latin-1：用标记值，页面文案由前端映射「历史未检」
            response.headers["X-Drama-Legacy"] = "1"
    except Exception:  # noqa: BLE001  响应头失败不影响下载
        pass
    return response


@router.post("/episodes/{ep_id}/download-ticket")
async def create_download_ticket(
    ep_id: str, variant: str = Query(default="storyboard", pattern="^(storyboard|full)$"),
    user: User = Depends(get_current_user),
):
    """短时效下载票据（60s）：给浏览器 <a href> 原生下载用，可流式/带进度。"""
    if variant not in _DOWNLOAD_VARIANTS:
        raise HTTPException(422, "variant 不支持")
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        project = await _get_checked(s, ep.drama_id, user)
        # W246：冻结项目不得导出成片
        await _ensure_writable(s, ep.drama_id, "导出成片")
        # W399：导出前扫描残留占位符（在 QA 闸门之前先给可读原因）
        await _raise_if_placeholder_residue(s, project, ep)
        await _raise_if_qa_blocked(s, ep, variant)
    ticket = _make_download_ticket(ep_id, variant)
    return {
        "url": f"/api/drama/episodes/{ep_id}/download?variant={variant}&ticket={ticket}",
        "expires_in": _DOWNLOAD_TICKET_TTL,
    }


_DOWNLOAD_URL_TTL = 60  # 预签名直链有效期（秒）：够浏览器发起下载即可


_ILLEGAL_FILENAME_CHARS = '\\/:*?"<>|\r\n\t'
_FILENAME_TITLE_LIMIT = 40


def _safe_filename_part(text: str, limit: int = _FILENAME_TITLE_LIMIT) -> str:
    """文件名片段：去路径分隔符/系统保留字符/控制符，压缩空白并限长。"""
    cleaned = "".join(
        "" if ch in _ILLEGAL_FILENAME_CHARS else ch for ch in (text or "")
    )
    cleaned = " ".join(cleaned.split()).strip(" ._")
    cleaned = cleaned.replace("：", "_").replace("·", "_").replace("…", "")
    return cleaned[:limit].strip(" ._") or "漫剧"


def _download_filename(
    ep: DramaEpisode, project: DramaProject, variant: str = "full",
    *, title: str | None = None,
) -> str:
    """规范下载名：`{项目名}_第NN集_完整版_YYYYMMDD.mp4`。

    - 不带内部 id、不出现 `ep1_full` 这类英文内部名；
    - 集号补零，跨集下载后排序稳定（100 以上自然进位为三位）；
    - 日期取成片文件 mtime（重新合成后能区分版本），取不到时用今天。
    """
    raw_title = title if title is not None else (getattr(project, "title", "") or "")
    title = _safe_filename_part(raw_title)
    idx = int(getattr(ep, "idx", 0) or 0)
    label = "完整版" if variant == "full" else "图文版"
    day = time.strftime("%Y%m%d")
    try:
        local = (
            Path(settings.DATA_DIR) / "drama" / project.id / "compose"
            / f"ep{ep.id[:8]}_{variant}.mp4"
        )
        day = time.strftime("%Y%m%d", time.localtime(local.stat().st_mtime))
    except OSError:
        pass
    return f"{title}_第{idx:02d}集_{label}_{day}.mp4"


def _presign_download_url(storage, key: str, filename: str) -> str | None:
    """短时效下载直链；自定义后端/测试替身没接收 expires_in 时退化为旧签名。"""
    try:
        return storage.url(key, filename=filename, disposition="attachment",
                           expires_in=_DOWNLOAD_URL_TTL)
    except TypeError:
        return storage.url(key, filename=filename, disposition="attachment")


async def _archived_compose_key(storage, ep: DramaEpisode, keys: list[str]) -> str | None:
    """找出确实已归档的成片 key：DB compose_key 直接采信，其余 HEAD 探测。"""
    if ep.compose_key and ep.compose_key in keys:
        return ep.compose_key
    exists = getattr(storage, "exists", None)
    if exists is None:
        return None
    for key in keys:
        if not key:
            continue
        try:
            if await exists(key):
                return key
        except Exception as e:  # noqa: BLE001  探测失败按未归档处理，回退本地
            logger.warning("[drama] 成片归档探测失败 key=%s: %s: %s", key, type(e).__name__, e)
    return None


async def _raise_if_placeholder_residue(session, project: DramaProject, ep: DramaEpisode) -> None:
    """W399：导出/合成前的残留占位符闸门（NAMING_ENABLED=false 同样拦）。"""
    from ..services.drama import names as names_mod

    residues = await names_mod.episode_placeholder_residue(session, project, ep)
    if residues:
        raise HTTPException(status_code=409, detail={
            "detail": names_mod.residue_message(residues),
            "code": "PLACEHOLDER_RESIDUE",
            "placeholders": residues[:20],
        })


async def _download_response(
    ep: DramaEpisode, project: DramaProject, variant: str,
    *, title: str | None = None,
):
    filename = _download_filename(ep, project, variant, title=title)
    local_name = f"ep{ep.id[:8]}_{variant}.mp4"
    local = Path(settings.DATA_DIR) / "drama" / project.id / "compose" / local_name
    canonical = drama_archive.object_key(project.id, "compose", local_name)
    # DB 只存最近一次合成 key：只有文件名对得上本次 variant 才能直接采信
    known = ep.compose_key if (ep.compose_key or "").endswith("/" + local_name) else None
    keys = [k for k in dict.fromkeys([known, canonical]) if k]
    storage = get_storage()

    # 1) 已归档 → 302 直连对象存储预签名 URL：浏览器直连 COS，有进度、可续传，
    #    后端不再为 18–24MB 成片占用带宽/内存。
    if getattr(storage, "archives_remotely", False):
        key = await _archived_compose_key(storage, ep, keys)
        if key:
            url = _presign_download_url(storage, key, filename)
            if url:
                return RedirectResponse(url=url, status_code=302)

    # 2) 本地文件：本地存储后端 / 未归档 / 预签名为空时回退流式下载
    if local.is_file():
        return FileResponse(str(local), media_type="video/mp4", filename=filename)

    # 3) 已归档但本地副本被清理：回源到本地缓存再流式（历史行为）
    for key in keys:
        dest = await drama_archive.fetch_to_cache(key)
        if dest is not None:
            return FileResponse(str(dest), media_type="video/mp4", filename=filename)

    # 4) 兼容历史 media_key（含 S3_PREFIX）的签名直链
    key = media_key(f"drama/{project.id}", "compose", local_name)
    url = _presign_download_url(storage, key, filename)
    if url:
        return RedirectResponse(url=url, status_code=302)
    raise HTTPException(404, "产物不存在，请先生成")


@router.get("/episodes/{ep_id}/qa-report")
async def get_episode_qa_report(
    ep_id: str, user: User = Depends(get_current_user),
):
    """当前成片的 qa_report（历史无报告返回 status=missing，不是 404）。"""
    factory = get_session_factory()
    async with factory() as s:
        ep = await _get_episode_checked(s, ep_id, user)
        await _get_checked(s, ep.drama_id, user)
        report = await _current_qa_report(s, ep)
    if report is None:
        return {"status": "missing", "report": None}
    return {"status": "ok", "report": report}


@ticket_router.get("/episodes/{ep_id}/download")
async def download_episode(
    ep_id: str,
    variant: str = Query(default="storyboard", pattern="^(storyboard|full)$"),
    ticket: str | None = Query(default=None),
    token: str | None = Query(default=None),
    creds: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
):
    """下载成片：有效 ticket 与 Bearer 登录二选一（旧 Bearer 路径行为不变）。"""
    factory = get_session_factory()
    rendered_title: str | None = None
    async with factory() as s:
        if ticket:
            _validate_download_ticket(ticket, ep_id, variant)
            ep = await s.get(DramaEpisode, ep_id)
            if ep is None:
                raise HTTPException(404, "集不存在")
            project = await s.get(DramaProject, ep.drama_id)
            if project is None:
                raise HTTPException(404, "漫剧项目不存在")
            # W246：冻结项目不得导出成片（ticket 路径同样拦）
            await _ensure_writable(s, ep.drama_id, "导出成片")
            await _raise_if_placeholder_residue(s, project, ep)
            from ..services.drama import names as names_mod

            name_ctx = await names_mod.load_name_context(s, project)
            rendered_title = names_mod.render_project_fields(project, name_ctx).get("title") or ""
            inspection = await _raise_if_qa_blocked(s, ep, variant)
        else:
            user = await get_current_user(creds=creds, token=token)
            ep = await _get_episode_checked(s, ep_id, user)
            project = await _get_checked(s, ep.drama_id, user)
            # W246：冻结项目不得导出成片
            await _ensure_writable(s, ep.drama_id, "导出成片")
            await _raise_if_placeholder_residue(s, project, ep)
            from ..services.drama import names as names_mod

            name_ctx = await names_mod.load_name_context(s, project)
            rendered_title = names_mod.render_project_fields(project, name_ctx).get("title") or ""
            inspection = await _raise_if_qa_blocked(s, ep, variant)
    response = await _download_response(ep, project, variant, title=rendered_title)
    return _apply_inspection_header(response, inspection)


@router.post("/projects/{drama_id}/cleanup-local")
async def cleanup_local_artifacts(drama_id: str, user: User = Depends(get_current_user)):
    """删除项目已归档产物的本地副本（COS 对象保留）。

    只删 DB 已记录归档 key 的文件（未归档/归档失败的本地文件不动，避免数据丢失）；
    项目有 queued/running 任务时拒绝（正在生成）。与 STORAGE_CLEANUP_LOCAL 无冲突：
    该开关只控制有声书构建后的自动清理，漫剧本地清理始终由用户显式触发。
    """
    factory = get_session_factory()
    async with factory() as s:
        await _get_checked(s, drama_id, user)
        running = (await s.execute(
            select(func.count()).select_from(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.status.in_(("queued", "running")),
            )
        )).scalar_one()
        if running:
            raise HTTPException(409, "项目正在生成中，暂不能清理本地文件")
    archived = await drama_archive.archived_local_paths(drama_id)

    deleted = 0
    freed = 0
    for path in archived:
        try:
            if path.is_file():
                size = path.stat().st_size
                path.unlink()
                deleted += 1
                freed += size
        except OSError as e:  # noqa: BLE001
            logger.warning("[drama] 清理本地产物失败 path=%s: %s", path, e)

    # ASR 段落缓存（shot_x.asr.json）随视频旁挂，不在归档清单里，单独清理
    asr_deleted = 0
    for cache in await drama_archive.asr_cache_paths(drama_id):
        try:
            if cache.is_file():
                size = cache.stat().st_size
                cache.unlink()
                deleted += 1
                freed += size
                asr_deleted += 1
        except OSError as e:  # noqa: BLE001
            logger.warning("[drama] 清理 ASR 缓存失败 path=%s: %s", cache, e)

    # 只删空目录（正在写入/播放的目录不会被误删）
    base = Path(settings.DATA_DIR) / "drama" / drama_id
    if base.is_dir():
        for sub in sorted(base.rglob("*"), key=lambda x: len(str(x)), reverse=True):
            if sub.is_dir():
                try:
                    sub.rmdir()
                except OSError:
                    pass
    logger.info("[drama] 清理本地产物 drama=%s files=%d bytes=%d asr_cache=%d",
                drama_id[:8], deleted, freed, asr_deleted)
    return {"ok": True, "deleted_files": deleted, "freed_bytes": freed,
            "archived_files": len(archived), "asr_cache_deleted": asr_deleted,
            "kept_remote": True}


@router.post("/assets/{asset_id}/regenerate-image", status_code=202)
async def regen_asset_image(asset_id: int, req: AuthorizationReq | None = None,
                            user: User = Depends(get_current_user)):
    """资产级重出图（兼容旧入口）：目标是该资产的 **default 状态**。

    W231：不再拒绝 prop（道具也出定妆图）；目标 default 已有图时由
    `asset_states.state_for_image` 推进一个新版本（v2/v3…），旧图永不覆盖。
    单状态精确重出图用 `POST /assets/{asset_id}/states/{state_id}/regenerate-image`。
    """
    return await _regen_asset_image(asset_id, None, user, req)


@router.post("/assets/{asset_id}/states/{state_id}/regenerate-image", status_code=202)
async def regen_asset_state_image(
    asset_id: int, state_id: int, req: AuthorizationReq | None = None,
    user: User = Depends(get_current_user),
):
    """单状态版本重出图（W231）：只动该 `state_key` 的当前版本，其它状态一律不碰。

    契约：
    - 出图落到「该 state_key 的当前最新版本」；已有图则推进 v(n+1)，旧版本行/文件保留，
      因此**失败不改变原图**（失败时本次新开的空版本会被撤销）。
    - 同一 `(asset, state_key)` 并发重复点击只排一次任务：第二次返回
      `status="running"`、`deduplicated=true`，不重复扣费。
    - 返回 `status` 三态：`accepted`（已受理）/ `running`（已在进行中）/
      被拒时抛 4xx 且带 `code`（ASSET_STATE_NOT_FOUND / IMAGE_PROVIDER_MISSING /
      IMAGE_COST_UNKNOWN / BUDGET_EXCEEDED）。
    """
    return await _regen_asset_image(asset_id, int(state_id), user, req)


async def _regen_asset_image(asset_id: int, state_id: int | None, user: User,
                             req: AuthorizationReq | None = None):
    """资产/状态重出图的公共实现（鉴权、在途去重、成本/预算预检、排后台任务）。"""
    import asyncio

    from ..services.drama import asset_states as asset_states_mod
    from ..services.drama import assets as assets_mod
    from ..services.drama.usage import (
        DramaBudgetExceeded,
        DramaCostUnknownError,
        assert_image_cost_known,
        check_budget,
    )

    factory = get_session_factory()
    async with factory() as s:
        asset = await _get_asset_checked(s, asset_id, user)
        # W246：冻结项目不得再出定妆图（单张/单状态都在这里拦）
        await _ensure_writable(s, asset.drama_id, "资产定妆图重生成")
        auth_id = await _authorize(s, action="regenerate_paid", req=req, user=user,
                                   scope_kind="asset",
                                   scope_ids=[asset_id, (state_id or 0), asset.drama_id])
        if state_id is not None:
            requested = await s.get(DramaAssetState, int(state_id))
            if requested is None or int(requested.asset_id) != int(asset.id):
                raise HTTPException(404, detail={
                    "detail": "状态版本不存在或不属于该资产",
                    "code": "ASSET_STATE_NOT_FOUND",
                })
            state_key = str(requested.state_key or asset_states_mod.DEFAULT_STATE_KEY)
        else:
            requested = None
            state_key = asset_states_mod.DEFAULT_STATE_KEY

        # 该 state_key 的当前最新版本（出图目标；旧版本 id 也能落到最新版本）
        latest = (
            await s.execute(
                select(DramaAssetState)
                .where(
                    DramaAssetState.asset_id == int(asset.id),
                    DramaAssetState.state_key == state_key,
                )
                .order_by(DramaAssetState.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        has_image = bool(latest is not None and str(latest.image_path or "").strip())
        next_version = int(latest.version or 1) + (1 if has_image else 0) if latest else 1
        target_state_id = int(latest.id) if latest is not None else None

        def _state_body(status: str, **extra) -> dict:
            return {
                "asset_id": int(asset.id),
                "asset_kind": str(asset.kind),
                "state_id": target_state_id,
                "state_key": state_key,
                "requested_state_id": state_id,
                "version": next_version,
                # 三态：accepted（已受理）/ running（已在进行中，未重复排任务）
                "status": status,
                # 兼容旧前端：只有真正排了任务才是 queued
                "queued": status == "accepted",
                **extra,
            }

        began = assets_mod.try_begin_asset_run(asset.id, state_key)
        if not began or await assets_mod.asset_run_in_flight(s, asset.id, state_key):
            # 已经在途：不排第二个任务、不再扣费（幂等返回）。
            # 若是「进程内拿到锁但数据库显示另一进程在跑」，必须把刚拿到的锁放回去，
            # 否则本进程会一直以为在途、挡住后续重试。
            if began:
                assets_mod.end_asset_run(asset.id, state_key)
            return _state_body("running", accepted=False, deduplicated=True,
                               state_id=target_state_id)

        try:
            # 预检：模型/单价/预算先判，能当场拒就当场拒（不排任务、不扣费）
            from ..ai.factory import get_image_provider
            from ..ai.image_context import media_gen_context

            with media_gen_context(
                drama_id=asset.drama_id,
                request_key=f"asset_{asset.id}_state_{target_state_id}_preflight",
                kind="asset",
            ):
                provider = get_image_provider()
            if provider is None:
                raise HTTPException(503, detail={
                    "detail": "未配置图片模型，无法重出定妆图",
                    "code": "IMAGE_PROVIDER_MISSING",
                })
            try:
                assert_image_cost_known(provider, calls=1)
            except DramaCostUnknownError as e:
                raise HTTPException(422, detail={
                    "detail": str(e), "code": "IMAGE_COST_UNKNOWN",
                }) from e
            try:
                await check_budget(s, asset.drama_id)
            except DramaBudgetExceeded as e:
                raise HTTPException(409, detail={
                    "detail": str(e), "code": "BUDGET_EXCEEDED",
                }) from e

            project = await s.get(DramaProject, asset.drama_id)
            if project is None:
                raise HTTPException(404, "漫剧项目不存在")
            # 旧入口语义保留：default 还没有可用图时才改成 draft 占位；
            # 已有旧图时不降级（出图期间旧图继续可用，失败也不影响它）。
            if state_id is None and not has_image:
                asset.status = "draft"
            await s.commit()
        except HTTPException:
            assets_mod.end_asset_run(asset.id, state_key)
            raise
        except Exception:
            assets_mod.end_asset_run(asset.id, state_key)
            raise

    asyncio.create_task(assets_mod.generate_asset_state_image_guarded(
        asset.drama_id, asset.owner_user_id, asset.id, project,
        state_id=target_state_id, state_key=state_key,
    ))
    return _state_body("accepted", accepted=True, deduplicated=False)


# =====================================================================
# 7.9 分镜 / 资产媒体访问（分镜图、配音、视频、定妆图）
# =====================================================================

_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
    ".mp4": "video/mp4",
}


def _safe_media_name(name: str, default: str) -> str:
    """可读下载名：去非法字符、限长；不暴露内部 id。"""
    base = (name or "").strip() or default
    for ch in '\\/:*?"<>|\r\n\t':
        base = base.replace(ch, "_")
    return base[:120].strip() or default


def _file_response(path: Path, download_name: str) -> FileResponse:
    media_type = _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        str(path),
        media_type=media_type,
        headers={
            # inline 让 <img>/<audio>/<video> 可直接播放，同时保留可读文件名供另存
            "Content-Disposition": (
                "inline; filename*=UTF-8''" + urllib.parse.quote(download_name, safe="")
            ),
            "Cache-Control": "private, max-age=300",
        },
    )


async def _media_response(
    value: str | None, *, download_name: str, not_found: str,
    storage_key: str | None = None,
) -> Response:
    """统一媒体响应。

    - http(s) URL（视频厂商产物）→ 302 直链
    - 本地存在的文件 → FileResponse
    - 本地缺失但 DB 有归档 key → 从对象存储回源到本地缓存（Path(DATA_DIR)/key）再返回
      （选回源而不是 302 签名直链：每次请求仍走登录态与归属校验，签名 URL 一旦外泄
      在有效期内可绕过鉴权；回源后还能用 FileResponse 支持 Range 播放）
    - 其余把 value 当作对象存储 key → 302 签名直链（兼容历史数据）
    - 都没有 → 404
    """
    if not value and not storage_key:
        raise HTTPException(404, not_found)
    if value and value.startswith(("http://", "https://")):
        return RedirectResponse(value, status_code=302)

    local = Path(value) if value else None
    if local is not None and local.is_file():
        return _file_response(local, download_name)

    if storage_key:
        dest = await drama_archive.fetch_to_cache(
            storage_key, local if local is not None else None,
        )
        if dest is not None:
            return _file_response(dest, download_name)

    if value and not value.startswith(("http://", "https://")):
        try:
            url = get_storage().url(
                value.lstrip("/"), filename=download_name, disposition="inline",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 媒体签名链接生成失败 path=%s: %s", value, e)
            url = None
        if url:
            return RedirectResponse(url, status_code=302)
    raise HTTPException(404, not_found)


async def _project_owned(session, drama_id: str, user: User) -> DramaProject:
    """媒体访问的归属校验统一走项目 owner（admin 例外）。"""
    project = await session.get(DramaProject, drama_id)
    if project is None:
        raise HTTPException(404, "漫剧项目不存在")
    if not is_admin_user(user) and project.owner_user_id != user.id:
        raise HTTPException(403, "无权访问该漫剧项目")
    return project


async def _shot_with_project(session, shot_id: int, user: User) -> tuple[DramaShot, DramaProject]:
    """shot → episode → drama_project → owner。"""
    shot = await session.get(DramaShot, shot_id)
    if shot is None:
        raise HTTPException(404, "分镜不存在")
    episode = await session.get(DramaEpisode, shot.episode_id)
    if episode is None:
        raise HTTPException(404, "集不存在")
    project = await _project_owned(session, shot.drama_id, user)
    return shot, project


async def _asset_with_project(session, asset_id: int, user: User) -> tuple[DramaAsset, DramaProject]:
    """asset → drama_project → owner。"""
    asset = await session.get(DramaAsset, asset_id)
    if asset is None:
        raise HTTPException(404, "资产不存在")
    project = await _project_owned(session, asset.drama_id, user)
    return asset, project


@router.get("/assets/{asset_id}/states/{state_id}/image")
async def get_asset_state_image(
    asset_id: int, state_id: int, user: User = Depends(get_current_user),
):
    """W242：按状态版本取定妆图（只读当前版本；供前端多状态缩略图）。

    与资产级 `/assets/{id}/image` 的差异：
    - 取的是**该 `state_key` 的当前版本**（前端传旧版本 id 也显示当前图，与单状态重出图一致）；
    - `state` 必须属于该 asset（跨资产一律 404，防越权）；
    - 没有图时返回结构化 404：在途生成 → `code=IMAGE_PENDING`，从未生成 → `code=ASSET_STATE_IMAGE_MISSING`；
    - 有 `image_key` 时沿用资产级接口的归档回源/预签名逻辑，不暴露绝对路径与 key。
    """
    factory = get_session_factory()
    async with factory() as s:
        asset, project = await _asset_with_project(s, asset_id, user)
        state = await s.get(DramaAssetState, int(state_id))
        if state is None or int(state.asset_id) != int(asset.id):
            raise HTTPException(404, detail={
                "detail": "状态版本不存在或不属于该资产",
                "code": "ASSET_STATE_NOT_FOUND",
            })
        # 同一 state_key 的当前版本（旧版本 id 也能看到当前图）
        current = (
            await s.execute(
                select(DramaAssetState)
                .where(
                    DramaAssetState.asset_id == int(asset.id),
                    DramaAssetState.state_key == str(state.state_key),
                )
                .order_by(DramaAssetState.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none() or state
        image_path = str(current.image_path or "").strip()
        image_key = str(current.image_key or "").strip()
        label = str(current.label or current.state_key or "").strip()
        name = _safe_media_name(f"{project.title}_{asset.name}_{label}.png", "定妆图.png")
        if image_path or image_key:
            return await _media_response(
                current.image_path, download_name=name,
                not_found="该状态的定妆图不存在", storage_key=current.image_key,
            )
        # 无图：区分「在途生成」与「从未生成」（进程内在途集合 + 数据库 pending 宽限）
        from ..services.drama import assets as assets_mod

        in_flight = (
            assets_mod.asset_run_active(asset.id, current.state_key)
            or await assets_mod.asset_run_in_flight(s, asset.id, current.state_key)
        )
        raise HTTPException(404, detail={
            "detail": "该状态正在生成，请稍后再试" if in_flight else "该状态尚无定妆图",
            "code": "IMAGE_PENDING" if in_flight else "ASSET_STATE_IMAGE_MISSING",
            "asset_id": int(asset.id),
            "state_id": int(current.id),
            "state_key": str(current.state_key),
            "image_status": str(current.image_status or ""),
        })


@router.get("/shots/{shot_id}/image")
async def get_shot_image(shot_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot, _project = await _shot_with_project(s, shot_id, user)
        name = _safe_media_name(f"分镜{shot.idx}.png", "分镜.png")
        return await _media_response(
            shot.image_path, download_name=name, not_found="分镜图尚未生成",
            storage_key=shot.image_key,
        )


@router.get("/shots/{shot_id}/candidates/{candidate_id}/image")
async def get_shot_candidate_image(shot_id: int, candidate_id: int,
                                   user: User = Depends(get_current_user)):
    """W219：候选图预览（登录态 + 归属校验；本地缺失时按归档 key 回源）。"""
    factory = get_session_factory()
    async with factory() as s:
        shot, _project = await _shot_with_project(s, shot_id, user)
        cand = await s.get(DramaShotCandidate, int(candidate_id))
        if cand is None or int(cand.shot_id) != int(shot.id) or cand.kind != "image":
            raise HTTPException(404, "候选图不存在")
        name = _safe_media_name(f"候选图{cand.attempt}.png", "候选图.png")
        return await _media_response(
            cand.path, download_name=name, not_found="候选图不存在",
            storage_key=cand.key,
        )


@router.get("/shots/{shot_id}/audio")
async def get_shot_audio(shot_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot, _project = await _shot_with_project(s, shot_id, user)
        name = _safe_media_name(f"分镜{shot.idx}.mp3", "分镜.mp3")
        return await _media_response(
            shot.audio_path, download_name=name, not_found="分镜配音尚未生成",
            storage_key=shot.audio_key,
        )


@router.get("/shots/{shot_id}/video")
async def get_shot_video(shot_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot, project = await _shot_with_project(s, shot_id, user)
        name = _safe_media_name(f"{project.title}_第{shot.idx}镜.mp4", f"第{shot.idx}镜.mp4")
        return await _media_response(
            shot.video_path, download_name=name, not_found="分镜视频尚未生成",
            storage_key=shot.video_key,
        )


@router.get("/assets/{asset_id}/image")
async def get_asset_image(asset_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        asset, project = await _asset_with_project(s, asset_id, user)
        name = _safe_media_name(f"{project.title}_{asset.name}.png", "定妆图.png")
        return await _media_response(
            asset.image_path, download_name=name, not_found="定妆图尚未生成",
            storage_key=asset.image_key,
        )

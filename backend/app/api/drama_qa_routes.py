"""漫剧质检/重试路由（P4 · 契约 §E.3/§E.4）。

只提供人工入口（不触发生成、不扣费）：

    GET  /api/drama/shots/{shot_id}/candidates               候选列表 + blocked 摘要
    POST /api/drama/shots/{shot_id}/candidates/{cid}/select  选定候选（清 blocked）
    POST /api/drama/shots/{shot_id}/unblock                  人工解锁（置 pending，不重置计数）

自动质检与重试在 `services/drama/shots.py` 内完成；本文件不写生成逻辑。
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from ..db.models import DramaEpisode, DramaProject, DramaShot, DramaShotCandidate, User
from ..db.session import get_session_factory
from ..services.drama import image_qa
from ..services.drama.shots import (
    QA_BLOCKED_REASONS, clear_shot_blocked, shot_blocked_fields,
)
from ..services.drama.archive import archive_in_background, set_shot_key
from ..services.ownership import is_admin_user
from .routes import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/drama", tags=["drama"])


class UnblockReq(BaseModel):
    """放行质检阻断（W320：action=`qa_unblock`）。

    `reason_text` 是产品规格字段名，`reason` 是历史字段名（两者都给以 `reason_text` 为准）。
    """
    reason: str = Field(default="", max_length=512)
    reason_code: str = Field(default="", max_length=64)
    reason_text: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def _merge_reason_text(self):
        if self.reason_text:
            self.reason = self.reason_text
        return self


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _get_shot_checked(s, shot_id: int, user: User) -> DramaShot:
    shot = await s.get(DramaShot, int(shot_id))
    if shot is None:
        raise HTTPException(404, "分镜不存在")
    project = await s.get(DramaProject, shot.drama_id)
    owner = project.owner_user_id if project is not None else None
    if not is_admin_user(user) and owner != user.id:
        raise HTTPException(403, "无权访问该分镜")
    return shot


def _candidate_public(row: DramaShotCandidate) -> dict:
    try:
        qa = json.loads(row.qa_json or "{}")
    except (TypeError, ValueError):
        qa = {}
    return {
        "id": int(row.id), "attempt": int(row.attempt), "kind": row.kind,
        "status": row.status, "path": row.path, "key": row.key,
        # W219：前端直接用这个 URL（需带登录态 fetch；不暴露绝对路径/存储 key）
        "preview_url": (f"/api/drama/shots/{int(row.shot_id)}/candidates/"
                        f"{int(row.id)}/image"),
        "model": row.model, "prompt_hash": row.prompt_hash,
        "qa_status": qa.get("status"),
        "qa_issues": qa.get("issues") or [],
        "created_at": (row.created_at.isoformat(sep=" ", timespec="seconds")
                       if getattr(row, "created_at", None) else None),
        "selected_at": (row.selected_at.isoformat(sep=" ", timespec="seconds")
                        if getattr(row, "selected_at", None) else None),
    }


@router.get("/qa/health")
async def qa_health() -> dict:
    return {"router": "drama_qa", "status": "ready", "qa_enabled": image_qa.qa_enabled()}


@router.get("/shots/{shot_id}/candidates")
async def list_shot_candidates(shot_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        rows = list((await s.execute(
            select(DramaShotCandidate)
            .where(DramaShotCandidate.shot_id == int(shot_id),
                   DramaShotCandidate.kind == "image")
            .order_by(DramaShotCandidate.attempt)
        )).scalars().all())
        episode = await s.get(DramaEpisode, shot.episode_id)
        limits = image_qa.limits_for(
            json.loads(shot.asset_ids_json or "[]"),
            await image_qa.shot_character_ids(s, shot.drama_id),
        )
        return {
            "shot_id": int(shot.id),
            "image_status": shot.image_status,
            **shot_blocked_fields(shot),
            "image_attempt": int(shot.image_attempt or 0),
            "episode_quality_retry_count": int(
                (episode.quality_retry_count if episode is not None else 0) or 0),
            "image_qa": json.loads(shot.image_qa_json or "{}"),
            "limits": {"per_shot": limits["per_shot"],
                       "per_episode": limits["per_episode"],
                       "multi_character": limits["multi_character"]},
            "error": shot.error,
            "candidates": [_candidate_public(r) for r in rows],
            "actions": (["select_candidate", "manual_regenerate", "unblock"]
                        if str(shot.image_status or "") == "blocked" else []),
        }


@router.post("/shots/{shot_id}/candidates/{candidate_id}/select")
async def select_shot_candidate(shot_id: int, candidate_id: int,
                                user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        cand = await s.get(DramaShotCandidate, int(candidate_id))
        if cand is None or int(cand.shot_id) != int(shot.id) or cand.kind != "image":
            raise HTTPException(404, "候选不存在")
        if not str(cand.path or "").strip() or not Path(cand.path).is_file():
            raise HTTPException(422, "该候选没有可用文件")
        rows = list((await s.execute(
            select(DramaShotCandidate).where(
                DramaShotCandidate.shot_id == int(shot.id),
                DramaShotCandidate.kind == "image",
            )
        )).scalars().all())
        for row in rows:
            row.status = "selected" if int(row.id) == int(cand.id) else "superseded"
            row.selected_at = _utcnow() if int(row.id) == int(cand.id) else row.selected_at
            row.selected_by_user_id = int(user.id) if int(row.id) == int(cand.id) else None
        shot.image_path = cand.path
        shot.image_status = "ready"
        shot.error = None
        try:
            shot.image_qa_json = cand.qa_json or shot.image_qa_json
        except Exception:  # noqa: BLE001 - QA 快照缺失不影响选定
            pass
        drama_id = str(shot.drama_id)
        await s.commit()
        await s.refresh(shot)
        # 选中文件也要归档（远端存储靠 image_key 提供服务，不归档会读到旧图）
        archive_in_background(
            drama_id, "image", Path(cand.path), filename=Path(cand.path).name,
            on_key=lambda k: set_shot_key(int(shot_id), "image_key", k),
        )
        logger.info("[drama.qa] 人工选定候选 shot=%s candidate=%s", shot_id, candidate_id)
        return {
            "shot_id": int(shot.id), "candidate_id": int(cand.id),
            "image_status": shot.image_status, "image_path": shot.image_path,
        }


@router.post("/shots/{shot_id}/unblock")
async def unblock_shot(shot_id: int, req: UnblockReq,
                       user: User = Depends(get_current_user)):
    """人工解锁：置 pending，**不重置**质量重试计数（契约 §E.4）。"""
    factory = get_session_factory()
    async with factory() as s:
        shot = await _get_shot_checked(s, shot_id, user)
        if str(shot.image_status or "") != "blocked":
            raise HTTPException(409, "只有 blocked 的镜头可以解锁")
        from ..services.drama import authorizations as auth_mod
        try:
            # W321：候选页/整集放行允许省略 reason_code → 默认 "other"（理由文本仍必填）
            auth_row = await auth_mod.authorize_user(
                s, action="qa_unblock", reason_code=(req.reason_code or "other"),
                reason=req.reason, actor_user_id=int(user.id),
                scope_kind="shot", scope_ids=[shot_id, shot.drama_id],
            )
        except auth_mod.AuthorizationInvalid as e:
            raise HTTPException(422, detail={"code": e.code, "detail": str(e)}) from e
        clear_shot_blocked(shot, reason=req.reason, user_id=int(user.id))
        await s.commit()
        logger.info("[drama.qa] 人工解锁 shot=%s user=%s reason=%s",
                    shot_id, user.id, (req.reason or "")[:200])
        return {
            "shot_id": int(shot.id), "image_status": shot.image_status,
            "image_attempt": int(shot.image_attempt or 0),
            "note": "已置 pending，不重置计数；可手动重新生成或等待阶段重跑",
            "authorization_id": int(auth_row.id),
        }

@router.post("/qa/episodes/{episode_id}/unblock")
async def unblock_episode_qa(episode_id: str, req: UnblockReq,
                             user: User = Depends(get_current_user)):
    """W219：整集放行**质检 blocked** 的镜头（不碰预算 blocked）。

    - 只处理 `blocked_reason ∈ QA_BLOCKED_REASONS` 的镜，置 pending；
    - **不重置** `image_attempt` / `quality_retry_count`；
    - 放行动作记账到镜头的 `preflight_warn_json.unblocked`
      （谁/何时/原因/原 blocked 值），不产生 `drama_usage`（没有实际花费）；
    - 二次确认由前端负责，后端只执行。
    """
    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is None:
            raise HTTPException(404, "集不存在")
        project = await s.get(DramaProject, episode.drama_id)
        owner = project.owner_user_id if project is not None else None
        if not is_admin_user(user) and owner != user.id:
            raise HTTPException(403, "无权访问该集")
        rows = list((await s.execute(
            select(DramaShot).where(
                DramaShot.episode_id == episode_id,
                DramaShot.image_status == "blocked",
            ).order_by(DramaShot.idx)
        )).scalars().all())
        qa_reasons = set(QA_BLOCKED_REASONS)
        from ..services.drama import authorizations as auth_mod
        try:
            # W321：候选页/整集放行允许省略 reason_code → 默认 "other"（理由文本仍必填）
            auth_row = await auth_mod.authorize_user(
                s, action="qa_unblock", reason_code=(req.reason_code or "other"),
                reason=req.reason, actor_user_id=int(user.id),
                scope_kind="episode", scope_ids=[episode_id, episode.drama_id],
            )
        except auth_mod.AuthorizationInvalid as e:
            raise HTTPException(422, detail={"code": e.code, "detail": str(e)}) from e
        unblocked: list[dict] = []
        skipped: list[dict] = []
        for shot in rows:
            fields = shot_blocked_fields(shot)
            reason = str(fields.get("blocked_reason") or "")
            item = {"shot_id": int(shot.id), "idx": int(shot.idx or 0),
                    "blocked_reason": reason or "unknown"}
            if reason in qa_reasons:
                clear_shot_blocked(shot, reason=req.reason, user_id=int(user.id))
                unblocked.append(item)
            else:
                skipped.append(item)
        await s.commit()
        logger.info("[drama.qa] 整集放行 ep=%s user=%s unblocked=%d skipped=%d",
                    episode_id, user.id, len(unblocked), len(skipped))
        return {
            "episode_id": episode_id,
            "unblocked": unblocked,
            "skipped": skipped,
            "reason": req.reason,
            "counts_reset": False,
            "authorization_id": int(auth_row.id),
            "note": "仅放行质检 blocked；预算 blocked 需单独处理；质量重试计数不重置",
        }
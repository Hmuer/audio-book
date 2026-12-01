"""AI 小说创作 REST 路由（浏览器侧，JWT 鉴权）。

前缀 /api/novel。所有写操作校验 CreationJob.owner_user_id。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, UTC
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Body
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select, delete

from ..db.session import get_session_factory
from ..db.models import CreationJob, NovelChapterDraft, NovelQueueItem, User
from ..core.config import settings
from ..services.ownership import is_admin_user
from ..services.novel import orchestrator, exporter
from ..services.novel.audiobook_bridge import to_audiobook, build_full_text
from ..services import novel_queue
from .routes import get_current_user

logger = logging.getLogger("novel.api")

router = APIRouter(prefix="/api/novel", tags=["novel"], dependencies=[Depends(get_current_user)])


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class CreateNovelReq(BaseModel):
    theme: str = ""
    genre: str = ""
    subgenre: str = ""
    audience: str = "general"
    target_chapters: int = 10
    words_per_chapter: int = 2500
    mode: str = "collab"  # collab|batch
    goal: str = "audiobook"  # audiobook|webnovel
    title: str = ""
    budget_cny: float = 0.0
    idempotency_key: Optional[str] = None
    auto_approve: bool = False


class StageReq(BaseModel):
    from_chapter: Optional[int] = None
    to_chapter: Optional[int] = None
    volume_idx: Optional[int] = None
    chapter_idx: Optional[int] = None


def _job_public(job: CreationJob) -> dict:
    payload = {}
    try:
        payload = json.loads(job.payload_json or "{}")
    except Exception:
        payload = {}
    progress = {}
    try:
        progress = json.loads(job.progress_json or "{}")
    except Exception:
        progress = {}
    concept = payload.get("concept", {})
    return {
        "job_id": job.job_id,
        "content_type": job.content_type,
        "title": job.title,
        "stage": job.stage,
        "status": job.status,
        "project_id": job.project_id,
        "cost_cny": round(float(job.spent_cny or 0.0), 4),
        "budget_cny": float(job.budget_cny or 0.0),
        "has_concept": bool(payload.get("concept")),
        "has_bible": bool(payload.get("bible")),
        "has_characters": bool(payload.get("characters")),
        "has_outline": bool(payload.get("outline")),
        "target_chapters": int(payload.get("params", {}).get("target_chapters")
                               or concept.get("target_chapters") or 0),
        "progress": progress,
        "error": job.error,
        "created_at": job.created_at.isoformat(sep=" ", timespec="seconds") if job.created_at else None,
        "updated_at": job.updated_at.isoformat(sep=" ", timespec="seconds") if job.updated_at else None,
    }


async def _get_job_checked(session, job_id: str, user: User, *, writable: bool = False) -> CreationJob:
    job = await session.get(CreationJob, job_id)
    if job is None or job.content_type != "novel":
        raise HTTPException(404, "创作任务不存在")
    if is_admin_user(user):
        return job
    owner = job.owner_user_id
    if writable:
        if owner == user.id:
            return job
        raise HTTPException(403, "无权操作该创作任务")
    if owner is None or owner == 0 or owner == user.id:
        return job
    raise HTTPException(403, "无权访问该创作任务")


def _ensure_enabled() -> None:
    if not getattr(settings, "NOVEL_ENABLED", False):
        raise HTTPException(404, "AI 小说创作未启用（NOVEL_ENABLED=false）")


@router.get("/health")
async def novel_health():
    return {"enabled": bool(getattr(settings, "NOVEL_ENABLED", False))}


@router.post("/jobs")
async def create_job(req: CreateNovelReq, user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        if req.idempotency_key:
            existing = (await s.execute(
                select(CreationJob).where(CreationJob.idempotency_key == req.idempotency_key)
            )).scalar_one_or_none()
            if existing:
                return _job_public(existing)
        job_id = uuid.uuid4().hex
        params = {
            "theme": req.theme, "genre": req.genre, "subgenre": req.subgenre,
            "audience": req.audience, "target_chapters": int(req.target_chapters or 10),
            "words_per_chapter": int(req.words_per_chapter or settings.NOVEL_CHAPTER_WORDS),
            "mode": req.mode, "goal": req.goal, "auto_approve": bool(req.auto_approve),
        }
        job = CreationJob(
            job_id=job_id, content_type="novel", workflow_version="novel-v1",
            stage="concept", status="draft", title=req.title or "",
            owner_user_id=user.id,
            idempotency_key=req.idempotency_key,
            payload_json=json.dumps({"params": params}, ensure_ascii=False),
            budget_cny=float(req.budget_cny or settings.NOVEL_BUDGET_CNY_PER_BOOK or 0.0),
            created_at=_utcnow(), updated_at=_utcnow(),
        )
        s.add(job)
        await s.commit()
        await s.refresh(job)
        return _job_public(job)


@router.get("/jobs")
async def list_jobs(status: Optional[str] = None, limit: int = 20, offset: int = 0,
                    user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(CreationJob).where(CreationJob.content_type == "novel")
        if not is_admin_user(user):
            stmt = stmt.where(CreationJob.owner_user_id == user.id)
        if status:
            stmt = stmt.where(CreationJob.status == status)
        rows = (await s.execute(stmt.order_by(CreationJob.created_at.desc())
                                .offset(max(0, offset)).limit(max(1, min(100, limit))))).scalars().all()
        return {"items": [_job_public(j) for j in rows], "limit": limit, "offset": offset}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user)
        return _job_public(job)


@router.get("/jobs/{job_id}/chapters")
async def list_chapters(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user)
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
            .order_by(NovelChapterDraft.chapter_idx, NovelChapterDraft.version)
        )).scalars().all()
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    return {"items": [
        {"chapter_idx": r.chapter_idx, "title": r.title, "word_count": r.word_count,
         "status": r.status, "version": r.version}
        for _, r in sorted(latest.items())
    ]}


@router.get("/jobs/{job_id}/chapters/{chapter_idx}")
async def get_chapter(job_id: str, chapter_idx: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user)
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.chapter_idx == chapter_idx,
            ).order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "章节不存在")
    body = ""
    try:
        from pathlib import Path
        body = Path(row.body_path).read_text(encoding="utf-8")
    except Exception:
        body = ""
    return {"chapter_idx": chapter_idx, "title": row.title, "content": body,
            "word_count": row.word_count, "status": row.status, "version": row.version,
            "qa": json.loads(row.qa_json) if row.qa_json else None}


@router.post("/jobs/{job_id}/stage/{stage}")
async def run_stage(job_id: str, stage: str, req: StageReq = Body(default=StageReq()),
                    user: User = Depends(get_current_user)):
    _ensure_enabled()
    if stage not in orchestrator.STAGE_HANDLERS:
        raise HTTPException(400, f"未知阶段: {stage}")
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        target = int((json.loads(job.payload_json or "{}").get("params", {}) or {}).get("target_chapters") or 10)
    queued = 0
    if stage == "write":
        lo = int(req.from_chapter or 1)
        hi = int(req.to_chapter or target)
        for idx in range(lo, hi + 1):
            await novel_queue.submit(job_id, "write", chapter_idx=idx)
            queued += 1
    elif stage == "qa":
        if req.chapter_idx:
            await novel_queue.submit(job_id, "qa", chapter_idx=int(req.chapter_idx))
            queued = 1
        else:
            for idx in range(1, target + 1):
                await novel_queue.submit(job_id, "qa", chapter_idx=idx)
                queued += 1
    else:
        await novel_queue.submit(job_id, stage)
        queued = 1
    return {"queued": queued, "stage": stage}


@router.post("/jobs/{job_id}/to-audiobook")
async def to_audiobook_ep(job_id: str, trigger_build: bool = False,
                          user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
    return await to_audiobook(job_id, trigger_build=trigger_build)


@router.get("/jobs/{job_id}/export")
async def export_job(job_id: str, format: str = "md", user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user)
        title = job.title or "novel"
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    chapters = []
    from pathlib import Path
    for idx in sorted(latest):
        r = latest[idx]
        try:
            body = Path(r.body_path).read_text(encoding="utf-8")
        except Exception:
            body = ""
        chapters.append((idx, r.title, body))
    try:
        content, filename, media_type = exporter.export_bytes(title, chapters, format)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # 中文文件名不能直接放 Content-Disposition（latin-1 编码失败）→ RFC5987
    from urllib.parse import quote
    ext = filename.rsplit(".", 1)[-1] if "." in filename else "txt"
    ascii_name = f"novel.{ext}"
    cd = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
    return Response(content=content, media_type=media_type, headers={"Content-Disposition": cd})


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job.status = "cancelled"
        await s.execute(delete(NovelQueueItem).where(
            NovelQueueItem.job_id == job_id, NovelQueueItem.status.in_(("queued", "running"))
        ))
        await s.commit()
    return {"status": "cancelled"}


@router.post("/jobs/{job_id}/pause")
async def pause_job(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job.status = "paused"
        await s.commit()
    return {"status": "paused"}


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: str, user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job.status = "running"
        await s.commit()
    return {"status": "running"}


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        await s.execute(delete(CreationJob).where(CreationJob.job_id == job_id))
        await s.execute(delete(NovelQueueItem).where(NovelQueueItem.job_id == job_id))
        await s.execute(delete(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id))
        await s.commit()
    try:
        import shutil
        from pathlib import Path
        shutil.rmtree(Path(settings.DATA_DIR) / "novel" / job_id, ignore_errors=True)
    except Exception:
        pass
    return {"deleted": True}


# --------------------------- P1：编辑 / 批量 / 统计 ---------------------------
class PatchBibleReq(BaseModel):
    data: dict


class PatchCharactersReq(BaseModel):
    characters: list


class PatchOutlineReq(BaseModel):
    chapters: list


class PatchChapterReq(BaseModel):
    content: str
    expected_version: Optional[int] = None


@router.post("/jobs/{job_id}/run-all")
async def run_all(job_id: str, user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
    await novel_queue.submit(job_id, "run_all")
    return {"queued": 1, "stage": "run_all"}


@router.patch("/jobs/{job_id}/bible")
async def patch_bible(job_id: str, req: PatchBibleReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
    payload = await orchestrator._get_payload(job_id)
    payload["bible"] = req.data
    await orchestrator._set_payload(job_id, payload)
    await orchestrator._persist_bible(job_id, req.data)
    return {"ok": True}


@router.patch("/jobs/{job_id}/characters")
async def patch_characters(job_id: str, req: PatchCharactersReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
    payload = await orchestrator._get_payload(job_id)
    payload["characters"] = req.characters
    await orchestrator._set_payload(job_id, payload)
    await orchestrator._persist_characters(job_id, req.characters)
    return {"ok": True}


@router.patch("/jobs/{job_id}/outline")
async def patch_outline(job_id: str, req: PatchOutlineReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
    payload = await orchestrator._get_payload(job_id)
    outline = payload.get("outline", {})
    outline["chapters"] = req.chapters
    payload["outline"] = outline
    await orchestrator._set_payload(job_id, payload)
    return {"ok": True}


@router.patch("/jobs/{job_id}/chapters/{chapter_idx}")
async def patch_chapter(job_id: str, chapter_idx: int, req: PatchChapterReq,
                        user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
        rows = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx)
            .order_by(NovelChapterDraft.version.desc())
        )).scalars().all()
    latest = rows[0] if rows else None
    if req.expected_version is not None and latest and int(req.expected_version) != int(latest.version):
        raise HTTPException(409, f"版本冲突：当前 v{latest.version}")
    new_version = (max([r.version for r in rows]) + 1) if rows else 1
    from pathlib import Path
    d = Path(settings.DATA_DIR) / "novel" / job_id / "chapters"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{int(chapter_idx):05d}_v{new_version}.txt"
    p.write_text(req.content, encoding="utf-8")
    from ..services.novel.qa import count_chinese_words
    factory = get_session_factory()
    async with factory() as s:
        s.add(NovelChapterDraft(
            job_id=job_id, chapter_idx=chapter_idx, version=new_version,
            title=(latest.title if latest else ""), body_path=str(p),
            word_count=count_chinese_words(req.content), status="draft",
            summary_json=(latest.summary_json if latest else None),
            qa_json=None, volume_idx=(latest.volume_idx if latest else 0),
        ))
        await s.commit()
    return {"ok": True, "version": new_version}


@router.get("/stats")
async def novel_stats(user: User = Depends(get_current_user)):
    from sqlalchemy import func
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(CreationJob).where(CreationJob.content_type == "novel")
        if not is_admin_user(user):
            stmt = stmt.where(CreationJob.owner_user_id == user.id)
        jobs = (await s.execute(stmt)).scalars().all()
        by_status = {}
        total_cost = 0.0
        for j in jobs:
            by_status[j.status] = by_status.get(j.status, 0) + 1
            total_cost += float(j.spent_cny or 0.0)
        return {"total": len(jobs), "by_status": by_status, "total_cost_cny": round(total_cost, 4)}

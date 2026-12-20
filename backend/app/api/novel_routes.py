"""AI 小说创作 REST 路由（浏览器侧，JWT 鉴权）。

前缀 /api/novel。所有写操作校验 CreationJob.owner_user_id。
包含：任务 CRUD、章节、分阶段/一键成书、导出(md/txt/epub/docx)、上架包、
HITL 编辑(乐观锁)、取消/暂停/恢复、删除清理、批量创建、统计、公开健康检查。
"""
from __future__ import annotations

import io
import json
import logging
import time
import uuid
import zipfile
from collections import defaultdict, deque
from datetime import datetime, UTC
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Body
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select, delete

from ..db.session import get_session_factory
from ..db.models import (
    CreationJob, NovelChapterDraft, NovelQueueItem, NovelOutline, NovelBible,
    NovelCharacter, NovelChapterSummary, NovelFactLedger, NovelQaReport,
    NovelGenerationTask, NovelLlmUsage, User,
)
from ..core.config import settings
from ..services.ownership import is_admin_user
from ..ai.factory import get_llm
from ..services.novel import orchestrator, exporter, prompts, schemas
from ..services.novel import names as novel_names
from ..services.novel import files as novel_files
from ..services import artifacts
from ..services.novel.audiobook_bridge import PlaceholderResidueError, to_audiobook
from ..services import novel_queue
from ..services.purge import purge_novel_job
from .routes import get_current_user

logger = logging.getLogger("novel.api")

router = APIRouter(prefix="/api/novel", tags=["novel"], dependencies=[Depends(get_current_user)])
public_router = APIRouter(prefix="/api/novel", tags=["novel-public"])


class CreateNovelReq(BaseModel):
    theme: str = Field(default="", max_length=4000)
    notes: str = Field(default="", max_length=2000)
    genre: str = Field(default="", max_length=64)
    subgenre: str = Field(default="", max_length=64)
    audience: str = Field(default="general", max_length=16)
    target_chapters: int = Field(default=10, ge=1)
    words_per_chapter: int = Field(default=2500, ge=300)
    mode: str = Field(default="collab", max_length=16)
    goal: str = Field(default="audiobook", max_length=16)
    title: str = Field(default="", max_length=200)
    budget_cny: float = Field(default=0.0, ge=0.0)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    auto_approve: bool = False


class StageReq(BaseModel):
    from_chapter: Optional[int] = None
    to_chapter: Optional[int] = None
    volume_idx: Optional[int] = None
    chapter_idx: Optional[int] = None


class PatchBibleReq(BaseModel):
    data: dict


class PatchCharactersReq(BaseModel):
    characters: list


class PatchOutlineReq(BaseModel):
    chapters: list


class PatchChapterReq(BaseModel):
    content: str = Field(max_length=200000)
    expected_version: Optional[int] = None


class BatchCreateReq(BaseModel):
    themes: list[str] = Field(min_length=1, max_length=50)
    genre: str = "玄幻"
    audience: str = "general"
    target_chapters: int = Field(default=10, ge=1)
    words_per_chapter: int = Field(default=2500, ge=300)
    budget_cny: float = 0.0


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---- 简单按用户限流（进程内，单进程部署足够）----
_hits: dict[str, deque] = defaultdict(deque)


def _rate_limit(key: str, limit: int, window: float) -> None:
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    q.append(now)


async def _job_stats(session, job_ids: list[str]) -> dict[str, dict]:
    """列表页统计：按每章最新版本汇总章节数与总字数。"""
    stats = {jid: {"chapter_count": 0, "total_words": 0, "final_count": 0} for jid in job_ids}
    if not job_ids:
        return stats
    rows = (await session.execute(
        select(NovelChapterDraft).where(NovelChapterDraft.job_id.in_(job_ids))
    )).scalars().all()
    latest: dict[tuple[str, int], NovelChapterDraft] = {}
    for r in rows:
        key = (r.job_id, r.chapter_idx)
        if key not in latest or r.version > latest[key].version:
            latest[key] = r
    for (jid, _idx), r in latest.items():
        stats[jid]["chapter_count"] += 1
        stats[jid]["total_words"] += int(r.word_count or 0)
        if r.status == "final":
            stats[jid]["final_count"] += 1
    return stats


def _job_public(job: CreationJob) -> dict:
    try:
        payload = json.loads(job.payload_json or "{}")
    except Exception:
        payload = {}
    try:
        progress = json.loads(job.progress_json or "{}")
    except Exception:
        progress = {}
    concept = payload.get("concept", {})
    params = payload.get("params", {}) or {}
    return {
        "job_id": job.job_id, "content_type": job.content_type, "title": job.title,
        "genre": params.get("genre") or concept.get("genre") or "",
        "subgenre": params.get("subgenre") or "",
        "stage": job.stage, "status": job.status, "project_id": job.project_id,
        "cost_cny": round(float(job.spent_cny or 0.0), 4),
        "budget_cny": float(job.budget_cny or 0.0),
        "has_concept": bool(payload.get("concept")),
        "has_bible": bool(payload.get("bible")),
        "has_characters": bool(payload.get("characters")),
        "has_outline": bool(payload.get("outline")),
        # W405 起名阶段：前端据此决定是否显示「起名」页签（旧任务无槽位 → False）
        "has_name_slots": bool(novel_names.job_slots(job)),
        "names_skipped": bool(getattr(job, "names_skipped", False)),
        "names_version": int(getattr(job, "names_version", 0) or 0),
        "target_chapters": int(payload.get("params", {}).get("target_chapters")
                               or concept.get("target_chapters") or 0),
        "chapter_count": 0, "total_words": 0, "final_count": 0,
        "running": False, "queued": 0,
        "progress": progress, "error": job.error,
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
    if owner == user.id:
        return job
    raise HTTPException(403, "无权访问该创作任务")


def _ensure_enabled() -> None:
    if not getattr(settings, "NOVEL_ENABLED", False):
        raise HTTPException(404, "AI 小说创作未启用（NOVEL_ENABLED=false）")


def _residue_error(residues: list[dict]) -> HTTPException:
    """W405 残留占位符闸门：409 + 可读原因 + 位置列表（不受 NAMING_ENABLED 影响）。"""
    return HTTPException(409, detail={
        "detail": novel_names.residue_message(residues),
        "code": "PLACEHOLDER_RESIDUE",
        "placeholders": residues[:20],
    })


def _create_job_row(session, user_id: int | None, req: CreateNovelReq, mode: str | None = None) -> CreationJob:
    # 抽到公共服务函数，供灵感一键创建复用（不跨路由 import 私有函数）
    from ..services.novel.create_job import create_job_row
    return create_job_row(
        session,
        user_id=user_id,
        theme=req.theme, notes=req.notes, genre=req.genre, subgenre=req.subgenre,
        audience=req.audience, target_chapters=int(req.target_chapters),
        words_per_chapter=int(req.words_per_chapter),
        mode=mode or req.mode, goal=req.goal, title=req.title,
        budget_cny=req.budget_cny, idempotency_key=req.idempotency_key,
        auto_approve=bool(req.auto_approve),
    )


@public_router.get("/health")
async def novel_health_public():
    return {"enabled": bool(getattr(settings, "NOVEL_ENABLED", False)), "status": "ok"}


@router.get("/limits")
async def novel_limits(user: User = Depends(get_current_user)):
    return {
        "max_chapters": int(getattr(settings, "NOVEL_MAX_CHAPTERS", 10000) or 10000),
        "max_words_per_chapter": int(getattr(settings, "NOVEL_MAX_WORDS_PER_CHAPTER", 100000) or 100000),
        "min_words_per_chapter": 300,
        "segment_words": int(getattr(settings, "NOVEL_CHAPTER_SEGMENT_WORDS", 3500) or 3500),
    }


class RecommendChaptersReq(BaseModel):
    theme: str = Field(default="", max_length=4000)
    suggestion: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    genre: str = Field(default="", max_length=64)
    subgenre: str = Field(default="", max_length=64)
    audience: str = Field(default="general", max_length=16)
    words_per_chapter: int = Field(default=2500, ge=300)


class OptimizeThemeReq(BaseModel):
    theme: str = Field(default="", max_length=4000)
    suggestion: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    genre: str = Field(default="", max_length=64)
    subgenre: str = Field(default="", max_length=64)
    audience: str = Field(default="general", max_length=16)
    words_per_chapter: int = Field(default=2500, ge=300)
    target_chapters: int = Field(default=20, ge=1)


@router.post("/optimize-theme")
async def optimize_theme(req: OptimizeThemeReq, user: User = Depends(get_current_user)):
    """AI 润色扩写主题：保留原意，补全主角/目标/冲突/世界/钩子，便于后续步骤。"""
    _ensure_enabled()
    _rate_limit(f"optimize:{user.id}", 20, 60)
    if not req.theme.strip():
        raise HTTPException(400, "请先输入主题内容，AI 需要基于你已输入的内容进行优化")
    prompt = prompts.render(
        "optimize_theme",
        theme=req.theme, suggestion=req.suggestion, notes=req.notes,
        genre=req.genre, subgenre=req.subgenre,
        audience=req.audience, words_per_chapter=req.words_per_chapter,
        target_chapters=req.target_chapters,
    )
    try:
        rec = await get_llm().chat_structured(
            prompt, schemas.ThemeOptimization,
            system_prompt="你是资深中文网文策划与编辑，擅长把想法扩写成可执行的故事设定",
            temperature=0.7, max_tokens=1600,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[novel] optimize theme failed: {type(e).__name__}: {e}")
        raise HTTPException(502, "AI 润色失败，请稍后再试") from e
    optimized = (rec.optimized_theme or "").strip()
    if not optimized:
        raise HTTPException(502, "AI 未返回有效内容，请重试")
    return {
        "optimized_theme": optimized,
        "one_line": rec.one_line,
        "key_elements": rec.key_elements,
        "reason": rec.reason,
    }


@router.post("/recommend-chapters")
async def recommend_chapters(req: RecommendChaptersReq, user: User = Depends(get_current_user)):
    """AI 推荐目标章数：基于主题/题材/受众/每章字数分析情节容量与题材惯例。"""
    _ensure_enabled()
    _rate_limit(f"recommend:{user.id}", 20, 60)
    if not req.theme.strip():
        raise HTTPException(400, "请先填写主题后再让 AI 推荐")
    prompt = prompts.render(
        "recommend_chapters",
        theme=req.theme, suggestion=req.suggestion, notes=req.notes,
        genre=req.genre, subgenre=req.subgenre,
        audience=req.audience, words_per_chapter=req.words_per_chapter,
    )
    try:
        rec = await get_llm().chat_structured(
            prompt, schemas.ChapterRecommendation,
            system_prompt="你是资深中文网文策划，擅长评估作品体量",
            temperature=0.5, max_tokens=900,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[novel] recommend chapters failed: {type(e).__name__}: {e}")
        raise HTTPException(502, "AI 推荐失败，请稍后再试") from e
    max_ch = int(getattr(settings, "NOVEL_MAX_CHAPTERS", 10000) or 10000)
    rec_ch = max(1, min(max_ch, int(rec.recommended_chapters or 20)))
    rmin = max(1, min(rec_ch, int(rec.range_min or rec_ch)))
    rmax = max(rec_ch, min(max_ch, int(rec.range_max or rec_ch)))
    if rmin > rmax:
        rmin, rmax = rmax, rmin
    return {
        "recommended_chapters": rec_ch,
        "range_min": rmin,
        "range_max": rmax,
        "reason": rec.reason,
        "structure": rec.structure,
        "estimated_total_words": rec_ch * int(req.words_per_chapter or 0),
        "words_per_chapter": int(req.words_per_chapter or 0),
    }


@router.post("/jobs")
async def create_job(req: CreateNovelReq, user: User = Depends(get_current_user)):
    _ensure_enabled()
    _rate_limit(f"create:{user.id}", 10, 60)
    _max_ch = int(getattr(settings, "NOVEL_MAX_CHAPTERS", 10000) or 10000)
    if req.target_chapters > _max_ch:
        raise HTTPException(400, f"目标章数需在 1–{_max_ch} 之间（可在系统设置中调整上限）")
    _max_w = int(getattr(settings, "NOVEL_MAX_WORDS_PER_CHAPTER", 100000) or 100000)
    if req.words_per_chapter > _max_w:
        raise HTTPException(400, f"每章字数需在 300–{_max_w} 之间（可在系统设置中调整上限）")
    factory = get_session_factory()
    async with factory() as s:
        if req.idempotency_key:
            existing = (await s.execute(
                select(CreationJob).where(CreationJob.idempotency_key == req.idempotency_key)
            )).scalar_one_or_none()
            if existing:
                if not is_admin_user(user) and existing.owner_user_id != user.id:
                    raise HTTPException(409, "幂等键已被占用")
                return _job_public(existing)
        job = _create_job_row(s, user.id, req)
        await s.commit()
        await s.refresh(job)
        pub = _job_public(job)
    if req.mode == "batch":
        await novel_queue.submit(job.job_id, "run_all")
    return pub


@router.post("/batch")
async def create_batch(req: BatchCreateReq, user: User = Depends(get_current_user)):
    _ensure_enabled()
    _rate_limit(f"batch:{user.id}", 3, 60)
    created = []
    factory = get_session_factory()
    async with factory() as s:
        for theme in req.themes:
            r = CreateNovelReq(theme=theme, genre=req.genre, audience=req.audience,
                               target_chapters=req.target_chapters,
                               words_per_chapter=req.words_per_chapter,
                               budget_cny=req.budget_cny, mode="batch", goal="audiobook")
            job = _create_job_row(s, user.id, r, mode="batch")
            s.add(job)
            created.append(job.job_id)
        await s.commit()
    for jid in created:
        await novel_queue.submit(jid, "run_all")
    return {"created": created, "count": len(created)}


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
        stats = await _job_stats(s, [j.job_id for j in rows])
        active_rows = (await s.execute(
            select(NovelQueueItem.job_id, NovelQueueItem.status).where(
                NovelQueueItem.job_id.in_([j.job_id for j in rows]),
                NovelQueueItem.status.in_(("queued", "running")),
            )
        )).all() if rows else []
        active = {}
        for jid, qstatus in active_rows:
            active.setdefault(jid, set()).add(qstatus)
        items = []
        for j in rows:
            item = _job_public(j)
            item.update(stats.get(j.job_id) or {})
            item["running"] = "running" in active.get(j.job_id, set())
            item["queued"] = sum(1 for x in active.get(j.job_id, set()) if x == "queued")
            items.append(item)
        return {"items": items, "limit": limit, "offset": offset}


@router.get("/stats")
async def novel_stats(user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(CreationJob).where(CreationJob.content_type == "novel")
        if not is_admin_user(user):
            stmt = stmt.where(CreationJob.owner_user_id == user.id)
        jobs = (await s.execute(stmt)).scalars().all()
        by_status: dict[str, int] = {}
        total_cost = 0.0
        for j in jobs:
            by_status[j.status] = by_status.get(j.status, 0) + 1
            total_cost += float(j.spent_cny or 0.0)
        return {"total": len(jobs), "by_status": by_status, "total_cost_cny": round(total_cost, 4)}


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
        {"chapter_idx": r.chapter_idx, "title": exporter.clean_title(r.title), "word_count": r.word_count,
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
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx,
            ).order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "章节不存在")
    await novel_files.ensure_chapter_files(job_id)
    from pathlib import Path
    try:
        body = Path(row.body_path).read_text(encoding="utf-8")
    except Exception:
        body = ""
    return {"chapter_idx": chapter_idx, "title": exporter.clean_title(row.title), "content": exporter.clean_body(body),
            "word_count": row.word_count, "status": row.status, "version": row.version,
            "qa": json.loads(row.qa_json) if row.qa_json else None}


class PatchChapterTitleReq(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    expected_version: Optional[int] = None


@router.post("/jobs/{job_id}/chapters/{chapter_idx}/auto-title")
async def auto_chapter_title(job_id: str, chapter_idx: int, user: User = Depends(get_current_user)):
    """AI 为指定章节起标题（基于正文内容）。"""
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx)
            .order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "章节不存在")
        body_path = row.body_path
        version = row.version
    await novel_files.ensure_chapter_files(job_id)
    from pathlib import Path as _Path
    try:
        prose = _Path(body_path).read_text(encoding="utf-8")
    except Exception:
        prose = ""
    # 同书已有标题（用于去重）
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    existing_titles = [exporter.clean_title(r.title) for i, r in latest.items()
                       if i != chapter_idx and exporter.clean_title(r.title)]
    title = ""
    try:
        for _attempt in range(3):
            rec = await get_llm().chat_structured(
                prompts.render("chapter_title", prose=prose[:3000],
                               existing_titles="、".join(existing_titles) or "（无）"),
                schemas.ChapterTitle,
                system_prompt="你是小说编辑，擅长起章节标题",
                temperature=0.3, max_tokens=200,
            )
            candidate = exporter.clean_title(rec.title or "")
            if candidate and candidate not in existing_titles:
                title = candidate
                break
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[novel] auto title failed ch={chapter_idx}: {e}")
        raise HTTPException(502, "AI 起标题失败，请稍后再试") from e
    if not title:
        raise HTTPException(502, "AI 未返回唯一有效标题，请重试")
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx,
                NovelChapterDraft.version == version)
        )).scalar_one_or_none()
        if row:
            row.title = title
            await s.commit()
    return {"ok": True, "title": title, "version": version}


@router.patch("/jobs/{job_id}/chapters/{chapter_idx}/title")
async def patch_chapter_title(job_id: str, chapter_idx: int, req: PatchChapterTitleReq,
                              user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx)
            .order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "章节不存在")
        if req.expected_version is not None and int(req.expected_version) != int(row.version):
            raise HTTPException(409, f"版本冲突：当前 v{row.version}")
        row.title = req.title.strip()
        await s.commit()
        return {"ok": True, "title": exporter.clean_title(row.title), "version": row.version}


@router.get("/jobs/{job_id}/chapters/{chapter_idx}/versions")
async def chapter_versions(job_id: str, chapter_idx: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user)
        rows = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx)
            .order_by(NovelChapterDraft.version.desc())
        )).scalars().all()
    return {"versions": [{"version": r.version, "status": r.status, "word_count": r.word_count,
                          "updated_at": r.updated_at.isoformat(sep=" ", timespec="seconds") if r.updated_at else None}
                         for r in rows]}


@router.post("/jobs/{job_id}/stage/{stage}")
async def run_stage(job_id: str, stage: str, req: StageReq = Body(default=StageReq()),
                    user: User = Depends(get_current_user)):
    _ensure_enabled()
    _rate_limit(f"stage:{user.id}", 60, 60)
    if stage not in orchestrator.STAGE_HANDLERS:
        raise HTTPException(400, f"未知阶段: {stage}")
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job_status = job.status
        target = int((json.loads(job.payload_json or "{}").get("params", {}) or {}).get("target_chapters") or 10)
    payload = await orchestrator._get_payload(job_id)
    _block = orchestrator.stage_precondition(job_status, payload, stage)
    if _block:
        raise HTTPException(409, _block)
    queued = 0
    if stage == "write":
        if req.from_chapter or req.to_chapter or req.chapter_idx:
            _hi = min(int(req.to_chapter or req.chapter_idx or target), target,
                      int(getattr(settings, "NOVEL_MAX_CHAPTERS", 10000) or 10000))
            _lo = max(1, int(req.from_chapter or req.chapter_idx or 1))
            for idx in range(_lo, _hi + 1):
                await novel_queue.submit(job_id, "write", chapter_idx=idx)
                queued += 1
        else:
            # 生成全部章节：单任务内补齐未完成章节（已 final 跳过）
            await novel_queue.submit(job_id, "write", chapter_idx=0)
            queued = 1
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


@router.post("/jobs/{job_id}/run-all")
async def run_all(job_id: str, user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job_status = job.status
    payload = await orchestrator._get_payload(job_id)
    _block = orchestrator.stage_precondition(job_status, payload, "run_all")
    if _block:
        raise HTTPException(409, _block)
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
            title=((latest.title if latest else "") or f"章节{chapter_idx}"), body_path=str(p),
            word_count=count_chinese_words(req.content), status="draft",
            summary_json=(latest.summary_json if latest else None), qa_json=None,
            volume_idx=(latest.volume_idx if latest else 0),
        ))
        try:
            await s.commit()
        except Exception:
            await s.rollback()
            raise HTTPException(409, "保存冲突，请刷新后重试")
    artifacts.archive_in_background(
        novel_files.chapter_key(job_id, p.name), p,
        on_key=lambda k, _i=chapter_idx, _v=new_version: novel_files.set_draft_body_key(
            job_id, _i, _v, k),
    )
    return {"ok": True, "version": new_version}


@router.post("/jobs/{job_id}/to-audiobook")
async def to_audiobook_ep(job_id: str, trigger_build: bool = False,
                          user: User = Depends(get_current_user)):
    _ensure_enabled()
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        if job.status != "ready":
            raise HTTPException(409, "请先定稿（status=ready）再转有声书")
    try:
        return await to_audiobook(job_id, trigger_build=trigger_build)
    except PlaceholderResidueError as e:
        raise _residue_error(e.residues)


@router.get("/jobs/{job_id}/export")
async def export_job(job_id: str, format: str = "md", user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user)
        title = job.title or "novel"
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    await novel_files.ensure_chapter_files(job_id)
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
    # W405 残留占位符闸门：导出前扫描最终文本，`{{...}}` 一律阻断（NAMING_ENABLED=false 也拦）
    residues = novel_names.chapter_text_residues(chapters, title=title)
    if residues:
        raise _residue_error(residues)
    try:
        content, filename, media_type = exporter.export_bytes(title, chapters, format)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ext = filename.rsplit(".", 1)[-1] if "." in filename else "txt"
    cd = f"attachment; filename=\"novel.{ext}\"; filename*=UTF-8''{quote(filename)}"
    return Response(content=content, media_type=media_type,
                    headers={"Content-Disposition": cd})


@router.get("/jobs/{job_id}/publish-package")
async def publish_package(job_id: str, user: User = Depends(get_current_user)):
    """生成半自动上架包（zip：书籍信息 + md/txt + 分章 + AI 标识说明）。"""
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user)
        payload = json.loads(job.payload_json or "{}")
        title = job.title or "未命名"
        concept = payload.get("concept", {})
        # 上架包覆盖 metadata/说明/分章全文 → 用任务级残留扫描（含已生成章节正文）
        residues = await novel_names.job_placeholder_residue(s, job)
        if residues:
            raise _residue_error(residues)
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    await novel_files.ensure_chapter_files(job_id)
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    from pathlib import Path
    chapters = []
    for idx in sorted(latest):
        r = latest[idx]
        try:
            body = Path(r.body_path).read_text(encoding="utf-8")
        except Exception:
            body = ""
        chapters.append((idx, r.title, body))
    md = exporter.assemble_markdown(title, chapters, {"description": concept.get("premise", "")})
    meta = {
        "title": title, "genre": concept.get("genre", ""), "audience": concept.get("audience", ""),
        "description": concept.get("premise", ""), "selling_points": concept.get("selling_points", []),
        "tags": [], "ai_label": exporter.AI_LABEL, "chapter_count": len(chapters),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("metadata.json", json.dumps(meta, ensure_ascii=False, indent=2))
        z.writestr("book.md", md)
        z.writestr("说明.txt", exporter.AI_LABEL + "\n本包为半自动上架素材，请人工核对后按平台规则发布并声明 AI 参与。")
        for idx, ctitle, body in chapters:
            z.writestr(f"chapters/{int(idx):04d}_{exporter.chapter_heading(idx, ctitle)}.txt", body)
    safe = quote(f"{title}_上架包.zip")
    cd = f"attachment; filename=\"publish_package.zip\"; filename*=UTF-8''{safe}"
    return Response(content=buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": cd})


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
    need_resume = False
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user, writable=True)
        job.status = "running"
        need_resume = job.stage not in ("finalize",)
        await s.commit()
    if need_resume:
        await novel_queue.submit(job_id, "run_all")
    return {"status": "running"}


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user, writable=True)
        for model in (CreationJob, NovelQueueItem, NovelChapterDraft, NovelOutline, NovelBible,
                      NovelCharacter, NovelChapterSummary, NovelFactLedger, NovelQaReport,
                      NovelGenerationTask, NovelLlmUsage):
            await s.execute(delete(model).where(model.job_id == job_id))
        await s.commit()
    try:
        import shutil
        from pathlib import Path
        shutil.rmtree(Path(settings.DATA_DIR) / "novel" / job_id, ignore_errors=True)
    except Exception:
        pass
    # 云端孤儿清理：DB 删除已提交；对象存储失败只记 warning，不回滚（可手动重试）。
    failed = 0
    try:
        purge_res = await purge_novel_job(job_id)
        failed = int(purge_res.get("failed") or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("[novel] 清理对象存储失败 job=%s: %s: %s（DB 已删除）",
                       job_id[:8], type(e).__name__, e)
        failed = 1
    logger.info("[novel] 已删除任务 job=%s 云端清理失败前缀=%d", job_id[:8], failed)
    return {"deleted": True, "remote_failed": failed}


@router.get("/jobs/{job_id}/payload")
async def get_payload(job_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user)
    return await orchestrator._get_payload(job_id)


@router.get("/jobs/{job_id}/status")
async def job_status_detail(job_id: str, user: User = Depends(get_current_user)):
    """供工作台实时进度：当前在跑/排队的阶段、章节进度、各步骤完成度、质检与成本。"""
    factory = get_session_factory()
    async with factory() as s:
        job = await _get_job_checked(s, job_id, user)
        qrows = (await s.execute(
            select(NovelQueueItem).where(
                NovelQueueItem.job_id == job_id,
                NovelQueueItem.status.in_(("queued", "running")),
            )
        )).scalars().all()
        drafts = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
        latest: dict[int, NovelChapterDraft] = {}
        for d in drafts:
            if d.chapter_idx not in latest or d.version > latest[d.chapter_idx].version:
                latest[d.chapter_idx] = d
        chapters = []
        for idx in sorted(latest):
            d = latest[idx]
            qa_obj = None
            if d.qa_json:
                try:
                    qa_obj = json.loads(d.qa_json) or {}
                except Exception:
                    qa_obj = None
            verdict = (qa_obj or {}).get("verdict")
            overall = ((qa_obj or {}).get("scores") or {}).get("overall")
            issue_count = len((qa_obj or {}).get("issues") or [])
            chapters.append({"chapter_idx": idx, "title": exporter.clean_title(d.title), "status": d.status,
                             "word_count": d.word_count, "version": d.version, "verdict": verdict,
                             "overall": overall, "issue_count": issue_count, "qa": qa_obj})
        try:
            payload = json.loads(job.payload_json or "{}")
        except Exception:
            payload = {}
        concept = payload.get("concept")
        outline = payload.get("outline") or {}
        target = int((payload.get("params", {}) or {}).get("target_chapters")
                     or (concept or {}).get("target_chapters") or 0)
        final_n = sum(1 for d in latest.values() if d.status == "final")
        pass_n = sum(1 for c in chapters if c.get("verdict") == "pass")
        running = next((q for q in qrows if q.status == "running"), None)
        queued = sum(1 for q in qrows if q.status == "queued")
        elapsed = None
        if job.created_at:
            elapsed = int((_utcnow() - job.created_at).total_seconds())
        avg_score = None
        scores = []
        for d in latest.values():
            if d.qa_json:
                try:
                    sc = (json.loads(d.qa_json) or {}).get("scores", {}).get("overall")
                    if isinstance(sc, (int, float)):
                        scores.append(float(sc))
                except Exception:
                    pass
        if scores:
            avg_score = round(sum(scores) / len(scores), 1)
        return {
            "job": _job_public(job),
            "running": bool(running),
            "queued": queued,
            "current_stage": running.stage if running else job.stage,
            "current_chapter": running.chapter_idx if running else None,
            "steps": {
                "concept": bool(concept),
                "bible": bool(payload.get("bible")),
                "characters": bool(payload.get("characters")),
                "outline": bool(outline.get("chapters")),
                "freeze": bool(outline.get("frozen")),
                "writing": {"done": len(latest), "total": target},
                "qa": {"done": final_n, "total": target},
            },
            "chapters": chapters,
            "target_chapters": target,
            "final_count": final_n,
            "pass_count": pass_n,
            "avg_score": avg_score,
            "cost_cny": round(float(job.spent_cny or 0.0), 4),
            "budget_cny": float(job.budget_cny or 0.0),
            "elapsed_seconds": elapsed,
            "error": job.error,
        }


@router.get("/jobs/{job_id}/chapters/{chapter_idx}/versions/{version}")
async def get_chapter_version(job_id: str, chapter_idx: int, version: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        await _get_job_checked(s, job_id, user)
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx,
                NovelChapterDraft.version == version)
        )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "版本不存在")
    await novel_files.ensure_chapter_files(job_id)
    from pathlib import Path
    try:
        body = Path(row.body_path).read_text(encoding="utf-8")
    except Exception:
        body = ""
    return {"chapter_idx": chapter_idx, "version": version, "title": exporter.clean_title(row.title),
            "content": exporter.clean_body(body), "word_count": row.word_count, "status": row.status}

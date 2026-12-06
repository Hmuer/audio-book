"""漫剧草稿项目的公共服务（供灵感一键创建 + /api/drama/projects 复用）。"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import DramaProject


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def find_by_source_inspiration(
    session: AsyncSession, source_inspiration_id: int | None,
) -> DramaProject | None:
    """按来源灵感 id 查已存在的漫剧草稿（幂等）。"""
    if source_inspiration_id is None:
        return None
    return (
        await session.execute(
            select(DramaProject).where(
                DramaProject.source_inspiration_id == source_inspiration_id
            )
        )
    ).scalar_one_or_none()


async def create_drama_project(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    title: str,
    logline: str = "",
    audience: str | None = None,
    genre_major: str | None = None,
    genre_minor: str | None = None,
    theme: str | None = None,
    hook: str | None = None,
    protagonist_json: dict | str | None = None,
    style: str = "2D国漫厚涂",
    episodes_target: int = 10,
    duration_target_sec: int = 90,
    aspect_ratio: str = "9:16",
    source_inspiration_id: int | None = None,
    source_type: str = "manual",
    script_source_text: str | None = None,
    narrator_voice_id: str | None = None,
    budget_cny: float | None = None,
    prompt_version: str | None = None,
) -> tuple[DramaProject, bool]:
    """创建漫剧项目（草稿/手动/粘贴原著）。返回 (project, 是否幂等命中已存在)。

    幂等：source_inspiration_id 非空时，重复创建返回已存在的草稿。
    （数据库部分唯一索引 ux_drama_projects_source_insp 兜底并发。）
    """
    existing = await find_by_source_inspiration(session, source_inspiration_id)
    if existing is not None:
        return existing, True

    if isinstance(protagonist_json, dict):
        protagonist_json = json.dumps(protagonist_json, ensure_ascii=False)
    elif not protagonist_json:
        protagonist_json = "{}"

    from ...core.config import settings as _settings

    now = _utcnow()
    project = DramaProject(
        id=uuid.uuid4().hex,
        owner_user_id=owner_user_id,
        title=(title or "")[:256],
        logline=(logline or "")[:512] or None,
        audience=(audience or "")[:32] or None,
        genre_major=(genre_major or "")[:64] or None,
        genre_minor=(genre_minor or "")[:64] or None,
        theme=theme,
        hook=(hook or "")[:1024] or None,
        protagonist_json=protagonist_json,
        style=(style or "2D国漫厚涂")[:128],
        episodes_target=int(episodes_target or 10),
        duration_target_sec=int(duration_target_sec or 90),
        aspect_ratio=(aspect_ratio or "9:16")[:16],
        status="draft",
        source_inspiration_id=source_inspiration_id,
        source_type=(source_type or "manual")[:16],
        script_source_text=(script_source_text or None),
        narrator_voice_id=(narrator_voice_id or None),
        budget_cny=float(budget_cny if budget_cny is not None else _settings.DRAMA_BUDGET_CNY_PER_PROJECT),
        prompt_version=(prompt_version or _settings.DRAMA_PROMPT_VERSION),
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    return project, False


def drama_public(p: DramaProject) -> dict:
    """漫剧项目公开视图（供 API 返回）。"""
    return {
        "id": p.id,
        "title": p.title,
        "logline": p.logline,
        "audience": p.audience,
        "genre_major": p.genre_major,
        "genre_minor": p.genre_minor,
        "theme": p.theme,
        "hook": p.hook,
        "protagonist_json": p.protagonist_json,
        "style": p.style,
        "episodes_target": p.episodes_target,
        "duration_target_sec": p.duration_target_sec,
        "aspect_ratio": p.aspect_ratio,
        "status": p.status,
        "source_inspiration_id": p.source_inspiration_id,
        "source_type": p.source_type,
        "narrator_voice_id": p.narrator_voice_id,
        "budget_cny": p.budget_cny,
        "spent_cny": p.spent_cny,
        "prompt_version": p.prompt_version,
        "created_at": p.created_at.isoformat(sep=" ", timespec="seconds") if p.created_at else None,
        "updated_at": p.updated_at.isoformat(sep=" ", timespec="seconds") if p.updated_at else None,
    }

"""AI 漫剧服务包（§8）：prompts → script → assets → shots → tts → video → compose → pipeline → queue。"""

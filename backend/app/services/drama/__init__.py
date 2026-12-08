"""漫剧草稿项目的公共服务（供灵感一键创建 + /api/drama/projects 复用）。"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import DramaEpisode, DramaProject, DramaVolume

logger = logging.getLogger(__name__)

# 千集结构（W66 阶段 1）
TEXT_STATUSES = ("draft", "queued", "outline_ready", "scripted", "confirmed", "degraded")
VOLUME_STATUSES = ("draft", "generating", "ready", "failed")
# 「文本已就绪」用于卷完成率/滚动触发（集纲就绪不算文本完成）
TEXT_READY = frozenset({"scripted", "confirmed"})
# 「媒体已推进」用于卷媒体进度（assets_ready 及以后）
MEDIA_READY = frozenset({"assets_ready", "shots_ready", "voiced", "video_ready", "composed", "exported"})


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def volume_seq_for(idx: int, size: int | None = None) -> int:
    """集号 → 卷号（从 1 开始，按 DRAMA_VOLUME_SIZE 分卷）。"""
    from ...core.config import settings as _settings
    n = max(1, int(size if size is not None else (_settings.DRAMA_VOLUME_SIZE or 20)))
    return (max(1, int(idx)) - 1) // n + 1


def episode_media_status(ep) -> str:
    """集媒体阶段的外部语义（draft 之前的文本阶段统一记为 draft）。"""
    st = str(getattr(ep, "status", "") or "draft")
    if st in TEXT_READY or st in ("draft", ""):
        return "draft"
    if st in MEDIA_READY:
        return st
    return "draft"


def episode_brief(ep) -> dict:
    """项目详情/分页列表用的瘦身集视图（不含 script_json/scenes_json/prev_summary）。"""
    return {
        "id": ep.id, "idx": ep.idx, "title": ep.title,
        "status": ep.status,
        "text_status": getattr(ep, "text_status", "draft") or "draft",
        "media_status": episode_media_status(ep),
    }


def episode_text_ready(ep) -> bool:
    return (getattr(ep, "text_status", "draft") or "draft") in TEXT_READY


async def ensure_volumes(session: AsyncSession, drama_id: str, max_seq: int) -> list[DramaVolume]:
    """确保第 1..max_seq 卷记录存在（只补缺失，不改已有卷纲）。"""
    if max_seq <= 0:
        return []
    rows = (await session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == drama_id)
    )).scalars().all()
    by_seq = {int(v.seq): v for v in rows}
    out = list(rows)
    for seq in range(1, max_seq + 1):
        if seq in by_seq:
            continue
        vol = DramaVolume(
            id=uuid.uuid4().hex, drama_id=drama_id, seq=seq,
            title=f"第 {seq} 卷", summary=None, status="draft",
            created_at=_utcnow(), updated_at=_utcnow(),
        )
        session.add(vol)
        by_seq[seq] = vol
        out.append(vol)
    if any(seq not in {int(v.seq) for v in rows} for seq in range(1, max_seq + 1)):
        await session.flush()
    return sorted(out, key=lambda v: int(v.seq))


async def ensure_episode_shells(
    session: AsyncSession, project: DramaProject, *,
    owner_user_id: int | None = None, target: int | None = None,
) -> dict:
    """一次性建满集壳：idx 1..target（受 DRAMA_MAX_EPISODES 保护），并分配卷。

    幂等：只补缺失的集号；已有集若缺 volume_id 一并回填。返回新建的集 id 列表。
    """
    from ...core.config import settings as _settings

    cap = max(1, int(_settings.DRAMA_MAX_EPISODES or 1000))
    want = max(1, int(target if target is not None else (project.episodes_target or 1)))
    target = min(want, cap)
    size = max(1, int(_settings.DRAMA_VOLUME_SIZE or 20))

    rows = (await session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
    )).scalars().all()
    by_idx = {int(e.idx): e for e in rows}
    max_idx = max(by_idx) if by_idx else 0
    max_seq = volume_seq_for(max(target, max_idx), size)
    volumes = await ensure_volumes(session, project.id, max_seq)
    vol_by_seq = {int(v.seq): v for v in volumes}

    created: list[str] = []
    for idx in range(1, target + 1):
        ep = by_idx.get(idx)
        seq = volume_seq_for(idx, size)
        vid = vol_by_seq[seq].id
        if ep is not None:
            if not ep.volume_id:
                ep.volume_id = vid
            continue
        ep = DramaEpisode(
            id=f"ep_{uuid.uuid4().hex[:16]}",
            owner_user_id=owner_user_id if owner_user_id is not None else project.owner_user_id,
            drama_id=project.id, idx=idx, title=f"第 {idx} 集",
            status="draft", text_status="draft", video_status="pending_model",
            volume_id=vid,
            created_at=_utcnow(), updated_at=_utcnow(),
        )
        session.add(ep)
        by_idx[idx] = ep
        created.append(ep.id)
    if created or any(not e.volume_id for e in rows):
        await session.flush()
    total = max(max_idx, target)
    return {"created": len(created), "total": total, "episode_ids": created}


async def append_episode(
    session: AsyncSession, project: DramaProject, *, owner_user_id: int | None = None,
) -> DramaEpisode | None:
    """追加一集（超过 target 时用）；受 DRAMA_MAX_EPISODES 上限保护。"""
    from ...core.config import settings as _settings

    cap = max(1, int(_settings.DRAMA_MAX_EPISODES or 1000))
    size = max(1, int(_settings.DRAMA_VOLUME_SIZE or 20))
    max_idx = (await session.execute(
        select(DramaEpisode.idx).where(DramaEpisode.drama_id == project.id)
    )).scalars().all()
    nxt = (max(max_idx) if max_idx else 0) + 1
    if nxt > cap:
        return None
    volumes = await ensure_volumes(session, project.id, volume_seq_for(nxt, size))
    vol_by_seq = {int(v.seq): v for v in volumes}
    ep = DramaEpisode(
        id=f"ep_{uuid.uuid4().hex[:16]}",
        owner_user_id=owner_user_id if owner_user_id is not None else project.owner_user_id,
        drama_id=project.id, idx=nxt, title=f"第 {nxt} 集",
        status="draft", text_status="draft", video_status="pending_model",
        volume_id=vol_by_seq[volume_seq_for(nxt, size)].id,
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    session.add(ep)
    await session.flush()
    return ep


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
    # 千集结构：创建项目即一次性建满集壳（受 DRAMA_MAX_EPISODES / DRAMA_VOLUME_SIZE 约束）
    await ensure_episode_shells(
        session, project, owner_user_id=owner_user_id, target=int(project.episodes_target or 1),
    )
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

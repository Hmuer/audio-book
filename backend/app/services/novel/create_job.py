"""小说创作任务创建的公共服务函数（供灵感一键创建复用）。

从 novel_routes 的 `_create_job_row` 抽出，避免跨路由 import 私有函数，
也避免灵感层 HTTP 内调自己。novel_routes 与灵感层共用同一实现。
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import CreationJob


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def create_job_row(
    session: AsyncSession,
    *,
    user_id: int | None,
    theme: str = "",
    notes: str = "",
    genre: str = "",
    subgenre: str = "",
    audience: str = "general",
    target_chapters: int = 10,
    words_per_chapter: int = 2500,
    mode: str = "collab",
    goal: str = "audiobook",
    title: str = "",
    budget_cny: float | None = None,
    idempotency_key: str | None = None,
    auto_approve: bool = False,
    workflow_version: str = "novel-v1",
    name_slots_json: str | None = None,
) -> CreationJob:
    """创建一条 content_type=novel 的 CreationJob（不 commit，由调用方控制事务）。"""
    job_id = uuid.uuid4().hex
    params = {
        "theme": theme, "notes": notes, "genre": genre, "subgenre": subgenre,
        "audience": audience, "target_chapters": int(target_chapters),
        "words_per_chapter": int(words_per_chapter),
        "mode": mode, "goal": goal, "auto_approve": bool(auto_approve),
    }
    budget = (
        float(budget_cny)
        if budget_cny is not None and budget_cny > 0
        else float(settings.NOVEL_BUDGET_CNY_PER_BOOK or 0.0)
    )
    # W405：灵感侧 name_slots_json 原样复制到小说项目（只存规格；None/空 = 无槽位走旧行为）
    slots = str(name_slots_json).strip() if name_slots_json else ""
    job = CreationJob(
        job_id=job_id, content_type="novel", workflow_version=workflow_version,
        stage="concept", status="draft", title=title or "",
        owner_user_id=user_id, idempotency_key=idempotency_key,
        payload_json=json.dumps({"params": params}, ensure_ascii=False),
        name_slots_json=slots or None,
        budget_cny=budget,
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    session.add(job)
    return job


async def find_by_idempotency_key(
    session: AsyncSession, key: str,
) -> CreationJob | None:
    """按幂等键查已存在的创作任务。"""
    if not key:
        return None
    return (
        await session.execute(
            select(CreationJob).where(CreationJob.idempotency_key == key)
        )
    ).scalar_one_or_none()

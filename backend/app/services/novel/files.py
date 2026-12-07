"""小说正文 / 成稿的本地文件 ↔ 对象存储归档与回源。

key 规范：
- 章节正文：`novel/{job_id}/chapters/{filename}`
- 成稿：`novel/{job_id}/final.md`

本地 `body_path` / `result_json.final_md` 语义不变；读取前用
`ensure_chapter_files` / `ensure_final_md` 把缺失文件从 COS 回源到原路径。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import CreationJob, NovelChapterDraft
from ...db.session import get_session_factory
from .. import artifacts

logger = logging.getLogger(__name__)


def chapter_key(job_id: str, filename: str) -> str:
    return f"novel/{job_id}/chapters/{filename}"


def final_key(job_id: str) -> str:
    return f"novel/{job_id}/final.md"


def final_md_path(job_id: str) -> Path:
    return Path(settings.DATA_DIR) / "novel" / job_id / "final.md"


async def ensure_chapter_files(job_id: str) -> int:
    """把本 job 所有「DB 有 body_key 但本地缺失」的章节文件回源；返回恢复数量。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.body_key.is_not(None),
            )
        )).scalars().all()
    restored = 0
    for row in rows:
        path = Path(row.body_path or "")
        if not row.body_key or not str(path):
            continue
        if path.is_file():
            continue
        if await artifacts.fetch_to(row.body_key, path):
            restored += 1
    if restored:
        logger.info("[novel] 从对象存储回源章节文件 job=%s files=%d", job_id[:8], restored)
    return restored


async def ensure_final_md(job_id: str) -> Path | None:
    """成稿本地缺失时回源；返回可读路径或 None。"""
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job is None:
            return None
        key = job.final_md_key
        path: Path | None = None
        try:
            raw = json.loads(job.result_json or "{}").get("final_md")
            if raw:
                path = Path(raw)
        except (TypeError, ValueError):
            path = None
    path = path or final_md_path(job_id)
    if path.is_file():
        return path
    if key and await artifacts.fetch_to(key, path):
        return path
    return None


async def set_draft_body_key(job_id: str, chapter_idx: int, version: int, key: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.chapter_idx == chapter_idx,
                NovelChapterDraft.version == version,
            )
        )).scalar_one_or_none()
        if row is not None:
            row.body_key = key
            await s.commit()


async def set_final_md_key(job_id: str, key: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job is not None:
            job.final_md_key = key
            await s.commit()

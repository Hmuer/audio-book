"""定稿 → 有声书桥接：create_project → import_text → trigger_prepare。

见 docs/ai-novel-creation/03 §4。幂等：同一 job 已关联 Project 则直接复用，
避免重复 import 触发 _store_imported_source 删除已有识别结果。
"""
from __future__ import annotations

import json
import logging

from sqlalchemy import select

from ...db.session import get_session_factory
from ...db.models import CreationJob, NovelChapterDraft, Project
from ...services.project import create_project, import_text, trigger_prepare_project
from . import exporter
from . import files as novel_files
from . import names as novel_names
from .orchestrator import _get_payload, _read_body

logger = logging.getLogger("novel.bridge")


class PlaceholderResidueError(ValueError):
    """最终文本仍有未渲染的 `{{...}}` 占位符：阻断有声书合成（附位置与可读原因）。"""

    def __init__(self, residues: list[dict]) -> None:
        self.residues = list(residues or [])
        self.message = novel_names.residue_message(self.residues)
        super().__init__(self.message)


async def build_full_text(job_id: str) -> tuple[str, str]:
    await novel_files.ensure_chapter_files(job_id)
    payload = await _get_payload(job_id)
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        title = (job.title if job else "") or payload.get("concept", {}).get("title", "") or "未命名"
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    chapters = [(idx, latest[idx].title, _read_body(latest[idx].body_path)) for idx in sorted(latest)]
    # 残留占位符闸门：`{{...}}` 落进合成长文本会直接污染配音稿，必须在合成前阻断
    residues = novel_names.chapter_text_residues(chapters, title=title)
    if residues:
        logger.warning("[novel] audiobook blocked by placeholder residue job=%s count=%s first=%s",
                       job_id[:8], len(residues), residues[:1])
        raise PlaceholderResidueError(residues)
    text = exporter.assemble_txt(title, chapters, {"description": payload.get("concept", {}).get("premise", "")})
    return title, text


async def to_audiobook(job_id: str, trigger_build: bool = False) -> dict:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job is None:
            raise ValueError("job 不存在")
        # 幂等：已关联且 Project 存在 → 直接复用
        if job.project_id:
            proj = await s.get(Project, job.project_id)
            if proj is not None:
                return {"project_id": proj.project_id, "status": proj.status, "reused": True}
    title, text = await build_full_text(job_id)
    if not text.strip():
        raise ValueError("没有可交付的章节内容，无法转有声书")
    proj = await create_project(name=title, owner_user_id=job.owner_user_id)
    project_id = getattr(proj, "project_id", None) or getattr(proj, "id", None)
    await import_text(project_id, text, filename_hint=f"{title}.txt")
    await trigger_prepare_project(project_id, enqueue_only=True)
    # 元信息 + 封面（best-effort，失败不阻断）
    payload = await _get_payload(job_id)
    concept = payload.get("concept", {})
    factory = get_session_factory()
    async with factory() as s:
        proj2 = await s.get(Project, project_id)
        if proj2 is not None:
            if concept.get("premise"):
                proj2.description = concept["premise"]
            sp = "、".join(concept.get("selling_points") or [])
            if sp:
                proj2.selling_points = sp
            if concept.get("genre"):
                proj2.book_category = concept["genre"]
            await s.commit()
    try:
        from ...services.cover import start_cover_generation
        await start_cover_generation(project_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[novel] cover skip job={job_id[:8]}: {type(e).__name__}: {e}")
    async with factory() as s:
        job2 = await s.get(CreationJob, job_id)
        if job2:
            # 小说本身已完成；有声书构建是独立项目，不回写小说状态，也不在小说列表显示
            job2.project_id = project_id
            await s.commit()
    logger.info(f"[novel] to_audiobook job={job_id[:8]} project={str(project_id)[:8]} status=preparing")
    return {"project_id": project_id, "status": "preparing", "trigger_build": bool(trigger_build)}

"""存量产物回填对象存储（一次性、幂等、可中断续跑）。

背景：W49/W51 的归档只覆盖「新写入」。上线前已存在的章节正文、成稿、项目源文件
仍只有本地副本、DB 里没有 key。本模块把它们补传到对象存储并回写 key。

规则：

- **幂等**：已有 key 且远端对象存在 → 跳过；上传成功才写 key；本地文件一律保留。
- **可中断**：每条记录上传成功后立即提交 key，中断后重跑会跳过已完成的部分。
- **限流**：``limit`` 限制本次「实际上传/失败」的条数（不是扫描条数），
  因此 `--limit 200` 反复执行能持续推进，不会被已归档的记录卡住。
- **不阻塞**：单文件失败只记日志继续，最后汇总。
- local 后端（未启用对象存储）直接返回 ``skipped_all``，不报错。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select

from ..core.config import settings
from ..db.models import CreationJob, NovelChapterDraft, Project
from ..db.session import get_session_factory
from . import artifacts
from .novel import files as novel_files
from .project import source_file_key, set_source_file_key
from .storage import StorageBackend, get_storage

logger = logging.getLogger(__name__)

KINDS = ("chapters", "final", "sources")


@dataclass
class BackfillStats:
    kind: str
    scanned: int = 0
    skipped: int = 0       # 已有 key 且远端对象存在
    archived: int = 0      # 本次上传成功（dry-run 时表示「待上传」）
    failed: int = 0        # 上传失败
    missing: int = 0       # 本地文件不存在，无法回填
    bytes: int = 0         # 实际上传字节（dry-run 时为待上传字节）
    started: float = field(default_factory=time.monotonic)

    @property
    def elapsed(self) -> float:
        return round(time.monotonic() - self.started, 1)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("started", None)
        d["elapsed"] = self.elapsed
        return d


async def _remote_exists(storage: StorageBackend, key: str) -> bool:
    """对象是否存在；查询失败按「不存在」处理（重传同内容无副作用）。"""
    try:
        return bool(await storage.exists(key))
    except Exception as e:  # noqa: BLE001
        logger.info("[backfill] 查询对象存在性失败 key=%s: %s: %s", key, type(e).__name__, e)
        return False


async def _archive_one(storage: StorageBackend, stats: BackfillStats, *,
                       key: str, path: Path, dry_run: bool) -> bool:
    """上传一个文件；返回是否成功（dry-run 恒为 True，只统计不上传）。"""
    try:
        size = path.stat().st_size
    except OSError as e:
        stats.failed += 1
        logger.warning("[backfill] 读取文件失败 path=%s: %s", path, e)
        return False
    if dry_run:
        stats.archived += 1
        stats.bytes += size
        return True
    try:
        ok = await storage.archive(
            key=key, local_path=path, content_type=artifacts.content_type_for(path),
        )
    except Exception as e:  # noqa: BLE001  单文件失败只记日志
        stats.failed += 1
        logger.warning("[backfill] 上传失败 key=%s path=%s: %s: %s",
                       key, path, type(e).__name__, e)
        return False
    if not ok:
        stats.failed += 1
        logger.warning("[backfill] 上传未成功 key=%s path=%s", key, path)
        return False
    stats.archived += 1
    stats.bytes += size
    return True


def _should_stop(stats: BackfillStats, limit: int | None) -> bool:
    """limit 按「实际上传/失败」计数，保证反复执行能持续推进。"""
    if limit is None:
        return False
    return (stats.archived + stats.failed) >= limit


async def backfill_chapters(*, storage: StorageBackend | None = None,
                            dry_run: bool = False, limit: int | None = None,
                            data_dir: Path | None = None) -> BackfillStats:
    """小说章节正文：``novel/{job}/chapters/*.txt`` → ``novel_chapter_draft.body_key``。"""
    storage = storage or get_storage()
    stats = BackfillStats("chapters")
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).order_by(
                NovelChapterDraft.job_id, NovelChapterDraft.chapter_idx, NovelChapterDraft.version,
            )
        )).scalars().all()

    for row in rows:
        if _should_stop(stats, limit):
            break
        stats.scanned += 1
        body_path = (row.body_path or "").strip()
        if not body_path:
            stats.missing += 1
            continue
        path = Path(body_path)
        if not path.is_file():
            stats.missing += 1
            logger.info("[backfill] 章节正文本地缺失，跳过 job=%s file=%s",
                        str(row.job_id)[:8], body_path)
            continue
        key = row.body_key or novel_files.chapter_key(str(row.job_id), path.name)
        if row.body_key and await _remote_exists(storage, row.body_key):
            stats.skipped += 1
            continue
        if await _archive_one(storage, stats, key=key, path=path, dry_run=dry_run):
            if not dry_run and key != row.body_key:
                await novel_files.set_draft_body_key(
                    str(row.job_id), int(row.chapter_idx), int(row.version), key)
    logger.info("[backfill] chapters %s", stats.as_dict())
    return stats


def _final_md_path(job: CreationJob, data_dir: Path | None) -> Path | None:
    """成稿本地路径：优先 result_json.final_md，回退规范路径 ``novel/{job}/final.md``。"""
    raw = ""
    try:
        raw = str((json.loads(job.result_json or "{}") or {}).get("final_md") or "")
    except (TypeError, ValueError):
        raw = ""
    base = Path(data_dir) if data_dir is not None else Path(settings.DATA_DIR)
    if raw:
        path = Path(raw)
        if path.is_file():
            return path
    canonical = base / "novel" / str(job.job_id) / "final.md"
    if canonical.is_file():
        return canonical
    return path if raw else None


async def backfill_final_md(*, storage: StorageBackend | None = None,
                            dry_run: bool = False, limit: int | None = None,
                            data_dir: Path | None = None) -> BackfillStats:
    """小说成稿：``novel/{job}/final.md`` → ``creation_jobs.final_md_key``。"""
    storage = storage or get_storage()
    stats = BackfillStats("final")
    factory = get_session_factory()
    async with factory() as s:
        jobs = (await s.execute(select(CreationJob))).scalars().all()

    for job in jobs:
        if _should_stop(stats, limit):
            break
        stats.scanned += 1
        path = _final_md_path(job, data_dir)
        if path is None or not path.is_file():
            stats.missing += 1
            continue
        key = job.final_md_key or novel_files.final_key(str(job.job_id))
        if job.final_md_key and await _remote_exists(storage, job.final_md_key):
            stats.skipped += 1
            continue
        if await _archive_one(storage, stats, key=key, path=path, dry_run=dry_run):
            if not dry_run and key != job.final_md_key:
                await novel_files.set_final_md_key(str(job.job_id), key)
    logger.info("[backfill] final %s", stats.as_dict())
    return stats


async def backfill_sources(*, storage: StorageBackend | None = None,
                           dry_run: bool = False, limit: int | None = None,
                           data_dir: Path | None = None) -> BackfillStats:
    """项目源文件：``uploads/proj_*.txt`` → ``projects.source_file_key``。"""
    storage = storage or get_storage()
    stats = BackfillStats("sources")
    factory = get_session_factory()
    async with factory() as s:
        projects = (await s.execute(select(Project))).scalars().all()

    for p in projects:
        if _should_stop(stats, limit):
            break
        stats.scanned += 1
        raw = (p.source_file_path or "").strip()
        if not raw:
            stats.missing += 1
            continue
        path = Path(raw)
        if not path.is_file():
            stats.missing += 1
            logger.info("[backfill] 源文件本地缺失，跳过 project=%s file=%s",
                        str(p.project_id)[:8], raw)
            continue
        key = p.source_file_key or source_file_key(str(p.project_id), path.name)
        if p.source_file_key and await _remote_exists(storage, p.source_file_key):
            stats.skipped += 1
            continue
        if await _archive_one(storage, stats, key=key, path=path, dry_run=dry_run):
            if not dry_run and key != p.source_file_key:
                await set_source_file_key(str(p.project_id), key)
    logger.info("[backfill] sources %s", stats.as_dict())
    return stats


async def run_backfill(*, kinds: Iterable[str] = KINDS, dry_run: bool = False,
                       limit: int | None = None, storage: StorageBackend | None = None,
                       data_dir: Path | None = None) -> dict[str, BackfillStats]:
    """按类别依次回填；对象存储未启用时全部跳过（不报错）。"""
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        raise ValueError(f"未知回填类别: {unknown}（可选 {', '.join(KINDS)}）")
    storage = storage or get_storage()
    if not storage.archives_remotely:
        logger.warning("[backfill] 对象存储未启用（STORAGE_BACKEND=local），跳过回填")
        return {k: BackfillStats(k) for k in kinds}
    runners = {
        "chapters": backfill_chapters,
        "final": backfill_final_md,
        "sources": backfill_sources,
    }
    return {
        k: await runners[k](storage=storage, dry_run=dry_run, limit=limit, data_dir=data_dir)
        for k in kinds
    }

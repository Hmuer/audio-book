"""删除项目 / 任务时连带清理对象存储产物（云端孤儿对象）。

约定（与 W53 的删除语义一致）：

- **只在数据库删除提交成功后调用**。数据库删除成功即视为用户意图已确认；
  对象存储清理失败只记 warning（含可重试的前缀与命令），绝不影响、也不回滚 DB。
- 前缀一律由代码按 id 生成，**不接受外部传入的任意字符串**，避免空前缀 / 宽前缀
  （如 ``projects/``）把整个桶清空。id 只允许一段安全字符，禁止 ``/`` 与 ``..``。
- local 后端（``STORAGE_BACKEND=local``）直接跳过，返回 ``skipped=True``。

前缀规划：

- 有声书项目：``media_key(project_id, build_id, filename)`` =
  ``[S3_PREFIX/]{project_id}/{build_id}/{filename}``，所以项目维度前缀是
  ``media_key(project_id, "", "") + "/"``（含章节 MP3/LRC/SRT/ZIP、封面、构建产物）；
  另加源文件前缀 ``projects/{project_id}/source/``（W51 新增，不在 media_key 体系内）。
- 小说任务：``novel/{job_id}/``（chapters/*.txt、final.md）。
- 漫剧项目：``drama/{drama_id}/``（image/audio/video/compose/asset）。
"""
from __future__ import annotations

import logging
import re

from .storage import get_storage, media_key

logger = logging.getLogger(__name__)

# id 只允许一段安全字符（实测 project/job/drama id 都是 uuid hex）。
_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,128}$")
# 裸 id 前缀（S3_PREFIX 为空时的音频前缀）不能与业务顶层前缀重名。
_RESERVED_IDS = {"novel", "projects", "drama", "uploads", "cache", "backups"}

_RETRY_HINT = "python backend/scripts/artifacts.py purge --kind {kind} --id {id}"


def _clean_id(value: str, label: str) -> str:
    v = (value or "").strip()
    if not v or v in (".", "..") or not _ID_RE.match(v) or v.lower() in _RESERVED_IDS:
        raise ValueError(f"非法{label}，拒绝清理对象存储: {value!r}")
    return v


def project_media_prefix(project_id: str) -> str:
    """有声书项目全部媒体产物的前缀（章节 MP3/LRC/SRT/ZIP、封面、构建产物）。"""
    pid = _clean_id(project_id, "项目 id")
    prefix = media_key(pid, "", "")
    # 防御：S3_PREFIX 里若被写成奇怪的值，不能让它退化成空前缀或绝对路径。
    if prefix and not prefix.startswith("/") and ".." not in prefix:
        return prefix + "/"
    raise ValueError(f"生成的项目媒体前缀不合法: {prefix!r}")


def project_source_prefix(project_id: str) -> str:
    """项目源文件前缀：``projects/{id}/source/``。"""
    return f"projects/{_clean_id(project_id, '项目 id')}/source/"


def novel_prefix(job_id: str) -> str:
    return f"novel/{_clean_id(job_id, '任务 id')}/"


def drama_prefix(drama_id: str) -> str:
    return f"drama/{_clean_id(drama_id, '漫剧 id')}/"


async def _purge_prefix(prefix: str, *, kind: str, owner_id: str) -> dict:
    """清理单个前缀；失败只记 warning 并给出可重试命令。"""
    storage = get_storage()
    if not storage.archives_remotely:
        return {"prefix": prefix, "objects": 0, "failed": 0, "skipped": True}
    try:
        count = await storage.delete_prefix(prefix)
    except Exception as e:  # noqa: BLE001  清理失败不得影响已提交的 DB 删除
        logger.warning(
            "[purge] %s=%s 清理对象存储失败 prefix=%s: %s: %s（DB 已删除，可手动重试：%s）",
            kind, owner_id, prefix, type(e).__name__, e,
            _RETRY_HINT.format(kind=kind, id=owner_id),
        )
        return {"prefix": prefix, "objects": 0, "failed": 1, "skipped": False}
    logger.info("[purge] %s=%s 已清理 prefix=%s objects=%d", kind, owner_id, prefix, count)
    return {"prefix": prefix, "objects": count, "failed": 0, "skipped": False}


def _merge(results: list[dict], *, kind: str, owner_id: str) -> dict:
    failed = sum(r["failed"] for r in results)
    objects = sum(r["objects"] for r in results)
    skipped = bool(results) and all(r["skipped"] for r in results)
    summary = {
        "kind": kind,
        "id": owner_id,
        "objects": objects,
        "failed": failed,
        "skipped": skipped,
        "prefixes": [r["prefix"] for r in results],
    }
    if failed:
        logger.warning(
            "[purge] %s=%s 有 %d 个前缀清理失败（对象数未知，可重试 %s）",
            kind, owner_id, failed, _RETRY_HINT.format(kind=kind, id=owner_id),
        )
    return summary


async def purge_project(project_id: str) -> dict:
    """删除有声书项目后的云端清理：媒体产物 + 源文件。"""
    prefixes = [project_media_prefix(project_id), project_source_prefix(project_id)]
    results = [await _purge_prefix(p, kind="project", owner_id=project_id) for p in prefixes]
    return _merge(results, kind="project", owner_id=project_id)


async def purge_novel_job(job_id: str) -> dict:
    """删除小说任务后的云端清理：``novel/{job_id}/``。"""
    results = [await _purge_prefix(novel_prefix(job_id), kind="novel", owner_id=job_id)]
    return _merge(results, kind="novel", owner_id=job_id)


async def purge_drama(drama_id: str) -> dict:
    """删除漫剧项目后的云端清理：``drama/{drama_id}/``。"""
    results = [await _purge_prefix(drama_prefix(drama_id), kind="drama", owner_id=drama_id)]
    return _merge(results, kind="drama", owner_id=drama_id)

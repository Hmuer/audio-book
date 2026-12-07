"""通用产物归档（对象存储）工具：非漫剧产物复用（小说章节 / 成稿 / 项目源文件）。

与 `services/drama/archive.py` 同一套风格：后台异步上传、失败只 warning、本地保留、
成功后回调写 DB key；读取时本地缺失用 `fetch_to` 回源到原路径（不签发长期直链）。
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable

from .storage import get_storage

logger = logging.getLogger(__name__)

_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
    ".mp4": "video/mp4", ".md": "text/markdown", ".txt": "text/plain; charset=utf-8",
    ".json": "application/json", ".srt": "text/plain; charset=utf-8",
    ".lrc": "text/plain; charset=utf-8", ".zip": "application/zip",
}

_pending: set[asyncio.Task] = set()
OnKey = Callable[[str], Awaitable[None]]


def content_type_for(path: str | Path) -> str | None:
    return _CONTENT_TYPES.get(Path(path).suffix.lower())


async def archive_file(key: str, local_path: str | Path) -> bool:
    """归档单个文件：local 后端/失败返回 False（只记 warning，不抛）。"""
    path = Path(local_path)
    if not path.is_file():
        return False
    storage = get_storage()
    if not storage.archives_remotely:
        return False
    try:
        ok = await storage.archive(
            key=key, local_path=path, content_type=content_type_for(path),
        )
    except Exception as e:  # noqa: BLE001  归档失败不得影响主流程
        logger.warning("[artifact] 归档失败 key=%s path=%s: %s: %s",
                       key, path, type(e).__name__, e)
        return False
    if not ok:
        logger.warning("[artifact] 归档未成功 key=%s", key)
        return False
    logger.info("[artifact] 已归档 key=%s", key)
    return True


def archive_in_background(key: str, local_path: str | Path,
                          on_key: OnKey | None = None) -> None:
    """投递后台归档任务（不阻塞主流程）；成功回调写 DB key。"""
    task = asyncio.get_running_loop().create_task(_run(key, local_path, on_key))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _run(key: str, local_path: str | Path, on_key: OnKey | None) -> None:
    try:
        ok = await archive_file(key, local_path)
        if ok and on_key is not None:
            await on_key(key)
    except Exception as e:  # noqa: BLE001
        logger.warning("[artifact] 归档后台任务失败 key=%s: %s: %s",
                       key, type(e).__name__, e)


async def fetch_to(key: str, dest: str | Path) -> bool:
    """本地缺失时从对象存储回源到原路径；失败只 warning 返回 False。"""
    target = Path(dest)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        ok = await get_storage().fetch_to(key=key, dest=target)
    except Exception as e:  # noqa: BLE001
        logger.warning("[artifact] 回源失败 key=%s: %s: %s", key, type(e).__name__, e)
        return False
    return bool(ok and target.is_file())


async def flush_archives() -> None:
    """等待当前后台归档任务结束（测试/停机前使用）。"""
    tasks = list(_pending)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

"""漫剧版本 manifest（W172）：记录每一镜每一次出图/出视频的版本，供后续回收期统计。

**载体选择：COS 前缀内的 `drama/{drama_id}/manifest.json`**
（本地 `DATA_DIR/drama/{drama_id}/manifest.json` 是权威副本，写完异步上传一份）。

为什么不放 `drama_generation_task.progress_json`：
- 那是**单次阶段任务**的进度字段，任务重跑/失败重建/删除会把版本历史一起带走，
  而 manifest 必须跨阶段、跨重跑保留；
- `progress_json` 同时被流水线进度写（覆盖式），与 manifest 的读改写会互相踩；
- manifest 与归档产物同生命周期（项目删除即删 `drama/{id}/` 前缀），放在 COS 前缀里
  可以直接和对象存储列表对账「哪些对象是废弃版本、占了多少」。

实现约束：
- **不新增表列**：manifest 是纯 JSON 文档（`schema_version` + `entries`）。
- **追加不重复**：按 `(kind, shot_id, key_or_url, task_id)` 去重，重试/重复回调只留一条。
- **不丢**：本地先原子写（tmp + replace）再上传；上传失败只 warning，下一次追加会重传
  整份文件；本地文件损坏时重命名留存（`.corrupt-<ts>`）而不是静默覆盖。
- 单进程内用 per-drama `asyncio.Lock` 串行化读改写；本部署是单 worker 进程。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaShot
from ...db.session import get_session_factory
from ..storage import get_storage

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MANIFEST_KINDS = ("image", "video")

_SHOT_NAME_RE = re.compile(r"^shot_(\d+)\.(?:png|jpg|jpeg|webp|mp4)$")
_locks: dict[str, asyncio.Lock] = {}


def manifest_path(drama_id: str) -> Path:
    return Path(settings.DATA_DIR) / "drama" / drama_id / "manifest.json"


def manifest_key(drama_id: str) -> str:
    return f"drama/{drama_id}/manifest.json"


def shot_id_from_filename(filename: str) -> int | None:
    """从归档文件名解析 shot id（`shot_12.png` / `shot_12.mp4`）；解析不出返回 None。"""
    match = _SHOT_NAME_RE.match(Path(filename).name)
    return int(match.group(1)) if match else None


def _lock_for(drama_id: str) -> asyncio.Lock:
    lock = _locks.get(drama_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[drama_id] = lock
    return lock


def _empty() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "entries": []}


def _read_local(drama_id: str) -> dict[str, Any]:
    path = manifest_path(drama_id)
    if not path.is_file():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        keep = path.with_name(f"manifest.json.corrupt-{ts}")
        try:
            path.replace(keep)
        except OSError:
            pass
        logger.warning("[drama][manifest] 本地 manifest 损坏，已留存 %s 并重建: %s", keep, e)
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        logger.warning("[drama][manifest] manifest 结构非法，按空处理 drama=%s", drama_id[:8])
        return _empty()
    data.setdefault("schema_version", SCHEMA_VERSION)
    return data


def _write_local(drama_id: str, data: dict[str, Any]) -> None:
    path = manifest_path(drama_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


async def _upload(drama_id: str, data: dict[str, Any]) -> None:
    storage = get_storage()
    if not storage.archives_remotely:
        return
    try:
        await storage.put_bytes(
            key=manifest_key(drama_id),
            data=json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"),
            content_type="application/json",
        )
    except Exception as e:  # noqa: BLE001  上传失败不影响出片，下次追加会重传
        logger.warning("[drama][manifest] 上传失败 drama=%s: %s: %s",
                       drama_id[:8], type(e).__name__, e)


async def load_manifest(drama_id: str) -> dict[str, Any]:
    """读 manifest：本地优先；本地缺失时尝试从 COS 回源（小文件，读进内存）。"""
    data = _read_local(drama_id)
    if data["entries"]:
        return data
    storage = get_storage()
    if not storage.archives_remotely:
        return data
    try:
        raw = await storage.read_bytes(manifest_key(drama_id), max_bytes=8 * 1024 * 1024)
    except Exception as e:  # noqa: BLE001
        logger.info("[drama][manifest] 远端读取失败 drama=%s: %s", drama_id[:8], e)
        return data
    if not raw:
        return data
    try:
        remote = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        logger.warning("[drama][manifest] 远端 manifest 无法解析 drama=%s: %s", drama_id[:8], e)
        return data
    if isinstance(remote, dict) and isinstance(remote.get("entries"), list):
        _write_local(drama_id, remote)
        return remote
    return data


def _entry_identity(entry: dict[str, Any]) -> tuple:
    return (
        entry.get("kind"),
        entry.get("shot_id"),
        entry.get("key_or_url"),
        entry.get("task_id") or "",
    )


async def append_entry(
    drama_id: str,
    *,
    shot_id: int,
    kind: str,
    key_or_url: str,
    task_id: str | None = None,
    size_bytes: int | None = None,
    archived: bool | None = None,
    created_at: datetime | str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """追加一条版本记录（幂等）。返回写入的 entry；重复记录返回 None。"""
    if kind not in MANIFEST_KINDS:
        return None
    if not key_or_url:
        return None
    stamp = created_at or datetime.now(UTC)
    if isinstance(stamp, datetime):
        stamp = stamp.astimezone(UTC).isoformat(timespec="seconds")
    async with _lock_for(drama_id):
        data = _read_local(drama_id)
        entries: list[dict[str, Any]] = data["entries"]
        candidate = {
            "shot_id": int(shot_id),
            "kind": kind,
            "key_or_url": str(key_or_url),
            "task_id": str(task_id) if task_id else "",
            "created_at": str(stamp),
        }
        identity = _entry_identity(candidate)
        if any(_entry_identity(e) == identity for e in entries):
            return None
        attempt = sum(
            1 for e in entries if e.get("kind") == kind and e.get("shot_id") == candidate["shot_id"]
        ) + 1
        candidate.update({
            "attempt": attempt,
            "size_bytes": int(size_bytes) if size_bytes is not None else None,
            "archived": archived,
        })
        if extra:
            candidate.update({k: v for k, v in extra.items() if k not in candidate})
        entries.append(candidate)
        _write_local(drama_id, data)
        await _upload(drama_id, data)
        return candidate


async def manifest_stats(drama_id: str) -> dict[str, Any]:
    """统计版本占用与废弃版本（回收期的输入）。

    「当前版本」= `drama_shots.image_key/video_key`（本地路径兜底）指向的 key/路径，
    或视频 `video_task_id` 与记录一致；同镜同类的其余记录都算废弃版本。
    """
    data = await load_manifest(drama_id)
    entries: list[dict[str, Any]] = list(data.get("entries") or [])
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
        )).scalars().all()
    current: dict[tuple[int, str], tuple[str, str]] = {}
    for shot in shots:
        current[(int(shot.id), "image")] = (
            str(shot.image_key or shot.image_path or ""), "",
        )
        current[(int(shot.id), "video")] = (
            str(shot.video_key or shot.video_path or ""), str(shot.video_task_id or ""),
        )

    by_kind: dict[str, dict[str, Any]] = {
        k: {"entries": 0, "bytes": 0, "superseded_entries": 0,
            "superseded_bytes": 0, "local_only_entries": 0}
        for k in MANIFEST_KINDS
    }
    superseded_total = 0
    superseded_bytes = 0
    local_only = 0
    for entry in entries:
        kind = str(entry.get("kind") or "")
        if kind not in by_kind:
            continue
        size = int(entry.get("size_bytes") or 0)
        bucket = by_kind[kind]
        bucket["entries"] += 1
        bucket["bytes"] += size
        if entry.get("archived") is False:
            bucket["local_only_entries"] += 1
            local_only += 1
        cur_key, cur_task = current.get((int(entry.get("shot_id") or 0), kind), ("", ""))
        is_current = bool(cur_key) and str(entry.get("key_or_url") or "") == cur_key
        if not is_current and kind == "video" and cur_task:
            is_current = str(entry.get("task_id") or "") == cur_task
        if not is_current:
            bucket["superseded_entries"] += 1
            bucket["superseded_bytes"] += size
            superseded_total += 1
            superseded_bytes += size
    return {
        "schema_version": data.get("schema_version", SCHEMA_VERSION),
        "drama_id": drama_id,
        "total_entries": len(entries),
        "total_bytes": sum(int(e.get("size_bytes") or 0) for e in entries),
        "superseded_entries": superseded_total,
        "superseded_bytes": superseded_bytes,
        "local_only_entries": local_only,
        "by_kind": by_kind,
    }


async def flush_pending() -> None:
    """测试辅助：当前实现每次追加同步写完本地并等待上传，这里只清锁缓存。"""
    _locks.clear()
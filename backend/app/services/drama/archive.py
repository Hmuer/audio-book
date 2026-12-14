"""漫剧产物归档到对象存储（COS）。

key 规范：`drama/{drama_id}/{kind}/{filename}`，kind ∈ image / audio / video / compose / asset，
文件名沿用本地产物名（如 `shot_{shot_id}.png`）。

归档是**后台异步**的：出片协程落盘后只投递一个 task，不等待上传；上传失败只记 warning，
本地文件保留、产物照常可用（key 保持为空，读取走本地）。测试可用 `flush_archives()` 等待完成。
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaAssetState, DramaEpisode, DramaShot
from ...db.session import get_session_factory
from ..storage import get_storage

logger = logging.getLogger(__name__)

DEFAULT_STATE_KEY = "default"

KIND_IMAGE = "image"
KIND_AUDIO = "audio"
KIND_VIDEO = "video"
KIND_COMPOSE = "compose"
KIND_ASSET = "asset"
KINDS = (KIND_IMAGE, KIND_AUDIO, KIND_VIDEO, KIND_COMPOSE, KIND_ASSET)

_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
    ".mp4": "video/mp4",
}

_pending: set[asyncio.Task] = set()

OnKey = Callable[[str], Awaitable[None]]


def object_key(drama_id: str, kind: str, filename: str) -> str:
    return f"drama/{drama_id}/{kind}/{filename}"


def local_path_for(key: str) -> Path:
    """对象 key 对应的本地缓存路径（与归档时的本地布局一致）。"""
    return Path(settings.DATA_DIR) / key


async def archive_file(drama_id: str, kind: str, local_path: str | Path,
                       filename: str | None = None) -> str | None:
    """同步归档单个文件；local 后端或失败返回 None（只记日志，不抛）。"""
    path = Path(local_path)
    if not path.is_file():
        return None
    storage = get_storage()
    if not storage.archives_remotely:
        return None
    key = object_key(drama_id, kind, filename or path.name)
    content_type = _CONTENT_TYPES.get(path.suffix.lower())
    try:
        ok = await storage.archive(
            key=key, local_path=path, content_type=content_type,
        )
    except Exception as e:  # noqa: BLE001  归档失败不影响出片
        logger.warning("[drama] 产物归档失败 kind=%s path=%s: %s: %s",
                       kind, path, type(e).__name__, e)
        return None
    if not ok:
        logger.warning("[drama] 产物归档未成功 kind=%s key=%s", kind, key)
        return None
    logger.info("[drama] 产物已归档 kind=%s key=%s", kind, key)
    return key


def archive_in_background(
    drama_id: str, kind: str, local_path: str | Path, *,
    filename: str | None = None, on_key: OnKey | None = None,
) -> None:
    """投递后台归档任务（不阻塞出片）；upload 成功后回调写 DB key。"""
    task = asyncio.get_running_loop().create_task(
        _archive_and_record(drama_id, kind, local_path, filename, on_key),
    )
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _record_manifest_version(drama_id: str, kind: str, local_path: str | Path,
                                   key: str | None) -> None:
    """W172：每镜每次出图/出视频都追加一条版本记录（归档失败也记，key_or_url 退化成本地路径）。"""
    from . import manifest

    if kind not in manifest.MANIFEST_KINDS:
        return
    shot_id = manifest.shot_id_from_filename(Path(local_path).name)
    if shot_id is None:
        return
    task_id = None
    if kind == KIND_VIDEO:
        factory = get_session_factory()
        async with factory() as s:
            shot = await s.get(DramaShot, shot_id)
            if shot is not None:
                task_id = shot.video_task_id
    try:
        size = Path(local_path).stat().st_size
    except OSError:
        size = None
    await manifest.append_entry(
        drama_id, shot_id=shot_id, kind=kind,
        key_or_url=key or str(local_path), task_id=task_id,
        size_bytes=size, archived=bool(key),
    )


async def _archive_and_record(drama_id: str, kind: str, local_path: str | Path,
                              filename: str | None, on_key: OnKey | None) -> None:
    try:
        key = await archive_file(drama_id, kind, local_path, filename)
        if key and on_key is not None:
            await on_key(key)
        await _record_manifest_version(drama_id, kind, local_path, key)
    except Exception as e:  # noqa: BLE001  后台任务绝不能让异常冒到事件循环
        logger.warning("[drama] 归档后台任务失败 kind=%s path=%s: %s: %s",
                       kind, local_path, type(e).__name__, e)


async def flush_archives() -> None:
    """等待当前所有后台归档任务结束（测试/停机前使用）。"""
    tasks = list(_pending)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# 归档成功后回写 DB key（各表独立 session）
# ---------------------------------------------------------------------------

async def set_shot_key(shot_id: int, column: str, key: str) -> None:
    if column not in ("image_key", "audio_key", "video_key"):
        raise ValueError(f"非法列：{column}")
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is not None:
            setattr(shot, column, key)
            await s.commit()


async def set_asset_key(asset_id: int, key: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        if asset is not None:
            asset.image_key = key
            await s.commit()


async def set_asset_state_key(state_id: int, key: str) -> None:
    """W78：把归档 key 写回状态版本行；default 状态同时写资产（旧读取路径依赖它）。"""
    factory = get_session_factory()
    async with factory() as s:
        state = await s.get(DramaAssetState, state_id)
        if state is None:
            return
        state.image_key = key
        if state.state_key == DEFAULT_STATE_KEY:
            asset = await s.get(DramaAsset, state.asset_id)
            if asset is not None:
                asset.image_key = key
        await s.commit()


async def set_episode_key(episode_id: str, key: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is not None:
            ep.compose_key = key
            await s.commit()


# ---------------------------------------------------------------------------
# 已归档产物的本地路径（供清理接口判断哪些文件可安全删除）
# ---------------------------------------------------------------------------

async def archived_local_paths(drama_id: str) -> dict[Path, str]:
    """返回 {本地路径: key}：只包含 DB 已记录 key 的产物（未归档的不可删）。"""
    out: dict[Path, str] = {}
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
        )).scalars().all()
        assets = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
        episodes = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        )).scalars().all()
    for shot in shots:
        for path, key in ((shot.image_path, shot.image_key),
                          (shot.audio_path, shot.audio_key),
                          (shot.video_path, shot.video_key)):
            if path and key:
                out[Path(path)] = key
    for asset in assets:
        if asset.image_path and asset.image_key:
            out[Path(asset.image_path)] = asset.image_key
    for ep in episodes:
        if ep.compose_key:
            out[local_path_for(ep.compose_key)] = ep.compose_key
    return out


async def asr_cache_paths(drama_id: str) -> list[Path]:
    """本项目所有镜头的 ASR 段落缓存（`shot_x.asr.json`），供清理本地产物时一并删除。

    ASR 缓存是按视频同名旁挂写的（W105），没有 DB key、不在归档清单里；
    不清理会长期留小文件，且视频重建后指纹失效也无人回收。
    """
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
        )).scalars().all()
    out: list[Path] = []
    for shot in shots:
        if not shot.video_path:
            continue
        cache = Path(shot.video_path).with_suffix(".asr.json")
        out.append(cache)
    return out


async def fetch_to_cache(key: str, dest: Path | None = None) -> Path | None:
    """本地缺失时从对象存储回源到本地缓存；返回可读本地路径或 None。"""
    target = dest or local_path_for(key)
    try:
        ok = await get_storage().fetch_to(key=key, dest=target)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 产物回源失败 key=%s: %s: %s", key, type(e).__name__, e)
        return None
    if ok and target.is_file():
        return target
    return None

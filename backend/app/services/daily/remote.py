"""日报产物的对象存储层：归档、回源读取、直链。

设计目标（用户要求）：**本地不留任何产出，下载走对象存储直链**。

- 生成时仍先写本地临时目录（音频/字幕/文稿/元数据），归档成功后立刻删除本地；
- 归档内容：audio.mp3、subtitles.lrc、subtitles.srt、script.md、shownotes.md、
  meta.json，以及一次性生成好的上架包 `package.zip`；
- key 规划：`{S3_PREFIX}/daily/{date}/{filename}`；
- 列表/详情/去重/字幕兜底所需的元数据和文稿，按需从对象存储回源（带 60s 内存缓存）；
- 音频/字幕/上架包下载：API 302 到 COS 签名直链（私有桶，1 小时有效）；
- 归档失败时保留本地文件并告警，绝不"删了本地却没传上去"。
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any

from ...core.config import settings
from . import store

logger = logging.getLogger(__name__)

KEY_ROOT = "daily"
PACKAGE_NAME = "package.zip"
CONTENT_TYPES = {
    store.AUDIO_NAME: "audio/mpeg",
    store.SUBTITLES_NAME: "application/x-subrip; charset=utf-8",
    store.SUBTITLES_LRC_NAME: "text/plain; charset=utf-8",
    store.SCRIPT_NAME: "text/markdown; charset=utf-8",
    store.SHOWNOTES_NAME: "text/markdown; charset=utf-8",
    store.META_NAME: "application/json; charset=utf-8",
    PACKAGE_NAME: "application/zip",
}
REMOTE_FILES = (
    store.AUDIO_NAME, store.SUBTITLES_NAME, store.SUBTITLES_LRC_NAME,
    store.SCRIPT_NAME, store.SHOWNOTES_NAME, store.META_NAME, PACKAGE_NAME,
)

#: 小文件（meta/script/shownotes）的内存缓存：{(date, name): (expires, text)}
_TEXT_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_TEXT_TTL = 60.0


def enabled() -> bool:
    from ..storage import storage_enabled

    return storage_enabled()


def _root_prefix() -> str:
    prefix = (settings.S3_PREFIX or "").strip().strip("/")
    return "/".join(p for p in (prefix, KEY_ROOT) if p)


def _prefix(date: str) -> str:
    return f"{_root_prefix()}/{date}"


def key(date: str, name: str) -> str:
    return f"{_prefix(date)}/{name}"


def invalidate(date: str | None = None) -> None:
    if date is None:
        _TEXT_CACHE.clear()
        return
    for cache_key in list(_TEXT_CACHE):
        if cache_key[0] == date:
            _TEXT_CACHE.pop(cache_key, None)


def url(date: str, name: str, *, filename: str | None = None, disposition: str = "inline") -> str | None:
    from ..storage import get_storage

    return get_storage().url(key(date, name), filename=filename, disposition=disposition)


async def _read_text(date: str, name: str) -> str:
    now = time.time()
    cached = _TEXT_CACHE.get((date, name))
    if cached and cached[0] > now:
        return cached[1]
    from ..storage import get_storage

    try:
        raw = await get_storage().read_bytes(key(date, name))
    except Exception as e:
        logger.warning("[daily] 读取远端 %s/%s 失败: %s", date, name, e)
        return ""
    text = raw.decode("utf-8") if raw else ""
    _TEXT_CACHE[(date, name)] = (now + _TEXT_TTL, text)
    return text


async def fetch_meta(date: str) -> dict[str, Any]:
    text = await _read_text(date, store.META_NAME)
    if not text:
        raise store.DailyError(f"本期不存在或尚未完成归档：{date}")
    try:
        meta = json.loads(text)
    except json.JSONDecodeError as e:
        raise store.DailyError(f"本期元数据损坏：{date}") from e
    if not isinstance(meta, dict):
        raise store.DailyError(f"本期元数据格式错误：{date}")
    return meta


async def read_issue(date: str) -> dict[str, Any]:
    """远端版 store.read_issue。"""
    meta = await fetch_meta(date)
    return {
        "issue": store.issue_summary(meta),
        "shownotes_md": await _read_text(date, store.SHOWNOTES_NAME),
        "script_md": await _read_text(date, store.SCRIPT_NAME),
        "meta": meta,
        "audio_path": None,
    }


async def list_dates() -> list[str]:
    from ..storage import get_storage

    prefix = _root_prefix()
    try:
        keys = await get_storage().list_keys(prefix + "/")
    except Exception as e:
        logger.warning("[daily] 列出对象存储 %s 失败: %s", prefix, e)
        return []
    dates: list[str] = []
    suffix = "/" + store.META_NAME
    for key_name in keys:
        if key_name.endswith(suffix):
            candidate = key_name[len(prefix) + 1: -len(suffix)]
            if store.DATE_RE.match(candidate):
                dates.append(candidate)
    return sorted(set(dates), reverse=True)


async def list_issues(limit: int = 30) -> list[dict[str, Any]]:
    today = store.datetime.now(store.ZoneInfo("Asia/Shanghai")).date().isoformat()
    issues: list[dict[str, Any]] = []
    for date in (await list_dates())[: max(1, min(int(limit), 200))]:
        if date > today:
            continue
        try:
            meta = await fetch_meta(date)
        except store.DailyError:
            continue
        issues.append(store.issue_summary(meta))
    return issues


async def previous_topics(
    days: int = 7, *, exclude_date: str | None = None,
) -> list[dict[str, str]]:
    from datetime import datetime, timedelta

    cutoff = (datetime.now().date() - timedelta(days=max(1, int(days)))).isoformat()
    out: list[dict[str, str]] = []
    for date in await list_dates():
        if date == exclude_date or date < cutoff:
            continue
        try:
            meta = await fetch_meta(date)
        except store.DailyError:
            continue
        for topic in meta.get("topics") or []:
            if not isinstance(topic, dict):
                continue
            title = str(topic.get("title") or "").strip()
            if title:
                out.append({"date": date, "title": title, "url": str(topic.get("url") or "")})
    out.sort(key=lambda x: (x["date"], x["title"]), reverse=True)
    return out


async def issue_number() -> int:
    return len(await list_dates()) + 1


async def archive_issue(date: str, meta: dict[str, Any]) -> bool:
    """把一期产物上传对象存储，并删除本地目录。返回是否成功归档。"""
    from ..storage import get_storage
    from .export import build_package

    storage = get_storage()
    base = store.issue_dir(date)
    if not base.is_dir():
        logger.error("[daily] 归档失败：本地目录不存在 %s", base)
        return False

    # 以本地最新 meta 为准（可能刚被自动发布更新过 review 状态）
    try:
        meta = store.load_meta(date)
    except store.DailyError:
        meta = dict(meta)

    # 补 files 标记，供远端列表/详情判断是否有音频/字幕（本地目录之后会删除）
    meta = dict(meta)
    audio_path = base / store.AUDIO_NAME
    files = {
        "audio": audio_path.is_file(),
        "audio_size": audio_path.stat().st_size if audio_path.is_file() else 0,
        "subtitles": (base / store.SUBTITLES_NAME).is_file() or (base / store.SUBTITLES_LRC_NAME).is_file(),
        "package": True,
    }
    meta["files"] = files
    shownotes_text = ""
    try:
        shownotes_text = (base / store.SHOWNOTES_NAME).read_text(encoding="utf-8")
    except OSError:
        pass
    plain = " ".join(
        line.strip().lstrip("#").strip()
        for line in shownotes_text.splitlines()
        if line.strip()
    )
    meta["description"] = plain[:300]
    store.write_json(base / store.META_NAME, meta)

    # 上架包在删除本地前一次生成好，下载时直接走对象存储
    package = None
    try:
        package = await asyncio.to_thread(
            build_package, date, meta,
            shownotes_md=shownotes_text,
            script_md=(base / store.SCRIPT_NAME).read_text(encoding="utf-8"),
        )
    except FileNotFoundError:
        logger.warning("[daily] %s 无音频，跳过上架包", date)

    ok = True
    for name in REMOTE_FILES:
        path = base / name
        if name == PACKAGE_NAME:
            if package is None:
                continue
            ok = await storage.put_bytes(
                key=key(date, name), data=package,
                content_type=CONTENT_TYPES[name],
            ) and ok
            continue
        if not path.is_file():
            continue
        ok = await storage.archive(
            key=key(date, name), local_path=path,
            content_type=CONTENT_TYPES.get(name),
        ) and ok

    # 校验：远端必须能看到 meta/audio/字幕，否则保留本地
    remote_keys = set(await storage.list_keys(_prefix(date) + "/"))
    required = [key(date, store.META_NAME)]
    if meta["files"]["audio"]:
        required.append(key(date, store.AUDIO_NAME))
    if meta["files"]["subtitles"]:
        sub_name = (
            store.SUBTITLES_LRC_NAME
            if (base / store.SUBTITLES_LRC_NAME).is_file()
            else store.SUBTITLES_NAME
        )
        required.append(key(date, sub_name))
    missing = [k for k in required if k not in remote_keys]
    if missing:
        logger.error("[daily] %s 归档校验失败，保留本地文件；缺失=%s", date, missing)
        ok = False
    if not ok:
        return False

    shutil.rmtree(base, ignore_errors=True)
    invalidate(date)
    logger.info("[daily] %s 已归档到对象存储并清理本地", date)
    return True

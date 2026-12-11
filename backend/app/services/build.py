"""
项目制 Build 服务：基于 Project 表的整本合成（Project → Build → BuildArtifact）。

设计要点：
- start_build: 创建 Build 记录 + 每章一条 pending BuildArtifact，启动后台任务立即返回
- _run_build_inner: 后台 worker（独立 session），逐章合成→更新 BuildArtifact；失败章写占位静音 MP3
- 幂等（合成阶段三层去重）：
  1) start_build 内存锁 _ACTIVE_BUILDS（按 build_id 持有）+ DB Build.status=running/queued
  2) **Build.config_digest 命中**：同一 project + 相同 narrator/speed/voice_assignments 且历史已有成功 Build，直接复用
  3) **段级 + 章级 skip**：worker 每章发现 BuildArtifact.status=done 且 MP3 存在 → 整章跳过；
     段级再走 tts_segment_cache_get/put（sha256(voice+speed+text) → 复用已有 MP3）
- 音频文件命名：build_{build_id}_ch{idx:04d}.mp3，ZIP：build_{build_id}_all.zip
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import time as _time
import uuid
import zipfile
from collections import deque
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel
from sqlalchemy import select

from ..core.config import settings
from ..db.models import (
    Project,
    Build,
    BuildArtifact,
    ProjectDialogue,
    ProjectCharacter,
    ProjectPronunciationRule,
)
from ..db.session import get_session_factory
from ..ai.factory import get_tts
from ..core.mp3_util import (
    make_silent_mp3,
    concat_mp3_files,
    mp3_duration_ms,
    mp3_channel_modes,
    mp3_sample_rate,
)
from .chapter import Chapter, _Segment, _build_segments_for_chapter
from .book_split import strip_chapter_prefix
from .chapter_store import load_chapters
from .storage import get_storage, media_key, cleanup_local_enabled
from .project import (
    PronunciationRule as _PronunciationRule,
    apply_pronunciation_rules,
)

logger = logging.getLogger(__name__)


# =====================================================================
# ZIP 打包工具（原 book.py 内联，避免循环依赖）
# =====================================================================

_UNSAFE_FS_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _sanitize_zip_entry(name: str, fallback: str) -> str:
    """给 ZIP 内部文件名用：控制字符/路径分隔符去掉；空字符串用 fallback。"""
    n = _UNSAFE_FS_CHARS.sub("_", name).strip().strip(".")
    n = n[:60]
    return n or fallback


def _build_book_zip(
    zip_path: str,
    *,
    job_id: str,
    job_title: str | None,
    chapter_outputs: list[tuple[str | None, int | None]],
    chapter_titles: list[str],
    chapter_lrcs: list[str] | None = None,
    chapter_srts: list[str] | None = None,
    start: int = 0,
    end: int | None = None,
) -> None:
    """
    把 [start, end]（0-based，闭区间）范围内的章节 MP3 打包到 ZIP。

    失败章的占位音频也会被打进 ZIP，避免缺文件。
    每章再写一份同名 .lrc 歌词（chapter_lrcs 与 MP3 按位置对齐；缺则略过）。

    F-7：支持分片 —— 每个分片是**自包含**的 ZIP（内部仍是《书名》/第NNN章.mp3+.lrc），
    章节序号按全书统一编号，因此任意一卷都能单独解压使用。
    """
    total = len(chapter_outputs)
    if total == 0:
        return
    first = max(0, int(start))
    last = total - 1 if end is None else min(int(end), total - 1)
    book_dir = _sanitize_zip_entry(job_title or job_id, f"小说_{job_id[:8]}")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for i in range(first, last + 1):
            path, _dur = chapter_outputs[i]
            raw_title = chapter_titles[i] if i < len(chapter_titles) else ""
            clean_title = _sanitize_zip_entry(strip_chapter_prefix(raw_title), f"章节{i+1}")
            base = f"第{i+1:03d}章_{clean_title}"
            entry_name = f"{book_dir}/{base}.mp3"
            if path and os.path.isfile(path):
                zf.write(path, arcname=entry_name)
            else:
                zf.writestr(entry_name, make_silent_mp3(100, sample_rate=settings.DOUBAO_AUDIO_SAMPLE_RATE))
            if chapter_lrcs and i < len(chapter_lrcs) and (chapter_lrcs[i] or "").strip():
                zf.writestr(f"{book_dir}/{base}.lrc", chapter_lrcs[i])
            if chapter_srts and i < len(chapter_srts) and (chapter_srts[i] or "").strip():
                zf.writestr(f"{book_dir}/{base}.srt", chapter_srts[i])


async def _build_book_zip_remote(
    zip_target: str | BinaryIO, *, project_id: str, build_id: str,
    job_title: str | None,
    chapter_outputs: list[tuple[str | None, int | None]],
    chapter_titles: list[str], chapter_lrcs: list[str],
    chapter_srts: list[str] | None = None,
    start: int = 0, end: int | None = None,
) -> dict[int, int]:
    """从 COS 逐章回源写入 ZIP；流式目标不占用整包临时磁盘。"""
    sizes: dict[int, int] = {}
    book_dir = _sanitize_zip_entry(job_title or build_id, f"小说_{build_id[:8]}")
    zf = zipfile.ZipFile(zip_target, "w", compression=zipfile.ZIP_STORED, allowZip64=True)
    try:
        for i in range(start, end + 1):
            local_path, _ = chapter_outputs[i]
            if not local_path:
                raise RuntimeError(f"第 {i+1} 章没有音频产物，无法打包")
            source = Path(local_path)
            downloaded: Path | None = None
            try:
                if not source.is_file():
                    with tempfile.NamedTemporaryFile(
                        prefix=".zip_ch_", suffix=".mp3", dir=Path(settings.AUDIO_DIR),
                        delete=False,
                    ) as tmp:
                        downloaded = Path(tmp.name)
                    if not await _restore_from_object_storage(
                        project_id, build_id, source.name, downloaded,
                    ):
                        raise RuntimeError(f"第 {i+1} 章对象存储回源失败，无法打包")
                    source = downloaded
                sizes[i] = source.stat().st_size
                title = chapter_titles[i] if i < len(chapter_titles) else ""
                clean = _sanitize_zip_entry(strip_chapter_prefix(title), f"章节{i+1}")
                base = f"第{i+1:03d}章_{clean}"
                await asyncio.to_thread(zf.write, source, f"{book_dir}/{base}.mp3")
                if i < len(chapter_lrcs) and chapter_lrcs[i].strip():
                    await asyncio.to_thread(zf.writestr, f"{book_dir}/{base}.lrc", chapter_lrcs[i])
                if chapter_srts and i < len(chapter_srts) and chapter_srts[i].strip():
                    await asyncio.to_thread(zf.writestr, f"{book_dir}/{base}.srt", chapter_srts[i])
            finally:
                if downloaded is not None:
                    downloaded.unlink(missing_ok=True)
    finally:
        await asyncio.to_thread(zf.close)
    return sizes


async def _archive_file(key: str, local_path: Path, content_type: str) -> bool:
    """把本地产物归档到对象存储（G-3）。local 后端直接返回 False，不产生任何动作。

    失败只告警不抛：归档是「分发」环节，**不能**因为对象存储不可用就让整次合成失败；
    调用方约定是「归档成功才允许删本地」，所以失败时本地文件仍在（交付物不会丢）。
    """
    try:
        return await get_storage().archive(
            key=key, local_path=local_path, content_type=content_type
        )
    except Exception as e:
        logger.warning(f"[build_worker] 归档异常 key={key}: {type(e).__name__}: {e}")
        return False


async def _restore_from_object_storage(
    project_id: str, build_id: str, filename: str, dest: Path
) -> bool:
    """G-5：把对象存储里的产物回源到本地 `dest`（本地副本已被清理时用）。

    注意 `build_id` 传**产物所属的那个 build**（key 里带 build_id）——
    retry 复用时要回源的是**源 build** 的产物，而不是新 build 的。
    """
    st = get_storage()
    if not st.archives_remotely:
        return False
    existed_before = dest.is_file() and dest.stat().st_size > 0
    try:
        restored = await st.fetch_to(
            key=media_key(project_id, build_id, filename), dest=dest
        )
        if not restored and not existed_before:
            dest.unlink(missing_ok=True)
        return restored
    except Exception as e:
        if not existed_before:
            dest.unlink(missing_ok=True)
        logger.warning(
            f"[build_worker] 回源异常 key={filename}: {type(e).__name__}: {e}"
        )
        return False


def _zip_shard_ranges(total: int, shard_size: int) -> list[tuple[int, int]]:
    """把 [0, total) 切成若干 (start, end) 闭区间；shard_size<=0 → 单包。"""
    if total <= 0:
        return []
    if shard_size <= 0:
        return [(0, total - 1)]
    return [
        (s, min(s + shard_size - 1, total - 1))
        for s in range(0, total, shard_size)
    ]


def _zip_shard_filename(build_id: str, start: int, end: int, total: int) -> str:
    """分片 ZIP 文件名。覆盖全部章节时沿用历史命名，避免旧路径/旧库对不上。"""
    if start <= 0 and end >= total - 1:
        return _zip_filename(build_id)
    return f"build_{build_id}_ch{start + 1:04d}-{end + 1:04d}.zip"


def _parse_zip_shards(b: Build) -> list[dict]:
    """解析 Build 的 ZIP 分片清单。

    返回 [{"filename","start","end","size_bytes"}...]（start/end 为 0-based 闭区间）。
    老库没有 zip_filenames_json → 由单个 zip_filename 合成一条，行为与改造前一致。
    """
    total = int(b.total_chapters or 0)
    last = max(total - 1, 0)
    raw = getattr(b, "zip_filenames_json", None)
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if isinstance(data, list):
            out: list[dict] = []
            for d in data:
                if not isinstance(d, dict) or not d.get("filename"):
                    continue
                e = d.get("end")
                out.append({
                    "filename": str(d["filename"]),
                    "start": int(d.get("start") or 0),
                    "end": last if e is None else int(e),
                    "size_bytes": d.get("size_bytes"),
                })
            if out:
                return out
    if b.zip_filename:
        return [{"filename": b.zip_filename, "start": 0, "end": last, "size_bytes": None}]
    return []


# =====================================================================
# Pydantic response 模型
# =====================================================================

class BuildResp(BaseModel):
    """start_build 立即返回。"""
    build_id: str
    project_id: str
    status: str
    total_chapters: int
    completed_chapters: int
    narrator_voice_id: str
    speed: float
    mode: str = "classic"
    tts_provider: str = "doubao"
    created_at: str | None
    failed_chapters: list[int] | None
    is_retry: bool


class BuildArtifactResp(BaseModel):
    """单章 BuildArtifact 详情。"""
    chapter_idx: int
    title: str
    status: str
    audio_url: str | None
    duration_ms: int | None
    error_msg: str | None


class ZipShardResp(BaseModel):
    """ZIP 分片（F-7）。每片自包含，可单独解压。"""
    idx: int
    filename: str
    url: str
    # 1-based，便于前端直接显示「第001-050章」
    start_chapter: int
    end_chapter: int
    size_kb: int | None


class QualitySuspiciousChapter(BaseModel):
    """可疑章（音频时长比例异常 / 对白漏识别 / 说话人置信度低等）。"""
    chapter_idx: int
    chars: int
    duration_ms: int | None = None
    chars_per_sec: float | None = None
    # M-QA：逐章质检原因与指标（向后兼容，旧 build 无这些字段）
    reasons: list[str] = []
    quote_count: int | None = None
    dialogue_count: int | None = None
    low_conf_ratio: float | None = None
    unknown_ratio: float | None = None


class QualityReport(BaseModel):
    """H-5：build 终态质检摘要（存 progress_meta_json.quality）。

    - suspicious：chars_per_sec ∉ [0.8, 25] 的 done 章（1s 静音占位 →
      2500 字/s 必中；正常语速 4~6 字/s，0.5~2 倍速均在区间内，不误报）。
    - failed_n：合成失败章数（音频为占位静音，必不达标）。
    - checked_n：参与质检的 done 章数。
    """
    suspicious: list[QualitySuspiciousChapter] = []
    failed_n: int = 0
    checked_n: int = 0


class BuildProgressMeta(BaseModel):
    """H-4：结构化进度元数据（progress_meta_json 透出）。

    - phase：synthesizing（合成中）→ packaging（打包中，含分片进度）→ done
    - rate_ch_per_min：只统计**真实合成**的章（复用/跳过不计入，
      避免 retry 时速率虚高）；样本取最近 50 章完成时刻。
    - eta_secs：服务端按 remaining ÷ rate 计算；无样本（<2 章）时为 null。
    - quality：H-5 终态质检摘要（仅终态后存在）。
    - H-13 阶段耗时：phase_started_ms（当前阶段起点，进行中耗时的前端实时算）；
      completed_timings（已完成 phase → 最终耗时 ms）；server_now_ms（写库时刻，
      前端校准时钟）。
    """
    phase: str | None = None
    rate_ch_per_min: float | None = None
    remaining: int | None = None
    eta_secs: int | None = None
    shard_done: int | None = None
    shard_total: int | None = None
    quality: QualityReport | None = None
    # H-13：阶段耗时（synthesizing / packaging）
    phase_started_ms: int | None = None
    completed_timings: dict[str, int] | None = None
    server_now_ms: int | None = None


class BuildDetailResp(BaseModel):
    """Build 详情（含 artifacts）。"""
    build_id: str
    project_id: str
    status: str
    progress_msg: str | None
    total_chapters: int
    completed_chapters: int
    narrator_voice_id: str
    speed: float
    mode: str = "classic"
    tts_provider: str = "doubao"
    # 兼容字段：指向第一个分片（老前端/老链接仍可用）
    zip_url: str | None
    # F-7：全部分片清单（单包时长度为 1）
    zip_shards: list[ZipShardResp] = []
    total_size_kb: int | None
    total_duration_sec: float | None
    started_at: str | None
    completed_at: str | None
    created_at: str | None
    artifacts: list[BuildArtifactResp]
    failed_chapters: list[int] | None
    is_retry: bool
    # TTS 用量（真实供应商调用，不含缓存命中）
    tts_calls: int = 0
    tts_chars: int = 0
    # H-4：结构化进度（phase / rate / eta / 分片进度）
    meta: BuildProgressMeta | None = None
    # H-5：终态质检摘要（可疑章清单，供「质检」区块展示与逐章重跑）
    quality_report: QualityReport | None = None


class BuildListItem(BaseModel):
    """Build 列表项（精简）。"""
    build_id: str
    status: str
    total_chapters: int
    completed_chapters: int
    mode: str = "classic"
    tts_provider: str = "doubao"
    started_at: str | None
    completed_at: str | None
    created_at: str | None
    failed_chapters: list[int] | None
    is_retry: bool
    tts_calls: int = 0
    tts_chars: int = 0
    # H-4：结构化进度（构建行直接用服务端 eta_secs，替换 naive 估算）
    meta: BuildProgressMeta | None = None


class BuildStatusResp(BaseModel):
    """轮询用：progress + artifacts。"""
    build_id: str
    status: str
    progress_msg: str | None
    completed_chapters: int
    total_chapters: int
    mode: str = "classic"
    tts_provider: str = "doubao"
    artifacts: list[BuildArtifactResp]
    failed_chapters: list[int] | None
    # H-4：结构化进度（phase / rate / eta / 分片进度）
    meta: BuildProgressMeta | None = None


# =====================================================================
# 内部工具
# =====================================================================

def _parse_failed_chapters_json(s: str | None) -> list[int] | None:
    if not s:
        return None
    try:
        lst = json.loads(s)
        if isinstance(lst, list) and all(isinstance(x, int) for x in lst):
            return sorted(lst) if lst else None
        return None
    except Exception:
        return None


def _parse_progress_meta(b: Build) -> BuildProgressMeta | None:
    """H-4：解析 progress_meta_json（老 build / 写失败时返回 None）。"""
    if not b.progress_meta_json:
        return None
    try:
        m = json.loads(b.progress_meta_json)
        if not isinstance(m, dict):
            return None
        # H-5：quality 子结构（终态才有；形状不对时置 None，不影响其余字段）
        quality: QualityReport | None = None
        q = m.get("quality")
        if isinstance(q, dict):
            try:
                quality = QualityReport.model_validate(q)
            except Exception:
                quality = None
        # H-13：阶段耗时（老 build 无此字段 → None）
        ct = m.get("completed_timings")
        completed_timings = ct if isinstance(ct, dict) else None
        return BuildProgressMeta(
            phase=m.get("phase"),
            rate_ch_per_min=m.get("rate_ch_per_min"),
            remaining=m.get("remaining"),
            eta_secs=m.get("eta_secs"),
            shard_done=m.get("shard_done"),
            shard_total=m.get("shard_total"),
            quality=quality,
            phase_started_ms=m.get("phase_started_ms"),
            completed_timings=completed_timings,
            server_now_ms=m.get("server_now_ms"),
        )
    except Exception:
        return None


def _h5_quality_summary(
    chapters: "list[Chapter]",
    art_rows: "list[BuildArtifact]",
    dialogues_by_chapter: "dict[int, list] | None" = None,
) -> dict:
    """build 终态质检摘要（逐章 M-QA）。

    每人章由 `chapter_qa.assess_chapter_quality` 给出可疑判定与原因：
    时长/字数比异常、引号句漏识别、未知说话人过多、低置信度过多。
    传入 dialogues_by_chapter 时启用对白相关维度；不传则仅做时长检查。
    """
    from .chapter_qa import assess_chapter_quality

    text_by_idx = {ch.idx: (ch.text or "") for ch in chapters}
    suspicious: list[dict] = []
    checked = 0
    failed_n = 0
    for a in sorted(art_rows, key=lambda x: x.chapter_idx):
        if a.status == "failed":
            failed_n += 1
            continue
        if a.status != "done":
            continue
        checked += 1
        text = text_by_idx.get(a.chapter_idx, "")
        dlgs = (dialogues_by_chapter or {}).get(a.chapter_idx) or []
        qa = assess_chapter_quality(text, dlgs, a.duration_ms)
        if qa.get("suspicious") and len(suspicious) < 200:
            suspicious.append({
                "chapter_idx": a.chapter_idx,
                "chars": qa.get("chars", len(text)),
                "duration_ms": a.duration_ms,
                "chars_per_sec": qa.get("chars_per_sec"),
                "reasons": qa.get("reasons", []),
                "quote_count": qa.get("quote_count"),
                "dialogue_count": qa.get("dialogue_count"),
                "low_conf_ratio": qa.get("low_conf_ratio"),
                "unknown_ratio": qa.get("unknown_ratio"),
            })
    return {"suspicious": suspicious, "failed_n": failed_n, "checked_n": checked}


def _select_build_chapters(
    project_status: str, progress_json: "str | None", chapters: "list[Chapter]",
    chapter_range: "tuple[int, int] | None" = None,
):
    """Phase2/3：选择本次构建的章节。

    - chapter_range=(start,end)：只构建 [start, end) 的章（分卷/区间构建）。
    - partial_success 且 progress 有 dialogue_completed_chapters：只构建已识别章。
    返回 (chapters_to_build, only_idxs_or_None)。
    """
    def _range_filter(chs):
        if not chapter_range:
            return chs
        try:
            s, e = int(chapter_range[0]), int(chapter_range[1])
        except Exception:
            return chs
        return [c for c in chs if s <= c.idx < e]

    chapters2 = _range_filter(chapters)
    ranged_subset = chapter_range is not None and len(chapters2) != len(chapters)

    if project_status == "partial_success":
        try:
            prog = json.loads(progress_json or "{}")
            if not isinstance(prog, dict):
                prog = {}
        except Exception:
            prog = {}
        want: set[int] = set()
        for x in (prog.get("dialogue_completed_chapters") or []):
            try:
                want.add(int(x))
            except Exception:
                pass
        if want:
            filtered = [c for c in chapters2 if c.idx in want]
            if filtered and len(filtered) < len(chapters2):
                return filtered, [c.idx for c in filtered]
    if ranged_subset:
        return chapters2, [c.idx for c in chapters2]
    return chapters2, None


def plan_volumes(total_chapters: int, max_per_volume: "int | None" = None) -> list[dict]:
    """Phase3：把整本书按每卷 N 章切成若干卷，返回 [{'start','end','count'}]。

    start 含、end 不含（chapter_idx 语义）。total<=每卷上限时返回单卷。
    """
    try:
        total = max(0, int(total_chapters))
    except Exception:
        total = 0
    per = int(max_per_volume or getattr(settings, "BUILD_VOLUME_MAX_CHAPTERS", 200) or 200)
    per = max(1, per)
    if total == 0:
        return []
    out: list[dict] = []
    start = 0
    while start < total:
        end = min(total, start + per)
        out.append({"start": start, "end": end, "count": end - start})
        start = end
    return out



def _h4_progress_meta_json(
    *,
    phase: str,
    processed: int,
    target_total: int,
    recent_ts: "deque[float]",
    shard_done: int | None = None,
    shard_total: int | None = None,
    quality: dict | None = None,
    phase_started_ms: int | None = None,
    completed_timings: dict[str, int] | None = None,
) -> str:
    """H-4：生成 progress_meta_json。

    - rate 只统计**真实合成**的章（recent_ts 仅在真实合成完成时 append），
      全缓存命中 / retry 复用 / skip 的章不计入 —— 否则瞬时速率虚高、ETA 抖动。
    - 样本窗口为最近 50 章（deque(maxlen=50)），兼顾平滑与对速率变化的响应。
    - eta_secs = remaining / rate；无样本（<2 章）时为 null，前端显示「计算中…」。
    - remaining 用「目标口径」：retry 时只算 only_set 内的章，非全书。
    - H-5：终态时附 quality 质检摘要。
    - H-13：phase_started_ms / completed_timings / server_now_ms 阶段耗时；
      进行中 phase 的耗时由前端用 server_now_ms 校准后实时计算（秒级跳动）。
    """
    rate: float | None = None
    eta_secs: int | None = None
    remaining = max(0, target_total - processed)
    if len(recent_ts) >= 2:
        span_min = (recent_ts[-1] - recent_ts[0]) / 60.0
        if span_min > 0:
            rate = round((len(recent_ts) - 1) / span_min, 2)
            if rate > 0 and remaining > 0:
                eta_secs = round(remaining / rate * 60.0)
    return json.dumps(
        {
            "phase": phase,
            "rate_ch_per_min": rate,
            "remaining": remaining,
            "eta_secs": eta_secs,
            "shard_done": shard_done,
            "shard_total": shard_total,
            "quality": quality,
            # 终态新构建已经使用可跨段读取 ID3 的时长解析器。
            "duration_parser_version": 2 if phase == "done" else None,
            # H-13：阶段耗时
            "phase_started_ms": phase_started_ms,
            "completed_timings": completed_timings or {},
            "server_now_ms": int(_time.time() * 1000),
        },
        ensure_ascii=False,
    )


async def _ensure_default_narrator(narrator_voice_id: str | None) -> str:
    """兼容旧调用：空旁白从当前激活 TTS 的男声音色中选择。"""
    from ..core.config import get_active
    provider = get_active("tts")[0] or "doubao"
    return (await _resolve_build_voice_defaults(provider, narrator_voice_id or ""))[0]


# ---------------------------------------------------------------------
# 未归属对白（无名说话人）的兜底音色
#
# 背景（2026-09-20 反馈）：像
#   「哈哈，知道吗，那个叫林轩的废物，得到了两瓶废丹。」
#   「……废物配废丹，岂不是正好？」另一人毫不顾忌的嘲笑道
# 这类对白在原文里**没有明确的角色归属**（"有人"/"另一人"/路人的议论）。
# 对白归属阶段会给出一个不在角色表里的 speaker（或空 speaker），于是
# `voice_assignments.get(speaker, narrator_voice_id)` 直接回退到**旁白音色** ——
# 听感上变成旁白在自言自语，完全没有"有人在说话"的层次。
#
# 处理：为每个未知 speaker 稳定地兜一个**非旁白**音色，写进本次 Build 的
# voice_assignments 快照（chapter.py 只认这张表，不必认识音色池）。
# ---------------------------------------------------------------------

async def _resolve_build_voice_defaults(
    provider: str, narrator_voice_id: str,
    male_voice_id: str = "", female_voice_id: str = "",
    book_category: str = "",
) -> tuple[str, str, str, set[str]]:
    """从激活厂商的官方音色中选旁白和男女兜底音色。"""
    voices = [v for v in await get_tts(provider).list_voices() if v.get("provider") == provider]
    by_id = {str(v["id"]): v for v in voices}
    if not by_id:
        raise RuntimeError(f"{provider} 没有可用的官方音色")

    def canonical(value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        if value in by_id:
            return value
        prefixed = f"{provider}:{value}"
        if prefixed in by_id:
            return prefixed
        raise ValueError(f"音色 {value} 不属于当前激活的 {provider} 官方音色库")

    narrator = canonical(narrator_voice_id)
    if not narrator:
        preferred = "female" if book_category == "女频" else "male"
        narrator = next((v["id"] for v in voices if v.get("gender") == preferred), voices[0]["id"])

    def pick(value: str, gender: str) -> str:
        selected = canonical(value)
        if selected:
            if selected == narrator:
                raise ValueError("默认音色必须与旁白音色不同")
            if by_id[selected].get("gender") != gender:
                raise ValueError(f"所选默认音色不是{'男声' if gender == 'male' else '女声'}")
            return selected
        candidate = next((v["id"] for v in voices if v.get("gender") == gender and v["id"] != narrator), "")
        if not candidate:
            raise ValueError(f"{provider} 缺少与旁白不同的{'男声' if gender == 'male' else '女声'}默认音色")
        return candidate

    return narrator, pick(male_voice_id, "male"), pick(female_voice_id, "female"), set(by_id)


# 名字性别启发式：仅用于「角色表 gender=未知」时挑选默认男/女声，避免女角色被分到男声。
_FEMALE_NAME_MARKERS = (
    "姑娘", "小姐", "夫人", "太太", "婆婆", "嬷嬷", "姐姐", "妹妹", "大姐",
    "公主", "妃", "皇后", "女", "母", "娘", "妇", "婆", "姐", "妹",
)
_MALE_NAME_MARKERS = (
    "少爷", "公子", "老爷", "大爷", "先生", "兄台", "大哥", "师兄", "师弟",
    "爷", "兄", "郎", "弟", "叔", "伯", "父", "公", "僧", "道人",
)


def _guess_gender_from_name(name: str) -> str:
    """从称呼后缀猜性别，返回「男」/「女」/空串（不确定）。"""
    n = str(name or "")
    if not n:
        return ""
    for m in _FEMALE_NAME_MARKERS:
        if m in n:
            return "女"
    for m in _MALE_NAME_MARKERS:
        if m in n:
            return "男"
    return ""


async def _normalize_chapter_loudness(mp3: bytes) -> bytes:
    """章节成品响度归一（M5）：ffmpeg loudnorm 到目标 LUFS；失败/无 ffmpeg 回退原音频。"""
    if not bool(getattr(settings, "AUDIO_LOUDNESS_NORMALIZE_ENABLED", False)):
        return mp3
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not mp3:
        return mp3
    target = float(getattr(settings, "AUDIO_LOUDNESS_TARGET_LUFS", -16.0) or -16.0)
    peak = float(getattr(settings, "AUDIO_LOUDNESS_TRUE_PEAK", -1.5) or -1.5)
    try:
        rate = mp3_sample_rate(mp3) or 32000
    except Exception:
        rate = 32000

    def _run() -> bytes:
        with tempfile.TemporaryDirectory(prefix="loudnorm-") as tmp:
            src = Path(tmp) / "in.mp3"
            dst = Path(tmp) / "out.mp3"
            src.write_bytes(mp3)
            proc = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(src),
                    "-af", f"loudnorm=I={target}:TP={peak}:LRA=11",
                    "-ar", str(rate), "-ac", "1", "-b:a", "128k",
                    "-map_metadata", "-1", "-id3v2_version", "0", "-write_xing", "0",
                    str(dst),
                ],
                capture_output=True,
                timeout=300,
            )
            if proc.returncode != 0 or not dst.is_file():
                raise RuntimeError(proc.stderr.decode("utf-8", "replace")[:200])
            return dst.read_bytes()

    try:
        out = await asyncio.to_thread(_run)
        return out or mp3
    except Exception as e:
        logger.warning("[build] 章节响度归一失败，使用原音频: %s", e)
        return mp3


async def _with_unknown_speaker_voices(
    session: Any, project_id: str, voice_assignments: dict[str, str],
    narrator_voice_id: str, default_male_voice_id: str,
    default_female_voice_id: str, allowed_voice_ids: set[str],
    book_category: str = "",
) -> dict[str, str]:
    """未分配角色、未识别对白按性别兜底。

    性别来源优先级：角色表 gender → 名字启发式（姑娘/公子…）→ 书籍分类（女频用女声）
    → 默认男声。旧实现「未知一律男声」会把女角色配到男声，这里修正。
    """
    chars = (await session.execute(select(ProjectCharacter.name, ProjectCharacter.gender).where(
        ProjectCharacter.project_id == project_id
    ))).all()
    gender_by_name = {name: gender for name, gender in chars}
    dialogue_names = (await session.execute(select(ProjectDialogue.speaker).where(
        ProjectDialogue.project_id == project_id
    ).distinct())).scalars().all()
    out: dict[str, str] = {}
    for name, value in voice_assignments.items():
        if not value:
            continue
        if value not in allowed_voice_ids and ":" not in value:
            matched = next((vid for vid in allowed_voice_ids if vid.endswith(f":{value}")), None)
            value = matched or value
        if value not in allowed_voice_ids:
            raise ValueError(f"角色 {name} 的音色 {value} 不属于当前激活 TTS")
        out[name] = value
    female_lead = str(book_category or "").strip() == "女频"
    for name in set(gender_by_name) | {name or "" for name in dialogue_names}:
        if out.get(name):
            continue
        gender = str(gender_by_name.get(name) or "").lower()
        if gender in ("女", "female", "女声"):
            is_female = True
        elif gender in ("男", "male", "男声"):
            is_female = False
        else:
            guess = _guess_gender_from_name(name)
            if guess == "女":
                is_female = True
            elif guess == "男":
                is_female = False
            else:
                is_female = female_lead
        out[name] = default_female_voice_id if is_female else default_male_voice_id
    return out


# 进程级运行锁：按 build_id（而非 project_id）维度持有，避免
# 「cancel → retry → 同 project 立即重入」时的误判/竞态：
# - cancel 仅修改 Build.status='cancelled'，不抢锁；
# - worker 在 finally 只释放自己的 build_id；
# - retry 启动新 build_id 时加新锁，不会与旧 worker 相互覆盖。
_ACTIVE_BUILDS: dict[str, str] = {}  # build_id -> project_id
_RUNNING_LOCK = asyncio.Lock()


async def _ensure_project_not_running(project_id: str, action: str):
    async with _RUNNING_LOCK:
        if any(pid == project_id for pid in _ACTIVE_BUILDS.values()):
            raise ValueError(f"项目 {project_id[:8]} 正在合成（Build 运行中），无法{action}。请先取消当前 Build。")


async def _register_active_build(build_id: str, project_id: str) -> None:
    """注册当前活跃 build（retry 时 build_id 一定是新的，不会与旧 worker 冲突）。"""
    async with _RUNNING_LOCK:
        _ACTIVE_BUILDS[build_id] = project_id


async def _unregister_active_build(build_id: str, expected_project_id: str) -> None:
    """释放当前 build 的运行锁：仅当 build_id 仍指向同一 project 时才释放。"""
    async with _RUNNING_LOCK:
        cur = _ACTIVE_BUILDS.get(build_id)
        if cur == expected_project_id:
            _ACTIVE_BUILDS.pop(build_id, None)


async def _record_build_usage(
    build_id: str,
    project_id: str,
    build_mode: str,
    calls: int,
    chars: int,
) -> None:
    """B-8：把 TTS 用量补记到 Build 行 + 项目级 UsageEvent。

    worker 正常结束、被取消、异常退出都会调用本函数 —— 旧实现只在「正常走到
    打包结束」时写用量，一旦检测到 cancelled 就 `return`，已真实消耗的调用与
    字数全部不入账。各退出路径保证只调一次；calls<=0（全是缓存命中）时跳过，
    不产生 0 值脏行。
    """
    if calls <= 0:
        return
    try:
        factory = get_session_factory()
        async with factory() as s:
            b = await s.get(Build, build_id)
            if b:
                b.tts_calls = calls
                b.tts_chars = chars
                await s.commit()
    except Exception as e:
        logger.warning(
            f"[build_worker] 补记 Build 用量失败 build_id={build_id[:8]}...: "
            f"{type(e).__name__}: {e}"
        )
    from .usage import record_tts_usage
    record_tts_usage(
        project_id, build_id, calls=calls, chars=chars, detail=f"build_{build_mode}",
    )


async def _apply_terminal_status(
    build_id: str,
    *,
    final_status: str,
    progress_msg: str,
    zip_filename: str | None,
    total_size_bytes: int,
    total_duration_ms: int,
    failed_chapters: list[int],
    tts_calls: int,
    tts_chars: int,
    zip_shards: list[dict] | None = None,
    progress_meta_json: str | None = None,
) -> bool:
    """B-3：仅当 Build 仍为 running 时写终态（条件更新），返回是否真的写回。

    打包 ZIP（大书可能耗时较久）期间用户可能已 cancel → status 已变 cancelled；
    旧实现无条件把 status 改回 success/partial_success，等于把用户已取消的任务
    "复活"。这里用 `UPDATE ... WHERE build_id=? AND status='running'` + rowcount
    判定：任何非 running 的既有终态都不会被覆盖。
    H-4：终态时把 progress_meta_json 收口为 phase=done（不再显示打包中）。
    """
    from sqlalchemy import update as _sa_update
    factory = get_session_factory()
    async with factory() as s:
        res = await s.execute(
            _sa_update(Build)
            .where(Build.build_id == build_id, Build.status == "running")
            .values(
                status=final_status,
                progress_msg=progress_msg,
                zip_filename=zip_filename,
                zip_filenames_json=(
                    json.dumps(zip_shards, ensure_ascii=False) if zip_shards else None
                ),
                total_size_bytes=total_size_bytes,
                total_duration_ms=total_duration_ms,
                completed_at=datetime.now(UTC).replace(tzinfo=None),
                failed_chapters_json=json.dumps(sorted(failed_chapters), ensure_ascii=False),
                tts_calls=tts_calls,
                tts_chars=tts_chars,
                progress_meta_json=(
                    progress_meta_json
                    if progress_meta_json is not None
                    else json.dumps({"phase": "done", "rate_ch_per_min": None,
                                     "remaining": 0, "eta_secs": None,
                                     "shard_done": None, "shard_total": None})
                ),
            )
        )
        await s.commit()
        applied = (res.rowcount or 0) > 0
        if not applied:
            b_cur = await s.get(Build, build_id)
            logger.warning(
                f"[build_worker] build_id={build_id[:8]}... 终态未写回："
                f"打包期间已被取消/改变（当前 status="
                f"{b_cur.status if b_cur else 'unknown'}），保持取消态而非 {final_status}"
            )
        return applied


def _audio_filename(build_id: str, ch_idx: int, failed: bool = False) -> str:
    """每章 MP3 文件名；failed 章单独命名以便排查。"""
    suffix = "_failed" if failed else ""
    return f"build_{build_id}_ch{ch_idx:04d}{suffix}.mp3"


def _timings_filename(build_id: str, ch_idx: int) -> str:
    """章节时间轴 sidecar（SRT/LRC 生成用）：每段 {kind, speaker, text, start_ms, dur_ms}。"""
    return f"build_{build_id}_ch{ch_idx:04d}_timings.json"


def _timings_filename_of_audio(audio_filename: str) -> str:
    """由章节 MP3 文件名推导同名时间轴 sidecar 文件名。"""
    if audio_filename.endswith(".mp3"):
        return audio_filename[:-4] + "_timings.json"
    return audio_filename + "_timings.json"


def _link_or_copy(src: Path, dst: Path) -> bool:
    """B-5：把 src 另存为 dst（优先硬链接，跨设备/不支持时退化为复制）。

    retry 复用章时用：让新 build 拥有以自身命名、自己引用的章节文件，而不是与
    source build 共享同一文件名 —— 否则 `delete_build` 按 audio_filename 无条件
    unlink，删任一方都会连带删掉另一方仍在引用的章节 MP3 / 时间轴 sidecar。
    硬链接同盘零拷贝，正常不会失败；src 不存在时返回 False（调用方静默跳过）。
    """
    if not src.is_file():
        return False
    if dst.exists():
        return True
    try:
        try:
            os.link(src, dst)
        except OSError:
            # 跨文件系统等场景硬链接不可用 → 退化为实体复制
            shutil.copy2(src, dst)
        return True
    except OSError as e:
        logger.warning(f"[build] 另存复用章文件失败 {src.name} -> {dst.name}: {e}")
        return False


# =====================================================================
# TTS 段级缓存（跨 Build、跨段复用）
# 键：sha256(f"v1|{voice_id}|{speed:.2f}|{text}").hexdigest()
# 值：(mp3_bytes, duration_ms)
# 说明：
# - 进程级内存缓存（LRU 上限 TTS_SEGMENT_CACHE_MAX_ENTRIES）；
# - 同时落盘到 settings.AUDIO_DIR / "_seg_cache" / "{key}.mp3"，元数据 JSON 同目录，
#   这样本地存储模式重启后仍能命中；对象存储 + 本地清理模式只保留内存缓存；
# - MP3 是不可压缩/不需要无损的媒体格式，二进制文件直接存即可；
# - 命中时无需调用 TTS API（零花费、零延迟、零 429 风险）。
# =====================================================================

_tts_seg_mem_cache: dict[str, tuple[bytes, int]] = {}
_tts_seg_mem_lock = asyncio.Lock()


def _seg_cache_disk_enabled() -> bool:
    return not (get_storage().archives_remotely and cleanup_local_enabled())


def _seg_cache_mem_limit() -> int:
    configured = max(1, int(settings.TTS_SEGMENT_CACHE_MAX_ENTRIES))
    return min(configured, 512) if not _seg_cache_disk_enabled() else configured


def _seg_cache_dir() -> Path:
    p = Path(settings.AUDIO_DIR) / "_seg_cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _seg_cache_gc_ts_path() -> Path:
    return Path(settings.AUDIO_DIR) / ".seg_cache_gc_ts"


def _run_seg_cache_gc_if_needed(force: bool = False) -> None:
    # W145：AUDIO_DIR 为相对路径时（未加载运行时配置的脚本/测试、cwd 在仓库内）
    # 绝不能按 cwd 写时间戳或删缓存，否则会把仓库工作区弄脏、误删仓库内同名目录。
    audio_dir = Path(settings.AUDIO_DIR)
    if not audio_dir.is_absolute():
        logger.warning(
            "[seg_cache_gc] AUDIO_DIR 不是绝对路径（%s），跳过分段缓存 GC；"
            "请加载运行时配置或显式设置 AUDIO_DIR", audio_dir,
        )
        return
    try:
        if not _seg_cache_disk_enabled():
            cache_dir = Path(settings.AUDIO_DIR) / "_seg_cache"
            if cache_dir.is_dir() and not cache_dir.is_symlink():
                shutil.rmtree(cache_dir)
                logger.info("[seg_cache_gc] 对象存储模式已清理旧磁盘段缓存")
            return
        ts_path = _seg_cache_gc_ts_path()
        now = datetime.now(UTC).replace(tzinfo=None)
        if not force:
            try:
                if ts_path.is_file():
                    last_ts_str = ts_path.read_text(encoding="utf-8").strip()
                    last_ts = datetime.fromisoformat(last_ts_str)
                    if (now - last_ts) < timedelta(hours=1):
                        return
            except Exception:
                pass

        cache_dir = _seg_cache_dir()
        mp3_files: list[tuple[float, str, Path]] = []
        for mp3_p in cache_dir.glob("*.mp3"):
            try:
                st = mp3_p.stat()
                key = mp3_p.stem
                mp3_files.append((st.st_mtime, key, mp3_p))
            except Exception:
                continue

        mp3_files.sort(key=lambda x: (x[0], x[1]))

        ttl_days = int(getattr(settings, "TTS_SEGMENT_CACHE_TTL_DAYS", 30) or 30)
        ttl_cutoff = _time.time() - ttl_days * 86400

        remaining: list[tuple[float, str, Path, int]] = []
        for mtime, key, mp3_p in mp3_files:
            if mtime < ttl_cutoff:
                try:
                    mp3_p.unlink(missing_ok=True)
                    meta_p = cache_dir / f"{key}.json"
                    meta_p.unlink(missing_ok=True)
                except Exception:
                    pass
            else:
                try:
                    size = mp3_p.stat().st_size
                    remaining.append((mtime, key, mp3_p, size))
                except Exception:
                    pass

        max_size_gb = int(getattr(settings, "TTS_SEGMENT_CACHE_MAX_SIZE_GB", 20) or 20)
        max_size_bytes = max_size_gb * int(1e9)
        total_size = sum(x[3] for x in remaining)

        while total_size > max_size_bytes and remaining:
            _, key, mp3_p, sz = remaining.pop(0)
            try:
                mp3_p.unlink(missing_ok=True)
                meta_p = cache_dir / f"{key}.json"
                meta_p.unlink(missing_ok=True)
                total_size -= sz
            except Exception:
                pass

        try:
            ts_path.write_text(now.isoformat(), encoding="utf-8")
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[seg_cache_gc] failed: {type(e).__name__}: {e}")


def _seg_cache_key(
    voice_id: str, speed: float, text: str,
    *, emotion: str = "", instruction: str = "",
    model: str = "", context_texts_hash: str = "",
    sample_rate: int | str = "",
    tts_model: str = "",
) -> str:
    """段级缓存键。emotion/instruction/model/context_texts/sample_rate/tts_model 参与哈希：
    不同情感 / 不同 model / 不同上下文音频 / 不同采样率一般不同，必须参与键。
    全部为空时与旧版键完全一致，历史缓存仍可命中。
    sample_rate 仅在非空时参与键（P1-4 settings 改了采样率后必须失效）。
    tts_model 是 `req_params.model`（standard / expressive）—— 它决定语音指令是否生效，
    切了它必须失效，否则改完设置重建仍会命中旧的 standard 无情绪音频。"""
    style_part = ""
    if emotion or instruction or model or context_texts_hash or sample_rate or tts_model:
        # P1-7：model + context_texts_hash 参与哈希（v3 切 model / 切 instruction_text 后必须失效）
        # P1-4：sample_rate 参与哈希（settings 改采样率后必须失效）
        style_part = (
            f"|e:{emotion}|i:{instruction}|m:{model}|c:{context_texts_hash}|sr:{sample_rate}"
            f"|tm:{tts_model}"
        )
    raw = f"v1|{voice_id}|{speed:.2f}|{text}{style_part}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _voice_model_lookup(voice_id: str) -> str:
    """返回段缓存使用的厂商模型标记。"""
    if not voice_id:
        return ""
    if voice_id.startswith("minimax:"):
        return "minimax"
    try:
        from backend.app.ai.providers.doubao.tts import _BUILTIN_VOICES
        bare = voice_id
        if bare.startswith("doubao:"):
            bare = bare[7:]
        for v in _BUILTIN_VOICES:
            if v["id"] == bare:
                return str(v.get("model") or "seed-tts-2.0")
    except Exception:
        pass
    return "seed-tts-2.0"


def _tts_model_param() -> str:
    """`req_params.model`（settings.DOUBAO_TTS_MODEL）。

    它决定「语音指令 / 语音标签」是否生效（standard 不支持、expressive 支持，
    见 config.py 里 DOUBAO_TTS_MODEL 的注释），因此属于**会改变产出**的合成配置：
    必须参与段缓存键与 build 的 config_digest，否则用户改完设置重建，会命中
    「旧 model + 无情绪」的历史缓存 / 历史成功 build，听不出任何变化。
    空串 = 不下发该字段（旧行为）。
    """
    from ..core.config import get_active
    provider, model, _ = get_active("tts")
    if provider == "minimax":
        return model or "speech-2.8-hd"
    return f"{model or 'volcano_tts'}|{getattr(settings, 'DOUBAO_TTS_MODEL', '') or ''}"


def _context_texts_hash(instruction: str) -> str:
    """P1-7：context_texts 字符串哈希（前 16 hex），参与缓存键区分。
    空 instruction → 返回空字符串（与旧缓存兼容）。"""
    s = (instruction or "").strip()
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _seg_cache_mp3_path(key: str) -> Path:
    return _seg_cache_dir() / f"{key}.mp3"


def _seg_cache_meta_path(key: str) -> Path:
    return _seg_cache_dir() / f"{key}.json"


async def tts_segment_cache_get(
    voice_id: str, speed: float, text: str,
    *, emotion: str = "", instruction: str = "",
    model: str = "", context_texts_hash: str = "",
    sample_rate: int | str = "",
    tts_model: str = "",
) -> tuple[bytes, int] | None:
    """返回 (mp3_bytes, duration_ms)，未命中返回 None。先查内存，再查磁盘。
    P1-7：model + context_texts_hash 参与键计算；P1-4：sample_rate 参与键计算。

    ⚠️ 这里必须与 tts_segment_cache_put 传**完全相同**的关键字参数：
    之前 get 漏传 sample_rate，导致 put 写入的键带 `|sr:<n>`、get 查询的键不带，
    缓存命中率恒为 0（每次构建都全额重调 TTS）。
    """
    key = _seg_cache_key(
        voice_id, speed, text, emotion=emotion, instruction=instruction,
        model=model, context_texts_hash=context_texts_hash,
        sample_rate=sample_rate, tts_model=tts_model,
    )
    async with _tts_seg_mem_lock:
        hit = _tts_seg_mem_cache.pop(key, None)
        if hit is not None:
            _tts_seg_mem_cache[key] = hit
    if hit is not None:
        return hit
    if not _seg_cache_disk_enabled():
        return None
    mp3_p = _seg_cache_mp3_path(key)
    meta_p = _seg_cache_meta_path(key)
    try:
        if mp3_p.is_file() and meta_p.is_file():
            mp3_bytes = mp3_p.read_bytes()
            dur_ms = int(json.loads(meta_p.read_text(encoding="utf-8")).get("dur_ms", 0))
            async with _tts_seg_mem_lock:
                if key not in _tts_seg_mem_cache:
                    _tts_seg_mem_cache[key] = (mp3_bytes, dur_ms)
                    max_entries = _seg_cache_mem_limit()
                    while len(_tts_seg_mem_cache) > max_entries:
                        _tts_seg_mem_cache.pop(next(iter(_tts_seg_mem_cache)))
            return mp3_bytes, dur_ms
    except Exception:
        return None
    return None


async def tts_segment_cache_put(
    voice_id: str, speed: float, text: str, mp3_bytes: bytes, dur_ms: int,
    *, emotion: str = "", instruction: str = "",
    model: str = "", context_texts_hash: str = "",
    sample_rate: int | str = "",
    tts_model: str = "",
) -> None:
    """写 TTS 段缓存：本地模式双写，对象存储清理模式只写内存。
    P1-7：model + context_texts_hash 参与键；P1-4：sample_rate 参与键。"""
    key = _seg_cache_key(
        voice_id, speed, text, emotion=emotion, instruction=instruction,
        model=model, context_texts_hash=context_texts_hash,
        sample_rate=sample_rate, tts_model=tts_model,
    )
    async with _tts_seg_mem_lock:
        _tts_seg_mem_cache.pop(key, None)
        _tts_seg_mem_cache[key] = (mp3_bytes, int(dur_ms))
        max_entries = _seg_cache_mem_limit()
        while len(_tts_seg_mem_cache) > max_entries:
            _tts_seg_mem_cache.pop(next(iter(_tts_seg_mem_cache)))
    if _seg_cache_disk_enabled():
        try:
            mp3_p = _seg_cache_mp3_path(key)
            meta_p = _seg_cache_meta_path(key)
            if not mp3_p.is_file():
                mp3_p.write_bytes(mp3_bytes)
            if not meta_p.is_file():
                meta_p.write_text(
                    json.dumps({"dur_ms": int(dur_ms)}, ensure_ascii=False),
                    encoding="utf-8",
                )
        except Exception as e:
            logger.warning(f"[tts_seg_cache] put disk fail key={key[:12]}... err={e}")

        if random.random() < 0.01:
            _run_seg_cache_gc_if_needed(force=False)


# =====================================================================
# Build 配置哈希：同 project + (narrator, speed, voice_assignments) 相同 → 视为同一配置
# 扩展：新增 mode + tts_provider 作为 key（Task 4 / Task 8）
# =====================================================================


def _calc_config_digest(
    narrator_voice_id: str,
    speed: float,
    voice_assignments: dict[str, str],
    *,
    mode: str = "classic",
    tts_provider: str = "doubao",
    narrator_emotion: str = "",
    narrator_instruction: str = "",
    content_digest: str = "",
    tts_model: str = "",
    default_male_voice_id: str = "",
    default_female_voice_id: str = "",
) -> str:
    sorted_va = dict(sorted((voice_assignments or {}).items()))
    raw = json.dumps(
        {
            "narrator": narrator_voice_id or "",
            "speed": round(float(speed), 6),
            "va": sorted_va,
            "mode": (mode or "classic").lower(),
            "tts_provider": (tts_provider or "doubao").lower(),
            # 情感/语气也参与摘要：改了情感但音色没变也应生成新 build
            "narrator_emotion": narrator_emotion or "",
            "narrator_instruction": narrator_instruction or "",
            # A-7：正文/对白/发音规则的内容哈希。缺了它会出现「改了内容却复用旧产物」：
            # 用户润色正文、重新识别对白、增删发音规则后，只要音色语速不变，
            # digest 不变 → 直接命中历史成功 build，新内容永远不会被合成。
            "content": content_digest or "",
            # req_params.model（standard / expressive）决定语音指令是否真的生效，
            # 属于会影响产出的合成配置：不纳入 digest 的话，切了 model 重新合成会
            # 命中历史成功 build 直接复用旧产物，用户听不出任何变化。
            "tts_model": tts_model or "",
            "default_male_voice_id": default_male_voice_id or "",
            "default_female_voice_id": default_female_voice_id or "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _calc_content_digest(
    session: Any, project_id: str, chapters: list[Chapter],
) -> str:
    """A-7：计算「会影响产出内容」的数据摘要（章节正文 + 对白 + 发音规则）。

    为什么需要：`_calc_config_digest` 原先只覆盖 narrator/speed/voice_assignments/
    mode/provider/情感，**不含任何内容数据**。于是「改了内容但没改音色」的场景
    （润色正文、重新 prepare 识别对白、增删发音规则）会命中历史成功 build 的复用
    逻辑，用户以为重新合成了，实际拿到的是旧产物。

    实现：流式 update sha256，避免为大部头小说额外构造大字符串。
    排序固定（按 idx / 段序 / priority），保证同一内容得到同一摘要。
    """
    h = hashlib.sha256()
    # 1) 章节正文
    for ch in chapters:
        h.update(
            f"c|{ch.idx}|{ch.title or ''}|{ch.text or ''}\n".encode("utf-8")
        )
    # 2) 对白归属
    dlg_rows = (
        await session.execute(
            select(ProjectDialogue)
            .where(ProjectDialogue.project_id == project_id)
            .order_by(
                ProjectDialogue.chapter_idx,
                ProjectDialogue.segment_index,
                ProjectDialogue.anchor_start,
                ProjectDialogue.id,
            )
        )
    ).scalars().all()
    for d in dlg_rows:
        # 逐段语音指令（ProjectDialogue.instruction）参与内容摘要：它由 prepare 的
        # instructions 阶段生成、逐段下发给豆包 TTS 2.0（context_texts），会直接改变
        # 该段的合成结果。若不纳入哈希，用户只改了/重新生成了逐段指令而音色语速没变时，
        # content_digest 不变 → 命中历史成功 build 被直接复用，新指令不会生效。
        h.update(
            (
                f"d|{d.chapter_idx}|{d.segment_index}|{d.anchor_start}|{d.anchor_end}|"
                f"{d.speaker or ''}|{d.anchor_text or ''}|{d.text or ''}|"
                f"{getattr(d, 'instruction', '') or ''}|{getattr(d, 'emotion', '') or ''}\n"
            ).encode("utf-8")
        )
    # 3) 发音规则（仅启用中的参与替换，故 enabled 一并纳入）
    rule_rows = (
        await session.execute(
            select(ProjectPronunciationRule)
            .where(ProjectPronunciationRule.project_id == project_id)
            .order_by(
                ProjectPronunciationRule.priority,
                ProjectPronunciationRule.id,
            )
        )
    ).scalars().all()
    for r in rule_rows:
        h.update(
            (
                f"r|{r.character_id}|{r.rule_type}|{r.pattern}|{r.replacement}|"
                f"{r.priority}|{int(bool(r.enabled))}\n"
            ).encode("utf-8")
        )
    return h.hexdigest()[:32]


def _zip_filename(build_id: str) -> str:
    return f"build_{build_id}_all.zip"


def _build_to_resp(b: Build) -> BuildResp:
    return BuildResp(
        build_id=b.build_id,
        project_id=b.project_id,
        status=b.status,
        total_chapters=b.total_chapters,
        completed_chapters=b.completed_chapters,
        narrator_voice_id=b.narrator_voice_id,
        speed=b.speed,
        mode=b.mode or "classic",
        tts_provider=b.tts_provider or "doubao",
        created_at=b.created_at.isoformat() if b.created_at else None,
        failed_chapters=_parse_failed_chapters_json(b.failed_chapters_json),
        is_retry=bool(b.is_retry),
    )


def _build_to_detail(b: Build, artifacts: list[BuildArtifact]) -> BuildDetailResp:
    total_kb = (b.total_size_bytes // 1024) if b.total_size_bytes else None
    shards = _parse_zip_shards(b)
    zip_shards = [
        ZipShardResp(
            idx=i,
            filename=s["filename"],
            url=f"/media/{s['filename']}",
            start_chapter=int(s["start"]) + 1,
            end_chapter=int(s["end"]) + 1,
            size_kb=(int(s["size_bytes"]) // 1024) if s.get("size_bytes") else None,
        )
        for i, s in enumerate(shards)
    ]
    meta = _parse_progress_meta(b)
    return BuildDetailResp(
        build_id=b.build_id,
        project_id=b.project_id,
        status=b.status,
        progress_msg=b.progress_msg,
        total_chapters=b.total_chapters,
        completed_chapters=b.completed_chapters,
        narrator_voice_id=b.narrator_voice_id,
        speed=b.speed,
        mode=b.mode or "classic",
        tts_provider=b.tts_provider or "doubao",
        zip_url=f"/media/{b.zip_filename}" if b.zip_filename else None,
        zip_shards=zip_shards,
        total_size_kb=total_kb,
        total_duration_sec=round((b.total_duration_ms or 0) / 1000.0, 2),
        started_at=b.started_at.isoformat() if b.started_at else None,
        completed_at=b.completed_at.isoformat() if b.completed_at else None,
        created_at=b.created_at.isoformat() if b.created_at else None,
        artifacts=[
            BuildArtifactResp(
                chapter_idx=a.chapter_idx,
                title=a.title,
                status=a.status,
                audio_url=a.audio_url,
                duration_ms=a.duration_ms,
                error_msg=a.error_msg,
            )
            for a in artifacts
        ],
        failed_chapters=_parse_failed_chapters_json(b.failed_chapters_json),
        is_retry=bool(b.is_retry),
        tts_calls=int(b.tts_calls or 0),
        tts_chars=int(b.tts_chars or 0),
        meta=meta,
        quality_report=meta.quality if meta else None,
    )


def _build_to_list_item(b: Build) -> BuildListItem:
    return BuildListItem(
        build_id=b.build_id,
        status=b.status,
        total_chapters=b.total_chapters,
        completed_chapters=b.completed_chapters,
        mode=b.mode or "classic",
        tts_provider=b.tts_provider or "doubao",
        started_at=b.started_at.isoformat() if b.started_at else None,
        completed_at=b.completed_at.isoformat() if b.completed_at else None,
        created_at=b.created_at.isoformat() if b.created_at else None,
        failed_chapters=_parse_failed_chapters_json(b.failed_chapters_json),
        is_retry=bool(b.is_retry),
        tts_calls=int(b.tts_calls or 0),
        tts_chars=int(b.tts_chars or 0),
        meta=_parse_progress_meta(b),
    )


def _build_to_status_resp(b: Build, artifacts: list[BuildArtifact]) -> BuildStatusResp:
    return BuildStatusResp(
        build_id=b.build_id,
        status=b.status,
        progress_msg=b.progress_msg,
        completed_chapters=b.completed_chapters,
        total_chapters=b.total_chapters,
        mode=b.mode or "classic",
        tts_provider=b.tts_provider or "doubao",
        artifacts=[
            BuildArtifactResp(
                chapter_idx=a.chapter_idx,
                title=a.title,
                status=a.status,
                audio_url=a.audio_url,
                duration_ms=a.duration_ms,
                error_msg=a.error_msg,
            )
            for a in artifacts
        ],
        failed_chapters=_parse_failed_chapters_json(b.failed_chapters_json),
        meta=_parse_progress_meta(b),
    )


# =====================================================================
# TTS 命名空间校验（Task 4 / Task 8）
# =====================================================================

_VALID_PROVIDERS = {"doubao", "minimax"}
# 多播剧（Seed-Audio）模式已下线，合法构建模式只剩 classic
_VALID_MODES = {"classic"}
# 前缀 → 所属 TTS 厂商
_PREFIX_TO_PROVIDER: dict[str, str] = {
    "doubao": "doubao",
    "minimax": "minimax",
}


def _voice_id_provider_of(voice_id: str) -> str | None:
    """根据 voice_id 前缀推断所属 TTS 厂商；无前缀返回 None。"""
    if not voice_id:
        return None
    if ":" in voice_id:
        prefix = voice_id.split(":", 1)[0].lower()
        return _PREFIX_TO_PROVIDER.get(prefix)
    return None


def _validate_tts_namespace(
    tts_provider: str,
    mode: str,
    narrator_voice_id: str,
    voice_assignments: dict[str, str],
) -> None:
    """构建只允许当前激活厂商的官方音色。"""
    norm_mode = (mode or "classic").lower()
    if norm_mode not in _VALID_MODES:
        raise RuntimeError(f"未知 build.mode: {mode}，可选 {sorted(_VALID_MODES)}")
    norm_provider = (tts_provider or "").lower()
    if norm_provider and norm_provider not in _VALID_PROVIDERS:
        raise RuntimeError(f"未知 tts_provider: {tts_provider}，可选 {sorted(_VALID_PROVIDERS)}")
    for voice_id in [narrator_voice_id, *voice_assignments.values()]:
        if voice_id and ":" in voice_id and voice_id.split(":", 1)[0] != norm_provider:
            raise RuntimeError(f"音色 {voice_id} 不属于当前激活 TTS {norm_provider}")


# =====================================================================
# start_build + 后台 worker
# =====================================================================

# B-2：start_build 的「检查活跃 → 创建 Build → 注册 _ACTIVE_BUILDS」不是原子的。
# 两个并发请求（典型：前端双击「开始合成」）会同时通过 _RUNNING_LOCK 检查、
# 各自插入一条 queued Build；此后任何 `status in (queued, running)` 的
# `.scalar_one_or_none()` 都会抛 MultipleResultsFound → 接口 500，并留下两个
# 互相抢跑的 worker（重复 TTS 调用、章节文件互写、状态互相覆盖）。
#
# 修复：给「同一 project 的 start_build」加一把 project 粒度的进程内串行锁，
# 把整个 start_build（含首个活跃检查与末尾的 _ACTIVE_BUILDS 注册）串起来。
# 第二个并发请求会等第一个注册完成后再进入，于是走「already running」分支复用
# 同一 build。不同 project 互不阻塞；单机部署下 start_build 仅在用户点击时发生，
# 串行化开销可忽略。
_START_LOCKS: dict[str, asyncio.Lock] = {}


def _serialize_start_per_project(func):
    """B-2：按 project_id 串行化 start_build，消除并发创建重复 Build 的竞态。"""

    @functools.wraps(func)
    async def _wrapper(*args, **kwargs):
        project_id = kwargs.get("project_id")
        if project_id is None and args:
            project_id = args[0]
        lock = _START_LOCKS.get(project_id)
        if lock is None:
            # 无 await 点 → 事件循环内原子，不会重复创建
            lock = asyncio.Lock()
            _START_LOCKS[project_id] = lock
        async with lock:
            return await func(*args, **kwargs)

    return _wrapper


async def _start_build_impl(
    project_id: str,
    voice_assignments: dict[str, str],
    narrator_voice_id: str,
    speed: float = 1.0,
    *,
    default_male_voice_id: str = "",
    default_female_voice_id: str = "",
    mode: str | None = None,
    tts_provider: str | None = None,
    narrator_emotion: str = "",
    narrator_instruction: str = "",
    chapter_range: "tuple[int, int] | None" = None,
    defer: bool = False,
) -> BuildResp:
    """
    创建 Build + 每章 BuildArtifact（pending），启动后台 worker，立即返回。

    新增参数：
      - mode: None（未指定 → 回落 Project.default_build_mode，再兜底 'classic'）
              / 'classic'（逐章节分段 TTS 拼接）。多播剧（Seed-Audio）模式已下线，
              传 "multicast" 会直接抛错。
              注意：显式传 'classic' 不会被项目默认值覆盖
      - tts_provider: 'doubao' | None（None 时从 Project.default_tts_provider 读取，再兜底 settings.TTS_PROVIDER）
      - narrator_emotion / narrator_instruction: 旁白情感与风格指令（合成时透传 provider）

    合成幂等（三层去重，mode/tts_provider 已纳入 config_digest）：
      1) 内存锁 _ACTIVE_BUILDS（按 build_id 持有）：单进程内同一 project 不重复
      2) DB Build.status：若已有 running/queued 的 build，直接复用
      3) **config_digest 命中**：同一 project + 相同 narrator/speed/voice_assignments/mode/tts_provider/情感配置，
         且历史已有**成功** Build（ZIP 生成过）→ 直接返回旧 build_id，不重建。
    """
    _run_seg_cache_gc_if_needed(force=False)

    from ..core.config import get_active
    active_provider, active_model, _ = get_active("tts")
    effective_provider = active_provider or "doubao"
    if tts_provider and tts_provider.lower() != effective_provider:
        raise RuntimeError(f"设置页当前激活 TTS 为 {effective_provider}，不能启动 {tts_provider} 构建")
    if effective_provider == "minimax":
        from ..ai.providers.minimax.tts import SUPPORTED_TTS_MODELS
        if active_model not in SUPPORTED_TTS_MODELS:
            raise RuntimeError("设置页未激活有效的 MiniMax 语音模型")
    factory_voice = get_session_factory()
    async with factory_voice() as voice_session:
        voice_project = await voice_session.get(Project, project_id)
        book_category = (voice_project.book_category or "") if voice_project else ""
        if not narrator_voice_id and voice_project:
            narrator_voice_id = voice_project.default_narrator_voice_id or ""
    narrator_voice_id, default_male_voice_id, default_female_voice_id, allowed_voice_ids = (
        await _resolve_build_voice_defaults(
            effective_provider, narrator_voice_id, default_male_voice_id, default_female_voice_id,
            book_category,
        )
    )

    # mode 解析：只按「调用方是否显式指定」分流。
    #   mode is None → 未指定，回落 Project.default_build_mode（再兜底 classic）
    #   mode 有值     → 以调用方为准
    # 历史缺陷：旧判断 `if not mode or resolved_mode == "classic"` 因 mode 的默认值
    # 本身就是 "classic"（且 resolved_mode 由 `mode or "classic"` 得出）而**恒为真**，
    # 于是显式传 classic 也会被项目默认值覆盖 —— 只要某项目的 default_build_mode
    # 是已下线模式，其所有构建都会在下面直接抛错，且无接口可绕过（只能改数据库）。
    if mode is None:
        resolved_mode = "classic"
        factory_sess2 = get_session_factory()
        try:
            async with factory_sess2() as s:
                p = await s.get(Project, project_id)
                if p and p.default_build_mode:
                    resolved_mode = p.default_build_mode.lower()
        except Exception:
            pass
    else:
        resolved_mode = str(mode).strip().lower() or "classic"

    # 多播剧（Seed-Audio）模式已下线（P0-5）：Seed-Audio 多播剧端点已停止迭代。
    # 按用户要求（#4 不降级契约）：选了 multicast 就直接抛错，让用户明确知道
    # 该模式已不支持、需改用 classic，而不是静默切到 classic 后还按 classic
    # 跑（那会让用户以为多播剧仍在生效）。classic 模式同样支持多角色
    # （voice_assignments 角色分配 + narrator），功能上等价。
    if resolved_mode == "multicast":
        raise RuntimeError(
            "多播剧（Seed-Audio）模式已下线：mode=multicast 已不再支持，"
            "请改用 mode=classic；classic 模式同样支持多角色（voice_assignments）"
        )

    # 命名空间校验（不兼容直接抛 RuntimeError）
    _validate_tts_namespace(
        tts_provider=effective_provider,
        mode=resolved_mode,
        narrator_voice_id=narrator_voice_id,
        voice_assignments=voice_assignments,
    )

    # 旁白情感/语气（与 voice_assignments 同属配置快照）；角色语气不在此配置——
    # 对白语气由每句对白的 instruction（prepare 阶段按内容生成）自动决定
    narrator_emotion = (narrator_emotion or "").strip()[:32]
    narrator_instruction = (narrator_instruction or "").strip()[:512]

    async with _RUNNING_LOCK:
        if any(pid == project_id for pid in _ACTIVE_BUILDS.values()):
            logger.info(f"[build_start] project_id={project_id[:8]}... already running")
            factory = get_session_factory()
            async with factory() as s:
                stmt = select(Build).where(
                    Build.project_id == project_id
                ).order_by(Build.created_at.desc()).limit(1)
                b = (await s.execute(stmt)).scalar_one_or_none()
                # 竞态兜底：worker 提交终态与从 _ACTIVE_BUILDS 注销之间有一小段窗口，
                # 若最新 build 已是终态说明并没有真正在跑的合成 → 继续往下新建，
                # 否则会把已完成的旧 build 原样返回（调用方拿不到新 build）。
                if b and b.status not in ("success", "partial_success", "failed", "cancelled"):
                    return _build_to_resp(b)

    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        if p.status not in ("ready", "done", "partial_success"):
            raise RuntimeError("项目尚未完成识别，请先识别最新导入的源文件再合成")
        # F-4：正文以 project_chapters 为主路径（表为空时自动回落 chapters_json 快照）
        chapters = await load_chapters(session, project_id)
        if not chapters:
            raise RuntimeError("项目尚未 prepare（没有章节数据），请先执行识别")

        # Phase2：项目「部分完成」时只构建已识别（对白阶段已完成）的章节，
        # 避免把未识别章合成成整本旁白平读。dcc = dialogue_completed_chapters。
        chapters, only_chapter_idxs_for_build = _select_build_chapters(
            p.status, p.progress_json, chapters, chapter_range
        )
        if not chapters:
            raise ValueError("所选章节范围为空或不存在")
        if only_chapter_idxs_for_build:
            logger.info(
                f"[build_start] project_id={project_id[:8]}... "
                f"仅构建所选/已识别章 {len(chapters)} 章"
                + (f" range={chapter_range}" if chapter_range else "")
            )

        # 未归属对白兜底音色（见 _with_unknown_speaker_voices）。必须放在 digest 计算
        # **之前**：它改变了实际使用的音色映射，digest 不跟着变的话，用户重新合成会命中
        # 历史成功 build 的旧产物（匿名对白仍由旁白念）而完全听不出变化。
        voice_assignments = await _with_unknown_speaker_voices(
            session, project_id, voice_assignments, narrator_voice_id,
            default_male_voice_id, default_female_voice_id, allowed_voice_ids,
            book_category=(p.book_category or ""),
        )

        # A-7：把正文/对白/发音规则的内容哈希纳入 digest（放在读书 chapters 之后，
        # 需要 session 查对白与发音规则）。
        content_digest = await _calc_content_digest(session, project_id, chapters)
        digest = _calc_config_digest(
            narrator_voice_id, speed, voice_assignments,
            mode=resolved_mode, tts_provider=effective_provider,
            narrator_emotion=narrator_emotion,
            narrator_instruction=narrator_instruction,
            content_digest=content_digest,
            tts_model=_tts_model_param(),
            default_male_voice_id=default_male_voice_id,
            default_female_voice_id=default_female_voice_id,
        )

        stmt_active = select(Build).where(
            Build.project_id == project_id,
            Build.status.in_(("queued", "running")),
        )
        active = (await session.execute(stmt_active)).scalar_one_or_none()
        if active:
            now = datetime.now(UTC).replace(tzinfo=None)
            # B-4：queued / running 都要有孤儿超时兜底。
            # running 用 started_at（无则退化到 created_at）判超时；queued 没有
            # started_at，用 created_at 判定「提交后迟迟没被任何 worker 接管」。
            # 旧实现只对 running 兜底，queued 分支直接返回该 build —— 若进程在
            # 「提交 Build(queued)、注册 worker 之前」被杀，它会永远 queued，
            # 之后每次 start_build 都返回它，项目永久无法合成。
            orphan_reason: str | None = None
            if active.status == "running":
                ref = active.started_at or active.created_at
                if ref and (now - ref > timedelta(hours=settings.BUILD_RUNNING_TIMEOUT_HOURS)):
                    orphan_reason = (
                        f"running 超过 {settings.BUILD_RUNNING_TIMEOUT_HOURS}h，"
                        "判定为被 kill 的孤儿任务，已取消并起新 Build"
                    )
            elif active.created_at and (
                now - active.created_at > timedelta(minutes=settings.BUILD_QUEUED_TIMEOUT_MINUTES)
            ):
                orphan_reason = (
                    f"queued 超过 {settings.BUILD_QUEUED_TIMEOUT_MINUTES}min，"
                    "判定为未被 worker 接管的孤儿任务，已取消并起新 Build"
                )
            if orphan_reason:
                logger.warning(
                    f"[build_start] project_id={project_id[:8]}... 孤儿 build "
                    f"{active.build_id[:8]}... status={active.status} → cancelled：{orphan_reason}"
                )
                active.status = "cancelled"
                active.progress_msg = orphan_reason
                active.completed_at = now
                await session.commit()
            else:
                logger.warning(
                    f"[build_start] project_id={project_id[:8]}... "
                    f"already has active build {active.build_id[:8]}... status={active.status}"
                )
                return _build_to_resp(active)

        stmt_success = (
            select(Build)
            .where(
                Build.project_id == project_id,
                Build.status == "success",
                Build.config_digest == digest,
            )
            .order_by(Build.created_at.desc())
            .limit(1)
        )
        success_hit = (await session.execute(stmt_success)).scalar_one_or_none()
        if success_hit:
            if success_hit.zip_filename:
                expected_zip = Path(settings.AUDIO_DIR) / success_hit.zip_filename
                if expected_zip.is_file():
                    logger.info(
                        f"[build_start] project_id={project_id[:8]}... "
                        f"命中 config_digest 成功历史 build={success_hit.build_id[:8]}... "
                        f"直接复用（不重新合成）"
                    )
                    return _build_to_resp(success_hit)

        build_id = uuid.uuid4().hex
        voice_json = json.dumps(voice_assignments, ensure_ascii=False)
        b = Build(
            build_id=build_id,
            project_id=project_id,
            status="queued",
            progress_msg=f"准备合成 1/{len(chapters)} 章…",
            completed_chapters=0,
            total_chapters=len(chapters),
            narrator_voice_id=narrator_voice_id,
            default_male_voice_id=default_male_voice_id,
            default_female_voice_id=default_female_voice_id,
            tts_model_id=active_model or "",
            speed=speed,
            mode=resolved_mode,
            tts_provider=effective_provider,
            voice_assignments_json=voice_json,
            config_digest=digest,
            narrator_emotion=narrator_emotion,
            narrator_instruction=narrator_instruction,
        )
        session.add(b)
        for ch in chapters:
            session.add(BuildArtifact(
                build_id=build_id,
                chapter_idx=ch.idx,
                title=ch.title,
                status="pending",
            ))
        await session.commit()
        await session.refresh(b)
        cur_resp = _build_to_resp(b)

    if defer:
        # 只创建 Build(status=queued)+Artifacts，不启动 worker；由 task_queue 构建车道拉起。
        logger.info(
            f"[build_start] project_id={project_id[:8]}... build_id={build_id[:8]}... "
            f"defer=True（仅入队，等构建车道调度）"
        )
        return cur_resp

    await _register_active_build(build_id, project_id)

    async def _runner() -> None:
        """后台 worker：独立 session，完成后释放锁。"""
        # P1 #7：用 JobTask 跟踪 build worker 生命周期（启动恢复 / 看门狗依赖）
        from .job_tasks import register_task, HeartbeatContext, finish_task
        job_task_id: str | None = None
        try:
            job = await register_task("build", build_id, trigger="api")
            job_task_id = job.task_id
        except Exception as e:
            logger.warning(
                f"[build_worker] 注册 JobTask 失败 build_id={build_id[:8]}... "
                f"{type(e).__name__}: {e}"
            )
            job_task_id = None

        final_status = "failed"
        final_error: str | None = None
        try:
            async with HeartbeatContext(job_task_id):
                try:
                    await _run_build_inner(
                        build_id=build_id,
                        project_id=project_id,
                        voice_assignments=voice_assignments,
                        narrator_voice_id=narrator_voice_id,
                        speed=speed,
                        only_chapter_idxs=only_chapter_idxs_for_build,
                        source_build_id=None,
                    )
                    # 终态由 _run_build_inner 写 Build.status；这里尝试把对应终态同步给 JobTask
                    f1 = get_session_factory()
                    async with f1() as s1:
                        b_after = await s1.get(Build, build_id)
                        if b_after and b_after.status in ("success", "partial_success"):
                            final_status = "success"
                        elif b_after and b_after.status == "cancelled":
                            final_status = "cancelled"
                        elif b_after and b_after.status == "failed":
                            final_status = "failed"
                except Exception as e:
                    logger.error(
                        f"[build_worker] FAIL build_id={build_id[:8]}... "
                        f"{type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    final_error = f"{type(e).__name__}: {e}"
                    try:
                        f2 = get_session_factory()
                        async with f2() as s:
                            b2 = await s.get(Build, build_id)
                            if b2 and b2.status != "cancelled":
                                b2.status = "failed"
                                b2.progress_msg = f"合成失败: {type(e).__name__}: {e}"[:200]
                                b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                                await s.commit()
                            elif b2:
                                final_status = "cancelled"
                    except Exception as e2:
                        logger.error(f"[build_worker] final status write fail: {e2}")
                    if final_status != "cancelled":
                        final_status = "failed"
        except asyncio.CancelledError:
            final_status = "cancelled"
            final_error = "build worker cancelled"
            try:
                f2 = get_session_factory()
                async with f2() as s:
                    b2 = await s.get(Build, build_id)
                    if b2:
                        b2.status = "cancelled"
                        b2.progress_msg = "build worker cancelled"
                        b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                        await s.commit()
            except Exception:
                pass
            raise
        finally:
            if job_task_id:
                try:
                    await finish_task(
                        job_task_id, status=final_status, error_msg=final_error,
                    )
                except Exception as e:
                    logger.warning(
                        f"[build_worker] 写 JobTask 终态失败 task_id={job_task_id}: {e}"
                    )
            await _unregister_active_build(build_id, project_id)

    asyncio.create_task(_runner(), name=f"build_{build_id[:8]}")
    logger.info(
        f"[build_start] launched worker build_id={build_id[:8]}... "
        f"project_id={project_id[:8]}... chapters={len(chapters)}"
    )
    return cur_resp


# B-2：对外暴露的 start_build 是「按 project 串行化」的包装版本。
start_build = _serialize_start_per_project(_start_build_impl)


async def cancel_build(project_id: str, build_id: str, reason: str | None = None) -> BuildResp:
    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            raise ValueError(f"Build 不存在: {build_id}")
        if b.project_id != project_id:
            raise ValueError(f"Build 不属于项目 {project_id}")
        if b.status in ("success", "partial_success", "failed", "cancelled"):
            raise ValueError(f"Build 已是终态 status={b.status}，无法取消")
        b.status = "cancelled"
        msg = f"已被手动取消"
        if reason:
            msg += f": {reason}"
        b.progress_msg = msg[:256]
        b.completed_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()
        await session.refresh(b)

    # 不主动抢 _RUNNING_LOCK：worker 会在下一轮循环看到 status='cancelled'
    # 后自然退出并 finally 释放自己的 build_id 锁；这样即便 cancel 紧跟着
    # retry（生成新的 build_id），两条锁也不会互相覆盖。
    # 但为了让 _ensure_project_not_running 立即可见"该 project 已没有 active build"，
    # 这里只在锁存在时按 build_id 精准释放一次；不存在则说明 worker 已自然退出。
    async with _RUNNING_LOCK:
        cur = _ACTIVE_BUILDS.get(build_id)
        if cur == project_id:
            _ACTIVE_BUILDS.pop(build_id, None)

    return _build_to_resp(b)


def _is_worker_active(build_id: str) -> bool:
    return build_id in _ACTIVE_BUILDS


def is_build_running_any() -> bool:
    """是否有任意构建 worker 正在跑（构建任务队列用）。"""
    return bool(_ACTIVE_BUILDS)


async def _launch_build_worker(
    build_id: str, project_id: str, voice_assignments: dict[str, str],
    narrator_voice_id: str, speed: float = 1.0, trigger: str = "resume",
) -> None:
    """为「已存在、处于 paused/queued」的 Build 重新拉起 worker（断点续跑：done 章会跳过）。"""
    await _register_active_build(build_id, project_id)
    from .job_tasks import register_task, HeartbeatContext, finish_task

    async def _runner() -> None:
        job_task_id: str | None = None
        try:
            job = await register_task("build", build_id, trigger=trigger)
            job_task_id = job.task_id
        except Exception as e:
            logger.warning(f"[build_worker] 注册 JobTask 失败 build_id={build_id[:8]}... {e}")
        job_final = "failed"
        final_error: str | None = None
        try:
            async with HeartbeatContext(job_task_id):
                await _run_build_inner(
                    build_id=build_id, project_id=project_id,
                    voice_assignments=voice_assignments,
                    narrator_voice_id=narrator_voice_id, speed=speed,
                    only_chapter_idxs=None, source_build_id=None,
                )
                f1 = get_session_factory()
                async with f1() as s1:
                    ba = await s1.get(Build, build_id)
                    if ba and ba.status in ("success", "partial_success"):
                        job_final = "success"
                    elif ba and ba.status in ("cancelled", "paused"):
                        job_final = "cancelled"
        except asyncio.CancelledError:
            job_final = "cancelled"
            raise
        except Exception as e:
            final_error = f"{type(e).__name__}: {e}"
            job_final = "failed"
            try:
                f2 = get_session_factory()
                async with f2() as s:
                    b2 = await s.get(Build, build_id)
                    if b2 and b2.status not in ("cancelled", "paused"):
                        b2.status = "failed"
                        b2.progress_msg = f"合成失败: {type(e).__name__}: {e}"[:200]
                        b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                        await s.commit()
            except Exception:
                pass
        finally:
            if job_task_id:
                try:
                    await finish_task(job_task_id, status=job_final, error_msg=final_error)
                except Exception:
                    pass
            await _unregister_active_build(build_id, project_id)

    asyncio.create_task(_runner(), name=f"build_{build_id[:8]}_{trigger}")


async def pause_build(project_id: str, build_id: str, reason: str | None = None) -> BuildResp:
    """暂停构建：worker 会在**当前章完成后的章边界**停下（不丢当前章），保留断点。
    重新继续用 resume_build（同 build 断点续跑，done 章会跳过）。"""
    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            raise ValueError(f"Build 不存在: {build_id}")
        if b.project_id != project_id:
            raise ValueError(f"Build 不属于项目 {project_id}")
        if b.status not in ("queued", "running"):
            raise ValueError(f"当前状态 {b.status} 不能暂停")
        b.status = "paused"
        b.progress_msg = "已暂停（当前章完成后停止；可继续，从断点续跑）"[:200]
        await session.commit()
        await session.refresh(b)
        resp = _build_to_resp(b)
    logger.info(f"[build_pause] project_id={project_id[:8]}... build_id={build_id[:8]}... 已请求暂停")
    return resp


async def resume_build(project_id: str, build_id: str) -> BuildResp:
    """继续已暂停的构建（同 build 断点续跑）。"""
    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            raise ValueError(f"Build 不存在: {build_id}")
        if b.project_id != project_id:
            raise ValueError(f"Build 不属于项目 {project_id}")
        if b.status != "paused":
            raise ValueError(f"当前状态 {b.status} 不能继续（仅 paused 可继续）")
        if _is_worker_active(build_id):
            raise ValueError("旧 worker 仍在收尾当前章，请稍后再点继续")
        voice_assignments = json.loads(b.voice_assignments_json or "{}")
        narrator_voice_id = b.narrator_voice_id or ""
        speed = float(b.speed or 1.0)
        b.status = "queued"
        b.progress_msg = "继续合成（断点续跑）…"
        await session.commit()
        await session.refresh(b)
        resp = _build_to_resp(b)
    _launch_build_worker(
        build_id, project_id, voice_assignments, narrator_voice_id, speed, trigger="resume"
    )
    logger.info(f"[build_resume] project_id={project_id[:8]}... build_id={build_id[:8]}... 已继续")
    return resp


async def retry_failed_build(
    source_build_id: str,
    force_restart_failed_only: bool = True,
    chapters: list[int] | None = None,
) -> BuildResp:
    """重试失败章 / 重跑指定章。

    - chapters=None（默认）：只重跑源 build 的失败章（原行为）。
    - chapters=[idx...]（H-5）：指定章（0-based chapter_idx）**并入**重合成集合
      —— 用于质检可疑章 / 用户手动指定的章；其余章按 B-5 硬链接复用原音频。
    """
    factory = get_session_factory()
    async with factory() as session:
        source_build = await session.get(Build, source_build_id)
        if not source_build:
            raise ValueError(f"Build 不存在: {source_build_id}")
        project_id = source_build.project_id

        from ..core.config import get_active
        active_provider = get_active("tts")[0] or "doubao"
        if source_build.tts_provider != active_provider:
            raise RuntimeError(f"此 Build 使用 {source_build.tts_provider}，请激活该 TTS 后重试")

        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        # F-4：正文以 project_chapters 为主路径（表为空时自动回落 chapters_json 快照）
        chapters_all = await load_chapters(session, project_id)
        if not chapters_all:
            raise RuntimeError("项目尚未 prepare（没有章节数据），请先执行识别")

        narrator_voice_id = source_build.narrator_voice_id
        narrator_voice_id, male_default, female_default, allowed_voice_ids = (
            await _resolve_build_voice_defaults(
                active_provider, narrator_voice_id,
                source_build.default_male_voice_id or "",
                source_build.default_female_voice_id or "",
            )
        )
        speed = source_build.speed
        try:
            voice_assignments = json.loads(source_build.voice_assignments_json or "{}")
        except Exception:
            voice_assignments = {}
        # 未归属对白兜底音色：新建 build 时已写进快照，但**本次改动之前**生成的
        # source_build 快照里没有 → 这里补一次，否则「重试失败章」出来的匿名对白
        # 仍会是旁白音色。
        voice_assignments = await _with_unknown_speaker_voices(
            session, project_id, voice_assignments, narrator_voice_id,
            male_default, female_default, allowed_voice_ids,
        )

        failed_ch_idxs: list[int] = []
        fc = _parse_failed_chapters_json(source_build.failed_chapters_json)
        if fc:
            failed_ch_idxs = list(fc)
        else:
            stmt_failed = select(BuildArtifact.chapter_idx).where(
                BuildArtifact.build_id == source_build_id,
                BuildArtifact.status == "failed",
            )
            failed_ch_idxs = sorted(list((await session.execute(stmt_failed)).scalars().all()))

        # H-5：显式指定章并入重合成集合（0-based chapter_idx，与 artifacts 对齐）
        if chapters:
            total_n = len(chapters_all)
            explicit = sorted({int(c) for c in chapters})
            bad = [c for c in explicit if not (0 <= c < total_n)]
            if bad:
                raise ValueError(
                    f"chapter_idx 越界: {bad}（有效范围 0~{total_n - 1}）"
                )
            failed_ch_idxs = sorted(set(failed_ch_idxs) | set(explicit))

        if not failed_ch_idxs:
            # 失败 Build 的未完成章节可补跑；若所有章已完成，则仅重新打包。
            art_states = list((await session.execute(select(
                BuildArtifact.chapter_idx, BuildArtifact.status,
            ).where(BuildArtifact.build_id == source_build_id))).all())
            if source_build.status != "failed" or len(art_states) != len(chapters_all):
                raise ValueError("没有失败章可重试")
            failed_ch_idxs = sorted(idx for idx, status in art_states if status != "done")

        # 局部别名：下方建 BuildArtifact 循环沿用原变量名
        chapters = chapters_all

        async with _RUNNING_LOCK:
            if any(pid == project_id for pid in _ACTIVE_BUILDS.values()):
                logger.info(f"[retry_build] project_id={project_id[:8]}... already running, returning last build")
                stmt_last = select(Build).where(
                    Build.project_id == project_id
                ).order_by(Build.created_at.desc()).limit(1)
                last = (await session.execute(stmt_last)).scalar_one_or_none()
                # 竞态兜底：worker 提交终态与从 _ACTIVE_BUILDS 注销之间有窗口，
                # 若最新 build 已是终态则不应原样返回（否则重试会拿到源 build 本身），
                # 继续往下创建新的重试 build。
                if last and last.status not in ("success", "partial_success", "failed", "cancelled"):
                    return _build_to_resp(last)

        stmt_active = select(Build).where(
            Build.project_id == project_id,
            Build.status.in_(("queued", "running")),
        )
        active = (await session.execute(stmt_active)).scalar_one_or_none()
        if active:
            logger.warning(
                f"[retry_build] project_id={project_id[:8]}... "
                f"already has active build {active.build_id[:8]}... status={active.status}"
            )
            return _build_to_resp(active)

        source_art_stmt = select(BuildArtifact).where(
            BuildArtifact.build_id == source_build_id
        ).order_by(BuildArtifact.chapter_idx)
        source_arts = list((await session.execute(source_art_stmt)).scalars().all())
        source_art_by_idx: dict[int, BuildArtifact] = {a.chapter_idx: a for a in source_arts}

        audio_dir = Path(settings.AUDIO_DIR)
        new_build_id = uuid.uuid4().hex
        new_voice_json = json.dumps(voice_assignments, ensure_ascii=False)
        new_b = Build(
            build_id=new_build_id,
            project_id=project_id,
            status="queued",
            progress_msg=(f"重试 Build {source_build_id[:8]}…，重新打包已完成章节"
                          if not failed_ch_idxs else
                          f"重试 Build {source_build_id[:8]}…，准备合成 {len(failed_ch_idxs)} 章"),
            completed_chapters=0,
            total_chapters=len(chapters),
            narrator_voice_id=narrator_voice_id,
            default_male_voice_id=male_default,
            default_female_voice_id=female_default,
            tts_model_id=source_build.tts_model_id,
            speed=speed,
            voice_assignments_json=new_voice_json,
            # 重试必须继承源 Build 的合成配置：否则豆包 Build 重试会
            # 静默退化为默认厂商，违反"不降级"契约
            mode=(source_build.mode or "classic"),
            tts_provider=(source_build.tts_provider or "doubao"),
            config_digest=source_build.config_digest,
            is_retry=True,
            # 情感/语气配置同样继承快照（保证 digest 一致 + 合成结果一致）
            narrator_emotion=(source_build.narrator_emotion or ""),
            narrator_instruction=(source_build.narrator_instruction or ""),
        )
        session.add(new_b)

        new_completed = 0
        remote_cleanup_mode = get_storage().archives_remotely and cleanup_local_enabled()
        for ch in chapters:
            src_art = source_art_by_idx.get(ch.idx)
            if ch.idx not in failed_ch_idxs and src_art and src_art.status == "done" and src_art.audio_filename:
                expected_mp3 = audio_dir / src_art.audio_filename
                source_was_local = expected_mp3.is_file()
                # G-5：源 build 的本地副本可能已被 STORAGE_CLEANUP_LOCAL 清理 →
                # 先从对象存储回源，再走下面「另存为自身命名」的既有逻辑。
                # 回源失败（对象存储不可用/无此对象）则跳过该章，让它照常重新合成。
                if not expected_mp3.is_file():
                    await _restore_from_object_storage(
                        project_id, source_build_id, src_art.audio_filename, expected_mp3
                    )
                # 旧版静音帧误标为双声道。重试失败章时若直接复制成功章，
                # 新 Build 仍会带着无法在浏览器播放的音频；段缓存可复用，无需重调 TTS。
                if expected_mp3.is_file() and source_build.tts_provider == "minimax":
                    modes = mp3_channel_modes(expected_mp3.read_bytes())
                    if modes != {3}:
                        if remote_cleanup_mode and not source_was_local:
                            expected_mp3.unlink(missing_ok=True)
                        failed_ch_idxs = sorted(set(failed_ch_idxs) | {ch.idx})
                        logger.info(
                            "[retry_build] ch %d 声道模式=%s，重建以修复旧版 MP3",
                            ch.idx + 1, sorted(modes),
                        )
                        session.add(BuildArtifact(
                            build_id=new_build_id, chapter_idx=ch.idx,
                            title=ch.title, status="pending",
                        ))
                        continue
                # B-5：不再直接复用 source build 的 audio_filename（两个 build 共享
                # 同一文件名 → delete_build 按 audio_filename 无条件 unlink，删任一方
                # 都会连带删掉另一方仍在引用的章节 MP3 / 时间轴 sidecar）。改为把源
                # 文件以硬链接"另存"为新 build 自己命名的文件（同盘零拷贝；异常时退化
                # 为复制），并同步另存时间轴 sidecar，使新 build 的下载/字幕自洽。
                new_fname = _audio_filename(new_build_id, ch.idx, failed=False)
                if _link_or_copy(expected_mp3, audio_dir / new_fname):
                    if remote_cleanup_mode:
                        copied = await _archive_file(
                            media_key(project_id, new_build_id, new_fname),
                            audio_dir / new_fname, "audio/mpeg",
                        )
                        if not copied:
                            (audio_dir / new_fname).unlink(missing_ok=True)
                            if not source_was_local:
                                expected_mp3.unlink(missing_ok=True)
                            raise _RemoteArchiveError(
                                f"重试构建复用第 {ch.idx+1} 章上传对象存储失败"
                            )
                    _link_or_copy(
                        audio_dir / _timings_filename_of_audio(src_art.audio_filename),
                        audio_dir / _timings_filename_of_audio(new_fname),
                    )
                    if remote_cleanup_mode:
                        (audio_dir / new_fname).unlink(missing_ok=True)
                        if not source_was_local:
                            expected_mp3.unlink(missing_ok=True)
                    session.add(BuildArtifact(
                        build_id=new_build_id,
                        chapter_idx=ch.idx,
                        title=ch.title,
                        status="done",
                        audio_filename=new_fname,
                        audio_url=f"/media/{new_fname}",
                        duration_ms=src_art.duration_ms,
                        error_msg=None,
                    ))
                    new_completed += 1
                    continue
                if remote_cleanup_mode and not source_was_local:
                    expected_mp3.unlink(missing_ok=True)
            # 文件丢失或不可复用时必须加入实际合成集合，避免 pending 永远被跳过。
            failed_ch_idxs = sorted(set(failed_ch_idxs) | {ch.idx})
            session.add(BuildArtifact(
                build_id=new_build_id,
                chapter_idx=ch.idx,
                title=ch.title,
                status="pending",
            ))

        new_b.completed_chapters = new_completed
        new_b.failed_chapters_json = json.dumps(failed_ch_idxs)
        new_b.progress_msg = (f"重试 Build {source_build_id[:8]}…，重新打包已完成章节"
                              if not failed_ch_idxs else
                              f"重试 Build {source_build_id[:8]}…，准备合成 {len(failed_ch_idxs)} 章")
        await session.commit()
        await session.refresh(new_b)
        cur_resp = _build_to_resp(new_b)

    await _register_active_build(new_build_id, project_id)

    async def _runner() -> None:
        # P1 #7：retry 路径同样注册 JobTask
        from .job_tasks import register_task, HeartbeatContext, finish_task
        job_task_id: str | None = None
        try:
            job = await register_task("build", new_build_id, trigger="retry")
            job_task_id = job.task_id
        except Exception as e:
            logger.warning(
                f"[retry_worker] 注册 JobTask 失败 build_id={new_build_id[:8]}... "
                f"{type(e).__name__}: {e}"
            )
            job_task_id = None

        final_status = "failed"
        final_error: str | None = None
        try:
            async with HeartbeatContext(job_task_id):
                try:
                    await _run_build_inner(
                        build_id=new_build_id,
                        project_id=project_id,
                        voice_assignments=voice_assignments,
                        narrator_voice_id=narrator_voice_id,
                        speed=speed,
                        only_chapter_idxs=failed_ch_idxs,
                        source_build_id=source_build_id,
                    )
                    f1 = get_session_factory()
                    async with f1() as s1:
                        b_after = await s1.get(Build, new_build_id)
                        if b_after and b_after.status in ("success", "partial_success"):
                            final_status = "success"
                        elif b_after and b_after.status == "cancelled":
                            final_status = "cancelled"
                        elif b_after and b_after.status == "failed":
                            final_status = "failed"
                except Exception as e:
                    logger.error(
                        f"[retry_worker] FAIL build_id={new_build_id[:8]}... "
                        f"{type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    final_error = f"{type(e).__name__}: {e}"
                    try:
                        f2 = get_session_factory()
                        async with f2() as s:
                            b2 = await s.get(Build, new_build_id)
                            if b2 and b2.status != "cancelled":
                                b2.status = "failed"
                                b2.progress_msg = f"合成失败: {type(e).__name__}: {e}"[:200]
                                b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                                await s.commit()
                            elif b2:
                                final_status = "cancelled"
                    except Exception as e2:
                        logger.error(f"[retry_worker] final status write fail: {e2}")
                    if final_status != "cancelled":
                        final_status = "failed"
        except asyncio.CancelledError:
            final_status = "cancelled"
            final_error = "retry worker cancelled"
            try:
                f2 = get_session_factory()
                async with f2() as s:
                    b2 = await s.get(Build, new_build_id)
                    if b2:
                        b2.status = "cancelled"
                        b2.progress_msg = "retry worker cancelled"
                        b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                        await s.commit()
            except Exception:
                pass
            raise
        finally:
            if job_task_id:
                try:
                    await finish_task(
                        job_task_id, status=final_status, error_msg=final_error,
                    )
                except Exception as e:
                    logger.warning(
                        f"[retry_worker] 写 JobTask 终态失败 task_id={job_task_id}: {e}"
                    )
            await _unregister_active_build(new_build_id, project_id)

    asyncio.create_task(_runner(), name=f"retry_{new_build_id[:8]}")
    logger.info(
        f"[retry_build] launched worker build_id={new_build_id[:8]}... "
        f"project_id={project_id[:8]}... retry_chapters={len(failed_ch_idxs)}"
    )
    return cur_resp


def _write_chapter_timings(
    build_id: str,
    ch_idx: int,
    segs: list[_Segment],
    dur_list: list[int],
    *,
    seg_text_override: dict[int, str] | None = None,
) -> list[dict] | None:
    """写章节时间轴 sidecar JSON（SRT/LRC 生成数据源）。

    dur_list 为每段真实合成时长，start_ms 顺序累加。
    sidecar 与章节 MP3 同目录同名（_timings.json 后缀），写失败仅告警不影响合成。
    """
    override = seg_text_override or {}
    try:
        entries: list[dict] = []
        cursor_ms = 0
        for i, s in enumerate(segs):
            dur_ms = int(dur_list[i] or 0) if i < len(dur_list) else 0
            entries.append({
                "kind": s.kind,
                "speaker": s.speaker or "",
                "text": override.get(i) or s.text or "",
                "start_ms": cursor_ms,
                "dur_ms": dur_ms,
            })
            cursor_ms += dur_ms

        sidecar = Path(settings.AUDIO_DIR) / _timings_filename(build_id, ch_idx)
        tmp = str(sidecar) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            # estimated 恒为 False：classic 逐段合成，时长均为真实值（保留字段兼容读取方）
            json.dump(
                {"version": 1, "estimated": False, "segs": entries},
                f, ensure_ascii=False,
            )
        os.replace(tmp, sidecar)
        return entries
    except Exception as e:
        logger.warning(
            f"[build_worker] 写章节时间轴失败 build_id={build_id[:8]}... ch={ch_idx}: "
            f"{type(e).__name__}: {e}"
        )
        return None


class _BuildCancelledWhileWaiting(Exception):
    """用户在 MiniMax 限额等待期间取消构建。"""


class _MiniMaxQuotaWaitExceeded(RuntimeError):
    """持续限流超过构建允许的最长等待时间。"""


class _RemoteArchiveError(RuntimeError):
    """对象存储归档失败，不能将本地临时文件当作已交付产物。"""


async def _gather_cancel_on_error(coroutines: list) -> list:
    """段级合成任一失败时停止其余请求，等待任务清理完毕后再重试。"""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _wait_for_minimax_quota(
    build_id: str, chapter_number: int, total: int, attempt: int,
    retry_after: float | None, started_at: float,
) -> bool:
    """等待下一次额度探测，并在等待期间检查用户取消；返回 False 表示已取消。"""
    factory = get_session_factory()
    async with factory() as s:
        b = await s.get(Build, build_id)
        if not b or b.status == "cancelled":
            return False
    max_wait = max(0, int(settings.MINIMAX_TTS_QUOTA_WAIT_MAX_SECONDS))
    remaining = max_wait - (_time.monotonic() - started_at)
    if remaining <= 0:
        raise _MiniMaxQuotaWaitExceeded(
            f"MiniMax TTS 持续限流等待已达 {max_wait} 秒；"
            "本次构建已停止，请检查账号额度后重试失败章节"
        )
    probe_interval = max(65.0, float(settings.MINIMAX_TTS_QUOTA_RETRY_SECONDS))
    delay = min(remaining, max(65.0, retry_after) if retry_after is not None else probe_interval)
    async with factory() as s:
        b = await s.get(Build, build_id)
        if not b or b.status == "cancelled":
            return False
        b.progress_msg = (
            f"MiniMax TTS 限额等待：第 {chapter_number}/{total} 章，"
            f"约 {int(delay)} 秒后第 {attempt} 次探测；可取消构建"
        )
        await s.commit()
    logger.warning(
        "[build_worker] MiniMax TTS 限额等待 build_id=%s ch=%d/%d attempt=%d delay=%.0fs",
        build_id[:8], chapter_number, total, attempt, delay,
    )
    deadline = _time.monotonic() + delay
    while True:
        async with factory() as s:
            b = await s.get(Build, build_id)
            if not b or b.status == "cancelled":
                return False
        left = deadline - _time.monotonic()
        if left <= 0:
            return True
        await asyncio.sleep(min(10.0, left))


async def _run_build_inner(
    build_id: str,
    project_id: str,
    voice_assignments: dict[str, str],
    narrator_voice_id: str,
    speed: float = 1.0,
    only_chapter_idxs: list[int] | None = None,
    source_build_id: str | None = None,
) -> None:
    """
    后台合成 worker（独立 session）。
    - 每章独立合成 → BuildArtifact 更新
    - 失败章写 1s 占位静音 MP3
    - 最后生成 ZIP，Build status → success/partial_success/failed/cancelled
    """
    t0 = _time.perf_counter()
    logger.info(
        f"[build_worker] START build_id={build_id[:8]}... "
        f"project_id={project_id[:8]}... narrator={narrator_voice_id} "
        f"voices={len(voice_assignments)} speed={speed}"
        + (f" only_chapters={only_chapter_idxs}" if only_chapter_idxs else "")
    )

    factory = get_session_factory()
    only_set: set[int] | None = (set(only_chapter_idxs)
                                 if only_chapter_idxs is not None else None)

    source_art_by_idx: dict[int, BuildArtifact] = {}
    if source_build_id:
        async with factory() as s:
            stmt_src = select(BuildArtifact).where(
                BuildArtifact.build_id == source_build_id
            )
            src_arts = list((await s.execute(stmt_src)).scalars().all())
            source_art_by_idx = {a.chapter_idx: a for a in src_arts}

    async with factory() as s:
        p = await s.get(Project, project_id)
        if not p:
            raise RuntimeError(f"项目不存在: {project_id}")
        chapters = await load_chapters(s, project_id)
        total = len(chapters)
        job_title: str | None = p.book_title or p.source_filename or None
        stmt_d = select(ProjectDialogue).where(ProjectDialogue.project_id == project_id)
        all_dialogues_rows = list((await s.execute(stmt_d)).scalars().all())
        # 发音规则
        stmt_r = select(ProjectPronunciationRule).where(
            ProjectPronunciationRule.project_id == project_id
        )
        rules_rows = list((await s.execute(stmt_r)).scalars().all())
        pronunciation_rules: list[_PronunciationRule] = [
            _PronunciationRule.model_validate(r, from_attributes=True) for r in rules_rows
        ]
        if pronunciation_rules:
            logger.info(
                f"[build_worker] 加载 {len(pronunciation_rules)} 条发音规则"
            )
        # 角色表 → speaker_name → character_id 映射
        stmt_c = select(ProjectCharacter).where(ProjectCharacter.project_id == project_id)
        char_rows = list((await s.execute(stmt_c)).scalars().all())
        speaker_to_char_id: dict[str, int] = {
            c.name: c.id for c in char_rows if c.name
        }
        gender_by_speaker: dict[str, str] = {
            c.name: str(c.gender or "").lower() for c in char_rows if c.name
        }


    dialogues_by_chapter: dict[int, list[ProjectDialogue]] = {}
    for d in all_dialogues_rows:
        dialogues_by_chapter.setdefault(d.chapter_idx, []).append(d)
    for lst in dialogues_by_chapter.values():
        lst.sort(key=lambda x: x.anchor_start)

    # H-4：结构化进度元数据（提前初始化 —— 启动更新时就要写初始 meta）。
    # - recent_synth_ts：最近 50 章「真实合成」的完成时刻（复用/跳过/失败不 append，
    #   否则 retry 大量复用时速率虚高、ETA 剧烈抖动）。
    # - processed / processed_target：目标口径的处理进度（retry 时只算 only_set
    #   内的章；全量时为全书章数）。remaining = target - processed。
    recent_synth_ts: deque[float] = deque(maxlen=50)
    processed_target = len(only_set) if only_set is not None else total
    processed = 0

    async with factory() as s:
        b = await s.get(Build, build_id)
        if not b:
            raise RuntimeError(f"Build 不存在: {build_id}")
        build_mode = (b.mode or "classic").lower()
        tts_provider_label = b.tts_provider or "doubao"
        tts_model_snapshot = b.tts_model_id or ""
        default_male_snapshot = b.default_male_voice_id or narrator_voice_id
        default_female_snapshot = b.default_female_voice_id or default_male_snapshot
        if tts_provider_label == "minimax":
            from ..ai.providers.minimax.tts import BUILD_TTS_MODEL
            BUILD_TTS_MODEL.set(tts_model_snapshot)
        # 情感/语气配置快照（build 启动时写入，这里只读快照）
        narrator_emotion = (b.narrator_emotion or "").strip()
        narrator_instruction = (b.narrator_instruction or "").strip()
        # 条件状态迁移 queued/running → running：
        # worker 启动与用户 cancel 存在竞态（cancel 可能已写终态），
        # 终态一律不复活，worker 直接退出（否则被取消的 build 会被
        # 迟到的 running 覆盖，后续 start_build 又误判"已有活跃 build"）。
        # H-4：启动即写入初始 meta（phase=synthesizing / remaining=target），
        # 前端从第一章就能显示「合成中」，不必等第一章完成。
        # H-13：synthesizing 阶段起点（epoch ms）—— 前端实时算「已用时」。
        _h13_synth_t0_ms = int(_time.time() * 1000)
        from sqlalchemy import update as _sa_update
        res = await s.execute(
            _sa_update(Build)
            .where(
                Build.build_id == build_id,
                Build.status.in_(("queued", "running")),
            )
            .values(
                status="running",
                started_at=datetime.now(UTC).replace(tzinfo=None),
                progress_msg=f"开始合成 1/{total} 章…",
                progress_meta_json=_h4_progress_meta_json(
                    phase="synthesizing",
                    processed=0,
                    target_total=processed_target,
                    recent_ts=recent_synth_ts,
                    phase_started_ms=_h13_synth_t0_ms,
                ),
            )
        )
        await s.commit()
        if (res.rowcount or 0) == 0:
            logger.warning(
                f"[build_worker] build_id={build_id[:8]}... 启动时已是终态 "
                f"status={b.status}（已取消/失败），不复活，worker 直接退出"
            )
            return

    logger.info(
        f"[build_worker] build_id={build_id[:8]}... total_chapters={total} "
        f"mode={build_mode} tts_provider={tts_provider_label} "
        f"narrator_emo={narrator_emotion!r}"
    )

    from ..ai.factory import get_tts_sem
    build_tts = get_tts(tts_provider_label)
    sem = get_tts_sem()
    audio_dir = Path(settings.AUDIO_DIR)
    audio_dir.mkdir(parents=True, exist_ok=True)
    remote_cleanup_mode = get_storage().archives_remotely and cleanup_local_enabled()

    chapter_outputs: list[tuple[str | None, int | None]] = [(None, None)] * total
    chapter_sizes: list[int | None] = [None] * total
    # G-3/G-5：已成功归档到对象存储的产物名 → 打包完成后据此清理本地副本
    archived_files: set[str] = set()
    completed = 0
    failed_count = 0
    chapter_ok_flag: dict[int, bool] = {}
    # TTS 用量计数（真实供应商调用；缓存命中不计 calls）
    tts_calls_used = 0
    tts_chars_used = 0

    for ch_idx, ch in enumerate(chapters):
        stop_status = None
        async with factory() as s:
            b_check = await s.get(Build, build_id)
            if b_check and b_check.status in ("cancelled", "paused"):
                stop_status = b_check.status
        if stop_status:
            async with factory() as s:
                b2 = await s.get(Build, build_id)
                if b2 and b2.status == stop_status:
                    b2.completed_chapters = completed
                    if stop_status == "cancelled":
                        b2.progress_msg = f"已取消：已完成 {completed}/{total} 章"
                        b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                    else:
                        # 暂停：不改状态、不写 completed_at，保留断点可继续
                        b2.progress_msg = f"已暂停：已完成 {completed}/{total} 章（继续时从断点续跑）"
                    await s.commit()
            if stop_status == "cancelled":
                logger.warning(
                    f"[build_worker] build_id={build_id[:8]}... "
                    f"检测到 cancelled 标志，停止合成 at ch {ch_idx+1}/{total}"
                )
            else:
                logger.info(
                    f"[build_worker] build_id={build_id[:8]}... "
                    f"检测到 paused 标志，已暂停 at ch {ch_idx+1}/{total}（完成 {completed}）"
                )
            break

        ch_t0 = _time.perf_counter()

        if only_set is not None and ch.idx not in only_set:
            src_art = source_art_by_idx.get(ch.idx)
            ch_ok_path: Path | None = None
            ch_ok_duration_ms: int | None = None
            if remote_cleanup_mode:
                async with factory() as s:
                    own_art = (await s.execute(select(BuildArtifact).where(
                        BuildArtifact.build_id == build_id,
                        BuildArtifact.chapter_idx == ch_idx,
                    ))).scalar_one_or_none()
                    if own_art and own_art.status == "done" and own_art.audio_filename:
                        ch_ok_path = audio_dir / own_art.audio_filename
                        ch_ok_duration_ms = own_art.duration_ms
            if ch_ok_path is None and src_art and src_art.status == "done" and src_art.audio_filename:
                p_src = audio_dir / src_art.audio_filename
                if p_src.is_file():
                    ch_ok_path = p_src
                    ch_ok_duration_ms = src_art.duration_ms
            if ch_ok_path is None and src_art and src_art.audio_filename:
                p_src = audio_dir / src_art.audio_filename
                if p_src.is_file():
                    ch_ok_path = p_src
            if ch_ok_path is None:
                p_normal = audio_dir / _audio_filename(build_id, ch_idx, failed=False)
                if p_normal.is_file():
                    ch_ok_path = p_normal

            if ch_ok_path is not None:
                if ch_ok_path.is_file():
                    mp3_bytes = ch_ok_path.read_bytes()
                    ch_ok_duration_ms = mp3_duration_ms(mp3_bytes) or int(ch_ok_duration_ms or 0)
                    chapter_sizes[ch_idx] = len(mp3_bytes)
                chapter_outputs[ch_idx] = (str(ch_ok_path), ch_ok_duration_ms)
                completed += 1
                chapter_ok_flag[ch_idx] = True
                async with factory() as s:
                    stmt_art = select(BuildArtifact).where(
                        BuildArtifact.build_id == build_id,
                        BuildArtifact.chapter_idx == ch_idx,
                    )
                    art = (await s.execute(stmt_art)).scalar_one_or_none()
                    if art:
                        if art.status != "done":
                            art.status = "done"
                            art.audio_filename = ch_ok_path.name
                            art.audio_url = f"/media/{ch_ok_path.name}"
                            art.error_msg = None
                        art.duration_ms = ch_ok_duration_ms
                        await s.commit()
                    b = await s.get(Build, build_id)
                    if b:
                        b.completed_chapters = completed
                        # H-4：复用章不进 recent_synth_ts（不是真实合成，速率不虚高）；
                        # 也不是目标章（only_set 外），processed 不变。
                        b.progress_meta_json = _h4_progress_meta_json(
                            phase="synthesizing",
                            processed=processed,
                            target_total=processed_target,
                            recent_ts=recent_synth_ts,
                            phase_started_ms=_h13_synth_t0_ms,
                        )
                        await s.commit()
                logger.info(
                    f"[build_worker] build_id={build_id[:8]}... "
                    f"ch {ch_idx+1}/{total} 从 source_build 复用 → skip"
                )
                continue
            else:
                chapter_outputs[ch_idx] = (None, None)
                chapter_ok_flag[ch_idx] = True
                continue

        skip_this_chapter = False
        ch_ok_path = None
        ch_ok_duration_ms = None
        async with factory() as s:
            stmt_art = select(BuildArtifact).where(
                BuildArtifact.build_id == build_id,
                BuildArtifact.chapter_idx == ch_idx,
            )
            art = (await s.execute(stmt_art)).scalar_one_or_none()

            if art and art.status == "done" and art.audio_filename:
                p = audio_dir / art.audio_filename
                if p.is_file() or remote_cleanup_mode:
                    ch_ok_path = p
                    ch_ok_duration_ms = art.duration_ms
            if ch_ok_path is None:
                p_normal = audio_dir / _audio_filename(build_id, ch_idx, failed=False)
                if p_normal.is_file():
                    ch_ok_path = p_normal
                    ch_ok_duration_ms = None
                    if art is not None:
                        art.status = "done"
                        art.audio_filename = p_normal.name
                        art.audio_url = f"/media/{p_normal.name}"
                        art.error_msg = None

            if ch_ok_path is not None:
                if ch_ok_path.is_file():
                    mp3_bytes = ch_ok_path.read_bytes()
                    ch_ok_duration_ms = mp3_duration_ms(mp3_bytes) or int(ch_ok_duration_ms or 0)
                    chapter_sizes[ch_idx] = len(mp3_bytes)
                chapter_outputs[ch_idx] = (str(ch_ok_path), ch_ok_duration_ms)
                completed += 1
                chapter_ok_flag[ch_idx] = True
                skip_this_chapter = True
                if art is not None and (art in s.dirty or art.duration_ms != ch_ok_duration_ms):
                    art.duration_ms = ch_ok_duration_ms
                    await s.commit()
                logger.info(
                    f"[build_worker] build_id={build_id[:8]}... "
                    f"ch {ch_idx+1}/{total} 已完成 → skip (MP3={ch_ok_path.name})"
                )
        if skip_this_chapter:
            async with factory() as s:
                b = await s.get(Build, build_id)
                if b and b.status == "cancelled":
                    logger.warning(f"[build_worker] cancelled after skip ch {ch_idx+1}")
                    async with factory() as s2:
                        b2 = await s2.get(Build, build_id)
                        if b2:
                            b2.completed_chapters = completed
                            b2.progress_msg = f"已取消：已完成 {completed}/{total} 章"
                            b2.completed_at = datetime.now(UTC).replace(tzinfo=None)
                            await s2.commit()
                    break
                # H-4：skip 的是目标章（本 build 已 done），processed +1；
                # 但不进 recent_synth_ts（非真实合成）。
                processed += 1
                if b:
                    b.completed_chapters = completed
                    b.progress_msg = f"已跳过第 {ch_idx+1}/{total} 章（已完成）：{ch.title}"
                    b.progress_meta_json = _h4_progress_meta_json(
                        phase="synthesizing",
                        processed=processed,
                        target_total=processed_target,
                        recent_ts=recent_synth_ts,
                        phase_started_ms=_h13_synth_t0_ms,
                    )
                await s.commit()
            continue

        async with factory() as s:
            stmt_art = select(BuildArtifact).where(
                BuildArtifact.build_id == build_id,
                BuildArtifact.chapter_idx == ch_idx,
            )
            art = (await s.execute(stmt_art)).scalar_one_or_none()
            if art:
                art.status = "synthesizing"
                art.error_msg = None
            b = await s.get(Build, build_id)
            if b:
                b.progress_msg = f"正在合成第 {ch_idx+1}/{total} 章：{ch.title}"
            await s.commit()

        try:
            # H-4：本章开始前的 TTS 调用数 —— 章完成时若没增加，
            # 说明整章都是段级缓存命中，不计入速率样本。
            ch_tts_calls_before = tts_calls_used
            ch_dialogues = dialogues_by_chapter.get(ch_idx, [])

            segs, _ = _build_segments_for_chapter(
                ch, ch_dialogues,
                narrator_voice_id=narrator_voice_id,
                voice_assignments=voice_assignments,
                segment_overrides=None,
                start_idx=0,
                narrator_emotion=narrator_emotion,
                narrator_instruction=narrator_instruction,
            )
            # 合成前再次兜底：识别结果更新或旧 Build 快照缺少 speaker 时，
            # 对白也不能悄悄退回旁白音色。
            for seg in segs:
                if seg.kind == "dialogue" and not voice_assignments.get(seg.speaker or ""):
                    gender = gender_by_speaker.get(seg.speaker or "", "")
                    seg.voice_id = (default_female_snapshot if gender in ("女", "female", "女声")
                                    else default_male_snapshot)

            # 重试同一章时不能重复应用发音规则（例如 A→AA 会逐次膨胀）。
            if pronunciation_rules:
                for seg in segs:
                    if seg.kind != "silence":
                        char_id = speaker_to_char_id.get(seg.speaker or "")
                        seg.text = apply_pronunciation_rules(
                            seg.text, pronunciation_rules, character_id=char_id,
                        )

            async def _synth_seg(s: _Segment) -> tuple[_Segment, bytes, int]:
                nonlocal tts_calls_used, tts_chars_used
                if s.kind == "silence":
                    # 静音延迟生成：先返回空字节标记，gather 后按本章真实音频的
                    # 采样率补齐（见下方 _matched_silence），消除拼接点采样率不一致
                    return s, b"", s.silence_ms
                vid = s.voice_id or narrator_voice_id
                seg_emo = (s.emotion or "").strip()
                seg_ins = (s.instruction or "").strip()
                # P1-7：model + context_texts_hash 参与缓存键（切 model / 切 instruction 必须失效）
                # P1-4：sample_rate 参与缓存键（settings 改采样率后必须失效）
                seg_model = _voice_model_lookup(vid)
                seg_ctx_hash = _context_texts_hash(seg_ins)
                # req_params.model（standard / expressive）：决定指令是否真的生效，
                # 必须进缓存键，否则切完设置还会命中旧的「无情绪」音频
                seg_tts_model = (tts_model_snapshot if tts_provider_label == "minimax"
                                 else f"{tts_model_snapshot}|{getattr(settings, 'DOUBAO_TTS_MODEL', '') or ''}")
                seg_sample_rate = (32000 if tts_provider_label == "minimax" else int(
                    getattr(settings, "DOUBAO_AUDIO_SAMPLE_RATE", 24000) or 24000
                ))
                cached = await tts_segment_cache_get(
                    vid, speed, s.text, emotion=seg_emo, instruction=seg_ins,
                    model=seg_model, context_texts_hash=seg_ctx_hash,
                    sample_rate=seg_sample_rate, tts_model=seg_tts_model,
                )
                if cached is not None:
                    mp3_b, dur_ms = cached
                    return s, mp3_b, dur_ms
                async with sem:
                    # gather 可能同时创建数百个段任务。上游 RPM 节流在 provider 内，
                    # semaphore 保持到请求完成，防止等待队列无限膨胀。
                    data, dur = await build_tts.synthesize_to_bytes(
                        s.text, vid, speed=speed,
                        # 未配置时传 provider 默认（"calm"），与历史行为一致
                        emotion=seg_emo or "calm",
                        instruction_text=seg_ins or None if tts_provider_label == "doubao" else None,
                    )
                tts_calls_used += 1
                tts_chars_used += len(s.text)
                await tts_segment_cache_put(
                    vid, speed, s.text, data, dur,
                    emotion=seg_emo, instruction=seg_ins,
                    model=seg_model, context_texts_hash=seg_ctx_hash,
                    sample_rate=seg_sample_rate, tts_model=seg_tts_model,
                )
                return s, data, dur

            from ..ai.providers.minimax.tts import MiniMaxTTSRateLimitError
            quota_wait_started: float | None = None
            quota_probe = 0
            while True:
                try:
                    results = await _gather_cancel_on_error([_synth_seg(seg) for seg in segs])
                    break
                except MiniMaxTTSRateLimitError as rate_err:
                    if tts_provider_label != "minimax":
                        raise
                    if quota_wait_started is None:
                        quota_wait_started = _time.monotonic()
                    quota_probe += 1
                    if not await _wait_for_minimax_quota(
                        build_id, ch_idx + 1, total, quota_probe,
                        rate_err.retry_after, quota_wait_started,
                    ):
                        raise _BuildCancelledWhileWaiting()
                    async with factory() as s:
                        b = await s.get(Build, build_id)
                        if b and b.status == "cancelled":
                            raise _BuildCancelledWhileWaiting()
                        if b:
                            b.progress_msg = f"重新尝试合成第 {ch_idx+1}/{total} 章：{ch.title}"
                            await s.commit()

            # 按本章第一个真实音频段的采样率补齐静音帧；无真实段时用豆包默认采样率
            silence_ms_rate: int = int(settings.DOUBAO_AUDIO_SAMPLE_RATE)
            for _s, _b, _d in results:
                if _b:
                    from ..core.mp3_util import mp3_sample_rate as _sr
                    silence_ms_rate = _sr(_b) or int(settings.DOUBAO_AUDIO_SAMPLE_RATE)
                    break
            from ..core.mp3_util import make_silent_mp3 as _mk_silent
            filled: list[tuple[_Segment, bytes, int]] = []
            for _s, _b, _d in results:
                if not _b and _s.kind == "silence":
                    _b = _mk_silent(_d, sample_rate=silence_ms_rate, kbps=128)
                filled.append((_s, _b, _d))

            ch_bytes = concat_mp3_files(*[r[1] for r in filled])
            if tts_provider_label == "minimax":
                modes = mp3_channel_modes(ch_bytes)
                if modes != {3}:
                    raise RuntimeError(
                        f"MiniMax 章节音频声道模式不一致: {sorted(modes)}，"
                        "请检查上游音频或段级缓存"
                    )
            # M5：章节成品响度归一（默认 -16 LUFS），避免整书偏轻
            ch_bytes = await _normalize_chapter_loudness(ch_bytes)
            ch_fname = _audio_filename(build_id, ch_idx, failed=False)
            ch_fpath = str(audio_dir / ch_fname)
            # 原子写：先写 .tmp 再 os.replace，避免崩溃留半成品
            tmp_fpath = ch_fpath + ".tmp"
            with open(tmp_fpath, "wb") as f:
                f.write(ch_bytes)
            os.replace(tmp_fpath, ch_fpath)
            ch_dur_ms = mp3_duration_ms(ch_bytes)
            chapter_outputs[ch_idx] = (ch_fpath, ch_dur_ms)
            chapter_sizes[ch_idx] = len(ch_bytes)

            # G-3：章节 MP3 归档到对象存储。
            # ⚠️ 此处**不能**删本地文件 —— 下面 _finalize 打包 ZIP 需要读本地 MP3，
            # 本地缺失会被当作失败章写入**静音占位**，等于静默损坏交付物。
            # 本地清理统一放在 _finalize 的「ZIP 也归档成功」之后。
            archived = await _archive_file(
                media_key(project_id, build_id, ch_fname), Path(ch_fpath), "audio/mpeg"
            )
            if archived:
                archived_files.add(ch_fname)
                if remote_cleanup_mode:
                    Path(ch_fpath).unlink(missing_ok=True)
            elif remote_cleanup_mode:
                Path(ch_fpath).unlink(missing_ok=True)
                raise _RemoteArchiveError(f"第 {ch_idx+1} 章 MP3 上传对象存储失败")

            # 章内时间轴 sidecar（SRT/LRC 用）：gather 保序 → results[i] 对应 segs[i]
            _timing_entries = _write_chapter_timings(
                build_id, ch_idx, segs,
                [r[2] for r in results],
            )
            # 每章合成完立即生成 LRC/SRT（不再等整本打包）：写本地 + 归档对象存储。
            # 字幕属附加交付物，生成失败只告警，不影响本章合成。
            if _timing_entries:
                try:
                    from ..services.subtitles import _render_lrc, _render_srt
                    _lrc_text = _render_lrc(_timing_entries, with_speaker=True)
                    _srt_text = _render_srt(_timing_entries, with_speaker=True)
                    for _ext, _text in ((".lrc", _lrc_text), (".srt", _srt_text)):
                        if not (_text or "").strip():
                            continue
                        _sub_name = Path(ch_fname).stem + _ext
                        _sub_path = audio_dir / _sub_name
                        try:
                            _sub_path.write_text(_text, encoding="utf-8")
                        except Exception as _we:
                            logger.warning(
                                f"[build_worker] 写章节字幕失败 {_sub_name}: {_we}"
                            )
                        if get_storage().archives_remotely:
                            try:
                                _ok = await get_storage().put_bytes(
                                    key=media_key(project_id, build_id, f"ch{ch_idx:04d}{_ext}"),
                                    data=_text.encode("utf-8"),
                                    content_type="text/plain; charset=utf-8",
                                )
                                if not _ok:
                                    logger.warning(
                                        f"[build_worker] 章节字幕归档失败 {_sub_name}"
                                    )
                            except Exception as _ae:
                                logger.warning(
                                    f"[build_worker] 章节字幕归档异常 {_sub_name}: {_ae}"
                                )
                except Exception as _se:
                    logger.warning(
                        f"[build_worker] 生成章节字幕失败 ch {ch_idx+1}: "
                        f"{type(_se).__name__}: {_se}"
                    )

            async with factory() as s:
                stmt_art = select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == ch_idx,
                )
                art = (await s.execute(stmt_art)).scalar_one_or_none()
                if art:
                    art.status = "done"
                    art.audio_filename = ch_fname
                    art.audio_url = f"/media/{ch_fname}"
                    art.duration_ms = ch_dur_ms
                    art.error_msg = None
                b = await s.get(Build, build_id)
                completed += 1
                chapter_ok_flag[ch_idx] = True
                # H-4：仅当本章发生过真实 TTS 调用（缓存未全命中）才计入速率样本；
                # 否则（整章段级缓存命中）速率会被瞬时推高、ETA 剧烈失真。
                if tts_calls_used > ch_tts_calls_before:
                    recent_synth_ts.append(_time.perf_counter())
                processed += 1
                if b:
                    b.completed_chapters = completed
                    # B-8：每章结束就把当前 TTS 用量落库，这样即便后续打包/DB
                    # 抛异常导致 worker 异常退出，Build 行也已保留到最近一章的
                    # 真实用量（不再只有正常走完全程才写一次）。
                    b.tts_calls = tts_calls_used
                    b.tts_chars = tts_chars_used
                    if b.status == "cancelled":
                        logger.warning(f"[build_worker] cancelled after done ch {ch_idx+1}")
                        b.progress_msg = f"已取消：已完成 {completed}/{total} 章"
                        b.completed_at = datetime.now(UTC).replace(tzinfo=None)
                    else:
                        b.progress_meta_json = _h4_progress_meta_json(
                            phase="synthesizing",
                            processed=processed,
                            target_total=processed_target,
                            recent_ts=recent_synth_ts,
                            phase_started_ms=_h13_synth_t0_ms,
                        )
                await s.commit()
                if b and b.status == "cancelled":
                    break

            logger.info(
                f"[build_worker] build_id={build_id[:8]}... ch {ch_idx+1}/{total} "
                f"done title={ch.title!r} dur_ms={ch_dur_ms} "
                f"ms={int((_time.perf_counter()-ch_t0)*1000)}"
            )

        except _BuildCancelledWhileWaiting:
            logger.info("[build_worker] 限额等待期间取消 build_id=%s", build_id[:8])
            break
        except (_MiniMaxQuotaWaitExceeded, _RemoteArchiveError) as quota_err:
            # 直接终止构建；其余章不能继续落一秒静音占位。
            cancelled_during_timeout = False
            async with factory() as s:
                art = (await s.execute(select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == ch_idx,
                ))).scalar_one_or_none()
                if art:
                    art.status = "failed"
                    art.error_msg = str(quota_err)[:500]
                b = await s.get(Build, build_id)
                if b and b.status == "cancelled":
                    cancelled_during_timeout = True
                elif b:
                    remaining_failed = {
                        item.idx for item in chapters[ch_idx:]
                        if only_set is None or item.idx in only_set
                    }
                    remaining_failed.update(
                        idx for idx, ok in chapter_ok_flag.items() if not ok
                    )
                    b.failed_chapters_json = json.dumps(sorted(remaining_failed))
                    b.tts_calls = tts_calls_used
                    b.tts_chars = tts_chars_used
                await s.commit()
            if cancelled_during_timeout:
                break
            await _record_build_usage(
                build_id, project_id, build_mode, tts_calls_used, tts_chars_used,
            )
            raise
        except Exception as ch_err:
            logger.error(
                f"[build_worker] build_id={build_id[:8]}... ch {ch_idx+1}/{total} "
                f"FAIL: {type(ch_err).__name__}: {ch_err}",
                exc_info=True,
            )
            failed_count += 1
            chapter_ok_flag[ch_idx] = False

            # --- 降级逻辑（占位静音 MP3 + partial_success）---
            # 占位静音按最近一章成功音频的采样率生成，避免章界拼接点采样率跳变；
            # 找不到历史音频时回退到豆包默认采样率
            ph_sr = int(settings.DOUBAO_AUDIO_SAMPLE_RATE)
            from ..core.mp3_util import mp3_sample_rate as _msr
            for _prev_path, _ in reversed(chapter_outputs[:ch_idx]):
                if _prev_path:
                    try:
                        ph_sr = _msr(Path(_prev_path).read_bytes()) or int(settings.DOUBAO_AUDIO_SAMPLE_RATE)
                    except OSError:
                        pass
                    break
            from ..core.mp3_util import make_silent_mp3 as _mk_ph
            placeholder_bytes = _mk_ph(1000, sample_rate=ph_sr, kbps=128)
            ph_fname = _audio_filename(build_id, ch_idx, failed=True)
            ph_fpath = str(audio_dir / ph_fname)
            with open(ph_fpath, "wb") as f:
                f.write(placeholder_bytes)
            chapter_outputs[ch_idx] = (ph_fpath, 1000)
            chapter_sizes[ch_idx] = len(placeholder_bytes)
            # 占位音频也要归档：它会被打进 ZIP（避免缺文件），单章下载也应能拿到
            archived = await _archive_file(
                media_key(project_id, build_id, ph_fname), Path(ph_fpath), "audio/mpeg"
            )
            if archived:
                archived_files.add(ph_fname)
                if remote_cleanup_mode:
                    Path(ph_fpath).unlink(missing_ok=True)
            elif remote_cleanup_mode:
                Path(ph_fpath).unlink(missing_ok=True)
                raise _RemoteArchiveError(f"第 {ch_idx+1} 章占位 MP3 上传对象存储失败")

            async with factory() as s:
                stmt_art = select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == ch_idx,
                )
                art = (await s.execute(stmt_art)).scalar_one_or_none()
                if art:
                    art.status = "failed"
                    art.audio_filename = ph_fname
                    art.audio_url = f"/media/{ph_fname}"
                    art.duration_ms = 1000
                    art.error_msg = f"{type(ch_err).__name__}: {ch_err}"[:500]
                b = await s.get(Build, build_id)
                # H-4：失败章也消耗了一个目标名额（不再重跑），processed +1；
                # 但不进速率样本（失败章无有效合成耗时）。
                processed += 1
                if b:
                    b.completed_chapters = completed
                    if b.status == "cancelled":
                        logger.warning(f"[build_worker] cancelled after fail ch {ch_idx+1}")
                        b.progress_msg = f"已取消：已完成 {completed}/{total} 章"
                        b.completed_at = datetime.now(UTC).replace(tzinfo=None)
                    else:
                        b.progress_meta_json = _h4_progress_meta_json(
                            phase="synthesizing",
                            processed=processed,
                            target_total=processed_target,
                            recent_ts=recent_synth_ts,
                            phase_started_ms=_h13_synth_t0_ms,
                        )
                await s.commit()
                if b and b.status == "cancelled":
                    break
            continue

    was_paused = False
    async with factory() as s:
        b_pause = await s.get(Build, build_id)
        if b_pause and b_pause.status == "paused":
            was_paused = True
    if was_paused:
        await _record_build_usage(
            build_id, project_id, build_mode, tts_calls_used, tts_chars_used,
        )
        logger.info(
            f"[build_worker] PAUSED build_id={build_id[:8]}... "
            f"completed={completed}/{total} tts_calls={tts_calls_used} "
            f"tts_chars={tts_chars_used}（保留断点，可继续）"
        )
        return

    was_cancelled = False
    async with factory() as s:
        b_check2 = await s.get(Build, build_id)
        if b_check2 and b_check2.status == "cancelled":
            was_cancelled = True
    if was_cancelled:
        # B-8：取消路径不能丢已真实消耗的 TTS 用量（旧实现直接 return，
        # 跳过了写 tts_calls/tts_chars 与 UsageEvent）。
        await _record_build_usage(
            build_id, project_id, build_mode, tts_calls_used, tts_chars_used,
        )
        total_elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[build_worker] CANCELLED build_id={build_id[:8]}... total_ms={total_elapsed_ms} "
            f"completed={completed}/{total} failed={failed_count} "
            f"tts_calls={tts_calls_used} tts_chars={tts_chars_used}"
        )
        return

    logger.info(
        f"[build_worker] build_id={build_id[:8]}... packaging {total} chapters "
        f"(completed={completed} failed={failed_count})"
    )
    total_ms = 0
    for _p, _d in chapter_outputs:
        total_ms += _d or 0

    # 打包前为每章生成 LRC 歌词（与 MP3 按位置对齐，供 ZIP 内同名 .lrc）。失败章 skip。
    # 注意 1：此刻 build 终态尚未写回（status 仍是 running），必须 require_final=False。
    # 注意 2：必须走批量入口 —— 逐章调用会退化成 O(N²)（每章都重新解析整本
    #         chapters_json + 全项目对白），大书（数千章）下打包无法完成。见 plan.md F-1。
    from ..services.subtitles import generate_chapters_lrc
    try:
        lrc_by_chapter = await generate_chapters_lrc(build_id, require_final=False)
    except Exception as e:
        logger.warning(
            f"[build_worker] build_id={build_id[:8]}... 生成章节 LRC 失败，"
            f"ZIP 将不含 .lrc: {type(e).__name__}: {e}"
        )
        lrc_by_chapter = {}
    chapter_lrcs: list[str] = [lrc_by_chapter.get(c.idx, "") for c in chapters]

    # SRT 字幕（同一份 timings 侧车数据；与 LRC 一起作为交付物）
    from ..services.subtitles import generate_chapters_srt
    try:
        srt_by_chapter = await generate_chapters_srt(build_id, require_final=False)
    except Exception as e:
        logger.warning(
            f"[build_worker] build_id={build_id[:8]}... 生成章节 SRT 失败，"
            f"ZIP 将不含 .srt: {type(e).__name__}: {e}"
        )
        srt_by_chapter = {}
    chapter_srts: list[str] = [srt_by_chapter.get(c.idx, "") for c in chapters]

    # G-3：每章 LRC 作为独立交付物归档（决策 4 明确 LRC 属于交付物）。
    # 没有本地文件，直接 put_bytes；失败只告警（ZIP 里仍内嵌同名 .lrc）。
    # 注：单章 LRC 按钮走的是 /chapters/{idx}/lrc 实时生成（依赖 sidecar，不依赖此处），
    # 归档的 .lrc 主要用于「直接给外部玩家/脚本一个稳定直链」。
    if get_storage().archives_remotely:
        for _c in chapters:
            _lrc_text = lrc_by_chapter.get(_c.idx, "")
            if not (_lrc_text or "").strip():
                continue
            archived = await get_storage().put_bytes(
                key=media_key(project_id, build_id, f"ch{_c.idx:04d}.lrc"),
                data=_lrc_text.encode("utf-8"),
                content_type="text/plain; charset=utf-8",
            )
            if remote_cleanup_mode and not archived:
                raise _RemoteArchiveError(f"第 {_c.idx+1} 章 LRC 上传对象存储失败")
            _srt_text = srt_by_chapter.get(_c.idx, "")
            if (_srt_text or "").strip():
                ok2 = await get_storage().put_bytes(
                    key=media_key(project_id, build_id, f"ch{_c.idx:04d}.srt"),
                    data=_srt_text.encode("utf-8"),
                    content_type="text/plain; charset=utf-8",
                )
                if remote_cleanup_mode and not ok2:
                    raise _RemoteArchiveError(f"第 {_c.idx+1} 章 SRT 上传对象存储失败")

    # 分卷：ZIP_SHARD_CHAPTERS>0 时按配置分卷（大书单包 4GB+ 上传易超时）；
    # 0 = 单整包。旧版分卷清单仍由下载/删除逻辑兼容。
    # 对象存储省盘模式直接流式上传，避免先在本地生成整包。
    _shard_size = int(getattr(settings, "ZIP_SHARD_CHAPTERS", 0) or 0)
    shard_ranges = _zip_shard_ranges(total, _shard_size)
    zip_shards: list[dict] = []
    chapter_titles = [c.title for c in chapters]

    # H-4：合成全部结束 → 切到 packaging 阶段（大书数千章打包耗时较久，
    # 前端据此从「合成中」切到「打包中 i/N 卷」，而不是长时间停在最后一章）。
    # H-13：synthesizing 收口（耗时写死）+ packaging 起点记录。
    _h13_now_ms = int(_time.time() * 1000)
    _h13_completed_timings: dict[str, int] = {
        "synthesizing": max(0, _h13_now_ms - _h13_synth_t0_ms),
    }
    _h13_pack_t0_ms = _h13_now_ms
    shard_done = 0
    async with factory() as s:
        b = await s.get(Build, build_id)
        if b and b.status == "running":
            b.progress_msg = "正在生成整书 ZIP…"
            b.progress_meta_json = _h4_progress_meta_json(
                phase="packaging",
                processed=processed,
                target_total=processed_target,
                recent_ts=recent_synth_ts,
                shard_done=0,
                shard_total=len(shard_ranges),
                phase_started_ms=_h13_pack_t0_ms,
                completed_timings=_h13_completed_timings,
            )
            await s.commit()

    for _s, _e in shard_ranges:
        shard_name = _zip_shard_filename(build_id, _s, _e, total)
        shard_path = str(audio_dir / shard_name)
        try:
            if remote_cleanup_mode:
                sizes, _size = await get_storage().archive_stream(
                    key=media_key(project_id, build_id, shard_name),
                    content_type="application/zip",
                    producer=lambda sink: _build_book_zip_remote(
                        sink, project_id=project_id, build_id=build_id,
                        job_title=job_title, chapter_outputs=chapter_outputs,
                        chapter_titles=chapter_titles, chapter_lrcs=chapter_lrcs,
                        chapter_srts=chapter_srts, start=_s, end=_e,
                    ),
                )
                for idx, size in sizes.items():
                    chapter_sizes[idx] = size
                archived_files.add(shard_name)
            else:
                _build_book_zip(
                    shard_path,
                    job_id=build_id,
                    job_title=job_title,
                    chapter_outputs=chapter_outputs,
                    chapter_titles=chapter_titles,
                    chapter_lrcs=chapter_lrcs,
                    chapter_srts=chapter_srts,
                    start=_s,
                    end=_e,
                )
                _size = os.path.getsize(shard_path)
        except Exception as e:
            logger.error(
                f"[build_worker] build_id={build_id[:8]}... 整书 ZIP 打包失败 "
                f"ch{_s + 1}-{_e + 1}: {type(e).__name__}: {e}",
                exc_info=True,
            )
            if remote_cleanup_mode:
                raise _RemoteArchiveError(f"整书 ZIP 流式上传失败: {e}") from e
            raise
        zip_shards.append({
            "filename": shard_name,
            "start": _s,
            "end": _e,
            "size_bytes": _size,
        })
        # H-4：每打完一片更新分片进度（仅 running 时写；已被取消则不动）
        shard_done += 1
        async with factory() as s:
            b = await s.get(Build, build_id)
            if b and b.status == "running":
                b.progress_msg = "整书 ZIP 已生成，正在完成构建…"
                b.progress_meta_json = _h4_progress_meta_json(
                    phase="packaging",
                    processed=processed,
                    target_total=processed_target,
                    recent_ts=recent_synth_ts,
                    shard_done=shard_done,
                    shard_total=len(shard_ranges),
                    phase_started_ms=_h13_pack_t0_ms,
                    completed_timings=_h13_completed_timings,
                )
                await s.commit()
        # 本地模式保留 ZIP；对象存储省盘模式已在上方流式上传完成。
        if not remote_cleanup_mode:
            archived = await _archive_file(
                media_key(project_id, build_id, shard_name),
                Path(shard_path),
                "application/zip",
            )
            if archived:
                archived_files.add(shard_name)
    # zip_filename 保留为整书包文件名（旧代码路径 / 媒体签名兜底都依赖它）。
    zip_fname = zip_shards[0]["filename"] if zip_shards else _zip_filename(build_id)
    total_size_bytes = sum(size or 0 for size in chapter_sizes)
    logger.info("[build_worker] build_id=%s... 已生成整书 ZIP", build_id[:8])

    # G-5：所有产物都已归档 → 按 STORAGE_CLEANUP_LOCAL 清理本地副本（决策 6）。
    # 只删「确认归档成功」的文件；**保留 timings sidecar**（KB 级，是 LRC 生成与
    # retry 复用回源后的时间轴来源，删了会让重试的歌词退化成估算）。
    if get_storage().archives_remotely and cleanup_local_enabled():
        freed = 0
        for _fname in sorted(archived_files):
            _p = audio_dir / _fname
            try:
                if _p.is_file():
                    freed += _p.stat().st_size
                    _p.unlink()
            except OSError as e:
                logger.warning(f"[build_worker] 清理本地副本失败 {_fname}: {e}")
        logger.info(
            f"[build_worker] build_id={build_id[:8]}... 本地副本已清理 "
            f"files={len(archived_files)} freed_mb={freed // (1024 * 1024)}"
        )

    if failed_count == 0:
        final_status = "success"
    elif completed >= 1 and total >= 1:
        final_status = "partial_success"
    else:
        final_status = "failed"

    if only_set is not None:
        this_retry_failed = sorted([ch_idx for ch_idx, ok in chapter_ok_flag.items() if ch_idx in only_set and not ok])
    else:
        this_retry_failed = [i for i, ok in chapter_ok_flag.items() if not ok]

    # B-3：终态写入加取消保护（条件更新，仅当仍为 running 才写回）。
    _progress_msg = (
        f"全部完成 {completed}/{total} 章"
        + (f"（{failed_count} 章失败已用静音占位）" if failed_count else "")
        + (f"，共 {len(zip_shards)} 个 ZIP 分片" if len(zip_shards) > 1 else "")
    )
    # H-5：终态质检摘要（可疑章 = 字/秒比异常；失败只告警不影响终态写入）
    quality_summary: dict | None = None
    try:
        async with factory() as s:
            art_rows_q = list(
                (await s.execute(
                    select(BuildArtifact).where(BuildArtifact.build_id == build_id)
                )).scalars().all()
            )
        quality_summary = _h5_quality_summary(chapters, art_rows_q, dialogues_by_chapter=dialogues_by_chapter)
        if quality_summary["suspicious"]:
            logger.info(
                f"[build_worker] build_id={build_id[:8]}... 质检发现 "
                f"{len(quality_summary['suspicious'])} 个可疑章（failed_n="
                f"{quality_summary['failed_n']} checked_n={quality_summary['checked_n']}）"
            )
    except Exception as e:
        logger.warning(
            f"[build_worker] build_id={build_id[:8]}... 质检摘要计算失败"
            f"（不影响构建终态）: {type(e).__name__}: {e}"
        )
    terminal_applied = await _apply_terminal_status(
        build_id,
        final_status=final_status,
        progress_msg=_progress_msg,
        zip_filename=zip_fname,
        total_size_bytes=total_size_bytes,
        total_duration_ms=total_ms,
        failed_chapters=this_retry_failed,
        # TTS 用量：真实供应商调用（缓存命中不计次）
        tts_calls=tts_calls_used,
        tts_chars=tts_chars_used,
        zip_shards=zip_shards,
        # H-4：终态 meta 保留最终速率（remaining=0、eta=null、phase=done）
        # H-5：附带质检摘要
        # H-13：两个阶段的耗时都写死（synthesizing / packaging），phase_started 清空
        progress_meta_json=_h4_progress_meta_json(
            phase="done",
            processed=processed_target,
            target_total=processed_target,
            recent_ts=recent_synth_ts,
            shard_done=len(zip_shards),
            shard_total=len(shard_ranges),
            quality=quality_summary,
            phase_started_ms=None,
            completed_timings={
                **_h13_completed_timings,
                "packaging": max(0, int(_time.time() * 1000) - _h13_pack_t0_ms),
            },
        ),
    )

    # B-8：无论终态是否写回，已真实消耗的 TTS 用量都要入账（打包期间被取消同理）。
    await _record_build_usage(
        build_id, project_id, build_mode, tts_calls_used, tts_chars_used,
    )

    # 构建结束同步项目状态：全量成功 → done（前端"已完成"）；
    # 部分成功 → partial_success；失败/取消保持 ready（用户可重新构建）。
    # 仅当这是该项目最近一次构建、且终态确已写回时才回写，避免旧 build 完成
    # 覆盖新状态，也避免「已取消」的 build 把项目置为 done。
    if terminal_applied and final_status in ("success", "partial_success"):
        async with factory() as s:
            stmt_latest = select(Build).where(
                Build.project_id == project_id
            ).order_by(Build.created_at.desc()).limit(1)
            latest_b = (await s.execute(stmt_latest)).scalar_one_or_none()
            if latest_b and latest_b.build_id == build_id:
                p = await s.get(Project, project_id)
                if p:
                    p.status = "done" if final_status == "success" else "partial_success"
                    await s.commit()

    total_elapsed_ms = int((_time.perf_counter() - t0) * 1000)
    logger.info(
        f"[build_worker] DONE build_id={build_id[:8]}... total_ms={total_elapsed_ms} "
        f"status={final_status} completed={completed}/{total} failed={failed_count} "
        f"size_kb={total_size_bytes//1024} dur_s={round(total_ms/1000,1)} zip={zip_fname}"
    )


# =====================================================================
# 查询 / 删除
# =====================================================================

def _legacy_artifact_duration_ms(build_id: str, art: BuildArtifact) -> int | None:
    """旧构建时长回填：优先用逐段时间轴，缺失时解析本地 MP3。"""
    sidecar = Path(settings.AUDIO_DIR) / _timings_filename(build_id, art.chapter_idx)
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("estimated") is False:
            segs = data.get("segs")
            if isinstance(segs, list) and segs:
                durations = [seg.get("dur_ms") for seg in segs if isinstance(seg, dict)]
                if len(durations) == len(segs) and all(
                    isinstance(d, int) and d >= 0 for d in durations
                ):
                    total = sum(durations)
                    if total > 0:
                        return total
    except (OSError, ValueError, TypeError):
        pass
    if art.audio_filename:
        # 文件名来自 BuildArtifact，限制在音频目录内。
        path = Path(settings.AUDIO_DIR) / Path(art.audio_filename).name
        try:
            if path.is_file():
                return mp3_duration_ms(path.read_bytes()) or None
        except OSError:
            pass
    return None


async def _repair_legacy_build_durations(session, b: Build, arts: list[BuildArtifact]) -> None:
    """首次查看旧终态构建时，修复 MP3 拼接标签导致的时长和质检误报。"""
    if b.status not in ("success", "partial_success", "failed"):
        return
    try:
        meta = json.loads(b.progress_meta_json or "{}")
    except (ValueError, TypeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    if meta.get("duration_parser_version") == 2:
        return

    all_readable = True
    changed = False
    for art in arts:
        if art.status != "done":
            continue
        # 解析本地大文件时在线程中运行，避免阻塞请求事件循环。
        corrected = await asyncio.to_thread(_legacy_artifact_duration_ms, b.build_id, art)
        if corrected is None:
            all_readable = False
        elif corrected != art.duration_ms:
            art.duration_ms = corrected
            changed = True

    if changed:
        b.total_duration_ms = sum(a.duration_ms or 0 for a in arts)
        chapters = await load_chapters(session, b.project_id)
        if chapters:
            meta["quality"] = _h5_quality_summary(chapters, arts)
        logger.info("[build] 已修复旧构建时长 build_id=%s", b.build_id[:8])
    if all_readable:
        meta["duration_parser_version"] = 2
    if changed or all_readable:
        b.progress_meta_json = json.dumps(meta, ensure_ascii=False)
        await session.commit()


async def get_build(project_id: str, build_id: str) -> BuildDetailResp:
    """返回 build 详情（含 artifacts）。"""
    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            raise ValueError(f"Build 不存在: {build_id}")
        if b.project_id != project_id:
            raise ValueError(f"Build 不属于项目 {project_id}")
        stmt = select(BuildArtifact).where(
            BuildArtifact.build_id == build_id
        ).order_by(BuildArtifact.chapter_idx)
        arts = list((await session.execute(stmt)).scalars().all())
        await _repair_legacy_build_durations(session, b, arts)
        return _build_to_detail(b, arts)


async def list_builds(project_id: str) -> list[BuildListItem]:
    """Build 历史列表（按 created_at desc）。"""
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        stmt = select(Build).where(
            Build.project_id == project_id
        ).order_by(Build.created_at.desc())
        rows = list((await session.execute(stmt)).scalars().all())
        return [_build_to_list_item(b) for b in rows]


async def get_build_status(build_id: str) -> BuildStatusResp:
    """轮询用：progress + artifacts（不需要 project_id，路由里可以直接传 build_id）。"""
    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            raise ValueError(f"Build 不存在: {build_id}")
        stmt = select(BuildArtifact).where(
            BuildArtifact.build_id == build_id
        ).order_by(BuildArtifact.chapter_idx)
        arts = list((await session.execute(stmt)).scalars().all())
        return _build_to_status_resp(b, arts)


async def delete_build(project_id: str, build_id: str) -> None:
    """删除构建记录及其本地、对象存储中的全部产物。"""
    await _ensure_project_not_running(project_id, "删除 Build")

    factory = get_session_factory()
    async with factory() as session:
        b = await session.get(Build, build_id)
        if not b:
            return
        if b.project_id != project_id:
            raise ValueError(f"Build 不属于项目 {project_id}")

        stmt_art = select(BuildArtifact.chapter_idx, BuildArtifact.audio_filename).where(
            BuildArtifact.build_id == build_id
        )
        _art_rows = (await session.execute(stmt_art)).all()
        art_filenames = [af for _ci, af in _art_rows if af]
        # F-7：删除该 build 的**全部分片**（含旧的单包场景 —— _parse_zip_shards 会兜底）
        zip_fnames = [s["filename"] for s in _parse_zip_shards(b)]

        # 先清远端：失败时保留数据库记录和本地文件，用户可重试删除。
        # 前缀覆盖 MP3、LRC、ZIP 及上传成功但尚未落库的中途产物。
        st = get_storage()
        if st.archives_remotely:
            await st.delete_prefix(media_key(project_id, build_id, "") + "/")

        await session.delete(b)
        await session.commit()

    audio_dir = Path(settings.AUDIO_DIR)
    local_names = {fname for fname in [*art_filenames, *zip_fnames] if Path(fname).name == fname}
    local_names.update(p.name for p in audio_dir.glob(f"build_{build_id}_*") if p.is_file())
    for fname in local_names:
        try:
            fpath = audio_dir / fname
            if fpath.is_file():
                fpath.unlink()
        except OSError as e:
            logger.warning(f"[build_delete] 删本地产物失败: {fname} -> {e}")

    logger.info(
        f"[build_delete] build_id={build_id[:8]}... "
        f"deleted audio_files={len(art_filenames)} zips={len(zip_fnames)}"
    )


# W145：这里曾有模块级 `_run_seg_cache_gc_if_needed(force=False)`。任何 import
# `services.build` 的进程都会在导入时跑 GC：未加载运行时配置时 AUDIO_DIR 回退成
# 相对路径 `data/audio`，于是把 `.seg_cache_gc_ts` 写进当前工作目录（仓库内），
# 造成工作区永久脏。GC 只保留两个入口：服务启动（main.py lifespan）与真实合成
# 路径（本文件内的显式调用），导入模块不再产生副作用。


# =====================================================================
# 合成前预估（不调用任何外部 API，零成本）
# =====================================================================

class BuildEstimateResp(BaseModel):
    """GET /projects/{id}/estimate：开始合成前的成本/时长预估。"""
    chapter_count: int
    total_chars: int
    est_tts_segments: int          # 非静音分段数 ≈ TTS 调用上限（未计缓存命中）
    est_audio_minutes: float       # 预估成品音频时长（分钟）
    est_zip_mb: float              # 预估音频体积（MB，128kbps 经验值）
    est_llm_calls: int             # prepare 阶段 LLM 调用估算（已 prepare 过则为 0）
    prepared: bool                 # 项目是否已 prepare（决定 est_llm_calls 是否有意义）
    has_dialogues: bool            # 是否已有对白归属数据
    tts_chars: int                 # 计费字符数：实际下发的 TTS 文本字数（含标点、含标题）
    price_per_char_cny: float      # 单价（元/字），由后端下发，避免前端写死
    est_tts_cost_cny: float        # 预估合成费用（元）= tts_chars × 单价


async def estimate_project_build(project_id: str, speed: float = 1.0) -> BuildEstimateResp:
    """按当前章节/对白数据估算一次 build 的规模。

    中文 TTS 语速经验值：约 4.2 字/秒（1.0x），MP3 128kbps ≈ 16KB/s。
    缓存命中会显著减少真实调用量，这里给的是"冷缓存上限"。

    费用预估：豆包字符版按「文本字符数（含标点）」计费，单价见
    `settings.DOUBAO_TTS_PRICE_PER_CHAR`（默认 0.0003 元/字）。计费基数取
    **实际下发给 TTS 的段文本**之和（正文旁白 + 对白 + 标题），与逐段请求一一对应；
    语音指令（context_texts）官方明确不计费，故不计入。
    """
    from ..core.config import settings as _settings

    factory = get_session_factory()
    async with factory() as s:
        p = await s.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        chapters = await load_chapters(s, project_id)
        prepared = bool(chapters)
        stmt_d = select(ProjectDialogue).where(ProjectDialogue.project_id == project_id)
        all_dialogues = list((await s.execute(stmt_d)).scalars().all())

    dialogues_by_chapter: dict[int, list] = {}
    for d in all_dialogues:
        dialogues_by_chapter.setdefault(d.chapter_idx, []).append(d)
    for lst in dialogues_by_chapter.values():
        lst.sort(key=lambda x: x.anchor_start)

    total_chars = sum(len(ch.text) for ch in chapters)
    seg_count = 0
    # 计费字符数 = 非静音段文本之和（标题段也算，它同样要发给 TTS）
    tts_chars = 0
    for ch in chapters:
        segs, _ = _build_segments_for_chapter(
            ch, dialogues_by_chapter.get(ch.idx, []),
            narrator_voice_id="est", voice_assignments={},
            segment_overrides=None, start_idx=0,
        )
        for sg in segs:
            if sg.kind == "silence":
                continue
            seg_count += 1
            tts_chars += len(sg.text or "")

    price_per_char = float(
        getattr(_settings, "DOUBAO_TTS_PRICE_PER_CHAR", 0.0003) or 0.0003
    )

    sp = max(0.5, min(2.0, float(speed or 1.0)))
    chars_per_sec = 4.2 * sp
    est_audio_sec = total_chars / chars_per_sec if total_chars else 0
    # MP3 128kbps ≈ 16KB/s
    est_zip_mb = est_audio_sec * 16.0 / (1024.0 * 1024.0)

    # LLM prepare 估算（角色切片 + 消歧批次 + 对白批次 + 逐段语音指令批次 + 音色推荐）
    slice_size = max(1, int(_settings.LLM_CHAR_EXTRACT_SLICE_SIZE))
    dlg_batch = max(1, int(_settings.DIALOGUE_BATCH_CHAPTERS))
    # 逐段语音指令：按章切批，一次 LLM 调用处理 VOICE_INSTRUCTION_BATCH_CHAPTERS 章
    from ..core.config import get_active
    vi_enabled = bool(getattr(_settings, "VOICE_INSTRUCTION_ENABLED", True)) and get_active("tts")[0] != "minimax"
    vi_batch = max(1, int(getattr(_settings, "VOICE_INSTRUCTION_BATCH_CHAPTERS", 6) or 6))
    est_llm_calls = 0
    if not prepared:
        import math
        est_llm_calls = (
            math.ceil(total_chars / slice_size)      # 角色提取切片
            + 2                                       # 消歧（通常 1-2 批）
            + math.ceil(max(len(chapters), 1) / dlg_batch)  # 对白归属批次
            + (math.ceil(max(len(chapters), 1) / vi_batch) if vi_enabled else 0)  # 逐段语音指令批次
            + 1                                       # 音色推荐
        )

    return BuildEstimateResp(
        chapter_count=len(chapters),
        total_chars=total_chars,
        est_tts_segments=seg_count,
        est_audio_minutes=round(est_audio_sec / 60.0, 1),
        est_zip_mb=round(est_zip_mb, 1),
        est_llm_calls=est_llm_calls,
        prepared=prepared,
        has_dialogues=len(all_dialogues) > 0,
        tts_chars=tts_chars,
        price_per_char_cny=price_per_char,
        est_tts_cost_cny=round(tts_chars * price_per_char, 2),
    )


class ProjectUsageResp(BaseModel):
    """GET /projects/{id}/usage：项目累计供应商用量。"""
    llm_calls: int
    llm_chars: int
    tts_calls: int
    tts_chars: int
    # 最近若干条明细（时间倒序）
    recent: list[dict]


async def get_project_usage(project_id: str, limit: int = 20) -> ProjectUsageResp:
    from ..db.models import UsageEvent
    factory = get_session_factory()
    async with factory() as s:
        p = await s.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        stmt = select(UsageEvent).where(UsageEvent.project_id == project_id).order_by(
            UsageEvent.id.desc()
        )
        rows = list((await s.execute(stmt)).scalars().all())
    llm_calls = sum(r.calls for r in rows if r.kind == "llm")
    llm_chars = sum(r.chars for r in rows if r.kind == "llm")
    tts_calls = sum(r.calls for r in rows if r.kind == "tts")
    tts_chars = sum(r.chars for r in rows if r.kind == "tts")
    recent = [
        {
            "id": r.id,
            "kind": r.kind,
            "detail": r.detail,
            "calls": r.calls,
            "chars": r.chars,
            "build_id": r.build_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows[: max(1, min(int(limit), 100))]
    ]
    return ProjectUsageResp(
        llm_calls=llm_calls, llm_chars=llm_chars,
        tts_calls=tts_calls, tts_chars=tts_chars,
        recent=recent,
    )

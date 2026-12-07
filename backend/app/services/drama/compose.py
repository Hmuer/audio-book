"""合成：ffmpeg 图文版 / 完整版 + SRT 字幕 + sidecar（§8.7）。"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaShot
from ...db.session import get_session_factory
from ...core.mp3_util import mp3_duration_ms
from .archive import archive_in_background, set_episode_key
from .util import jload

logger = logging.getLogger(__name__)

_SIZE_BY_ASPECT = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (1080, 1080)}


def _fmt_srt_ts(ms: int) -> str:
    h = ms // 3_600_000
    m = (ms % 3_600_000) // 60_000
    s = (ms % 60_000) // 1000
    milli = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def render_srt(cues: list[tuple[int, int, str]]) -> str:
    """cues: [(start_ms, end_ms, text)] → SRT 文本（纯函数）。"""
    blocks = []
    for i, (start, end, text) in enumerate(cues, 1):
        if not text:
            continue
        blocks.append(
            f"{i}\n{_fmt_srt_ts(start)} --> {_fmt_srt_ts(end)}\n{text}\n"
        )
    return "\n".join(blocks)


def compute_cues(shots: list[DramaShot]) -> list[tuple[int, int, str]]:
    """按镜音频时长 + 镜内台词比例分配台词字幕时间戳（纯函数）。"""
    cues: list[tuple[int, int, str]] = []
    cursor_ms = 0
    for shot in shots:
        lines = jload(shot.lines_json, []) or []
        dur_ms = int(shot.duration_sec or 5) * 1000
        if shot.audio_path:
            try:
                p = Path(shot.audio_path)
                if p.is_file():
                    dur_ms = mp3_duration_ms(p.read_bytes()) or dur_ms
            except OSError:
                pass
        speaking = [ln for ln in lines if (ln.get("text") or "").strip()]
        if speaking:
            per = dur_ms / len(speaking)
            for ln in speaking:
                cues.append((cursor_ms, cursor_ms + int(per), str(ln.get("text") or "").strip()))
                cursor_ms += int(per)
        else:
            cursor_ms += dur_ms
    return cues


def _run_ffmpeg(args: list[str], cwd: Path) -> None:
    proc = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], cwd=str(cwd),
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 合成失败：{proc.stderr.strip()[:300] or '未知错误'}")


def _aspect_size(aspect_ratio: str) -> tuple[int, int]:
    return _SIZE_BY_ASPECT.get(aspect_ratio or "9:16", (720, 1280))


async def compose_storyboard_mp4(
    drama_id: str, episode_id: str, aspect_ratio: str, variant: str,
) -> str:
    """图文版合成：每镜分镜图静帧 + 该镜音频 → concat + SRT；返回产物路径。"""
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()

    w, h = _aspect_size(aspect_ratio)
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "compose"
    base.mkdir(parents=True, exist_ok=True)
    seg_dir = base / f"ep{episode_id[:8]}_{variant}"
    seg_dir.mkdir(parents=True, exist_ok=True)

    def _sync(args: list[str]):
        _run_ffmpeg(args, seg_dir)

    seg_files: list[str] = []
    for i, shot in enumerate(shots):
        seg = seg_dir / f"seg_{i:03d}.mp4"
        img = Path(shot.image_path) if shot.image_path else None
        audio = Path(shot.audio_path) if shot.audio_path else None
        if img is None or not img.is_file():
            continue
        dur = max(1, int(shot.duration_sec or 5))
        args = ["-loop", "1", "-i", str(img)]
        if audio is not None and audio.is_file():
            args += ["-i", str(audio), "-t", str(dur), "-c:v", "libx264", "-tune", "stillimage",
                     "-vf", vf, "-c:a", "aac", "-shortest", str(seg)]
        else:
            args += ["-t", str(dur), "-c:v", "libx264", "-tune", "stillimage", "-vf", vf, str(seg)]
        await asyncio.to_thread(_sync, args)
        if seg.is_file():
            seg_files.append(str(seg))

    if not seg_files:
        raise RuntimeError("没有可用于合成的分镜图")

    # concat
    list_file = seg_dir / "list.txt"
    list_file.write_text("\n".join(f"file '{Path(f).name}'" for f in seg_files), encoding="utf-8")
    out = base / f"ep{episode_id[:8]}_{variant}.mp4"
    await asyncio.to_thread(_sync, ["-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out)])
    if not out.is_file():
        raise RuntimeError("合成产物未生成")

    # SRT + sidecar
    cues = compute_cues(shots)
    srt = out.with_suffix(".srt")
    srt.write_text(render_srt(cues), encoding="utf-8")
    sidecar = out.with_suffix(".json")
    sidecar.write_text(json.dumps({
        "drama_id": drama_id, "episode_id": episode_id, "variant": variant,
        "aspect_ratio": aspect_ratio, "shot_count": len(shots),
        "prompt_version": settings.DRAMA_PROMPT_VERSION,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    # 成片后台归档；失败不影响合成结果（本地文件保留）
    archive_in_background(
        drama_id, "compose", out, filename=out.name,
        on_key=lambda k: set_episode_key(episode_id, k),
    )
    return str(out)

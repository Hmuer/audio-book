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
            # 按台词字数比例分配镜内时间（等分会把短句拖长、长句挤短，和实际语速对不上）
            weights = [max(1, len(str(ln.get("text") or "").strip())) for ln in speaking]
            total_w = sum(weights)
            for ln, w in zip(speaking, weights):
                span = int(dur_ms * w / total_w)
                cues.append((cursor_ms, cursor_ms + max(1, span), str(ln.get("text") or "").strip()))
                cursor_ms += max(1, span)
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


def _raise_if_dialogue_failed(shots: list[DramaShot]) -> None:
    """台词覆盖闸门（W97）：有镜台词没验证通过时拒绝合成，绝不静默出片。"""
    failed = [x for x in shots if (x.video_status or "") == "dialogue_failed"]
    if not failed:
        return
    details = "；".join(
        f"镜{int(x.idx or 0)}：{(x.error or '台词覆盖校验未通过')[:160]}"
        for x in failed[:6]
    )
    more = f"（共 {len(failed)} 镜）" if len(failed) > 6 else ""
    raise RuntimeError("台词覆盖校验未通过，拒绝合成" + more + "：" + details)


async def compose_storyboard_mp4(
    drama_id: str, episode_id: str, aspect_ratio: str, variant: str,
) -> str:
    """图文版合成：每镜分镜图静帧 + 该镜音频 → concat + SRT；返回产物路径。"""
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()

    _raise_if_dialogue_failed(shots)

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
            # 不用 -shortest：一场一镜 25 秒而配音可能只有 12 秒，-shortest 会把整段
            # 剪到音频长度，整集时长随之塌陷。改为定长裁剪 + apad 补静音。
            args += ["-i", str(audio), "-t", str(dur), "-c:v", "libx264", "-tune", "stillimage",
                     "-vf", vf, "-af", "apad", "-c:a", "aac", str(seg)]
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

    cues = compute_cues(shots)
    burned = _burn_subtitles_enabled() and bool(cues)
    if burned:
        await asyncio.to_thread(_burn_subtitles, out, cues, w, h)
        await asyncio.to_thread(_verify_subtitle_burn, out, cues, w, h)
    _finalize_compose(out, drama_id, episode_id, variant, aspect_ratio, shots, cues=cues)
    return str(out)


def scene_map(shots) -> list[dict]:
    """成片场映射：每场起止秒 + 拆段数 + 段间续接来源（供验收脚本精确定位场边界）。

    时间轴按 drama_shots.duration_sec 规划值累计（与合成取整一致到 0.01 秒）；
    同 scene_no 的连续镜视为同一场（一场一镜时 parts>1 表示 30+15 拆段）。
    """
    out: list[dict] = []
    cursor = 0.0
    for shot in shots:
        dur = float(int(getattr(shot, "duration_sec", 0) or 5))
        chain = getattr(shot, "chain_from_shot_id", None)
        if out and shot.scene_no and out[-1]["scene_no"] == shot.scene_no:
            item = out[-1]
            item["end_s"] = round(cursor + dur, 2)
            item["parts"] += 1
            item["shot_ids"].append(int(getattr(shot, "id", 0) or 0))
            if chain:
                item["chain_from_shot_ids"].append(int(chain))
        else:
            out.append({
                "scene_no": shot.scene_no,
                "start_s": round(cursor, 2),
                "end_s": round(cursor + dur, 2),
                "parts": 1,
                "shot_ids": [int(getattr(shot, "id", 0) or 0)],
                "chain_from_shot_ids": [int(chain)] if chain else [],
            })
            cursor += dur
            continue
        cursor += dur
    return out


# =====================================================================
# 字幕烧录（W98）：ASS 渲染 → ffmpeg ass 滤镜烧进画面 + 底部字幕区自检
# =====================================================================

_ASS_FONT = "Noto Sans CJK SC"
#: 字幕区自检阈值：底部 20% 灰度的方差低于它 → 疑似没烧上/被画面吃掉（只告警）
_SUBTITLE_MIN_VARIANCE = 120.0
_ASS_CLOSING_PUNCT = "，。！？、；：」』）】…—,.!?;:)]}"


def _burn_subtitles_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_BURN_SUBTITLES", True))


def _ass_ts(ms: int) -> str:
    """毫秒 → ASS 时间戳 H:MM:SS.cc（厘秒）。"""
    cs = max(0, int(round(int(ms) / 10)))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _char_units(ch: str) -> float:
    """排版宽度（以字号为 1em）：中文/全角 1em，ASCII 约 0.55em，空格 0.35em。"""
    if ch.isspace():
        return 0.35
    return 0.55 if ord(ch) < 128 else 1.0


def _ass_escape(text: str) -> str:
    """转义 ASS 控制符，避免台词里的 { } \\ 被当成样式标签。"""
    return (str(text or "")
            .replace("\\", "＼")
            .replace("{", "｛")
            .replace("}", "｝"))


def _wrap_subtitle_lines(text: str, max_units: float) -> list[str]:
    """按可用宽度折行；中文按 1em 计，行首不留收尾标点。"""
    lines: list[str] = []
    for para in _ass_escape(text).split("\n"):
        cur: list[str] = []
        used = 0.0
        for ch in para:
            unit = _char_units(ch)
            if cur and used + unit > max_units and ch not in _ASS_CLOSING_PUNCT:
                lines.append("".join(cur).strip())
                cur, used = [], 0.0
            cur.append(ch)
            used += unit
        if cur:
            lines.append("".join(cur).strip())
    return [x for x in lines if x]


def _split_cue(cue: tuple[int, int, str], max_units: float) -> list[tuple[int, int, str]]:
    """把一条 cue 折成 ≤2 行；超长时在同一时间窗内按字数比例拆成多条，不延长时长。"""
    start, end, text = cue
    lines = _wrap_subtitle_lines(text, max_units)
    if not lines:
        return []
    if len(lines) <= 2:
        return [(start, end, "\\N".join(lines))]
    chunks = [lines[i:i + 2] for i in range(0, len(lines), 2)]
    weights = [max(1, sum(len(x) for x in chunk)) for chunk in chunks]
    total = sum(weights)
    out: list[tuple[int, int, str]] = []
    cursor = start
    acc = 0
    for i, (chunk, weight) in enumerate(zip(chunks, weights)):
        acc += weight
        seg_end = end if i == len(chunks) - 1 else start + round((end - start) * acc / total)
        if seg_end <= cursor:
            seg_end = cursor + 1
        out.append((cursor, min(seg_end, end), "\\N".join(chunk)))
        cursor = seg_end
    return [x for x in out if x[1] > x[0]]


def subtitle_layout(w: int, h: int) -> dict:
    """按画幅算字幕排版：字号随短边、左右 24–32px、底部安全区约 h*7%。"""
    short = max(1, min(int(w), int(h)))
    font = max(28, round(short * 0.0583))  # 720 短边 → 42px（40–44 区间）
    return {
        "font_size": font,
        "outline": max(2.0, round(font * 0.06, 1)),   # 42 → 2.5px
        "shadow": max(1.0, round(font * 0.035, 1)),   # 42 → 1.5px
        "margin_lr": max(24, min(32, round(int(w) * 0.025))),
        "margin_v": max(24, round(int(h) * 0.07)),
        "max_units": max(4.0, (int(w) - 2 * max(24, min(32, round(int(w) * 0.025))))
                         / float(font)),
    }


def render_ass(cues: list[tuple[int, int, str]], w: int, h: int) -> str:
    """生成 ASS v4.00+ 字幕文本；Style 行严格 23 个字段（libass 少一个就整条丢弃）。"""
    layout = subtitle_layout(w, h)
    font = layout["font_size"]
    header = [
        "[Script Info]",
        "Title: AI Manga",
        "ScriptType: v4.00+",
        f"PlayResX: {int(w)}",
        f"PlayResY: {int(h)}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.601",
        "",
        "[V4+ Styles]",
        # 23 个字段：Name, Fontname, Fontsize, Primary, Secondary, Outline,
        # Back, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing,
        # Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR,
        # MarginV, Encoding
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        (
            f"Style: Default,{_ASS_FONT},{font},&H00FFFFFF,&H000000FF,"
            f"&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,"
            f"{layout['outline']},{layout['shadow']},2,"
            f"{layout['margin_lr']},{layout['margin_lr']},{layout['margin_v']},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events: list[str] = []
    for cue in cues:
        for start, end, text in _split_cue(cue, layout["max_units"]):
            events.append(
                f"Dialogue: 0,{_ass_ts(start)},{_ass_ts(end)},Default,,0,0,0,,{text}"
            )
    return "\n".join(header + events) + "\n"


def _burn_subtitles(out: Path, cues: list[tuple[int, int, str]], w: int, h: int) -> Path | None:
    """用 ass 滤镜把字幕烧进成片（libx264 crf20 veryfast 重编码）；无 cue 直接跳过。"""
    if not cues:
        return None
    ass = out.with_suffix(".ass")
    ass.write_text(render_ass(cues, w, h), encoding="utf-8")
    tmp = out.with_name(out.stem + ".burn.mp4")
    # 用相对文件名 + cwd=out.parent，规避 ass 滤镜里路径的冒号/反斜杠转义问题
    _run_ffmpeg([
        "-i", out.name,
        "-vf", f"ass={ass.name}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
        tmp.name,
    ], out.parent)
    if not tmp.is_file():
        raise RuntimeError("字幕烧录产物未生成")
    tmp.replace(out)
    return ass


def _subtitle_region_variance(video: Path, t_sec: float, w: int, h: int) -> float | None:
    """抽一帧，算底部 20% 区域的灰度方差（字幕白字+描边会显著拉高方差）。"""
    crop_h = max(2, int(int(h) * 0.2))
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t_sec):.3f}", "-i", str(video),
         "-frames:v", "1", "-vf",
         f"crop={int(w)}:{crop_h}:0:{int(h) - crop_h},format=gray",
         "-f", "rawvideo", "-"],
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    import statistics

    return float(statistics.pvariance(proc.stdout))


def _verify_subtitle_burn(video: Path, cues: list[tuple[int, int, str]], w: int, h: int,
                          *, offset_s: float = 0.0) -> None:
    """烧录自检：在最长 cue 的时间中点抽帧，看底部字幕区是否不是纯背景（只告警）。"""
    if not cues:
        return
    start, end, _text = max(cues, key=lambda c: c[1] - c[0])
    mid = offset_s + (start + end) / 2000.0
    var = _subtitle_region_variance(video, mid, w, h)
    if var is None:
        logger.warning("[drama] 字幕自检：抽帧失败 video=%s t=%.2fs", video.name, mid)
        return
    if var < _SUBTITLE_MIN_VARIANCE:
        logger.warning(
            "[drama] 字幕自检可疑：底部 20%% 方差 %.1f < %.1f video=%s t=%.2fs "
            "（可能未烧上或字幕区被画面占满）",
            var, _SUBTITLE_MIN_VARIANCE, video.name, mid,
        )
    else:
        logger.info("[drama] 字幕自检通过：底部方差 %.1f video=%s t=%.2fs",
                    var, video.name, mid)


def _finalize_compose(
    out: Path, drama_id: str, episode_id: str, variant: str,
    aspect_ratio: str, shots: list[DramaShot],
    cues: list[tuple[int, int, str]] | None = None,
) -> None:
    """SRT + sidecar + 后台归档（图文版 / 完整版共用，行为与旧版一致）。"""
    if cues is None:
        cues = compute_cues(shots)
    srt = out.with_suffix(".srt")
    srt.write_text(render_srt(cues), encoding="utf-8")
    sidecar = out.with_suffix(".json")
    sidecar.write_text(json.dumps({
        "drama_id": drama_id, "episode_id": episode_id, "variant": variant,
        "aspect_ratio": aspect_ratio, "shot_count": len(shots),
        "shot_mode": settings.DRAMA_SHOT_MODE,
        "total_planned_s": round(sum(int(x.duration_sec or 5) for x in shots), 2),
        "scenes": scene_map(shots),
        "prompt_version": settings.DRAMA_PROMPT_VERSION,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    # 成片后台归档；失败不影响合成结果（本地文件保留）
    archive_in_background(
        drama_id, "compose", out, filename=out.name,
        on_key=lambda k: set_episode_key(episode_id, k),
    )


# =====================================================================
# 完整版合成：分镜视频（缺失/损坏回退静帧）+ TTS + 字幕（§8.7）
# =====================================================================

_COMPOSE_FPS = 24
_AUDIO_MODES = ("mix", "tts_only", "video_only")
# 终混目标：约 -16 LUFS，true peak ≤ -1 dBTP（行业交付标准）
_LOUDNORM_FILTER = "loudnorm=I=-16:TP=-1:LRA=11"
# mix 有对白时环境底的基础音量（再经 sidechaincompress 在对白出现时自动下压）
_DUCK_ENV_VOLUME = 0.35


def _compose_audio_mode() -> str:
    # 默认 video_only：成片只用视频自带对白，不混 TTS、不做 ducking。
    mode = str(getattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "video_only") or "").strip().lower()
    if mode not in _AUDIO_MODES:
        logger.warning("[drama] 未知 DRAMA_COMPOSE_AUDIO_MODE=%r，按 video_only 处理", mode)
        return "video_only"
    return mode


def _ffprobe_media(path: Path) -> dict:
    """探测媒体流与时长；损坏/不可解析时抛 RuntimeError。"""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:200] or "ffprobe 失败")
    data = json.loads(proc.stdout or "{}")
    types = [s.get("codec_type") for s in (data.get("streams") or [])]
    try:
        dur = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    return {"has_video": "video" in types, "has_audio": "audio" in types, "duration_s": dur}


def _measure_loudness(path: Path) -> dict | None:
    """读成片整体响度（loudnorm 分析模式，只解码不写文件）；失败返回 None。"""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
             "-af", f"{_LOUDNORM_FILTER}:print_format=json", "-f", "null", "-"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return None
        text = proc.stderr or ""
        start, end = text.rfind("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        return json.loads(text[start:end + 1])
    except Exception:  # noqa: BLE001
        return None


def _build_video_segment(
    seg: Path, media: Path, *, is_image: bool, dur: int, has_video_audio: bool,
    tts: Path | None, audio_mode: str, vf: str,
) -> None:
    """生成统一规格的完整版单镜片段（24fps / yuv420p / 时长=dur，音轨按模式）。"""
    use_tts = bool(tts is not None and audio_mode != "video_only")
    use_video_audio = bool(has_video_audio and audio_mode != "tts_only")
    # mix 且有对白时环境底先压低，再经侧链压缩在对白出现时自动降低；无对白保留原音轨
    video_vol = (
        _DUCK_ENV_VOLUME
        if (audio_mode == "mix" and use_tts and has_video_audio) else 1.0
    )

    inputs: list[str] = (["-loop", "1", "-i", str(media)] if is_image else ["-i", str(media)])
    if use_tts:
        inputs += ["-i", str(tts)]

    vchain = (
        f"[0:v]{vf},fps={_COMPOSE_FPS},setsar=1,format=yuv420p,"
        f"tpad=stop_mode=clone:stop_duration={dur},trim=duration={dur},setpts=PTS-STARTPTS[v]"
    )
    chains = [vchain]
    labels: list[str] = []
    if use_video_audio:
        chains.append(
            f"[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=duration={dur},apad=whole_dur={dur},atrim=duration={dur},"
            f"asetpts=N/SR/TB,volume={video_vol}[va]"
        )
        labels.append("[va]")
    if use_tts:
        chains.append(
            f"[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=duration={dur},apad=whole_dur={dur},atrim=duration={dur},"
            f"asetpts=N/SR/TB,volume=1.0[ta]"
        )
        labels.append("[ta]")

    # mix 且有对白：用 TTS 作为侧链对白触发环境底下压（ducking），再与对白混合
    ducking = bool(audio_mode == "mix" and use_tts and use_video_audio)
    if ducking:
        chains.append("[ta]asplit=2[ta_side][ta_mix]")
        chains.append(
            "[va][ta_side]sidechaincompress=threshold=0.05:ratio=6:"
            "attack=20:release=400[ducked]"
        )
        chains.append(
            "[ducked][ta_mix]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[a]"
        )
    elif len(labels) == 2:
        chains.append("[va][ta]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[a]")
    elif labels:
        chains.append(f"{labels[0]}anull[a]")
    else:
        chains.append(
            f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration={dur}[a]"
        )

    args = [
        *inputs,
        "-filter_complex", ";".join(chains),
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-r", str(_COMPOSE_FPS), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-t", str(dur),
    ]
    if is_image:
        args += ["-tune", "stillimage"]
    args.append(str(seg))
    _run_ffmpeg(args, seg.parent)


def _master_audio(out: Path) -> None:
    """终混后处理：全片响度标准化到 -16 LUFS / TP -1 dBTP（视频流直接拷贝）。"""
    tmp = out.with_name(out.stem + ".master.mp4")
    _run_ffmpeg([
        "-i", str(out),
        "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "copy",
        "-af", _LOUDNORM_FILTER,
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        str(tmp),
    ], out.parent)
    if not tmp.is_file():
        raise RuntimeError("响度标准化产物未生成")
    tmp.replace(out)


async def compose_video_mp4(
    drama_id: str, episode_id: str, aspect_ratio: str, variant: str = "full",
) -> str:
    """完整版合成：每镜优先分镜视频，缺失/损坏回退静帧；音轨按 DRAMA_COMPOSE_AUDIO_MODE。"""
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()

    _raise_if_dialogue_failed(shots)

    w, h = _aspect_size(aspect_ratio)
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "compose"
    base.mkdir(parents=True, exist_ok=True)
    seg_dir = base / f"ep{episode_id[:8]}_{variant}"
    seg_dir.mkdir(parents=True, exist_ok=True)
    audio_mode = _compose_audio_mode()

    seg_files: list[str] = []
    checks: list[dict] = []
    uses_tts = audio_mode != "video_only"
    uses_video_audio = audio_mode != "tts_only"
    for i, shot in enumerate(shots):
        seg = seg_dir / f"seg_{i:03d}.mp4"
        dur = max(1, int(shot.duration_sec or 5))
        audio = Path(shot.audio_path) if shot.audio_path else None
        # video_only 下 TTS 文件完全不参与合成，也不读取/校验（省 IO、避免误报）
        tts = audio if (uses_tts and audio is not None and audio.is_file()) else None
        tts_ms = 0
        if tts is not None:
            try:
                tts_ms = mp3_duration_ms(tts.read_bytes())
            except OSError:
                tts_ms = 0
            if tts_ms > dur * 1000 + 100:
                logger.warning(
                    "[drama] TTS 长于段长，已截断：shot=%s tts_ms=%d dur=%ds",
                    shot.id, tts_ms, dur,
                )

        img = Path(shot.image_path) if shot.image_path else None
        video = Path(shot.video_path) if shot.video_path else None
        if video is not None and not video.is_file():
            video = None
        # 先探测一次：既用于选择片段构建方式，也用于音轨存在性检查
        info: dict | None = None
        if video is not None:
            try:
                info = await asyncio.to_thread(_ffprobe_media, video)
                if not info.get("has_video"):
                    raise RuntimeError("无视频流")
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "[drama] 单镜视频损坏/不可用，回退静帧 shot=%s path=%s: %s: %s",
                    shot.id, video, type(e).__name__, e,
                )
                info = None

        # 音轨检查口径跟着模式走：video_only 看视频有没有音轨，其它模式看 TTS 时长。
        video_has_audio = bool(info and info.get("has_audio"))
        audio_exist = (video_has_audio if uses_video_audio else False) or bool(tts)
        flags: list[str] = []
        if not audio_exist:
            flags.append("no_audio")
        elif uses_tts and tts_ms:
            if tts_ms > dur * 1000 * 0.9:
                flags.append("overlong")
            if tts_ms < dur * 1000 * 0.3:
                flags.append("short")
        checks.append({
            "idx": shot.idx, "shot_ms": dur * 1000, "tts_ms": tts_ms,
            "video_has_audio": (video_has_audio if info is not None else None),
            "audio_exist": audio_exist, "flags": flags,
        })

        built = False
        if video is not None and info is not None:
            await asyncio.to_thread(
                _build_video_segment, seg, video, is_image=False, dur=dur,
                has_video_audio=video_has_audio, tts=tts,
                audio_mode=audio_mode, vf=vf,
            )
            built = seg.is_file()

        if not built:
            if img is None or not img.is_file():
                logger.warning("[drama] 该镜既无可用视频也无分镜图，跳过 shot=%s", shot.id)
                continue
            await asyncio.to_thread(
                _build_video_segment, seg, img, is_image=True, dur=dur,
                has_video_audio=False, tts=tts, audio_mode=audio_mode, vf=vf,
            )
            built = seg.is_file()

        if built:
            seg_files.append(str(seg))

    if not seg_files:
        raise RuntimeError("没有可用于合成的分镜视频/图片")

    list_file = seg_dir / "list.txt"
    list_file.write_text("\n".join(f"file '{Path(f).name}'" for f in seg_files), encoding="utf-8")
    out = base / f"ep{episode_id[:8]}_{variant}.mp4"
    await asyncio.to_thread(
        _run_ffmpeg,
        ["-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out)],
        seg_dir,
    )
    if not out.is_file():
        raise RuntimeError("合成产物未生成")

    # 字幕烧录（W98）：在 concat 之后、终混之前把 ASS 烧进画面（无 cue 不重编码）
    cues = compute_cues(shots)
    burned = _burn_subtitles_enabled() and bool(cues)
    if burned:
        await asyncio.to_thread(_burn_subtitles, out, cues, w, h)

    # 终混：全片响度标准化（-16 LUFS / TP -1 dBTP），再做交付
    await asyncio.to_thread(_master_audio, out)
    _finalize_compose(out, drama_id, episode_id, variant, aspect_ratio, shots, cues=cues)
    if burned:
        await asyncio.to_thread(_verify_subtitle_burn, out, cues, w, h)

    # 每集合成后一条审计日志：各镜音频时长/超长过短 + 终混整体响度
    loud = await asyncio.to_thread(_measure_loudness, out)
    try:
        total_s = float(_ffprobe_media(out).get("duration_s") or 0.0)
    except Exception:  # noqa: BLE001
        total_s = 0.0
    if uses_tts:
        shot_desc = ",".join(
            f"#{c['idx']}:{c['tts_ms'] / 1000:.1f}/{c['shot_ms'] / 1000:.1f}s"
            + (f"({'+'.join(c['flags'])})" if c["flags"] else "")
            for c in checks
        )
    else:
        # video_only：没有 TTS 时长可报，报视频音轨是否存在（no_audio 即静音镜）
        shot_desc = ",".join(
            f"#{c['idx']}:audio={'on' if c['audio_exist'] else 'off'}"
            f"/{c['shot_ms'] / 1000:.1f}s"
            + (f"({'+'.join(c['flags'])})" if c["flags"] else "")
            for c in checks
        )
    if loud:
        logger.info(
            "[drama] 终混合成完成 ep=%s mode=%s segs=%d dur=%.2fs "
            "loudness=%s LUFS tp=%s dBTP shots=[%s]",
            episode_id[:8], audio_mode, len(seg_files), total_s,
            loud.get("input_i"), loud.get("input_tp"), shot_desc,
        )
    else:
        logger.info(
            "[drama] 终混合成完成 ep=%s mode=%s segs=%d dur=%.2fs loudness=未知 shots=[%s]",
            episode_id[:8], audio_mode, len(seg_files), total_s, shot_desc,
        )
    return str(out)

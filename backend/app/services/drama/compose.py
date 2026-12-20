"""合成：ffmpeg 图文版 / 完整版 + SRT 字幕 + sidecar（§8.7）。"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from ...core.mp3_util import mp3_duration_ms
from . import dialogue_check, image_qa, postcheck, qa_gates
from . import names as names_mod
from .archive import archive_in_background, set_episode_key
from .freeze import ensure_project_writable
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


#: 字幕时间轴的对齐标记（W184）：写进 cue / compose 任务进度 / 成片侧车
ALIGN_ASR = "asr_aligned"
ALIGN_PARTIAL = "partial_fallback"
ALIGN_PLANNED = "planned_fallback"

#: 一句字幕最短展示时长（毫秒）；不与下一句重叠、不越镜窗
_CUE_MIN_DISPLAY_MS = 700
#: 对齐起点贴近镜窗尾部到这个程度以上，视为「这句不在本镜」→ 整镜回退
_CUE_MIN_WINDOW_MS = 200
#: 允许 ASR 段起点略微出窗（VAD 边界抖动）再钳制
_CUE_WINDOW_TOLERANCE_MS = 250
#: ASR 时间轴与比例法差异告警阈值（秒）
_CUE_DRIFT_WARN_SECONDS = 1.5


def _shot_lines_meta(shot) -> list[dict]:
    lines = jload(shot.lines_json, []) or []
    out: list[dict] = []
    for line in lines:
        text = str((line or {}).get("text") or "").strip()
        if not text:
            continue
        speaker = (line or {}).get("speaker_asset_id")
        out.append({"text": text, "narration": not bool(int(speaker or 0))})
    return out


def _proportional_shot_cues(lines: list[dict], dur_ms: int) -> list[dict]:
    """镜内按字数比例铺时间（旧行为，保留为 fallback）；返回**镜内相对**时间。"""
    out: list[dict] = []
    if not lines:
        return out
    weights = [max(1, len(x["text"])) for x in lines]
    total_w = sum(weights)
    local = 0
    for line, weight in zip(lines, weights):
        span = int(dur_ms * weight / total_w)
        out.append({"start_ms": local, "end_ms": local + max(1, span),
                    "text": line["text"], "narration": line["narration"]})
        local += max(1, span)
    return out


def _shot_cues_aligned(shot, segments: list[dict] | None,
                       dur_ms: int) -> list[dict] | None:
    """镜级单调对齐（W184 核心）：返回**镜内相对** cue；对齐不可信返回 None。

    - 只用本镜的 ASR 段落，禁止跨镜贪心（跨镜会把重复短语错配）；
    - 任一句覆盖率 < 0.45 / 起点已出镜窗 → 整镜判不可信（调用方回退比例法）；
    - 对齐后做「不越镜窗 + 镜内不重叠 + 最短展示时长」规范化，字幕不会消失或错位。
    """
    lines = _shot_lines_meta(shot)
    if not lines:
        return []
    usable = [
        {"start_ms": int(x.get("start_ms") or 0), "end_ms": int(x.get("end_ms") or 0),
         "text": str(x.get("text") or "").strip()}
        for x in (segments or [])
        if str(x.get("text") or "").strip()
        and int(x.get("end_ms") or 0) > int(x.get("start_ms") or 0)
    ]
    if not usable:
        return None
    results = qa_gates.align_shot_monotonic_v1(
        [x["text"] for x in lines], usable, stop_on_fail=True,
    )
    if any(not r.get("matched") for r in results):
        return None

    spans: list[dict] = []
    for line, res in zip(lines, results):
        rel_start = res.get("seg_start_ms")
        rel_end = res.get("seg_end_ms")
        if rel_start is None or rel_end is None:
            return None
        rel_start, rel_end = int(rel_start), int(rel_end)
        # 单句被切到镜外：起点已在窗外（含容差）或贴到窗尾 → 该镜对齐不可信
        if rel_start < -_CUE_WINDOW_TOLERANCE_MS or rel_start >= dur_ms:
            return None
        if dur_ms - min(max(0, rel_start), dur_ms) < _CUE_MIN_WINDOW_MS:
            return None
        rel_start = min(max(0, rel_start), dur_ms)
        rel_end = min(max(rel_start + 1, rel_end), dur_ms)
        spans.append({"start_ms": rel_start, "end_ms": rel_end,
                      "text": line["text"], "narration": line["narration"]})

    # 镜内单调不重叠（ASR 段理论上已单调，这里显式兜脏数据）
    prev_end = 0
    for span in spans:
        if span["start_ms"] < prev_end:
            span["start_ms"] = prev_end
        if span["end_ms"] <= span["start_ms"]:
            span["end_ms"] = span["start_ms"] + 1
        prev_end = span["end_ms"]
    # 最短展示时长：能延长就延长，但不压下一句起点、不越镜窗
    for i, span in enumerate(spans):
        limit = spans[i + 1]["start_ms"] if i + 1 < len(spans) else dur_ms
        want = min(span["start_ms"] + _CUE_MIN_DISPLAY_MS, limit, dur_ms)
        span["end_ms"] = max(span["end_ms"], want)
    return spans


def compute_cues_from_asr(shots: list[DramaShot], asr_map: dict | None = None,
                          bases: dict | None = None) -> list[dict]:
    """整集字幕时间轴：**逐镜**单调对齐真实语音，对齐不上才回退比例法。

    `asr_map` 必须是「观众实际听到的那条音轨」的段落：视频原生对白片用镜视频，
    TTS 片用 `shot.audio_path`（选择逻辑见 `_alignment_media`）。
    `bases` 用实际合成片段时长累加，避免舍入漂移。每条 cue 带：
    `{start_ms, end_ms, text, narration, source, alignment}`，
    其中 `alignment` 为 `asr_aligned` / `planned_fallback`（W184 要求的显式标记）。
    """
    asr_map = asr_map or {}
    bases = bases or {}
    out: list[dict] = []
    cursor_ms = 0
    for shot in shots:
        info = bases.get(shot.id) or {}
        dur_ms = int(info.get("duration_ms") or 0) or int(shot.duration_sec or 5) * 1000
        base_ms = int(info.get("base_ms", cursor_ms))
        lines = _shot_lines_meta(shot)
        local = _shot_cues_aligned(shot, asr_map.get(shot.id), dur_ms)
        if local is not None:
            for cue in local:
                out.append({
                    "start_ms": base_ms + cue["start_ms"],
                    "end_ms": base_ms + min(cue["end_ms"], dur_ms),
                    "text": cue["text"],
                    "narration": cue["narration"],
                    "source": "asr",
                    "alignment": ALIGN_ASR,
                    "shot_id": shot.id,
                })
        else:
            for cue in _proportional_shot_cues(lines, dur_ms):
                out.append({
                    "start_ms": base_ms + cue["start_ms"],
                    "end_ms": base_ms + cue["end_ms"],
                    "text": cue["text"],
                    "narration": cue["narration"],
                    "source": "proportional",
                    "alignment": ALIGN_PLANNED,
                    "shot_id": shot.id,
                })
        cursor_ms = base_ms + dur_ms
    return out


def _planned_cue_bases(shots: list[DramaShot]) -> dict:
    """无实测片段时长时的基址：优先 TTS mp3 真实时长，否则规划时长（旧行为）。"""
    bases: dict = {}
    cursor = 0
    for shot in shots:
        dur_ms = int(shot.duration_sec or 5) * 1000
        if getattr(shot, "audio_path", None):
            try:
                p = Path(shot.audio_path)
                if p.is_file():
                    dur_ms = mp3_duration_ms(p.read_bytes()) or dur_ms
            except OSError:
                pass
        bases[shot.id] = {"base_ms": cursor, "duration_ms": dur_ms}
        cursor += dur_ms
    return bases


def compute_cues_meta(shots: list[DramaShot], *,
                      segments: dict | None = None,
                      bases: dict | None = None,
                      audio_mode: str | None = None,
                      allow_transcribe: bool = False) -> list[dict]:
    """整集字幕 cue（含说话人分档）；**跟真实语音对齐**，旧的比例法只做回退。

    - `segments` 给了就直用（调用方已按音源模式取好）；否则按音源读 ASR 缓存；
    - `allow_transcribe=True` 才在缓存缺失时本地转写（CPU、零费用，compose 用）；
    - 无音源/无 ASR/对不齐 → 逐镜回退比例法，并写 `alignment=planned_fallback`。
    """
    if segments is None:
        segments = {}
        mode = audio_mode or _compose_audio_mode()
        for shot in shots:
            media = _alignment_media(shot, mode)
            if media is None:
                continue
            segs = _load_shot_segments(media, allow_transcribe=allow_transcribe)
            if segs:
                segments[shot.id] = segs
    bases = bases or _planned_cue_bases(shots)
    cues = compute_cues_from_asr(shots, segments, bases)
    return [
        {k: c[k] for k in ("start_ms", "end_ms", "text", "narration", "source", "alignment")}
        for c in cues
    ]


def compute_cues(shots: list[DramaShot], **kwargs) -> list[tuple[int, int, str]]:
    """SRT 用的三元组视图（与 compute_cues_meta 同一条时间轴，W184 起走真实对齐）。"""
    return [(c["start_ms"], c["end_ms"], c["text"]) for c in compute_cues_meta(shots, **kwargs)]


def _alignment_media(shot, audio_mode: str) -> Path | None:
    """选「观众实际听到的对白音轨」对应文件。

    - `video_only`：成片只用视频自带对白 → 镜视频；
    - `tts_only` / `mix`：对白来自 TTS → `audio_path` 的 mp3（缺失才退回视频音轨，
      因为那种情况下合成实际用的就是视频音轨）。
    """
    if audio_mode != "video_only":
        tts = Path(shot.audio_path) if getattr(shot, "audio_path", None) else None
        if tts is not None and tts.is_file():
            return tts
    video = Path(shot.video_path) if getattr(shot, "video_path", None) else None
    return video if video is not None and video.is_file() else None


def _load_shot_segments(media: Path, *, allow_transcribe: bool) -> list[dict] | None:
    """读 ASR 缓存；`allow_transcribe` 时本地转写（faster-whisper CPU，零费用）。"""
    cached = dialogue_check.load_cached_segments(media)
    if cached is not None:
        return cached
    if not allow_transcribe:
        return None
    try:
        return dialogue_check.transcribe_segments(media) or None
    except Exception as e:  # noqa: BLE001  模型缺失/解码失败 → 该镜回退比例法
        logger.warning("[drama] 字幕对齐转写失败 file=%s: %s: %s",
                       media.name, type(e).__name__, e)
        return None


async def _load_alignment_segments(shots: list) -> tuple[dict, dict]:
    """按音源模式取整集 ASR 段落（缓存优先，缺失则本地转写）；返回 (segments, 摘要)。"""
    mode = _compose_audio_mode()
    segments: dict = {}
    transcribed: list[str] = []
    missing: list[str] = []
    for shot in shots:
        media = _alignment_media(shot, mode)
        if media is None:
            missing.append(str(getattr(shot, "id", "")))
            continue
        cached = dialogue_check.load_cached_segments(media)
        segs = cached
        if segs is None:
            segs = await asyncio.to_thread(
                _load_shot_segments, media, allow_transcribe=True,
            )
            if segs:
                transcribed.append(media.name)
        if segs:
            segments[shot.id] = segs
    info = {
        "audio_mode": mode,
        "shots": len(shots),
        "aligned_sources": len(segments),
        "transcribed": transcribed[:20],
        "missing_media": missing[:20],
    }
    return segments, info



def _warn_cue_drift(episode_id: str, shots: list[DramaShot], asr_map: dict,
                    bases: dict, cues: list[dict]) -> None:
    """自检：ASR 时间轴与比例法差异 >1.5 秒记 warning，便于发现整体错乱。"""
    if not any(x.get("source") == "asr" for x in cues):
        return
    baseline = compute_cues_from_asr(shots, {}, bases)
    drifted: list[str] = []
    for got, plan in zip(cues, baseline):
        diff = abs(got["start_ms"] - plan["start_ms"]) / 1000.0
        if diff > _CUE_DRIFT_WARN_SECONDS:
            drifted.append(
                f"「{got['text'][:16]}」ASR {got['start_ms'] / 1000:.1f}s vs "
                f"比例法 {plan['start_ms'] / 1000:.1f}s（差 {diff:.1f}s）"
            )
    if drifted:
        logger.warning(
            "[drama] 字幕时间轴校验：%d 条 cue 与比例法差异 >%.1fs ep=%s；示例：%s",
            len(drifted), _CUE_DRIFT_WARN_SECONDS, episode_id[:8], "；".join(drifted[:3]),
        )


async def _segment_bases(pairs: list[tuple]) -> dict:
    """按实际合成片段时长累加基址：`{shot.id: {base_ms, duration_ms}}`。"""
    bases: dict = {}
    cursor = 0
    for shot, seg in pairs:
        dur_ms = 0
        try:
            info = await asyncio.to_thread(_ffprobe_media, Path(seg))
            dur_ms = int(round(float(info.get("duration_s") or 0.0) * 1000))
        except Exception as e:  # noqa: BLE001  探测失败退回规划时长，不阻断合成
            logger.warning("[drama] 片段时长探测失败 seg=%s: %s: %s",
                           Path(seg).name, type(e).__name__, e)
        if dur_ms <= 0:
            dur_ms = int(shot.duration_sec or 5) * 1000
        bases[shot.id] = {"base_ms": cursor, "duration_ms": dur_ms}
        cursor += dur_ms
    return bases


async def _build_episode_cues(pairs: list[tuple], episode_id: str,
                               bases: dict | None = None) -> tuple[list[dict], dict]:
    """整集字幕时间轴：对齐**观众实际听到的那条音轨**，逐镜回退比例法。

    返回 `(cues, alignment_summary)`；对齐摘要写进 compose 任务进度与成片侧车，
    用于事后核对「这一集是真实对齐还是回退」。
    """
    shots = [shot for shot, _seg in pairs]
    bases = bases or await _segment_bases(pairs)
    segments, info = await _load_alignment_segments(shots)
    cues = compute_cues_from_asr(shots, segments, bases)
    _warn_cue_drift(episode_id, shots, segments, bases, cues)
    aligned = sorted({c["shot_id"] for c in cues
                      if c.get("alignment") == ALIGN_ASR})
    fallback = sorted({c["shot_id"] for c in cues
                       if c.get("alignment") == ALIGN_PLANNED})
    if cues and not fallback:
        marker = ALIGN_ASR
    elif aligned:
        marker = ALIGN_PARTIAL
    else:
        marker = ALIGN_PLANNED
    info = {
        **info,
        "segments": segments,
        "alignment": marker,
        "cue_count": len(cues),
        "aligned_shots": len(aligned),
        "fallback_shots": len(fallback),
    }
    if marker != ALIGN_ASR:
        logger.warning(
            "[drama] 字幕对齐回退 ep=%s alignment=%s aligned=%d fallback=%d "
            "（音源=%s，转写缺失=%d）",
            episode_id[:8], marker, len(aligned), len(fallback),
            info.get("audio_mode"), len(info.get("missing_media") or []),
        )
    return cues, info


async def _qa_gate_inputs(
    pairs: list[tuple], meta: list[dict], bases: dict,
    shot_segments: dict | None = None,
) -> tuple[list[dict], dict, dict, str | None]:
    """构造 G1 输入：带 shot_id 的整集 cue、每镜 ASR 段、每镜基址。"""
    order = [shot.id for shot, _seg in pairs]
    cues: list[dict] = []
    for cue in meta:
        shot_id = cue.get("shot_id")
        if shot_id is None:
            start = int(cue.get("start_ms") or 0)
            for sid in order:
                info = bases.get(sid) or {}
                base = int(info.get("base_ms") or 0)
                dur = int(info.get("duration_ms") or 0)
                if base <= start < base + dur:
                    shot_id = sid
                    break
        cues.append({**cue, "shot_id": shot_id})
    segments: dict = {}
    asr_error: str | None = None
    try:
        if shot_segments is not None:
            # W184：G1/G2 与字幕对齐必须用同一条音轨，否则偏差口径失真
            segments = {shot.id: list(shot_segments.get(shot.id) or [])
                        for shot, _seg in pairs}
        else:
            for shot, _seg in pairs:
                video = Path(shot.video_path) if shot.video_path else None
                if video is not None and video.is_file():
                    segments[shot.id] = dialogue_check.load_cached_segments(video) or []
                else:
                    segments[shot.id] = []
    except Exception as e:  # noqa: BLE001  ASR 环境异常 → G1 unknown，不阻断
        asr_error = f"{type(e).__name__}: {e}"
    shot_bases = {
        sid: int((info or {}).get("base_ms") or 0) for sid, info in bases.items()
    }
    return cues, segments, shot_bases, asr_error


def _qa_line_texts(shots) -> list[str]:
    """G2 输入：本集所有实际口播台词（引号内文本由 gate 自己提取中性化）。"""
    out: list[str] = []
    for shot in shots:
        for line in (jload(shot.lines_json, []) or []):
            text = str((line or {}).get("text") or "").strip()
            if text:
                out.append(text)
    return out


def _qa_scene_descs(shots) -> list[str]:
    """G2 输入：本集各镜 scene_desc（中性化后用于判定「把场景描述念出来」）。"""
    out: list[str] = []
    for shot in shots:
        desc = str(getattr(shot, "scene_desc", "") or "").strip()
        if desc:
            out.append(desc)
    return out


async def _write_qa_report(
    *, drama_id: str, episode_id: str, out: Path, pairs: list, meta: list,
    cue_bases: dict, shots: list, shot_segments: dict | None = None,
    alignment: dict | None = None, variant: str = "full",
) -> dict | None:
    """W174-B/W175：G1+G2+G3+G5 报告 → sidecar + compose 任务 progress。

    QA 失败绝不影响出片，但报告缺没缺由 `postcheck.qa_report_state` 在 pipeline
    侧复核；这里只负责尽力写出并留 warning（契约 §3.4：写失败不得标 composed）。
    """
    qa_key = f"drama/{drama_id}/compose/{out.name}"
    try:
        # W304：缺件清单（三态优先于一切）。只看本集字段 + 本地产物/远端对象，不读当前脚本。
        from ...db.models import DramaEpisode
        from ...db.session import get_session_factory
        from . import completeness, scenes as scenes_mod

        async with get_session_factory()() as _s:
            _ep = await _s.get(DramaEpisode, episode_id)
            _scenes_raw = getattr(_ep, "scenes_json", None) if _ep is not None else None
            _compose_key = getattr(_ep, "compose_key", None) if _ep is not None else None
        _snapshot = scenes_mod.load_snapshot(_scenes_raw) or None
        _ep_stub = type("_EpStub", (), {
            "id": episode_id, "scenes_json": _scenes_raw,
            "compose_key": _compose_key,
            "script_json": getattr(_ep, "script_json", None) if _ep is not None else None,
            "created_at": getattr(_ep, "created_at", None) if _ep is not None else None,
            "updated_at": getattr(_ep, "updated_at", None) if _ep is not None else None,
        })()
        # W304：完整核验（9 项必备件，按产品口径「先坏后缺」）；合成时 qa_report 记为 present
        inspection = await completeness.inspect_episode(
            drama_id=drama_id, episode=_ep_stub, shots=shots, variant=variant,
            composing=True,
        )
        missing_items = [x for x in inspection["items"]
                         if x["state"] in ("missing", "unverifiable")]
        qa_cues, qa_segments, qa_shot_bases, qa_asr_error = await _qa_gate_inputs(
            pairs, meta, cue_bases, shot_segments=shot_segments,
        )
        frame_stats = await asyncio.to_thread(postcheck.probe_frame_stats, out)
        freeze_spans, freeze_error = await asyncio.to_thread(
            postcheck.detect_freezes, out,
            duration_seconds=(frame_stats or {}).get("duration_seconds"),
        )
        if freeze_error:
            logger.warning("[drama] G5 静帧探测不可用 ep=%s: %s", episode_id[:8], freeze_error)
        report = postcheck.build_qa_report(
            video=out, episode_id=episode_id, compose_key=qa_key,
            evidence_path=f"{qa_key}.qa.json",
            cues=qa_cues, shot_segments=qa_segments, shot_bases=qa_shot_bases,
            asr_error=qa_asr_error,
            line_texts=_qa_line_texts(shots), scene_descs=_qa_scene_descs(shots),
            g5=True, frame_stats=frame_stats, freeze_spans=freeze_spans,
            g5_error=freeze_error,
            missing_items=missing_items, shots_snapshot=_snapshot,
            inspection=inspection, defects=inspection.get("defects") or [],
        )
        postcheck.write_qa_report(out, report)
        # W184：对齐摘要与 qa_report 同一事务写进 compose 任务进度（合并式，不覆盖）
        await postcheck.attach_qa_report(
            episode_id, report,
            extra_progress={"alignment": alignment} if alignment else None,
        )
        return report
    except Exception as e:  # noqa: BLE001  QA 写失败不阻断合成，留 warning
        logger.warning("[drama] qa_report 生成/写入失败 ep=%s: %s: %s",
                       episode_id[:8], type(e).__name__, e)
        return None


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
        # W246：冻结守卫（合成=产出新媒体）
        await ensure_project_writable(s, drama_id, "合成出片")
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        # W399：合成前扫描残留占位符（NAMING_ENABLED=false 同样拦）
        project = await s.get(DramaProject, drama_id)
        episode = await s.get(DramaEpisode, episode_id)
        if project is not None and episode is not None:
            residues = await names_mod.episode_placeholder_residue(
                s, project, episode, list(shots),
            )
            if residues:
                raise names_mod.PlaceholderResidue(residues)

    _raise_if_dialogue_failed(shots)

    # W213：IQ1 规格不合格/质检 blocked 的镜头不许静默丢镜，直接拦下合成
    media_issues = await image_qa.compose_media_issues(shots, allow_video=False)
    if media_issues:
        raise image_qa.ComposeMediaInvalid(
            "分镜图不可用，已阻止合成：" + "；".join(
                f"第{i.get('idx')}镜：{i.get('reason')}" for i in media_issues[:5]
            )
        )

    w, h = _aspect_size(aspect_ratio)
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "compose"
    base.mkdir(parents=True, exist_ok=True)
    seg_dir = base / f"ep{episode_id[:8]}_{variant}"
    seg_dir.mkdir(parents=True, exist_ok=True)

    def _sync(args: list[str]):
        _run_ffmpeg(args, seg_dir)

    pairs: list[tuple] = []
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
            pairs.append((shot, seg))

    if not pairs:
        raise RuntimeError("没有可用于合成的分镜图")

    # concat
    seg_files = [str(seg) for _shot, seg in pairs]
    list_file = seg_dir / "list.txt"
    list_file.write_text("\n".join(f"file '{Path(f).name}'" for f in seg_files), encoding="utf-8")
    out = base / f"ep{episode_id[:8]}_{variant}.mp4"
    await asyncio.to_thread(_sync, ["-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out)])
    if not out.is_file():
        raise RuntimeError("合成产物未生成")

    # 字幕时间轴：ASR 段落优先（逐镜回退比例法），基址按实际片段时长累加
    cue_bases = await _segment_bases(pairs)
    meta, align_info = await _build_episode_cues(pairs, episode_id, cue_bases)
    burned = _burn_subtitles_enabled() and bool(meta)
    if burned:
        keywords = await _episode_keywords(drama_id)
        await asyncio.to_thread(_burn_subtitles, out, meta, w, h, keywords)
        await asyncio.to_thread(_verify_subtitle_burn, out, meta, w, h)
    planned_s = sum(int(x.duration_sec or 5) for x in shots)
    await postcheck.maybe_postcheck(out, episode_id=episode_id, planned_seconds=planned_s,
                                    cues=meta, width=w, height=h)

    # QA 报告（W174-B / W175，契约 drama-qa/v1）：G1 字幕对齐 + G2 误念 +
    # G3 音画规格 + G5 帧/静帧（只 L1 观测）。报告写失败不影响出片，但 pipeline
    # 会用 postcheck.qa_report_state 复核，缺报告时集不得标 composed（§3.4）。
    await _write_qa_report(
        drama_id=drama_id, episode_id=episode_id, out=out, pairs=pairs,
        meta=meta, cue_bases=cue_bases, shots=shots,
        shot_segments=align_info.get("segments"), alignment=align_info,
        variant=variant,
    )

    _finalize_compose(out, drama_id, episode_id, variant, aspect_ratio, shots,
                      cues=[(c["start_ms"], c["end_ms"], c["text"]) for c in meta],
                      extra_files=[out.with_suffix(".ass"), out.with_suffix(".check.json"),
                                   out.with_suffix(".qa.json")],
                      alignment=_alignment_public(align_info))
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
# 字幕烧录（W98/W102）：ASS 渲染 → ffmpeg ass 滤镜烧进画面 + 底部字幕区自检
#
# 样式按短剧行业标准（用户 2026-12-09 定稿）：720×1280 竖屏字号 54px、距底 140px、
# 每行 ≤13 字、最多 2 行；横屏 1280×720 字号 42px、距底 85px；角色台词纯白、
# 旁白/场景交代淡灰；本集角色名/道具名金色高亮（每句最多 2 处）；淡入 100ms/淡出 80ms。
# =====================================================================

_ASS_FONT = "Noto Sans CJK SC"
#: 字幕区自检阈值：底部 20% 灰度的方差低于它 → 疑似没烧上/被画面吃掉（只告警）
_SUBTITLE_MIN_VARIANCE = 120.0
#: 淡入 100ms / 淡出 80ms（ASS \fad 单位是毫秒）
_SUBTITLE_FADE_MS = (100, 80)
_MAX_HIGHLIGHTS = 2

# ASS 颜色是 &HBBGGRR：白 / 淡灰 #D9D9D9 / 金色 #FFD24A
_ASS_WHITE = "&H00FFFFFF"
_ASS_NARRATION = "&H00D9D9D9"
_ASS_KEYWORD = "&H004AD2FF"

#: 分句标点（句内也断，短剧字幕按语义小块装行更好读）
_SENTENCE_PUNCT = "。！？；，"
#: 行首不允许出现的收尾标点（装行时把标点留在上一行行尾）
_CLOSING_PUNCT = "。！？；，、）」』】…—,.!?;:)]}\"'"


def _burn_subtitles_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_BURN_SUBTITLES", True))


def _ass_ts(ms: int) -> str:
    """毫秒 → ASS 时间戳 H:MM:SS.cc（厘秒）。"""
    cs = max(0, int(round(int(ms) / 10)))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _ass_escape(text: str) -> str:
    """转义 ASS 控制符，避免台词里的 { } \\ 被当成样式标签。"""
    return (str(text or "")
            .replace("\\", "＼")
            .replace("{", "｛")
            .replace("}", "｝"))


def _split_sentences(text: str) -> list[str]:
    """先按标点分句（。！？；，），标点留在句尾；空句丢弃。"""
    out: list[str] = []
    cur: list[str] = []
    for ch in text:
        cur.append(ch)
        if ch in _SENTENCE_PUNCT:
            piece = "".join(cur).strip()
            if piece:
                out.append(piece)
            cur = []
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


def _pack_lines(sentences: list[str], max_chars: int) -> list[str]:
    """把分句装进 ≤max_chars 的行；行首不落收尾标点，单句超长才硬切。"""
    lines: list[str] = []
    cur = ""
    for sentence in sentences:
        # 行首不留收尾标点：上一行把标点带走
        if cur and sentence[:1] in _CLOSING_PUNCT:
            cur += sentence[0]
            sentence = sentence[1:]
            if not sentence:
                lines.append(cur)
                cur = ""
                continue
        if len(cur) + len(sentence) <= max_chars:
            cur += sentence
            continue
        if cur:
            lines.append(cur)
            cur = ""
        while len(sentence) > max_chars:
            cut = max_chars
            # 硬切时也别把收尾标点留在下一行行首
            while cut > 1 and sentence[cut:cut + 1] in _CLOSING_PUNCT:
                cut -= 1
            lines.append(sentence[:cut])
            sentence = sentence[cut:]
        cur = sentence
    if cur:
        lines.append(cur)
    return [x for x in lines if x.strip()]


def _wrap_for_cue(text: str, max_chars: int) -> list[str]:
    """一条 cue 的折行结果。

    已经带 `\\N` 的文本说明上游已排好行（或用户手写），**不再二次换行**，
    否则会出现双换行；只做去空行。
    """
    if "\\N" in text:
        return [x for x in text.split("\\N") if x.strip()]
    return _pack_lines(_split_sentences(_ass_escape(text)), max_chars)


def subtitle_layout(w: int, h: int) -> dict:
    """按画幅取字幕排版：字号/距底/每行字数可被 settings 覆盖，默认走短剧标准。

    竖屏 720×1280：54px / 距底 140px / 每行 13 字；
    横屏 1280×720：42px / 距底 85px / 每行按可用宽度算（封顶 20 字）。
    """
    w, h = int(w), int(h)
    portrait = h >= w
    auto_font = 54 if portrait else 42
    font = int(getattr(settings, "DRAMA_SUB_FONT_SIZE", 0) or 0) or auto_font
    auto_margin_v = 140 if portrait else 85
    margin_v = int(getattr(settings, "DRAMA_SUB_MARGIN_V", 0) or 0) or auto_margin_v
    margin_lr = max(24, min(32, round(w * 0.025)))
    configured = int(getattr(settings, "DRAMA_SUB_MAX_CHARS", 0) or 0)
    if configured > 0:
        max_chars = configured
    elif portrait:
        max_chars = 13
    else:
        max_chars = max(13, min(20, (w - 2 * margin_lr) // max(1, font)))
    return {
        "font_size": font,
        "margin_v": margin_v,
        "margin_lr": margin_lr,
        "max_chars": max_chars,
        "outline": max(2.5, round(font * 0.05, 1)),   # 42→2.5 / 54→2.7（2.5–3px）
        "shadow": max(1.0, round(font * 0.03, 1)),    # 42→1.3 / 54→1.6
        "fade_ms": _SUBTITLE_FADE_MS,
    }


def _normalize_cue(cue) -> dict:
    """cue 兼容 3 元组（老调用/测试）与带说话人的 dict。"""
    if isinstance(cue, dict):
        return {
            "start": int(cue.get("start_ms") or cue.get("start") or 0),
            "end": int(cue.get("end_ms") or cue.get("end") or 0),
            "text": str(cue.get("text") or ""),
            "narration": bool(cue.get("narration")),
        }
    start, end, text = cue
    return {"start": int(start), "end": int(end), "text": str(text), "narration": True}


def _split_cue(cue, max_chars: int) -> list[dict]:
    """把一条 cue 折成 ≤2 行；超长时在同一时间窗内按字数比例拆成多条，不延长时长。"""
    norm = _normalize_cue(cue)
    start, end, text = norm["start"], norm["end"], norm["text"]
    lines = _wrap_for_cue(text, max_chars)
    if not lines:
        return []
    if len(lines) <= 2:
        return [{"start": start, "end": end, "lines": lines,
                 "narration": norm["narration"]}]
    chunks = [lines[i:i + 2] for i in range(0, len(lines), 2)]
    weights = [max(1, sum(len(x) for x in chunk)) for chunk in chunks]
    total = sum(weights)
    out: list[dict] = []
    cursor = start
    acc = 0
    for i, (chunk, weight) in enumerate(zip(chunks, weights)):
        acc += weight
        seg_end = end if i == len(chunks) - 1 else start + round((end - start) * acc / total)
        if seg_end <= cursor:
            seg_end = cursor + 1
        out.append({"start": cursor, "end": min(seg_end, end),
                    "lines": chunk, "narration": norm["narration"]})
        cursor = seg_end
    return [x for x in out if x["end"] > x["start"]]


def _highlight_keywords(line: str, keywords: list[str], restore: str,
                        limit: int = _MAX_HIGHLIGHTS) -> tuple[str, int]:
    """把命中的角色名/道具名染成金色；返回 (新行, 本行用掉的高亮数)。

    上限按「一条字幕」计（2 行加起来最多 2 处），匹配不到不硬凑。
    """
    if not keywords or not line or limit <= 0:
        return line, 0
    out: list[str] = []
    pos = 0
    used = 0
    while pos < len(line) and used < limit:
        best: tuple[int, str] | None = None
        for kw in keywords:
            if not kw:
                continue
            found = line.find(kw, pos)
            if found < 0:
                continue
            if best is None or found < best[0] or (
                    found == best[0] and len(kw) > len(best[1])):
                best = (found, kw)
        if best is None:
            break
        start, kw = best
        out.append(line[pos:start])
        out.append(f"{{\\c{_ASS_KEYWORD}&}}{kw}{{\\c{restore}&}}")
        pos = start + len(kw)
        used += 1
    out.append(line[pos:])
    return "".join(out), used


def render_ass(cues, w: int, h: int, keywords: list[str] | None = None) -> str:
    """生成 ASS v4.00+ 字幕文本；Style 行严格 23 个字段（libass 少一个就整条丢弃）。"""
    layout = subtitle_layout(w, h)
    font = layout["font_size"]
    kws = sorted([str(k).strip() for k in (keywords or []) if str(k or "").strip()],
                 key=len, reverse=True)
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
    fade = f"{{\\fad({layout['fade_ms'][0]},{layout['fade_ms'][1]})}}"
    events: list[str] = []
    for cue in cues:
        for item in _split_cue(cue, layout["max_chars"]):
            color = _ASS_NARRATION if item["narration"] else _ASS_WHITE
            # 旁白/场景交代走淡灰，其余（角色台词）纯白；每行单独上色以便高亮后复原
            prefix = f"{fade}{{\\c{color}&}}"
            remaining = _MAX_HIGHLIGHTS
            rendered: list[str] = []
            for line in item["lines"]:
                text, used = _highlight_keywords(line, kws, color, remaining)
                rendered.append(text)
                remaining -= used
            body = "\\N".join(rendered)
            events.append(
                f"Dialogue: 0,{_ass_ts(item['start'])},{_ass_ts(item['end'])},"
                f"Default,,0,0,0,,{prefix}{body}"
            )
    return "\n".join(header + events) + "\n"


def _burn_subtitles(out: Path, cues, w: int, h: int,
                    keywords: list[str] | None = None) -> Path | None:
    """用 ass 滤镜把字幕烧进成片（libx264 crf20 veryfast 重编码）；无 cue 直接跳过。"""
    if not cues:
        return None
    ass = out.with_suffix(".ass")
    ass.write_text(render_ass(cues, w, h, keywords=keywords), encoding="utf-8")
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


def _verify_subtitle_burn(video: Path, cues, w: int, h: int,
                          *, offset_s: float = 0.0) -> None:
    """烧录自检：在最长 cue 的时间中点抽帧，看底部字幕区是否不是纯背景（只告警）。"""
    norm = [_normalize_cue(c) for c in (cues or [])]
    if not norm:
        return
    longest = max(norm, key=lambda c: c["end"] - c["start"])
    mid = offset_s + (longest["start"] + longest["end"]) / 2000.0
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


async def _episode_keywords(drama_id: str) -> list[str]:
    """本集高亮词表：本漫剧的项目资产名（角色/道具/场景），去重后按长度倒序。"""
    from ...db.models import DramaAsset

    factory = get_session_factory()
    async with factory() as s:
        names = (await s.execute(
            select(DramaAsset.name).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
    seen: list[str] = []
    for name in names:
        text = str(name or "").strip()
        if len(text) >= 2 and text not in seen:
            seen.append(text)
    return sorted(seen, key=len, reverse=True)


def _alignment_public(info: dict) -> dict:
    """侧车/接口用的对齐摘要（不含整段 ASR 原文）。"""
    return {k: v for k, v in (info or {}).items() if k != "segments"}


def _finalize_compose(
    out: Path, drama_id: str, episode_id: str, variant: str,
    aspect_ratio: str, shots: list[DramaShot],
    cues: list[tuple[int, int, str]] | None = None,
    extra_files: list[Path] | None = None,
    alignment: dict | None = None,
) -> None:
    """SRT + sidecar + 后台归档（图文版 / 完整版共用）。

    W106：除成片 mp4 外，把旁挂 `.srt`、`.ass`（烧字幕用）和 `.check.json`（体检报告）
    一并归档到 COS —— 用户只拿到 mp4 会丢掉字幕与体检证据。
    """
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
        # W184：这一集的字幕时间轴是真实对齐还是按字数回退（事后可核对）
        "alignment": alignment or {"alignment": ALIGN_PLANNED},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    # 成片后台归档；失败不影响合成结果（本地文件保留）
    archive_in_background(
        drama_id, "compose", out, filename=out.name,
        on_key=lambda k: set_episode_key(episode_id, k),
    )
    # 旁挂产物（SRT/ASS/体检报告）一起归档，避免用户只拿到 mp4
    sidecars: list[Path] = [srt, sidecar]
    for path in list(extra_files or []):
        if path is not None:
            sidecars.append(Path(path))
    for path in dict.fromkeys(sidecars):
        if path.is_file():
            archive_in_background(drama_id, "compose", path, filename=path.name)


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
        # W246：冻结守卫（合成=产出新媒体）
        await ensure_project_writable(s, drama_id, "合成出片")
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        # W399：合成前扫描残留占位符（NAMING_ENABLED=false 同样拦）
        project = await s.get(DramaProject, drama_id)
        episode = await s.get(DramaEpisode, episode_id)
        if project is not None and episode is not None:
            residues = await names_mod.episode_placeholder_residue(
                s, project, episode, list(shots),
            )
            if residues:
                raise names_mod.PlaceholderResidue(residues)

    _raise_if_dialogue_failed(shots)

    # W213：合成前闸门（blocked / 既无可用视频也无可用静帧 → 拒绝出片）
    media_issues = await image_qa.compose_media_issues(shots, allow_video=True)
    if media_issues:
        raise image_qa.ComposeMediaInvalid(
            "画面不可用，已阻止合成：" + "；".join(
                f"第{i.get('idx')}镜：{i.get('reason')}" for i in media_issues[:5]
            )
        )

    w, h = _aspect_size(aspect_ratio)
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "compose"
    base.mkdir(parents=True, exist_ok=True)
    seg_dir = base / f"ep{episode_id[:8]}_{variant}"
    seg_dir.mkdir(parents=True, exist_ok=True)
    audio_mode = _compose_audio_mode()

    pairs: list[tuple] = []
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
            pairs.append((shot, seg))

    if not pairs:
        raise RuntimeError("没有可用于合成的分镜视频/图片")

    seg_files = [str(seg) for _shot, seg in pairs]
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

    # 字幕烧录（W98/W102/W105）：时间轴用 ASR 真实对齐，基址按实际片段时长累加
    cue_bases = await _segment_bases(pairs)
    meta, align_info = await _build_episode_cues(pairs, episode_id, cue_bases)
    burned = _burn_subtitles_enabled() and bool(meta)
    if burned:
        keywords = await _episode_keywords(drama_id)
        await asyncio.to_thread(_burn_subtitles, out, meta, w, h, keywords)

    # 终混：全片响度标准化（-16 LUFS / TP -1 dBTP），再做交付
    await asyncio.to_thread(_master_audio, out)
    if burned:
        await asyncio.to_thread(_verify_subtitle_burn, out, meta, w, h)

    # 成片体检（W106）：合成完成、归档前；默认纯报告，不改集状态
    planned_s = sum(int(x.duration_sec or 5) for x in shots)
    await postcheck.maybe_postcheck(out, episode_id=episode_id, planned_seconds=planned_s,
                                    cues=meta, width=w, height=h)

    # QA 报告（W174-B / W175，契约 drama-qa/v1）：G1 字幕对齐 + G2 误念 +
    # G3 音画规格 + G5 帧/静帧（只 L1 观测）。报告写失败不影响出片，但 pipeline
    # 会用 postcheck.qa_report_state 复核，缺报告时集不得标 composed（§3.4）。
    await _write_qa_report(
        drama_id=drama_id, episode_id=episode_id, out=out, pairs=pairs,
        meta=meta, cue_bases=cue_bases, shots=shots,
        shot_segments=align_info.get("segments"), alignment=align_info,
        variant=variant,
    )

    _finalize_compose(out, drama_id, episode_id, variant, aspect_ratio, shots,
                      cues=[(c["start_ms"], c["end_ms"], c["text"]) for c in meta],
                      extra_files=[out.with_suffix(".ass"), out.with_suffix(".check.json"),
                                   out.with_suffix(".qa.json")],
                      alignment=_alignment_public(align_info))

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

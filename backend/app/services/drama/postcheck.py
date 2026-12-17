"""成片体检（W106）：合成完成后对最终 MP4 做确定性的结构与质量检查。

阈值来自 EP1/EP2 + 基准片的实测标定（2026-12-10）：

| # | 检查 | 拦截级 | 告警级 |
| B1 流完整性 | h264+aac 都在、尺寸对、全程 decode 0 error | — |
| B2 时长契约 | 实际与计划偏差 >10% | >5% |
| B3 纯黑帧 | blackdetect 单段 ≥1.0s | ≥0.2s |
| B4 音频 | 削波 max=0.0dB；总静音>30% 或单段≥3s | 单段 1–3s；均值 >-16 或 <-35dB |
| B5 字幕带 | 首版不拦 | cue 中点抽 4 帧，字幕带 std>5 至少 3/4 |
| B6 端到端转码 | ffmpeg -v error 非 0 退出 | — |

三条纪律：
1. 拦截级只放确定性损坏（解码错、流缺、时长崩、真削波）；质量启发式一律只告警。
2. 阈值对已知好片留 2 倍余量：EP1 静音 1.1s、EP2 1.5s，所以单段 <3s 绝不拦。
3. 默认纯报告模式（`DRAMA_POSTCHECK_BLOCK=false`），跑满 10 集后再谈升级拦截。
"""
from __future__ import annotations

import json
import logging
import re
import statistics
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from ...core.config import settings

logger = logging.getLogger(__name__)

CHECK_VERSION = 1

# B3 纯黑帧（秒）
_BLACK_BLOCK_SECONDS = 1.0
_BLACK_WARN_SECONDS = 0.2
_BLACK_PIX_TH = 0.10
# B4 音频
_SILENCE_NOISE_DB = -50
_SILENCE_MIN_SECONDS = 0.2
_SILENCE_BLOCK_SECONDS = 3.0
_SILENCE_WARN_SECONDS = 1.0
_SILENCE_BLOCK_RATIO = 0.30
_LOUDNESS_WARN_HIGH_DB = -16.0
_LOUDNESS_WARN_LOW_DB = -35.0
_CLIP_MAX_DB = -0.01  # volumedetect 满刻度报 0.0dB
# B5 字幕带
_SUBTITLE_BAND_RATIO = 0.20
_SUBTITLE_BAND_STD = 5.0
_SUBTITLE_BAND_SAMPLES = 4
_SUBTITLE_BAND_MIN_OK = 3


def postcheck_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_POSTCHECK_ENABLED", True))


def postcheck_block_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_POSTCHECK_BLOCK", False))


def _run(cmd: list[str], *, binary: bool = False) -> subprocess.CompletedProcess:
    """统一跑 ffmpeg/ffprobe（测试可整体替换）。

    binary=True 用于抽帧读原始像素：此时不能按文本解码（rawvideo 不是 UTF-8）。
    """
    return subprocess.run(cmd, capture_output=True, text=not binary)


# ---------------------------------------------------------------------------
# 各项检查
# ---------------------------------------------------------------------------

def check_streams(path: Path, w: int, h: int) -> dict:
    """B1：h264 + aac 都在、尺寸对、全程解 0 error。"""
    item = {"where": "B1 流完整性", "level": "pass", "block_reasons": [],
            "warnings": [], "streams": {}, "decode_errors": ""}
    proc = _run(["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name,width,height", "-of", "json", str(path)])
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
    except ValueError:
        streams = []
    kinds = {}
    for st in streams:
        kind = str(st.get("codec_type") or "")
        kinds.setdefault(kind, str(st.get("codec_name") or ""))
        if kind == "video":
            item["streams"]["width"] = st.get("width")
            item["streams"]["height"] = st.get("height")
    item["streams"].update(kinds)
    if kinds.get("video") != "h264":
        item["block_reasons"].append(f"视频流缺失或不是 h264（实际 {kinds.get('video') or '无'}）")
    if kinds.get("audio") != "aac":
        item["block_reasons"].append(f"音频流缺失或不是 aac（实际 {kinds.get('audio') or '无'}）")
    if (item["streams"].get("width"), item["streams"].get("height")) != (int(w), int(h)):
        item["block_reasons"].append(
            f"分辨率 {item['streams'].get('width')}x{item['streams'].get('height')} "
            f"不等于 {int(w)}x{int(h)}"
        )
    # 全程解码：-v error 有任何输出即解码告警；非 0 退出即拦
    dec = _run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0", "-f", "null", "-"])
    err = (dec.stderr or "").strip()
    item["decode_errors"] = err[:400]
    if dec.returncode != 0:
        item["block_reasons"].append(f"全程解码失败（退出码 {dec.returncode}）")
    elif err:
        item["warnings"].append(f"解码过程有错误输出：{err[:160]}")
    item["level"] = "block" if item["block_reasons"] else (
        "warn" if item["warnings"] else "pass")
    return item


def check_duration(path: Path, planned_seconds: float) -> dict:
    """B2：实际时长 vs 计划时长。"""
    item = {"where": "B2 时长契约", "level": "pass", "block_reasons": [],
            "warnings": [], "planned_s": round(float(planned_seconds or 0), 3)}
    proc = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=nw=1:nk=1", str(path)])
    try:
        actual = float((proc.stdout or "").strip() or 0.0)
    except ValueError:
        actual = 0.0
    item["actual_s"] = round(actual, 3)
    if actual <= 0 or planned_seconds <= 0:
        item["block_reasons"].append("时长无法读取")
        item["level"] = "block"
        return item
    dev = abs(actual - planned_seconds) / planned_seconds
    item["deviation"] = round(dev, 4)
    if dev > 0.10:
        item["block_reasons"].append(
            f"实际 {actual:.2f}s 与计划 {planned_seconds:.2f}s 偏差 {dev:.1%}（>10%）"
        )
        item["level"] = "block"
    elif dev > 0.05:
        item["warnings"].append(
            f"实际 {actual:.2f}s 与计划 {planned_seconds:.2f}s 偏差 {dev:.1%}（>5%）"
        )
        item["level"] = "warn"
    return item


def parse_blackdetect(stderr: str) -> list[float]:
    """从 blackdetect 输出解析每段黑帧时长（秒）。"""
    out: list[float] = []
    for m in re.finditer(r"black_start:\S+\s+black_end:\S+\s+black_duration:(\S+)", stderr):
        try:
            out.append(float(m.group(1).rstrip("s")))
        except ValueError:
            continue
    return out


def parse_silencedetect(stderr: str) -> list[float]:
    """从 silencedetect 输出解析每段静音时长；结尾未闭合的按 start 起未结束处理。"""
    spans: list[float] = []
    pending_start: float | None = None
    for m in re.finditer(r"silence_(start|end):\s*(-?[0-9.]+)"
                         r"(?:\s*\|\s*silence_duration:\s*(-?[0-9.]+))?", stderr):
        if m.group(1) == "start":
            pending_start = float(m.group(2))
        else:
            end = float(m.group(2))
            if pending_start is not None:
                spans.append(max(0.0, end - pending_start))
                pending_start = None
    return spans


def check_black(path: Path) -> dict:
    """B3：纯黑帧。单段 ≥1.0s 拦，≥0.2s 告警。"""
    item = {"where": "B3 纯黑帧", "level": "pass", "block_reasons": [],
            "warnings": [], "segments_s": []}
    proc = _run(["ffmpeg", "-v", "info", "-i", str(path),
                 "-vf", f"blackdetect=d=0.1:pix_th={_BLACK_PIX_TH}",
                 "-an", "-f", "null", "-"])
    spans = parse_blackdetect(proc.stderr or "")
    item["segments_s"] = [round(x, 3) for x in spans]
    item["max_s"] = round(max(spans), 3) if spans else 0.0
    long_spans = [x for x in spans if x >= _BLACK_BLOCK_SECONDS]
    warn_spans = [x for x in spans if _BLACK_WARN_SECONDS <= x < _BLACK_BLOCK_SECONDS]
    if long_spans:
        item["block_reasons"].append(f"纯黑帧单段最长 {max(long_spans):.2f}s（≥1.0s）")
        item["level"] = "block"
    elif warn_spans:
        item["warnings"].append(
            f"纯黑帧 {len(warn_spans)} 段（最长 {max(warn_spans):.2f}s，≥0.2s）"
        )
        item["level"] = "warn"
    return item


def parse_volumedetect(stderr: str) -> dict:
    out = {}
    for key, name in (("mean_volume", "mean_db"), ("max_volume", "max_db")):
        m = re.search(rf"{key}:\s*(-?[0-9.]+) dB", stderr)
        if m:
            out[name] = float(m.group(1))
    return out


def check_audio(path: Path, duration_s: float) -> dict:
    """B4：削波拦；总静音 >30% 或单段 ≥3s 拦；单段 1–3s 与均值异常告警。"""
    item = {"where": "B4 音频", "level": "pass", "block_reasons": [],
            "warnings": [], "silence_segments_s": []}

    vol = _run(["ffmpeg", "-v", "info", "-i", str(path),
                "-af", "volumedetect", "-vn", "-f", "null", "-"])
    levels = parse_volumedetect(vol.stderr or "")
    item.update({k: round(v, 2) for k, v in levels.items()})
    max_db = levels.get("max_db")
    if max_db is not None and max_db >= _CLIP_MAX_DB:
        item["block_reasons"].append(f"音频削波（max_volume {max_db:.2f} dB，满刻度）")

    sil = _run(["ffmpeg", "-v", "info", "-i", str(path),
                "-af", f"silencedetect=noise={_SILENCE_NOISE_DB}dB:d={_SILENCE_MIN_SECONDS}",
                "-vn", "-f", "null", "-"])
    spans = parse_silencedetect(sil.stderr or "")
    spans = [x for x in spans if _SILENCE_MIN_SECONDS <= x]
    item["silence_segments_s"] = [round(x, 3) for x in spans]
    total_silence = sum(spans)
    item["silence_total_s"] = round(total_silence, 3)
    ratio = (total_silence / duration_s) if duration_s > 0 else 0.0
    item["silence_ratio"] = round(ratio, 4)

    if spans and max(spans) >= _SILENCE_BLOCK_SECONDS:
        item["block_reasons"].append(f"单段静音 {max(spans):.2f}s（≥3.0s）")
    if ratio > _SILENCE_BLOCK_RATIO:
        item["block_reasons"].append(f"总静音占比 {ratio:.1%}（>30%）")
    warn_spans = [x for x in spans if _SILENCE_WARN_SECONDS <= x < _SILENCE_BLOCK_SECONDS]
    if warn_spans:
        item["warnings"].append(f"单段静音 {len(warn_spans)} 处（最长 {max(warn_spans):.2f}s）")
    mean_db = levels.get("mean_db")
    if mean_db is not None and (mean_db > _LOUDNESS_WARN_HIGH_DB
                                or mean_db < _LOUDNESS_WARN_LOW_DB):
        item["warnings"].append(
            f"整体响度 {mean_db:.1f} dB（期望 {-35.0:.0f}–{-16.0:.0f} dB）"
        )

    if item["block_reasons"]:
        item["level"] = "block"
    elif item["warnings"]:
        item["level"] = "warn"
    return item


def _band_std(path: Path, t_sec: float, w: int, h: int) -> float | None:
    """抽一帧，算底部字幕带的灰度标准差（白字+描边会显著抬高）。"""
    crop_h = max(2, int(int(h) * _SUBTITLE_BAND_RATIO))
    proc = _run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t_sec):.3f}",
                 "-i", str(path), "-frames:v", "1", "-vf",
                 f"crop={int(w)}:{crop_h}:0:{int(h) - crop_h},format=gray",
                 "-f", "rawvideo", "-"], binary=True)
    if proc.returncode != 0 or not proc.stdout:
        return None
    return float(statistics.pstdev(proc.stdout))


def check_subtitle_band(path: Path, cues, w: int, h: int) -> dict:
    """B5：cue 中点抽 4 帧看字幕带；首版不拦，std>5 至少 3/4 否则告警。

    cues 必须是 ASR 对齐后的真实时间（由 compose 传入），不能是字数均分估算。
    """
    item = {"where": "B5 字幕带", "level": "pass", "block_reasons": [],
            "warnings": [], "samples": []}
    norm = [c for c in (cues or []) if int(c.get("end_ms") or 0) > int(c.get("start_ms") or 0)]
    if not norm:
        item["skipped"] = "无 cue（不检查）"
        return item
    n = len(norm)
    picks = [norm[round(i * (n - 1) / (_SUBTITLE_BAND_SAMPLES - 1))]
             for i in range(_SUBTITLE_BAND_SAMPLES)] if n >= _SUBTITLE_BAND_SAMPLES else norm
    ok = 0
    for cue in picks:
        mid = (int(cue["start_ms"]) + int(cue["end_ms"])) / 2000.0
        std = _band_std(path, mid, w, h)
        ok_this = bool(std is not None and std > _SUBTITLE_BAND_STD)
        item["samples"].append({"t_s": round(mid, 2),
                                "std": None if std is None else round(std, 2),
                                "has_subtitle": ok_this})
        if ok_this:
            ok += 1
    item["ok"] = ok
    item["total"] = len(picks)
    if ok < _SUBTITLE_BAND_MIN_OK:
        item["warnings"].append(
            f"字幕带检测 {ok}/{len(picks)} 帧达标（阈值 std>{_SUBTITLE_BAND_STD}）"
        )
        item["level"] = "warn"
    return item


def check_transcode(path: Path) -> dict:
    """B6：端到端重编码一次，非 0 退出即拦。"""
    item = {"where": "B6 端到端转码", "level": "pass", "block_reasons": [],
            "warnings": []}
    proc = _run(["ffmpeg", "-v", "error", "-i", str(path),
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
                 "-c:a", "aac", "-f", "null", "-"])
    item["returncode"] = proc.returncode
    if proc.returncode != 0:
        item["block_reasons"].append(
            f"端到端转码失败（退出码 {proc.returncode}）：{(proc.stderr or '')[:160]}"
        )
        item["level"] = "block"
    return item


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def run_postcheck(video: str | Path, *, planned_seconds: float, cues=None,
                  width: int = 720, height: int = 1280) -> dict:
    """跑全部检查并返回报告（不写盘、不改库）。"""
    path = Path(video)
    result: dict = {
        "version": CHECK_VERSION,
        "video": path.name,
        "checked_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds"),
        "planned_s": round(float(planned_seconds or 0), 3),
        "checks": {},
        "blocked": False,
        "block_reasons": [],
        "warnings": [],
    }
    if not path.is_file():
        result.update(blocked=True, block_reasons=["成片文件不存在"])
        result["checks"]["b1_streams"] = {
            "where": "B1 流完整性", "level": "block",
            "block_reasons": ["成片文件不存在"], "warnings": [],
        }
        return result

    b1 = check_streams(path, width, height)
    b2 = check_duration(path, result["planned_s"])
    duration_s = float(b2.get("actual_s") or 0.0)
    result["duration_s"] = duration_s
    b3 = check_black(path)
    b4 = check_audio(path, duration_s)
    b5 = check_subtitle_band(path, cues, width, height)
    b6 = check_transcode(path)

    result["checks"] = {
        "b1_streams": b1, "b2_duration": b2, "b3_black": b3,
        "b4_audio": b4, "b5_subtitle_band": b5, "b6_transcode": b6,
    }
    for key in ("b1_streams", "b2_duration", "b3_black", "b4_audio",
                "b5_subtitle_band", "b6_transcode"):
        item = result["checks"][key]
        result["block_reasons"].extend(f"{item['where']}：{x}" for x in item["block_reasons"])
        result["warnings"].extend(f"{item['where']}：{x}" for x in item["warnings"])
    result["blocked"] = bool(result["block_reasons"])
    result["warning_count"] = len(result["warnings"])
    return result


def write_report(video: str | Path, result: dict) -> Path:
    """写旁挂 `.check.json`（与 mp4 同名、随 mp4 一起归档）。"""
    report = Path(video).with_suffix(".check.json")
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def summarize(result: dict) -> str:
    """一句话摘要（写日志 / episode.error）。"""
    if result.get("blocked"):
        return "成片体检未通过：" + "；".join(result.get("block_reasons") or [])[:400]
    if result.get("warnings"):
        return "成片体检有告警：" + "；".join(result.get("warnings") or [])[:400]
    return "成片体检通过"


async def record_result(episode_id: str, result: dict) -> None:
    """把体检结论写 `episode.error`（**不改 status**，避免自动闭环把集卡死）。"""
    from ...db.models import DramaEpisode
    from ...db.session import get_session_factory

    if not episode_id:
        return
    message = None
    if result.get("blocked"):
        message = summarize(result)
    elif result.get("warnings"):
        message = summarize(result)
    if not message:
        return
    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            episode.error = message[:500]
            await s.commit()


async def maybe_postcheck(video: str | Path, *, episode_id: str,
                          planned_seconds: float, cues=None,
                          width: int = 720, height: int = 1280) -> dict | None:
    """compose 调用入口：跑体检、写 `.check.json`、写 episode.error，按开关决定是否拦截。"""
    if not postcheck_enabled():
        return None
    path = Path(video)
    try:
        result = run_postcheck(path, planned_seconds=planned_seconds, cues=cues,
                               width=width, height=height)
    except Exception as e:  # noqa: BLE001  体检自身异常绝不影响出片
        logger.warning("[drama] 成片体检异常（跳过）video=%s: %s: %s",
                       path.name, type(e).__name__, e)
        return None

    try:
        report = write_report(path, result)
    except OSError as e:  # noqa: BLE001
        logger.warning("[drama] 体检报告写入失败 video=%s: %s", path.name, e)
        report = None

    level = "block" if result.get("blocked") else (
        "warn" if result.get("warnings") else "pass")
    log = logger.warning if level != "pass" else logger.info
    log("[drama] 成片体检 %s video=%s dur=%.2fs blocked=%s warnings=%d report=%s",
        level, path.name, float(result.get("duration_s") or 0.0),
        result.get("blocked"), result.get("warning_count", 0),
        report.name if report else "未写入")

    await record_result(episode_id, result)
    if result.get("blocked") and postcheck_block_enabled():
        raise RuntimeError(summarize(result))
    return result

# =====================================================================
# qa_report（W174-B，契约 drama-qa/v1）
# =====================================================================
QA_SCHEMA_VERSION = "drama-qa/v1"


def _sha256_file(path: Path) -> str | None:
    import hashlib

    try:
        digest = hashlib.sha256()
        with Path(path).open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def probe_av_spec(path: str | Path) -> dict | None:
    """ffprobe 出 G3 需要的纯数据；失败返回 None（G3 unknown，按契约 blocking）。"""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,duration,width,height,bit_rate"
             ":format=duration,bit_rate", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    try:
        fmt_dur = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        fmt_dur = 0.0
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        return None

    def _dur(stream) -> float:
        try:
            value = float((stream or {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        return value or fmt_dur

    probe = {
        "video_seconds": _dur(video),
        "audio_seconds": _dur(audio) if audio is not None else 0.0,
        "has_audio": audio is not None,
        "video_codec": video.get("codec_name"),
        "audio_codec": (audio or {}).get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "bit_rate": video.get("bit_rate") or fmt.get("bit_rate"),
    }
    if probe["video_seconds"] <= 0 and probe["audio_seconds"] <= 0:
        return None
    return probe


def probe_frame_stats(path: str | Path, *, timeout: int = 180) -> dict | None:
    """G5 输入：视频流帧数/时长/帧率（`-count_frames` 真实解码计数）。

    时长取**视频流** duration（不能用容器时长：含音频补齐，实测会把 0 帧差虚报成 3 帧）。
    探测失败返回 None → G5 unknown（契约：G5 不阻断）。
    """
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=nb_read_frames,duration,r_frame_rate",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    stream = next(iter(data.get("streams") or []), None) or {}
    try:
        nb = int(stream.get("nb_read_frames"))
        dur = float(stream.get("duration") or 0.0)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return None
    return {"nb_read_frames": nb, "duration_seconds": dur,
            "r_frame_rate": stream.get("r_frame_rate")}


def _probe_duration(path: str | Path) -> float | None:
    """轻量取视频流时长（不 count_frames），用于闭合末尾未结束的静帧段。"""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        stream = json.loads(proc.stdout or "{}").get("streams") or []
        return float((stream[0] or {}).get("duration") or 0.0) or None
    except (OSError, ValueError, IndexError, TypeError, subprocess.SubprocessError):
        return None


def detect_freezes(
    path: str | Path, *, timeout: int = 180, duration_seconds: float | None = None,
) -> tuple[list[dict] | None, str | None]:
    """G5 输入：跑 ffmpeg `freezedetect` 取静帧段；失败返回 (None, 原因)。

    刻意全片单次解码（不抽帧），静帧判定需要连续帧；超时/不可解码 → None → G5 unknown。
    **末尾未闭合的段**（冻到文件结尾，静帧片/图文版的常见形态）必须用视频流时长补齐，
    否则 `duration_s=None` 会让 G5 把「整片冻住」误判成 ok（实测踩到）。
    """
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
             "-an", "-vf", "freezedetect=n=-60dB:d=2", "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"{type(e).__name__}: {e}"
    if proc.returncode != 0:
        return None, (proc.stderr or "").strip()[:200] or "freezedetect_failed"
    from . import qa_gates

    spans = qa_gates.parse_freezedetect(proc.stderr or "")
    if any(row.get("duration_s") is None for row in spans):
        total = duration_seconds if duration_seconds is not None else _probe_duration(path)
        for row in spans:
            if row.get("duration_s") is not None:
                continue
            end = row.get("end_s")
            if end is None and total is not None:
                end = float(total)
                row["end_s"] = round(end, 3)
            if end is not None:
                row["duration_s"] = round(max(0.0, float(end) - float(row["start_s"])), 3)
    return spans, None


def build_qa_report(
    *,
    video: str | Path,
    episode_id: str,
    compose_key: str | None,
    evidence_path: str = "",
    cues: list | None = None,
    shot_segments: dict | None = None,
    shot_bases: dict | None = None,
    asr_error: str | None = None,
    line_texts: list[str] | None = None,
    scene_descs: list[str] | None = None,
    g5: bool = False,
    frame_stats: dict | None = None,
    freeze_spans: list[dict] | None = None,
    g5_error: str | None = None,
    missing_items: list[dict] | None = None,
    shots_snapshot: dict | None = None,
    inspection: dict | None = None,
    defects: list[dict] | None = None,
) -> dict:
    """组装 `drama-qa/v1` 报告：G1（字幕对齐）+ G2（误念）+ G3（音画规格）+ G5（帧/静帧）。

    只写实际执行的闸门；G1/G2/G5 的 unknown 永不 block（P0 只 L1 观测），G3 的
    unknown 由 `overall_from_gates` 按契约写死为 blocked。

    W304：`overall` 改为 `{status, missing_items}` 三态（产品口径：**先坏后缺**）；
    `inspection` 为完整核验结果（9 项必备件 + 单项状态），一并写进 sidecar 留证；
    `missing_items` 由 `completeness.collect_missing_items` 产出（成片/字幕/分镜解析/每镜视频段）；
    `comparable_ratio` 移到报告顶层。`shots_snapshot` 为生成时声明镜数快照（只为留证，便于事后对账）。
    """
    from . import qa_gates

    evidence = evidence_path or (
        (str(Path(compose_key).with_suffix(".qa.json")) if compose_key else
         str(Path(video).with_suffix(".qa.json")))
    )
    gates: list[dict] = []
    def _keep(gate: dict) -> None:
        """纳入报告的闸门一律计入 overall，并去掉非契约键 `applicable`。

        契约 §3.2：`gates[]` 是**实际执行**的闸门，unknown 也要在报告里（不得写 pass）；
        `applicable=False` 只在「确认无口播」时代表本就不该检查 → 才不进报告。
        """
        if gate.get("applicable", True) is False:
            if str(gate.get("error_kind") or "") == qa_gates.ERROR_NO_ELIGIBLE_CUE:
                return
            gate = {**gate, "applicable": True}
        gate = dict(gate)
        gate.pop("applicable", None)
        gates.append(gate)

    if cues is not None and shot_segments is not None and shot_bases is not None:
        _keep(qa_gates.gate_g1_from_segments(
            cues, shot_segments, shot_bases,
            evidence_path=evidence, asr_error=asr_error,
        ))
    if line_texts is not None or scene_descs is not None:
        segments = None
        if asr_error is None and shot_segments:
            segments = [seg for _sid, rows in shot_segments.items() for seg in (rows or [])]
        _keep(qa_gates.gate_g2_scene_desc_misread(
            segments=segments,
            line_texts=list(line_texts or []),
            scene_desc=list(scene_descs or []),
            evidence_path=evidence,
        ))
    _keep(qa_gates.gate_g3_av_spec(
        probe=probe_av_spec(video), evidence_path=evidence,
    ))
    if g5:
        # 静帧探测失败时整条 G5 记 unknown（不拿「帧数正常」冒充已观测）
        _keep(qa_gates.gate_g5_frames_freeze(
            probe=None if g5_error else frame_stats,
            freeze_spans=freeze_spans, evidence_path=evidence,
        ))
    items = (inspection or {}).get("items") if isinstance(inspection, dict) else None
    overall = qa_gates.overall_from_gates(
        gates, missing_items=missing_items, items=items, defects=defects,
    )
    import uuid

    return {
        "schema_version": QA_SCHEMA_VERSION,
        "report_id": f"qa_{uuid.uuid4().hex[:16]}",
        "episode_id": str(episode_id),
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "compose_key": compose_key,
        "media_sha256": _sha256_file(Path(video)),
        "comparable_ratio": qa_gates.report_comparable_ratio(gates),
        "shots_snapshot": shots_snapshot or None,
        "inspection": inspection or None,
        "defects": list(defects or []),
        "gates": gates,
        "overall": overall,
    }


def write_qa_report(video: str | Path, report: dict) -> Path:
    """sidecar：`<compose 输出>.qa.json`，临时文件 + 原子替换。"""
    import os

    sidecar = Path(video).with_suffix(".qa.json")
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, sidecar)
    return sidecar


async def attach_qa_report(
    episode_id: str, report: dict, *, extra_progress: dict | None = None,
) -> str | None:
    """把报告合并到本次 compose 对应的任务 `progress_json.qa_report`。

    `extra_progress` 额外写入同层键（W184 用它带 alignment 摘要），不覆盖 qa_report。
    不触碰 `season_text` 游标；找不到任务（直接调用 compose）时只保留 sidecar。
    """
    from ...db.models import DramaGenerationTask
    from ...db.session import get_session_factory
    from .util import jdump, jload
    from sqlalchemy import select

    factory = get_session_factory()
    async with factory() as s:
        rows = list((await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.episode_id == episode_id,
                DramaGenerationTask.stage == "compose",
            ).order_by(DramaGenerationTask.created_at.desc()).limit(10)
        )).scalars().all())
        task = next((t for t in rows if t.status == "running"), rows[0] if rows else None)
        if task is None:
            return None
        progress = jload(task.progress_json, {}) if (task.progress_json or "").strip() else {}
        if not isinstance(progress, dict):
            progress = {}
        progress["qa_report"] = report
        for key, val in (extra_progress or {}).items():
            progress[key] = val
        task.progress_json = jdump(progress)
        task.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await s.commit()
        return task.id


async def qa_report_state(
    episode_id: str, *, compose_key: str | None, video: str | Path,
) -> dict:
    """本次合成产出的 qa_report 是否**双份一致可用**（契约 §3.3/§3.4）。

    返回 `{"ok": bool, "report_id": str|None, "reason": str|None}`。
    - sidecar `<video>.qa.json` 必须存在、可解析；
    - 库中（本次 compose 任务 `progress_json.qa_report`）必须有**同一 report_id**；
    - 报告的 compose_key 必须等于本次归档 key（预测值）。
    任一条件不成立即视为「报告写失败」：合成产物保留，但集不得标 composed。
    """
    import os

    from ...db.models import DramaGenerationTask
    from ...db.session import get_session_factory
    from .util import jload
    from sqlalchemy import select

    sidecar = Path(video).with_suffix(".qa.json")
    if not sidecar.is_file():
        return {"ok": False, "report_id": None, "reason": "sidecar_missing"}
    try:
        report = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"ok": False, "report_id": None, "reason": f"sidecar_unreadable:{type(e).__name__}"}
    if not isinstance(report, dict):
        return {"ok": False, "report_id": None, "reason": "sidecar_invalid"}
    report_id = str(report.get("report_id") or "")
    if not report_id:
        return {"ok": False, "report_id": None, "reason": "report_id_missing"}
    if compose_key is not None and report.get("compose_key") != compose_key:
        return {"ok": False, "report_id": report_id, "reason": "compose_key_mismatch"}

    factory = get_session_factory()
    async with factory() as s:
        rows = list((await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.episode_id == episode_id,
                DramaGenerationTask.stage == "compose",
            ).order_by(DramaGenerationTask.created_at.desc()).limit(10)
        )).scalars().all())
    for task in rows:
        progress = jload(task.progress_json, {}) if (task.progress_json or "").strip() else {}
        stored = progress.get("qa_report") if isinstance(progress, dict) else None
        if isinstance(stored, dict) and str(stored.get("report_id") or "") == report_id:
            return {"ok": True, "report_id": report_id, "reason": None}
    return {"ok": False, "report_id": report_id, "reason": "db_report_missing"}

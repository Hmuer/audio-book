"""台词覆盖闸门：ASR 转写视频自带对白，与剧本文案按拼音覆盖率比对（W97）。

为什么用拼音而不是汉字：中文 ASR 同音误判很常见（实测「低劣」→「低裂」、
「玉符」→「御夫」、「测灵根」→「侧铃根」），汉字比对会把正确出片判成失败；
去声调后的拼音对这些同音字完全一致，只对真的漏句/乱说敏感。

重量级依赖（faster-whisper / pypinyin）只在真正转写时延迟导入：环境没装 ASR
依赖时返回 check_error，不阻塞流水线。模型是进程级单例，转写串行（CPU 推理
本身跑在 `asyncio.to_thread` 里，锁保证同一时刻只有一个转写）。
"""
from __future__ import annotations

import difflib
import hashlib
import re
import json
import logging
import threading
from pathlib import Path
from typing import Any

from ...core.config import settings

logger = logging.getLogger(__name__)

# 进程级模型单例 + 锁：faster-whisper 的 WhisperModel 不保证多线程并发安全，
# 且 CPU 推理并发只会互相抢核，串行反而更稳。
_MODEL: Any | None = None
_MODEL_LOCK = threading.Lock()
_TRANSCRIBE_LOCK = threading.Lock()


#: 中文引号（含全角/半角）：叙事包装句里「引号内才是真正说出来的话」
_QUOTE_RE = re.compile(r"[「『“\"‘]([^」』”\"’]+)[」』”\"’]")


def spoken_text(text: str) -> str:
    """一条 line 里真正会被念出来的文本。

    实测数据里有大量「叙事包装 + 引号台词」：「冷柜里传来一句含糊的：‘有没有人……帮帮忙……’」。
    引号外是画面描述，视频模型不一定照念，拿整句比覆盖会把好镜头判死；
    有引号时只取引号内文本（多段引号拼接）。无引号则整句当台词。
    """
    raw = str(text or "").strip()
    quoted = [x.strip() for x in _QUOTE_RE.findall(raw) if x.strip()]
    if quoted:
        return "".join(quoted)
    return raw


def _pinyin(text: str) -> str:
    """汉字转去声调拼音；非中文只保留字母数字（标点/空白不影响比对）。"""
    from pypinyin import Style, lazy_pinyin

    out: list[str] = []
    for ch in str(text or ""):
        if "\u4e00" <= ch <= "\u9fff":
            out.extend(lazy_pinyin(ch, style=Style.NORMAL))
        elif ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def coverage_ratio(reference: str, transcript: str) -> float:
    """单句覆盖率：剧本拼音被转写拼音「匹配块」覆盖的比例（封顶 1.0）。

    用所有匹配块之和 / 剧本长度，而不是单个最长公共子串：后者对句中一处 ASR
    形近/异读（实测「唰地退开」被转成「刷得退开」，de≠di）会把整句从 0.98 砍到
    0.63；按块累计只扣那一处，同时「整句没念」仍然接近 0，判漏句不受影响。
    同音字（低劣/低裂、玉符/御夫、测灵根/侧铃根）拼音一致，本来就不掉分。
    """
    ref = _pinyin(reference)
    hyp = _pinyin(transcript)
    if not ref:
        return 1.0
    matcher = difflib.SequenceMatcher(None, ref, hyp, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return min(1.0, matched / len(ref))


def line_texts(lines: Any) -> list[str]:
    """兼容 lines_json 的 dict / pydantic 两种形态，只取非空 text。"""
    out: list[str] = []
    for line in lines or []:
        text = line.get("text", "") if isinstance(line, dict) else getattr(line, "text", "")
        text = str(text or "").strip()
        if text:
            out.append(text)
    return out


def _load_model():
    """懒加载 WhisperModel 单例（small / int8 / CPU，模型目录走 settings）。"""
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        model_dir = str(getattr(settings, "DRAMA_ASR_MODEL_DIR", "/root/asr-models") or "")
        if model_dir and not Path(model_dir).is_dir():
            # 不在这里自动下载：运行时静默拉几百 MB 模型会卡住出片且不可预期，
            # 部署阶段用 HF_ENDPOINT=https://hf-mirror.com 预下载到该目录。
            raise RuntimeError(
                f"ASR 模型目录不存在：{model_dir}（请预下载 faster-whisper small）"
            )
        from faster_whisper import WhisperModel

        logger.info("[drama] 加载台词校验 ASR 模型（small/int8/cpu）dir=%s", model_dir)
        _MODEL = WhisperModel(
            "small", device="cpu", compute_type="int8",
            download_root=model_dir or None,
        )
    return _MODEL


#: ASR 段落缓存版本（结构变化时 +1，旧缓存自动失效）
_ASR_CACHE_VERSION = 1


def _transcribe(video_path: str) -> str:
    """整段转写文本（覆盖闸门用）；保留给旧调用与测试替换。"""
    return "".join(x["text"] for x in transcribe_segments(video_path))


def _file_fingerprint(path: Path) -> dict:
    """视频指纹：size + mtime_ns + sha256（内容变了必须重转，不能复用旧时间轴）。"""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    stat = path.stat()
    return {
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "sha256": digest.hexdigest(),
    }


def _asr_cache_path(video_path: Path) -> Path:
    """与视频同名：shot_12.mp4 → shot_12.asr.json。"""
    return video_path.with_suffix(".asr.json")


def _normalize_segments(raw_segments) -> list[dict]:
    out: list[dict] = []
    for seg in raw_segments:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        start = int(round(float(getattr(seg, "start", 0.0) or 0.0) * 1000))
        end = int(round(float(getattr(seg, "end", 0.0) or 0.0) * 1000))
        if end <= start:
            continue
        out.append({"start_ms": start, "end_ms": end, "text": text})
    return out


def transcribe_segments(video_path: str | Path) -> list[dict]:
    """转写视频，返回 `[{start_ms, end_ms, text}]`，并写 `*.asr.json` 缓存。

    缓存带视频 size+mtime+sha256 指纹：指纹不匹配（视频被重出/替换）就重转。
    段落级时间轴，不开 word_timestamps（中文一句台词基本落在一个 segment 内，
    词级会让耗时显著上升）。
    """
    path = Path(video_path)
    fingerprint = _file_fingerprint(path)
    cached = load_cached_segments(path)
    if cached is not None:
        return cached

    model = _load_model()
    with _TRANSCRIBE_LOCK:
        raw, _info = model.transcribe(
            str(path), language="zh", beam_size=1, vad_filter=True,
        )
        segments = _normalize_segments(raw)

    payload = {
        "version": _ASR_CACHE_VERSION,
        "video": path.name,
        "fingerprint": fingerprint,
        "segments": segments,
    }
    try:
        tmp = _asr_cache_path(path).with_suffix(".asr.json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_asr_cache_path(path))
    except OSError as e:  # noqa: BLE001  缓存写失败只告警，不影响本次结果
        logger.warning("[drama] ASR 缓存写入失败 file=%s: %s", path.name, e)
    return segments


def load_cached_segments(video_path: str | Path) -> list[dict] | None:
    """读 ASR 段落缓存；文件不存在/版本或指纹不匹配/损坏 → None（调用方决定是否重转）。"""
    path = Path(video_path)
    cache = _asr_cache_path(path)
    if not cache.is_file() or not path.is_file():
        return None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != _ASR_CACHE_VERSION:
        return None
    try:
        fingerprint = _file_fingerprint(path)
    except OSError:
        return None
    if data.get("fingerprint") != fingerprint:
        return None
    segments = data.get("segments")
    if not isinstance(segments, list):
        return None
    out: list[dict] = []
    for item in segments:
        if not isinstance(item, dict):
            return None
        try:
            start = int(item["start_ms"])
            end = int(item["end_ms"])
        except (KeyError, TypeError, ValueError):
            return None
        text = str(item.get("text") or "").strip()
        if text and end > start:
            out.append({"start_ms": start, "end_ms": end, "text": text})
    return out


def dialogue_verify_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_DIALOGUE_VERIFY_ENABLED", True))


def coverage(video_path: str | Path, lines: Any) -> dict:
    """校验一镜视频是否把台词说全（同步，调用方应放进 `asyncio.to_thread`）。

    返回 `{avg, min, low_lines, passed, checked, check_error}`：
    - 无台词 / 视频文件不存在 / 开关关闭 → `checked=False`，不参与判定；
    - 转写异常 → `check_error` 记录原因且 `passed=True`（只告警，不阻塞出片）；
    - 其余按 `DRAMA_DIALOGUE_MIN_COVERAGE`（默认 0.7）判 `passed`。
    """
    texts = line_texts(lines)
    result: dict = {
        "avg": None, "min": None, "low_lines": [],
        "passed": True, "checked": False, "check_error": None,
    }
    if not texts:
        return result
    if not dialogue_verify_enabled():
        return result
    path = Path(video_path) if video_path else None
    if path is None or not path.is_file():
        result["check_error"] = "视频文件不存在，跳过台词校验"
        logger.warning("[drama] 台词校验跳过：视频文件不存在 %s", video_path)
        return result

    try:
        transcript = _transcribe(str(path))
    except Exception as e:  # noqa: BLE001  ASR 依赖缺失/解码失败都只告警
        result["check_error"] = f"{type(e).__name__}: {e}"
        logger.warning("[drama] 台词校验转写失败 file=%s: %s", path.name, e)
        return result

    # 只拿「真正会被念出来」的部分算覆盖：叙事包装句取引号内文本
    scored = [
        (text, round(coverage_ratio(spoken_text(text), transcript), 4))
        for text in texts
    ]
    threshold = float(getattr(settings, "DRAMA_DIALOGUE_MIN_COVERAGE", 0.7) or 0.7)
    low = [{"text": text, "cover": score} for text, score in scored if score < threshold]
    avg = round(sum(score for _, score in scored) / len(scored), 4)
    result.update({
        "avg": avg,
        "min": min(score for _, score in scored),
        "low_lines": low,
        "passed": not low,
        "checked": True,
    })
    return result


def regen_coverage_threshold() -> float:
    """低于它才算「确实没说」→ 重生成；默认 0.45（见 W110 两档策略）。"""
    try:
        return float(getattr(settings, "DRAMA_DIALOGUE_REGEN_COVERAGE", 0.45) or 0.45)
    except (TypeError, ValueError):
        return 0.45


def classify(result: dict | None) -> str:
    """把覆盖结果分成 pass / warn / fail / skip 四档（W110 两档护栏）。

    - fail：最低覆盖 < REGEN_COVERAGE（默认 0.45）→ 才值得重生成；
    - warn：REGEN_COVERAGE ≤ 最低覆盖 < MIN_COVERAGE（默认 0.7）→ 大概率 ASR 异读/
      叙事包装句，标 dialogue_warn 照常进 compose，不花钱重拍；
    - pass：全部 ≥ MIN_COVERAGE；
    - skip：没跑/无法校验（异常、无台词）。
    """
    if not result or not result.get("checked"):
        return "skip"
    minimum = result.get("min")
    if minimum is None:
        return "skip"
    if minimum < regen_coverage_threshold():
        return "fail"
    if minimum < float(getattr(settings, "DRAMA_DIALOGUE_MIN_COVERAGE", 0.7) or 0.7):
        return "warn"
    return "pass"


def format_failure(result: dict) -> str:
    """把低覆盖结果压成一句可定位的中文错误（写 shot.error）。"""
    low = result.get("low_lines") or []
    if not low:
        return "台词覆盖校验未通过"
    parts = [f"「{x['text'][:40]}」覆盖 {x['cover']:.2f}" for x in low[:4]]
    more = f" 等 {len(low)} 句" if len(low) > 4 else ""
    return (
        f"台词覆盖不足（最低 {result.get('min'):.2f} / 阈值 "
        f"{float(getattr(settings, 'DRAMA_DIALOGUE_MIN_COVERAGE', 0.7)):.2f}）："
        + "；".join(parts) + more
    )

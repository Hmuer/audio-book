"""P0 质检闸门（G1/G2/G3/G5）纯函数库。

设计文档：`docs/research/drama-2026-12/qa.md`、`plan-v2.md` §7.2、`contracts.md` §3。

设计约束（不可改）：
- **纯函数**：不读 DB、不发请求、不写文件、不 import IO 依赖；输入全是调用方已取得的数据；
- **字段以 contracts.md `drama-qa/v1` 为准**：gate 只输出
  `{id, level, metric, threshold, measured, evidence_path, error_kind}`，
  外加一个**非契约**键 `applicable`（`False` 时调用方按 plan-v2 不纳入报告，
  不要把它写进 sidecar，以免污染 schema）；
- **G1 冻结 `shot_monotonic_v1`**：镜级单调对齐，禁止整集贪心/全局最佳匹配；
- **P0 只启用 L1**：`allow_block=False` 是默认值，L0 必须显式开启（且要满足 >3s 且可比率≥0.8）；
- 不依赖 postcheck / compose / drama_routes / shots 的任何实现，可独立单测。

术语：
- *eligible cue*：有实际口播意图、`text` 非空的 cue；
- *comparable cue*：同一镜内按顺序单调匹配、且拼音覆盖率 ≥ `G1_MIN_COVERAGE` 的 cue；
- *deviation*：cue 起点与匹配 ASR 段起点的绝对差（毫秒）。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .dialogue_check import coverage_ratio, spoken_text
from .shot_language import neutralize_prompt_scene_desc

__all__ = [
    "SCHEMA_VERSION",
    "LEVEL_OK", "LEVEL_WARN", "LEVEL_BLOCK", "LEVEL_UNKNOWN",
    "GATE_IDS",
    "DEFAULT_G1_THRESHOLD",
    "DEFAULT_G2_THRESHOLD",
    "DEFAULT_G3_THRESHOLD",
    "DEFAULT_G5_THRESHOLD",
    "G1_MIN_COVERAGE",
    "align_shot_monotonic_v1",
    "align_shots_monotonic_v1",
    "gate_g1_subtitle_drift",
    "gate_g1_from_segments",
    "gate_g2_scene_desc_misread",
    "gate_g3_av_spec",
    "gate_g5_frames_freeze",
    "parse_freezedetect",
    "overall_from_gates",
    "overall_status",
    "report_comparable_ratio",
    "OVERALL_STATUSES",
    "comparable_ratio_of",
    "gate_status",
]

#: 报告 schema 版本（contracts.md §3.2；plan-v2 §7.4 写的 v2 尚未定稿，按契约走 v1）
SCHEMA_VERSION = "drama-qa/v1"

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_BLOCK = "block"
LEVEL_UNKNOWN = "unknown"
GATE_IDS = ("G1", "G2", "G3", "G5")

#: 某闸门 unknown 时是否把 overall.blocking 拉成 true（契约 §3.4 写死的例外）
#: G3（音画时长探测不可用）阻断；G1/G2/G5 一律不阻断。
_UNKNOWN_BLOCKS = {"G3": True}

#: unknown 的 error_kind（contracts.md §3.2 已定三个，G2/G5 两个为本次扩展）
ERROR_ASR_ENVIRONMENT = "asr_environment"
ERROR_LOW_COMPARABILITY = "low_comparability"
ERROR_PROBE_UNAVAILABLE = "probe_unavailable"
ERROR_NO_ELIGIBLE_CUE = "no_eligible_cue"
ERROR_SCENE_DESC_UNAVAILABLE = "scene_desc_unavailable"
ERROR_FRAME_INPUT_UNAVAILABLE = "frame_input_unavailable"

#: G1 阈值（contracts.md §3.2 已冻结）
DEFAULT_G1_THRESHOLD: dict[str, Any] = {
    "warn_ms": 1500,
    "block_ms": 3000,
    "block_min_comparable_ratio": 0.8,
}
#: 镜级单调对齐的最低拼音覆盖率（与 compose._ASR_ALIGN_MIN_COVERAGE 一致）
G1_MIN_COVERAGE = 0.45
#: 单次匹配允许合并的 ASR 段数上限（一句可能被 VAD 切成 2–3 段）
_G1_MAX_TAKE = 3
#: 同分时优先更少段数的宽容度（与 compose 贪心一致）
_G1_SCORE_TOLERANCE = 0.05

#: G2 阈值：W132 实测（旧片命中、新片 0 命中）校准出来的两个数
DEFAULT_G2_THRESHOLD: dict[str, Any] = {
    "scene_desc_cov": 0.55,
    "line_cov": 0.45,
}

#: G3 阈值：契约的时长两项 + 本次扩展的规格项（全部可覆盖）
DEFAULT_G3_THRESHOLD: dict[str, Any] = {
    "warn": 0.3,
    "block": 1.0,
    "expected_width": None,
    "expected_height": None,
    "min_bit_rate": None,
    "require_audio": True,
}

#: G5 阈值：帧数自洽 + 静帧（P0 只观测，不阻断）
DEFAULT_G5_THRESHOLD: dict[str, Any] = {
    "frame_delta_warn": 1,
    "freeze_warn_seconds": 2.0,
}


# ---------------------------------------------------------------- 公共工具 --

def _gate(
    gate_id: str,
    level: str,
    *,
    metric: str,
    threshold: Mapping[str, Any],
    measured: dict | None,
    evidence_path: str = "",
    error_kind: str | None = None,
    applicable: bool = True,
) -> dict:
    """按 `drama-qa/v1` 组装一个 gate。`measured` 为 None 时强制要求 error_kind。"""
    if level == LEVEL_UNKNOWN and not error_kind:
        raise ValueError(f"{gate_id}: level=unknown 必须给 error_kind（契约要求）")
    if measured is None and level != LEVEL_UNKNOWN:
        raise ValueError(f"{gate_id}: measured 为 None 只能是 unknown")
    return {
        "id": gate_id,
        "level": level,
        "metric": metric,
        "threshold": dict(threshold),
        "measured": measured,
        "evidence_path": evidence_path or "",
        "error_kind": error_kind,
        "applicable": applicable,
    }


def gate_status(gate: Mapping[str, Any]) -> str:
    """工作单口径的 `status`：与契约的 `level` 同值（ok|warn|block|unknown）。"""
    return str(gate.get("level") or LEVEL_UNKNOWN)


def _percentile(values: Sequence[float], q: float) -> float:
    """nearest-rank 百分位（样本量小时退化为 max，避免线性插值造出不存在的值）。"""
    if not values:
        raise ValueError("percentile of empty sequence")
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(q * len(ordered) + 0.5)) - 1))
    return float(ordered[idx])


# ------------------------------------------------------- 镜级单调对齐（G1） --

def align_shot_monotonic_v1(
    texts: Sequence[str],
    segments: Sequence[Mapping[str, Any]],
    *,
    min_coverage: float = G1_MIN_COVERAGE,
    stop_on_fail: bool = False,
) -> list[dict]:
    """把一镜的台词按顺序单调对齐到该镜的 ASR 段落（冻结算法的唯一实现）。

    算法与 `compose._align_lines_to_segments` 同构：
    - 指针从 0 开始，每句只尝试**从当前指针起**的 1..3 段窗口（不跨段乱跳）；
    - 取覆盖率最高者；同分（差 ≤0.05）优先更少段数，避免吞掉下一句；
    - 覆盖率 < `min_coverage` 视为该句不可比。

    `stop_on_fail=True` 复现 compose 的「任一句对不上就整镜回退」语义（后续全部不可比）；
    默认 `False` 给出**逐 cue** 结果（契约的 comparable_cue_count 是逐 cue 计数的）。
    对比结果见 `docs/research/drama-2026-12/qa-calibration.md`：两种口径都测了，
    生产冻结口径为 `stop_on_fail=False`（逐 cue），因为它直接对应契约字段定义。

    返回与 `texts` 等长的列表：
    `{text, matched, coverage, seg_index, take, seg_start_ms, seg_end_ms}`。
    """
    out: list[dict] = []
    idx = 0
    total = len(segments)
    failed = False
    for text in texts:
        if failed or idx >= total:
            out.append({"text": text, "matched": False, "coverage": None,
                        "seg_index": None, "take": 0,
                        "seg_start_ms": None, "seg_end_ms": None})
            continue
        best: tuple[float, int, int] | None = None  # (score, take, start_index)
        for start in (idx,):
            for take in range(1, _G1_MAX_TAKE + 1):
                if start + take > total:
                    break
                joined = "".join(str(x.get("text") or "") for x in segments[start:start + take])
                score = coverage_ratio(text, joined)
                if (best is None or score > best[0] + _G1_SCORE_TOLERANCE
                        or (abs(score - best[0]) <= _G1_SCORE_TOLERANCE and take < best[1])):
                    best = (score, take, start)
        if best is None or best[0] < min_coverage:
            if stop_on_fail:
                failed = True
            out.append({"text": text, "matched": False,
                        "coverage": None if best is None else round(best[0], 4),
                        "seg_index": None, "take": 0,
                        "seg_start_ms": None, "seg_end_ms": None})
            continue
        score, take, start = best
        span = segments[start:start + take]
        out.append({
            "text": text,
            "matched": True,
            "coverage": round(score, 4),
            "seg_index": start,
            "take": take,
            "seg_start_ms": int(span[0].get("start_ms") or 0),
            "seg_end_ms": int(span[-1].get("end_ms") or 0),
        })
        idx = start + take
    return out


def align_shots_monotonic_v1(
    cues: Iterable[Mapping[str, Any]],
    shot_segments: Mapping[Any, Sequence[Mapping[str, Any]]],
    shot_bases: Mapping[Any, int],
    *,
    min_coverage: float = G1_MIN_COVERAGE,
    stop_on_fail: bool = False,
) -> list[dict]:
    """按镜分组做单调对齐，产出 gate_g1 需要的 alignment 记录。

    cues: `[{shot_id, text, start_ms}]`（`start_ms` 是整集成片时间轴）；
    shot_segments: `{shot_id: [{start_ms, end_ms, text}]}`（该镜**本地**时间轴）；
    shot_bases: `{shot_id: base_ms}`（该镜在成片里的起始偏移）。

    返回 `[{shot_id, base_ms, matches: [...]}]`，每个 match 含
    `{text, cue_start_ms, matched, coverage, seg_start_ms(本地), seg_end_ms(本地), deviation_ms}`。
    """
    bases = {str(k): int(v) for k, v in shot_bases.items()}
    segs = {str(k): list(v) for k, v in shot_segments.items()}
    grouped: dict[str, list[dict]] = {}
    order: list[str] = []
    for cue in cues:
        key = str(cue.get("shot_id"))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(dict(cue))

    alignments: list[dict] = []
    for key in order:
        shot_cues = grouped[key]
        base = bases.get(key, 0)
        seg_list = segs.get(key) or []
        texts = [str(c.get("text") or "") for c in shot_cues]
        results = align_shot_monotonic_v1(
            texts, seg_list, min_coverage=min_coverage, stop_on_fail=stop_on_fail,
        )
        matches: list[dict] = []
        for cue, res in zip(shot_cues, results):
            cue_start = int(cue.get("start_ms") or 0)
            seg_local = res.get("seg_start_ms")
            dev = None
            if res["matched"] and seg_local is not None:
                dev = abs(cue_start - (base + int(seg_local)))
            matches.append({
                "text": res["text"],
                "cue_start_ms": cue_start,
                "matched": bool(res["matched"]),
                "coverage": res.get("coverage"),
                "seg_start_ms": seg_local,
                "seg_end_ms": res.get("seg_end_ms"),
                "deviation_ms": dev,
                "usable": res["matched"] and dev is not None,
            })
        alignments.append({"shot_id": key, "base_ms": base, "matches": matches})
    return alignments


# ------------------------------------------------------------------ G1 闸门 --

def gate_g1_subtitle_drift(
    *,
    alignments: Sequence[Mapping[str, Any]] | None,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
    asr_error: str | None = None,
    allow_block: bool = False,
) -> dict:
    """G1 字幕-语音漂移（`shot_monotonic_v1`）。

    输入是 `align_shots_monotonic_v1` 的产物（已含 cue 与匹配段）。
    - 无 eligible cue（对齐记录里一条都没有）→ known 但无分母：level=unknown,
      error_kind=no_eligible_cue, measured=None, applicable=False（plan-v2：不纳入报告）；
    - `asr_error`（ASR 环境失败）→ unknown / asr_environment；
    - 有分母但 comparable=0 → unknown / low_comparability；
    - 默认 `allow_block=False`（P0 只 L1），即使 >3s 也只升到 warn。
    """
    thr = dict(DEFAULT_G1_THRESHOLD if threshold is None else threshold)
    warn_ms = int(thr.get("warn_ms", 1500))
    block_ms = int(thr.get("block_ms", 3000))
    block_ratio = float(thr.get("block_min_comparable_ratio", 0.8))

    if asr_error:
        return _gate("G1", LEVEL_UNKNOWN, metric="shot_monotonic_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_ASR_ENVIRONMENT)

    rows: list[dict] = []
    for al in alignments or []:
        for m in al.get("matches") or []:
            if str(m.get("text") or "").strip():
                rows.append(m)

    eligible = len(rows)
    if eligible == 0:
        return _gate("G1", LEVEL_UNKNOWN, metric="shot_monotonic_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_NO_ELIGIBLE_CUE, applicable=False)

    comparable = [m for m in rows if m.get("usable")]
    deviations = [float(m["deviation_ms"]) for m in comparable]
    ratio = len(comparable) / eligible

    warn_count = sum(1 for d in deviations if d > warn_ms)
    block_count = sum(1 for d in deviations if d > block_ms)
    measured = {
        "eligible_cue_count": eligible,
        "comparable_cue_count": len(comparable),
        "max_deviation_ms": int(max(deviations)) if deviations else None,
        "median_deviation_ms": int(round(_percentile(deviations, 0.5))) if deviations else None,
        "p95_deviation_ms": int(round(_percentile(deviations, 0.95))) if deviations else None,
        # 契约外的诊断计数（报告 writer 可忽略；用于 L0 条件判定与修复排序）
        "warn_cue_count": warn_count,
        "block_cue_count": block_count,
        "unmatched_cue_count": eligible - len(comparable),
        "comparable_ratio": round(ratio, 4),
    }

    if not deviations:
        return _gate("G1", LEVEL_UNKNOWN, metric="shot_monotonic_v1", threshold=thr,
                     measured=measured, evidence_path=evidence_path,
                     error_kind=ERROR_LOW_COMPARABILITY, applicable=False)

    level = LEVEL_OK
    if warn_count:
        level = LEVEL_WARN
    can_block = (
        allow_block
        and block_count > 0
        and ratio >= block_ratio
    )
    if can_block:
        level = LEVEL_BLOCK
    return _gate("G1", level, metric="shot_monotonic_v1", threshold=thr,
                 measured=measured, evidence_path=evidence_path)


def gate_g1_from_segments(
    cues: Iterable[Mapping[str, Any]],
    shot_segments: Mapping[Any, Sequence[Mapping[str, Any]]],
    shot_bases: Mapping[Any, int],
    *,
    min_coverage: float = G1_MIN_COVERAGE,
    stop_on_fail: bool = False,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
    asr_error: str | None = None,
    allow_block: bool = False,
) -> dict:
    """便捷入口：直接从 cue + 镜级 ASR 段 + 基址算 G1（不写死调用方）。"""
    if asr_error:
        return gate_g1_subtitle_drift(alignments=None, threshold=threshold,
                                      evidence_path=evidence_path,
                                      asr_error=asr_error, allow_block=allow_block)
    alignments = align_shots_monotonic_v1(
        cues, shot_segments, shot_bases,
        min_coverage=min_coverage, stop_on_fail=stop_on_fail,
    )
    return gate_g1_subtitle_drift(
        alignments=alignments, threshold=threshold, evidence_path=evidence_path,
        allow_block=allow_block,
    )


# ------------------------------------------------------------------ G2 闸门 --

def gate_g2_scene_desc_misread(
    *,
    segments: Sequence[Mapping[str, Any]] | None,
    line_texts: Sequence[str],
    scene_desc: str | Sequence[str] | None,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """G2 scene_desc 被当台词念（口播越界）。

    判定：某 ASR 段「与中性化 scene_desc 覆盖率 ≥ 0.55」**且**「与所有台词的
    最大覆盖率 ≤ 0.45」→ 误念。两个阈值是 W132 实测校准值（旧片命中、
    新规则片 0 命中），改动必须在 qa-calibration.md 留新证据。

    注意：这是 P0 的**契约 + 纯函数实现**，按 plan-v2 不接生产视频链路，
    因此永不 block（level 最多 warn）。
    """
    thr = dict(DEFAULT_G2_THRESHOLD if threshold is None else threshold)
    sd_cov_thr = float(thr.get("scene_desc_cov", 0.55))
    line_cov_thr = float(thr.get("line_cov", 0.45))

    descs = [scene_desc] if isinstance(scene_desc, str) else list(scene_desc or [])
    neutral = [neutralize_prompt_scene_desc(d) for d in descs]
    neutral = [n for n in neutral if n.strip()]
    spoken = [spoken_text(t) for t in line_texts if str(t or "").strip()]

    if segments is None:
        return _gate("G2", LEVEL_UNKNOWN, metric="scene_desc_misread_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_ASR_ENVIRONMENT)
    if not neutral:
        return _gate("G2", LEVEL_UNKNOWN, metric="scene_desc_misread_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_SCENE_DESC_UNAVAILABLE)

    texts = [str(s.get("text") or "").strip() for s in segments]
    texts = [t for t in texts if t]
    if not texts:
        return _gate("G2", LEVEL_UNKNOWN, metric="scene_desc_misread_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_ASR_ENVIRONMENT, applicable=False)

    misreads: list[dict] = []
    for text in texts:
        # 关键：两个覆盖率都以**该 ASR 段**为参照归一（matched/len(段)），
        # 否则长 scene_desc 会把分母撑大，段落在尾部被念出来也测不到（实测踩过）。
        # 这与 W132 的 `seg_in_ref` 口径一致，0.55/0.45 也是在那个口径下校准的。
        sd_score = max((coverage_ratio(text, n) for n in neutral), default=0.0)
        line_score = max((coverage_ratio(text, s) for s in spoken), default=0.0)
        hit = sd_score >= sd_cov_thr and line_score <= line_cov_thr
        if hit:
            misreads.append({"text": text, "scene_desc_cov": round(sd_score, 3),
                             "line_cov": round(line_score, 3)})

    measured = {
        "segment_count": len(texts),
        "misread_segment_count": len(misreads),
        "misread_ratio": round(len(misreads) / len(texts), 4),
        "examples": [m["text"] for m in misreads[:3]],
    }
    level = LEVEL_WARN if misreads else LEVEL_OK
    return _gate("G2", level, metric="scene_desc_misread_v1", threshold=thr,
                 measured=measured, evidence_path=evidence_path)


# ------------------------------------------------------------------ G3 闸门 --

def gate_g3_av_spec(
    *,
    probe: Mapping[str, Any] | None,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """G3 音画规格（客观 L0）：时长差、音轨存在、分辨率、码率。

    `probe` 是 ffprobe 解析后的**纯数据**，必需键：
    `video_seconds / audio_seconds`（缺一即 unknown / probe_unavailable）。
    可选键：`has_audio`、`video_codec`、`audio_codec`、`width`、`height`、`bit_rate`、
    `nb_read_frames`、`r_frame_rate`。

    契约只冻结时长两项（warn 0.3 / block 1.0）；分辨率/码率/音轨为本次扩展的规格项，
    存在即检查、缺省即跳过（不因为没给期望分辨率就判 unknown）。
    无音轨按客观缺陷处理为 block（成片必然无声）。
    """
    thr = dict(DEFAULT_G3_THRESHOLD if threshold is None else threshold)
    warn_s = float(thr.get("warn", 0.3))
    block_s = float(thr.get("block", 1.0))

    if not probe:
        return _gate("G3", LEVEL_UNKNOWN, metric="av_duration_delta_seconds", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_PROBE_UNAVAILABLE)
    try:
        video_s = float(probe.get("video_seconds"))
        audio_s = float(probe.get("audio_seconds"))
    except (TypeError, ValueError):
        return _gate("G3", LEVEL_UNKNOWN, metric="av_duration_delta_seconds", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_PROBE_UNAVAILABLE)

    delta = abs(video_s - audio_s)
    measured: dict[str, Any] = {
        "video_seconds": round(video_s, 3),
        "audio_seconds": round(audio_s, 3),
        "delta_seconds": round(delta, 3),
    }
    reasons: list[str] = []

    if delta > block_s:
        level = LEVEL_BLOCK
        reasons.append("av_delta_block")
    elif delta > warn_s:
        level = LEVEL_WARN
        reasons.append("av_delta_warn")
    else:
        level = LEVEL_OK

    has_audio = probe.get("has_audio")
    if has_audio is False:
        level = LEVEL_BLOCK
        reasons.append("missing_audio_stream")
    elif thr.get("require_audio") and has_audio is None and audio_s <= 0:
        level = LEVEL_BLOCK
        reasons.append("missing_audio_stream")

    exp_w, exp_h = thr.get("expected_width"), thr.get("expected_height")
    width, height = probe.get("width"), probe.get("height")
    if exp_w is not None and width is not None and int(width) != int(exp_w):
        if level in (LEVEL_OK,):
            level = LEVEL_WARN
        reasons.append("width_mismatch")
    if exp_h is not None and height is not None and int(height) != int(exp_h):
        if level in (LEVEL_OK,):
            level = LEVEL_WARN
        reasons.append("height_mismatch")

    min_br = thr.get("min_bit_rate")
    bit_rate = probe.get("bit_rate")
    if min_br is not None and bit_rate is not None and int(bit_rate) < int(min_br):
        if level in (LEVEL_OK,):
            level = LEVEL_WARN
        reasons.append("bit_rate_low")

    # 契约外的诊断字段：期望值只做「给出则校验」，不在缺省时污染 measured
    measured["width"] = width
    measured["height"] = height
    measured["bit_rate"] = bit_rate
    measured["video_codec"] = probe.get("video_codec")
    measured["audio_codec"] = probe.get("audio_codec")
    measured["reasons"] = reasons
    return _gate("G3", level, metric="av_duration_delta_seconds", threshold=thr,
                 measured=measured, evidence_path=evidence_path)


# ------------------------------------------------------------------ G5 闸门 --

def parse_freezedetect(stderr: str) -> list[dict]:
    """解析 ffmpeg `freezedetect` 的 `freeze_start/freeze_end/freeze_duration`。

    ffmpeg 把它打到 stderr 的 info 日志里，形如：
    `[freezedetect @ 0x...] lavfi.freeze_start: 3.04`
    返回 `[{start_s, end_s, duration_s}]`；未闭合的末尾片段 end_s=None。
    """
    starts: list[float] = []
    rows: list[dict] = []
    for raw in str(stderr or "").splitlines():
        line = raw.strip()
        val = None
        for key in ("freeze_start:", "freeze_end:", "freeze_duration:"):
            if key in line:
                val = (key, line.split(key, 1)[1].strip().split()[0] if
                       line.split(key, 1)[1].strip() else "")
                break
        if val is None:
            continue
        key, num = val
        try:
            f = float(num)
        except (TypeError, ValueError):
            continue
        if key == "freeze_start:":
            starts.append(f)
            rows.append({"start_s": round(f, 3), "end_s": None, "duration_s": None})
        elif key == "freeze_end:" and rows:
            rows[-1]["end_s"] = round(f, 3)
            if rows[-1]["start_s"] is not None:
                rows[-1]["duration_s"] = round(f - rows[-1]["start_s"], 3)
        elif key == "freeze_duration:" and rows and rows[-1]["duration_s"] is None:
            rows[-1]["duration_s"] = round(f, 3)
    return rows


def gate_g5_frames_freeze(
    *,
    probe: Mapping[str, Any] | None,
    freeze_spans: Sequence[Mapping[str, Any]] | None = None,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """G5 帧数自洽 + 静帧（P0 只观测，永不 block）。

     帧数自洽：`|nb_read_frames - round(duration * fps)| > 1` 记 warn。
    **`duration_seconds` 必须是视频流时长**（`-show_entries stream=duration`），
    不能用容器 `format=duration`——后者含音频补齐，实测会把 0 帧差虚报成 3 帧。
    该检查能抓 VFR/截断/丢帧；1080p/24fps 的正常成片应差 0–1 帧。
    静帧：任一 freeze 段 ≥ `freeze_warn_seconds`（默认 2.0s）记 warn。
    """
    thr = dict(DEFAULT_G5_THRESHOLD if threshold is None else threshold)
    frame_warn = int(thr.get("frame_delta_warn", 1))
    freeze_warn = float(thr.get("freeze_warn_seconds", 2.0))

    if not probe:
        return _gate("G5", LEVEL_UNKNOWN, metric="frame_freeze_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_FRAME_INPUT_UNAVAILABLE)

    nb = probe.get("nb_read_frames")
    dur = probe.get("duration_seconds")
    fps = probe.get("r_frame_rate")

    measured: dict[str, Any] = {}
    reasons: list[str] = []
    level = LEVEL_OK

    if nb is not None and dur is not None and fps:
        try:
            fps_val = float(str(fps).split("/")[0]) / max(1.0, float(str(fps).split("/")[1])) \
                if "/" in str(fps) else float(fps)
            expected = round(float(dur) * fps_val)
            delta = abs(int(nb) - expected)
            measured.update({"nb_read_frames": int(nb), "expected_frames": int(expected),
                             "frame_delta": int(delta), "r_frame_rate": str(fps)})
            if delta > frame_warn:
                level = LEVEL_WARN
                reasons.append("frame_count_mismatch")
        except (TypeError, ValueError, ZeroDivisionError):
            reasons.append("frame_input_unparsable")
    else:
        reasons.append("frame_input_missing")

    spans = list(freeze_spans or [])
    longest = 0.0
    for s in spans:
        d = s.get("duration_s")
        if d is None and s.get("start_s") is not None and s.get("end_s") is not None:
            d = float(s["end_s"]) - float(s["start_s"])
        if d is not None:
            longest = max(longest, float(d))
    measured["freeze_span_count"] = len(spans)
    measured["freeze_max_seconds"] = round(longest, 3)
    if longest >= freeze_warn:
        if level == LEVEL_OK:
            level = LEVEL_WARN
        reasons.append("freeze_detected")

    if "frame_input_missing" in reasons and "freeze_span_count" in measured and not spans:
        # 帧信息缺失且静帧也未探测 → 不知道，不乱判
        return _gate("G5", LEVEL_UNKNOWN, metric="frame_freeze_v1", threshold=thr,
                     measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_FRAME_INPUT_UNAVAILABLE)

    measured["reasons"] = reasons
    return _gate("G5", level, metric="frame_freeze_v1", threshold=thr,
                 measured=measured, evidence_path=evidence_path)


# ------------------------------------------------------------- 报告聚合工具 --

def comparable_ratio_of(gate: Mapping[str, Any]) -> float | None:
    """取 G1 的可比率；未知/无分母返回 None（契约：不得写 0 充数）。"""
    measured = gate.get("measured") or {}
    if gate.get("id") != "G1" or not measured:
        return None
    eligible = measured.get("eligible_cue_count") or 0
    if not eligible:
        return None
    ratio = measured.get("comparable_ratio")
    if ratio is None:
        comp = measured.get("comparable_cue_count") or 0
        return round(comp / eligible, 4)
    return float(ratio)


#: W304：`overall.status` 四态（三态优先于一切：「没做完」与「做坏了」分开）
OVERALL_STATUSES = ("incomplete", "blocked", "unknown", "pass")


def overall_status(overall: Mapping[str, Any] | None) -> str:
    """从 `overall` 取状态；兼容 W304 之前落库的旧报告 `{blocking, unknown, comparable_ratio}`。

    旧报告的 `blocking/unknown` 仍可映射；没有 `status` 时按同样优先级推导。
    彻底缺失（None/空）→ `unknown`（不得当 pass 放行）。
    """
    if not isinstance(overall, Mapping) or not overall:
        return "unknown"
    status = str(overall.get("status") or "")
    if status in OVERALL_STATUSES:
        return status
    if bool(overall.get("blocking")):
        return "blocked"
    if bool(overall.get("unknown")):
        return "unknown"
    if "blocking" in overall or "unknown" in overall:
        return "pass"
    return "unknown"


def report_comparable_ratio(gates: Sequence[Mapping[str, Any]]) -> float | None:
    """报告顶层 `comparable_ratio`：只认 G1，按 cue 数加权，无分母为 None。"""
    ratio = None
    for g in gates:
        if g.get("applicable", True) and g.get("id") == "G1":
            ratio = comparable_ratio_of(g)
    return ratio


def overall_from_gates(
    gates: Sequence[Mapping[str, Any]],
    *,
    missing_items: Sequence[Mapping[str, Any]] | None = None,
    items: Sequence[Mapping[str, Any]] | None = None,
    defects: Sequence[Mapping[str, Any]] | None = None,
) -> dict:
    """汇总 `overall{status, missing_items}`（W304；产品口径见 incomplete-spec-20261217）。

    **判定顺序「先坏后缺」**（2026-12-17 产品定稿）：
    - `blocked`：任一**实际执行**的闸门 level=block（G3 unknown 按契约同 blocked），
      **或**必备件里有 `defective`（文件在但坏了/解不开）；
    - `incomplete`：没有 blocked，但有 `missing` 或缺 `unverifiable`（无法确认 ≠ pass）；
    - `pass`：无缺件、无阻断、无 unknown；
    - `unknown`：仅在没有任何项、且闸门全是 unknown 时（保留给「什么都没检」的场景）。
    旧调用只传 `missing_items`（无 state）→ 按 `missing` 处理。
    `comparable_ratio` 在报告顶层（`report_comparable_ratio`），不在 overall 里。
    """
    rows: list[dict] = []
    for src in (items, missing_items):
        for x in (src or []):
            row = dict(x)
            row.setdefault("state", "missing")
            rows.append(row)
    actual = [g for g in gates if g.get("applicable", True)]
    blocking = any(g.get("level") == LEVEL_BLOCK for g in actual)
    unknown = any(g.get("level") == LEVEL_UNKNOWN for g in actual)
    for g in actual:
        if g.get("level") == LEVEL_UNKNOWN and _UNKNOWN_BLOCKS.get(str(g.get("id"))):
            blocking = True
    defective = any(str(r.get("state")) == "defective" for r in rows)
    defective = defective or bool(defects)  # 单镜判坏（独立于缺件）也按 blocked
    lacking = [r for r in rows if str(r.get("state")) in ("missing", "unverifiable")]
    if blocking or defective:
        status = "blocked"
    elif lacking:
        status = "incomplete"
    elif unknown and not rows:
        status = "unknown"
    else:
        status = "pass"
    return {"status": status, "missing_items": lacking}
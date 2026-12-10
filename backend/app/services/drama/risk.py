"""结构重复风险评分（W107）：只出指标与告警，绝不阻断。

用户/架构口径（2026-12-10 定）：
1. **一场一镜后每集只有 4 个 shot**，n=4 上任何占比/方差都没有统计意义 →
   指标**按整卷/整项目聚合**，输出必须带 n，n<8 明确标注「样本不足，仅供参考」。
2. **不设 2/3/4 这类拍定阈值** → 只输出分位数（p50/p70/p90），把项目里
   **已通过质检的集**当基线，标注当前集相对基线的位置；等积累 10+ 集再谈阈值。

只用现有字段能精确判定的四类：场景复用、机位单调（static 占比）、描述雷同
（`scene_desc` 两两 difflib）、时长分布（方差/极差）。
"""
from __future__ import annotations

import difflib
import json
import logging
import statistics
from itertools import combinations

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaEpisode, DramaShot
from ...db.session import get_session_factory

logger = logging.getLogger(__name__)

RISK_VERSION = 1
#: 两两相似度的最大样本数（千集规模下 O(n^2) 会爆，按固定步长抽样，结果确定性）
_PAIRWISE_SAMPLE = 120
#: 视为「已通过质检」的集状态（用作基线）
_QC_PASSED_STATUS = ("video_ready", "composed", "exported")
#: 低于该样本量不给出结论
_MIN_SAMPLES = 8
#: 需要写进告警的指标（其余只进 JSON）
_WARN_METRICS = ("scene_reuse_rate", "camera_static_ratio", "desc_sim_max")
#: 构图观测指标（W128）：只进 JSON/基线分位数，不设「重复即失败」阈值
_COMPOSITION_METRICS = (
    "composition_unique_ratio", "composition_max_run", "over_shoulder_ratio",
    "camera_contact_ratio", "axis_override_count", "composition_missing",
)


def risk_enabled() -> bool:
    return bool(getattr(settings, "DRAMA_RISK_WARN", True))


def _percentile(values: list[float], p: float) -> float | None:
    """分位数（线性插值，p=0.5 → p50）。空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 4)
    pos = (len(ordered) - 1) * max(0.0, min(1.0, p))
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return round(float(ordered[low] + (ordered[high] - ordered[low]) * frac), 4)


def _pairwise(descs: list[str]) -> tuple[float | None, float | None]:
    """scene_desc 两两 difflib 相似度：返回 (最高分, 均值)。

    描述为空/只有 1 条时无意义，返回 (None, None)。样本过大时按固定步长抽样。
    """
    texts = [x for x in descs if x]
    if len(texts) < 2:
        return None, None
    if len(texts) > _PAIRWISE_SAMPLE:
        step = len(texts) / _PAIRWISE_SAMPLE
        texts = [texts[int(i * step)] for i in range(_PAIRWISE_SAMPLE)]
    scores = [
        difflib.SequenceMatcher(None, a, b).ratio()
        for a, b in combinations(texts, 2)
    ]
    if not scores:
        return None, None
    return round(max(scores), 4), round(sum(scores) / len(scores), 4)


def compute_metrics(shots: list) -> dict:
    """一组镜头（整集/整卷/整项目）的结构指标。纯函数，便于单测。"""
    n = len(shots)
    if n == 0:
        return {"n": 0}

    scene_ids = [int(getattr(s, "scene_asset_id", 0) or 0) for s in shots]
    scene_ids = [x for x in scene_ids if x]
    max_run = 0
    run = 1
    for prev, cur in zip(scene_ids, scene_ids[1:]):
        run = run + 1 if prev == cur else 1
        max_run = max(max_run, run)
    if scene_ids:
        max_run = max(max_run, 1)
    reuse_rate = (1 - len(set(scene_ids)) / len(scene_ids)) if scene_ids else 0.0

    static = sum(1 for s in shots if str(getattr(s, "camera_move", "") or "") == "static")
    static_ratio = static / n

    desc_max, desc_mean = _pairwise(
        [str(getattr(s, "scene_desc", "") or "").strip() for s in shots]
    )

    durations = [int(getattr(s, "duration_sec", 0) or 0) for s in shots]
    durations = [x for x in durations if x > 0]
    dur_var = round(float(statistics.pvariance(durations)), 3) if len(durations) > 1 else 0.0
    dur_range = (max(durations) - min(durations)) if durations else 0

    composition = _composition_metrics(shots)

    return {
        "n": n,
        "scene_reuse_max_run": int(max_run),
        "scene_reuse_rate": round(float(reuse_rate), 4),
        "camera_static_ratio": round(float(static_ratio), 4),
        "desc_sim_max": desc_max,
        "desc_sim_mean": desc_mean,
        "duration_var": round(dur_var, 3),
        "duration_range": int(dur_range),
        "duration_mean": round(sum(durations) / len(durations), 2) if durations else 0.0,
        **composition,
    }


def _blocking_of(shot) -> tuple[dict, dict]:
    """读 staging/eyeline：顶层列优先，回退 shot_language_json.normalized。"""
    staging = _jdict(getattr(shot, "staging", "{}"))
    eyeline = _jdict(getattr(shot, "eyeline", "{}"))
    if staging and eyeline:
        return staging, eyeline
    payload = _jdict(getattr(shot, "shot_language_json", "{}"))
    normalized = payload.get("normalized") if isinstance(payload, dict) else None
    if isinstance(normalized, dict):
        staging = staging or _jdict(normalized.get("staging"))
        eyeline = eyeline or _jdict(normalized.get("eyeline"))
    return staging, eyeline


def _jdict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return val if isinstance(val, dict) else {}
    return {}


def _composition_metrics(shots: list) -> dict:
    """构图观测（W128 §4.4）：只输出指标，不设阈值、不下结论。"""
    from .shot_language import composition_key as _ckey

    keys: list[str] = []
    missing = 0
    dialogue_slots = 0
    ots = 0
    contact_counts: dict[str, int] = {}
    eyeline_total = 0
    axis_override = 0
    for shot in shots:
        staging, eyeline = _blocking_of(shot)
        participants = staging.get("participants") if isinstance(staging, dict) else None
        if not (isinstance(participants, list) and participants):
            missing += 1
            continue
        keys.append(_ckey(staging, eyeline))
        mode = str(staging.get("mode") or "")
        if mode in ("over_shoulder", "side_profile") or eyeline.get("mode") == "partner":
            dialogue_slots += 1
            if mode == "over_shoulder":
                ots += 1
        contact = str(eyeline.get("cameraContact") or "forbidden")
        contact_counts[contact] = contact_counts.get(contact, 0) + 1
        eyeline_total += 1
        payload = _jdict(getattr(shot, "shot_language_json", "{}"))
        warnings = payload.get("warnings") if isinstance(payload, dict) else None
        if isinstance(warnings, list) and "axis_preserved" in warnings:
            axis_override += 1

    # composition_max_run：同场拆段只算一次，按镜序压缩成「场序列」后数连续相同 key
    scene_keys: list[str] = []
    last_scene = object()
    for shot in shots:
        scene = (str(getattr(shot, "episode_id", "") or ""),
                 str(getattr(shot, "scene_no", "") or ""))
        staging, eyeline = _blocking_of(shot)
        participants = staging.get("participants") if isinstance(staging, dict) else None
        key = _ckey(staging, eyeline) if (isinstance(participants, list)
                                          and participants) else ""
        if scene != last_scene:
            scene_keys.append(key)
            last_scene = scene
        elif key and not scene_keys[-1]:
            scene_keys[-1] = key
    max_run = 0
    run = 0
    prev = None
    for key in scene_keys:
        if not key:
            run = 0
            prev = None
            continue
        run = run + 1 if key == prev else 1
        prev = key
        max_run = max(max_run, run)

    n_with = len(keys)
    return {
        "composition_unique_ratio": (round(len(set(keys)) / n_with, 4)
                                     if n_with else None),
        "composition_max_run": int(max_run),
        "over_shoulder_ratio": (round(ots / dialogue_slots, 4)
                                if dialogue_slots else None),
        "camera_contact_ratio": (
            round(sum(v for k, v in contact_counts.items() if k != "forbidden")
                  / eyeline_total, 4) if eyeline_total else None),
        "camera_contact_counts": dict(contact_counts),
        "axis_override_count": int(axis_override),
        "composition_missing": int(missing),
    }


def _metric_vector(shots: list) -> dict:
    m = compute_metrics(shots)
    return {k: m.get(k) for k in (
        "scene_reuse_max_run", "scene_reuse_rate", "camera_static_ratio",
        "desc_sim_max", "desc_sim_mean", "duration_var", "duration_range",
        *_COMPOSITION_METRICS,
    )}


def summarize(compare_metrics: dict, baseline: dict, *, label: str = "本卷") -> list[dict]:
    """把聚合指标（整卷/整项目）与基线分位数对比成告警条目。

    只描述位置、不做阈值判定；单集（n=4）不参与结论，只用聚合样本。
    """
    items: list[dict] = []
    p90 = baseline.get("p90") or {}
    p50 = baseline.get("p50") or {}
    n_baseline = int(baseline.get("n") or 0)
    suffix = "（基线样本不足，仅供参考）" if n_baseline < _MIN_SAMPLES else ""
    for key in _WARN_METRICS:
        value = compare_metrics.get(key)
        hi = p90.get(key)
        mid = p50.get(key)
        if value is None or hi is None:
            continue
        if value > hi:
            items.append({
                "rule": f"risk_{key}",
                "msg": (f"{label} {key}={value} 高于项目基线 p90={hi}"
                        f"（p50={mid}，基线 {n_baseline} 集，本卷 n={compare_metrics.get('n')} 镜）"
                        f"{suffix}"),
            })
    return items


async def _load_project_shots(drama_id: str) -> list[tuple]:
    """整项目镜头 + 所属集信息（按集序、镜序稳定排序）。"""
    factory = get_session_factory()
    async with factory() as s:
        episodes = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        )).scalars().all()
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
        )).scalars().all()
    ep_by_id = {ep.id: ep for ep in episodes}
    ordered = sorted(
        (sh for sh in shots if sh.episode_id in ep_by_id),
        key=lambda sh: (int(ep_by_id[sh.episode_id].idx or 0), int(sh.idx or 0)),
    )
    return [(ep_by_id[sh.episode_id], sh) for sh in ordered], episodes


def _baseline(episode_rows: list, shots_by_ep: dict) -> dict:
    """已通过质检的集作为基线：每集一个指标向量 → p50/p70/p90。"""
    vectors: list[dict] = []
    for ep in episode_rows:
        if (ep.status or "") not in _QC_PASSED_STATUS:
            continue
        shots = shots_by_ep.get(ep.id) or []
        if len(shots) < 2:
            continue
        vectors.append(_metric_vector(shots))
    n = len(vectors)
    out = {"n": n, "p50": {}, "p70": {}, "p90": {}}
    for key in ("scene_reuse_max_run", "scene_reuse_rate", "camera_static_ratio",
                "desc_sim_max", "desc_sim_mean", "duration_var", "duration_range",
                *_COMPOSITION_METRICS):
        values = [v[key] for v in vectors if v.get(key) is not None]
        out["p50"][key] = _percentile(values, 0.50)
        out["p70"][key] = _percentile(values, 0.70)
        out["p90"][key] = _percentile(values, 0.90)
    return out


async def run_risk_check(drama_id: str, episode_id: str) -> dict:
    """跑一次结构重复评估：写 shot.preflight_warn_json + episode.risk_warn_json。"""
    if not risk_enabled():
        return {"skipped": "disabled"}

    loaded, episodes = await _load_project_shots(drama_id)
    if not loaded:
        return {"skipped": "no_shots"}
    shots_by_ep: dict[str, list] = {}
    for ep, shot in loaded:
        shots_by_ep.setdefault(ep.id, []).append(shot)

    current = next((ep for ep in episodes if ep.id == episode_id), None)
    if current is None:
        return {"skipped": "episode_not_found"}
    current_shots = shots_by_ep.get(episode_id) or []
    if not current_shots:
        return {"skipped": "no_shots"}

    episode_metrics = compute_metrics(current_shots)

    volume_id = getattr(current, "volume_id", None)
    volume_shots: list = []
    if volume_id:
        for ep in episodes:
            if getattr(ep, "volume_id", None) == volume_id:
                volume_shots.extend(shots_by_ep.get(ep.id) or [])
    volume_metrics = compute_metrics(volume_shots) if volume_shots else {"n": 0}

    project_shots = [sh for _ep, sh in loaded]
    project_metrics = compute_metrics(project_shots)
    baseline = _baseline(episodes, shots_by_ep)

    # 结论只用聚合样本：一场一镜时单集只有 4 镜，n=4 的占比/方差没有统计意义。
    compare_metrics = volume_metrics if int(volume_metrics.get("n") or 0) else project_metrics
    label = "本卷" if compare_metrics is volume_metrics else "本项目"
    warnings = summarize(compare_metrics, baseline, label=label)

    n_episodes = len([ep for ep in episodes if shots_by_ep.get(ep.id)])
    notes: list[str] = []
    if int(episode_metrics.get("n") or 0) < _MIN_SAMPLES:
        notes.append(
            f"本集仅 {episode_metrics.get('n')} 个镜头，单集指标仅供参考；"
            f"结论按{label}聚合（n={compare_metrics.get('n')} 镜）"
        )
    if n_episodes < _MIN_SAMPLES:
        notes.append(f"项目仅 {n_episodes} 集有分镜（样本不足，仅供参考）")

    result = {
        "version": RISK_VERSION,
        "episode_id": episode_id,
        "episode_idx": int(getattr(current, "idx", 0) or 0),
        "n": {
            "episode_shots": int(episode_metrics.get("n") or 0),
            "volume_shots": int(volume_metrics.get("n") or 0),
            "project_shots": int(project_metrics.get("n") or 0),
            "project_episodes": n_episodes,
            "baseline_episodes": int(baseline.get("n") or 0),
        },
        "episode": episode_metrics,
        "volume": volume_metrics,
        "project": project_metrics,
        "baseline": baseline,
        "warnings": [
            {"where": f"第{int(getattr(current, 'idx', 0) or 0)}集·结构",
             "rule": item["rule"], "kind": "L1", "msg": item["msg"]}
            for item in warnings
        ],
        "notes": notes,
        # 是否样本不足：以聚合口径（整卷/整项目）和基线集数判定
        "insufficient_samples": bool(
            int(compare_metrics.get("n") or 0) < _MIN_SAMPLES
            or n_episodes < _MIN_SAMPLES
        ),
    }
    await _persist(drama_id, episode_id, result)
    logger.info(
        "[drama] 结构风险 ep=%s shots=%d/%d cameras_static=%.2f "
        "scene_reuse=%.2f desc_max=%s baseline_eps=%d warnings=%d%s",
        episode_id[:8], result["n"]["episode_shots"], result["n"]["project_shots"],
        float(episode_metrics.get("camera_static_ratio") or 0.0),
        float(episode_metrics.get("scene_reuse_rate") or 0.0),
        episode_metrics.get("desc_sim_max"), result["n"]["baseline_episodes"],
        len(result["warnings"]),
        "（样本不足）" if result["insufficient_samples"] else "",
    )
    return result


async def _persist(drama_id: str, episode_id: str, result: dict) -> None:
    """落到既有字段：每镜 preflight_warn_json（覆盖同 rule 旧值）+ 集 risk_warn_json。"""
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        issues = result.get("warnings") or []
        for shot in shots:
            try:
                current = json.loads(shot.preflight_warn_json or "[]")
            except (TypeError, ValueError):
                current = []
            if not isinstance(current, list):
                current = []
            keep = [
                x for x in current
                if not (isinstance(x, dict) and str(x.get("rule") or "").startswith("risk_"))
            ]
            shot.preflight_warn_json = json.dumps(keep + issues, ensure_ascii=False)
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None and hasattr(episode, "risk_warn_json"):
            episode.risk_warn_json = json.dumps(result, ensure_ascii=False)
        await s.commit()
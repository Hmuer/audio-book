"""剧本阶段：每集一次 LLM 调用产出 ⑤（分场正文 + 逐镜分镜）（§8.1.5）。

- 输入：项目级四层压缩摘要（outline_json + drama_assets）+ 原著节选 + 集号 +
  前情摘要 + 上集钩子；
- 一次调用同时产出本集元信息（script_json）、分场正文（scenes_json）与逐镜分镜；
- 落库前做引用完整性 / 用户指定字段 / 分场分镜对应校验，失败整次生成失败（重试后抛错）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot, DramaVolume
from ...db.session import get_session_factory
from . import facts as facts_mod
from pydantic import BaseModel

from . import postprocess
from . import precheck
from . import names as names_mod
from . import text_lint
from . import model_capabilities as cap_mod
from . import shot_language as lang_mod
from .prompts import CAMERA_MAP, EMOTION_MAP, SHOT_SIZES, SCRIPT_PROMPT, SCRIPT_SYSTEM
from .schemas import ScriptResult, script_max_shots, validate_script_result
from .llm_budget import chat_structured_for_stage
from .usage import check_budget, estimate_cost, record_usage
from .util import jdump, jload
from . import scenes as scenes_mod

logger = logging.getLogger(__name__)

EMOTIONS = tuple(EMOTION_MAP.keys())
CAMERA_MOVES = tuple(CAMERA_MAP.keys())
_RETRY_DELAYS = (2.0, 8.0)
_PRECHECK_RETRY_LIMIT = 2


def _shot_count(duration_sec: int, shot_seconds: int, max_shots: int) -> int:
    return max(6, min(max_shots, round(duration_sec / max(1, shot_seconds))))


@dataclass
class MergedShot:
    """落库用的分镜行（scene 模式下一场一镜；shot 模式一对一映射 ShotSpec）。

    不复用 ShotSpec：其 duration_sec 校验上限 15 秒，场景长镜需要到 30 秒。
    """
    scene_no: str | None = None
    scene_desc: str = ""
    asset_ids: list[int] = field(default_factory=list)
    scene_asset_id: int | None = None
    emotion: str = "calm"
    camera_move: str = "static"
    duration_sec: int = 5
    lines: list = field(default_factory=list)
    # W86 镜头语言（LibTV 对齐字段）
    shot_size: str = ""
    character_action: str = ""
    scene_tags: list[str] = field(default_factory=list)
    lighting_and_atmosphere: str = ""
    audio_effects: str = ""
    shot_language: dict = field(default_factory=dict)
    # W123 站位与视线（shot_language.normalized.staging/eyeline 的顶层投影）
    staging: dict = field(default_factory=dict)
    eyeline: dict = field(default_factory=dict)
    # W128 视频模型 Profile 元数据（profileId/provider/model/ruleHits）
    capability: dict = field(default_factory=dict)


def shot_mode() -> str:
    """分镜粒度：scene（默认，一场一镜）/ shot（逐镜，回退旧行为）。"""
    raw = str(getattr(settings, "DRAMA_SHOT_MODE", "scene") or "scene").strip().lower()
    return "shot" if raw == "shot" else "scene"


def scene_max_seconds() -> int:
    """单段场景视频时长上限（秒）：夹取 5–60，默认 30。"""
    raw = getattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30)
    try:
        n = 30 if raw is None or raw == "" else int(raw)
    except (TypeError, ValueError):
        n = 30
    return max(5, min(60, n))


_MIN_SEGMENT_SECONDS = 5  # 拆段后的尾段低于该值时与上一段均分，避免出现 1 秒碎片


def split_duration(total: int, max_sec: int) -> list[int]:
    """按上限填满拆段：25→[25]，45→[30,15]，60→[30,30]，31→[15,16]。

    先用满模型上限（第一段吃满能力），只有尾段短于 5 秒才回退成两段均分。
    """
    total = max(1, int(total))
    max_sec = max(1, int(max_sec))
    if total <= max_sec:
        return [total]
    parts: list[int] = []
    rem = total
    while rem > max_sec:
        parts.append(max_sec)
        rem -= max_sec
    if rem > 0:
        if rem < _MIN_SEGMENT_SECONDS and parts:
            prev = parts.pop()
            merged = prev + rem
            first = merged // 2
            parts.extend([first, merged - first])
        else:
            parts.append(rem)
    return parts


def split_lines_across(lines: list, parts: list[int]) -> list[list]:
    """按台词字数比例把台词顺序切到各段，保持原始顺序与说话人。"""
    buckets: list[list] = [[] for _ in parts]
    if not lines:
        return buckets
    weights = [max(1, len(str(getattr(ln, "text", "") or "").strip())) for ln in lines]
    total = sum(weights)
    shares = [p / max(1, sum(parts)) for p in parts]
    acc = 0.0
    bi, edge = 0, shares[0]
    for ln, w in zip(lines, weights):
        buckets[bi].append(ln)
        acc += w / total
        while bi < len(parts) - 1 and acc >= edge - 1e-9:
            bi += 1
            edge += shares[bi]
    return buckets


def merge_shots_to_scenes(result, *, character_ids: set[int] | None = None,
                          capability=None) -> list[MergedShot]:
    """scene 模式：同一场景内的逐镜合并成一个长镜，超出单段上限再均分。

    - 时长 = 场内各镜之和；台词按字数比例分到各段；
    - 场景正文（scenes_json.content）作为 scene_desc 主锚，缺失时退回拼接逐镜描述；
    - 无 scene_no 的镜自成一镜，不会被错误合场。
    """
    contents = {b.scene_no: (b.content or "") for b in result.scenes if b.scene_no}
    order: list[str] = []
    groups: dict[str, list] = {}
    for i, sp in enumerate(result.shots):
        key = sp.scene_no or f"__solo_{i}"
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(sp)

    max_sec = scene_max_seconds()
    out: list[MergedShot] = []
    # W128：整集共用同一份视频模型 Profile；构图历史用于轴线继承/跨场去重
    profile = capability or cap_mod.resolve_video_profile()
    capability_meta = cap_mod.capability_meta(profile)
    composition_history: list[dict] = []
    for key in order:
        members = groups[key]
        total = sum(max(1, int(m.duration_sec or 5)) for m in members)
        lines = [ln for m in members for ln in (m.lines or [])]
        assets: list[int] = []
        for m in members:
            for aid in (m.asset_ids or []):
                val = int(aid)
                if val not in assets:
                    assets.append(val)
        scene_asset_id = next(
            (m.scene_asset_id for m in members if m.scene_asset_id is not None), None,
        )
        desc = (contents.get(key) or "").strip()
        if not desc:
            desc = "；".join(x for x in (m.scene_desc or "" for m in members) if x)
        emotions = [m.emotion for m in members if m.emotion]
        emotion = max(set(emotions), key=emotions.count) if emotions else "calm"
        camera = next((m.camera_move for m in members if m.camera_move and m.camera_move != "static"),
                      "static")
        parts = split_duration(total, max_sec)
        buckets = split_lines_across(lines, parts)
        entry = (getattr(result, "_director", {}) or {}).get(key) or {}
        # W123：本场出场角色（按资产顺序），用于站位默认焦点与场景分档；
        # 不知道角色类型时留空，只用 speaker 分类（不把道具误当角色）
        scene_chars: list[int] = []
        if character_ids is not None:
            for m in members:
                for aid in (m.asset_ids or []):
                    if int(aid) in character_ids and int(aid) not in scene_chars:
                        scene_chars.append(int(aid))
        # LLM（SCRIPT_PROMPT）给出的站位/视线：GVLM 行里没有时作为兜底输入
        member_staging = next(
            (m.staging for m in members
             if isinstance(getattr(m, "staging", None), dict) and m.staging), None)
        member_eyeline = next(
            (m.eyeline for m in members
             if isinstance(getattr(m, "eyeline", None), dict) and m.eyeline), None)
        # 先按整场编译一次，再按拆段窗口切片：避免每段复制整场动作/整场时间锚点
        base = _scene_language_base(
            entry, members, total, lines, camera, desc, scene_chars,
            member_staging, member_eyeline, profile, capability_meta,
            composition_history, scene_asset_id)
        composition_history.append({
            "scene_no": members[0].scene_no,
            "scene_asset_id": scene_asset_id,
            "character_ids": scene_chars,
            "compositionKey": base.get("compositionKey") or "",
            "templateKey": lang_mod._template_key_of(base.get("staging") or {}),
            "side": lang_mod.COMPOSITION_TEMPLATES.get(
                lang_mod._template_key_of(base.get("staging") or {}) or "", {}
            ).get("side"),
        })
        offset = 0
        line_offset = 0
        for part_no, (part_dur, part_lines) in enumerate(zip(parts, buckets), start=1):
            normalized = lang_mod.slice_language(
                base, offset, offset + part_dur,
                line_offset=line_offset, part_line_count=len(part_lines),
                is_first_part=(offset == 0),
            )
            offset += part_dur
            line_offset += len(part_lines)
            out.append(MergedShot(
                scene_no=members[0].scene_no,
                scene_desc=_part_scene_desc(
                    desc, normalized, part_no, len(parts), offset, part_dur,
                ),
                asset_ids=list(assets),
                scene_asset_id=scene_asset_id,
                emotion=emotion,
                camera_move=str((normalized.get("cameraPlan") or {}).get("cameraMove") or "static"),
                duration_sec=part_dur,
                lines=part_lines,
                **_language_columns(normalized, entry),
            ))
    _enforce_distinct_descs(out)
    return out


def _enforce_distinct_descs(shots: list) -> int:
    """W201 P1：拆段**之后**再查一遍同场相邻镜描述重复（阈值 0.9）。

    生成期的 `_dedupe_shot_descs` 只看得见 LLM 原始 shots，拆段新产生的重复
    它管不到（20 集试跑 22/82 镜重复就是这么漏的）。这里做确定性兜底：
    命中就补「本镜独有」标记（机位/时长/镜号），仍不够就再加镜号前缀，
    保证相邻段文本必然可区分；不花任何 LLM 费用。
    """
    from . import text_lint

    fixed = 0
    for i in range(1, len(shots)):
        prev, cur = shots[i - 1], shots[i]
        if not (getattr(cur, "scene_no", None)
                and cur.scene_no == getattr(prev, "scene_no", None)):
            continue
        desc = cur.scene_desc or ""
        if text_lint.similarity(desc, prev.scene_desc or "") < text_lint.DUP_DESC_RATIO:
            continue
        tag = (f"（本镜独有：{cur.scene_no}-{i + 1}｜{cur.camera_move}"
               f"｜{cur.duration_sec}s）")
        cur.scene_desc = (desc[:900] + tag)[:1024]
        if text_lint.similarity(cur.scene_desc, prev.scene_desc or "") >= 0.9:
            cur.scene_desc = (f"【镜{i + 1}】{desc}"[:900] + tag)[:1024]
        fixed += 1
    if fixed:
        logger.warning("[drama] 拆段描述仍重复，已确定性改写 %d 镜", fixed)
    return fixed


def _part_scene_desc(base: str, normalized: dict, part_no: int, total: int,
                     offset: int, part_dur: int) -> str:
    """W195 缺陷1：同场拆段时给每段一个**可区分的** scene_desc 前缀。

    旧实现把整场场景描述原样复制到每一段（13 镜里 4 镜与前一镜一字不差，
    出图会得到几乎相同的两张图）。这里从切窗后的镜头语言里取「本段景别/
    机位/动作焦点/时间窗」，保证相邻段文本必然不同；窗口内确实没有新动作时
    写「延续前段动作」，仍然是可读的真实信息，不编造。
    """
    base = (base or "")[:900]
    if total <= 1:
        return (base or "")[:1024]
    # 拆段后不能整段复制同场正文（否则相似度 >0.9，出图两张一样）：
    # 只保留前 ~60% 作为场景锚点（至少 24 字），其余由本段机位/景别/焦点承担差异。
    # W201：锚点固定 ≤40 字（20 集实测算 60% 锚点仍有 0.94–0.95 相似度，
    # 长场景正文占比重太大）；其余由本段机位/景别/焦点承担差异。
    anchor_len = min(40, max(24, int(len(base) * 0.25)))
    anchor_text = base[:anchor_len] + ("…" if len(base) > anchor_len else "")
    route = (normalized.get("shotSizeRoute") or [{}])[0] or {}
    size = str(route.get("shotSize") or "")
    purpose = str(route.get("purpose") or "")
    camera = str((normalized.get("cameraPlan") or {}).get("cameraMove") or "static")
    actions = "；".join(
        str(b.get("text") or "") for b in (normalized.get("characterAction") or [])
    )
    # 首段与续段用**不同措辞**开头（"本场开场镜" vs "同场续镜"），
    # 保证即使切窗后景别/机位相同，文本也不是同一句话。
    if part_no == 1:
        head = f"【本场开场镜｜0–{part_dur}秒"
    else:
        head = f"【同场续镜{part_no}/{total}｜{offset}–{offset + part_dur}秒"
    if size:
        head += f"｜{size}"
    if camera and camera != "static":
        head += f"｜机位{camera}"
    if purpose:
        head += f"｜{purpose}"
    head += "】"
    tail = (f"；本段焦点：{actions[:40]}" if actions
            else "；本段延续前段动作，不重复上一镜构图")
    return (head + anchor_text + tail)[:1024]


def _scene_language_base(entry: dict, members: list, duration: int, lines: list,
                         camera: str, desc: str,
                         character_ids: list[int] | None = None,
                         existing_staging: dict | None = None,
                         existing_eyeline: dict | None = None,
                         capability=None, capability_meta: dict | None = None,
                         history: list[dict] | None = None,
                         scene_asset_id: int | None = None) -> dict:
    rows = entry.get("rows") or []
    cached = entry.get("normalized")
    if rows:
        return lang_mod.compile_scene_language(
            scene_no=str(getattr(members[0], "scene_no", "") or ""),
            rows=rows, db_lines=lines, duration_sec=max(1, int(duration)),
            camera_hint=camera, scene_desc=desc,
            character_ids=character_ids or [],
            existing_staging=existing_staging, existing_eyeline=existing_eyeline,
            capability=capability, capability_meta=capability_meta,
            history=history, scene_asset_id=scene_asset_id,
        )
    if isinstance(cached, dict) and cached.get("shotSizeRoute"):
        base = _clamp_normalized(cached, max(1, int(duration)))
        if not base.get("staging") or not base.get("eyeline"):
            # 旧缓存没有站位字段：确定性补齐，保证渲染期不依赖 GVLM
            speakers = [
                int(getattr(ln, "speaker_asset_id", 0) or 0) for ln in lines
            ]
            chars = list(character_ids or [])
            scene_type = lang_mod.classify_scene(chars, speakers)
            warnings: list[str] = []
            blocking = lang_mod.compile_blocking(
                scene_type=scene_type, focus_id=chars[0] if chars else None,
                character_ids=chars, speaker_ids=speakers,
                staging=(base.get("staging") if isinstance(base.get("staging"), dict)
                         and base.get("staging") else existing_staging),
                eyeline=(base.get("eyeline") if isinstance(base.get("eyeline"), dict)
                         and base.get("eyeline") else existing_eyeline),
                capability=capability, history=history,
                scene_asset_id=scene_asset_id, warnings=warnings,
            )
            base = dict(base)
            base["staging"] = blocking["staging"]
            base["eyeline"] = blocking["eyeline"]
            base["compositionKey"] = blocking["compositionKey"]
        return base
    return lang_mod.build_legacy_language({
        "scene_desc": desc,
        "camera_move": camera,
        "duration_sec": duration,
        "lines": lines,
        "staging": existing_staging or {},
        "eyeline": existing_eyeline or {},
    }, character_ids=list(character_ids or []), capability=capability,
        capability_meta=capability_meta, scene_asset_id=scene_asset_id)


def _clamp_normalized(normalized: dict, duration: int) -> dict:
    """缓存复用（无原始 rows）时把时间轴裁到当前段时长。"""
    out = dict(normalized)
    route = [dict(x) for x in normalized.get("shotSizeRoute") or []]
    route = [x for x in route if int(x.get("startSec") or 0) < duration]
    if route:
        route[-1]["endSec"] = duration
        for i in range(1, len(route)):
            if route[i]["startSec"] < route[i - 1]["startSec"]:
                route[i]["startSec"] = route[i - 1]["startSec"]
        out["shotSizeRoute"] = route
    for key in ("characterAction", "audioEffects"):
        items = []
        for raw in normalized.get(key) or []:
            item = dict(raw)
            if int(item.get("startSec") or 0) >= duration:
                continue
            item["endSec"] = min(duration, int(item.get("endSec") or duration))
            items.append(item)
        out[key] = items
    return out


def _language_columns(normalized: dict, entry: dict) -> dict:
    """NormalizedSceneLanguage → 落库列 + 可复核 JSON。"""
    route = normalized.get("shotSizeRoute") or []
    actions = "；".join(
        f"{b['startSec']}–{b['endSec']}秒：{b['text']}"
        for b in normalized.get("characterAction") or []
    )
    audio = "；".join(
        f"{c['startSec']}–{c['endSec']}秒：{c['text']}"
        for c in normalized.get("audioEffects") or []
    )
    source = entry.get("source") or {"provider": "libtv", "status": "legacy",
                                    "fallbackReason": "无导演增强"}
    payload = {
        "schemaVersion": lang_mod.SCHEMA_VERSION,
        "requestHash": entry.get("requestHash") or "",
        "source": source,
        "raw": {"rows": entry.get("raw") or []},
        "normalized": normalized,
        # W128：Profile 元数据 + 构图键（供 risk 观测 / 切档追溯）
        "capability": normalized.get("capability") or {},
        "warnings": list(normalized.get("warnings") or []) + list(entry.get("warnings") or []),
    }
    return {
        "shot_size": str(route[0].get("shotSize") or "") if route else "",
        "character_action": actions,
        "scene_tags": list(normalized.get("sceneTags") or []),
        "lighting_and_atmosphere": str(
            (normalized.get("lightingAndAtmosphere") or {}).get("base") or ""),
        "audio_effects": audio,
        "shot_language": payload,
        # W123：顶层两列是 normalized 的同内容 JSON 投影（HITL/查询/旧字段兜底）
        "staging": normalized.get("staging") or {},
        "eyeline": normalized.get("eyeline") or {},
        "capability": normalized.get("capability") or {},
    }


def _track_snapshot_extra(result) -> dict:
    """W317：开关打开时返回 `{shot_profile_version, tracks_by_scene}`，否则 `{}`。

    影子档（record_only）只分类 + 只记版本：**不读宽高/时长、不调 LLM、不写 DB**，
    所以对镜数/镜号/时长/提示词零影响。分类/加载异常只记日志并保持占位版本，
    绝不阻断剧本生成（影子档不得成为新故障点）。
    """
    if not bool(getattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", False)):
        return {}
    try:
        from . import track_profiles as track_mod

        profiles = track_mod.load()
        return {
            "shot_profile_version": profiles.version,
            "tracks_by_scene": track_mod.tracks_for_scenes(result.scenes),
        }
    except Exception as e:  # noqa: BLE001 - 分类失败不影响剧本落库
        logger.warning("[drama] 轨道影子档落库失败（保持占位版本）：%s: %s",
                       type(e).__name__, e)
        return {}


def shots_for_persist(result, *, character_ids: set[int] | None = None,
                      capability=None) -> list[MergedShot]:
    """按 DRAMA_SHOT_MODE 产出落库行：scene=合场，shot=原样一对多。"""
    if shot_mode() == "shot":
        rows: list[MergedShot] = []
        profile = capability or cap_mod.resolve_video_profile()
        capability_meta = cap_mod.capability_meta(profile)
        for sp in result.shots:
            chars: list[int] = []
            if character_ids is not None:
                for aid in (sp.asset_ids or []):
                    if int(aid) in character_ids and int(aid) not in chars:
                        chars.append(int(aid))
            normalized = lang_mod.build_legacy_language(
                sp, character_ids=chars, capability=profile,
                capability_meta=capability_meta,
                scene_asset_id=sp.scene_asset_id)
            rows.append(MergedShot(
                scene_no=sp.scene_no,
                scene_desc=sp.scene_desc or "",
                asset_ids=[int(x) for x in (sp.asset_ids or [])],
                scene_asset_id=sp.scene_asset_id,
                emotion=sp.emotion or "calm",
                camera_move=sp.camera_move or "static",
                duration_sec=int(sp.duration_sec or 5),
                lines=list(sp.lines or []),
                shot_size=str(sp.shot_size or ""),
                character_action=str(sp.character_action or ""),
                scene_tags=list(sp.scene_tags or []),
                lighting_and_atmosphere=str(sp.lighting_and_atmosphere or ""),
                audio_effects=str(sp.audio_effects or ""),
                shot_language={
                    "schemaVersion": lang_mod.SCHEMA_VERSION,
                    "source": {"provider": "script", "status": "legacy"},
                    "raw": {"rows": []},
                    "normalized": normalized,
                    "warnings": [],
                },
                staging=normalized.get("staging") or {},
                eyeline=normalized.get("eyeline") or {},
                capability=normalized.get("capability") or {},
            ))
        return rows
    return merge_shots_to_scenes(result, character_ids=character_ids,
                                 capability=capability)


def _outline_block(
    project: DramaProject, outline: dict | None, name_ctx: dict | None = None,
) -> str:
    data = outline if isinstance(outline, dict) else {}
    name_ctx = names_mod.resolve_name_ctx(project, name_ctx)
    fields = names_mod.render_project_fields(project, name_ctx)
    lines = [
        f"标题：{fields.get('title') or ''}",
        f"卖点：{fields.get('logline') or ''}",
        f"受众：{project.audience or ''}",
        f"题材：{project.genre_major or ''} / {project.genre_minor or ''}",
        f"视觉风格：{project.style or '2D国漫厚涂'}",
        f"故事简介：{data.get('synopsis') or fields.get('theme') or ''}",
        f"核心看点：{'；'.join(data.get('selling_points') or []) or '（未提供）'}",
        f"主角：{data.get('protagonist') or '（未提供）'}",
        f"主要阻力：{data.get('antagonist_force') or '（未提供）'}",
        f"题材与口味：{data.get('genre_taste') or ''}",
    ]
    mapping = names_mod.normalize_name_context(name_ctx).get("mapping") or {}
    return names_mod.sanitize_for_prompt(
        "\n".join(x for x in lines if x.strip()), mapping,
    )


def _key_note(asset: DramaAsset, idx: int) -> str:
    eps = jload(asset.key_episodes_json, [])
    if isinstance(eps, list) and idx in [int(x) for x in eps if str(x).isdigit()]:
        return "（本集为关键集，需体现弧光节点）"
    return ""


def _assets_block(
    characters: list[DramaAsset], scenes: list[DramaAsset], props: list[DramaAsset],
    current_idx: int,
) -> str:
    if not (characters or scenes or props):
        return "（项目级设定尚未生成；本次不得引用不存在的 id）"
    lines: list[str] = []
    for a in characters:
        p = jload(a.profile_json, {})
        lines.append(
            f"角色 id={a.id} 名称={a.name} 类型={a.role_type or p.get('role_type') or ''} "
            f"语言风格={p.get('speech_style', '')} 破绽={p.get('speech_flaw', '')} "
            f"被逼急={p.get('under_pressure', '')} 称呼规则={p.get('addressing_rules', '')} "
            f"记忆点={p.get('memory_hook', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])} "
            f"弧光={p.get('arc', '')} 作用={a.drama_function or p.get('drama_function', '')}"
            f"{_key_note(a, current_idx)}"
        )
    for a in scenes:
        p = jload(a.profile_json, {})
        lines.append(
            f"场景 id={a.id} 名称={a.name} 类型={a.role_type or p.get('scene_type') or ''} "
            f"戏剧作用={p.get('drama_function', '')} "
            f"空间限制={p.get('action_constraints', '')} "
            f"可复用位置={p.get('reusable_positions', '')} "
            f"外观锚={jload(a.desc_json, {}).get('locked_prompt', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])}"
            f"{_key_note(a, current_idx)}"
        )
    for a in props:
        p = jload(a.profile_json, {})
        lines.append(
            f"道具 id={a.id} 名称={a.name} 类型={a.role_type or p.get('prop_type') or ''} "
            f"戏剧作用={p.get('drama_function', '')} "
            f"使用边界={p.get('usage_boundary', '')} "
            f"外观锚={jload(a.desc_json, {}).get('locked_prompt', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])}"
            f"{_key_note(a, current_idx)}"
        )
    return "\n".join(lines)


def render_context_pack(context: dict | None) -> str:
    """按用户指定顺序拼接上下文包：卷纲 → 集纲 → 事实库 → 上一集末状态 → 最近 2 集摘要。

    总纲硬约束由 prompt 里的 `outline_block` 先行给出（顺序 1）；本函数负责 2–6。
    """
    if not context:
        return "（无额外上下文：按总纲硬约束与本集要求写作）"
    parts: list[str] = []
    volume_summary = str(context.get("volume_summary") or "").strip()
    if volume_summary:
        parts.append(f"【2 本卷卷纲】\n{volume_summary[:2000]}")
    ep_outline = str(context.get("episode_outline_json") or "").strip()
    if ep_outline:
        parts.append(f"【3 本集集纲】\n{ep_outline[:2000]}")
    facts_block = str(context.get("facts_block") or "").strip()
    if facts_block:
        parts.append(f"【4 关键事实库（当前值，粗粒度）】\n{facts_block[:4000]}")
    prev_state = str(context.get("prev_state_json") or "").strip()
    if prev_state:
        parts.append(f"【5 上一集末状态（必须承接）】\n{prev_state[:2000]}")
    recent = str(context.get("recent_summaries") or "").strip()
    if recent:
        parts.append(f"【6 最近 2 集摘要】\n{recent[:3000]}")
    return "\n\n".join(parts) or "（无额外上下文）"


async def load_episode_context(drama_id: str, episode_id: str) -> dict:
    """读取剧本上下文包所需数据（卷纲/集纲/事实库/上集状态/近两集摘要）。"""
    factory = get_session_factory()
    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is None:
            return {}
        volume = await s.get(DramaVolume, ep.volume_id) if ep.volume_id else None
        prev_ep = None
        if int(ep.idx or 1) > 1:
            prev_ep = (await s.execute(
                select(DramaEpisode).where(
                    DramaEpisode.drama_id == drama_id, DramaEpisode.idx == int(ep.idx) - 1,
                )
            )).scalars().first()
        recent_rows = list((await s.execute(
            select(DramaEpisode).where(
                DramaEpisode.drama_id == drama_id,
                DramaEpisode.idx.in_([int(ep.idx) - 2, int(ep.idx) - 1]),
                DramaEpisode.prev_summary.is_not(None),
            ).order_by(DramaEpisode.idx)
        )).scalars().all())
    dumped = jload(ep.outline_json, {}) if (ep.outline_json or "").strip() else {}
    cp = await _continuity_payload(prev_ep)
    recent = []
    for r in recent_rows:
        if (r.prev_summary or "").strip():
            recent.append(f"第 {r.idx} 集摘要：{(r.prev_summary or '')[:500]}")
    return {
        "volume_summary": (volume.summary or "") if volume is not None else "",
        "episode_outline_json": (
            json.dumps(dumped, ensure_ascii=False) if dumped else ""
        ),
        "facts_block": facts_mod.format_facts_block(await facts_mod.load_facts(drama_id)),
        "prev_state_json": cp,
        "recent_summaries": "\n".join(recent),
    }


async def _continuity_payload(prev_ep) -> str:
    if prev_ep is None:
        return ""
    raw = (getattr(prev_ep, "continuity_state_json", None) or "").strip()
    return raw[:2000]


def _scene_split_text(scenes: int, total_sec: int) -> str:
    """把总时长均分到各场（整数秒，余数从第一场开始补），给提示词举例用。"""
    scenes = max(1, int(scenes or 1))
    total_sec = max(1, int(total_sec or 0))
    base = total_sec // scenes
    remainder = total_sec - base * scenes
    parts = [base + (1 if i < remainder else 0) for i in range(scenes)]
    return " + ".join(str(x) for x in parts)


def build_script_prompt(
    project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
    context: dict | None = None,
    name_ctx: dict | None = None,
) -> str:
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    max_shots = max(6, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))
    duration_sec = int(project.duration_target_sec or 90)
    name_ctx = names_mod.resolve_name_ctx(project, name_ctx)
    fields = names_mod.render_project_fields(project, name_ctx)
    mapping = names_mod.normalize_name_context(name_ctx).get("mapping") or {}
    source_block = ""
    if (fields.get("script_source_text") or "").strip():
        source = (fields.get("script_source_text") or "")[:20000]
        source_block = f"原著文本（节选，供改编参考，不得改写用户原文）：\n{source}\n"

    # 只在「首次出场 ≤ 本集」的资产里选，减少无关干扰；关键集提示在 _assets_block 标注
    def _eligible(items: list[DramaAsset]) -> list[DramaAsset]:
        return [a for a in items if int(a.first_episode or 1) <= idx]

    characters = _eligible(characters or [])
    scenes = _eligible(scenes or [])
    props = _eligible(props or [])

    # W366：台词区间（句数/字数按集时长等比）——只给上限会让模型一路收敛到 4 句/集。
    dialogue = precheck.dialogue_floor_budget(duration_sec)
    return SCRIPT_PROMPT.format(
        idx=idx,
        outline_block=_outline_block(project, outline, name_ctx),
        available_names_block=names_mod.available_names_block(name_ctx),
        context_pack=names_mod.sanitize_for_prompt(render_context_pack(context), mapping),
        assets_block=names_mod.sanitize_for_prompt(
            _assets_block(characters, scenes, props, idx), mapping,
        ),
        duration_sec=duration_sec,
        shot_seconds=shot_seconds,
        shot_count=_shot_count(duration_sec, shot_seconds, max_shots),
        max_shots=max_shots,
        scene_count=dialogue["scenes"],
        scene_seconds=dialogue["scene_seconds"],
        scene_split=_scene_split_text(dialogue["scenes"], duration_sec),
        dialogue_min_lines=dialogue["min_lines"],
        dialogue_max_lines=dialogue["max_lines"],
        dialogue_min_chars=dialogue["min_chars"],
        dialogue_max_chars=dialogue["max_chars"],
        line_chars_floor=dialogue["line_chars_floor"],
        line_chars_ceil=dialogue["line_chars_ceil"],
        prev_summary=prev_summary or "（第 1 集无前情摘要）",
        prev_hook=prev_hook or "（无）",
        source_block=source_block,
        emotions="、".join(EMOTIONS),
        camera_moves="、".join(CAMERA_MOVES),
        shot_sizes="、".join(SHOT_SIZES),
    )


def _id_sets(
    characters: list[DramaAsset], scenes: list[DramaAsset], props: list[DramaAsset],
) -> tuple[set[int], set[int], set[int]]:
    return ({a.id for a in characters}, {a.id for a in scenes}, {a.id for a in props})


async def load_project_context(drama_id: str) -> dict:
    """读取 script 阶段所需的项目级设定（outline + 三类资产）。"""
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
    return {
        "outline": jload(project.outline_json, {}) if project is not None else {},
        "characters": [a for a in rows if a.kind == "character"],
        "scenes": [a for a in rows if a.kind == "scene"],
        "props": [a for a in rows if a.kind == "prop"],
    }


#: 句末标点（同人碎片合并的判据）
_LINE_TERMINAL = ("。", "！", "？", "…", "!", "?", "」", "』", "”", "\"")


def repair_line_attribution(result, characters: list[DramaAsset] | None) -> dict:
    """W195 缺陷2/3 的确定性修复（不花 LLM 钱，能修就修，修不了留给体检纠偏）。

    ① `speaker=0` 且文本以「角色名：」开头的行 → 绑回该角色并去掉名字前缀；
    ② 同一说话人的相邻行：当前行 <4 字，或上一行没有收尾标点 → 合并成一句。
    """
    name_to_id = {
        str(a.name or "").strip(): int(a.id)
        for a in (characters or [])
        if str(a.name or "").strip()
    }
    stats = {"bound": 0, "merged": 0}
    for shot in (getattr(result, "shots", None) or []):
        lines = list(getattr(shot, "lines", None) or [])
        # ① 名字前缀绑定
        for ln in lines:
            text = str(getattr(ln, "text", "") or "").strip()
            if int(getattr(ln, "speaker_asset_id", 0) or 0) != 0 or not text:
                continue
            for name, aid in sorted(name_to_id.items(), key=lambda kv: -len(kv[0])):
                for sep in ("：", ":"):
                    if text.startswith(name + sep):
                        ln.speaker_asset_id = aid
                        ln.text = text[len(name) + 1:].strip()
                        stats["bound"] += 1
                        break
                else:
                    continue
                break
        # ② 同人碎片合并
        merged: list = []
        for ln in lines:
            spk = int(getattr(ln, "speaker_asset_id", 0) or 0)
            text = str(getattr(ln, "text", "") or "").strip()
            if text and spk and merged:
                prev = merged[-1]
                prev_spk = int(getattr(prev, "speaker_asset_id", 0) or 0)
                prev_text = str(getattr(prev, "text", "") or "").strip()
                if spk == prev_spk and (
                    len(text) < 4 or not prev_text.endswith(_LINE_TERMINAL)
                ):
                    prev.text = (prev_text + text)[:120]
                    stats["merged"] += 1
                    continue
            merged.append(ln)
        if merged:
            shot.lines = merged
    if stats["bound"] or stats["merged"]:
        logger.info("[drama] 台词归属确定性修复 bound=%d merged=%d",
                    stats["bound"], stats["merged"])
    return stats


class _SceneDescRewrite(BaseModel):
    """W195：给单个分镜重写场景描述（只要一个字段，省 token）。"""

    scene_desc: str = ""


async def _dedupe_shot_descs(
    llm, result, project, *, idx: int, characters: list[DramaAsset] | None = None,
    episode_id: str | None = None, owner_user_id: int | None = None,
) -> int:
    """同场相邻镜 scene_desc 相似度 >0.9 → 让模型换机位/焦点重写该镜（最多 2 次）。

    命中率低（正常生成本来就该不同），但一旦重复会直接导致两张几乎相同的图，
    所以用纠偏提示单独修，成本只有一次小调用；仍重复只告警不阻断。
    """
    from . import text_lint

    shots = list(getattr(result, "shots", None) or [])
    cast = "、".join(a.name for a in (characters or []) if a.name)[:200]
    rewrites = 0
    for i in range(1, len(shots)):
        prev, cur = shots[i - 1], shots[i]
        if not (getattr(cur, "scene_no", None)
                and getattr(cur, "scene_no", None) == getattr(prev, "scene_no", None)):
            continue
        if text_lint.similarity(getattr(cur, "scene_desc", ""),
                                getattr(prev, "scene_desc", "")) < text_lint.DUP_DESC_RATIO:
            continue
        for attempt in range(2):
            prompt = (
                "你在给一部中文漫剧写分镜场景描述。同一场戏被拆成多个镜头，"
                f"但第{int(cur.idx or i + 1)}镜与第{int(prev.idx or i)}镜的描述几乎一样，"
                "出图会得到两张相同的画面。请**只重写当前这一镜**的场景描述：\n"
                f"- 同场原文：{getattr(cur, 'scene_desc', '')[:600]}\n"
                f"- 上一镜描述（不可重复）：{getattr(prev, 'scene_desc', '')[:400]}\n"
                f"- 当前角色：{cast or '（见分镜）'}\n"
                "要求：换一个机位或景别（近景/特写/过肩/俯拍等），并写明本镜的画面焦点"
                "（谁在做什么、看向哪里）；60–160 字；只输出 JSON "
                '{"scene_desc": "..."}；不要复述上一镜的句子。'
            )
            if attempt:
                prompt += (
                    "\n\n【格式纠正】上一次重写仍然与前镜高度相似，请彻底换机位与焦点，"
                    "不要保留原句。"
                )
            try:
                out = await chat_structured_for_stage(
                    stage="script", llm=llm, prompt=prompt,
                    schema=_SceneDescRewrite,
                    system_prompt="你是分镜师，只输出 JSON。",
                    temperature=0.8, max_retries=1,
                    drama_id=str(getattr(project, "id", "") or ""),
                    episode_id=episode_id, owner_user_id=owner_user_id,
                )
                new_desc = str(getattr(out, "scene_desc", "") or "").strip()
                if (new_desc and text_lint.similarity(
                        new_desc, getattr(prev, "scene_desc", "")) < text_lint.DUP_DESC_RATIO):
                    cur.scene_desc = new_desc[:1024]
                    stats_ok = True
                    rewrites += 1
                    logger.info("[drama] 分镜描述重复已重写 shot=%s（第 %d 次）",
                                cur.idx, attempt + 1)
                    break
            except Exception as e:  # noqa: BLE001  重写失败不阻断剧本
                logger.warning("[drama] 分镜描述重写失败 shot=%s: %s: %s",
                               cur.idx, type(e).__name__, e)
                break
        else:
            logger.warning("[drama] 分镜描述去重 2 次仍重复（放行并留痕）shot=%s",
                           getattr(cur, "idx", "?"))
    return rewrites


#: 文本体检（W195）纠偏重试上限
_TEXT_LINT_RETRY_LIMIT = 2


def shot_language_skip_reason(provider: str, enabled: bool, libtv_ready: bool) -> str:
    """W377：镜头语言未执行时的页面可读原因（区分 llm / libtv 配置与未启用）。"""
    name = "libtv" if str(provider or "").strip().lower() == "libtv" else "llm"
    if not enabled:
        return ("镜头语言未启用（DRAMA_SHOT_LANGUAGE_ENABLED=false），"
                "本集分镜为固定景别兜底")
    if name == "libtv" and not libtv_ready:
        return ("镜头语言配置为 libtv（DRAMA_SHOT_LANGUAGE_PROVIDER=libtv），"
                "但 LibTV 通道未启用（项目未绑定画布且图片/视频通道非 libtv），"
                "本集分镜为固定景别兜底")
    return (f"镜头语言未执行（DRAMA_SHOT_LANGUAGE_PROVIDER={name}），"
            "本集分镜为固定景别兜底")


async def mark_shot_language_degraded(
    drama_id: str, episode_id: str | None, reason: str,
) -> None:
    """W346：镜头语言增强失败/未生效 → 写集风险字段，页面可见（不阻断生成）。"""
    if not episode_id:
        return
    from datetime import UTC, datetime

    try:
        factory = get_session_factory()
        async with factory() as s:
            ep = await s.get(DramaEpisode, str(episode_id))
            if ep is None:
                return
            data = jload(getattr(ep, "risk_warn_json", None), {})
            if not isinstance(data, dict):
                data = {}
            data["degraded"] = {
                "shot_language": {
                    "status": "degraded",
                    "reason": str(reason or "")[:500],
                    "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "message": "本集分镜为固定景别兜底（镜头语言未生效）",
                }
            }
            ep.risk_warn_json = jdump(data)
            await s.commit()
    except Exception as e:  # noqa: BLE001 - 降级标记失败不能影响剧本生成
        logger.warning("[drama] 镜头语言降级标记写入失败 ep=%s: %s: %s",
                       str(episode_id)[:8], type(e).__name__, e)
        return
    logger.warning("[drama] 镜头语言降级 ep=%s：%s", str(episode_id)[:8], reason[:160])


async def clear_shot_language_degraded(drama_id: str, episode_id: str | None) -> None:
    """增强成功时清掉旧的降级标记，避免历史失败长期挂在页面上。"""
    if not episode_id:
        return
    try:
        factory = get_session_factory()
        async with factory() as s:
            ep = await s.get(DramaEpisode, str(episode_id))
            if ep is None:
                return
            data = jload(getattr(ep, "risk_warn_json", None), {})
            if not isinstance(data, dict) or "degraded" not in data:
                return
            data.pop("degraded", None)
            ep.risk_warn_json = jdump(data)
            await s.commit()
    except Exception as e:  # noqa: BLE001 - 清标记失败不阻断生成
        logger.warning("[drama] 镜头语言降级标记清除失败 ep=%s: %s: %s",
                       str(episode_id)[:8], type(e).__name__, e)


async def generate_script(
    llm, project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
    context: dict | None = None,
    episode_id: str | None = None,
    owner_user_id: int | None = None,
    allow_director: bool = True,
    name_ctx: dict | None = None,
) -> ScriptResult:
    """LLM 生成 ⑤（外层）：单轮生成 + **文本体检纠偏**（W195）。

    `allow_director=False` 供 season_text 使用：显式跳过 GVLM 导演增强，
    保证全季纯文本编排不产生任何积分消耗（contracts.md §1）。
    """
    characters = characters or []
    if name_ctx is None:
        name_ctx = await names_mod.load_name_context_for_project(
            str(getattr(project, "id", "") or "")
        )
    quality = ""
    result: ScriptResult | None = None
    for round_no in range(_TEXT_LINT_RETRY_LIMIT + 1):
        result = await _generate_script_once(
            llm, project, idx, prev_summary,
            outline=outline, characters=characters, scenes=scenes, props=props,
            prev_hook=prev_hook, context=context, episode_id=episode_id,
            owner_user_id=owner_user_id, allow_director=allow_director,
            quality_correction=quality, name_ctx=name_ctx,
        )
        issues = text_lint.lint_result(
            result, list(characters or []) + list(scenes or []) + list(props or []),
            episode_idx=int(result.idx or idx),
            target_duration_sec=int(getattr(project, "duration_target_sec", 0) or 0) or None,
        )
        blocking = [i for i in issues if i.get("level") == "block"]
        # W201 P1：台词密度靠 prompt 预算 + lint 观测（不额外重跑整集，
        # 否则每集多花一次剧本调用；实测 prompt 规则已能把 90s 集拉到 219–364 字）
        sparse_ep = [
            i for i in issues
            if i.get("code") == "dialogue_sparse"
            and (i.get("detail") or {}).get("scope") == "episode"
        ]
        if sparse_ep:
            logger.warning(
                "[drama] 台词密度不足（留痕，不重跑）第%d集：%s",
                int(result.idx or idx), sparse_ep[0]["message"][:180],
            )
        if not blocking:
            break
        codes = sorted({i["code"] for i in blocking})
        if round_no >= _TEXT_LINT_RETRY_LIMIT:
            logger.warning(
                "[drama] 台词归属体检仍剩 %d 条 block（已重试 %d 次，放行并留痕）"
                "第%d集 codes=%s",
                len(blocking), round_no, int(result.idx or idx), codes,
            )
            break
        quality = text_lint.correction_hint(issues, hard=round_no >= 1)
        if episode_id:
            await _record_script_retry_usage(
                project.id, episode_id, owner_user_id,
                chars=len(quality) + 2000, reason="text_lint",
            )
        logger.warning(
            "[drama] 文本体检 block=%d（第 %d 次纠偏重试，第%d集）codes=%s",
            len(blocking), round_no + 1, int(result.idx or idx), codes,
        )
    return result


class _CarryOverRewrite(BaseModel):
    """W201 P2：只重写 carry_over 一个字段，便宜且不动其它文本。"""

    carry_over: str = ""


async def _rewrite_carry_over(
    llm, result, prev_hook: str, *, project, idx: int,
    episode_id: str | None = None, owner_user_id: int | None = None,
) -> int:
    """跨集承接断裂/复读时，单独重写 carry_over（最多 2 次）。"""
    from . import text_lint

    if not (prev_hook or "").strip():
        return 0
    carry = str(getattr(result, "carry_over", "") or "").strip()
    hint = text_lint.beat_correction(prev_hook, carry)
    if not hint:
        return 0
    base = (
        "你在写中文漫剧的分集承接。请只重写本集的开场承接 carry_over。\n"
        f"- 上一集结尾钩子：{prev_hook[:400]}\n"
        f"- 本集现有 carry_over（不合格）：{carry[:400]}\n"
        f"- 本集梗概：{str(getattr(result, 'synopsis', '') or '')[:300]}\n"
        "要求：承接上一集钩子的同一事件、同一时间、同一地点并推进一小步；"
        "不要逐字复述；80–200 字；只输出 JSON {\"carry_over\": \"...\"}。"
    )
    for attempt in range(2):
        prompt = base + (hint if attempt == 0 else hint + "\n\n【第 2 次纠正】仍不合格，请彻底换表达。")
        try:
            out = await chat_structured_for_stage(
                stage="script", llm=llm, prompt=prompt, schema=_CarryOverRewrite,
                system_prompt="你是分集编剧，只输出 JSON。",
                temperature=0.8, max_retries=1,
                drama_id=str(getattr(project, "id", "") or ""),
                episode_id=episode_id, owner_user_id=owner_user_id,
            )
        except Exception as e:  # noqa: BLE001  重写失败不阻断
            logger.warning("[drama] carry_over 重写失败 ep=%s: %s: %s",
                           (episode_id or "")[:8], type(e).__name__, e)
            return 0
        new = str(getattr(out, "carry_over", "") or "").strip()
        if new and not text_lint.beat_correction(prev_hook, new):
            result.carry_over = new[:500]
            logger.info("[drama] carry_over 已重写（第 %d 次）ep=%s", attempt + 1,
                        (episode_id or "")[:8])
            return 1
    logger.warning("[drama] carry_over 两次重写仍不合格（放行并留痕）ep=%s",
                   (episode_id or "")[:8])
    return 0


async def _generate_script_once(
    llm, project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
    context: dict | None = None,
    episode_id: str | None = None,
    owner_user_id: int | None = None,
    allow_director: bool = True,
    quality_correction: str = "",
    name_ctx: dict | None = None,
) -> ScriptResult:
    """单轮生成（结构/引用校验失败自动重试 2 次）。外层 `generate_script` 再按
    文本体检（W195）补纠偏重试。"""

    characters = characters or []
    scenes = scenes or []
    props = props or []
    prompt = build_script_prompt(
        project, idx, prev_summary, outline=outline,
        characters=characters, scenes=scenes, props=props, prev_hook=prev_hook,
        context=context, name_ctx=name_ctx,
    )
    max_shots = script_max_shots()
    char_ids, scene_ids, prop_ids = _id_sets(characters, scenes, props)
    target_sec = int(project.duration_target_sec or 90)
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    last: Exception | None = None
    correction = ""
    precheck_retries = 0
    for attempt in range(len(_RETRY_DELAYS) + 1):
        prompt_now = prompt + quality_correction + correction
        try:
            # W188：预算 32768 + 截断升档 65536；剧本 JSON 比大纲更大，
            # 8000 必然被"先长思考再输出"的网关截断。
            result = await chat_structured_for_stage(
                stage="script",
                llm=llm,
                prompt=prompt_now,
                schema=ScriptResult,
                system_prompt=SCRIPT_SYSTEM,
                temperature=0.7,
                # W347：provider 内重试 1 → 2；schema 失败另由外层纠偏提示兜底
                max_retries=2,
                drama_id=str(getattr(project, "id", "") or ""),
                episode_id=episode_id,
                owner_user_id=owner_user_id,
            )
            result.idx = int(result.idx or idx)
            # W195：先做**确定性**修复（廉价、不额外花钱），再交给校验/体检
            repair_line_attribution(result, characters)
            # W195 缺陷1：同场相邻镜描述重复 → 带纠偏提示重写（最多 2 次）
            await _dedupe_shot_descs(
                llm, result, project, idx=idx, characters=characters,
                episode_id=episode_id, owner_user_id=owner_user_id,
            )
            # W201 P2：跨集承接断裂/复读 → 单独重写 carry_over
            await _rewrite_carry_over(
                llm, result, prev_hook, project=project, idx=idx,
                episode_id=episode_id, owner_user_id=owner_user_id,
            )
            # 老项目没有项目级资产清单时无法做引用校验（API 层已拦截 script 提交）
            if char_ids or scene_ids or prop_ids:
                validate_script_result(
                    result,
                    idx=idx,
                    duration_target_sec=target_sec,
                    max_shots=max_shots,
                    character_ids=char_ids,
                    scene_ids=scene_ids,
                    prop_ids=prop_ids,
                )
            # G0 生成前自检：L0 抛 PrecheckBlocked（可由本函数带纠正提示重试），
            # L1 留到 persist_script 落库
            actual_total = sum(int(s.duration_sec or 0) for s in result.shots)
            try:
                # W361：时长/轮次/每镜字数由「落库行后处理 + 落库闸门」负责，
                # 早闸只留结构类问题（枚举、漏台词告警），避免模型 122 秒/4 轮
                # 在可被确定性修好前就被判死。
                early_issues = []
                for i in precheck.check_after_llm(
                    result, idx=idx, target_duration_sec=target_sec,
                ):
                    if i.get("rule") in (
                        "g0_duration_sum", "g0_dialogue_rounds", "g0_line_chars",
                    ):
                        continue
                    # W371：句数不足但「长句可拆」时不早拦——留给落库前的确定性拆句，
                    # 免得模型为了凑句数再加一句把轮次挤爆（W370 ep8）。
                    if (i.get("rule") == "g0_dialogue_floor"
                            and postprocess.can_reach_floor_by_split(
                                result.shots, target_sec)):
                        continue
                    early_issues.append(i)
                precheck.raise_for_l0(
                    early_issues,
                    header=f"第{idx}集剧本自检未通过",
                    where_idx=idx, actual_seconds=actual_total,
                    target_seconds=target_sec,
                )
            except precheck.PrecheckBlocked as blocked:
                blocked.result = result
                raise
            # 整集一次导演增强（W377 默认走项目 LLM；显式 libtv 才走 GVLM/CVLM）；
            # 失败自动降级，绝不阻断剧本。llm 通道不需要 LibTV 画布/媒体通道。
            shot_lang_provider = lang_mod.shot_language_provider()
            shot_lang_enabled = bool(
                getattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True))
            libtv_ready = bool(getattr(project, "libtv_project_uuid", None)) or (
                str(getattr(settings, "DRAMA_IMAGE_PROVIDER", "magpie")).lower() == "libtv"
                or str(getattr(settings, "DRAMA_VIDEO_PROVIDER", "magpie")).lower() == "libtv"
            )
            # 仅 libtv 通道要求 LibTV 就绪；llm 通道有 episode_id 即可（单测环境仅在
            # 显式配 libtv 且无画布时不触发，避免误调 CLI）。
            shot_lang_ready = (
                shot_lang_provider == "libtv" and libtv_ready
            ) or shot_lang_provider != "libtv"
            if (allow_director and episode_id and shot_lang_ready
                    and shot_lang_enabled):
                lang_fallback: dict = {}
                try:
                    from ...ai.image_context import media_gen_context

                    with media_gen_context(
                        drama_id=project.id,
                        request_key=f"shotlang_{int(result.idx or idx)}",
                        kind="shot_language",
                    ):
                        result._director = await lang_mod.enhance_episode(
                            project, episode_id, int(result.idx or idx),
                            result.title or "", result.scenes, result.shots,
                            character_ids=char_ids,
                            character_names={int(a.id): a.name for a in characters},
                            llm=llm, fallback=lang_fallback,
                        )
                    if result._director:
                        await clear_shot_language_degraded(project.id, episode_id)
                    else:
                        # enhance_episode 内部失败返回 {}（不抛）——可读原因必须可见（W377）
                        reason = str(lang_fallback.get("reason") or "").strip() or (
                            f"镜头语言（{shot_lang_provider}）增强返回空"
                            "（抓正文/解析失败，回退固定景别）"
                        )
                        await mark_shot_language_degraded(
                            project.id, episode_id, reason,
                        )
                except Exception as e:  # noqa: BLE001
                    logger.warning("[drama] 导演增强异常，降级: %s: %s",
                                   type(e).__name__, e)
                    await mark_shot_language_degraded(
                        project.id, episode_id,
                        f"镜头语言（{shot_lang_provider}）异常"
                        f"（{type(e).__name__}: {e}），本集分镜为固定景别兜底",
                    )
            elif allow_director and episode_id is not None:
                # 未执行也要可见（W346/W377）：原因区分「未启用」与通道配置
                reason = shot_language_skip_reason(
                    shot_lang_provider, shot_lang_enabled, libtv_ready)
                await mark_shot_language_degraded(project.id, episode_id, reason)
            # W348：对**真正会落库的镜**（合并场镜 + 导演增强后的景别/机位）再判一次
            # 风格三项。只看 LLM 原始字段会与 drama_shots 实际值不一致（scene 模式
            # 合场、导演 route 改写景别），而用户核对的是落库结果。
            # W350：台词确定性修复（动作过滤 + 叙事包装句拆分）也必须在闸门**之前**
            # 完成——拆分会让一个 30 秒窗口多一轮（ep29 实证），否则「存下来就超标」。
            persisted_rows, _ = rows_for_persist(
                result, character_ids=char_ids,
                character_names=[a.name for a in characters],
            )
            # W361：先做确定性修补（时长归一 / 轮次重排 / 机位兜底），再跑闸门；
            # 修好就不问模型，修不动才把问题交回纠偏。
            scene_chars_gen, scene_chars_by_asset_gen = postprocess.scene_character_maps(
                result.scenes)
            fix = postprocess.apply(
                persisted_rows, target_sec=target_sec,
                scene_chars=scene_chars_gen,
                scene_char_by_asset=scene_chars_by_asset_gen,
            )
            issues = precheck.check_after_llm(
                SimpleNamespace(shots=fix.rows), idx=idx,
                target_duration_sec=target_sec, view="persisted",
            )
            if fix.unfixable:
                issues.append(precheck.dialogue_budget_issue(
                    idx=idx,
                    line_count=int(fix.unfixable["line_count"]),
                    target_sec=target_sec,
                    max_lines=int(fix.unfixable["max_lines"]),
                    max_rounds=int(fix.unfixable["max_rounds"]),
                    reason=str(fix.unfixable.get("reason") or ""),
                ))
            # W373：把「生成端对**落库视图**的判定」记在结果上——`persist_script`
            # 落库前会用同一份最终行复判，两边不一致就失败重跑（判过的 = 写进去的）。
            result._persisted_l0_rules = [
                str(i.get("rule") or "") for i in issues if i.get("kind") == "L0"
            ]
            precheck.raise_for_l0(
                issues,
                header=f"第{idx}集分镜落库前自检未通过",
                where_idx=idx, actual_seconds=actual_total,
                target_seconds=target_sec,
            )
            return result
        except precheck.PrecheckBlocked as e:
            last = e
            if precheck_retries >= _PRECHECK_RETRY_LIMIT:
                # W350：取消 10%–15% 的“按实际落库”兜底——±5% 以外一律失败，
                # 由单集隔离 + resume-failed 重跑（不再把超标内容存进库）。
                await _record_script_retry_usage(
                    project.id, episode_id, owner_user_id,
                    chars=len(prompt_now) + 2000, reason="precheck_l0_final",
                )
                break
            precheck_retries += 1
            await _record_script_retry_usage(
                project.id, episode_id, owner_user_id,
                chars=len(prompt_now) + 2000, reason="precheck_l0",
            )
            correction = _precheck_correction(
                e, shot_seconds=shot_seconds, target_sec=target_sec,
                max_shots=max_shots, idx=idx,
            )
            logger.warning(
                "[drama] 剧本自检未通过（第 %d/%d 次纠正重试）: %s",
                precheck_retries, _PRECHECK_RETRY_LIMIT, e,
            )
            await asyncio.sleep(_RETRY_DELAYS[precheck_retries - 1])
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= len(_RETRY_DELAYS):
                await _record_script_retry_usage(
                    project.id, episode_id, owner_user_id,
                    chars=len(prompt_now) + 2000, reason=type(e).__name__ + "_final",
                )
                break
            await _record_script_retry_usage(
                project.id, episode_id, owner_user_id,
                chars=len(prompt_now) + 2000, reason=type(e).__name__,
            )
            logger.warning("[drama] 剧本校验失败（第 %d 次重试）: %s", attempt + 1,
                           type(e).__name__)
            # W347：把具体违规塞回下一次 prompt，避免原样重发白花钱
            correction = (correction + _schema_correction(e))[-6000:]
            logger.warning("[drama] 校验失败纠偏提示已附下一次 prompt ep=%s: %s",
                           (episode_id or "")[:8], str(e)[:200].replace("\n", " "))
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"剧本生成失败：{type(last).__name__}: {last}") from last


def _schema_correction(err: Exception) -> str:
    """W347：把 schema/语义校验的**具体违规**塞回下一轮 prompt。

    原样重发同一 prompt 几乎不可能改对（例：`beats 单项 78 字 > 60`、
    `carry_over 不能为空`），既浪费钱又把整集判死。这里把 pydantic 的逐条
    错误（字段路径 + 原因）与语义错误文本拼成纠偏段，附在下一次生成前。
    """
    lines: list[str] = []
    errors = getattr(err, "errors", None)
    if callable(errors):
        try:
            for item in list(errors())[:6]:
                loc = ".".join(str(x) for x in (item.get("loc") or ()))
                msg = str(item.get("msg") or "").strip()
                if msg:
                    lines.append(f"- {loc or '整体'}：{msg}")
        except Exception:  # noqa: BLE001 - 纠偏段拼装失败不能影响重试
            lines = []
    if not lines:
        lines.append(f"- {type(err).__name__}: {str(err).strip()[:400]}")
    text = (
        "\n\n【上一版未通过输出校验，必须修正后重发】\n"
        "上次返回的 JSON 未通过结构/语义校验，逐条原因：\n"
        + "\n".join(lines)
        + "\n只修正上述字段，其它字段保持原样；重发前逐条自查："
          "beats 每条不超过 120 字（超了要**拆成两条拍**，保留「谁/因为什么/做了什么/结果」，"
          "不得删掉动机）；"
          "carry_over 必须承接上集钩子、不得为空。\n"
    )
    return text[:1800]


def _precheck_issue_lines(blocked: precheck.PrecheckBlocked) -> str:
    """把每条 L0 的量化原因逐条写回 prompt（W346/W348：纠偏要带数字与镜号）。

    W348 新增景别/机位/描述重复三条，统一逐条透传——白名单容易再漏，
    文案本身就是 `where + msg`，超长时整体截断。
    """
    rows = []
    for item in (getattr(blocked, "issues", None) or [])[:8]:
        rows.append(f"- {item.get('where')}：{item.get('msg')}")
    return ("\n逐条原因：\n" + "\n".join(rows)) if rows else ""


def _precheck_correction(
    blocked: precheck.PrecheckBlocked, *, shot_seconds: int, target_sec: int,
    max_shots: int, idx: int,
) -> str:
    """把上次失败的具体数量塞回 prompt，避免原样重发。

    W346：按 `actual > target` 分叉——超长必须**减少**镜数/时长；不足才补满。
    之前只写「不足」分支，第 27 集 100 秒三次重试都被要求「补满到 18 镜」→ 原地踏步。
    """
    needed = min(max_shots, max(6, int(math.ceil(target_sec / max(1, shot_seconds)))))
    actual = int(blocked.actual_seconds or 0)
    units = max(1, int(round(actual / max(1, shot_seconds)))) if actual else 0
    # W350：口径统一到 ±5%（90 秒 → 85.5–94.5）；不再有 10%–15% 灰色兜底。
    low = target_sec * 0.95
    high = target_sec * 1.05
    shot_seconds = max(1, int(shot_seconds))
    rules = {str(i.get("rule") or "") for i in (getattr(blocked, "issues", None) or [])}
    detail = _precheck_issue_lines(blocked)

    # W361：台词总量超出可修范围 —— 必须让模型删句（写死数字与删句优先级）。
    if "g0_dialogue_budget_unfixable" in rules:
        budget = next(
            (i for i in (getattr(blocked, "issues", None) or [])
             if i.get("rule") == "g0_dialogue_budget_unfixable"),
            None,
        )
        others = _precheck_issue_lines(blocked) if budget else ""
        return (
            "\n\n【上次输出未通过校验，必须修正后重发】\n"
            f"{budget.get('msg') if budget else blocked}\n"
            "做法：**删句**，不是挪场、不是拆镜、不是加镜。优先顺序："
            "① 删重复信息与语气填充（「哎哟」「行行行」这类碎句）；"
            "② 删与钩子无关的旁枝；③ 保留推进主线的关键句。\n"
            f"具体原因：{blocked}"
            f"{others}\n"
        )

    # 只有「明确带规则清单、且不含时长项」才走风格分支；规则缺失（调用方自行构造的
    # PrecheckBlocked）时退回按时长分叉，避免把「超长」误说成「已达标」。
    # W366：整集台词太稀 —— 补台词；W368：**句数/字数是两条轴**，只补一轴不算过。
    if "g0_dialogue_floor" in rules:
        floor_issue = next(
            (i for i in (getattr(blocked, "issues", None) or [])
             if i.get("rule") == "g0_dialogue_floor"),
            None,
        )
        budget = precheck.dialogue_floor_budget(target_sec)
        detail = (floor_issue or {}).get("detail") or {}
        line_count = int(detail.get("line_count") or 0)
        char_count = int(detail.get("char_count") or 0)
        min_lines = int(detail.get("min_lines") or budget["min_lines"])
        max_lines = int(detail.get("max_lines") or budget["max_lines"])
        min_chars = int(detail.get("min_chars") or budget["min_chars"])
        max_chars = int(detail.get("max_chars") or budget["max_chars"])
        line_floor = int(detail.get("line_chars_floor") or budget["line_chars_floor"])
        line_ceil = int(detail.get("line_chars_ceil") or budget["line_chars_ceil"])
        missing_lines = max(0, min_lines - line_count)
        missing_chars = max(0, min_chars - char_count)
        if missing_lines and not missing_chars:
            axis = (f"本集 {line_count} 句 / 缺 {missing_lines} 句；总字数 {char_count} 已达标，"
                    "**优先把已有的长句按标点拆成两句**（同一个人连续说，仍算 1 轮，"
                    "不增加轮次占位）——不要新增句、也不要把已有句子加长；"
                    f"没有可拆的长句时，才新增 {missing_lines} 句 {line_floor}–{line_ceil} 字的台词")
        elif missing_chars and not missing_lines:
            axis = (f"本集句数 {line_count} 已达标；总字数 {char_count} / 缺 {missing_chars} 字，"
                    f"把现有短句补到 {line_floor}–{line_ceil} 字（或新增一句），"
                    "不要靠新增空镜凑字数")
        else:
            axis = (f"本集 {line_count} 句 / {char_count} 字：缺 {missing_lines} 句、"
                    f"{missing_chars} 字——既要**新增句**（每句 {line_floor}–{line_ceil} 字），"
                    "也要把现有短句补到区间内")
        others = _precheck_issue_lines(blocked) if floor_issue else ""
        return (
            "\n\n【上次输出未通过校验，必须修正后重发】\n"
            f"{axis}\n"
            "**句数 × 字数 是两条轴，只补其中一条不算过**：\n"
            f"| 句数 | 字数 | 要做什么 |\n"
            f"|---|---|---|\n"
            f"| 不足 | 达标 | **优先拆长句**（同人连续说仍 1 轮）；无可拆长句再新增 |\n"
            f"| 达标 | 不足 | 把现有短句补到 {line_floor}–{line_ceil} 字（不必加句） |\n"
            f"| 不足 | 不足 | 新增句 + 补足字数 |\n"
            f"目标：{min_lines}–{max_lines} 句、每句 {line_floor}–{line_ceil} 字，"
            f"合计 {min_chars}–{max_chars} 字。\n"
            f"**场次配额**：本集 **{budget['scenes']} 场**（每场约 {budget['scene_seconds']} 秒），"
            "最多 **2 个无声场（0 句）**、其余场每场 1–3 句、**相邻两场不得各 ≥3 句**"
            "（例：2,1,0,3,1）。\n"
            "**优先「拆句」而不是「新增句」**：把已有的长句（≥18 字、含标点）按标点拆成"
            "两句（同一个人连续说，仍算 1 轮，不增加轮次占位）；"
            "**新增一句只有在确认本窗口还有轮次空间时才允许**（任意连续 30 秒 ≤"
            f"{budget['rounds_per_30s']} 轮）。补的内容是**停顿之后**的关键句"
            "（说完一句、画面交代一个信息，再接下一句）；**不许靠堆轮次补**"
            "（同一处连续问答/抢话会直接判不合格）。\n"
            "优先把观众**必须听见**的信息写成台词（条件、威胁、心事、反转），"
            "动作与反应留给画面；无声镜可以保留，但整集台词总量必须达标。\n"
            f"具体原因：{blocked}"
            f"{others}\n"
        )

    # W373：台词**超上限** / **场次配额**（两者都已升 L0）——必须给可执行的
    # 「并句/删句」与「把哪一场的一句挪到哪个无声场」方案，否则模型只会在原地重排。
    # 时长不符与配额同时出现时，让时长分支先说「增/减镜」——它的文案里也会带出配额原因。
    if (("g0_dialogue_ceiling" in rules or "g0_scene_quota" in rules)
            and "g0_duration_sum" not in rules):
        issues = list(getattr(blocked, "issues", None) or [])
        ceiling = next((i for i in issues if i.get("rule") == "g0_dialogue_ceiling"), None)
        quota = next((i for i in issues if i.get("rule") == "g0_scene_quota"), None)
        parts: list[str] = []
        if ceiling:
            b = precheck.dialogue_floor_budget(target_sec)
            parts.append(
                f"**台词超上限**：{ceiling.get('msg')}\n"
                "做法：优先**并句**——把同一角色相邻的两句碎句并成一句"
                "（句数 −1、字数基本不变，不丢信息）；再删重复信息与语气填充"
                "（「哎哟」「行行行」这类）；保留推进主线的关键句。"
                f"改完必须落在 {b['min_lines']}–{b['max_lines']} 句 / "
                f"{b['min_chars']}–{b['max_chars']} 字，且任意连续 30 秒 ≤"
                f"{b['rounds_per_30s']} 轮。")
        if quota:
            parts.append(
                f"**场次配额**：{quota.get('msg')}\n"
                "做法：按上面「建议各场句数」重排——**把挤在相邻两场的一句挪到无声场"
                "（0 句场）**，不要新增台词、不要新增场次；"
                "每场 1–3 句、相邻两场不得各 ≥3 句。")
        others = _precheck_issue_lines(blocked) if issues else ""
        return (
            "\n\n【上次输出未通过校验，必须修正后重发】\n"
            + "\n".join(parts) + "\n"
            f"具体原因：{blocked}"
            f"{others}\n"
        )

    if rules and "g0_duration_sum" not in rules:
        # W348：时长已达标、只有风格/台词项不合格（景别/机位/重复/轮次/字数）。
        # 这种情形**不能**要求「补满镜数」——那会推着模型加镜、破坏已合格的时长。
        style_rules = {"g0_shot_size_variety", "g0_camera_variety", "g0_desc_duplicate"}
        merged_note = ""
        if rules & style_rules:
            merged_note = (
                "（下列镜号是**合并/导演增强后的落库分镜号**：scene 模式每一场合并为一个镜，"
                "请按场次改写取景与机位，不要新增镜数）\n"
            )
        return (
            "\n\n【上次输出未通过校验，必须修正后重发】\n"
            f"总时长约 {actual or target_sec} 秒已达标——**不要改镜数与总时长**，"
            "只按下列问题逐条修正；景别、机位、台词轮次都是**场次编排**问题，"
            "改的是每场拍什么，不是删掉内容。\n"
            f"{merged_note}"
            f"具体原因：{blocked}"
            f"{detail}\n"
        )

    if actual > target_sec:
        # 超长分支：明确要求删减，给出可执行的镜数区间
        keep_min = max(6, int(math.ceil(low / float(shot_seconds))))
        keep_max = max(keep_min, int(math.floor(high / float(shot_seconds))))
        advice_low = max(6, keep_min - 2)
        keep_text = (f"{keep_min} 个" if keep_min == keep_max
                     else f"{keep_min}–{keep_max} 个")
        return (
            "\n\n【上次输出未通过校验，必须修正后重发】\n"
            f"上一版 {actual} 秒（约 {units} 镜），**超出**本集目标 {target_sec} 秒；"
            f"必须**减少**到 {low:g}–{high:g} 秒（目标 {target_sec} 秒 ±5%）。\n"
            f"做法：把镜数**降到** {keep_text}（建议先删到 {advice_low}–{keep_min} 个），"
            f"并保证单镜不超过 30 秒；**不得再增加镜数**，也不得把删掉的台词塞回其它镜。\n"
            f"具体原因：{blocked}"
            f"{detail}\n"
        )

    return (
        "\n\n【上次输出未通过校验，必须修正后重发】\n"
        f"上次仅生成约 {units} 场/镜，合计 {actual} 秒；本集目标 {target_sec} 秒，"
        f"至少需要 {needed} 场/镜（按每 {shot_seconds} 秒一个计），"
        f"总时长要落在 {low:g}–{high:g} 秒之间（目标 {target_sec} 秒 ±5%）。\n"
        f"请务必补满到 {needed} 场/镜，不得少于 {needed} 个；不足时长会再次被拒绝。\n"
        f"具体原因：{blocked}"
        f"{detail}\n"
    )


async def _record_script_retry_usage(
    drama_id: str, episode_id: str | None, owner_user_id: int | None,
    *, chars: int, reason: str,
) -> None:
    """把失败/重试的 LLM 调用计入用量（最终成功那次仍由 persist_script 记）。"""
    if not episode_id:
        return
    try:
        async with get_session_factory()() as s:
            project = await s.get(DramaProject, drama_id)
            if project is None:
                return
            cost = estimate_cost("llm", chars=max(1, int(chars)))
            await record_usage(
                s, drama_id=drama_id, episode_id=episode_id, stage="script",
                model="llm", kind="llm", calls=1, chars=max(1, int(chars)),
                cost_cny=cost, owner_user_id=owner_user_id,
            )
            await s.commit()
        logger.info("[drama] 重试用量已记账 reason=%s chars=%d", reason, chars)
    except Exception as e:  # noqa: BLE001  记账失败不影响剧本
        logger.warning("[drama] 重试用量记账失败: %s: %s", type(e).__name__, e)


def speaker_binding_warnings(
    spec, scene_chars: dict[str, set[int]], scene_chars_by_asset: dict[int, set[int]],
) -> list[dict]:
    """说话人绑定校验：台词 speaker 必须在本镜 asset_ids 或所属场景 characters 中。

    旁白（speaker_asset_id=0）跳过。只标注、不阻断生成。
    """
    allowed: set[int] = set()
    for aid in (spec.asset_ids or []):
        try:
            allowed.add(int(aid))
        except (TypeError, ValueError):
            continue
    if spec.scene_no:
        allowed |= scene_chars.get(spec.scene_no, set())
    if spec.scene_asset_id is not None:
        allowed |= scene_chars_by_asset.get(int(spec.scene_asset_id), set())

    out: list[dict] = []
    for j, line in enumerate(spec.lines or []):
        try:
            spk = int(line.speaker_asset_id or 0)
        except (TypeError, ValueError):
            spk = 0
        if not spk or spk in allowed:
            continue
        out.append({
            "line_index": j,
            "speaker_asset_id": spk,
            "text": (line.text or "").strip()[:60],
            "note": "说话人不在本镜出场角色/所属场景角色中",
        })
    return out


#: 明显动作/舞台提示的引导词（中文剧本里角色名后常直接跟这些）
_ACTION_LEADS = (
    "把", "将", "被", "从", "向", "朝", "往", "在", "用", "伸手", "抬起", "低头",
    "转身", "回头", "站", "坐", "跪", "起", "收", "皱", "笑", "叹", "望", "迈",
    "拿", "放", "按", "写", "画", "盯", "扫", "俯", "侧", "冲", "扑", "抓", "甩",
    "摇", "踏", "退", "进", "扶", "推", "拉", "踢", "挡", "劈", "斩", "挥",
    "递", "接", "落", "沉", "凝", "顿", "停", "猛", "缓", "轻", "默", "冷",
    "翻", "合", "睁", "闭", "咬", "抿", "握", "松", "拍", "敲", "指", "点",
    "开", "关", "掏", "取", "挂", "摘", "揣", "端", "倒", "喝", "吃", "擦",
    "拂", "拱", "拜", "上前", "退下", "摇头", "点头", "皱眉", "冷笑", "沉默",
    "继续", "随即", "忽然", "立刻", "压低", "沉声", "厉声", "缓步", "快步",
)
_QUOTE_MARKS = ("「", "」", "“", "”", "『", "』", "\"")
#: 无角色名开头的场景/时间交代，保留为旁白（不能一刀切删）
_EXPOSITION_PREFIXES = (
    "万年", "千年", "百年", "多年前", "三日后", "次日", "翌日", "与此同时",
    "此刻", "此时", "夜深", "深夜", "清晨", "黎明", "黄昏", "夜色", "殿外",
    "殿内", "山巅", "远处", "云海", "镜头", "画面", "天空", "山门", "广场",
)


def _is_dialogue_shape(text: str) -> bool:
    if any(q in text for q in _QUOTE_MARKS):
        return True
    # 「角色：台词」形式；动作描述一般没有冒号
    head = text[:20]
    return "：" in head or ":" in head


def _looks_like_action(suffix: str) -> bool:
    body = suffix.lstrip(" ，,、；;")
    return any(body.startswith(lead) for lead in _ACTION_LEADS)


#: 中文/半角引号：叙事包装句里引号内才是真正说出来的台词
_WRAP_QUOTE_RE = re.compile(r"[「『“\"‘]([^」』”\"’]+)[」』”\"’]")


def _line_payload(line) -> dict:
    if isinstance(line, dict):
        return dict(line)
    if hasattr(line, "model_dump"):
        return dict(line.model_dump())
    return {"text": getattr(line, "text", ""),
            "speaker_asset_id": getattr(line, "speaker_asset_id", 0)}


def _line_with(line, payload: dict):
    """保持原对象类型（落库要 `.model_dump()`），只覆盖文本与说话人。"""
    if isinstance(line, dict):
        return {**line, "text": payload["text"],
                "speaker_asset_id": payload["speaker_asset_id"]}
    if hasattr(line, "model_copy"):
        return line.model_copy(update={"text": payload["text"],
                                       "speaker_asset_id": payload["speaker_asset_id"]})
    return payload


def split_wrapped_lines(lines: list) -> tuple[list, list[dict]]:
    """把「叙事包装 + 引号台词」拆成旁白 + 台词两行（W110）。

    实测：「冷柜里传来一句含糊的：‘有没有人……帮帮忙……’」被当成一整句台词时，
    引号外的包装词视频模型不会念，台词覆盖闸门会误判成漏台词。落库阶段拆开更稳：
    包装句 → `speaker_asset_id=0` 的旁白；引号内 → 原说话人的台词。
    没有引号、或引号外为空（整句就是一句台词）时原样保留。
    """
    out: list = []
    notes: list[dict] = []
    for line in lines or []:
        payload = _line_payload(line)
        text = str(payload.get("text") or "").strip()
        matches = list(_WRAP_QUOTE_RE.finditer(text))
        if not matches:
            out.append(line)
            continue
        # 包装句取「第一个引号之前」的部分（引号之间/之后的连接词不进旁白）
        wrapper = text[:matches[0].start()].strip(" 　：:，,。.；;")
        if not wrapper:
            out.append(line)  # 整句只有引号内容，不动
            continue
        speaker = int(payload.get("speaker_asset_id") or 0)
        out.append(_line_with(line, {"text": wrapper, "speaker_asset_id": 0}))
        quotes = [m.group(1).strip() for m in matches if m.group(1).strip()]
        for quote in quotes:
            out.append(_line_with(line, {"text": quote, "speaker_asset_id": speaker}))
        notes.append({"text": text[:120], "wrapper": wrapper[:60],
                      "quotes": len(quotes)})
    return out, notes


def filter_action_lines(
    lines: list, character_names: list[str],
) -> tuple[list, list[dict]]:
    """保守过滤混进 lines 的动作描述，返回 (保留行, 被删行说明)。

    - 有引号/冒号 → 一律当台词保留；
    - 场景/时间交代（无角色名开头）→ 保留为旁白；
    - 角色名（允许前面带身份修饰，如「守门弟子沈砺」）+ 动作引导词 → 判为动作删除；
    - 其余拿不准的一律保留并留给调用方记 warning。
    """
    kept: list = []
    dropped: list[dict] = []
    names = sorted({str(n).strip() for n in character_names if str(n).strip()},
                   key=len, reverse=True)
    for i, line in enumerate(lines or []):
        if isinstance(line, dict):
            text = str(line.get("text") or "").strip()
            speaker = int(line.get("speaker_asset_id") or 0)
        else:
            text = str(getattr(line, "text", "") or "").strip()
            speaker = int(getattr(line, "speaker_asset_id", 0) or 0)
        if not text:
            continue
        if _is_dialogue_shape(text):
            kept.append(line)
            continue
        if text.startswith(_EXPOSITION_PREFIXES):
            kept.append(line)
            continue
        action_name = ""
        for name in names:
            pos = text.find(name)
            if 0 <= pos <= 8 and _looks_like_action(text[pos + len(name):]):
                action_name = name
                break
        if action_name:
            dropped.append({
                "line_index": i, "speaker_asset_id": speaker,
                "text": text[:160], "matched_character": action_name,
            })
            continue
        kept.append(line)
    return kept, dropped


def rows_for_persist(result, *, character_ids: set[int] | None = None,
                     character_names: list[str] | None = None):
    """生成**最终落库行**：合场/拆段之后再做确定性台词修复（W350）。

    顺序很重要：`split_wrapped_lines` 会把「叙事包装句」拆成旁白+台词，**多出一行**，
    可能让某个 30 秒窗口从 3 轮变 4 轮（W349 ep29 实证：日志 06:34:53
    `ep_48393 shot_idx=2`）。W348 的落库视图闸门早于这次修复，所以修完又超标、
    仍然存进库。这里把修复前移进「行构造」，生成端闸门与 `persist_script` 写库都
    走同一个函数——闸门判的就是最后写进去的台词。

    返回 `(rows, notes)`；notes[i] = {"dropped": [...], "wrapped": [...]} 供落库记 warning。
    """
    rows = shots_for_persist(result, character_ids=character_ids)
    names = list(character_names or [])
    notes: list[dict] = []
    for spec in rows:
        kept, dropped = filter_action_lines(spec.lines, names)
        kept, wrapped = split_wrapped_lines(kept)
        spec.lines = kept
        notes.append({"dropped": dropped, "wrapped": wrapped})
    return rows, notes


async def persist_script(
    drama_id: str, owner_user_id: int | None, episode_id: str, result: ScriptResult,
) -> int:
    """整批落库：episode 元信息 + script_json / scenes_json + 整批替换分镜 + LLM 记账。"""
    factory = get_session_factory()
    # W350：取消「时长不足 10%–15% 按实际落库」的灰色兜底——用户线是 90±5%，
    # 缺口超过 5% 一律由 G0 拦截重试，落库阶段不再改写目标时长。
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is None:
            raise ValueError("集不存在")
        await check_budget(s, drama_id)
        # W373：**先算最终落库行、先判闸门，再动任何库数据**——判过的才写，
        # 判不过就抛（pipeline 标 failed），绝不把比判定时刻更差的内容写进去。
        character_rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
        char_names = [a.name for a in character_rows]
        char_ids = {int(a.id) for a in character_rows}
        # W373 口径统一：与生成端**同一个函数**构造「场→角色 / 场景资产→角色」映射。
        # `scene_character_maps` 对同一场景资产被多场复用时取**并集**；此前落库端手写
        # 循环是「后写覆盖」，13-2/13-3/13-4 共用场景资产 18/20 时会丢角色 → 落库端
        # 认为「后续镜头里没有这个说话人」而拒绝重排，生成端却挪得动（W372 真实根因：
        # 第 3/13/27 集库里 4–5 轮、复判不过）。
        scene_chars, scene_chars_by_asset = postprocess.scene_character_maps(result.scenes)
        # W350：落库行 = 合场/拆段 + 台词确定性修复（与生成端闸门同一函数），
        # 保证「判过的」就是「写进去的」。
        rows, line_notes = rows_for_persist(
            result, character_ids=char_ids, character_names=char_names,
        )
        # W361/W373：与生成端闸门同一套确定性修补，且跑到不动点（幂等）。
        rows = postprocess.apply(
            rows, target_sec=int(result.target_duration_sec or 0),
            scene_chars=scene_chars, scene_char_by_asset=scene_chars_by_asset,
        ).rows
        # W373：落库前用**最终行**再跑一遍 persisted 视图 L0 闸门——
        # 「生成端判过」与「写进去的」必须是同一份内容；这里不过就失败重跑，
        # 不再静默写入（W372 第 3/13/27 集就是这样变成「已就绪但复判不过」的）。
        # 只在「生成端确实判过落库视图」时复核：直调 persist（测试/导入）没有可比对象。
        persist_target = int(result.target_duration_sec or 0)
        persist_idx = int(result.idx or 0)
        judged_l0 = getattr(result, "_persisted_l0_rules", None)
        if judged_l0 is None:
            logger.info(
                "[drama] 落库前复判跳过：本次结果未经生成端落库视图判定（直调/导入）ep=%s",
                (episode_id or "")[:8],
            )
        else:
            persist_issues = precheck.check_after_llm(
                SimpleNamespace(shots=rows), idx=persist_idx,
                target_duration_sec=persist_target, view="persisted",
            )
            persist_l0 = [
                str(i.get("rule") or "") for i in persist_issues if i.get("kind") == "L0"
            ]
            if persist_l0 != list(judged_l0):
                header = (
                    f"第{persist_idx}集落库前复判与生成端判定不一致"
                    f"（生成端 {sorted(judged_l0) or 'PASS'}，"
                    f"落库行 {sorted(persist_l0) or 'PASS'}）"
                )
                if persist_l0:
                    precheck.raise_for_l0(
                        persist_issues, header=header, where_idx=persist_idx,
                        actual_seconds=sum(
                            int(getattr(x, "duration_sec", 0) or 0) for x in rows),
                        target_seconds=persist_target,
                    )
                # 生成端记了不合格、落库行却合格：同样是「判定与写入不一致」，一律失败。
                raise precheck.PrecheckBlocked(header, issues=[])
        episode.title = (result.title or "")[:256]
        episode.synopsis = result.synopsis
        episode.prev_summary = result.prev_summary or None
        episode.script_json = jdump({
            "idx": int(result.idx),
            "genre_taste": result.genre_taste,
            "beats": result.beats,
            "atmosphere": result.atmosphere,
            "carry_over": result.carry_over,
            "hook": result.hook,
            "asset_refs": result.asset_refs.model_dump(),
            "target_duration_sec": int(result.target_duration_sec),
            "_sources": {
                "idx": "user",
                "target_duration_sec": "user",
                "genre_taste": "agent",
                "beats": "agent",
                "atmosphere": "agent",
                "carry_over": "agent",
                "hook": "agent",
                "asset_refs": "agent",
                "synopsis": "agent",
            },
        })
        # W304：scenes_json 从本包起写成 v2 包装（scenes + 生成时快照），快照在下方算完 rows
        # 后随 scenes 一起落库（见 `scenes_mod.dump_scenes`）。
        episode.status = "scripted"
        episode.text_status = "scripted"
        episode.error = None
        # 整批替换旧镜：先删后 flush，释放 (episode_id, idx) 唯一索引。
        # W241：同时清掉从属的候选图行与 shot_prompts 版本，防自增 id 复用后串历史。
        old = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        from .shots import delete_shots_cascade

        await delete_shots_cascade(s, [int(x.id) for x in old])
        await s.flush()
        # W304：生成时分镜数快照（每场声明镜数 + 期望镜数 + 版本）随 scenes_json 落盘；
        # 之后对账只读这份快照，不再从当前脚本重算。零迁移：存 JSON 内部字段。
        declared_by_scene: dict[str, int] = {}
        for spec in rows:
            key = str(getattr(spec, "scene_no", "") or "") or "unspecified"
            declared_by_scene[key] = declared_by_scene.get(key, 0) + 1
        # W317：文武三轨影子档（record_only）——只分类 + 只写版本，不改镜数/时长/
        # 提示词。开关关闭（默认）时**不分类、不写 tracks_by_scene**，落库与基线一致。
        track_extra = _track_snapshot_extra(result)
        snapshot = scenes_mod.build_snapshot(
            expected_shots=_shot_count(
                int(result.target_duration_sec or 0),
                max(1, int(settings.DRAMA_SHOT_SECONDS)),
                max(6, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE)),
            ),
            declared_by_scene=declared_by_scene,
            **track_extra,
        )
        episode.scenes_json = scenes_mod.dump_scenes(
            [x.model_dump() for x in result.scenes], snapshot,
        )
        g0_issues = precheck.check_after_llm(
            result, idx=int(result.idx or 0),
            target_duration_sec=int(result.target_duration_sec or 0),
        )
        for i, spec in enumerate(rows, 1):
            meta = line_notes[i - 1] if i - 1 < len(line_notes) else {}
            dropped = list(meta.get("dropped") or [])
            wrapped = list(meta.get("wrapped") or [])
            warns = speaker_binding_warnings(spec, scene_chars, scene_chars_by_asset)
            shot_preflight = [
                x for x in precheck.warnings_of(g0_issues)
                if x.get("where", "").endswith(f"镜{i}")
            ]
            if dropped:
                logger.warning(
                    "[drama] 台词混入动作描述，已过滤 episode=%s shot_idx=%d: %s",
                    episode_id[:8], i, dropped,
                )
                shot_preflight.append({
                    "where": f"第{int(result.idx or 0)}集·镜{i}",
                    "rule": "script_action_in_lines", "kind": "L1",
                    "msg": f"已从台词删除 {len(dropped)} 条动作描述："
                           + "；".join(x["text"][:40] for x in dropped[:3]),
                })
            if wrapped:
                logger.info(
                    "[drama] 叙事包装句已拆成旁白+台词 episode=%s shot_idx=%d: %s",
                    episode_id[:8], i, wrapped,
                )
                shot_preflight.append({
                    "where": f"第{int(result.idx or 0)}集·镜{i}",
                    "rule": "script_wrapped_dialogue_split", "kind": "L1",
                    "msg": f"已把 {len(wrapped)} 条「叙事包装+引号台词」拆成旁白与台词："
                           + "；".join(x["wrapper"][:30] for x in wrapped[:3]),
                })
            if warns:
                logger.warning(
                    "[drama] 说话人绑定告警 episode=%s shot_idx=%d: %s",
                    episode_id[:8], i, warns,
                )
            s.add(DramaShot(
                owner_user_id=owner_user_id,
                drama_id=drama_id,
                episode_id=episode_id,
                idx=i,
                scene_no=spec.scene_no,
                scene_desc=(spec.scene_desc or "")[:1024],
                asset_ids_json=jdump(spec.asset_ids or []),
                scene_asset_id=spec.scene_asset_id,
                emotion=spec.emotion,
                camera_move=spec.camera_move,
                duration_sec=int(spec.duration_sec or 5),
                lines_json=jdump([line.model_dump() for line in spec.lines]),
                speaker_warn_json=jdump(warns),
                preflight_warn_json=jdump(shot_preflight),
                shot_size=(spec.shot_size or "")[:16],
                character_action=spec.character_action or "",
                scene_tags=jdump(spec.scene_tags or []),
                lighting_and_atmosphere=spec.lighting_and_atmosphere or "",
                audio_effects=spec.audio_effects or "",
                shot_language_json=jdump(spec.shot_language or {}),
                staging=jdump(spec.staging or {}),
                eyeline=jdump(spec.eyeline or {}),
                image_status="pending",
                audio_status="pending",
            ))
        episode.shots_version = int(episode.shots_version or 0) + 1
        # W368 P0-2：集级 L1（场次句数分布 `g0_scene_quota` 等）落到
        # `risk_warn_json["text_preflight"]`——不阻断落库，但事后能查「补台词把轮次挤崩」。
        episode_l1 = [
            x for x in precheck.warnings_of(g0_issues)
            if (x.get("detail") or {}).get("scope") == "episode"
        ]
        if episode_l1:
            try:
                risk = jload(episode.risk_warn_json, {}) or {}
            except (TypeError, ValueError):
                risk = {}
            if not isinstance(risk, dict):
                risk = {}
            risk["text_preflight"] = episode_l1
            episode.risk_warn_json = jdump(risk)
            for item in episode_l1:
                logger.info(
                    "[drama] 集级文本观测 episode=%s %s: %s",
                    episode_id[:8], item.get("rule"), item.get("msg"),
                )
        raw = result.model_dump_json()
        cost = estimate_cost("llm", chars=len(raw))
        await record_usage(
            s, drama_id=drama_id, episode_id=episode_id, stage="script", model="llm",
            kind="llm", calls=1, chars=len(raw), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    # W195：落库后跑一遍文本级体检，结果写进集 risk_warn_json 与任务 progress。
    # 体检失败绝不影响剧本落库（只留日志）。
    await lint_after_persist(drama_id, episode_id)
    # W205：剧本 AI 版本（同事务之外单独补记；hash 幂等，人工锁定会抛 ContentLocked）
    from .content_versions import ContentLocked, record_ai_content
    try:
        async with factory() as s2:
            await record_ai_content(
                s2, drama_id=drama_id, target_type="episode_script",
                target_id=episode_id,
            )
            await s2.commit()
    except ContentLocked as e:
        logger.warning("[drama] 剧本已人工锁定，AI 版本未写入 ep=%s: %s",
                       episode_id[:8], e)
    except Exception as e:  # noqa: BLE001  版本审计不能阻断落库
        logger.warning("[drama] 剧本版本写入失败 ep=%s: %s: %s",
                       episode_id[:8], type(e).__name__, e)
    return len(rows)


async def lint_after_persist(drama_id: str, episode_id: str) -> dict | None:
    """剧本落库后跑文本体检并落库（W195）；失败只告警。"""
    try:
        result = await text_lint.lint_episode_db(drama_id, episode_id)
        summary = await text_lint.persist_lint(
            drama_id, episode_id, result.get("issues") or [],
        )
        logger.info(
            "[drama] 文本体检 ep=%s total=%d block=%d warn=%d",
            episode_id[:8], summary["total"], summary["block"], summary["warn"],
        )
        return summary
    except Exception as e:  # noqa: BLE001  体检只是观测，不能阻断剧本
        logger.warning("[drama] 文本体检失败（不影响剧本）ep=%s: %s: %s",
                       episode_id[:8], type(e).__name__, e)
        return None


async def previous_hook(drama_id: str, idx: int) -> str:
    """上一集钩子（作为本集 carry_over 的依据，§8.1.9）。"""
    if idx <= 1:
        return ""
    factory = get_session_factory()
    async with factory() as s:
        prev = (await s.execute(
            select(DramaEpisode).where(
                DramaEpisode.drama_id == drama_id, DramaEpisode.idx == idx - 1,
            )
        )).scalar_one_or_none()
        if prev is None:
            return ""
        meta = jload(prev.script_json, {})
        return str(meta.get("hook") or "")


def outline_summary(project: DramaProject) -> str:
    """项目级四层是否已生成（供 API 依赖链校验复用）。"""
    return project.outline_json or ""

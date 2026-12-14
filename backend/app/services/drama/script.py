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

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot, DramaVolume
from ...db.session import get_session_factory
from . import facts as facts_mod
from . import precheck
from . import model_capabilities as cap_mod
from . import shot_language as lang_mod
from .prompts import CAMERA_MAP, EMOTION_MAP, SHOT_SIZES, SCRIPT_PROMPT, SCRIPT_SYSTEM
from .schemas import ScriptResult, script_max_shots, validate_script_result
from .usage import check_budget, estimate_cost, record_usage
from .util import jdump, jload

logger = logging.getLogger(__name__)

EMOTIONS = tuple(EMOTION_MAP.keys())
CAMERA_MOVES = tuple(CAMERA_MAP.keys())
_RETRY_DELAYS = (2.0, 8.0)
_PRECHECK_RETRY_LIMIT = 2
#: 最终时长不足时允许落库并按实际回写的最大偏差（仅 10%–15% 灰色区间）
_DURATION_FALLBACK_TOLERANCE = 0.15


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
        for part_dur, part_lines in zip(parts, buckets):
            normalized = lang_mod.slice_language(
                base, offset, offset + part_dur,
                line_offset=line_offset, part_line_count=len(part_lines),
                is_first_part=(offset == 0),
            )
            offset += part_dur
            line_offset += len(part_lines)
            out.append(MergedShot(
                scene_no=members[0].scene_no,
                scene_desc=(desc or "")[:1024],
                asset_ids=list(assets),
                scene_asset_id=scene_asset_id,
                emotion=emotion,
                camera_move=str((normalized.get("cameraPlan") or {}).get("cameraMove") or "static"),
                duration_sec=part_dur,
                lines=part_lines,
                **_language_columns(normalized, entry),
            ))
    return out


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


def _outline_block(project: DramaProject, outline: dict | None) -> str:
    data = outline if isinstance(outline, dict) else {}
    lines = [
        f"标题：{project.title or ''}",
        f"卖点：{project.logline or ''}",
        f"受众：{project.audience or ''}",
        f"题材：{project.genre_major or ''} / {project.genre_minor or ''}",
        f"视觉风格：{project.style or '2D国漫厚涂'}",
        f"故事简介：{data.get('synopsis') or project.theme or ''}",
        f"核心看点：{'；'.join(data.get('selling_points') or []) or '（未提供）'}",
        f"主角：{data.get('protagonist') or '（未提供）'}",
        f"主要阻力：{data.get('antagonist_force') or '（未提供）'}",
        f"题材与口味：{data.get('genre_taste') or ''}",
    ]
    return "\n".join(x for x in lines if x.strip())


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


def build_script_prompt(
    project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
    context: dict | None = None,
) -> str:
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    max_shots = max(6, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))
    duration_sec = int(project.duration_target_sec or 90)
    source_block = ""
    if (project.script_source_text or "").strip():
        source = (project.script_source_text or "")[:20000]
        source_block = f"原著文本（节选，供改编参考，不得改写用户原文）：\n{source}\n"

    # 只在「首次出场 ≤ 本集」的资产里选，减少无关干扰；关键集提示在 _assets_block 标注
    def _eligible(items: list[DramaAsset]) -> list[DramaAsset]:
        return [a for a in items if int(a.first_episode or 1) <= idx]

    characters = _eligible(characters or [])
    scenes = _eligible(scenes or [])
    props = _eligible(props or [])

    return SCRIPT_PROMPT.format(
        idx=idx,
        outline_block=_outline_block(project, outline),
        context_pack=render_context_pack(context),
        assets_block=_assets_block(characters, scenes, props, idx),
        duration_sec=duration_sec,
        shot_seconds=shot_seconds,
        shot_count=_shot_count(duration_sec, shot_seconds, max_shots),
        max_shots=max_shots,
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
) -> ScriptResult:
    """LLM 生成 ⑤；结构 / 引用完整性校验失败自动重试 2 次（2s/8s）。

    `allow_director=False` 供 season_text 使用：显式跳过 GVLM 导演增强，
    保证全季纯文本编排不产生任何积分消耗（contracts.md §1）。
    """
    characters = characters or []
    scenes = scenes or []
    props = props or []
    prompt = build_script_prompt(
        project, idx, prev_summary, outline=outline,
        characters=characters, scenes=scenes, props=props, prev_hook=prev_hook,
        context=context,
    )
    max_shots = script_max_shots()
    char_ids, scene_ids, prop_ids = _id_sets(characters, scenes, props)
    target_sec = int(project.duration_target_sec or 90)
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    last: Exception | None = None
    correction = ""
    precheck_retries = 0
    for attempt in range(len(_RETRY_DELAYS) + 1):
        prompt_now = prompt + correction
        try:
            result = await llm.chat_structured(
                prompt_now,
                ScriptResult,
                system_prompt=SCRIPT_SYSTEM,
                temperature=0.7,
                max_tokens=8000,
                max_retries=1,
            )
            result.idx = int(result.idx or idx)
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
                precheck.raise_for_l0(
                    precheck.check_after_llm(
                        result, idx=idx, target_duration_sec=target_sec,
                    ),
                    header=f"第{idx}集剧本自检未通过",
                    where_idx=idx, actual_seconds=actual_total,
                    target_seconds=target_sec,
                )
            except precheck.PrecheckBlocked as blocked:
                blocked.result = result
                raise
            # 整集一次导演增强（GVLM）；失败自动降级，绝不阻断剧本。
            # 仅在 LibTV 通道启用（或有项目画布）且确实有集 id 时触发：
            # 避免单测/无 LibTV 环境意外发起付费调用。
            libtv_ready = bool(getattr(project, "libtv_project_uuid", None)) or (
                str(getattr(settings, "DRAMA_IMAGE_PROVIDER", "magpie")).lower() == "libtv"
                or str(getattr(settings, "DRAMA_VIDEO_PROVIDER", "magpie")).lower() == "libtv"
            )
            if (allow_director and episode_id and libtv_ready
                    and bool(getattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True))):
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
                        )
                except Exception as e:  # noqa: BLE001
                    logger.warning("[drama] 导演增强异常，降级: %s: %s",
                                   type(e).__name__, e)
            return result
        except precheck.PrecheckBlocked as e:
            last = e
            if precheck_retries >= _PRECHECK_RETRY_LIMIT:
                # 重试耗尽：仅在「时长不足 10%–15%」灰色区间允许落库，
                # 由 persist_script 按实际时长回写并留 warning
                if e.allows_duration_fallback(_DURATION_FALLBACK_TOLERANCE) and e.result:
                    logger.warning(
                        "[drama] 剧本时长偏差在容忍区间，按实际落库 episode=%s：%s",
                        (episode_id or "")[:8], e,
                    )
                    return e.result  # 最终成功/落库那次由 persist_script 记用量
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
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"剧本生成失败：{type(last).__name__}: {last}") from last


def _precheck_correction(
    blocked: precheck.PrecheckBlocked, *, shot_seconds: int, target_sec: int,
    max_shots: int, idx: int,
) -> str:
    """把上次失败的具体数量塞回 prompt，避免原样重发。"""
    needed = min(max_shots, max(6, int(math.ceil(target_sec / max(1, shot_seconds)))))
    actual = int(blocked.actual_seconds or 0)
    units = max(1, int(round(actual / max(1, shot_seconds)))) if actual else 0
    low = int(target_sec * 0.9)
    high = int(target_sec * 1.1)
    return (
        "\n\n【上次输出未通过校验，必须修正后重发】\n"
        f"上次仅生成约 {units} 场/镜，合计 {actual} 秒；本集目标 {target_sec} 秒，"
        f"至少需要 {needed} 场/镜（按每 {shot_seconds} 秒一个计），"
        f"总时长要落在 {low}–{high} 秒之间。\n"
        f"请务必补满到 {needed} 场/镜，不得少于 {needed} 个；不足时长会再次被拒绝。\n"
        f"具体原因：{blocked}\n"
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


async def persist_script(
    drama_id: str, owner_user_id: int | None, episode_id: str, result: ScriptResult,
) -> int:
    """整批落库：episode 元信息 + script_json / scenes_json + 整批替换分镜 + LLM 记账。"""
    factory = get_session_factory()
    # 兜底：最终时长不足时，只有落在 10%–15% 灰色区间才按实际回写本集 script 目标；
    # 不改项目 duration_target_sec，也不静默吞掉超过 15% 的缺口（之前 G0 已拦截）。
    target_sec = int(result.target_duration_sec or 0)
    actual_total = sum(int(sh.duration_sec or 0) for sh in (result.shots or []))
    duration_adjusted = None
    if target_sec > 0 and 0 < actual_total < target_sec:
        deviation = (target_sec - actual_total) / float(target_sec)
        if 0.10 < deviation <= _DURATION_FALLBACK_TOLERANCE:
            duration_adjusted = {
                "from": target_sec, "to": actual_total,
                "deviation": round(deviation, 4),
            }
            result.target_duration_sec = actual_total
            logger.warning(
                "[drama] 剧本实际时长 %d 秒 < 目标 %d 秒（偏差 %.1f%%），"
                "按实际回写本集目标并留痕 episode=%s",
                actual_total, target_sec, deviation * 100, episode_id[:8],
            )
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is None:
            raise ValueError("集不存在")
        await check_budget(s, drama_id)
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
            **({"_duration_adjusted": duration_adjusted} if duration_adjusted else {}),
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
        episode.scenes_json = jdump([x.model_dump() for x in result.scenes])
        episode.status = "scripted"
        episode.text_status = "scripted"
        episode.error = None
        # 整批替换旧镜：先删后 flush，释放 (episode_id, idx) 唯一索引
        old = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        for shot in old:
            await s.delete(shot)
        await s.flush()
        scene_chars: dict[str, set[int]] = {}
        scene_chars_by_asset: dict[int, set[int]] = {}
        for block in result.scenes:
            chars = {int(x) for x in (block.characters or [])}
            if block.scene_no:
                scene_chars[block.scene_no] = chars
            if block.scene_asset_id is not None:
                scene_chars_by_asset[int(block.scene_asset_id)] = chars
        character_rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
        char_names = [a.name for a in character_rows]
        char_ids = {int(a.id) for a in character_rows}
        rows = shots_for_persist(result, character_ids=char_ids)
        g0_issues = precheck.check_after_llm(
            result, idx=int(result.idx or 0),
            target_duration_sec=int(result.target_duration_sec or 0),
        )
        for i, spec in enumerate(rows, 1):
            kept, dropped = filter_action_lines(spec.lines, char_names)
            kept, wrapped = split_wrapped_lines(kept)
            spec.lines = kept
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
        raw = result.model_dump_json()
        cost = estimate_cost("llm", chars=len(raw))
        await record_usage(
            s, drama_id=drama_id, episode_id=episode_id, stage="script", model="llm",
            kind="llm", calls=1, chars=len(raw), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    return len(rows)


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

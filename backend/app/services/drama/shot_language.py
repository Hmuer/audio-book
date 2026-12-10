"""镜头语言（W86）：把 GVLM 短镜导演构思确定性编译成场级一镜到底指令。

设计文档：`docs/drama-shot-language-design.md`。

分两层：
- **纯函数编译器**（`compile_scene_language` / `build_legacy_language` / `render_*`）：
  不读 DB、不发请求，测试完全离线；
- **LibTV 调用封装**（`enhance_episode`）：整集一次 GVLM 3.1，畸形时一次 CVLM 5.5 修复，
  任何失败只降级、不抛错，绝不阻断剧本落库。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from ...core.config import settings
from .prompts import SHOT_SIZES

logger = logging.getLogger(__name__)

SHOT_SIZE_ORDER = {"特写": 0, "近景": 1, "中景": 2, "全景": 3, "远景": 4}
SIZE_ALIASES = {
    "大全景": "全景", "大远景": "远景", "中近景": "中景", "近特写": "特写",
    "特写镜头": "特写", "近景镜头": "近景", "中景镜头": "中景",
    "全景镜头": "全景", "远景镜头": "远景", "极特写": "特写",
}
SCHEMA_VERSION = 1
# w122-facing-1：归一化新增 staging/eyeline（站位与视线），旧导演缓存按版本自然失效
PROMPT_VERSION = "w122-facing-1"
DEFAULT_MODEL = "GVLM 3.1"
REPAIR_MODEL = "CVLM 5.5"

_SCENE_PREFIX_RE = re.compile(r"场号?\s*(\d+-\d+)\s*[｜|:：]")
_QUOTE_STRIP_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()【】\[\]]")


# ---------------------------------------------------------------------------
# 站位与视线（W123）：场景分档 + 确定性默认编译 + 校验 + 中文渲染
# ---------------------------------------------------------------------------
#
# 契约见 docs/drama-character-facing-design.md §3–§5。核心原则：
# 「只保留一张清晰人脸，但这张脸必须朝交流对象，而不是朝观众。」
# 分类只由代码计算（画面角色数 + 非零 speaker 数），不让 LLM 自由猜测。

SCENE_TYPES = ("dialogue", "monologue", "action", "narration")
STAGING_MODES = ("over_shoulder", "side_profile", "single", "action", "narration")
SCREEN_POSITIONS = (
    "left_foreground", "right_foreground", "left_middle", "right_middle",
    "center_middle", "background", "offscreen_left", "offscreen_right",
)
BODY_FACINGS = ("left", "right", "camera", "away", "action_target")
VISIBILITIES = (
    "single_clear_face", "shoulder_back_blurred", "background_silhouette",
    "offscreen", "full_body_action",
)
EYELINE_MODES = ("partner", "object", "offscreen", "action", "narration")
EYELINE_DIRECTIONS = (
    "screen_left", "screen_right", "action_target",
    "offscreen_left", "offscreen_right", "none",
)
FACE_TURN_RANGE = (20, 45)
DEFAULT_FACE_TURN = 35
_BLOCKING_KEYS = ("staging", "eyeline")

_POSITION_ZH = {
    "left_foreground": "左侧前景", "right_foreground": "右侧前景",
    "left_middle": "左侧中景", "right_middle": "右侧中景",
    "center_middle": "画面中央", "background": "远景背景",
    "offscreen_left": "画外左侧", "offscreen_right": "画外右侧",
}
_FACING_ZH = {
    "left": "朝左", "right": "朝右", "camera": "正面朝镜头",
    "away": "背向镜头", "action_target": "朝向动作目标",
}
_VISIBILITY_ZH = {
    "single_clear_face": "一张清晰人脸",
    "shoulder_back_blurred": "虚化的肩部、肩背或后脑",
    "background_silhouette": "远景剪影",
    "offscreen": "画外声音",
    "full_body_action": "完整动作身姿",
}
_DIRECTION_ZH = {
    "screen_right": "画面右侧", "screen_left": "画面左侧",
    "action_target": "画面内的动作目标或画外一点",
    "offscreen_right": "画外右侧", "offscreen_left": "画外左侧", "none": "",
}


def _int_list(values) -> list[int]:
    out: list[int] = []
    for raw in values or []:
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val not in out:
            out.append(val)
    return out


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _jd(raw, default):
    """容错取 JSON 对象（列可能是 str，也可能已是 dict；非法回退 default）。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
        except ValueError:
            return default
        return val if isinstance(val, dict) else default
    return default


def classify_scene(character_ids, speaker_ids=None) -> str:
    """按设计 §3 计算场景分档（纯函数，不读 DB）。

    - 无非零 speaker：台词全为旁白 → narration；台词为空 → action；
    - 有角色台词且画面角色 ≥2 或非零 speaker ≥2 → dialogue；
    - 否则（唯一画面角色 + 唯一 speaker）→ monologue。
    """
    chars = _int_list(character_ids)
    speakers = _int_list(speaker_ids)
    # 0 = 旁白；-1 = 缺 speaker 字段的老数据（未知说话人，按角色台词处理，不降级成旁白）
    non_zero = [x for x in speakers if x != 0]
    if not non_zero:
        return "narration" if speakers else "action"
    if len(set(non_zero)) >= 2 or len(chars) >= 2:
        return "dialogue"
    return "monologue"


def _participant(asset_id, position: str, facing: str, visibility: str) -> dict:
    return {"assetId": int(asset_id), "screenPosition": position,
            "bodyFacing": facing, "visibility": visibility}


def default_staging(
    scene_type: str, focus_id=None, character_ids=None, speaker_ids=None,
) -> dict:
    """设计 §3 的确定性默认站位：焦点一张清晰脸，对象只以肩背/画外承接。"""
    chars = _int_list(character_ids)
    speakers = [x for x in _int_list(speaker_ids) if x > 0]
    focus = _int_or_none(focus_id)
    if focus is None and chars:
        focus = chars[0]
    participants: list[dict] = []
    if scene_type == "dialogue" and focus is not None:
        partner = next((x for x in speakers if x != focus), None)
        if partner is None:
            partner = next((x for x in chars if x != focus), None)
        participants.append(_participant(focus, "right_middle", "left", "single_clear_face"))
        if partner is not None:
            if partner in chars:
                participants.append(_participant(
                    partner, "left_foreground", "right", "shoulder_back_blurred"))
            else:
                # 说话人不在画面内：只以画外声音承接，不虚构第二张正脸
                participants.append(_participant(
                    partner, "offscreen_left", "right", "offscreen"))
        for aid in chars:
            if aid in (focus, partner):
                continue
            participants.append(_participant(aid, "background", "action_target",
                                             "background_silhouette"))
        return {"mode": "over_shoulder", "focusAssetId": focus,
                "participants": participants, "continuity": "keep_relative_positions"}
    if focus is not None:
        visibility = {
            "action": "full_body_action",
            "narration": "single_clear_face",
        }.get(scene_type, "single_clear_face")
        participants.append(_participant(focus, "center_middle", "action_target", visibility))
    for aid in chars:
        if aid == focus:
            continue
        participants.append(_participant(aid, "background", "action_target",
                                         "background_silhouette"))
    mode = {"monologue": "single", "action": "action",
            "narration": "narration"}.get(scene_type, "single")
    return {"mode": mode, "focusAssetId": focus,
            "participants": participants, "continuity": "keep_relative_positions"}


def _sanitize_participants(raw, valid_ids: set[int]) -> list[dict] | None:
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        aid = _int_or_none(item.get("assetId"))
        pos = str(item.get("screenPosition") or "")
        face = str(item.get("bodyFacing") or "")
        vis = str(item.get("visibility") or "")
        if aid is None or pos not in SCREEN_POSITIONS or face not in BODY_FACINGS:
            continue
        if vis not in VISIBILITIES or (valid_ids and aid not in valid_ids):
            continue
        if any(p["assetId"] == aid for p in out):
            continue
        out.append(_participant(aid, pos, face, vis))
    return out or None


def _only_one_clear_face(participants: list[dict], focus: int | None) -> list[dict]:
    """单清晰脸防复制：最多一张；焦点优先，其余降为远景剪影。"""
    fixed: list[dict] = []
    clear_taken = False
    for item in participants:
        if item.get("visibility") == "single_clear_face":
            if clear_taken or (focus is not None and item.get("assetId") != focus):
                item = dict(item)
                item["visibility"] = "background_silhouette"
            else:
                clear_taken = True
        fixed.append(item)
    return fixed


def compile_staging(
    scene_type: str, focus_id=None, character_ids=None, speaker_ids=None,
    existing: dict | None = None,
) -> dict:
    """默认站位 + 用户/HITL/GVLM 合法字段逐项覆盖（非法字段降级，不丢整场）。"""
    default = default_staging(scene_type, focus_id, character_ids, speaker_ids)
    raw = existing if isinstance(existing, dict) else None
    if not raw:
        return default
    valid_ids = set(_int_list(character_ids)) | {
        x for x in _int_list(speaker_ids) if x > 0}
    out = dict(default)
    if raw.get("mode") in STAGING_MODES:
        out["mode"] = raw["mode"]
    focus = _int_or_none(raw.get("focusAssetId"))
    if focus is not None and (not valid_ids or focus in valid_ids):
        out["focusAssetId"] = focus
    participants = _sanitize_participants(raw.get("participants"), valid_ids)
    if participants:
        out["participants"] = participants
    if raw.get("continuity") == "keep_relative_positions":
        out["continuity"] = "keep_relative_positions"

    focus = out.get("focusAssetId")
    # 焦点必须在画面内且是唯一清晰脸（HITL 改焦点时补一条焦点参与者）
    if focus is not None:
        by_id = {p["assetId"]: p for p in out["participants"]}
        if focus not in by_id:
            pos, face = ("right_middle", "left") if scene_type == "dialogue" \
                else ("center_middle", "action_target")
            out["participants"].insert(
                0, _participant(focus, pos, face, "single_clear_face"))
        else:
            by_id[focus] = dict(by_id[focus])
            by_id[focus]["visibility"] = "single_clear_face"
            out["participants"] = [
                by_id[p["assetId"]] if p["assetId"] == focus else p
                for p in out["participants"]
            ]
    out["participants"] = _only_one_clear_face(out["participants"], focus)
    if focus is not None:
        # 生成器默认不得给焦点 bodyFacing=camera（正对镜头是本次要修的病）
        facing_fix = "left" if scene_type == "dialogue" else "action_target"
        out["participants"] = [
            dict(item, bodyFacing=facing_fix)
            if (item.get("assetId") == focus and item.get("bodyFacing") == "camera")
            else item
            for item in out["participants"]
        ]

    if scene_type == "dialogue" and focus is not None and out.get("mode") in (
        "over_shoulder", "side_profile",
    ):
        if not any(p["assetId"] != focus and p["visibility"] != "single_clear_face"
                   for p in out["participants"]):
            # 没有任何对话对象：从默认站位补一个，避免退化成单人对镜头
            extras = [p for p in default["participants"] if p["assetId"] != focus]
            if extras:
                out["participants"].append(extras[0])
    return out


def _direction_to(position: str) -> str:
    if position in ("left_foreground", "left_middle"):
        return "screen_left"
    if position in ("right_foreground", "right_middle"):
        return "screen_right"
    if position == "offscreen_left":
        return "offscreen_left"
    if position == "offscreen_right":
        return "offscreen_right"
    return "screen_left"


def _partner_of(staging: dict) -> dict | None:
    focus = _int_or_none((staging or {}).get("focusAssetId"))
    for item in (staging or {}).get("participants") or []:
        if item.get("assetId") == focus:
            continue
        if item.get("visibility") in (
            "shoulder_back_blurred", "offscreen", "background_silhouette",
        ):
            return item
    return None


def default_eyeline(scene_type: str, staging: dict) -> dict:
    """设计 §3 的默认视线：说话焦点 20–45° 侧身看对象，绝不直视镜头。"""
    staging = staging or {}
    focus = _int_or_none(staging.get("focusAssetId"))
    partner = _partner_of(staging) if scene_type == "dialogue" else None
    if scene_type == "dialogue":
        if partner is not None:
            pos = str(partner.get("screenPosition") or "")
            return {
                "mode": "partner", "fromAssetId": focus,
                "toAssetId": _int_or_none(partner.get("assetId")),
                "direction": _direction_to(pos),
                "faceTurnDegrees": DEFAULT_FACE_TURN,
                "allowedRangeDegrees": list(FACE_TURN_RANGE),
                "cameraContact": "forbidden", "mouthVisibility": "unobstructed",
            }
        return {
            "mode": "offscreen", "fromAssetId": focus, "toAssetId": None,
            "direction": "offscreen_left", "faceTurnDegrees": DEFAULT_FACE_TURN,
            "allowedRangeDegrees": list(FACE_TURN_RANGE),
            "cameraContact": "forbidden", "mouthVisibility": "unobstructed",
        }
    if scene_type == "monologue":
        return {
            "mode": "object", "fromAssetId": focus, "toAssetId": None,
            "direction": "action_target", "faceTurnDegrees": DEFAULT_FACE_TURN,
            "allowedRangeDegrees": list(FACE_TURN_RANGE),
            "cameraContact": "forbidden", "mouthVisibility": "unobstructed",
        }
    if scene_type == "action":
        return {
            "mode": "action", "fromAssetId": focus, "toAssetId": None,
            "direction": "action_target", "faceTurnDegrees": None,
            "allowedRangeDegrees": None,
            "cameraContact": "forbidden", "mouthVisibility": "not_required",
        }
    return {
        "mode": "narration", "fromAssetId": focus, "toAssetId": None,
        "direction": "none", "faceTurnDegrees": None, "allowedRangeDegrees": None,
        "cameraContact": "forbidden", "mouthVisibility": "not_required",
    }


def compile_eyeline(
    scene_type: str, staging: dict, existing: dict | None = None,
    character_ids=None, speaker_ids=None,
) -> dict:
    """默认视线 + 合法字段覆盖；左右/对象/角度矛盾一律回落到默认。"""
    default = default_eyeline(scene_type, staging)
    raw = existing if isinstance(existing, dict) else None
    if not raw:
        return default
    valid_ids = set(_int_list(character_ids)) | {
        x for x in _int_list(speaker_ids) if x > 0}
    out = dict(default)
    if raw.get("mode") in EYELINE_MODES:
        out["mode"] = raw["mode"]
    for key in ("fromAssetId", "toAssetId"):
        if key not in raw:
            continue
        aid = _int_or_none(raw.get(key))
        if key == "fromAssetId":
            if aid is not None and (not valid_ids or aid in valid_ids):
                out[key] = aid
        elif aid is not None and (not valid_ids or aid in valid_ids) \
                and aid != out.get("fromAssetId"):
            out[key] = aid
    if raw.get("direction") in EYELINE_DIRECTIONS:
        out["direction"] = raw["direction"]
    degrees = _int_or_none(raw.get("faceTurnDegrees"))
    if out.get("mouthVisibility") == "unobstructed" \
            and degrees is not None and FACE_TURN_RANGE[0] <= degrees <= FACE_TURN_RANGE[1]:
        out["faceTurnDegrees"] = degrees
    # 固定契约：只允许禁止直视镜头；说话焦点口部必须无遮挡
    out["cameraContact"] = "forbidden"
    if out.get("mouthVisibility") == "unobstructed":
        out["allowedRangeDegrees"] = list(FACE_TURN_RANGE)
        if out.get("faceTurnDegrees") is None:
            out["faceTurnDegrees"] = DEFAULT_FACE_TURN
    # partner 必须指向真实存在的对话对象，且方向与站位左右一致
    if out.get("mode") == "partner":
        partner = None
        focus = out.get("fromAssetId")
        for item in (staging or {}).get("participants") or []:
            if item.get("assetId") == focus:
                continue
            if item.get("visibility") in (
                "shoulder_back_blurred", "offscreen", "background_silhouette",
            ):
                partner = item
                break
        expected_to = _int_or_none(partner.get("assetId")) if partner else None
        if expected_to is None or expected_to == focus:
            fallback = default_eyeline(scene_type, staging)
            return fallback
        if out.get("toAssetId") != expected_to:
            out["toAssetId"] = expected_to
        out["direction"] = _direction_to(str(partner.get("screenPosition") or ""))
    elif out.get("toAssetId") == out.get("fromAssetId"):
        out["toAssetId"] = None
    return out


def validate_blocking(staging, eyeline, valid_asset_ids=None,
                      valid_speaker_ids=None) -> list[str]:
    """设计 §5.1 / §7.1 的严格校验；返回错误清单（空 = 合法）。"""
    errors: list[str] = []

    def _valid_ids() -> set[int]:
        return set(_int_list(valid_asset_ids)) | {
            x for x in _int_list(valid_speaker_ids) if x > 0}

    valid = _valid_ids()
    if not isinstance(staging, dict):
        return ["staging 必须是对象"]
    if staging.get("mode") not in STAGING_MODES:
        errors.append("staging.mode 非法")
    if staging.get("continuity") != "keep_relative_positions":
        errors.append("staging.continuity 只允许 keep_relative_positions")
    focus = _int_or_none(staging.get("focusAssetId"))
    if focus is not None and valid and focus not in valid:
        errors.append("staging.focusAssetId 不属于本镜角色资产")
    participants = staging.get("participants")
    if not isinstance(participants, list) or not participants:
        errors.append("staging.participants 不能为空")
        participants = []
    seen: set[int] = set()
    clear_faces = 0
    for item in participants:
        if not isinstance(item, dict):
            errors.append("staging.participants 元素必须是对象")
            continue
        aid = _int_or_none(item.get("assetId"))
        if aid is None:
            errors.append("staging.participants 缺 assetId")
            continue
        if valid and aid not in valid:
            errors.append(f"staging.participants 含未知资产 {aid}")
        if aid in seen:
            errors.append(f"同一人物重复出现 {aid}")
        seen.add(aid)
        if item.get("screenPosition") not in SCREEN_POSITIONS:
            errors.append(f"screenPosition 非法：{item.get('screenPosition')}")
        if item.get("bodyFacing") not in BODY_FACINGS:
            errors.append(f"bodyFacing 非法：{item.get('bodyFacing')}")
        if item.get("visibility") not in VISIBILITIES:
            errors.append(f"visibility 非法：{item.get('visibility')}")
        if item.get("visibility") == "single_clear_face":
            clear_faces += 1
        if aid == focus and item.get("bodyFacing") == "camera":
            errors.append("焦点人物不得正面朝镜头")
    if clear_faces > 1:
        errors.append("画面出现多张清晰人脸（防复制约束被破坏）")
    if focus is not None and seen and focus not in seen:
        errors.append("焦点人物不在 participants 内")

    if not isinstance(eyeline, dict):
        errors.append("eyeline 必须是对象")
        return errors
    if eyeline.get("mode") not in EYELINE_MODES:
        errors.append("eyeline.mode 非法")
    if eyeline.get("cameraContact") != "forbidden":
        errors.append("eyeline.cameraContact 只允许 forbidden")
    from_id = _int_or_none(eyeline.get("fromAssetId"))
    to_id = _int_or_none(eyeline.get("toAssetId"))
    if from_id is not None and valid and from_id not in valid:
        errors.append("eyeline.fromAssetId 不属于本镜角色资产")
    if to_id is not None and valid and to_id not in valid:
        errors.append("eyeline.toAssetId 不属于本镜角色或 speaker")
    if eyeline.get("mode") == "partner":
        if to_id is None:
            errors.append("eyeline.mode=partner 必须给 toAssetId")
        elif to_id == from_id:
            errors.append("eyeline 的对话对象不能是焦点自己")
    if eyeline.get("direction") not in EYELINE_DIRECTIONS:
        errors.append(f"eyeline.direction 非法：{eyeline.get('direction')}")
    if eyeline.get("mouthVisibility") == "unobstructed":
        degrees = _int_or_none(eyeline.get("faceTurnDegrees"))
        if degrees is None or not FACE_TURN_RANGE[0] <= degrees <= FACE_TURN_RANGE[1]:
            errors.append("说话焦点的 faceTurnDegrees 必须在 20–45")
        if degrees is not None and degrees > 60:
            errors.append("faceTurnDegrees 不得大于 60")
    # partner 方向必须与 staging 的左右位置一致
    if eyeline.get("mode") == "partner" and to_id is not None:
        target = next(
            (p for p in participants if _int_or_none(p.get("assetId")) == to_id), None)
        if target is not None:
            expected = _direction_to(str(target.get("screenPosition") or ""))
            if eyeline.get("direction") != expected:
                errors.append("eyeline.direction 与 staging 的左右位置矛盾")
    return errors


def resolve_shot_blocking(shot, assets: dict | None = None) -> dict:
    """渲染时解析本镜 staging/eyeline（老数据 {} 也补出合法默认值）。

    staging/eyeline 顶层列优先，其次 shot_language_json.normalized；两者都没有时
    按资产表 kind 重新分类并确定性编译，不依赖 GVLM。
    """
    from .util import jload  # 延迟导入：shot_language 被 script 与 shots 共用

    def _get(name, default):
        if isinstance(shot, dict):
            return shot.get(name, default)
        return getattr(shot, name, default)

    asset_ids = _int_list(jload(_get("asset_ids_json", "[]"), []))
    lines = jload(_get("lines_json", "[]"), []) or []
    if not isinstance(lines, list):
        lines = []
    speakers = [
        # 缺字段的老数据用 -1 标记「未知说话人」：不能当旁白，否则会放宽口型要求
        (_int_or_none(ln.get("speaker_asset_id"))
         if ln.get("speaker_asset_id") is not None else -1)
        for ln in lines
        if isinstance(ln, dict) and str(ln.get("text") or "").strip()
    ]
    if assets:
        characters = [aid for aid in asset_ids
                      if getattr(assets.get(aid), "kind", "") == "character"]
    else:
        characters = []
    normalized = _jd(_get("shot_language_json", "{}"), {})
    normalized = _jd(normalized.get("normalized"), {}) if normalized else {}
    existing_staging = _jd(_get("staging", "{}"), {}) or _jd(normalized.get("staging"), {})
    existing_eyeline = _jd(_get("eyeline", "{}"), {}) or _jd(normalized.get("eyeline"), {})
    scene_type = classify_scene(characters, speakers)
    focus = characters[0] if characters else None
    staging = compile_staging(
        scene_type, focus, characters, speakers, existing=existing_staging or None)
    eyeline = compile_eyeline(
        scene_type, staging, existing=existing_eyeline or None,
        character_ids=characters, speaker_ids=speakers,
    )
    return {"sceneType": scene_type, "focusAssetId": focus,
            "staging": staging, "eyeline": eyeline}


def render_blocking_parts(staging: dict, eyeline: dict,
                          asset_names: dict | None = None) -> dict:
    """把 staging/eyeline 渲染成中文指令句（首帧与视频共用同一份契约）。"""
    names = {}
    for key, value in (asset_names or {}).items():
        try:
            names[int(key)] = str(value)
        except (TypeError, ValueError):
            continue

    def name_of(aid, fallback: str) -> str:
        val = _int_or_none(aid)
        return names.get(val, fallback) if val is not None else fallback

    staging = staging if isinstance(staging, dict) else {}
    eyeline = eyeline if isinstance(eyeline, dict) else {}
    focus = _int_or_none(staging.get("focusAssetId"))
    participants = staging.get("participants") or []
    mode = str(staging.get("mode") or "")
    focus_part = next(
        (p for p in participants if _int_or_none(p.get("assetId")) == focus), None)
    focus_name = name_of(focus, "焦点人物")
    partner = _partner_of(staging) if mode in ("over_shoulder", "side_profile") else None

    staging_text = ""
    if focus_part is not None:
        pos = _POSITION_ZH.get(str(focus_part.get("screenPosition") or ""), "画面中央")
        facing = _FACING_ZH.get(str(focus_part.get("bodyFacing") or ""), "侧身")
        if mode in ("over_shoulder", "side_profile"):
            label = "过肩构图（同一机位）" if mode == "over_shoulder" else "侧向构图"
            staging_text = f"{label}：焦点{focus_name}位于{pos}，身体{facing}"
            if partner is not None:
                ppos = _POSITION_ZH.get(str(partner.get("screenPosition") or ""), "左侧前景")
                pvis = _VISIBILITY_ZH.get(str(partner.get("visibility") or ""), "虚化肩背")
                pname = name_of(partner.get("assetId"), "对话对象")
                staging_text += f"；{pname}位于{ppos}，仅以{pvis}入画"
                if partner.get("visibility") == "offscreen":
                    staging_text += "，不展示第二张清晰人脸"
            others = [
                name_of(p.get("assetId"), "其他人物") for p in participants
                if p is not focus_part and p is not partner
                and p.get("visibility") == "background_silhouette"
            ]
            if others:
                staging_text += "；" + "、".join(others) + "仅作远景剪影"
            staging_text += "；同一人物不得复制或交换站位"
        elif mode == "single":
            staging_text = (f"单人构图：{focus_name}位于{pos}，身体{facing}，"
                            "不强行加入第二个对话角色")
        elif mode == "action":
            staging_text = f"动作构图：{focus_name}位于{pos}，身体{facing}；无台词，不要求口型"
        elif mode == "narration":
            staging_text = (f"旁白构图：{focus_name}位于{pos}，身体{facing}，"
                            "按剧情自然站位，不虚构对话对象")

    eyeline_text = ""
    emode = str(eyeline.get("mode") or "")
    if emode in ("partner", "object", "offscreen") and focus_part is not None:
        degrees = _int_or_none(eyeline.get("faceTurnDegrees")) or DEFAULT_FACE_TURN
        lo, hi = FACE_TURN_RANGE
        direction = _DIRECTION_ZH.get(str(eyeline.get("direction") or ""), "")
        target = ""
        to_id = _int_or_none(eyeline.get("toAssetId"))
        if to_id is not None:
            target = "的" + name_of(to_id, "对话对象")
        eyeline_text = (
            f"视线：{focus_name}面部相对镜头光轴约{degrees}°（允许{lo}–{hi}°），"
            f"视线落向{direction}{target}，口部无遮挡，严禁直视镜头或对观众口播")
    elif emode == "action":
        eyeline_text = "视线：朝向动作目标，无口型要求；严禁无理由转向镜头"
    elif emode == "narration":
        eyeline_text = ("旁白不对人物口型或朝向提要求；若画面中有人物，保持自然站位，"
                        "不得转向镜头念旁白")
    return {"staging": staging_text, "eyeline": eyeline_text}


def continuity_clause(staging: dict, eyeline: dict) -> str:
    """把「禁止反打」改写成可执行正句（对话场专用，其它场沿用原句）。"""
    mode = str((staging or {}).get("mode") or "")
    if mode not in ("over_shoulder", "side_profile"):
        return ""
    focus = _int_or_none((staging or {}).get("focusAssetId"))
    focus_part = next(
        (p for p in (staging or {}).get("participants") or []
         if _int_or_none(p.get("assetId")) == focus), None)
    partner = _partner_of(staging)
    bits = ["同一连续机位内保持相对站位不变"]
    if focus_part is not None:
        bits.append(f"焦点保持在{_POSITION_ZH.get(str(focus_part.get('screenPosition') or ''), '画面中央')}")
    if partner is not None:
        bits.append(f"对话对象保持在{_POSITION_ZH.get(str(partner.get('screenPosition') or ''), '前景')}")
    bits.append("视线彼此有依据")
    bits.append("不切镜、不反打、不交换站位、不新增站位之外的人物")
    return "，".join(bits)


# ---------------------------------------------------------------------------
# 行归一化
# ---------------------------------------------------------------------------

def size_from_text(text: str | None) -> str | None:
    """从 scene_desc 等自由文本里解析景别（先长别名，再枚举）。"""
    raw = str(text or "")
    for alias in sorted(SIZE_ALIASES, key=len, reverse=True):
        if alias in raw:
            return SIZE_ALIASES[alias]
    for size in SHOT_SIZES:
        if size in raw:
            return size
    return None


def normalize_shot_size(value: str | None) -> str | None:
    v = str(value or "").strip()
    if not v:
        return None
    v = SIZE_ALIASES.get(v, v)
    return v if v in SHOT_SIZE_ORDER else None


def _camera_hint_from_text(text: str | None) -> str | None:
    t = str(text or "")
    if any(k in t for k in ("向前推", "推近", "推镜", "push in", "推进")):
        return "push_in"
    if any(k in t for k in ("后拉", "拉远", "pull out", "拉开")):
        return "pull_out"
    if any(k in t for k in ("横移", "摇", "pan", "tilt")):
        return "pan"
    if any(k in t for k in ("固定", "静止", "static")):
        return "static"
    return None


def _scene_no_of(row: dict) -> str | None:
    for key in ("sceneNo", "scene_no", "scene"):
        val = str(row.get(key) or "").strip()
        if re.match(r"^\d+-\d+$", val):
            return val
    desc = str(row.get("plotDescription") or row.get("scene_desc") or "")
    m = _SCENE_PREFIX_RE.search(desc)
    if m:
        return m.group(1)
    return None


def normalize_libtv_rows(rows: list[Any] | None) -> dict:
    """把 GVLM 的 `data.rows` 归一化为 {scene_no: [row...]}，非法行记 warning。"""
    out: dict[str, list[dict]] = {}
    warnings: list[str] = []
    for i, raw in enumerate(rows or [], 1):
        if not isinstance(raw, dict):
            warnings.append(f"第{i}行不是对象，已忽略")
            continue
        scene_no = _scene_no_of(raw)
        if not scene_no:
            warnings.append(f"第{i}行缺场号（plotDescription 需以「场号X-Y｜」开头），已忽略")
            continue
        size = normalize_shot_size(raw.get("shotSize") or raw.get("shot_size"))
        try:
            dur = float(raw.get("durationSeconds") or raw.get("duration_sec") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        row = {
            "shot_number": int(raw.get("shotNumber") or i),
            "scene_no": scene_no,
            "shot_size": size,
            "duration_sec": max(0.2, dur),
            "plot": str(raw.get("plotDescription") or "").strip(),
            "action": str(raw.get("characterAction") or "").strip(),
            "emotion": str(raw.get("emotion") or "").strip(),
            "lighting": str(raw.get("lightingAndAtmosphere") or "").strip(),
            "audio": str(raw.get("audioEffects") or "").strip(),
            "scene_tags": raw.get("sceneTags") or [],
            "dialogue": str(raw.get("dialogue") or "").strip(),
            "camera_hint": _camera_hint_from_text(
                raw.get("videoMotionPrompt") or raw.get("cameraMove") or ""
            ),
            "image_prompt": str(raw.get("imageGenerationPrompt") or "").strip(),
            "video_prompt": str(raw.get("videoMotionPrompt") or "").strip(),
            # W123：GVLM 给出的站位/视线原样保留，编译时再按真实资产 id 校验降级
            "staging": raw.get("staging") if isinstance(raw.get("staging"), dict) else {},
            "eyeline": raw.get("eyeline") if isinstance(raw.get("eyeline"), dict) else {},
        }
        if size is None and (raw.get("shotSize") or "").strip():
            warnings.append(
                f"第{i}行景别非法：{raw.get('shotSize')}，已忽略该行景别"
            )
        out.setdefault(scene_no, []).append(row)
    return {"scenes": out, "warnings": warnings}


# ---------------------------------------------------------------------------
# 编译
# ---------------------------------------------------------------------------

def _as_lines(db_lines: list[Any] | None) -> list[dict]:
    out: list[dict] = []
    for ln in db_lines or []:
        if isinstance(ln, dict):
            out.append({
                "text": str(ln.get("text") or ""),
                "speaker_asset_id": int(ln.get("speaker_asset_id") or 0),
                "emotion": str(ln.get("emotion") or ""),
            })
        else:
            out.append({
                "text": str(getattr(ln, "text", "") or ""),
                "speaker_asset_id": int(getattr(ln, "speaker_asset_id", 0) or 0),
                "emotion": str(getattr(ln, "emotion", "") or ""),
            })
    return out


def _weighted_dominant(items: list[tuple[str, float]]) -> str:
    weights: dict[str, float] = {}
    for text, w in items:
        if text:
            weights[text] = weights.get(text, 0.0) + max(0.1, w)
    if not weights:
        return ""
    return max(weights, key=weights.get)


def _boundaries(rows: list[dict], duration_sec: int) -> list[tuple[int, int]]:
    total = sum(max(0.2, float(r.get("duration_sec") or 0)) for r in rows)
    durations = [max(0.2, float(r.get("duration_sec") or 0)) for r in rows]
    if total <= 0:
        durations = [duration_sec / max(1, len(rows))] * len(rows)
        total = sum(durations)
    scale = float(duration_sec) / total
    bounds: list[tuple[int, int]] = []
    acc = 0.0
    for d in durations:
        start = int(round(acc * scale))
        acc += d
        end = int(round(acc * scale))
        bounds.append((start, max(start + 1, end)))
    bounds[-1] = (bounds[-1][0], duration_sec)
    return bounds


def _route_fixed(
    sizes: list[str | None], duration_sec: int, explicit_route: list[dict] | None = None,
) -> tuple[bool, str]:
    if explicit_route:
        return True, str(explicit_route[0].get("shotSize") or "")
    valid = [s for s in sizes if s]
    if not valid:
        return True, ""
    if len(set(valid)) == 1:
        return True, valid[0]
    changes = [i for i in range(1, len(valid)) if valid[i] != valid[i - 1]]
    direction = 0
    turns = 0
    for i in changes:
        d = SHOT_SIZE_ORDER[valid[i]] - SHOT_SIZE_ORDER[valid[i - 1]]
        d = 1 if d > 0 else -1
        if direction and d != direction:
            turns += 1
        direction = d
    if turns >= 1:
        return True, _weighted_dominant([(s, duration_sec / len(valid)) for s in valid])
    if len(changes) > 2:
        return True, valid[0]
    return False, ""


def _build_route(
    rows: list[dict], duration_sec: int, sizes: list[str | None],
) -> list[dict]:
    valid_idx = [i for i, s in enumerate(sizes) if s]
    if not valid_idx:
        return []
    first = sizes[valid_idx[0]]
    last = sizes[valid_idx[-1]]
    assert first and last
    d = SHOT_SIZE_ORDER[last] - SHOT_SIZE_ORDER[first]
    if d == 0:
        return [{"startSec": 0, "endSec": duration_sec, "shotSize": first,
                 "purpose": "固定景别"}]
    step = 1 if d > 0 else -1
    targets = [first]
    cur = SHOT_SIZE_ORDER[first]
    while cur != SHOT_SIZE_ORDER[last]:
        cur += step
        inverse = {v: k for k, v in SHOT_SIZE_ORDER.items()}
        targets.append(inverse[cur])
    if len(targets) > 3:
        targets = [targets[0], targets[len(targets) // 2], targets[-1]]
    # 每段至少 3 秒；不够就砍掉中间段
    n = len(targets)
    if n > 1 and duration_sec < 3 * n:
        targets = [targets[0], targets[-1]] if duration_sec >= 6 else [targets[0]]
    weights = []
    for t in targets:
        idxs = [i for i, s in enumerate(sizes) if s == t]
        weights.append(sum(float(rows[i].get("duration_sec") or 1) for i in idxs) or 1.0)
    total_w = sum(weights)
    route: list[dict] = []
    acc = 0.0
    for i, (t, w) in enumerate(zip(targets, weights)):
        start = int(round(acc))
        acc += duration_sec * w / total_w
        end = duration_sec if i == len(targets) - 1 else int(round(acc))
        route.append({
            "startSec": start, "endSec": max(start + 1, end), "shotSize": t,
            "purpose": ("建立空间" if t in ("全景", "远景")
                        else "动作/关系" if t == "中景" else "落情绪"),
        })
    return route


def _dialogue_chars(db_lines: list[dict]) -> int:
    return sum(len(_QUOTE_STRIP_RE.sub("", x.get("text") or "")) for x in db_lines)


def _snap_to_lines(t: int, db_lines: list[dict], duration_sec: int) -> int:
    return max(0, min(duration_sec - 2, int(t)))


def _action_beats(
    rows: list[dict], db_lines: list[dict], duration_sec: int, fixed: bool,
) -> list[dict]:
    candidates = [(i, r) for i, r in enumerate(rows) if str(r.get("action") or "").strip()]
    if not candidates:
        return []
    max_actions = min(3, max(1, duration_sec // 8))
    if _dialogue_chars(db_lines) >= 40 or len(db_lines) >= 2:
        max_actions = min(max_actions, 2)
    if fixed:
        texts = []
        for _, r in candidates:
            text = str(r.get("action") or "").strip()
            if text and text not in texts:
                texts.append(text)
        return [{"startSec": 0, "endSec": duration_sec, "text": "；".join(texts[:3])}] if texts else []

    picked = candidates[:max_actions]
    if len(picked) > max_actions:
        picked = picked[:max_actions]
    beats: list[dict] = []
    bounds = _boundaries(rows, duration_sec)
    for idx, row in picked:
        text = str(row.get("action") or "").strip()
        if not text:
            continue
        start, end = bounds[min(idx, len(bounds) - 1)] if bounds else (0, duration_sec)
        start = _snap_to_lines(start, db_lines, duration_sec)
        end = min(duration_sec - 2, max(start + 3, end))
        if beats and start < beats[-1]["startSec"]:
            start = beats[-1]["startSec"] + 1
            end = max(start + 3, end)
        beats.append({"startSec": start, "endSec": max(start + 3, end), "text": text})
    if beats:
        beats[-1]["endSec"] = min(duration_sec - 2, beats[-1]["endSec"])
        if beats[-1]["endSec"] <= beats[-1]["startSec"]:
            beats[-1]["endSec"] = min(duration_sec, beats[-1]["startSec"] + 3)
    return beats[:max_actions]


def _dialog_delivery(rows: list[dict], db_lines: list[dict]) -> list[dict]:
    out: list[dict] = []
    for i, line in enumerate(db_lines):
        target = _QUOTE_STRIP_RE.sub("", line.get("text") or "")
        if not target:
            continue
        for row in rows:
            spoken = str(row.get("dialogue") or "").strip()
            if not spoken:
                continue
            if "：" in spoken or ":" in spoken:
                spoken = re.split(r"[:：]", spoken, maxsplit=1)[1]
            if _QUOTE_STRIP_RE.sub("", spoken) == target:
                out.append({"lineIndex": i, "note": row.get("emotion") or "语气自然"})
                break
    return out


def compile_scene_language(
    *, scene_no: str, rows: list[dict] | None, db_lines: list[dict] | None,
    duration_sec: int, camera_hint: str = "static",
    explicit_route: list[dict] | None = None, scene_desc: str = "",
    character_ids: list[int] | None = None,
    existing_staging: dict | None = None, existing_eyeline: dict | None = None,
) -> dict:
    """把同场短镜压缩成场级 NormalizedSceneLanguage（纯函数）。"""
    duration = max(1, int(duration_sec or 1))
    lines = _as_lines(db_lines)
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    warnings: list[str] = []
    speakers = [int(x.get("speaker_asset_id") or 0) for x in lines]
    chars = _int_list(character_ids)
    scene_type = classify_scene(chars, speakers)
    # GVLM 每行都可能给 staging/eyeline：取第一条非空作为本场契约，再按真实 id 校验
    row_staging = next(
        (r.get("staging") for r in rows if isinstance(r.get("staging"), dict) and r.get("staging")),
        None,
    ) or existing_staging
    row_eyeline = next(
        (r.get("eyeline") for r in rows if isinstance(r.get("eyeline"), dict) and r.get("eyeline")),
        None,
    ) or existing_eyeline
    staging = compile_staging(
        scene_type, chars[0] if chars else None, chars, speakers, existing=row_staging)
    eyeline = compile_eyeline(
        scene_type, staging, existing=row_eyeline,
        character_ids=chars, speaker_ids=speakers,
    )
    blocking_errors = validate_blocking(staging, eyeline, chars, speakers)
    if blocking_errors:
        # 兜底：仍不合法就完全回落到确定性默认值（绝不把非法字段写进 prompt）
        staging = default_staging(scene_type, chars[0] if chars else None, chars, speakers)
        eyeline = default_eyeline(scene_type, staging)
        warnings.append("staging/eyeline 非法已回落默认：" + "；".join(blocking_errors[:3]))

    sizes = [normalize_shot_size(r.get("shot_size")) for r in rows]
    fixed, fixed_size = _route_fixed(sizes, duration, explicit_route)
    if camera_hint == "static" and not explicit_route:
        fixed = True
    if fixed and not fixed_size:
        fixed_size = (
            size_from_text(scene_desc)
            or _weighted_dominant([
                (s, float(rows[i].get("duration_sec") or 1))
                for i, s in enumerate(sizes) if s
            ])
            or "中景"
        )
    if fixed and fixed_size not in SHOT_SIZE_ORDER:
        fixed_size = "中景"

    if explicit_route:
        route = [
            {"startSec": int(x.get("startSec") or 0),
             "endSec": int(x.get("endSec") or duration),
             "shotSize": normalize_shot_size(x.get("shotSize")) or "中景",
             "purpose": str(x.get("purpose") or "")}
            for x in explicit_route
        ]
    elif fixed:
        route = [{"startSec": 0, "endSec": duration, "shotSize": fixed_size,
                  "purpose": "固定景别 · 同一连续表演"}]
    else:
        route = _build_route(rows, duration, sizes)
        if not route:
            fixed = True
            route = [{"startSec": 0, "endSec": duration, "shotSize": fixed_size or "中景",
                      "purpose": "固定景别"}]

    if any(r["endSec"] - r["startSec"] < 3 for r in route) and len(route) > 1:
        fixed = True
        route = [{"startSec": 0, "endSec": duration, "shotSize": route[0]["shotSize"],
                  "purpose": "固定景别"}]

    # 运镜：固定=static；否则只保留推/拉；pan/tilt 需主导
    plan_move = "static"
    phrases = ["全程固定机位，不推不拉", "不切镜", "不换机位"]
    if not fixed:
        first_order = SHOT_SIZE_ORDER[route[0]["shotSize"]]
        last_order = SHOT_SIZE_ORDER[route[-1]["shotSize"]]
        plan_move = "pull_out" if last_order > first_order else "push_in"
        phrases = (
            ["全程一次连续缓慢推近", "不切镜", "不换机位", "无跳切"]
            if plan_move == "push_in" else
            ["全程一次连续缓慢拉远", "不切镜", "不换机位", "无跳切"]
        )
        if camera_hint in ("pan", "tilt", "shake"):
            hints = [r.get("camera_hint") for r in rows if r.get("camera_hint")]
            dominant = _weighted_dominant([
                (r.get("camera_hint") or "", float(r.get("duration_sec") or 1)) for r in rows
            ])
            if dominant == camera_hint and len(hints) * 2 >= len(rows):
                plan_move = camera_hint
                phrases = [f"主运镜：{camera_hint}", "只保留一个主运镜", "不切镜"]

    actions = _action_beats(rows, lines, duration, fixed)
    lighting = _weighted_dominant([
        (str(r.get("lighting") or ""), float(r.get("duration_sec") or 1)) for r in rows
    ])
    light_events: list[dict] = []
    if not fixed and lighting:
        last = str(rows[-1].get("lighting") or "") if rows else ""
        if last and last != lighting and any(k in last for k in ("暗", "亮", "压低")):
            light_events.append({"startSec": max(0, duration - 3), "endSec": duration,
                                 "text": last[:100]})

    audio_items = [
        (str(r.get("audio") or ""), float(r.get("duration_sec") or 1)) for r in rows
    ]
    audio_texts: list[str] = []
    for text, _w in audio_items:
        if text and text not in audio_texts:
            audio_texts.append(text)
    audio_cues: list[dict] = []
    if audio_texts:
        audio_cues.append({"startSec": 0, "endSec": duration, "text": audio_texts[0]})
        for text in audio_texts[1:3]:
            audio_cues.append({"startSec": max(0, duration // 2), "endSec": duration,
                               "text": text})

    tags: list[str] = []
    for r in rows:
        raw_tags = r.get("scene_tags")
        if isinstance(raw_tags, str):
            candidates = [x.strip() for x in re.split(r"[，,、;；]", raw_tags) if x.strip()]
        elif isinstance(raw_tags, list):
            candidates = [str(x).strip() for x in raw_tags if str(x).strip()]
        else:
            candidates = []
        for t in candidates:
            if t not in tags:
                tags.append(t[:20])

    if not rows:
        warnings.append("本场无可用短镜，按旧字段降级编译")
    return {
        "shotSizeRoute": route,
        "characterAction": actions,
        "lightingAndAtmosphere": {"base": lighting, "events": light_events},
        "audioEffects": audio_cues,
        "dialogueDelivery": _dialog_delivery(rows, lines),
        "cameraPlan": {"cameraMove": plan_move, "phrases": phrases},
        "sceneTags": tags[:5],
        # W123：站位与视线（首帧/视频/重试共用同一份契约）
        "staging": staging,
        "eyeline": eyeline,
        "fixedShotSize": fixed,
        "warnings": warnings,
    }


def build_legacy_language(shot: Any, *, character_ids: list[int] | None = None,
                          speaker_ids: list[int] | None = None) -> dict:
    """旧分镜（无 GVLM/无新字段）从 scene_desc/camera_move/lines 构造最小结果。

    W123：同时补出合法的 staging/eyeline，老数据无需 GVLM 也能拿到站位契约。
    """
    def g(name: str, default: Any = "") -> Any:
        if isinstance(shot, dict):
            return shot.get(name, default)
        return getattr(shot, name, default)

    desc = str(g("scene_desc") or "")
    camera = str(g("camera_move") or "static")
    duration = max(1, int(g("duration_sec", 5) or 5))
    lines = _as_lines(g("lines", []) or [])
    chars = _int_list(character_ids)
    if character_ids is None:
        chars = _int_list(g("asset_ids", []) or [])
    speakers = (_int_list(speaker_ids) if speaker_ids is not None
                else [int(x.get("speaker_asset_id") or 0) for x in lines])
    scene_type = classify_scene(chars, speakers)
    staging = compile_staging(
        scene_type, chars[0] if chars else None, chars, speakers,
        existing=_jd(g("staging", {}), {}) or None,
    )
    eyeline = compile_eyeline(
        scene_type, staging, existing=_jd(g("eyeline", {}), {}) or None,
        character_ids=chars, speaker_ids=speakers,
    )
    size = size_from_text(desc) or "中景"
    fixed = True
    route = [{"startSec": 0, "endSec": duration, "shotSize": size,
              "purpose": "旧数据回退 · 固定景别"}]
    move = "static"
    if camera in ("push_in", "pull_out") and duration >= 8:
        start = "全景" if camera == "push_in" else "近景"
        end = "中景" if camera == "push_in" else "全景"
        route = [
            {"startSec": 0, "endSec": duration // 2, "shotSize": start, "purpose": "建立"},
            {"startSec": duration // 2, "endSec": duration, "shotSize": end, "purpose": "推进"},
        ]
        size = start
        fixed = False
        move = camera
    action = desc[:160]
    return {
        "shotSizeRoute": route,
        "characterAction": ([{"startSec": 0, "endSec": duration, "text": action}]
                            if action else []),
        "lightingAndAtmosphere": {"base": "", "events": []},
        "audioEffects": [],
        "dialogueDelivery": [],
        "cameraPlan": {"cameraMove": move,
                       "phrases": (["全程固定机位，不推不拉", "不切镜", "不换机位"]
                                   if fixed else ["一次连续推进", "不切镜"])},
        "sceneTags": [],
        "staging": staging,
        "eyeline": eyeline,
        "fixedShotSize": fixed,
        "warnings": ["legacy"],
    }


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------

def _fmt_sec(v: int) -> str:
    return f"{int(v)}秒"


def render_first_frame_parts(normalized: dict, asset_names: dict | None = None) -> dict:
    """首帧只取：首景别 + 首段静态动作 + 光线 base；不含未来变化。

    W123：同时输出开始时（第 0 秒）的站位与视线，不写未来转头动作。
    """
    route = normalized.get("shotSizeRoute") or []
    size = str(route[0].get("shotSize") or "") if route else ""
    action = ""
    for beat in normalized.get("characterAction") or []:
        if int(beat.get("startSec") or 0) == 0:
            action = str(beat.get("text") or "").split("；")[0][:80]
            break
    lighting = str((normalized.get("lightingAndAtmosphere") or {}).get("base") or "")
    blocking = render_blocking_parts(
        normalized.get("staging") or {}, normalized.get("eyeline") or {}, asset_names,
    )
    return {"shot_size": size, "action": action, "lighting": lighting,
            "staging": blocking["staging"], "eyeline": blocking["eyeline"]}


def _dialogue_timeline(lines: list[dict], duration_sec: int) -> list[dict]:
    usable = [x for x in lines if str(x.get("text") or "").strip()]
    if not usable:
        return []
    weights = [max(1, len(_QUOTE_STRIP_RE.sub("", x.get("text") or ""))) for x in usable]
    total = sum(weights)
    out: list[dict] = []
    acc = 0.0
    for line, w in zip(usable, weights):
        start = int(round(acc * duration_sec / total))
        acc += w
        end = int(round(acc * duration_sec / total))
        out.append({"startSec": start, "endSec": max(start + 1, end),
                    "text": str(line.get("text") or "")[:60],
                    "speaker_asset_id": int(line.get("speaker_asset_id") or 0)})
    return out


def render_video_parts(normalized: dict, db_lines: list[dict] | None,
                       duration_sec: int, asset_names: dict | None = None) -> dict:
    route = normalized.get("shotSizeRoute") or []
    route_text = " → ".join(
        f"{_fmt_sec(r['startSec'])}–{_fmt_sec(r['endSec'])}{r['shotSize']}"
        f"（{r.get('purpose') or '叙事'}）" for r in route
    )
    plan = normalized.get("cameraPlan") or {}
    actions = "；".join(
        f"{_fmt_sec(b['startSec'])}–{_fmt_sec(b['endSec'])}：{b['text']}"
        for b in normalized.get("characterAction") or []
    )
    light = normalized.get("lightingAndAtmosphere") or {}
    light_text = str(light.get("base") or "")
    if light.get("events"):
        ev = light["events"][0]
        light_text += f"；{_fmt_sec(ev['startSec'])} 后{ev['text']}"
    dialogue = "；".join(
        f"{_fmt_sec(x['startSec'])}–{_fmt_sec(x['endSec'])}「{x['text']}」"
        for x in _dialogue_timeline(_as_lines(db_lines), duration_sec)
    )
    blocking = render_blocking_parts(
        normalized.get("staging") or {}, normalized.get("eyeline") or {}, asset_names,
    )
    return {
        "shot_size_route": route_text,
        "camera_move": str(plan.get("cameraMove") or "static"),
        "camera_phrases": "、".join(plan.get("phrases") or []),
        "character_action": actions,
        "dialogue_timeline": dialogue,
        "lighting": light_text,
        "staging": blocking["staging"],
        "eyeline": blocking["eyeline"],
    }


# ---------------------------------------------------------------------------
# LibTV GVLM / CVLM 调用封装
# ---------------------------------------------------------------------------

def _request_hash(prompt: str, model: str) -> str:
    raw = f"{prompt}|{model}|{PROMPT_VERSION}|{SCHEMA_VERSION}"
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_director_prompt(
    project: Any, episode_idx: int, title: str, scenes: list[Any], shots: list[Any],
    character_names: dict[int, str] | None = None,
) -> str:
    """整集一次导演增强 prompt：要求每行 plotDescription 带「场号X-Y｜」前缀。

    W123：每行新增 staging/eyeline，并给出该镜真实资产 id 与 speaker id——
    GVLM 无法凭空知道 id，必须显式附上，否则站位字段填不出可校验的值。
    """
    def _lines_of(m) -> list:
        return list(getattr(m, "lines", None) or [])

    names = {}
    for aid, name in (character_names or {}).items():
        try:
            names[int(aid)] = str(name)
        except (TypeError, ValueError):
            continue

    blocks: list[str] = []
    for block in scenes:
        no = str(getattr(block, "scene_no", "") or "")
        members = [s for s in shots if str(getattr(s, "scene_no", "") or "") == no]
        dur = sum(int(getattr(m, "duration_sec", 5) or 5) for m in members)
        contents = str(getattr(block, "content", "") or "")
        detail_lines = []
        for m in members:
            aids = [int(x) for x in (getattr(m, "asset_ids", None) or [])]
            speakers = sorted({
                int(getattr(ln, "speaker_asset_id", 0) or 0)
                for ln in _lines_of(m) if not isinstance(ln, dict)
            } | {
                int(ln.get("speaker_asset_id") or 0)
                for ln in _lines_of(m) if isinstance(ln, dict)
            })
            detail_lines.append(
                f"  镜{int(getattr(m, 'idx', 0) or 0)}｜"
                f"{int(getattr(m, 'duration_sec', 5) or 5)}秒｜"
                f"{getattr(m, 'camera_move', 'static')}｜"
                f"{getattr(m, 'emotion', 'calm')}｜"
                f"画面资产id={aids}｜非零speaker={[x for x in speakers if x > 0]}｜"
                f"角色名="
                f"{ {aid: names.get(aid, '') for aid in aids if aid in names} or '（未知）'}｜"
                f"{str(getattr(m, 'scene_desc', '') or '')[:120]}"
            )
        detail = "\n".join(detail_lines)
        lines: list[str] = []
        for m in members:
            for ln in _lines_of(m):
                text = ln.get("text") if isinstance(ln, dict) else getattr(ln, "text", "")
                if text:
                    lines.append(str(text))
        blocks.append(
            f"场号 {no}｜时长 {dur} 秒｜场景正文：{contents}\n现有短镜：\n{detail}\n"
            f"权威台词：{'；'.join(lines) if lines else '（无）'}"
        )
    return f"""你是漫剧分镜导演。为《{project.title or ''}》第 {episode_idx} 集
《{title or ''}》做整集镜头语言设计（共 {len(scenes)} 场）。

输出要求（每行一个短镜，宁可少而准）：
- 每行 plotDescription 必须以「场号X-Y｜」开头（X-Y 用我给的场号），否则该行作废；
- 字段：shotSize（特写/近景/中景/全景/远景）、durationSeconds、plotDescription、
  characterAction、emotion、lightingAndAtmosphere、audioEffects、dialogue、
  staging、eyeline（后两项见下方站位规则）。
- 同场最终是一镜到底：不得写跳切、反打、换机位；短镜只是导演构思。
- 同场只给一条景别路线；允许全程固定中景/近景。需要建立空间的场（如金銮殿大全景开场）
  可以给「全景→中景→近景」的连续推近；单角色台词/微表情场（如皇帝端坐）
  必须全程固定中景、不推镜，哪怕你想先给全景建立也不采用。
- 同场光线方向/色温不变；音效每场最多一个持续底 + 一个事件。
- 每场 2–4 个短镜；18 秒场最多 2 个主动作节拍，动作要合并，不要逐句罗列。
- dialogue 只作台词语气参考，不得改写我给的权威台词。

站位与视线规则（staging / eyeline，硬约束）：
- 双人/多人对话必须给对视目标：禁止角色无对象地面向观众念台词。
- 同机位允许过肩、肩背前景、三分之四侧身；不允许以「禁止反打」为由并排正脸摆拍。
- 只保留焦点一张清晰人脸，其他角色用虚化肩背/画外声音；不得为每人轮流出正脸。
- 说话焦点保持 20–45° 侧身，不能背对镜头，口部无遮挡；严禁直视镜头。
- 单人独白看向道具/动作目标/画外点，不默认看观众；纯旁白不要求人物口型。
- staging/eyeline 只能写「画面资产id」「非零speaker」里已有的真实 id，不能新增对话角色。
- staging 结构（枚举必须用英文小写原值）：
  {{"mode": "over_shoulder|side_profile|single|action|narration",
   "focusAssetId": <资产id>, "participants": [
     {{"assetId": <资产id>, "screenPosition": "left_foreground|right_foreground|
       left_middle|right_middle|center_middle|background|offscreen_left|offscreen_right",
      "bodyFacing": "left|right|camera|away|action_target",
      "visibility": "single_clear_face|shoulder_back_blurred|background_silhouette|offscreen|full_body_action"}}],
   "continuity": "keep_relative_positions"}}
- eyeline 结构：
  {{"mode": "partner|object|offscreen|action|narration", "fromAssetId": <资产id>,
   "toAssetId": <对话对象资产id或null>, "direction": "screen_left|screen_right|action_target|
   offscreen_left|offscreen_right|none", "faceTurnDegrees": <20–45的整数>,
   "allowedRangeDegrees": [20, 45], "cameraContact": "forbidden",
   "mouthVisibility": "unobstructed|not_required"}}
- 对话双方不在同一个空间时（如隔空传音、两地在同一场里交叉呈现），
  staging.mode 必须写 single，对方只能 visibility=offscreen 以画外声音参与，
  绝不能写同框过肩或给第二张正脸。
- 每行只描述本短镜开始时的站位/视线，不要写未来转头；同场各行的左右关系保持一致。

{chr(10).join(blocks)}
"""


async def _call_script_node(model: str, prompt: str, drama_id: str) -> dict:
    from ...ai.providers.libtv_cli import (
        ensure_project_uuid, new_node_name, run_libtv,
    )

    project_uuid = await ensure_project_uuid(drama_id)
    name = new_node_name("ab_lang", drama_id, model.replace(" ", "")[:8])
    timeout = float(getattr(settings, "DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS", 180) or 180)
    await run_libtv(
        ["node", "create", name, "-t", "script", "-p", project_uuid,
         "-s", f"model={model}", "--prompt", prompt, "--run"],
        timeout=timeout,
    )
    out = await run_libtv(["node", name, "-p", project_uuid], timeout=90)
    data = json.loads(out)
    payload = data.get("data") or {}
    rows = payload.get("rows")
    task = payload.get("taskInfo") or {}
    return {
        "rows": rows if isinstance(rows, list) else [],
        "task_id": str(task.get("taskId") or ""),
        "credits": task.get("credits"),
        "node_name": name,
    }


async def _cached_director(episode_id: str | None, request_hash: str) -> dict | None:
    if not episode_id:
        return None
    try:
        from sqlalchemy import select

        from ...db.models import DramaShot
        from ...db.session import get_session_factory

        async with get_session_factory()() as s:
            rows = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == episode_id)
            )).scalars().all()
        cache: dict[str, dict] = {}
        for row in rows:
            try:
                payload = json.loads(row.shot_language_json or "{}")
            except (ValueError, TypeError):
                continue
            if payload.get("requestHash") != request_hash:
                continue
            scene_no = str(row.scene_no or "")
            normalized = payload.get("normalized")
            if scene_no and isinstance(normalized, dict):
                cache[scene_no] = normalized
        return cache or None
    except Exception:  # noqa: BLE001
        return None


async def enhance_episode(
    project: Any, episode_id: str | None, episode_idx: int, title: str,
    scenes: list[Any], shots: list[Any], character_ids: set[int] | None = None,
    character_names: dict[int, str] | None = None,
) -> dict:
    """整集一次 GVLM；畸形时一次 CVLM 修复；任何失败返回 {}（调用方走 legacy）。

    `character_ids` 来自项目资产表（kind='character'），用于把 staging/eyeline 的
    资产 id 校验成真实角色；缺省时退化为只用 speaker 判断。
    """
    if not bool(getattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)):
        return {}
    prompt = build_director_prompt(
        project, episode_idx, title, scenes, shots, character_names=character_names)
    model = str(getattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL)
    req_hash = _request_hash(prompt, model)
    cached = await _cached_director(episode_id, req_hash)
    if cached:
        logger.info("[drama] 镜头语言命中缓存 episode=%s", (episode_id or "")[:8])
        return {
            s: {"normalized": n, "rows": [], "source": {
                "provider": "libtv", "model": model, "status": "cached",
                "elapsedMs": 0, "credits": None, "fallbackReason": "",
            }, "requestHash": req_hash}
            for s, n in cached.items()
        }

    import time

    started = time.monotonic()
    source = {"provider": "libtv", "model": model, "status": "fallback",
              "elapsedMs": 0, "credits": None, "fallbackReason": ""}
    try:
        first = await _call_script_node(model, prompt, project.id)
        raw_rows = list(first["rows"] or [])
        norm = normalize_libtv_rows(first["rows"])
        valid_scenes = set(norm["scenes"])
        wanted = {str(getattr(b, "scene_no", "") or "") for b in scenes}
        if not norm["scenes"] or len(valid_scenes & wanted) < max(1, len(wanted) // 2):
            repair_model = str(getattr(
                settings, "DRAMA_SHOT_LANGUAGE_REPAIR_MODEL", REPAIR_MODEL))
            repair_prompt = (
                "下面是一张分镜表 JSON。请只修复格式，不改剧情：每一行必须包含 "
                "plotDescription（以「场号X-Y｜」开头）、shotSize、durationSeconds、"
                "characterAction、lightingAndAtmosphere、audioEffects、emotion、"
                "staging、eyeline（站位/视线；保留原有映射，缺失时补空对象 {}）。"
                f"\n原始数据：\n{json.dumps(first['rows'], ensure_ascii=False)[:12000]}"
            )
            repaired = await _call_script_node(repair_model, repair_prompt, project.id)
            norm = normalize_libtv_rows(repaired["rows"])
            raw_rows.extend(repaired["rows"] or [])
            source["repairModel"] = repair_model
            valid_scenes = set(norm["scenes"])

        by_scene: dict[str, list] = norm["scenes"]
        if not by_scene:
            source["elapsedMs"] = int((time.monotonic() - started) * 1000)
            source["fallbackReason"] = "GVLM/CVLM 均未返回可用场行"
            logger.warning("[drama] 镜头语言无可用场，降级主剧本")
            return {}
        result: dict[str, dict] = {}
        for block in scenes:
            no = str(getattr(block, "scene_no", "") or "")
            rows = by_scene.get(no) or []
            members = [s for s in shots if str(getattr(s, "scene_no", "") or "") == no]
            dur = sum(int(getattr(m, "duration_sec", 5) or 5) for m in members)
            lines = [ln for m in members for ln in (getattr(m, "lines", None) or [])]
            camera = next(
                (str(getattr(m, "camera_move", "static") or "static") for m in members
                 if str(getattr(m, "camera_move", "static") or "static") != "static"),
                "static",
            )
            scene_chars = [
                int(aid) for m in members
                for aid in (getattr(m, "asset_ids", None) or [])
                if int(aid) in (character_ids or set())
            ]
            scene_chars = list(dict.fromkeys(scene_chars))
            if rows:
                normalized = compile_scene_language(
                    scene_no=no, rows=rows, db_lines=lines, duration_sec=max(1, dur),
                    camera_hint=camera,
                    scene_desc=str(getattr(block, "content", "") or ""),
                    character_ids=scene_chars,
                )
            else:
                normalized = build_legacy_language({
                    "scene_desc": str(getattr(block, "content", "") or ""),
                    "camera_move": camera, "duration_sec": dur, "lines": lines,
                }, character_ids=scene_chars)
            scene_raw = [
                r for r in raw_rows if isinstance(r, dict) and _scene_no_of(r) == no
            ]
            result[no] = {
                "normalized": normalized,
                "rows": rows,
                "raw": scene_raw or [r for r in raw_rows if isinstance(r, dict)],
                "source": dict(source),
                "requestHash": req_hash,
                "warnings": norm["warnings"],
            }
        source["status"] = "success" if result and all(
            v["rows"] for v in result.values()
        ) else "partial"
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        source["credits"] = first.get("credits")
        for entry in result.values():
            entry["source"] = dict(source)
        logger.info("[drama] 镜头语言完成 episode=%s status=%s scenes=%d",
                    (episode_id or "")[:8], source["status"], len(result))
        return result
    except Exception as e:  # noqa: BLE001  导演增强永不阻断剧本
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        source["fallbackReason"] = f"{type(e).__name__}: {e}"[:300]
        logger.warning("[drama] 镜头语言失败，降级使用主剧本: %s: %s",
                       type(e).__name__, e)
        return {}

# ---------------------------------------------------------------------------
# 拆段切片：同场 35s→30s+5s 时，每段只保留自己时间窗口内的动作/锚点
# ---------------------------------------------------------------------------

def _overlap(item: dict, start: int, end: int) -> tuple[int, int] | None:
    a = max(int(item.get("startSec") or 0), start)
    b = min(int(item.get("endSec") or 0), end)
    if b <= a:
        return None
    return a - start, b - start


def slice_language(
    normalized: dict, start: int, end: int, *,
    line_offset: int = 0, part_line_count: int | None = None,
    is_first_part: bool = True,
) -> dict:
    """把整场编译结果裁到 [start,end) 窗口，时间锚点重基到段内。

    拆段后每段只保留窗口内的景别/动作/音效；窗口内没有动作时，非首段写
    「延续前段动作」，避免把整场动作复制到 5 秒段里。
    """
    start = max(0, int(start))
    end = max(start + 1, int(end))
    duration = end - start
    out = {k: v for k, v in normalized.items() if k not in (
        "shotSizeRoute", "characterAction", "audioEffects",
        "lightingAndAtmosphere", "dialogueDelivery",
    )}
    # W123：同场拆段不得改变左右位置和朝向，原样保留（深拷贝避免共享引用）
    for key in _BLOCKING_KEYS:
        if isinstance(normalized.get(key), dict):
            out[key] = json.loads(json.dumps(normalized[key], ensure_ascii=False))

    route: list[dict] = []
    for seg in normalized.get("shotSizeRoute") or []:
        win = _overlap(seg, start, end)
        if win is None:
            continue
        route.append({
            "startSec": win[0], "endSec": win[1],
            "shotSize": seg.get("shotSize") or "中景",
            "purpose": seg.get("purpose") or "",
        })
    if not route:
        # 窗口落在原路线之外：取离窗口最近的景别，固定成本段
        segs = normalized.get("shotSizeRoute") or []
        nearest = segs[-1] if segs else {}
        route = [{"startSec": 0, "endSec": duration,
                  "shotSize": nearest.get("shotSize") or "中景",
                  "purpose": "延续前段景别"}]
    if route[0]["startSec"] > 0:
        route[0]["startSec"] = 0
    route[-1]["endSec"] = duration
    out["shotSizeRoute"] = route

    actions: list[dict] = []
    for beat in normalized.get("characterAction") or []:
        win = _overlap(beat, start, end)
        if win is None:
            continue
        actions.append({"startSec": win[0], "endSec": win[1],
                        "text": str(beat.get("text") or "")})
    if not actions and not is_first_part:
        actions = [{"startSec": 0, "endSec": duration, "text": "延续前段动作"}]
    out["characterAction"] = actions

    audio: list[dict] = []
    for cue in normalized.get("audioEffects") or []:
        win = _overlap(cue, start, end)
        if win is None:
            continue
        audio.append({"startSec": win[0], "endSec": win[1],
                      "text": str(cue.get("text") or "")})
    out["audioEffects"] = audio

    light = dict(normalized.get("lightingAndAtmosphere") or {"base": "", "events": []})
    events: list[dict] = []
    for ev in light.get("events") or []:
        win = _overlap(ev, start, end)
        if win is None:
            continue
        events.append({"startSec": win[0], "endSec": win[1],
                       "text": str(ev.get("text") or "")})
    light["events"] = events
    out["lightingAndAtmosphere"] = light

    delivery: list[dict] = []
    limit = (line_offset + (part_line_count or 0)) if part_line_count is not None else None
    for item in normalized.get("dialogueDelivery") or []:
        idx = int(item.get("lineIndex") or 0)
        if idx < line_offset or (limit is not None and idx >= limit):
            continue
        delivery.append({"lineIndex": idx - line_offset,
                         "note": str(item.get("note") or "")})
    out["dialogueDelivery"] = delivery
    out["warnings"] = list(normalized.get("warnings") or []) + (
        ["sliced"] if start > 0 else []
    )
    return out

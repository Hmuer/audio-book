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

from pydantic import BaseModel, ConfigDict, Field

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
# w229-sixline-1：分镜图 prompt 换成六句模板（图号分工/场景锁定/景别锚点/可见体征），
# 模板变了就必须让旧导演缓存失效，否则新旧 prompt 混用难以归因。
PROMPT_VERSION = "w229-sixline-1"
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
    "offscreen_left", "offscreen_right", "none", "camera",
)
CAMERA_PERSPECTIVES = ("observer", "character_pov", "audience")
CAMERA_CONTACTS = ("forbidden", "intent_pov", "intent_fourth_wall", "hitl_override")
CONTACT_SOURCES = ("generated", "hitl")
#: 禁止镜头接触时说话焦点允许的面部转角
FACE_TURN_RANGE = (20, 45)
DEFAULT_FACE_TURN = 35
#: 允许镜头接触（POV / 第四墙 / 人工保留）时允许的面部转角
CONTACT_RANGE = (0, 15)
DEFAULT_CONTACT_DEGREES = 10
_BLOCKING_KEYS = ("staging", "eyeline")
#: 单清晰脸 + 防克隆的最终护栏（防的是模型复制人物，不是审美选择）
_ANTI_CLONE_SHOT = (
    "严禁同一人物复制出现（同框重复、镜像复制、多胞胎式重复、"
    "画面里出现两个一模一样的角色）"
)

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
    "offscreen_right": "画外右侧", "offscreen_left": "画外左侧",
    "camera": "镜头", "none": "",
}

#: 安全构图池（§4.1）：缺省/跨场去重模板，不是每镜轮盘。
#: side = 焦点所在侧；同场拆段必须继承同一模板，绝不左右交换。
COMPOSITION_TEMPLATES: dict[str, dict] = {
    "right_ots_left": {
        "mode": "over_shoulder", "side": "right",
        "focus": ("right_middle", "left"),
        "partner": ("left_foreground", "right", "shoulder_back_blurred"),
    },
    "left_ots_right": {
        "mode": "over_shoulder", "side": "left",
        "focus": ("left_middle", "right"),
        "partner": ("right_foreground", "left", "shoulder_back_blurred"),
    },
    "right_profile_left": {
        "mode": "side_profile", "side": "right",
        "focus": ("right_middle", "left"),
        "partner": ("offscreen_left", "right", "offscreen"),
    },
    "left_profile_right": {
        "mode": "side_profile", "side": "left",
        "focus": ("left_middle", "right"),
        "partner": ("offscreen_right", "left", "offscreen"),
    },
    "right_deep_partner": {
        "mode": "over_shoulder", "side": "right",
        "focus": ("right_foreground", "left"),
        "partner": ("left_middle", "right", "background_silhouette"),
    },
    "left_deep_partner": {
        "mode": "over_shoulder", "side": "left",
        "focus": ("left_foreground", "right"),
        "partner": ("right_middle", "left", "background_silhouette"),
    },
}
_OPPOSITE_TEMPLATE = {
    "right_ots_left": "left_ots_right", "left_ots_right": "right_ots_left",
    "right_profile_left": "left_profile_right", "left_profile_right": "right_profile_left",
    "right_deep_partner": "left_deep_partner", "left_deep_partner": "right_deep_partner",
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


def _append_warn(warnings: list | None, text: str) -> None:
    if isinstance(warnings, list) and text and text not in warnings:
        warnings.append(text)


_NARRATION_QUOTE_CHARS = "“”‘’「」『』\"'＂"
_NEUTRAL_PUNCT_RE = re.compile(r"[，,]{2,}")


def neutralize_prompt_scene_desc(text: str | None) -> str:
    """把拼进视频 prompt 的 scene_desc **副本**洗成中性叙述（改库不改原文）。

    间接引语（「冷柜里传来一句：'帮帮忙'」）会诱导视频模型把描述文字当台词念。
    这里去掉中英文引号、把冒号改成逗号；数据库里的原始 scene_desc 保持不变。
    """
    raw = str(text or "")
    if not raw:
        return ""
    out = raw
    for ch in _NARRATION_QUOTE_CHARS:
        out = out.replace(ch, "")
    out = out.replace("：", "，").replace(":", "，")
    out = _NEUTRAL_PUNCT_RE.sub("，", out)
    return re.sub(r"\s+", " ", out).strip()


def _capability_block(capability, meta: dict | None, action_limit: int | None) -> dict:
    """`shot_language_json.capability` 产物元数据（profileId/provider/model/ruleHits）。"""
    from .model_capabilities import CONSERVATIVE_V1, PROFILE_VERSION

    profile = capability or CONSERVATIVE_V1
    meta = meta if isinstance(meta, dict) else {}
    return {
        "profileId": profile.profile_id,
        "provider": str(meta.get("provider") or profile.provider),
        "model": str(meta.get("model") or ""),
        "version": PROFILE_VERSION,
        "ruleHits": profile.rule_hits(action_limit=action_limit),
    }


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


def _only_one_clear_face(participants: list[dict], focus: int | None,
                         max_clear_faces: int = 1) -> list[dict]:
    """单清晰脸防复制：按 Profile 上限保留；焦点优先，其余降为远景剪影。"""
    limit = max(1, int(max_clear_faces or 1))
    fixed: list[dict] = []
    clear_taken = 0
    for item in participants:
        if item.get("visibility") == "single_clear_face":
            if clear_taken >= limit or (focus is not None
                                        and item.get("assetId") != focus):
                item = dict(item)
                item["visibility"] = "background_silhouette"
            else:
                clear_taken += 1
        fixed.append(item)
    return fixed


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


def _template_staging(
    template_key: str, *, focus: int, partner_id: int | None,
    character_ids: list[int], speaker_ids: list[int],
    max_clear_faces: int = 1,
) -> dict:
    """按安全构图池模板生成 staging（同场拆段共用同一份）。"""
    tpl = COMPOSITION_TEMPLATES[template_key]
    fpos, ffacing = tpl["focus"]
    participants = [_participant(focus, fpos, ffacing, "single_clear_face")]
    if partner_id is not None:
        ppos, pfacing, pvis = tpl["partner"]
        participants.append(_participant(partner_id, ppos, pfacing, pvis))
    for aid in character_ids:
        if aid in (focus, partner_id):
            continue
        participants.append(_participant(aid, "background", "action_target",
                                         "background_silhouette"))
    participants = _only_one_clear_face(participants, focus, max_clear_faces)
    return {"mode": tpl["mode"], "focusAssetId": focus,
            "participants": participants, "continuity": "keep_relative_positions"}


def _template_key_of(staging: dict) -> str | None:
    """识别 staging 属于哪个安全构图池模板（用于跨场去重/轴线继承）。"""
    if not isinstance(staging, dict):
        return None
    focus = _int_or_none(staging.get("focusAssetId"))
    participants = staging.get("participants") or []
    focus_part = next(
        (p for p in participants if _int_or_none(p.get("assetId")) == focus), None)
    if focus_part is None:
        return None
    partner = _partner_of(staging)
    for key, tpl in COMPOSITION_TEMPLATES.items():
        if staging.get("mode") != tpl["mode"]:
            continue
        if (focus_part.get("screenPosition"), focus_part.get("bodyFacing")) != tpl["focus"]:
            continue
        if partner is None:
            if tpl["partner"][2] == "offscreen":
                continue
        else:
            ppos, pfacing, pvis = tpl["partner"]
            if (partner.get("screenPosition"), partner.get("bodyFacing"),
                    partner.get("visibility")) != (ppos, pfacing, pvis):
                continue
        return key
    return None


def composition_key(staging: dict, eyeline: dict) -> str:
    """§4.4 的 compositionKey（字符串化，便于统计与去重）。"""
    st = staging or {}
    ey = eyeline or {}
    focus = _int_or_none(st.get("focusAssetId"))
    focus_part = next(
        (p for p in st.get("participants") or []
         if _int_or_none(p.get("assetId")) == focus), None)
    partner = _partner_of(st)
    parts = [
        str(st.get("mode") or ""),
        str((focus_part or {}).get("screenPosition") or ""),
        str((focus_part or {}).get("bodyFacing") or ""),
        str((partner or {}).get("screenPosition") or "none"),
        str(ey.get("mode") or ""),
        str(ey.get("cameraContact") or "forbidden"),
    ]
    return "|".join(parts)


def _history_run(history: list[dict] | None, key: str,
                 scene_asset_id: int | None, character_ids: list[int]) -> int:
    """从末尾数连续相同 compositionKey 的场次数（只认同项目同空间同角色组）。"""
    run = 0
    chars = list(character_ids)
    for item in reversed(history or []):
        if not isinstance(item, dict):
            break
        if int(item.get("scene_asset_id") or 0) != int(scene_asset_id or 0):
            break
        if list(item.get("character_ids") or []) != chars:
            break
        if str(item.get("compositionKey") or "") != key:
            break
        run += 1
    return run


def _history_template(history: list[dict] | None, scene_asset_id: int | None,
                      character_ids: list[int]) -> str | None:
    """沿用同一空间上一场已建立的轴线（返回模板 key）。"""
    chars = list(character_ids)
    for item in reversed(history or []):
        if not isinstance(item, dict):
            continue
        if int(item.get("scene_asset_id") or 0) != int(scene_asset_id or 0):
            continue
        if list(item.get("character_ids") or []) != chars:
            continue
        key = str(item.get("templateKey") or "")
        if key in COMPOSITION_TEMPLATES:
            return key
    return None


# ---------------------------------------------------------------------------
# 镜头接触（cameraContact）解析：先弄清意图，再决定是否允许焦点朝镜头
# ---------------------------------------------------------------------------

def _read_contact_intent(
    raw_eyeline, *, focus_id: int | None, valid_ids: set[int],
    warnings: list | None = None,
) -> dict:
    """返回 {contact, perspective, source, toAssetId, allowed}。

    优先级：HITL(hitl_override + contactSource=hitl) > 结构完整的 intent_pov /
    intent_fourth_wall > 显式 forbidden > 由目标与视角推导 > 默认 forbidden。
    LLM/GVLM 伪造 hitl_override（没有 hitl 来源）不获特权，按普通输入重新推导。
    """
    raw = raw_eyeline if isinstance(raw_eyeline, dict) else {}
    contact = str(raw.get("cameraContact") or "")
    source = str(raw.get("contactSource") or "generated")
    if source not in CONTACT_SOURCES:
        source = "generated"
    perspective = str(raw.get("cameraPerspective") or "")
    if perspective not in CAMERA_PERSPECTIVES:
        perspective = ""
    to_id = _int_or_none(raw.get("toAssetId"))
    focus = _int_or_none(focus_id)
    result = {"contact": "forbidden", "perspective": perspective or "observer",
              "source": "generated", "toAssetId": None, "allowed": False}

    def _valid_target(aid: int | None) -> bool:
        if aid is None or aid == focus:
            return False
        return (not valid_ids) or aid in valid_ids

    if contact == "hitl_override":
        if source != "hitl":
            _append_warn(warnings, "hitl_override_without_source_ignored")
            contact = ""
        else:
            if perspective == "character_pov" and not _valid_target(to_id):
                # HITL 改对象后目标失效：保留人工接触决定，降为 audience 表达
                _append_warn(warnings, "hitl_pov_target_invalid_kept_contact")
                perspective = "audience"
                to_id = None
            elif perspective in ("observer", "audience"):
                to_id = None
            else:
                perspective = "observer"
                to_id = None
            result.update({"contact": "hitl_override", "perspective": perspective,
                           "source": "hitl", "toAssetId": to_id, "allowed": True})
            return result
    if contact == "intent_pov":
        if perspective == "character_pov" and _valid_target(to_id):
            result.update({"contact": "intent_pov", "perspective": "character_pov",
                           "source": "generated", "toAssetId": to_id, "allowed": True})
            return result
        _append_warn(warnings, "intent_pov_invalid_downgraded")
        return result
    if contact == "intent_fourth_wall":
        if perspective == "audience":
            result.update({"contact": "intent_fourth_wall", "perspective": "audience",
                           "source": "generated", "toAssetId": None, "allowed": True})
            return result
        _append_warn(warnings, "intent_fourth_wall_invalid_downgraded")
        return result
    if contact == "forbidden":
        return result
    # 未显式给 contact：由目标与视角推导
    if perspective == "character_pov" and _valid_target(to_id):
        result.update({"contact": "intent_pov", "perspective": "character_pov",
                       "source": "generated", "toAssetId": to_id, "allowed": True})
        return result
    if perspective == "audience":
        result.update({"contact": "intent_fourth_wall", "perspective": "audience",
                       "source": "generated", "toAssetId": None, "allowed": True})
        return result
    if str(raw.get("direction") or "") == "camera":
        _append_warn(warnings, "camera_direction_without_contact")
    return result


def _camera_staging(scene_type: str, focus: int | None,
                    character_ids: list[int], *, exclude=()) -> dict:
    """允许镜头接触时的构图：焦点正视镜头，对象不在画面内（POV/第四墙）。"""
    skip = {int(x) for x in (exclude or ())}
    participants: list[dict] = []
    if focus is not None:
        participants.append(_participant(focus, "center_middle", "camera",
                                         "single_clear_face"))
    for aid in character_ids:
        if aid == focus or aid in skip:
            continue
        participants.append(_participant(aid, "background", "action_target",
                                         "background_silhouette"))
    if scene_type == "dialogue" and len(character_ids) <= 1:
        mode = "single"
    elif scene_type == "action":
        mode = "action"
    else:
        mode = "single"
    return {"mode": mode, "focusAssetId": focus,
            "participants": participants, "continuity": "keep_relative_positions"}


def compile_staging(
    scene_type: str, focus_id=None, character_ids=None, speaker_ids=None,
    existing: dict | None = None, *, allow_camera_contact: bool = False,
    max_clear_faces: int = 1,
) -> dict:
    """默认站位 + 用户/HITL/GVLM 合法字段逐项覆盖（非法字段降级，不丢整场）。"""
    default = default_staging(scene_type, focus_id, character_ids, speaker_ids)
    raw = existing if isinstance(existing, dict) else None
    if not raw:
        out = dict(default)
        out["participants"] = _only_one_clear_face(
            default["participants"], default.get("focusAssetId"), max_clear_faces)
        return out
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
    # 焦点必须在画面内且是清晰脸（HITL 改焦点时补一条焦点参与者）
    if focus is not None:
        by_id = {p["assetId"]: p for p in out["participants"]}
        if focus not in by_id:
            pos, face = ("right_middle", "left") if scene_type == "dialogue" \
                else ("center_middle", "action_target")
            if allow_camera_contact:
                pos, face = "center_middle", "camera"
            out["participants"].insert(
                0, _participant(focus, pos, face, "single_clear_face"))
        else:
            by_id[focus] = dict(by_id[focus])
            by_id[focus]["visibility"] = "single_clear_face"
            out["participants"] = [
                by_id[p["assetId"]] if p["assetId"] == focus else p
                for p in out["participants"]
            ]
    out["participants"] = _only_one_clear_face(
        out["participants"], focus, max_clear_faces)
    if focus is not None and not allow_camera_contact:
        # 生成器默认不得给焦点正对镜头；只有允许镜头接触时才保留 camera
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


def default_eyeline(scene_type: str, staging: dict) -> dict:
    """默认视线：说话焦点 20–45° 侧身看对象，绝不直视镜头（observer/forbidden）。"""
    staging = staging or {}
    focus = _int_or_none(staging.get("focusAssetId"))
    partner = _partner_of(staging) if scene_type == "dialogue" else None
    base = {
        "mode": "partner" if partner is not None else "offscreen",
        "fromAssetId": focus, "toAssetId": None,
        "direction": "screen_left",
        "faceTurnDegrees": DEFAULT_FACE_TURN,
        "allowedRangeDegrees": list(FACE_TURN_RANGE),
        "cameraPerspective": "observer",
        "cameraContact": "forbidden",
        "contactSource": "generated",
        "mouthVisibility": "unobstructed",
    }
    if scene_type == "dialogue":
        if partner is not None:
            base.update({
                "toAssetId": _int_or_none(partner.get("assetId")),
                "direction": _direction_to(str(partner.get("screenPosition") or "")),
            })
            return base
        base.update({"mode": "offscreen", "direction": "offscreen_left"})
        return base
    if scene_type == "monologue":
        base.update({"mode": "object", "direction": "action_target"})
        return base
    if scene_type == "action":
        return {
            "mode": "action", "fromAssetId": focus, "toAssetId": None,
            "direction": "action_target", "faceTurnDegrees": None,
            "allowedRangeDegrees": None,
            "cameraPerspective": "observer", "cameraContact": "forbidden",
            "contactSource": "generated", "mouthVisibility": "not_required",
        }
    return {
        "mode": "narration", "fromAssetId": focus, "toAssetId": None,
        "direction": "none", "faceTurnDegrees": None, "allowedRangeDegrees": None,
        "cameraPerspective": "observer", "cameraContact": "forbidden",
        "contactSource": "generated", "mouthVisibility": "not_required",
    }


def _contact_eyeline(
    default: dict, intent: dict, *, focus: int | None, valid_ids: set[int],
    warnings: list | None = None, raw: dict | None = None,
) -> dict:
    """把已解析的镜头接触意图渲染成 eyeline 字段（保留合法的 0–15 角度）。"""
    out = dict(default)
    contact = intent.get("contact") or "forbidden"
    if contact == "forbidden":
        return out
    perspective = intent.get("perspective") or "observer"
    raw = raw if isinstance(raw, dict) else {}
    raw_degrees = _int_or_none(raw.get("faceTurnDegrees"))
    degrees = (raw_degrees if raw_degrees is not None
               and CONTACT_RANGE[0] <= raw_degrees <= CONTACT_RANGE[1]
               else DEFAULT_CONTACT_DEGREES)
    out.update({
        "cameraContact": contact,
        "cameraPerspective": perspective,
        "contactSource": intent.get("source") or "generated",
        "direction": "camera",
        "allowedRangeDegrees": list(CONTACT_RANGE),
        "faceTurnDegrees": degrees,
        "mouthVisibility": out.get("mouthVisibility") or "unobstructed",
    })
    if contact == "intent_pov" or (contact == "hitl_override"
                                   and perspective == "character_pov"):
        to_id = intent.get("toAssetId")
        if to_id is None or to_id == focus or (valid_ids and to_id not in valid_ids):
            # 结构不完整的 POV 已在上游降级；这里兜底为 audience 表达
            _append_warn(warnings, "intent_pov_target_missing_audience_fallback")
            out.update({"cameraPerspective": "audience", "toAssetId": None,
                        "mode": "object"})
            if contact == "intent_pov":
                out["cameraContact"] = "forbidden"
                out["direction"] = default.get("direction") or "screen_left"
                out["allowedRangeDegrees"] = default.get("allowedRangeDegrees")
                out["faceTurnDegrees"] = default.get("faceTurnDegrees")
            return out
        out["toAssetId"] = to_id
        out["mode"] = "partner"
    else:
        out["toAssetId"] = None
        out["mode"] = "object"
    return out


def compile_eyeline(
    scene_type: str, staging: dict, existing: dict | None = None,
    character_ids=None, speaker_ids=None, *,
    warnings: list | None = None, contact_intent: dict | None = None,
) -> dict:
    """默认视线 + 合法字段覆盖；先定 contact/range，再校验角度。"""
    default = default_eyeline(scene_type, staging)
    raw = existing if isinstance(existing, dict) else None
    valid_ids = set(_int_list(character_ids)) | {
        x for x in _int_list(speaker_ids) if x > 0}
    focus = _int_or_none((staging or {}).get("focusAssetId"))
    if contact_intent is None:
        contact_intent = _read_contact_intent(
            raw, focus_id=focus, valid_ids=valid_ids, warnings=warnings)
    if not raw:
        return _contact_eyeline(default, contact_intent, focus=focus,
                                valid_ids=valid_ids, warnings=warnings)
    out = dict(default)
    if contact_intent.get("contact") != "forbidden":
        # 允许接触：contact 才是真相，其余字段按 intent 重写
        return _contact_eyeline(out, contact_intent, focus=focus,
                                valid_ids=valid_ids, warnings=warnings, raw=raw)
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
    if raw.get("direction") in EYELINE_DIRECTIONS and raw.get("direction") != "camera":
        out["direction"] = raw["direction"]
    # 禁止接触：口型无遮挡时保持 [20,45]，默认 35°
    if out.get("mouthVisibility") == "unobstructed":
        out["allowedRangeDegrees"] = list(FACE_TURN_RANGE)
        degrees = _int_or_none(raw.get("faceTurnDegrees"))
        if degrees is not None and FACE_TURN_RANGE[0] <= degrees <= FACE_TURN_RANGE[1]:
            out["faceTurnDegrees"] = degrees
        else:
            out["faceTurnDegrees"] = DEFAULT_FACE_TURN
    else:
        out["allowedRangeDegrees"] = None
        out["faceTurnDegrees"] = None
    # partner 必须指向真实存在的对话对象，且方向与站位左右一致
    if out.get("mode") == "partner":
        partner = None
        partner_focus = out.get("fromAssetId")
        for item in (staging or {}).get("participants") or []:
            if item.get("assetId") == partner_focus:
                continue
            if item.get("visibility") in (
                "shoulder_back_blurred", "offscreen", "background_silhouette",
            ):
                partner = item
                break
        expected_to = _int_or_none(partner.get("assetId")) if partner else None
        if expected_to is None or expected_to == partner_focus:
            return default
        if out.get("toAssetId") != expected_to:
            out["toAssetId"] = expected_to
        out["direction"] = _direction_to(str(partner.get("screenPosition") or ""))
    elif out.get("toAssetId") == out.get("fromAssetId"):
        out["toAssetId"] = None
    return out


def _apply_contact_composition(
    staging: dict, eyeline: dict, contact_intent: dict, *, scene_type: str,
    focus: int | None, characters: list[int], preserve_composition: bool,
    staging_provided: bool,
) -> tuple[dict, dict]:
    """允许镜头接触时把构图收敛为「焦点正视镜头、对象不在画面内」。

    唯一例外：HITL 明确提交了完整 staging（preserve_composition + 有 participants）时
    尊重人工构图，只保留 camera facing 的镜头接触表达。
    """
    contact = contact_intent.get("contact")
    if contact == "forbidden":
        return staging, eyeline
    keep_hitl_staging = preserve_composition and staging_provided
    if not keep_hitl_staging:
        # POV 的镜头代表对象本人：该角色在镜头背后，不能作为背景人物入画
        exclude = ()
        if contact_intent.get("perspective") == "character_pov":
            exclude = (contact_intent.get("toAssetId"),)
        staging = _camera_staging(scene_type, focus, characters, exclude=exclude)
    return staging, eyeline


def compile_blocking(
    *, scene_type: str, focus_id=None, character_ids=None, speaker_ids=None,
    staging: dict | None = None, eyeline: dict | None = None,
    capability=None, history: list[dict] | None = None,
    scene_asset_id: int | None = None, preserve_composition: bool = False,
    warnings: list | None = None,
) -> dict:
    """统一入口：一次性编译 staging + eyeline（含 contact、构图池、轴线）。

    返回 {sceneType, focusAssetId, staging, eyeline, compositionKey, axisPreserved}。
    """
    chars = _int_list(character_ids)
    speakers = _int_list(speaker_ids)
    focus = _int_or_none(focus_id) if focus_id is not None else (chars[0] if chars else None)
    valid_ids = set(chars) | {x for x in speakers if x > 0}
    raw_staging = staging if isinstance(staging, dict) else None
    raw_eyeline = eyeline if isinstance(eyeline, dict) else None
    staging_provided = bool(
        raw_staging and isinstance(raw_staging.get("participants"), list)
        and raw_staging.get("participants"))
    max_faces = int(getattr(capability, "max_clear_faces", 1) or 1)

    contact_intent = _read_contact_intent(
        raw_eyeline, focus_id=focus, valid_ids=valid_ids, warnings=warnings)
    allow_contact = contact_intent.get("allowed", False)
    hitl_contact = (contact_intent.get("source") == "hitl")

    compiled_staging = compile_staging(
        scene_type, focus, chars, speakers, existing=raw_staging,
        allow_camera_contact=allow_contact, max_clear_faces=max_faces,
    )

    # ---- 构图池：只处理双人对话；HITL 永不轮换 ----
    axis_preserved = False
    if scene_type == "dialogue" and not hitl_contact and not preserve_composition:
        partner = _partner_of(compiled_staging)
        partner_id = _int_or_none(partner.get("assetId")) if partner else None
        missing = not bool(raw_staging and (raw_staging.get("participants")))
        if missing:
            key = _history_template(history, scene_asset_id, chars)
            if key is not None and partner_id is not None:
                compiled_staging = _template_staging(
                    key, focus=focus, partner_id=partner_id,
                    character_ids=chars, speaker_ids=speakers,
                    max_clear_faces=max_faces)
            elif partner_id is not None:
                compiled_staging = _template_staging(
                    "right_ots_left", focus=focus, partner_id=partner_id,
                    character_ids=chars, speaker_ids=speakers,
                    max_clear_faces=max_faces)
        else:
            current_key = _template_key_of(compiled_staging)
            ey_key = composition_key(compiled_staging, raw_eyeline or {})
            run = _history_run(history, ey_key, scene_asset_id, chars)
            if current_key is not None and run + 1 >= 3 and partner_id is not None:
                opposite = _OPPOSITE_TEMPLATE.get(current_key)
                if opposite is not None:
                    rotated = _template_staging(
                        opposite, focus=focus, partner_id=partner_id,
                        character_ids=chars, speaker_ids=speakers,
                        max_clear_faces=max_faces)
                    # 换模板不得把对象移出画面、不得改变视线目标
                    if _partner_of(rotated) is not None:
                        compiled_staging = rotated
                    else:
                        axis_preserved = True
                else:
                    axis_preserved = True
            elif current_key is None and run + 1 >= 3:
                axis_preserved = True
    if axis_preserved:
        _append_warn(warnings, "axis_preserved")

    compiled_eyeline = compile_eyeline(
        scene_type, compiled_staging, existing=raw_eyeline,
        character_ids=chars, speaker_ids=speakers,
        warnings=warnings, contact_intent=contact_intent,
    )
    compiled_staging, compiled_eyeline = _apply_contact_composition(
        compiled_staging, compiled_eyeline, contact_intent,
        scene_type=scene_type, focus=focus, characters=chars,
        preserve_composition=preserve_composition or hitl_contact,
        staging_provided=staging_provided,
    )
    # 构图变了（POV 等）要按最终 staging 重算一次视线方向/POV 目标
    if contact_intent.get("contact") != "forbidden":
        compiled_eyeline = _contact_eyeline(
            compiled_eyeline, contact_intent, focus=focus,
            valid_ids=valid_ids, warnings=warnings, raw=raw_eyeline)

    errors = validate_blocking(compiled_staging, compiled_eyeline, chars, speakers)
    if errors:
        # 兜底：回落到确定性默认值（HITL 接触意图尽量保留）
        fallback_staging = default_staging(scene_type, focus, chars, speakers)
        fallback_staging["participants"] = _only_one_clear_face(
            fallback_staging["participants"], focus, max_faces)
        fallback_default = default_eyeline(scene_type, fallback_staging)
        fallback_eyeline = _contact_eyeline(
            fallback_default, contact_intent, focus=focus,
            valid_ids=valid_ids, warnings=warnings,
            raw=raw_eyeline) if contact_intent.get(
                "contact") != "forbidden" else fallback_default
        _append_warn(warnings, "blocking_fallback_default")
        compiled_staging, compiled_eyeline = fallback_staging, fallback_eyeline
        if validate_blocking(compiled_staging, compiled_eyeline, chars, speakers):
            compiled_staging = default_staging(scene_type, focus, chars, speakers)
            compiled_eyeline = default_eyeline(scene_type, compiled_staging)

    return {
        "sceneType": scene_type,
        "focusAssetId": focus,
        "staging": compiled_staging,
        "eyeline": compiled_eyeline,
        "compositionKey": composition_key(compiled_staging, compiled_eyeline),
        "axisPreserved": axis_preserved,
    }


def validate_blocking(staging, eyeline, valid_asset_ids=None,
                      valid_speaker_ids=None) -> list[str]:
    """严格校验：staging 结构 + 四种 cameraContact 分支（§2.3 / §7）。"""
    errors: list[str] = []

    def _valid_ids() -> set[int]:
        return set(_int_list(valid_asset_ids)) | {
            x for x in _int_list(valid_speaker_ids) if x > 0}

    valid = _valid_ids()
    if not isinstance(staging, dict):
        return ["staging 必须是对象"]

    eyeline = eyeline if isinstance(eyeline, dict) else {}
    contact = str(eyeline.get("cameraContact") or "")
    if contact and contact not in CAMERA_CONTACTS:
        errors.append(f"eyeline.cameraContact 非法：{contact}")
    allow_contact = contact not in ("", "forbidden")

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
        if aid == focus and item.get("bodyFacing") == "camera" and not allow_contact:
            errors.append("焦点人物不得正面朝镜头（未允许镜头接触）")
    if clear_faces > 1:
        errors.append("画面出现多张清晰人脸（防复制约束被破坏）")
    if focus is not None and seen and focus not in seen:
        errors.append("焦点人物不在 participants 内")

    if not isinstance(eyeline, dict):
        errors.append("eyeline 必须是对象")
        return errors
    if eyeline.get("mode") not in EYELINE_MODES:
        errors.append("eyeline.mode 非法")
    if eyeline.get("contactSource") not in CONTACT_SOURCES:
        errors.append("eyeline.contactSource 非法")
    if eyeline.get("cameraPerspective") not in CAMERA_PERSPECTIVES:
        errors.append("eyeline.cameraPerspective 非法")
    from_id = _int_or_none(eyeline.get("fromAssetId"))
    to_id = _int_or_none(eyeline.get("toAssetId"))
    if from_id is not None and valid and from_id not in valid:
        errors.append("eyeline.fromAssetId 不属于本镜角色资产")
    if to_id is not None and valid and to_id not in valid:
        errors.append("eyeline.toAssetId 不属于本镜角色或 speaker")
    direction = eyeline.get("direction")
    if direction not in EYELINE_DIRECTIONS:
        errors.append(f"eyeline.direction 非法：{direction}")
    source = eyeline.get("contactSource")
    perspective = eyeline.get("cameraPerspective")
    degrees = _int_or_none(eyeline.get("faceTurnDegrees"))
    allowed = eyeline.get("allowedRangeDegrees")
    mouth = eyeline.get("mouthVisibility")

    if contact in ("", "forbidden"):
        if direction == "camera":
            errors.append("禁止镜头接触时 direction 不得为 camera")
        if eyeline.get("mode") == "partner" and to_id is None:
            errors.append("eyeline.mode=partner 必须给 toAssetId")
        if mouth == "unobstructed":
            if list(allowed or []) != list(FACE_TURN_RANGE):
                errors.append("禁止接触时 allowedRangeDegrees 必须为 [20, 45]")
            if degrees is None or not FACE_TURN_RANGE[0] <= degrees <= FACE_TURN_RANGE[1]:
                errors.append("说话焦点的 faceTurnDegrees 必须在 20–45")
        if direction != "camera" and eyeline.get("mode") == "partner" and to_id is not None:
            target = next(
                (p for p in participants if _int_or_none(p.get("assetId")) == to_id), None)
            if target is not None:
                expected = _direction_to(str(target.get("screenPosition") or ""))
                if direction != expected:
                    errors.append("eyeline.direction 与 staging 的左右位置矛盾")
        if to_id is not None and to_id == from_id:
            errors.append("eyeline 的对话对象不能是焦点自己")
        return errors

    # 允许镜头接触的四类分支：方向必须是 camera，角度 0–15
    if direction != "camera":
        errors.append("允许镜头接触时 direction 必须为 camera")
    if list(allowed or []) != list(CONTACT_RANGE):
        errors.append("允许接触时 allowedRangeDegrees 必须为 [0, 15]")
    if contact == "intent_pov":
        if source != "generated":
            errors.append("intent_pov 只能来自生成（contactSource=generated）")
        if perspective != "character_pov":
            errors.append("intent_pov 必须 cameraPerspective=character_pov")
        if to_id is None or to_id == from_id:
            errors.append("intent_pov 的 toAssetId 必须是镜头所代表的角色")
    elif contact == "intent_fourth_wall":
        if source != "generated":
            errors.append("intent_fourth_wall 只能来自生成（contactSource=generated）")
        if perspective != "audience":
            errors.append("intent_fourth_wall 必须 cameraPerspective=audience")
        if to_id is not None:
            errors.append("intent_fourth_wall 不得给 toAssetId")
    elif contact == "hitl_override":
        if source != "hitl":
            errors.append("hitl_override 必须 contactSource=hitl")
        if perspective == "character_pov":
            if to_id is None or to_id == from_id:
                errors.append("hitl_override 的 POV 目标必须有效且不是焦点自己")
        elif to_id is not None:
            errors.append("hitl_override 非 POV 时不得给 toAssetId")
    if mouth == "unobstructed":
        if degrees is None or not CONTACT_RANGE[0] <= degrees <= CONTACT_RANGE[1]:
            errors.append("允许接触时说话焦点 faceTurnDegrees 必须在 0–15")
    return errors


def resolve_shot_blocking(shot, assets: dict | None = None, *,
                          capability=None, history: list[dict] | None = None,
                          preserve_composition: bool = True) -> dict:
    """渲染时解析本镜 staging/eyeline（老数据 {} 也补出合法默认值）。

    staging/eyeline 顶层列优先，其次 shot_language_json.normalized；两者都没有时
    按资产表 kind 重新分类并确定性编译，不依赖 GVLM。HITL 的 contactSource=hitl
    在这里同样保留（后续编译/渲染/拆段不得洗掉）。默认 preserve_composition=True：
    渲染阶段只消费已落库契约，不在生成视频前重新轮换构图。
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
    warnings: list[str] = []
    blocking = compile_blocking(
        scene_type=scene_type, focus_id=focus, character_ids=characters,
        speaker_ids=speakers, staging=existing_staging or None,
        eyeline=existing_eyeline or None, capability=capability,
        history=history, scene_asset_id=_int_or_none(
            _get("scene_asset_id", None)),
        preserve_composition=preserve_composition, warnings=warnings,
    )
    blocking["warnings"] = warnings
    return blocking


def render_blocking_parts(staging: dict, eyeline: dict,
                          asset_names: dict | None = None, *,
                          compact: bool = False) -> dict:
    """把 staging/eyeline 渲染成中文指令句（首帧与视频共用同一份契约）。

    W229：`compact=True` 只用于**单张分镜图 prompt**（六句模板要控长度）——
    保留「过肩构图/单人构图 + 20–45°（或 0–15°）+ 口部无遮挡 + 严禁直视镜头」
    这些可执行 token，省掉重复的防克隆长尾；视频 prompt 仍用完整版。
    """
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
            if compact:
                label = "过肩构图" if mode == "over_shoulder" else "侧向构图"
            else:
                label = "过肩构图（同一机位）" if mode == "over_shoulder" else "侧向构图"
            staging_text = f"{label}：焦点{focus_name}位于{pos}，身体{facing}"
            if partner is not None:
                ppos = _POSITION_ZH.get(str(partner.get("screenPosition") or ""), "左侧前景")
                if compact:
                    pvis = {
                        "shoulder_back_blurred": "虚化肩背",
                        "background_silhouette": "远景剪影",
                        "offscreen": "画外声",
                        "full_body_action": "全身入画",
                    }.get(str(partner.get("visibility") or ""), "虚化肩背")
                else:
                    pvis = _VISIBILITY_ZH.get(
                        str(partner.get("visibility") or ""), "虚化肩背")
                pname = name_of(partner.get("assetId"), "对话对象")
                staging_text += f"；{pname}位于{ppos}，仅以{pvis}入画"
                if partner.get("visibility") == "offscreen":
                    staging_text += "，不展示第二张清晰人脸"
            others = [
                name_of(p.get("assetId"), "其他人物") for p in participants
                if p is not focus_part and p is not partner
                and p.get("visibility") == "background_silhouette"
            ]
            if others and not compact:
                staging_text += "；" + "、".join(others) + "仅作远景剪影"
            if not compact:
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
    contact = str(eyeline.get("cameraContact") or "forbidden")
    degrees = _int_or_none(eyeline.get("faceTurnDegrees"))
    allowed = eyeline.get("allowedRangeDegrees")
    lo, hi = (allowed[0], allowed[1]) if isinstance(allowed, (list, tuple)) \
        and len(allowed) == 2 else (CONTACT_RANGE if contact != "forbidden"
                                    else FACE_TURN_RANGE)
    to_id = _int_or_none(eyeline.get("toAssetId"))
    target_name = name_of(to_id, "对话对象") if to_id is not None else ""
    if contact == "intent_pov":
        eyeline_text = (
            f"镜头即「{target_name}」的视角；{focus_name}看向镜头即看向{target_name}，"
            f"面部相对镜头 {degrees or DEFAULT_CONTACT_DEGREES}°（{lo}–{hi}°），"
            "口部无遮挡；这是角色间对视，不是对观众口播")
    elif contact == "intent_fourth_wall":
        eyeline_text = (
            f"有意打破第四墙，{focus_name}短暂直视观众，"
            f"面部相对镜头 {degrees or DEFAULT_CONTACT_DEGREES}°（{lo}–{hi}°），"
            "其余站位不变")
    elif contact == "hitl_override":
        eyeline_text = (
            f"人工指定镜头接触（{eyeline.get('cameraPerspective') or 'observer'}），"
            f"{focus_name}面部相对镜头 {degrees or DEFAULT_CONTACT_DEGREES}°"
            f"（{lo}–{hi}°），保持首帧站位与运镜，不擅自改回侧身")
    elif emode in ("partner", "object", "offscreen") and focus_part is not None:
        direction_zh = _DIRECTION_ZH.get(str(eyeline.get("direction") or ""), "")
        if compact:
            eyeline_text = (
                f"视线：{focus_name}面部约{degrees or DEFAULT_FACE_TURN}°"
                f"（{lo}–{hi}°），落向{direction_zh}"
                f"{('的' + target_name) if target_name else ''}，"
                "口部无遮挡，严禁直视镜头")
        else:
            eyeline_text = (
                f"视线：{focus_name}面部相对镜头光轴约{degrees or DEFAULT_FACE_TURN}°"
                f"（允许{lo}–{hi}°），"
                f"视线落向{direction_zh}"
                f"{('的' + target_name) if target_name else ''}，口部无遮挡，"
                "严禁直视镜头或对观众口播")
    elif emode == "action":
        eyeline_text = "视线：朝向动作目标，无口型要求；严禁无理由转向镜头"
    elif emode == "narration":
        eyeline_text = ("旁白不对人物口型或朝向提要求；若画面中有人物，保持自然站位，"
                        "不得转向镜头念旁白")
    return {"staging": staging_text, "eyeline": eyeline_text}


def continuity_clause(staging: dict, eyeline: dict) -> str:
    """把「禁止反打」改写成可执行正句（对话场专用，其它场沿用原句）。"""
    contact = str((eyeline or {}).get("cameraContact") or "forbidden")
    if contact not in ("", "forbidden"):
        return "保持既定镜头视角与相对站位，不切镜、不换机位、不新增站位之外的人物"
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
    *, limit: int | None = None,
) -> list[dict]:
    candidates = [(i, r) for i, r in enumerate(rows) if str(r.get("action") or "").strip()]
    if not candidates:
        return []
    max_actions = min(3, max(1, duration_sec // 8))
    if _dialogue_chars(db_lines) >= 40 or len(db_lines) >= 2:
        max_actions = min(max_actions, 2)
    if limit is not None:
        max_actions = max(1, min(max_actions, int(limit)))
    if fixed:
        texts = []
        for _, r in candidates:
            text = str(r.get("action") or "").strip()
            if text and text not in texts:
                texts.append(text)
        return [{"startSec": 0, "endSec": duration_sec,
                 "text": "；".join(texts[:max_actions])}] if texts else []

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
    capability=None, capability_meta: dict | None = None,
    history: list[dict] | None = None, scene_asset_id: int | None = None,
) -> dict:
    """把同场短镜压缩成场级 NormalizedSceneLanguage（纯函数）。

    `capability` 为 ModelCapabilityProfile（缺省按保守档）；`history` 是同一项目
    前面场次的构图记录（{scene_no, scene_asset_id, character_ids, compositionKey,
    templateKey, side}），用于跨场去重与轴线继承。
    """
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
    blocking = compile_blocking(
        scene_type=scene_type,
        focus_id=chars[0] if chars else None,
        character_ids=chars, speaker_ids=speakers,
        staging=row_staging, eyeline=row_eyeline,
        capability=capability, history=history, scene_asset_id=scene_asset_id,
        warnings=warnings,
    )
    staging, eyeline = blocking["staging"], blocking["eyeline"]
    action_limit = None
    if capability is not None:
        action_limit = capability.action_limit(
            duration, _dialogue_chars(lines), len(lines))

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

    actions = _action_beats(rows, lines, duration, fixed, limit=action_limit)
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
        # W128：Profile 元数据（profileId/provider/model/ruleHits）随场落库
        "capability": _capability_block(capability, capability_meta, action_limit),
        "compositionKey": blocking["compositionKey"],
        "fixedShotSize": fixed,
        "warnings": warnings,
    }


def build_legacy_language(shot: Any, *, character_ids: list[int] | None = None,
                          speaker_ids: list[int] | None = None,
                          capability=None, capability_meta: dict | None = None,
                          scene_asset_id: int | None = None) -> dict:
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
    blocking = compile_blocking(
        scene_type=scene_type, focus_id=chars[0] if chars else None,
        character_ids=chars, speaker_ids=speakers,
        staging=_jd(g("staging", {}), {}) or None,
        eyeline=_jd(g("eyeline", {}), {}) or None,
        capability=capability, scene_asset_id=scene_asset_id,
    )
    staging, eyeline = blocking["staging"], blocking["eyeline"]
    action_limit = capability.action_limit(
        duration, _dialogue_chars(lines), len(lines)) if capability is not None else None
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
        "capability": _capability_block(capability, capability_meta, action_limit),
        "compositionKey": blocking["compositionKey"],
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

class _DirectorRow(BaseModel):
    """整集导演表的行（与 LibTV GVLM 行字段一致；额外字段保留，校验交给 normalize）。"""

    model_config = ConfigDict(extra="allow")
    plotDescription: Any = ""
    shotSize: Any = ""
    durationSeconds: Any = None
    characterAction: Any = ""
    emotion: Any = ""
    lightingAndAtmosphere: Any = ""
    audioEffects: Any = ""
    dialogue: Any = ""
    staging: Any = None
    eyeline: Any = None


class _DirectorTable(BaseModel):
    rows: list[_DirectorRow] = Field(default_factory=list)


#: LLM 通道的系统提示：只约束输出 JSON 形状；剧情/站位规则仍全部来自 build_director_prompt。
DIRECTOR_SYSTEM_PROMPT = (
    "你是漫剧分镜导演。只输出一个 JSON 对象，不要解释、markdown 或代码块："
    '{"rows": [{"plotDescription": "场号X-Y｜...", '
    '"shotSize": "特写|近景|中景|全景|远景", "durationSeconds": 4.5, '
    '"characterAction": "...", "emotion": "calm", "lightingAndAtmosphere": "...", '
    '"audioEffects": "...", "dialogue": "...", "staging": {...}, "eyeline": {...}}]}。'
    "staging/eyeline 只能使用提示词里给出的真实资产 id，格式按提示词中的站位与视线规则。"
)


def shot_language_provider() -> str:
    """镜头语言通道：`llm`（默认，项目 LLM）/ `libtv`（GVLM/CVLM，opt-in）。"""
    raw = str(getattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm") or "llm")
    raw = raw.strip().lower()
    return "libtv" if raw == "libtv" else "llm"


def _llm_model_name(llm: Any) -> str:
    """实际 LLM 模型名（与剧本同模型；用于缓存指纹与 source.model）。"""
    for attr in ("model_pro", "model", "model_id"):
        value = getattr(llm, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(getattr(settings, "LLM_MODEL_PRO", "") or "llm")


def _request_hash(prompt: str, model: str, profile_id: str = "conservative_v1",
                  provider: str = "libtv") -> str:
    """导演缓存指纹：含 provider + 实际模型 + PROMPT/SCHEMA/Profile 版本与 profile id。

    W377：加入 provider，切通道（llm ↔ libtv）或换实际模型后旧缓存不复活；
    已落库的 22 集 GVLM 结果不被覆盖，只是不再被新指纹命中。
    """
    from .model_capabilities import PROFILE_VERSION

    raw = (f"{prompt}|{model}|{provider}|{PROMPT_VERSION}|{SCHEMA_VERSION}"
           f"|{profile_id}|{PROFILE_VERSION}")
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _record_shot_language_usage(
    *, drama_id: str, episode_id: str | None, owner_user_id: int | None,
    provider: str, model: str, credits: float | None = None,
    cost_cny: float = 0.0, chars: int = 0, cny_unknown: bool = False,
    estimated: bool = True,
) -> None:
    """镜头语言调用记账（W377）：llm 记 CNY，libtv 记 credits；失败不影响主流程。"""
    if not drama_id:
        return
    try:
        from ...db.session import get_session_factory
        from .usage import record_usage

        async with get_session_factory()() as s:
            await record_usage(
                s, drama_id=str(drama_id), episode_id=episode_id,
                stage="shot_language", model=model, kind="llm", calls=1,
                chars=max(0, int(chars)), cost_cny=float(cost_cny or 0.0),
                credits=credits, cny_unknown=bool(cny_unknown),
                owner_user_id=owner_user_id, estimated=bool(estimated),
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001  记账失败绝不能拖垮导演增强
        logger.warning("[drama] 镜头语言用量记账失败（%s/%s）：%s: %s",
                       provider, model, type(e).__name__, e)


def _libtv_credit_estimate(model: str) -> float | None:
    """taskInfo.credits 缺失时按 libtv:<model> 单价表估算；无单价返回 None（记 NULL）。"""
    try:
        from .usage import prices_with_defaults

        table = prices_with_defaults().get("shot_language_credits_per_call_by_model")
        if not isinstance(table, dict):
            return None
        raw = table.get(f"libtv:{model}")
        if raw is None:
            return None
        value = float(raw)
        return value if value > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _credit_number(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


async def _record_libtv_shot_usage(
    *, project: Any, episode_id: str | None, model: str, credits_raw: Any,
) -> float | None:
    """LibTV 镜头语言真实积分入账（W377）：优先 taskInfo.credits，缺失按单价表估算。"""
    credits = _credit_number(credits_raw)
    estimated = credits is None
    if credits is None:
        credits = _libtv_credit_estimate(model)
        if credits is None:
            logger.warning(
                "[drama] 镜头语言 LibTV 积分缺失且无单价（libtv:%s），credits 记 NULL",
                model,
            )
    try:
        rate = float(getattr(settings, "LIBTV_CREDIT_CNY", 0) or 0)
    except (TypeError, ValueError):
        rate = 0.0
    cost_cny = round(credits * rate, 6) if (credits is not None and rate > 0) else 0.0
    cny_unknown = credits is None or rate <= 0
    await _record_shot_language_usage(
        drama_id=str(getattr(project, "id", "") or ""), episode_id=episode_id,
        owner_user_id=getattr(project, "owner_user_id", None),
        provider="libtv", model=f"libtv:{model}", credits=credits,
        cost_cny=cost_cny, chars=0, cny_unknown=cny_unknown, estimated=estimated,
    )
    return credits


def _director_repair_prompt(rows: Any) -> str:
    """只修格式、不改剧情的修复 prompt（LibTV CVLM 与 LLM 通道共用）。"""
    return (
        "下面是一张分镜表 JSON。请只修复格式，不改剧情：每一行必须包含 "
        "plotDescription（以「场号X-Y｜」开头）、shotSize、durationSeconds、"
        "characterAction、lightingAndAtmosphere、audioEffects、emotion、"
        "staging、eyeline（站位/视线，含 cameraPerspective/contactSource；"
        "保留原有映射，缺失时补空对象 {}）。"
        f"\n原始数据：\n{json.dumps(rows, ensure_ascii=False)[:12000]}"
    )


async def _call_llm_director(llm: Any, prompt: str, *, project: Any,
                             episode_id: str | None) -> dict:
    """用项目自己的 LLM 生成 {"rows":[...]}；成功调用按现有 CNY 口径记 drama_usage。"""
    from .llm_budget import chat_structured_for_stage
    from .usage import estimate_cost

    out = await chat_structured_for_stage(
        stage="shot_language", llm=llm, prompt=prompt, schema=_DirectorTable,
        system_prompt=DIRECTOR_SYSTEM_PROMPT, temperature=0.4, max_retries=1,
        drama_id=str(getattr(project, "id", "") or ""),
        episode_id=episode_id,
        owner_user_id=getattr(project, "owner_user_id", None),
    )
    rows = [r.model_dump() for r in (out.rows or [])]
    raw = out.model_dump_json()
    chars = max(1, len(prompt) + len(raw))
    cost = estimate_cost("llm", chars=chars)
    await _record_shot_language_usage(
        drama_id=str(getattr(project, "id", "") or ""), episode_id=episode_id,
        owner_user_id=getattr(project, "owner_user_id", None),
        provider="llm", model="llm", cost_cny=cost, chars=chars,
        cny_unknown=False, estimated=True,
    )
    return {"rows": rows, "chars": chars, "cost_cny": cost}


async def _check_shot_language_budget(drama_id: str | None) -> None:
    """llm 通道走项目预算：预算已用尽就不发起调用（由上层降级为 legacy）。"""
    if not drama_id:
        return
    from ...db.session import get_session_factory
    from .usage import check_budget

    async with get_session_factory()() as s:
        await check_budget(s, str(drama_id))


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

    from .names import sanitize_for_prompt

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
        contents = sanitize_for_prompt(str(getattr(block, "content", "") or ""))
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
                f"{sanitize_for_prompt(str(getattr(m, 'scene_desc', '') or ''))[:120]}"
            )
        detail = "\n".join(detail_lines)
        lines: list[str] = []
        for m in members:
            for ln in _lines_of(m):
                text = ln.get("text") if isinstance(ln, dict) else getattr(ln, "text", "")
                if text:
                    lines.append(sanitize_for_prompt(str(text)))
        blocks.append(
            f"场号 {no}｜时长 {dur} 秒｜场景正文：{contents}\n现有短镜：\n{detail}\n"
            f"权威台词：{'；'.join(lines) if lines else '（无）'}"
        )
    return f"""你是漫剧分镜导演。为《{sanitize_for_prompt(getattr(project, 'title', '') or '')}》第 {episode_idx} 集
《{sanitize_for_prompt(title or '')}》做整集镜头语言设计（共 {len(scenes)} 场）。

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
- 默认 observer + forbidden：说话焦点保持 20–45° 侧身，不能背对镜头，口部无遮挡；
  严禁直视镜头。只有剧情明确需要角色 POV 或有意打破第四墙时才可放开镜头接触。
- 允许镜头接触时（最多两种）：
  intent_pov：cameraPerspective=character_pov、cameraContact=intent_pov、
  toAssetId=镜头代表的角色、direction=camera、faceTurnDegrees 0–15；
  这是角色间对视，不是对观众口播。
  intent_fourth_wall：cameraPerspective=audience、cameraContact=intent_fourth_wall、
  toAssetId=null、direction=camera、faceTurnDegrees 0–15。
- contactSource 必须写 generated；hitl / hitl_override 只由人工编辑产生，
  你写 hitl_override 不会生效（会被重新推导）。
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
   "toAssetId": <对话对象资产id或null>,
   "direction": "screen_left|screen_right|action_target|offscreen_left|offscreen_right|none|camera",
   "faceTurnDegrees": <禁止接触 20–45；允许接触 0–15>,
   "allowedRangeDegrees": <[20,45] 或 [0,15]>,
   "cameraPerspective": "observer|character_pov|audience",
   "cameraContact": "forbidden|intent_pov|intent_fourth_wall",
   "contactSource": "generated",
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
    character_names: dict[int, str] | None = None, capability=None,
    capability_meta: dict | None = None, llm: Any = None,
    fallback: dict | None = None,
) -> dict:
    """整集一次导演增强；任何失败返回 {}（调用方走 legacy）。

    W377：`DRAMA_SHOT_LANGUAGE_PROVIDER` 选通道——默认 `llm`（项目 LLM，
    `chat_structured_for_stage`，按 CNY 记账）；显式 `libtv` 才走 GVLM/CVLM（积分）。
    两条通道共用同一份 prompt、`normalize_libtv_rows`、id 校验、缓存与降级路径。

    `fallback`（可选输出 dict）：返回 {} 时写入 `reason`（可读降级原因），供调用方
    写进页面可见的降级标记。
    """
    if not bool(getattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)):
        return {}
    from .model_capabilities import capability_meta as _cap_meta
    from .model_capabilities import resolve_video_profile

    provider = shot_language_provider()
    profile = capability or resolve_video_profile()
    meta = capability_meta or _cap_meta(profile)
    prompt = build_director_prompt(
        project, episode_idx, title, scenes, shots, character_names=character_names)
    llm_model = ""
    if provider == "libtv":
        model = str(getattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL)
    else:
        if llm is None:
            from ...ai.factory import get_llm

            llm = get_llm()
        model = _llm_model_name(llm)
        llm_model = model
    req_hash = _request_hash(prompt, model, profile.profile_id, provider=provider)
    cached = await _cached_director(episode_id, req_hash)
    if cached:
        logger.info("[drama] 镜头语言命中缓存 episode=%s provider=%s",
                    (episode_id or "")[:8], provider)
        return {
            s: {"normalized": n, "rows": [], "source": {
                "provider": provider, "model": model, "status": "cached",
                "elapsedMs": 0, "credits": None, "fallbackReason": "",
            }, "requestHash": req_hash}
            for s, n in cached.items()
        }

    import time

    started = time.monotonic()
    source = {"provider": provider, "model": model, "status": "fallback",
              "elapsedMs": 0, "credits": None, "fallbackReason": "",
              "firstPassValid": False, "repaired": False, "repairModel": "",
              "attempts": 0}

    def _fail(reason: str) -> dict:
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        source["fallbackReason"] = reason[:500]
        if fallback is not None:
            fallback["reason"] = reason[:500]
            fallback["provider"] = provider
            fallback["model"] = model
        logger.warning("[drama] 镜头语言不可用，降级主剧本 episode=%s provider=%s：%s",
                       (episode_id or "")[:8], provider, reason[:200])
        return {}

    try:
        first_rows: list = []
        raw_rows: list = []
        first_error = ""
        norm: dict = {"scenes": {}, "warnings": []}
        if provider == "libtv":
            first = await _call_script_node(model, prompt, project.id)
            source["attempts"] = 1
            first_rows = list(first["rows"] or [])
            raw_rows = list(first_rows)
            norm = normalize_libtv_rows(first_rows)
            source["credits"] = await _record_libtv_shot_usage(
                project=project, episode_id=episode_id, model=model,
                credits_raw=first.get("credits"))
        else:
            await _check_shot_language_budget(getattr(project, "id", None))
            source["attempts"] = 1
            try:
                first = await _call_llm_director(
                    llm, prompt, project=project, episode_id=episode_id)
                first_rows = list(first["rows"] or [])
                raw_rows = list(first_rows)
                norm = normalize_libtv_rows(first_rows)
            except Exception as e:  # noqa: BLE001  首次输出不合法 → 走一次格式修复
                first_error = f"{type(e).__name__}: {str(e)[:160]}"
                norm = {"scenes": {}, "warnings": []}

        valid_scenes = set(norm["scenes"])
        wanted = {str(getattr(b, "scene_no", "") or "") for b in scenes}
        need = max(1, len(wanted) // 2)
        if not norm["scenes"] or len(valid_scenes & wanted) < need:
            # W377：用同一个 LLM 只修格式（不再调 LibTV CVLM）；libtv 通道维持 CVLM
            if first_rows:
                repair_prompt = _director_repair_prompt(first_rows)
            else:
                repair_prompt = (
                    prompt
                    + "\n\n【格式修复】上一次输出不是合法的 {\"rows\":[...]} JSON。"
                      "请只修正格式、不要改剧情，必须只返回一个合法 JSON 对象。"
                )
            try:
                if provider == "libtv":
                    repair_model = str(getattr(
                        settings, "DRAMA_SHOT_LANGUAGE_REPAIR_MODEL", REPAIR_MODEL))
                    repaired = await _call_script_node(repair_model, repair_prompt, project.id)
                    repair_rows = list(repaired["rows"] or [])
                    repair_credits = await _record_libtv_shot_usage(
                        project=project, episode_id=episode_id, model=repair_model,
                        credits_raw=repaired.get("credits"))
                    source["repairModel"] = repair_model
                    prev_credits = _credit_number(source.get("credits"))
                    if prev_credits is not None or repair_credits is not None:
                        source["credits"] = (prev_credits or 0.0) + (repair_credits or 0.0)
                else:
                    repaired = await _call_llm_director(
                        llm, repair_prompt, project=project, episode_id=episode_id)
                    repair_rows = list(repaired["rows"] or [])
                    source["repairModel"] = model
            except Exception as e:  # noqa: BLE001
                return _fail(
                    f"镜头语言（{provider} 模型 {model}）输出不可用"
                    + (f"（首次：{first_error}）" if first_error else "")
                    + f"，格式修复重试也失败：{type(e).__name__}: {str(e)[:160]}"
                )
            source["attempts"] = 2
            source["repaired"] = True
            raw_rows.extend(repair_rows)
            norm = normalize_libtv_rows(repair_rows)
            valid_scenes = set(norm["scenes"])

        by_scene: dict[str, list] = norm["scenes"]
        if not by_scene:
            first_note = f"首次：{first_error}；" if first_error else ""
            return _fail(
                f"镜头语言（{provider} 模型 {model}）{first_note}"
                "两次输出均未返回可用场行（每行 plotDescription 需以「场号X-Y｜」开头）"
            )
        source["firstPassValid"] = not bool(source["repaired"])
        result: dict[str, dict] = {}
        history: list[dict] = []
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
                    character_ids=scene_chars, capability=profile,
                    capability_meta=meta, history=history,
                    scene_asset_id=getattr(block, "scene_asset_id", None),
                )
            else:
                normalized = build_legacy_language({
                    "scene_desc": str(getattr(block, "content", "") or ""),
                    "camera_move": camera, "duration_sec": dur, "lines": lines,
                }, character_ids=scene_chars, capability=profile,
                    capability_meta=meta,
                    scene_asset_id=getattr(block, "scene_asset_id", None))
            history.append({
                "scene_no": no,
                "scene_asset_id": getattr(block, "scene_asset_id", None),
                "character_ids": scene_chars,
                "compositionKey": normalized.get("compositionKey") or "",
                "templateKey": _template_key_of(normalized.get("staging") or {}),
                "side": COMPOSITION_TEMPLATES.get(
                    _template_key_of(normalized.get("staging") or {}) or "", {}
                ).get("side"),
            })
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
        missing = [no for no in wanted if not by_scene.get(no)]
        source["status"] = "success" if result and all(
            v["rows"] for v in result.values()
        ) else "partial"
        if missing:
            source["fallbackReason"] = (
                f"{len(missing)} 个场景无可用导演行（{'、'.join(sorted(missing))}），"
                "这些场景回退固定景别"
            )
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        for entry in result.values():
            entry["source"] = dict(source)
        logger.info(
            "[drama] 镜头语言完成 episode=%s provider=%s model=%s status=%s scenes=%d "
            "firstPassValid=%s repaired=%s",
            (episode_id or "")[:8], provider, llm_model or model, source["status"],
            len(result), source["firstPassValid"], source["repaired"])
        return result
    except Exception as e:  # noqa: BLE001  导演增强永不阻断剧本
        return _fail(
            f"镜头语言（{provider} 模型 {model}）调用失败：{type(e).__name__}: {str(e)[:200]}"
        )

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

"""分镜图生成：一致性三锚定（文字锚 + seed 锚 + 参考图锚）+ 并发（§8.3）。"""
from __future__ import annotations

import asyncio
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from .archive import archive_in_background, set_shot_key
from .prompts import CAMERA_MAP, EMOTION_MAP, STYLE_BASE
from .usage import (
    DramaBudgetExceeded,
    DramaCostUnknownError,
    assert_image_cost_known,
    check_budget,
)
from .generation_accounting import next_attempt, record_media_generation
from . import asset_states
from . import image_qa
from . import precheck
from .util import aspect_size, fit_image_to, jdump, jload, sha256_short, stable_hash

logger = logging.getLogger(__name__)

#: W219：结构化 blocked 原因枚举（前端只认这些值；`error` 文本仍保留兼容旧前端）
BLOCKED_REASONS = (
    "qa_retry_exhausted",
    "episode_retry_exhausted",
    "image_qa_spec_failed",
    "qa_failed_manual",
    "budget_blocked",
)
#: 属于「质检」的 blocked 原因（整集 QA 放行只处理这些，不碰预算 blocked）
QA_BLOCKED_REASONS = BLOCKED_REASONS[:4]


def shot_blocked_fields(shot: DramaShot) -> dict:
    """读结构化 blocked 字段（新行写 `preflight_warn_json.blocked`；旧行回退解析 error）。"""
    data = jload(getattr(shot, "preflight_warn_json", "{}") or "{}", {})
    blocked = data.get("blocked") if isinstance(data, dict) else None
    reason = str((blocked or {}).get("reason") or "")
    detail = str((blocked or {}).get("detail") or "")
    if not reason and str(getattr(shot, "image_status", "") or "") == "blocked":
        raw = str(getattr(shot, "error", "") or "")
        head, sep, tail = raw.partition(":")
        if head.strip() in BLOCKED_REASONS:
            reason, detail = head.strip(), tail.strip()
        else:
            detail = raw
    return {"blocked_reason": reason or None, "blocked_detail": detail or None}


def set_shot_blocked(shot: DramaShot, reason: str, detail: str = "") -> None:
    """写结构化 blocked 原因 + 兼容旧前端的 `error` 文本（唯一写入点）。"""
    if reason not in BLOCKED_REASONS:
        raise ValueError(f"未知 blocked_reason: {reason!r}")
    data = jload(getattr(shot, "preflight_warn_json", "{}") or "{}", {})
    if not isinstance(data, dict):
        data = {}
    data["blocked"] = {
        "reason": reason, "detail": (detail or "")[:500],
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    shot.preflight_warn_json = jdump(data)
    shot.image_status = "blocked"
    shot.error = ((f"{reason}: {detail}" if detail else reason))[:500]


def clear_shot_blocked(shot: DramaShot, *, reason: str = "", user_id: int | None = None) -> None:
    """人工放行：置 pending、清 blocked 标记，保留审计（谁/何时/原因），不重置任何计数。"""
    data = jload(getattr(shot, "preflight_warn_json", "{}") or "{}", {})
    if not isinstance(data, dict):
        data = {}
    data["unblocked"] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "by_user_id": user_id, "reason": (reason or "")[:500],
        "previous": data.get("blocked"),
    }
    data.pop("blocked", None)
    shot.preflight_warn_json = jdump(data)
    shot.image_status = "pending"
    shot.error = None


_SCENE_TYPE_HINT = {
    "interior": "内景：室内光源，注意门窗与室内陈设的空间关系",
    "exterior": "外景：自然光与天气，注意环境纵深与背景层次",
}


def _state_text(asset: DramaAsset, state: "asset_states.DramaAssetState | None") -> str:
    """本镜该资产用的文字锚：状态版本的 locked_prompt 优先，空则回退资产自身。"""
    return asset_states.state_prompt_text(asset, state)


def _state_of(states, asset_id: int):
    return (states or {}).get(int(asset_id))


def focus_character_name(shot: DramaShot, assets: dict[int, DramaAsset] | None) -> str:
    """本镜（本场）唯一清晰焦点人物：出场角色里的第一个。无角色时返回空串。"""
    if not assets:
        return ""
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            asset = assets.get(int(aid))
        except (TypeError, ValueError):
            continue
        if asset is not None and asset.kind == "character":
            return asset.name
    return ""


_ANTI_CLONE = (
    "严禁同一人物复制出现（同框重复、镜像复制、多胞胎式重复、"
    "画面里出现两个一模一样的角色）"
)


def single_focus_clause(
    focus_name: str = "", *, scene_type: str = "", staging: dict | None = None,
    eyeline: dict | None = None, partner_name: str = "",
    camera_contact: str = "forbidden",
) -> str:
    """单清晰脸 + 防克隆约束（实测必需：同框两个以上清晰角色，模型必然复制同一个人）。

    W123 重写：保留「只允许一张清晰正脸、禁止复制」，删掉把其他在场人物无差别
    压成背影的旧措辞，改为按场景分档——对话场让对话对象以虚化肩背/画外声音承接，
    焦点因此有可对视的对象，而不是被迫正对镜头。位置与视线细节由
    `shot_language.render_blocking_parts()` 在更早的位置给出，这里只做最终护栏。
    """
    who = f"「{focus_name}」" if focus_name else "唯一主角"
    if camera_contact not in ("", "forbidden"):
        # 允许镜头接触（POV / 第四墙 / 人工保留）：只说单清晰脸与防克隆，
        # 不得残留「20–45° 侧身、不直视镜头」这类冲突句。
        intent = {
            "intent_pov": "既定角色视角，看向镜头即看向对话对象",
            "intent_fourth_wall": "有意打破第四墙，短暂直视观众",
            "hitl_override": "人工指定的镜头接触",
        }.get(camera_contact, "既定镜头接触")
        return (
            f"单清晰脸防复制：全场只允许 {who} 一张人脸清晰可辨；"
            f"{who} 可看向镜头（{intent}），不展示第二张清晰人脸，"
            f"其余人物仅作远景剪影。{_ANTI_CLONE}。"
        )
    if scene_type in ("dialogue", "over_shoulder", "side_profile"):
        partner = f"「{partner_name}」" if partner_name else "对话对象"
        return (
            f"单清晰脸防复制：全场只允许 {who} 一张人脸清晰可辨。{partner}"
            "只以左侧或右侧前景的虚化肩部、肩背、后脑入画，或仅以画外声音承接，"
            "不展示第二张清晰人脸；其余在场人物仅作远景剪影。"
            f"{_ANTI_CLONE}；禁止两人交换站位。"
        )
    if scene_type == "action":
        return (
            f"单清晰脸防复制：全场只允许 {who} 一张清晰人脸；本镜无角色台词，"
            f"不要求口型。{_ANTI_CLONE}。"
        )
    if scene_type == "narration":
        return (
            f"单清晰脸防复制：全场只允许 {who} 一张清晰人脸可辨；本镜为旁白，"
            f"不对人物口型提要求，人物不得转向镜头念旁白。{_ANTI_CLONE}。"
        )
    return (
        f"单清晰脸防复制：全场只允许 {who} 一人清晰完整，不得虚构第二个对话角色；"
        f"人物保持 20–45° 侧身、不直视镜头。{_ANTI_CLONE}。"
    )


def character_ids_of(shot: DramaShot, assets: dict[int, DramaAsset] | None) -> list[int]:
    """本镜出场角色 id（按资产顺序，供站位默认焦点使用）。"""
    if not assets:
        return []
    out: list[int] = []
    for aid in jload(getattr(shot, "asset_ids_json", "[]"), []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is not None and asset.kind == "character" and key not in out:
            out.append(key)
    return out


def asset_name_map(assets: dict[int, DramaAsset] | None) -> dict[int, str]:
    return {int(a.id): str(a.name or "") for a in (assets or {}).values()}


def shot_blocking(shot: DramaShot, assets: dict[int, DramaAsset] | None,
                  *, capability=None) -> dict:
    """本镜站位/视线（顶层列优先，老数据确定性补默认；HITL 接触保留）。"""
    from . import shot_language

    return shot_language.resolve_shot_blocking(shot, assets or {},
                                               capability=capability)


def _blocking_parts(shot: DramaShot, assets: dict[int, DramaAsset] | None,
                    capability=None) -> dict:
    from . import shot_language

    blocking = shot_blocking(shot, assets, capability=capability)
    return {
        "blocking": blocking,
        "rendered": shot_language.render_blocking_parts(
            blocking["staging"], blocking["eyeline"], asset_name_map(assets)),
        "continuity": shot_language.continuity_clause(
            blocking["staging"], blocking["eyeline"]),
    }


def build_image_prompt(
    project: DramaProject, shot: DramaShot, assets: dict[int, DramaAsset],
    *, scene_mode: bool | None = None, states: dict | None = None,
    capability=None,
) -> str:
    """文字锚（§8.3）：风格基底 + 本场核心瞬间 + 空间约束 + 角色/道具锁定 + 情绪/机位。

    scene 模式（一场一镜）下**不复述角色外观**：有参考图时冗长外观描述会与参考图抢
    权重，反而让模型重设角色。此时角色只保留名字与「外观以参考图为准」。

    `states` 为本镜解析出的资产状态版本（{asset_id: DramaAssetState}，W78 由
    `asset_states.resolve_shot_states` 按 `shot.asset_state_map_json` 计算）；
    省略 = 全用资产自身字段，与 W78 之前完全一致。
    """
    if scene_mode is None:
        from .script import shot_mode  # 延迟导入：script 反向依赖本模块的常量

        scene_mode = shot_mode() == "scene"
    parts = [STYLE_BASE.format(style=project.style or "2D国漫厚涂")]
    parts.append("本场核心瞬间：" + (shot.scene_desc or ""))
    # W86：首帧景别 + 全场唯一光线基调（不写后续动作/路线）
    try:
        language = jload(getattr(shot, "shot_language_json", "{}") or "{}", {})
    except Exception:  # noqa: BLE001
        language = {}
    normalized = language.get("normalized") if isinstance(language, dict) else {}
    size = str(getattr(shot, "shot_size", "") or "").strip()
    if not size and isinstance(normalized, dict):
        route = normalized.get("shotSizeRoute") or []
        size = str(route[0].get("shotSize") or "") if route else ""
    if not size:
        from .shot_language import size_from_text
        size = size_from_text(shot.scene_desc) or ""
    if size:
        parts.append(f"景别：{size}")

    scene = assets.get(shot.scene_asset_id) if shot.scene_asset_id else None
    if scene is not None and scene.kind == "scene":
        profile = jload(scene.profile_json, {})
        parts.append(f"场景「{scene.name}」：{_state_text(scene, _state_of(states, scene.id))}")
        constraints = (profile.get("action_constraints") or "").strip()
        if constraints:
            parts.append("空间限制：" + constraints)
        positions = (profile.get("reusable_positions") or "").strip()
        if positions:
            parts.append("可复用位置：" + positions)
        hint = _SCENE_TYPE_HINT.get(profile.get("scene_type") or scene.role_type or "")
        if hint:
            parts.append(hint)

    seen: set[int] = {scene.id} if scene is not None else set()
    has_character = False
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        if key in seen:
            continue
        asset = assets.get(key)
        if asset is None:
            continue
        seen.add(key)
        state = _state_of(states, asset.id)
        clause = asset_states.state_label_clause(state)
        body = _state_text(asset, state)
        if asset.kind == "character":
            has_character = True
            if scene_mode:
                parts.append(
                    f"角色「{asset.name}」{clause}：外观、服装以参考图为准，不得改换；"
                    "只取长相、发型、服装与材质，不复制参考图的站姿、手势、机位、"
                    "景别与背景")
            else:
                parts.append(f"角色「{asset.name}」外观{clause}：{body}")
        elif asset.kind == "prop":
            parts.append(
                f"道具「{asset.name}」{clause}：{body}；只取造型、材质与细节，"
                "不复制参考图的摆放位置、机位、景别与背景")
        elif asset.kind == "scene":
            parts.append(f"场景「{asset.name}」{clause}：{body}")

    lighting = str(getattr(shot, "lighting_and_atmosphere", "") or "").strip()
    if not lighting and isinstance(normalized, dict):
        lighting = str((normalized.get("lightingAndAtmosphere") or {}).get("base") or "")
    if lighting:
        parts.append("光线氛围：" + lighting)
    parts.append("情绪：" + EMOTION_MAP.get(shot.emotion or "calm", "平静"))
    parts.append("镜头：" + CAMERA_MAP.get(shot.camera_move or "static", "固定机位"))
    if scene_mode:
        parts.append(
            "构图：同一空间内连续布景，不拼接、不叠多视图；"
            "允许场景中本就存在的招牌、门牌、价目表、标语等真实文字元素，"
            "但不要出现清晰可读、内容错误的伪造文字；"
            "不要水印、logo、字幕、UI 浮层")
    # W123：定妆图只锁身份，不继承正面站姿（assets.py 的 looking forward 只作身份参考）
    if has_character:
        parts.append(
            "定妆图仅提供五官、发型、服装与身份参考，不继承其正面站姿、视线方向和"
            "镜头关系，本镜一律以站位与视线约束为准"
        )
    blocked = _blocking_parts(shot, assets, capability=capability)
    rendered = blocked["rendered"]
    if rendered.get("staging"):
        parts.append(rendered["staging"])
    if rendered.get("eyeline"):
        parts.append(rendered["eyeline"])
    eyeline = blocked["blocking"].get("eyeline") or {}
    partner_id = eyeline.get("toAssetId")
    partner_name = asset_name_map(assets).get(partner_id, "") if partner_id is not None else ""
    parts.append(single_focus_clause(
        focus_character_name(shot, assets),
        scene_type=blocked["blocking"].get("sceneType", ""),
        staging=blocked["blocking"].get("staging"),
        eyeline=eyeline,
        partner_name=partner_name,
        camera_contact=str(eyeline.get("cameraContact") or "forbidden"),
    ))
    return "。".join(p for p in parts if p)


_MAX_REF_IMAGES = 4  # 参考图硬上限：多图会互相抢权重
_REF_OK_STATUS = ("ready", "imaged")  # draft/failed/pending 一律不引用


def _fit_ref_to_aspect(data: bytes, aspect: str) -> bytes:
    """把参考图等比缩放+留白到目标画幅（不裁切，避免切掉头/脚）。失败返回原图。"""
    w, h = aspect_size(aspect)
    return fit_image_to(data, w, h)


def _asset_ref(
    drama_id: str, asset: DramaAsset, aspect: str, cache: dict[tuple[int, int], bytes],
    state: "asset_states.DramaAssetState | None" = None,
) -> bytes | None:
    """读单个资产（某状态版本）的参考图字节（按画幅拟合，落缓存文件避免反复 ffmpeg）。

    状态版本用自己的 `image_path/image_status`；无状态行时回退资产字段（老数据）。
    缓存键含状态行 id，避免换状态后命中旧缓存图。
    """
    state_key = int(getattr(state, "id", 0) or 0)
    cache_key = (int(asset.id), state_key)
    if cache_key in cache:
        return cache[cache_key]
    path, status = asset_states.state_image_ref(asset, state)
    if not path:
        return None
    src = Path(path)
    if not src.is_file():
        return None
    if status and status not in _REF_OK_STATUS:
        return None
    w, h = aspect_size(aspect)
    out = Path(settings.DATA_DIR) / "drama" / drama_id / "ref_cache" / f"{asset.id}_s{state_key}_{w}x{h}.png"
    try:
        if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            data = out.read_bytes()
        else:
            data = _fit_ref_to_aspect(src.read_bytes(), aspect)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
    except OSError:
        return None
    cache[cache_key] = data
    return data


def _prev_ref_compatible(
    shot: DramaShot, prev_shot: DramaShot, assets: dict[int, DramaAsset],
    blocking: dict,
) -> bool:
    """对话场上一镜参考图是否可用：同场号、焦点一致、双方左右位置一致。

    旧正面首帧（朝向/站位不兼容）直接跳过，避免把「正对镜头」的构图链式继承下去。
    """
    if prev_shot is None:
        return False
    if (getattr(shot, "scene_no", None) or "") != (getattr(prev_shot, "scene_no", None) or ""):
        return False
    prev_blocking = shot_blocking(prev_shot, assets)
    cur_st = blocking.get("staging") or {}
    prev_st = prev_blocking.get("staging") or {}
    if cur_st.get("mode") != prev_st.get("mode"):
        return False
    if cur_st.get("focusAssetId") != prev_st.get("focusAssetId"):
        return False

    def _positions(staging: dict) -> dict:
        return {
            p.get("assetId"): p.get("screenPosition")
            for p in staging.get("participants") or []
            if p.get("visibility") != "offscreen"
        }

    return _positions(cur_st) == _positions(prev_st)


def _ref_order(
    shot: DramaShot, assets: dict[int, DramaAsset], prev_shot: DramaShot | None,
    states: dict | None = None, capability=None,
):
    """参考图优先级：角色 > 场景 > 上一镜成图（链式） > 道具。

    返回 (来源, 资产/分镜, 状态版本或 None)——状态版本决定用哪张图。
    W123：双人/多人对话场改为「焦点角色 > 主场景 > 兼容的上一镜 > 道具」，
    非焦点角色的正面定妆图默认不进参考图，避免强化第二张正脸。
    """
    order: list[tuple[str, object, object]] = []
    scene = assets.get(shot.scene_asset_id) if shot.scene_asset_id else None
    characters: list[DramaAsset] = []
    props: list[DramaAsset] = []
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is None:
            continue
        if asset.kind == "character":
            characters.append(asset)
        elif asset.kind == "prop":
            props.append(asset)
    blocking = shot_blocking(shot, assets, capability=capability)
    is_dialogue = blocking.get("sceneType") == "dialogue"
    exclude_nonfocus = bool(
        getattr(capability, "exclude_nonfocus_front_refs", True))
    if is_dialogue and exclude_nonfocus:
        focus_id = blocking.get("focusAssetId")
        focus = [a for a in characters if int(a.id) == focus_id]
        order.extend(("character", a, _state_of(states, a.id)) for a in focus)
    else:
        order.extend(("character", a, _state_of(states, a.id)) for a in characters)
    if scene is not None and scene.kind == "scene":
        order.append(("scene", scene, _state_of(states, scene.id)))
    if prev_shot is not None and (prev_shot.image_path or "").strip():
        prev_path = Path(prev_shot.image_path)
        ready = (prev_shot.image_status or "") in _REF_OK_STATUS
        compatible = True if not is_dialogue else _prev_ref_compatible(
            shot, prev_shot, assets, blocking)
        if ready and compatible and prev_path.is_file():
            order.append(("prev_shot", prev_shot, None))
    for asset in props:
        order.append(("prop", asset, _state_of(states, asset.id)))
    return order


def ref_images_and_manifest(
    shot: DramaShot, assets: dict[int, DramaAsset], *, drama_id: str = "",
    aspect: str = "9:16", prev_shot: DramaShot | None = None, states: dict | None = None,
    capability=None,
) -> tuple[list[bytes], list[dict]]:
    """参考图锚 + 清单：角色 + 主场景 + 道具全纳；同场非首镜追加上一镜成图。

    返回 (参考图字节列表, 清单)。清单落 `drama_shots.ref_manifest_json`，
    供 L1 契约断言「齐全 / status 合法 / 无 draft 混入」与复现排查。
    上限与「剔除非焦点正面图」由 ModelCapabilityProfile 决定。
    """
    out: list[bytes] = []
    manifest: list[dict] = []
    cache: dict[tuple[int, int], bytes] = {}
    did = drama_id or shot.drama_id
    limit = int(getattr(capability, "ref_image_limit", _MAX_REF_IMAGES) or _MAX_REF_IMAGES)
    for source, obj, state in _ref_order(
            shot, assets, prev_shot, states, capability=capability)[:limit]:
        if source == "prev_shot":
            try:
                data = Path(obj.image_path).read_bytes()
            except OSError:
                continue
            if not data:
                continue
            data = _fit_ref_to_aspect(data, aspect)
            out.append(data)
            manifest.append({
                "source": "prev_shot", "asset_id": None, "shot_id": int(obj.id),
                "hash": sha256_short(data), "status": obj.image_status,
            })
            continue
        asset = obj
        data = _asset_ref(did, asset, aspect, cache, state=state)
        if not data:
            continue
        out.append(data)
        entry: dict = {
            "source": source, "asset_id": int(asset.id), "shot_id": None,
            "hash": sha256_short(data),
            "status": (str(getattr(state, "image_status", "") or "")
                       or getattr(asset, "status", "")),
        }
        if state is not None:  # W78：记下用的是哪一版状态图，便于复现与追溯
            entry["state_id"] = int(state.id)
            entry["state_version"] = int(state.version or 1)
            entry["state_key"] = str(state.state_key or "")
            entry["state_label"] = state.label
        manifest.append(entry)
    return out, manifest


def ref_images_for_shot(
    shot: DramaShot, assets: dict[int, DramaAsset], *, drama_id: str = "",
    aspect: str = "9:16", prev_shot: DramaShot | None = None, states: dict | None = None,
    capability=None,
) -> list[bytes]:
    """兼容入口：只取参考图字节，不返回清单。"""
    return ref_images_and_manifest(
        shot, assets, drama_id=drama_id, aspect=aspect, prev_shot=prev_shot,
        states=states, capability=capability,
    )[0]


async def load_assets(drama_id: str) -> dict[int, DramaAsset]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
        return {a.id: a for a in rows}


async def _load_assets(drama_id: str) -> dict[int, DramaAsset]:
    """向后兼容别名。"""
    return await load_assets(drama_id)


# ---------------------------------------------------------------------------
# W205（契约 §A.3）：分镜提示词的「生成输出 / 人工稿」分离
#   effective = override.strip() or AI 计算稿
#   生成路径只写 image_prompt/video_prompt，永不写、永不清空 override
# ---------------------------------------------------------------------------

async def load_prompt_overrides(s, shot_id: int) -> tuple[str, str]:
    """读本镜人工 override（列未建/为空都返回空串）。"""
    from .content_versions import load_prompt_overrides as _load

    return await _load(s, int(shot_id))


def effective_prompt(ai_prompt: str, override: str | None) -> str:
    """生效稿：人工 override 非空即权威稿。"""
    text = str(override or "").strip()
    return text or str(ai_prompt or "")


async def record_prompt_version(
    s, *, drama_id: str, shot_id: int, image_prompt: str,
    video_prompt: str = "", task_id: str | None = None,
) -> None:
    """把当前生效稿记入内容版本（source=ai，同 hash 幂等，不写业务表）。

    失败只 warning：版本审计不能拖垮出图。
    """
    from .content_versions import ContentError, append_content_version

    try:
        await append_content_version(
            s, drama_id=drama_id, target_type="shot_prompts",
            target_id=str(int(shot_id)),
            content={"image_prompt": image_prompt, "video_prompt": video_prompt},
            source="ai", task_id=task_id, locked=False, write_business=False,
        )
    except ContentError as e:
        logger.info("[drama] 提示词版本未写入 shot=%s: %s", shot_id, e)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 提示词版本写入异常 shot=%s: %s: %s",
                       shot_id, type(e).__name__, e)


async def generate_shot_image(
    drama_id: str, owner_user_id: int | None, shot_id: int, project: DramaProject,
    seed_offset: int = 0, *, manual: bool = False,
) -> None:
    """生成单镜（一场一镜时为一场）分镜图；质检不合格按契约 §E 重试或 blocked。

    - IQ1 规格（坏文件/无法解码/分辨率/宽高比）→ 直接 `blocked`，**不自动重试**；
    - IQ5 同图复用 → 带原因自动重试（新 seed + 反重复提示），超单镜/整集上限 blocked；
    - IQ2/IQ3/文字字面覆盖率 → 只写 `image_qa_json`（warn），不阻断不重试；
    - `manual=True`（人工重跑）只出一张：不增自动重试计数，但照常记账；
    - 每次成功产出都写 `drama_shot_candidates`（按 attempt 唯一），blocked 也保留候选。
    """
    from ...ai.factory import get_image_provider
    from ...ai.image_context import media_gen_context

    with media_gen_context(drama_id=drama_id, request_key=f"shot_{shot_id}", kind="shot"):
        image_provider = get_image_provider()
    factory = get_session_factory()
    aspect = project.aspect_ratio or "9:16"
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        assets = await load_assets(drama_id)
        # W78：本镜锁定哪一版状态图（映射为空 → default 当前版本）
        shot_states = asset_states.resolve_shot_states(
            shot, await asset_states.load_states(drama_id),
        )
        prev = (await s.execute(
            select(DramaShot).where(
                DramaShot.episode_id == shot.episode_id, DramaShot.idx == shot.idx - 1,
            )
        )).scalar_one_or_none()
        try:
            await check_budget(s, drama_id)
        except DramaBudgetExceeded as e:
            # W219：预算耗尽也走结构化 blocked（前端不再解析 error 文本）
            set_shot_blocked(shot, "budget_blocked", str(e))
            await s.commit()
            logger.warning("[drama] 预算耗尽，本镜 blocked shot=%s: %s", shot_id, e)
            return
        from . import model_capabilities

        capability = model_capabilities.resolve_video_profile()
        prompt = build_image_prompt(project, shot, assets, states=shot_states,
                                    capability=capability)
        refs: list[bytes] = []
        manifest: list[dict] = []
        ref_candidates = 0
        if image_provider is not None and image_provider.supports_ref_images():
            ref_candidates = len(_ref_order(shot, assets, prev, shot_states,
                                            capability=capability))
            refs, manifest = await asyncio.to_thread(
                ref_images_and_manifest, shot, assets,
                drama_id=drama_id, aspect=aspect, prev_shot=prev, states=shot_states,
                capability=capability,
            )
        # G1 分镜图前自检：L0（scene 模式 0 参考图 / 参考图坏图）阻断本镜出图
        from .script import shot_mode
        issues = precheck.check_before_image(
            scene_mode=shot_mode() == "scene", ref_images=refs,
            truncated=ref_candidates > len(refs),
        ) if image_provider is not None else []
        shot.preflight_warn_json = precheck.merge_warnings(
            shot.preflight_warn_json, issues,
        )
        blocked = [i for i in issues if i.get("kind") == "L0"]
        if blocked:
            shot.image_status = "failed"
            shot.error = "生成前自检未通过：" + "；".join(
                f"{i['where']}：{i['msg']}" for i in blocked
            )
            await s.commit()
            logger.warning("[drama] 分镜图自检阻断 shot=%s: %s", shot_id, shot.error)
            return
        ref_digest = "|".join(
            f"{m.get('state_id') or 0}:{m.get('hash') or ''}" for m in manifest
        )
        shot.image_prompt = prompt          # AI 计算稿（永不写 override）
        shot.ref_manifest_json = jdump(manifest)
        shot.image_status = "pending"
        # W205：人工 override 优先；AI 稿仍留在 image_prompt，供「回到 AI 稿」
        img_override, vid_override = await load_prompt_overrides(s, shot.id)
        base_prompt = effective_prompt(prompt, img_override)
        await record_prompt_version(
            s, drama_id=drama_id, shot_id=int(shot.id), image_prompt=base_prompt,
            video_prompt=effective_prompt(shot.video_prompt or "", vid_override),
        )
        episode_id = str(shot.episode_id)
        shot_idx = int(shot.idx or 0)
        shot_asset_ids = jload(shot.asset_ids_json, []) or []
        await s.commit()

    if image_provider is None:
        await _mark_shot_image_failed(shot_id, "未配置图片模型")
        return
    image_model = getattr(image_provider, "model", "") or "image"
    provider_name = str(getattr(image_provider, "provider", "") or "")
    if provider_name == "libtv":
        image_model = f"libtv:{image_model}"

    # 质检上下文（一次取够）：角色 id 决定「多人同框」上限，其它镜签名供 IQ5 比对
    async with factory() as s:
        character_ids = await image_qa.shot_character_ids(s, drama_id)
        refs_sig = await image_qa.references_for_shot(s, drama_id, shot_id)
    limits = image_qa.limits_for(shot_asset_ids, character_ids)

    base_path = Path(settings.DATA_DIR) / "drama" / drama_id / "shots"
    base_path.mkdir(parents=True, exist_ok=True)
    fixed_path = base_path / f"shot_{shot_id}.png"

    retry_round = 0
    retry_hint = ""
    while True:
        async with factory() as s:
            # W207：本次是「这镜第几次出图」——成功/失败记账必须用同一个 attempt
            attempt = await next_attempt(
                s, drama_id=drama_id, object_type="shot",
                object_id=str(shot_id), kind="image",
            )
        # W181：成本预检必须在**上游提交之前**——否则会先花钱出图、再在记账处抛错。
        try:
            # W221：按**本次实际发出的参考图张数**计价（base + per_ref_image × len(refs)），
            # 不能用 _MAX_REF_IMAGES 上限估算——少送一张就少一分，估算会多记。
            bill = assert_image_cost_known(
                image_provider, calls=1, ref_images=len(refs or []))
        except DramaCostUnknownError as e:
            await _mark_shot_image_failed(shot_id, str(e))
            raise
        prompt_used = base_prompt + retry_hint
        seed = stable_hash(drama_id, episode_id, shot_idx, ref_digest,
                           seed_offset + retry_round)
        try:
            with media_gen_context(
                drama_id=drama_id, request_key=f"shot_{shot_id}", kind="shot",
            ):
                data = await image_provider.generate(
                    prompt_used, aspect_ratio=aspect, ref_images=refs or None,
                )
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            await _mark_shot_image_failed(shot_id, error)
            # W207：上游失败也要落账（credits=0、refund 仅供对账）
            await _record_shot_image_outcome(
                drama_id, shot_id, model=image_model, owner_user_id=owner_user_id,
                attempt=attempt, output_ok=False, upstream_status="failed",
                terminal=False, bill=None, reason=f"出图异常：{error}",
            )
            return
        if not data:
            await _mark_shot_image_failed(shot_id, "上游返回空产物")
            await _record_shot_image_outcome(
                drama_id, shot_id, model=image_model, owner_user_id=owner_user_id,
                attempt=attempt, output_ok=False, upstream_status="failed",
                terminal=False, bill=None, reason="上游返回空产物（0 字节）",
            )
            return

        # 落盘：候选文件按 attempt 保留历史，固定路径只作当前指针
        try:
            cand_path = image_qa.candidate_path(drama_id, shot_id, attempt, data)
            cand_path.write_bytes(data)
            fixed_path.write_bytes(data)
        except OSError as e:
            await _mark_shot_image_failed(shot_id, f"产物落盘失败：{e}")
            await _record_shot_image_outcome(
                drama_id, shot_id, model=image_model, owner_user_id=owner_user_id,
                attempt=attempt, output_ok=False, upstream_status="failed",
                terminal=False, bill=None, reason=f"产物落盘失败：{type(e).__name__}: {e}",
            )
            return

        # W213：确定性质检（IQ1/IQ5 判 fail，IQ2/IQ3/文字只 warn）
        qa = await asyncio.to_thread(
            image_qa.evaluate_image, str(cand_path),
            prompt=prompt_used, references=refs_sig,
        )
        prompt_hash = "sha256:" + sha256_short((prompt_used + "|" + ref_digest).encode())
        qa_payload = qa.as_dict(
            prompt_hash=prompt_hash,
            ref_manifest_hash=("sha256:" + sha256_short(ref_digest.encode())
                               if ref_digest else ""),
            model=image_model,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

        retry_allowed = False
        retry_reason = ""
        async with factory() as s:
            shot = await s.get(DramaShot, shot_id)
            if shot is None:
                return
            shot.image_qa_json = jdump(qa_payload)
            if qa.status == "fail":
                shot.image_path = str(cand_path)
                shot.image_seed = seed
                codes = ",".join(qa.codes) or "unknown"
                episode = await s.get(DramaEpisode, episode_id)
                shot_before = int(shot.image_attempt or 0)
                ep_before = int(episode.quality_retry_count or 0) if episode else 0
                retry_allowed = bool(
                    not manual and qa.retryable
                    and shot_before < int(limits["per_shot"])
                    and ep_before < int(limits["per_episode"])
                )
                # 本次产出照常计费（quality_rejected，契约 §D.1）
                try:
                    await record_media_generation(
                        s, drama_id=drama_id, episode_id=episode_id, stage="shots",
                        model=image_model, kind="image", bill=bill, output_ok=True,
                        quality_ok=False, object_type="shot", object_id=str(shot_id),
                        attempt=attempt, owner_user_id=owner_user_id,
                        calls=1, chars=1, reason=f"图像质检不合格：{codes}",
                    )
                except Exception as e:  # noqa: BLE001 - 记账失败不改变质检结论
                    logger.warning("[drama] 质检失败记账异常 shot=%s: %s: %s",
                                   shot_id, type(e).__name__, e)
                await image_qa.record_candidate(
                    s, drama_id=drama_id, episode_id=episode_id, shot_id=shot_id,
                    attempt=attempt, path=str(cand_path), key=None,
                    prompt_hash=prompt_hash, model=image_model, qa=qa_payload,
                    status="qa_failed",
                )
                if retry_allowed:
                    await image_qa.bump_retry_counters(
                        s, shot_id=shot_id, episode_id=episode_id,
                    )
                    shot.image_status = "pending"
                    shot.error = None
                    retry_reason = ("；上一张与其它镜头画面重复（同图复用），"
                                    "本次必须更换机位/景别/人物姿态与背景构图，"
                                    "不得复用同一张画面。")
                else:
                    # 最后一次也计数（契约 §E.2）；人工重跑不计
                    if not manual:
                        await image_qa.bump_retry_counters(
                            s, shot_id=shot_id, episode_id=episode_id,
                        )
                    if not qa.retryable:
                        code = "image_qa_spec_failed"
                    elif manual:
                        code = "qa_failed_manual"
                    elif shot_before >= int(limits["per_shot"]):
                        code = "qa_retry_exhausted"
                    else:
                        code = "episode_retry_exhausted"
                    set_shot_blocked(shot, code, codes)
                await s.commit()
                if retry_allowed:
                    retry_round += 1
                    retry_hint = retry_reason
                    logger.warning(
                        "[drama] 图像质检不合格，自动重试 shot=%s attempt=%s codes=%s",
                        shot_id, attempt, codes,
                    )
                    continue
                logger.warning(
                    "[drama] 图像质检不合格，已 blocked shot=%s attempt=%s codes=%s: %s",
                    shot_id, attempt, codes, shot.error,
                )
                return

            # pass / warn / unknown / skipped
            quality_ok = None if qa.status in ("unknown", "skipped") else True
            try:
                await record_media_generation(
                    s, drama_id=drama_id, episode_id=episode_id, stage="shots",
                    model=image_model, kind="image", bill=bill, output_ok=True,
                    quality_ok=quality_ok, object_type="shot", object_id=str(shot_id),
                    attempt=attempt, owner_user_id=owner_user_id, calls=1, chars=1,
                )
            except Exception as e:  # noqa: BLE001 - 记账失败不得吞掉已出的图
                logger.warning("[drama] 分镜图记账失败 shot=%s: %s: %s",
                               shot_id, type(e).__name__, e)
            await image_qa.record_candidate(
                s, drama_id=drama_id, episode_id=episode_id, shot_id=shot_id,
                attempt=attempt, path=str(cand_path), key=None,
                prompt_hash=prompt_hash, model=image_model, qa=qa_payload,
                status=("qa_passed" if qa.status == "pass" else "generated"),
            )
            shot.image_path = str(fixed_path)
            shot.image_seed = seed
            shot.image_status = "ready"
            shot.error = None
            await s.commit()
        break

    # 后台归档，失败不影响出片（本地文件保留）
    archive_in_background(
        drama_id, "image", fixed_path, filename=fixed_path.name,
        on_key=lambda k: set_shot_key(shot_id, "image_key", k),
    )


async def _record_shot_image_outcome(
    drama_id: str, shot_id: int, *, model: str, owner_user_id: int | None,
    attempt: int, output_ok: bool, upstream_status: str | None = None,
    terminal: bool = False, bill=None, reason: str = "",
) -> None:
    """W207：分镜图失败的兜底记账（独立 session，失败只 warning，不影响失败标记）。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            shot = await s.get(DramaShot, shot_id)
            await record_media_generation(
                s, drama_id=drama_id, episode_id=(shot.episode_id if shot else None),
                stage="shots", model=model, kind="image", bill=bill,
                output_ok=output_ok, upstream_status=upstream_status,
                object_type="shot", object_id=str(shot_id), attempt=attempt,
                owner_user_id=owner_user_id, calls=1, chars=1,
                terminal=terminal, reason=reason,
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001 - 账本写失败不能掩盖真实生成结论
        logger.warning("[drama] 分镜图失败记账异常 shot=%s: %s: %s",
                       shot_id, type(e).__name__, e)


async def _mark_shot_image_failed(shot_id: int, error: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is not None:
            shot.image_status = "failed"
            shot.error = (error or "")[:500]
            await s.commit()


async def generate_episode_shots(
    drama_id: str, owner_user_id: int | None, episode_id: str, project: DramaProject,
) -> dict:
    """逐镜生成分镜图（并发受 DRAMA_IMAGE_CONCURRENCY；stale/失败优先，ready 跳过）。"""
    from ...db.models import DramaEpisode

    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        try:
            await check_budget(s, drama_id)
        except DramaBudgetExceeded as e:
            blocked_n = 0
            for shot in shots:
                if shot.image_status in ("pending", "failed", "stale"):
                    set_shot_blocked(shot, "budget_blocked", str(e))
                    blocked_n += 1
            await s.commit()
            logger.warning("[drama] 预算耗尽，整集分镜 blocked ep=%s n=%s: %s",
                           episode_id, blocked_n, e)
            return {"done": 0, "failed": 0, "blocked": blocked_n,
                    "total": len(shots), "budget_blocked": True}

    todo = [s for s in shots if s.image_status in ("pending", "failed", "stale")]
    if todo:
        # W181：整批预检先于任何上游提交。多张 + 单价缺失 → 直接拒绝（override 只放行单张），
        # 这样批量路径不会「一张张都被允许」而绕过 fail-closed。
        from ...ai.factory import get_image_provider
        from ...ai.image_context import media_gen_context

        with media_gen_context(drama_id=drama_id, request_key="episode_shots_preflight",
                               kind="shot"):
            provider_obj = get_image_provider()
        if provider_obj is not None:
            assert_image_cost_known(provider_obj, calls=len(todo))
    concurrency = max(1, int(settings.DRAMA_IMAGE_CONCURRENCY))
    sem = asyncio.Semaphore(concurrency)

    async def _run(shot: DramaShot) -> None:
        async with sem:
            await generate_shot_image(drama_id, owner_user_id, shot.id, project)

    await asyncio.gather(*[_run(s) for s in todo], return_exceptions=True)

    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        episode = await s.get(DramaEpisode, episode_id)
        ready = sum(1 for x in latest if x.image_status == "ready")
        failed = sum(1 for x in latest if x.image_status == "failed")
        blocked = sum(1 for x in latest if x.image_status == "blocked")
        total = len(latest)
        if (total and ready / total >= 0.9 and failed == 0 and blocked == 0
                and episode is not None):
            episode.status = "shots_ready"
        if episode is not None:
            episode.error = None
        await s.commit()
    return {"done": ready, "failed": failed, "blocked": blocked, "total": total}

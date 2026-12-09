"""分镜图生成：一致性三锚定（文字锚 + seed 锚 + 参考图锚）+ 并发（§8.3）。"""
from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaProject, DramaShot
from ...db.session import get_session_factory
from .archive import archive_in_background, set_shot_key
from .prompts import CAMERA_MAP, EMOTION_MAP, STYLE_BASE
from .usage import check_budget, estimate_cost, record_usage
from . import asset_states
from . import precheck
from .util import aspect_size, fit_image_to, jdump, jload, sha256_short, stable_hash

logger = logging.getLogger(__name__)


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


def single_focus_clause(focus_name: str = "") -> str:
    """单焦点约束（实测必需：同框两个以上清晰角色，模型必然复制同一个人）。

    一场一镜的 25–30 秒长镜头里出现复制人物即判废，因此 image / video prompt 都要带。
    """
    who = f"「{focus_name}」" if focus_name else "唯一主角"
    return (
        f"单焦点：画面只允许 {who} 一人清晰完整，其他在场人物一律虚化、只留背影或剪影，"
        "不得给面部细节；严禁出现两个及以上清晰人物，严禁同一人物复制出现"
        "（同框重复、镜像复制、多胞胎式重复、画面里出现两个一模一样的角色）"
    )


def build_image_prompt(
    project: DramaProject, shot: DramaShot, assets: dict[int, DramaAsset],
    *, scene_mode: bool | None = None, states: dict | None = None,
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
            if scene_mode:
                parts.append(f"角色「{asset.name}」{clause}：外观、服装以参考图为准，不得改换")
            else:
                parts.append(f"角色「{asset.name}」外观{clause}：{body}")
        elif asset.kind == "prop":
            parts.append(f"道具「{asset.name}」{clause}：{body}")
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
        parts.append("构图：同一空间内连续布景，不拼接、不叠多视图、不加文字与标注")
    parts.append(single_focus_clause(focus_character_name(shot, assets)))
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


def _ref_order(
    shot: DramaShot, assets: dict[int, DramaAsset], prev_shot: DramaShot | None,
    states: dict | None = None,
):
    """参考图优先级：角色 > 场景 > 上一镜成图（链式） > 道具。

    返回 (来源, 资产/分镜, 状态版本或 None)——状态版本决定用哪张图。
    """
    order: list[tuple[str, object, object]] = []
    scene = assets.get(shot.scene_asset_id) if shot.scene_asset_id else None
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is not None and asset.kind == "character":
            order.append(("character", asset, _state_of(states, asset.id)))
    if scene is not None and scene.kind == "scene":
        order.append(("scene", scene, _state_of(states, scene.id)))
    if prev_shot is not None and (prev_shot.image_path or "").strip():
        prev_path = Path(prev_shot.image_path)
        if prev_path.is_file() and (prev_shot.image_status or "") in _REF_OK_STATUS:
            order.append(("prev_shot", prev_shot, None))
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is not None and asset.kind == "prop":
            order.append(("prop", asset, _state_of(states, asset.id)))
    return order


def ref_images_and_manifest(
    shot: DramaShot, assets: dict[int, DramaAsset], *, drama_id: str = "",
    aspect: str = "9:16", prev_shot: DramaShot | None = None, states: dict | None = None,
) -> tuple[list[bytes], list[dict]]:
    """参考图锚 + 清单：角色 + 主场景 + 道具全纳；同场非首镜追加上一镜成图。

    返回 (参考图字节列表, 清单)。清单落 `drama_shots.ref_manifest_json`，
    供 L1 契约断言「齐全 / status 合法 / 无 draft 混入」与复现排查。
    """
    out: list[bytes] = []
    manifest: list[dict] = []
    cache: dict[tuple[int, int], bytes] = {}
    did = drama_id or shot.drama_id
    for source, obj, state in _ref_order(shot, assets, prev_shot, states)[:_MAX_REF_IMAGES]:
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
) -> list[bytes]:
    """兼容入口：只取参考图字节，不返回清单。"""
    return ref_images_and_manifest(
        shot, assets, drama_id=drama_id, aspect=aspect, prev_shot=prev_shot, states=states,
    )[0]


async def load_assets(drama_id: str) -> dict[int, DramaAsset]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
        return {a.id: a for a in rows}


async def _load_assets(drama_id: str) -> dict[int, DramaAsset]:
    """向后兼容别名。"""
    return await load_assets(drama_id)


async def generate_shot_image(
    drama_id: str, owner_user_id: int | None, shot_id: int, project: DramaProject,
    seed_offset: int = 0,
) -> None:
    """生成单镜（一场一镜时为一场）分镜图。失败标 failed，不抛。

    参考图清单与 seed 在本函数内**一次性**确定：
    - seed 纳入全部参考图内容 hash → 上游重出图/换参考图后 seed 必变，不复用旧构图；
    - 清单落 `ref_manifest_json`，L1 契约可断言齐全性与 status 合法性。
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
        await check_budget(s, drama_id)
        prompt = build_image_prompt(project, shot, assets, states=shot_states)
        refs: list[bytes] = []
        manifest: list[dict] = []
        candidates = 0
        if image_provider is not None and image_provider.supports_ref_images():
            candidates = len(_ref_order(shot, assets, prev, shot_states))
            refs, manifest = await asyncio.to_thread(
                ref_images_and_manifest, shot, assets,
                drama_id=drama_id, aspect=aspect, prev_shot=prev, states=shot_states,
            )
        # G1 分镜图前自检：L0（scene 模式 0 参考图 / 参考图坏图）阻断本镜出图
        from .script import shot_mode
        issues = precheck.check_before_image(
            scene_mode=shot_mode() == "scene", ref_images=refs,
            truncated=candidates > len(refs),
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
        seed = stable_hash(drama_id, shot.episode_id, shot.idx, ref_digest, seed_offset)
        shot.image_prompt = prompt
        shot.image_seed = seed
        shot.ref_manifest_json = jdump(manifest)
        shot.image_status = "pending"
        await s.commit()

    if image_provider is None:
        await _mark_shot_image_failed(shot_id, "未配置图片模型")
        return
    try:
        with media_gen_context(drama_id=drama_id, request_key=f"shot_{shot_id}", kind="shot"):
            data = await image_provider.generate(
                prompt, aspect_ratio=aspect, ref_images=refs or None,
            )
    except Exception as e:  # noqa: BLE001
        await _mark_shot_image_failed(shot_id, f"{type(e).__name__}: {e}")
        return

    base = Path(settings.DATA_DIR) / "drama" / drama_id / "shots"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"shot_{shot_id}.png"
    path.write_bytes(data)
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        shot.image_path = str(path)
        shot.image_status = "ready"
        shot.error = None
        image_model = getattr(image_provider, "model", "") or "image"
        if getattr(image_provider, "provider", "") == "libtv":
            image_model = f"libtv:{image_model}"
            cost = 0.0  # LibTV 消耗站内积分而非人民币，不按 CNY 单价估算
        else:
            cost = estimate_cost("image", chars=0, calls=1, model=image_model)
        await record_usage(
            s, drama_id=drama_id, episode_id=shot.episode_id, stage="shots", model=image_model,
            kind="image", calls=1, chars=1, cost_cny=cost, owner_user_id=owner_user_id,
        )
        await s.commit()
    # 后台归档，失败不影响出片（本地文件保留）
    archive_in_background(
        drama_id, "image", path, filename=path.name,
        on_key=lambda k: set_shot_key(shot_id, "image_key", k),
    )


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
        await check_budget(s, drama_id)

    todo = [s for s in shots if s.image_status in ("pending", "failed", "stale")]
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
        total = len(latest)
        if total and ready / total >= 0.9 and failed == 0 and episode is not None:
            episode.status = "shots_ready"
        if episode is not None:
            episode.error = None
        await s.commit()
    return {"done": ready, "failed": failed, "total": total}

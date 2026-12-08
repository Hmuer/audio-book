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
from .util import aspect_size, jload, sha256_short, stable_hash

logger = logging.getLogger(__name__)


_SCENE_TYPE_HINT = {
    "interior": "内景：室内光源，注意门窗与室内陈设的空间关系",
    "exterior": "外景：自然光与天气，注意环境纵深与背景层次",
}


def _locked(asset: DramaAsset) -> str:
    return jload(asset.desc_json, {}).get("locked_prompt") or asset.name


def build_image_prompt(
    project: DramaProject, shot: DramaShot, assets: dict[int, DramaAsset],
    *, scene_mode: bool | None = None,
) -> str:
    """文字锚（§8.3）：风格基底 + 本场核心瞬间 + 空间约束 + 角色/道具锁定 + 情绪/机位。

    scene 模式（一场一镜）下**不复述角色外观**：有参考图时冗长外观描述会与参考图抢
    权重，反而让模型重设角色。此时角色只保留名字与「外观以参考图为准」。
    """
    if scene_mode is None:
        from .script import shot_mode  # 延迟导入：script 反向依赖本模块的常量

        scene_mode = shot_mode() == "scene"
    parts = [STYLE_BASE.format(style=project.style or "2D国漫厚涂")]
    parts.append("本场核心瞬间：" + (shot.scene_desc or ""))

    scene = assets.get(shot.scene_asset_id) if shot.scene_asset_id else None
    if scene is not None and scene.kind == "scene":
        profile = jload(scene.profile_json, {})
        parts.append(f"场景「{scene.name}」：{_locked(scene)}")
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
        if asset.kind == "character":
            if scene_mode:
                parts.append(f"角色「{asset.name}」：外观、服装以参考图为准，不得改换")
            else:
                parts.append(f"角色「{asset.name}」外观：{_locked(asset)}")
        elif asset.kind == "prop":
            parts.append(f"道具「{asset.name}」：{_locked(asset)}")
        elif asset.kind == "scene":
            parts.append(f"场景「{asset.name}」：{_locked(asset)}")

    parts.append("情绪：" + EMOTION_MAP.get(shot.emotion or "calm", "平静"))
    parts.append("镜头：" + CAMERA_MAP.get(shot.camera_move or "static", "固定机位"))
    if scene_mode:
        parts.append("构图：单人/多人同处同一空间，不拼接、不叠多视图、不加文字与标注")
    return "。".join(p for p in parts if p)


_MAX_REF_IMAGES = 4  # 参考图硬上限：多图会互相抢权重


def _fit_ref_to_aspect(data: bytes, aspect: str) -> bytes:
    """把参考图等比缩放+留白到目标画幅（不裁切，避免切掉头/脚）。失败返回原图。"""
    w, h = aspect_size(aspect)
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
                "-vf", (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=white"),
                "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
            ],
            input=data, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return data
    return proc.stdout if proc.returncode == 0 and proc.stdout else data


def _asset_ref(
    drama_id: str, asset: DramaAsset, aspect: str, cache: dict[int, bytes],
) -> bytes | None:
    """读单个资产的参考图字节（按画幅拟合，落缓存文件避免反复 ffmpeg）。"""
    if asset.id in cache:
        return cache[asset.id]
    path = (asset.image_path or "").strip()
    if not path:
        return None
    src = Path(path)
    if not src.is_file():
        return None
    status = str(getattr(asset, "status", "") or "")
    if status and status != "ready":
        return None
    w, h = aspect_size(aspect)
    out = Path(settings.DATA_DIR) / "drama" / drama_id / "ref_cache" / f"{asset.id}_{w}x{h}.png"
    try:
        if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            data = out.read_bytes()
        else:
            data = _fit_ref_to_aspect(src.read_bytes(), aspect)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
    except OSError:
        return None
    cache[asset.id] = data
    return data


def ref_images_for_shot(
    shot: DramaShot, assets: dict[int, DramaAsset], *, drama_id: str = "",
    aspect: str = "9:16", prev_shot: DramaShot | None = None,
) -> list[bytes]:
    """参考图锚：出场角色 + 主场景 + 道具，全纳；同场非首镜追加上一镜成图（链式继承）。

    顺序即权重：角色 > 场景 > 上一镜 > 道具，硬上限 `_MAX_REF_IMAGES` 张。
    """
    order: list[DramaAsset] = []
    scene = assets.get(shot.scene_asset_id) if shot.scene_asset_id else None
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is not None and asset.kind == "character":
            order.append(asset)
    if scene is not None and scene.kind == "scene":
        order.append(scene)
    if prev_shot is not None and (prev_shot.image_path or "").strip():
        prev_path = Path(prev_shot.image_path)
        if prev_path.is_file() and (prev_shot.image_status or "") == "ready":
            order.append(DramaAsset(id=-1, image_path=str(prev_path), status="ready"))  # type: ignore[arg-type]
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is not None and asset.kind == "prop":
            order.append(asset)

    out: list[bytes] = []
    cache: dict[int, bytes] = {}
    for asset in order[:_MAX_REF_IMAGES]:
        data = _asset_ref(drama_id or shot.drama_id, asset, aspect, cache)
        if data:
            out.append(data)
    return out


async def _load_assets(drama_id: str) -> dict[int, DramaAsset]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
        return {a.id: a for a in rows}


async def generate_shot_image(
    drama_id: str, owner_user_id: int | None, shot_id: int, project: DramaProject,
    seed_offset: int = 0,
) -> None:
    """生成单镜分镜图（stale/失败重试入口）。失败标 failed，不抛。"""
    from ...ai.factory import get_image_provider

    image_provider = get_image_provider()
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        assets = await _load_assets(drama_id)
        prev = (await s.execute(
            select(DramaShot).where(
                DramaShot.episode_id == shot.episode_id, DramaShot.idx == shot.idx - 1,
            )
        )).scalar_one_or_none()
        await check_budget(s, drama_id)
        prompt = build_image_prompt(project, shot, assets)
        # seed 锚纳入「上一镜成图内容」：上游重出图后，本镜 seed 随之变化，避免沿用旧构图
        prev_hash = ""
        if prev is not None and (prev.image_path or "").strip():
            try:
                prev_bytes = Path(prev.image_path).read_bytes()
                prev_hash = sha256_short(prev_bytes)
            except OSError:
                prev_hash = ""
        seed = stable_hash(drama_id, shot.episode_id, shot.idx, prev_hash, seed_offset)
        shot.image_prompt = prompt
        shot.image_seed = seed
        shot.image_status = "pending"
        await s.commit()

    if image_provider is None:
        await _mark_shot_image_failed(shot_id, "未配置图片模型")
        return
    refs: list[bytes] = []
    if image_provider.supports_ref_images():
        async with factory() as s:
            shot = await s.get(DramaShot, shot_id)
            if shot is not None:
                assets = await _load_assets(drama_id)
                prev = (await s.execute(
                    select(DramaShot).where(
                        DramaShot.episode_id == shot.episode_id, DramaShot.idx == shot.idx - 1,
                    )
                )).scalar_one_or_none()
                refs = await asyncio.to_thread(
                    ref_images_for_shot, shot, assets,
                    drama_id=drama_id,
                    aspect=project.aspect_ratio or "9:16",
                    prev_shot=prev,
                )
    try:
        data = await image_provider.generate(
            prompt, aspect_ratio=project.aspect_ratio or "9:16", ref_images=refs or None,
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

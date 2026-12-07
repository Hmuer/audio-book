"""分镜图生成：一致性三锚定（文字锚 + seed 锚 + 参考图锚）+ 并发（§8.3）。"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaProject, DramaShot
from ...db.session import get_session_factory
from .archive import archive_in_background, set_shot_key
from .prompts import CAMERA_MAP, EMOTION_MAP, STYLE_BASE
from .usage import check_budget, estimate_cost, record_usage
from .util import jload, stable_hash

logger = logging.getLogger(__name__)


_SCENE_TYPE_HINT = {
    "interior": "内景：室内光源，注意门窗与室内陈设的空间关系",
    "exterior": "外景：自然光与天气，注意环境纵深与背景层次",
}


def _locked(asset: DramaAsset) -> str:
    return jload(asset.desc_json, {}).get("locked_prompt") or asset.name


def build_image_prompt(
    project: DramaProject, shot: DramaShot, assets: dict[int, DramaAsset],
) -> str:
    """文字锚（§8.3）：风格基底 + 画面描述 + 场景约束 + 角色/道具锁定描述 + 情绪/运镜。

    场景约束取主场景 `profile_json.action_constraints` / `reusable_positions`，按
    `scene_type` 追加内景/外景光线提示；道具只拼 `locked_prompt`，不附参考图。
    字段为空时跳过，兼容 outline 之前生成的旧资产。
    """
    parts = [STYLE_BASE.format(style=project.style or "2D国漫厚涂")]
    parts.append("画面：" + (shot.scene_desc or ""))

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
            parts.append(f"角色「{asset.name}」外观：{_locked(asset)}")
        elif asset.kind == "prop":
            # 道具只拼文字锚，不附参考图
            parts.append(f"道具「{asset.name}」：{_locked(asset)}")
        elif asset.kind == "scene":
            parts.append(f"场景「{asset.name}」：{_locked(asset)}")

    parts.append("情绪：" + EMOTION_MAP.get(shot.emotion or "calm", "平静"))
    parts.append("镜头：" + CAMERA_MAP.get(shot.camera_move or "static", "固定机位"))
    return "。".join(p for p in parts if p)


def ref_images_for_shot(shot: DramaShot, assets: dict[int, DramaAsset]) -> list[bytes]:
    """参考图锚：只取出场角色（character）的定妆图 bytes（场景/道具不作参考图）。"""
    out: list[bytes] = []
    for aid in jload(shot.asset_ids_json, []) or []:
        try:
            key = int(aid)
        except (TypeError, ValueError):
            continue
        asset = assets.get(key)
        if asset is None or asset.kind != "character" or not asset.image_path:
            continue
        try:
            p = Path(asset.image_path)
            if p.is_file():
                out.append(p.read_bytes())
        except OSError:
            continue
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
        await check_budget(s, drama_id)
        prompt = build_image_prompt(project, shot, assets)
        seed = stable_hash(drama_id, shot.episode_id, shot.idx, seed_offset)
        shot.image_prompt = prompt
        shot.image_seed = seed
        shot.image_status = "pending"
        await s.commit()

    if image_provider is None:
        await _mark_shot_image_failed(shot_id, "未配置图片模型")
        return
    refs = []
    if image_provider.supports_ref_images():
        async with factory() as s:
            shot = await s.get(DramaShot, shot_id)
            if shot is not None:
                assets = await _load_assets(drama_id)
                refs = ref_images_for_shot(shot, assets)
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

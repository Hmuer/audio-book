"""资产定妆图（§8.2）：本阶段不再调用 LLM，也不再增删 `drama_assets` 行。

资产设定由 `outline` 阶段生成（§8.1.2–8.1.4）；这里只读取已有资产出定妆图：
- 出图范围：`kind=character` 与 `kind=scene` 且 `image_path` 为空的资产；
- `kind=prop` 不出图（`image_path` 恒为空，分镜图只用 locked_prompt 文字锚）；
- 角色音色推荐：只对 `voice_id` 为空的角色执行，不覆盖用户已选音色。
"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject
from ...db.session import get_session_factory
from .archive import archive_in_background, set_asset_key
from .usage import check_budget, estimate_cost, record_usage
from .util import jload, stable_hash
from . import voice_casting

logger = logging.getLogger(__name__)

_IMAGE_KINDS = ("character", "scene")


async def recommend_voice(gender: str, exclude: set[str]) -> str:
    """按性别从当前激活 TTS 音色库推荐一个音色（排除已用），不调 LLM。"""
    from ...ai.factory import get_tts

    try:
        voices = await get_tts().list_voices()
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 音色列表获取失败: %s: %s", type(e).__name__, e)
        return ""
    want = "male" if (gender or "unknown") == "male" else "female" if gender == "female" else None
    for v in voices:
        vid = str(v.get("id") or "")
        if not vid or vid in exclude:
            continue
        if want is None or (v.get("gender") or "") == want:
            return vid
    return ""


async def generate_asset_image(
    drama_id: str, owner_user_id: int | None, asset_id: int, project: DramaProject,
    seed_offset: int = 0,
) -> None:
    """生成单条资产定妆图（seed 固定；重生成增 seed_offset）。道具不出图。"""
    from ...ai.factory import get_image_provider

    factory = get_session_factory()
    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        if asset is None:
            return
        if asset.kind == "prop":
            raise ValueError("道具不出定妆图")
        await check_budget(s, drama_id)
        locked = jload(asset.desc_json, {}).get("locked_prompt") or asset.name
        prompt = f"动漫风格：{project.style or '2D国漫厚涂'}。角色/场景设定图：{locked}。干净背景、细节完整。"
        seed = stable_hash(drama_id, "asset", asset_id, seed_offset)
        await s.commit()

    image_provider = get_image_provider()
    if image_provider is None:
        raise RuntimeError("请先激活图片模型")
    try:
        data = await image_provider.generate(
            prompt, aspect_ratio=project.aspect_ratio or "9:16",
        )
    except Exception as e:  # noqa: BLE001
        async with factory() as s:
            asset = await s.get(DramaAsset, asset_id)
            if asset is not None:
                asset.status = "failed"
                await s.commit()
        raise RuntimeError(f"资产图生成失败：{type(e).__name__}: {e}") from e

    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        if asset is None:
            return
        path = await _save_local_image(drama_id, "assets", asset_id, data)
        asset.image_path = path
        asset.image_seed = seed
        asset.status = "imaged"
        image_model = getattr(image_provider, "model", "") or "image"
        cost = estimate_cost("image", chars=0, calls=1, model=image_model)
        await record_usage(
            s, drama_id=drama_id, episode_id=None, stage="assets", model=image_model,
            kind="image", calls=1, chars=1, cost_cny=cost, owner_user_id=owner_user_id,
        )
        await s.commit()
    archive_in_background(
        drama_id, "asset", path, filename=Path(path).name,
        on_key=lambda k: set_asset_key(asset_id, k),
    )


async def generate_episode_assets(
    drama_id: str, owner_user_id: int | None, episode_id: str, project: DramaProject,
) -> dict:
    """`assets` 阶段：为角色/场景出定妆图（跳过已有图与道具）+ 角色音色推荐。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
        await check_budget(s, drama_id)

    todo = [a for a in rows if a.kind in _IMAGE_KINDS and not a.image_path]
    imaged = failed = 0
    for asset in todo:
        try:
            await generate_asset_image(drama_id, owner_user_id, asset.id, project)
            imaged += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.warning("[drama] 资产定妆图失败 asset=%s kind=%s: %s: %s",
                           asset.id, asset.kind, type(e).__name__, e)

    # 角色音色选角（按档案画像匹配；不覆盖用户已选；旁白音色排除）
    voice_assigned = 0
    narrator_assigned = ""
    async with factory() as s:
        chars = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
        used: set[str] = {project.narrator_voice_id or ""} - {""}
        used |= {a.voice_id for a in chars if a.voice_id}
        pending = [a for a in chars if not a.voice_id]

        proj_row = await s.get(DramaProject, drama_id)
        need_narrator = bool(
            proj_row is not None and not (proj_row.narrator_voice_id or "").strip()
        )
        voices: list[dict] = []
        if pending or need_narrator:
            from ...ai.factory import get_tts
            try:
                voices = await get_tts().list_voices()
            except Exception as e:  # noqa: BLE001
                logger.warning("[drama] 音色列表获取失败，跳过选角: %s: %s",
                               type(e).__name__, e)

        if pending and voices:
            items = [voice_casting.cast_item_from_asset(a) for a in pending]
            portraits = await voice_casting.build_portraits(items)
            for a in pending:
                portrait = portraits.get(a.id)
                if portrait is None:  # LLM 缺项时兜底
                    portrait = voice_casting.portrait_from_rules(
                        voice_casting.cast_item_from_asset(a)
                    )
                res = voice_casting.cast_voice(portrait, a.gender, voices, used)
                if res.voice_id:
                    a.voice_id = res.voice_id
                    a.voice_speed = round(float(res.speed), 2)
                    a.voice_pitch = round(float(res.pitch), 1)
                    used.add(res.voice_id)
                    voice_assigned += 1

        # 旁白：项目未指定时自动挑「书卷气/沉稳」音色（不与角色重复、不覆盖已有值）
        if need_narrator and voices:
            vid = voice_casting.pick_narrator(voices, used)
            if vid and proj_row is not None:
                proj_row.narrator_voice_id = vid
                used.add(vid)
                narrator_assigned = vid
        await s.commit()

    if narrator_assigned:
        logger.info("[drama] 自动分配旁白音色 narrative_voice=%s", narrator_assigned)

    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is not None:
            ep.status = "assets_ready"
            ep.error = None
            await s.commit()

    logger.info("[drama] assets 完成 drama=%s imaged=%d failed=%d voices=%d",
                drama_id[:8], imaged, failed, voice_assigned)
    return {
        "imaged": imaged, "failed": failed,
        "skipped_props": sum(1 for a in rows if a.kind == "prop"),
        "voice_assigned": voice_assigned,
        "narrator_assigned": narrator_assigned,
    }


async def _save_local_image(drama_id: str, sub: str, asset_id: int, data: bytes) -> str:
    from pathlib import Path

    base = Path(settings.DATA_DIR) / "drama" / drama_id / sub
    base.mkdir(parents=True, exist_ok=True)
    p = base / f"asset_{asset_id}.png"
    p.write_bytes(data)
    return str(p)

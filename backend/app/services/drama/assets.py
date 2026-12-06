"""角色 / 场景资产设定 + 定妆图 + 音色推荐（§8.2）。"""
from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel, Field

from ...core.config import settings
from ...db.models import DramaAsset, DramaProject
from ...db.session import get_session_factory
from .prompts import ASSET_PROMPT, ASSET_SYSTEM
from .util import jdump, stable_hash
from .usage import check_budget, estimate_cost, record_usage

logger = logging.getLogger(__name__)


class AssetSpec(BaseModel):
    name: str = ""
    gender: str = "unknown"
    desc: str = ""
    locked_prompt: str = ""


class AssetResult(BaseModel):
    characters: list[AssetSpec] = Field(default_factory=list)
    scenes: list[AssetSpec] = Field(default_factory=list)


def build_asset_prompt(project: DramaProject, synopsis: str, shots_brief: str) -> str:
    from .util import jload

    protagonist = jdump(jload(project.protagonist_json, {}))
    return ASSET_PROMPT.format(
        title=project.title or "",
        genre_major=project.genre_major or "",
        genre_minor=project.genre_minor or "",
        style=project.style or "2D国漫厚涂",
        protagonist=protagonist[:2000],
        synopsis=(synopsis or "")[:2000],
        shots_brief=shots_brief[:4000],
    )


def _validate_locked(prompt: str) -> bool:
    return 30 <= len((prompt or "").strip()) <= 80


async def generate_assets(llm, project: DramaProject, synopsis: str, shots_brief: str) -> AssetResult:
    prompt = build_asset_prompt(project, synopsis, shots_brief)
    last: Exception | None = None
    for attempt in range(3):
        try:
            result = await llm.chat_structured(
                prompt, AssetResult, system_prompt=ASSET_SYSTEM,
                temperature=0.5, max_tokens=6000, max_retries=1,
            )
            for a in result.characters + result.scenes:
                if not a.name.strip():
                    raise ValueError("资产名称为空")
                if not _validate_locked(a.locked_prompt):
                    a.locked_prompt = (a.desc or a.name or "未设定")[:80].strip() or "外观锚定描述占位，请编辑补充。"
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= 2:
                break
            await asyncio.sleep((2.0, 8.0)[attempt])
    assert last is not None
    raise RuntimeError(f"资产设定生成失败：{type(last).__name__}: {last}")


async def persist_assets(
    drama_id: str, owner_user_id: int | None, project: DramaProject, result: AssetResult,
) -> int:
    """落资产（先删旧资产整批替换），并登记 LLM 成本。"""
    from sqlalchemy import select

    factory = get_session_factory()
    async with factory() as s:
        await check_budget(s, drama_id)
        old = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
        for a in old:
            await s.delete(a)
        total = 0
        for spec in result.characters:
            s.add(DramaAsset(
                owner_user_id=owner_user_id, drama_id=drama_id, kind="character",
                name=(spec.name or "")[:128], gender=spec.gender,
                desc_json=jdump({"desc": spec.desc, "locked_prompt": spec.locked_prompt}),
                status="draft",
            ))
            total += 1
        for spec in result.scenes:
            s.add(DramaAsset(
                owner_user_id=owner_user_id, drama_id=drama_id, kind="scene",
                name=(spec.name or "")[:128], gender=None,
                desc_json=jdump({"desc": spec.desc, "locked_prompt": spec.locked_prompt}),
                status="draft",
            ))
            total += 1
        cost = estimate_cost("llm", chars=len(result.model_dump_json()))
        await record_usage(
            s, drama_id=drama_id, episode_id=None, stage="assets", model="llm",
            kind="llm", calls=1, chars=len(result.model_dump_json()), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    return total


async def recommend_voice(gender: str, exclude: set[str]) -> str:
    """按性别从当前激活 TTS 音色库推荐一个音色（排除已用），复用 voice_recommender 思路但不调 LLM。"""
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
    """生成单条资产定妆图（seed 固定；重生成增 seed_offset）。"""
    from ...ai.factory import get_image_provider

    factory = get_session_factory()
    async with factory() as s:
        asset = await s.get(DramaAsset, asset_id)
        if asset is None:
            return
        await check_budget(s, drama_id)
        from .util import jload
        locked = jload(asset.desc_json, {}).get("locked_prompt") or asset.name
        prompt = f"动漫风格：{project.style or '2D国漫厚涂'}。角色/场景设定图：{locked}。干净背景、细节完整。"
        seed = asset.image_seed if asset.image_seed is not None else stable_hash(drama_id, "asset", asset_id)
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
        cost = estimate_cost("image", chars=0, calls=1)
        await record_usage(
            s, drama_id=drama_id, episode_id=None, stage="assets", model="image",
            kind="image", calls=1, chars=1, cost_cny=cost, owner_user_id=owner_user_id,
        )
        await s.commit()


async def _save_local_image(drama_id: str, sub: str, asset_id: int, data: bytes) -> str:
    from pathlib import Path

    base = Path(settings.DATA_DIR) / "drama" / drama_id / sub
    base.mkdir(parents=True, exist_ok=True)
    p = base / f"asset_{asset_id}.png"
    p.write_bytes(data)
    return str(p)

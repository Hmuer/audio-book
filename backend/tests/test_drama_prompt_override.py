"""W205 / P2：分镜提示词 override（人工稿权威、AI 不覆盖、ready→stale）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from backend.app.db.models import DramaEpisode, DramaProject, DramaShot
from backend.app.db.session import get_session_factory
from backend.app.services.drama import content_versions as cv
from backend.app.services.drama import shots as shots_mod


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def shot(_isolate_data_dir):
    from backend.app.db.session import init_db

    await init_db()
    await cv.ensure_content_schema()
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_ov", owner_user_id=1, title="override",
                           style="2D", episodes_target=1, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id="ep_ov", owner_user_id=1, drama_id="d_ov", idx=1,
                           title="第1集", status="scripted",
                           created_at=_now(), updated_at=_now()))
        s.add(DramaShot(id=501, owner_user_id=1, drama_id="d_ov",
                        episode_id="ep_ov", idx=1, scene_no="1-1",
                        scene_desc="场景", duration_sec=10,
                        image_prompt="AI 图稿", video_prompt="AI 视频稿",
                        image_status="ready", video_status="ready",
                        asset_ids_json="[]", lines_json="[]"))
        await s.commit()
    return 501


async def _overrides(shot_id: int) -> tuple[str, str]:
    async with get_session_factory()() as s:
        row = (await s.execute(text(
            "SELECT image_prompt_override, video_prompt_override "
            "FROM drama_shots WHERE id=:i"), {"i": shot_id})).mappings().first()
    return (row["image_prompt_override"] or "", row["video_prompt_override"] or "")


def test_effective_prompt_override_wins():
    assert shots_mod.effective_prompt("AI 稿", "人工稿") == "人工稿"
    assert shots_mod.effective_prompt("AI 稿", "  ") == "AI 稿"
    assert shots_mod.effective_prompt("AI 稿", None) == "AI 稿"


@pytest.mark.asyncio
async def test_patch_shot_prompts_writes_override_and_stales(shot):
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_ov", target_type="shot_prompts", target_id=str(shot),
            content={"image_prompt": "人工图稿", "video_prompt": "人工视频稿"},
            source="human", expected_version=0,
        )
        await s.commit()
    img_ov, vid_ov = await _overrides(shot)
    assert img_ov == "人工图稿" and vid_ov == "人工视频稿"
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, shot)
        assert row.image_prompt == "AI 图稿"      # AI 计算稿原样保留
        assert row.video_prompt == "AI 视频稿"
        assert row.image_status == "stale" and row.video_status == "stale"
        ov = await shots_mod.load_prompt_overrides(s, shot)
        assert ov == ("人工图稿", "人工视频稿")
        cur = await cv.get_current(s, "d_ov", "shot_prompts", str(shot))
        assert cur["content"]["image_prompt"] == "人工图稿"


@pytest.mark.asyncio
async def test_ai_generation_never_overwrites_override(shot):
    """模拟 AI 出图：只写 image_prompt，override 保持人工稿。"""
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_ov", target_type="shot_prompts", target_id=str(shot),
            content={"image_prompt": "人工图稿", "video_prompt": ""},
            source="human", expected_version=0,
        )
        await s.commit()
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, shot)
        row.image_prompt = "AI 新算稿"          # AI 路径只写这列
        await s.commit()
    img_ov, _ = await _overrides(shot)
    assert img_ov == "人工图稿", "AI 绝不能覆盖人工 override"
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, shot)
        assert row.image_prompt == "AI 新算稿"


@pytest.mark.asyncio
async def test_ai_version_records_effective_prompt_idempotently(shot):
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_ov", target_type="shot_prompts", target_id=str(shot),
            content={"image_prompt": "人工图稿", "video_prompt": ""},
            source="human", expected_version=0,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await shots_mod.record_prompt_version(
            s, drama_id="d_ov", shot_id=shot, image_prompt="人工图稿",
        )
        await shots_mod.record_prompt_version(
            s, drama_id="d_ov", shot_id=shot, image_prompt="人工图稿",
        )
        await s.commit()
        page = await cv.list_versions(s, "d_ov", "shot_prompts", str(shot))
        cur = await cv.get_current(s, "d_ov", "shot_prompts", str(shot))
    # 人工 1 版 + AI 同 hash 幂等 → 仍然 1 版（effective 稿没变）
    assert page["total"] == 1
    assert cur["content"]["image_prompt"] == "人工图稿"
    img_ov, _ = await _overrides(shot)
    assert img_ov == "人工图稿"


@pytest.mark.asyncio
async def test_clear_override_returns_to_ai_prompt(shot):
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_ov", target_type="shot_prompts", target_id=str(shot),
            content={"image_prompt": "人工图稿", "video_prompt": "人工视频稿"},
            source="human", expected_version=0,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_ov", target_type="shot_prompts", target_id=str(shot),
            content={"image_prompt": "", "video_prompt": ""},
            source="human", expected_version=1,
        )
        await s.commit()
        cur = await cv.get_current(s, "d_ov", "shot_prompts", str(shot))
    img_ov, vid_ov = await _overrides(shot)
    assert img_ov == "" and vid_ov == ""
    # GET 返回的是**版本快照**（空串 = 回到 AI 稿）；生效稿由服务端解析
    assert cur["content"]["image_prompt"] == ""
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, shot)
        assert shots_mod.effective_prompt(row.image_prompt, img_ov) == "AI 图稿"

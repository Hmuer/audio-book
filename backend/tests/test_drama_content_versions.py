"""W205 / P1：内容版本核心（append / 冲突 409 / 回滚 / AI 幂等 / 锁定 / 七类内容）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from backend.app.db.models import (
    DramaAsset, DramaAssetState, DramaEpisode, DramaProject, DramaShot, DramaVolume,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import content_versions as cv


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def schema(_isolate_data_dir):
    from backend.app.db.session import init_db

    await init_db()          # 现有 create_all（P0 的表由它建；本模块兜底补列）
    await cv.ensure_content_schema()
    return True


async def _seed() -> dict:
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_cv", owner_user_id=1, title="版本测试",
                           style="2D国漫厚涂", episodes_target=2,
                           duration_target_sec=90, budget_cny=8.0, spent_cny=0.0,
                           outline_json=json.dumps({"synopsis": "旧梗概",
                                                    "selling_points": ["点1"]}),
                           created_at=_now(), updated_at=_now()))
        s.add(DramaAsset(id=101, owner_user_id=1, drama_id="d_cv", kind="character",
                         name="沈默", profile_json="{}", desc_json="{}",
                         status="imaged", created_at=_now(), updated_at=_now()))
        s.add(DramaAssetState(id=201, asset_id=101, state_key="default",
                              label="默认", locked_prompt="",
                              overrides_json="{}", image_status="ready",
                              version=1))
        s.add(DramaVolume(id="vol_cv_1", drama_id="d_cv", seq=1,
                          title="卷一", summary="旧卷纲", status="ready",
                          created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id="ep_cv_1", owner_user_id=1, drama_id="d_cv", idx=1,
                           title="第1集", logline="旧 logline",
                           outline_json=json.dumps({"logline": "旧集纲"}),
                           script_json=json.dumps({"hook": "旧钩子"}),
                           scenes_json=json.dumps([{"scene_no": "1-1"}]),
                           status="scripted", created_at=_now(), updated_at=_now()))
        s.add(DramaShot(id=401, owner_user_id=1, drama_id="d_cv",
                        episode_id="ep_cv_1", idx=1, scene_no="1-1",
                        scene_desc="场景", duration_sec=10,
                        image_prompt="AI 图提示词", video_prompt="AI 视频提示词",
                        image_status="ready", video_status="ready",
                        asset_ids_json="[101]", lines_json="[]"))
        await s.commit()
    return {"drama": "d_cv"}


# ------------------------------------------------------------- append/current --

@pytest.mark.asyncio
async def test_append_and_current_writes_business_table(schema):
    await _seed()
    async with get_session_factory()() as s:
        out = await cv.append_content_version(
            s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
            content={"title": "新卷一", "summary": "新卷纲"}, source="human",
            expected_version=0, edit_note="人工改",
        )
        await s.commit()
    assert out["version"] == 1 and out["locked"] is True
    assert out["content_hash"].startswith("sha256:")
    async with get_session_factory()() as s:
        v = await s.get(DramaVolume, "vol_cv_1")
        assert v.title == "新卷一" and v.summary == "新卷纲"
        cur = await cv.get_current(s, "d_cv", "volume_outline", "vol_cv_1")
        assert cur["version"] == 1 and cur["content"]["title"] == "新卷一"
        assert cur["etag"] == cv.make_etag(1, cur["content_hash"])


@pytest.mark.asyncio
async def test_conflict_when_expected_version_stale(schema):
    await _seed()
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
            content={"title": "v1", "summary": "s"}, source="human",
            expected_version=0,
        )
        await s.commit()
    async with get_session_factory()() as s:
        with pytest.raises(cv.ContentVersionConflict) as ei:
            await cv.append_content_version(
                s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
                content={"title": "v2", "summary": "s"}, source="human",
                expected_version=0,
            )
        assert ei.value.current_version == 1
        assert ei.value.status == 409


@pytest.mark.asyncio
async def test_missing_expected_version_is_required_only_in_route(schema):
    """服务层允许 None（AI 落库用），路由层强制要求（见 routes 测试）。"""
    await _seed()
    async with get_session_factory()() as s:
        out = await cv.append_content_version(
            s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
            content={"title": "ai", "summary": "s"}, source="ai",
            expected_version=None,
        )
        await s.commit()
    assert out["version"] == 1


@pytest.mark.asyncio
async def test_rollback_appends_new_version(schema):
    await _seed()
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
            content={"title": "v1", "summary": "一"}, source="human",
            expected_version=0,
        )
        await cv.append_content_version(
            s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
            content={"title": "v2", "summary": "二"}, source="human",
            expected_version=1,
        )
        await s.commit()
    async with get_session_factory()() as s:
        out = await cv.rollback_content(
            s, drama_id="d_cv", target_type="volume_outline",
            target_id="vol_cv_1", to_version=1, expected_version=2, edit_note="回到 v1",
        )
        await s.commit()
    assert out["version"] == 3 and out["source"] == "rollback"
    assert out["content"]["title"] == "v1"
    async with get_session_factory()() as s:
        v = await s.get(DramaVolume, "vol_cv_1")
        assert v.title == "v1"
        page = await cv.list_versions(s, "d_cv", "volume_outline", "vol_cv_1")
        assert [x["version"] for x in page["items"]] == [3, 2, 1]


# --------------------------------------------------------------- AI 幂等/锁定 --

@pytest.mark.asyncio
async def test_ai_same_hash_is_idempotent(schema):
    await _seed()
    async with get_session_factory()() as s:
        first = await cv.append_content_version(
            s, drama_id="d_cv", target_type="episode_outline",
            target_id="ep_cv_1",
            content={"title": "第1集", "logline": "同一份", "outline": {}},
            source="ai",
        )
        second = await cv.append_content_version(
            s, drama_id="d_cv", target_type="episode_outline",
            target_id="ep_cv_1",
            content={"title": "第1集", "logline": "同一份", "outline": {}},
            source="ai",
        )
        await s.commit()
    assert first["version"] == 1 and first["created"] is True
    assert second["version"] == 1 and second["created"] is False


@pytest.mark.asyncio
async def test_ai_blocked_by_human_lock_unless_forced(schema):
    await _seed()
    async with get_session_factory()() as s:
        await cv.append_content_version(
            s, drama_id="d_cv", target_type="episode_outline",
            target_id="ep_cv_1",
            content={"title": "人工", "logline": "人工稿", "outline": {}},
            source="human", expected_version=0, locked=True,
        )
        await s.commit()
    async with get_session_factory()() as s:
        with pytest.raises(cv.ContentLocked) as ei:
            await cv.append_content_version(
                s, drama_id="d_cv", target_type="episode_outline",
                target_id="ep_cv_1",
                content={"title": "AI", "logline": "AI 稿", "outline": {}},
                source="ai",
            )
        assert ei.value.status == 409
        forced = await cv.append_content_version(
            s, drama_id="d_cv", target_type="episode_outline",
            target_id="ep_cv_1",
            content={"title": "AI", "logline": "AI 稿", "outline": {}},
            source="ai", force_rewrite=True,
        )
        await s.commit()
    assert forced["version"] == 2 and forced["source"] == "ai"


# ------------------------------------------------------------------ 七类内容 --

@pytest.mark.asyncio
async def test_seven_target_types_are_editable(schema):
    await _seed()
    cases = [
        ("project_outline", "d_cv",
         {"title": "新标题", "logline": "新卖点", "theme": "新主题", "hook": "新钩子",
          "synopsis": "新梗概", "selling_points": ["点A"]}),
        ("asset_profile", "101",
         {"name": "沈默改", "profile": {"look": "短发"}, "desc": {"note": "改"},
          "gender": "female"}),
        ("asset_state", "201",
         {"label": "受伤", "locked_prompt": "绷带", "overrides": {"mood": "冷"}}),
        ("volume_outline", "vol_cv_1", {"title": "卷一改", "summary": "卷纲改"}),
        ("episode_outline", "ep_cv_1",
         {"title": "第1集改", "logline": "logline 改", "outline": {"k": 1}}),
        ("episode_script", "ep_cv_1",
         {"script": {"hook": "新钩子"}, "scenes": [{"scene_no": "1-2"}]}),
        ("shot_prompts", "401",
         {"image_prompt": "人工图稿", "video_prompt": "人工视频稿"}),
    ]
    async with get_session_factory()() as s:
        for target_type, target_id, content in cases:
            out = await cv.append_content_version(
                s, drama_id="d_cv", target_type=target_type, target_id=target_id,
                content=content, source="human", expected_version=0,
            )
            assert out["version"] == 1, target_type
        await s.commit()
    async with get_session_factory()() as s:
        for target_type, target_id, content in cases:
            cur = await cv.get_current(s, "d_cv", target_type, target_id)
            assert cur["version"] == 1, target_type
            for key in cv.REQUIRED_KEYS[target_type]:
                assert key in cur["content"], (target_type, key)


@pytest.mark.asyncio
async def test_invalid_content_rejected(schema):
    await _seed()
    async with get_session_factory()() as s:
        with pytest.raises(cv.ContentInvalid):
            await cv.append_content_version(
                s, drama_id="d_cv", target_type="volume_outline", target_id="vol_cv_1",
                content={"title": "只有标题"}, source="human", expected_version=0,
            )
        with pytest.raises(cv.ContentInvalid):
            await cv.append_content_version(
                s, drama_id="d_cv", target_type="episode_script",
                target_id="ep_cv_1", content={"script": {}, "scenes": []},
                source="human", expected_version=0,
            )

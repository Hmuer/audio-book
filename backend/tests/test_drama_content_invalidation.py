"""W205 / P2：下游失效传播矩阵 + 三选一决定（不删产物、不自动跑任务）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from backend.app.db.models import (
    DramaAsset, DramaEpisode, DramaProject, DramaShot, DramaVolume,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import content_invalidation as ci
from backend.app.services.drama import content_versions as cv


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def world(_isolate_data_dir, monkeypatch):
    from backend.app.core import config as cfgmod
    from backend.app.db.session import init_db

    await init_db()
    await cv.ensure_content_schema()
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VOLUME_SIZE", 2)  # 4 集 = 2 卷
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_inv", owner_user_id=1, title="失效测试",
                           style="2D", episodes_target=4, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           outline_json=json.dumps({"synopsis": "s",
                                                    "selling_points": ["p"]}),
                           created_at=_now(), updated_at=_now()))
        s.add(DramaAsset(id=101, owner_user_id=1, drama_id="d_inv",
                         kind="character", name="沈默", image_path="/tmp/a.png",
                         profile_json="{}", desc_json="{}", status="imaged",
                         created_at=_now(), updated_at=_now()))
        for seq in (1, 2):
            s.add(DramaVolume(id=f"vol_{seq}", drama_id="d_inv", seq=seq,
                              title=f"第{seq}卷", summary="卷纲", status="ready",
                              created_at=_now(), updated_at=_now()))
        for idx in (1, 2, 3, 4):
            s.add(DramaEpisode(id=f"ep_{idx}", owner_user_id=1, drama_id="d_inv",
                               idx=idx, title=f"第{idx}集", status="scripted",
                               script_json=json.dumps({"hook": f"钩子{idx}"}),
                               scenes_json=json.dumps([{"scene_no": f"{idx}-1"}]),
                               created_at=_now(), updated_at=_now()))
            s.add(DramaShot(id=100 + idx, owner_user_id=1, drama_id="d_inv",
                            episode_id=f"ep_{idx}", idx=1, scene_no=f"{idx}-1",
                            scene_desc="场景", duration_sec=10,
                            image_path=f"/tmp/shot_{idx}.png",
                            image_status="ready", video_status="ready",
                            image_prompt="AI", video_prompt="AI",
                            asset_ids_json="[101]" if idx in (1, 3) else "[]",
                            asset_state_map_json="{}", lines_json="[]"))
        await s.commit()
    return True


async def _save_and_invalidate(target_type: str, target_id: str, content: dict) -> dict:
    async with get_session_factory()() as s:
        out = await cv.append_content_version(
            s, drama_id="d_inv", target_type=target_type, target_id=target_id,
            content=content, source="human", expected_version=0,
        )
        plan = await ci.compute_affected(s, "d_inv", target_type, target_id)
        inv = await ci.create_invalidation(
            s, drama_id="d_inv", source_version_id=out["version"],
            source_target_type=target_type, source_target_id=target_id, plan=plan,
        )
        await s.commit()
    return inv


async def _ep(s, ep_id: str) -> dict:
    row = await s.get(DramaEpisode, ep_id)
    return json.loads(row.content_stale_json or "{}")


# --------------------------------------------------------------- 传播矩阵 --

@pytest.mark.asyncio
async def test_matrix_project_outline_marks_all(world):
    inv = await _save_and_invalidate("project_outline", "d_inv",
                                     {"synopsis": "新梗概", "selling_points": ["p"]})
    assert inv["affected_episode_ids"] == ["ep_1", "ep_2", "ep_3", "ep_4"]
    assert sorted(inv["affected_shot_ids"]) == [101, 102, 103, 104]
    async with get_session_factory()() as s:
        await ci.resolve_invalidation(s, inv["id"], decision="discard_all")
        await s.commit()
        for idx in (1, 2, 3, 4):
            flags = await _ep(s, f"ep_{idx}")
            assert flags["text_stale"] and flags["shots_stale"] and flags["assets_stale"]


@pytest.mark.asyncio
async def test_matrix_asset_profile_only_referencing_episodes(world):
    inv = await _save_and_invalidate(
        "asset_profile", "101",
        {"name": "沈默", "profile": {}, "desc": {}},
    )
    assert inv["affected_episode_ids"] == ["ep_1", "ep_3"]
    assert sorted(inv["affected_shot_ids"]) == [101, 103]
    async with get_session_factory()() as s:
        await ci.resolve_invalidation(s, inv["id"], decision="discard_all")
        await s.commit()
        assert (await _ep(s, "ep_1"))["assets_stale"] is True
        assert (await _ep(s, "ep_2")).get("assets_stale") is None
        shot = await s.get(DramaShot, 101)
        assert shot.image_status == "stale"          # 图待重生成
        assert shot.video_status == "ready"          # 视频不动（图确认后再跑）
        assert shot.image_path == "/tmp/shot_1.png"  # 不删产物


@pytest.mark.asyncio
async def test_matrix_volume_outline_splits_own_and_later(world):
    inv = await _save_and_invalidate("volume_outline", "vol_1",
                                     {"title": "卷一", "summary": "新卷纲"})
    assert inv["affected_episode_ids"] == ["ep_1", "ep_2", "ep_3", "ep_4"]
    async with get_session_factory()() as s:
        await ci.resolve_invalidation(s, inv["id"], decision="discard_all")
        await s.commit()
        own = await _ep(s, "ep_1")
        later = await _ep(s, "ep_3")
    assert own["script_stale"] is True and not own.get("text_stale")
    assert later["text_stale"] is True and not later.get("script_stale")


@pytest.mark.asyncio
async def test_matrix_episode_outline_and_script(world):
    inv = await _save_and_invalidate(
        "episode_outline", "ep_2",
        {"title": "第2集", "logline": "新 logline", "outline": {}},
    )
    assert inv["affected_episode_ids"] == ["ep_2", "ep_3", "ep_4"]
    async with get_session_factory()() as s:
        await ci.resolve_invalidation(s, inv["id"], decision="discard_all")
        await s.commit()
        assert (await _ep(s, "ep_2"))["script_stale"] is True
        later = await _ep(s, "ep_4")
        assert later["text_stale"] and later["continuity_stale"]

    inv2 = await _save_and_invalidate(
        "episode_script", "ep_1",
        {"script": {"hook": "新钩子"}, "scenes": [{"scene_no": "1-1"}]},
    )
    async with get_session_factory()() as s:
        await ci.resolve_invalidation(s, inv2["id"], decision="discard_all")
        await s.commit()
        own = await _ep(s, "ep_1")
        assert own["shots_stale"] and own["continuity_stale"]
        assert (await _ep(s, "ep_3"))["text_stale"] is True


@pytest.mark.asyncio
async def test_matrix_shot_prompts_touches_only_that_shot(world):
    inv = await _save_and_invalidate(
        "shot_prompts", "102",
        {"image_prompt": "人工图", "video_prompt": "人工视频"},
    )
    assert inv["affected_episode_ids"] == ["ep_2"]
    assert inv["affected_shot_ids"] == [102]
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, 102)
        assert shot.image_status == "stale" and shot.video_status == "stale"
        other = await s.get(DramaShot, 101)
        assert other.image_status == "ready" and other.video_status == "ready"
        assert (await _ep(s, "ep_1")).get("text_stale") is None


# -------------------------------------------------------------- 三选一 --

@pytest.mark.asyncio
async def test_decision_keep_all_clears_flags_without_tasks(world):
    inv = await _save_and_invalidate("project_outline", "d_inv",
                                     {"synopsis": "s2", "selling_points": ["p"]})
    async with get_session_factory()() as s:
        out = await ci.resolve_invalidation(s, inv["id"], decision="keep_all")
        await s.commit()
        assert out["kept_episode_ids"] == ["ep_1", "ep_2", "ep_3", "ep_4"]
        assert out["text_tasks_submitted"] == 0 and out["media_tasks_submitted"] == 0
        assert (await _ep(s, "ep_1")).get("text_stale") is None
        cur = await cv.list_versions(s, "d_inv", "project_outline", "d_inv")
    assert cur["total"] == 1, "keep_all 不得删版本"


@pytest.mark.asyncio
async def test_decision_discard_selected_marks_subset(world):
    inv = await _save_and_invalidate("episode_outline", "ep_1",
                                     {"title": "第1集", "logline": "l", "outline": {}})
    async with get_session_factory()() as s:
        out = await ci.resolve_invalidation(
            s, inv["id"], decision="discard_selected", episode_ids=["ep_2"],
        )
        await s.commit()
        assert out["status"] == "discarded_selected"
        assert out["discarded_episode_ids"] == ["ep_2"]
        assert "ep_1" in out["kept_episode_ids"]
    async with get_session_factory()() as s:
        assert (await _ep(s, "ep_2"))["text_stale"] is True
        assert (await _ep(s, "ep_1")).get("text_stale") is None


@pytest.mark.asyncio
async def test_decision_discard_selected_rejects_foreign_episode(world):
    inv = await _save_and_invalidate("episode_outline", "ep_1",
                                     {"title": "第1集", "logline": "l", "outline": {}})
    async with get_session_factory()() as s:
        with pytest.raises(ci.InvalidationSelectionInvalid) as ei:
            await ci.resolve_invalidation(
                s, inv["id"], decision="discard_selected", episode_ids=["ep_zzz"],
            )
        assert ei.value.status == 422


@pytest.mark.asyncio
async def test_pending_list_and_status_persisted(world):
    inv = await _save_and_invalidate("shot_prompts", "101",
                                     {"image_prompt": "a", "video_prompt": "b"})
    async with get_session_factory()() as s:
        pending = await ci.list_pending(s, "d_inv")
        assert [x["id"] for x in pending] == [inv["id"]]
        await ci.resolve_invalidation(s, inv["id"], decision="keep_all")
        await s.commit()
        assert await ci.list_pending(s, "d_inv") == []
        assert await ci.has_pending(s, "d_inv") is False

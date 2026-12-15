"""W218：AI 落库与人工保存收敛到同一条失效通道。

验证 `content_versions.record_ai_content`（AI 写 outline/volumes/script 的唯一入口）
在内容变化时会创建 `drama_content_invalidation`，且与人工路由共用
`content_invalidation.on_content_saved`：

- 首次 AI 写、下游还没有任何产物 → 不建 pending（避免整季刚生成完就全标待重生成）；
- 同对象重写（已有历史版本）→ 一定建失效；
- 首次 AI 写但下游已有已完成集（已 scripted）→ 也建失效；
- 同 hash 幂等重跑 → 不重复建；
- 人工锁定后 AI 写 → ContentLocked，且不建失效。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from backend.app.db.models import (
    DramaContentInvalidation,
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaVolume,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import content_versions as cv
from backend.app.services.drama.content_versions import ContentLocked, record_ai_content


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed(drama="d_ai218", *, ep2_text="draft"):
    await cv.ensure_content_schema()
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama, owner_user_id=1, title="AI 失效", style="2D",
                           episodes_target=2, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           outline_json=json.dumps({"synopsis": "旧", "selling_points": ["p"]}),
                           created_at=_now(), updated_at=_now()))
        s.add(DramaVolume(id="vol_ai218", drama_id=drama, seq=1, title="卷一",
                          summary="旧卷纲", status="ready",
                          created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id="ep_ai218_1", owner_user_id=1, drama_id=drama, idx=1,
                           volume_id="vol_ai218", title="第1集", status="draft",
                           text_status="draft", script_json="{}", scenes_json="[]",
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id="ep_ai218_2", owner_user_id=1, drama_id=drama, idx=2,
                           volume_id="vol_ai218", title="第2集", status="draft",
                           text_status=ep2_text, script_json="{}", scenes_json="[]",
                           created_at=_now(), updated_at=_now()))
        s.add(DramaShot(id=8801, owner_user_id=1, drama_id=drama,
                        episode_id="ep_ai218_1", idx=1, scene_no="1-1",
                        scene_desc="场景", duration_sec=5,
                        image_status="pending", video_status="pending",
                        asset_ids_json="[]", lines_json="[]"))
        await s.commit()


async def _set_script(ep_id: str, marker: str) -> None:
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, ep_id)
        ep.script_json = json.dumps({"hook": marker})
        ep.scenes_json = json.dumps([{"scene_no": "1-1", "content": marker}])
        await s.commit()


async def _ai_write(drama: str, target_type: str, target_id: str):
    async with get_session_factory()() as s:
        result = await record_ai_content(
            s, drama_id=drama, target_type=target_type, target_id=target_id,
        )
        await s.commit()
        return result


async def _invalidations(drama: str):
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaContentInvalidation).where(
                DramaContentInvalidation.drama_id == drama)
            .order_by(DramaContentInvalidation.id)
        )).scalars().all())


def _eps(row: DramaContentInvalidation) -> list[str]:
    return json.loads(row.affected_episode_ids_json or "[]")


@pytest.mark.asyncio
async def test_ai_first_write_without_downstream_creates_no_invalidation(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_first"
    await _seed(drama)
    await _set_script("ep_ai218_1", "第一版")
    result = await _ai_write(drama, "episode_script", "ep_ai218_1")
    assert result["version"] == 1 and result["source"] == "ai"
    assert await _invalidations(drama) == [], "首次生成且下游无产物，不制造 pending"


@pytest.mark.asyncio
async def test_ai_rewrite_creates_invalidation_same_channel(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_rewrite"
    await _seed(drama)
    await _set_script("ep_ai218_1", "第一版")
    await _ai_write(drama, "episode_script", "ep_ai218_1")

    await _set_script("ep_ai218_1", "AI 重写第二版")
    result = await _ai_write(drama, "episode_script", "ep_ai218_1")
    assert result["version"] == 2

    rows = await _invalidations(drama)
    assert len(rows) == 1, "AI 重写必须产生失效（与人工同一通道）"
    row = rows[0]
    assert row.source_target_type == "episode_script"
    assert row.source_target_id == "ep_ai218_1"
    assert row.status == "pending"
    assert _eps(row) == ["ep_ai218_1", "ep_ai218_2"], "本集 + 后续集"


@pytest.mark.asyncio
async def test_ai_first_write_invalidates_when_downstream_finished(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_down"
    await _seed(drama, ep2_text="scripted")  # 下游第 2 集已有剧本
    await _set_script("ep_ai218_1", "第一版")
    await _ai_write(drama, "episode_script", "ep_ai218_1")
    rows = await _invalidations(drama)
    assert len(rows) == 1, "下游已有成品时，首次 AI 写也要让下游变待重生成"
    assert _eps(rows[0]) == ["ep_ai218_1", "ep_ai218_2"]


@pytest.mark.asyncio
async def test_ai_idempotent_write_does_not_duplicate_invalidation(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_idem"
    await _seed(drama)
    await _set_script("ep_ai218_1", "第一版")
    await _ai_write(drama, "episode_script", "ep_ai218_1")
    await _set_script("ep_ai218_1", "第二版")
    await _ai_write(drama, "episode_script", "ep_ai218_1")
    assert len(await _invalidations(drama)) == 1

    second = await _ai_write(drama, "episode_script", "ep_ai218_1")  # 同 hash
    assert second.get("created") is False
    assert len(await _invalidations(drama)) == 1, "幂等重跑不重复建失效"


@pytest.mark.asyncio
async def test_ai_write_locked_raises_and_creates_no_invalidation(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_lock"
    await _seed(drama)
    await _set_script("ep_ai218_1", "第一版")
    await _ai_write(drama, "episode_script", "ep_ai218_1")

    async with get_session_factory()() as s:
        cur = await cv.get_current(s, drama, "episode_script", "ep_ai218_1")
        await cv.append_content_version(
            s, drama_id=drama, target_type="episode_script",
            target_id="ep_ai218_1",
            content={"script": {"hook": "人工锁定版"},
                     "scenes": [{"scene_no": "1-1", "content": "人工锁定版"}]},
            source="human", expected_version=int(cur["version"]), locked=True,
        )
        await s.commit()

    await _set_script("ep_ai218_1", "AI 想覆盖")
    async with get_session_factory()() as s:
        with pytest.raises(ContentLocked):
            await record_ai_content(
                s, drama_id=drama, target_type="episode_script",
                target_id="ep_ai218_1",
            )
        await s.rollback()
    assert await _invalidations(drama) == []


@pytest.mark.asyncio
async def test_ai_project_outline_rewrite_invalidates_all_episodes(
    _isolate_data_dir, db_session,
):
    drama = "d_ai218_outline"
    await _seed(drama)
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, drama)
        project.outline_json = json.dumps({"synopsis": "第一版", "selling_points": ["a"]})
        await s.commit()
    await _ai_write(drama, "project_outline", drama)  # 首次，下游无产物

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, drama)
        project.outline_json = json.dumps({"synopsis": "AI 重写", "selling_points": ["b"]})
        await s.commit()
    await _ai_write(drama, "project_outline", drama)

    rows = await _invalidations(drama)
    assert len(rows) == 1
    assert rows[0].source_target_type == "project_outline"
    assert _eps(rows[0]) == ["ep_ai218_1", "ep_ai218_2"]
"""W205 / P1+P2：内容编辑路由（GET/ETag、PATCH 409/422、回滚、失效三选一）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.db.models import DramaEpisode, DramaProject, DramaShot, DramaVolume
from backend.app.db.session import get_session_factory
from backend.app.services.drama import content_versions as cv


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
async def world(admin_token, _isolate_data_dir):
    await cv.ensure_content_schema()
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_r", owner_user_id=1, title="路由测试", style="2D",
                           episodes_target=2, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           outline_json=json.dumps({"synopsis": "旧", "selling_points": ["p"]}),
                           created_at=_now(), updated_at=_now()))
        s.add(DramaVolume(id="vol_r", drama_id="d_r", seq=1, title="卷一",
                          summary="旧卷纲", status="ready", created_at=_now(),
                          updated_at=_now()))
        s.add(DramaEpisode(id="ep_r1", owner_user_id=1, drama_id="d_r", idx=1,
                           title="第1集", status="scripted", created_at=_now(),
                           updated_at=_now()))
        s.add(DramaShot(id=701, owner_user_id=1, drama_id="d_r",
                        episode_id="ep_r1", idx=1, scene_no="1-1", scene_desc="场景",
                        duration_sec=10, image_prompt="AI", video_prompt="AI",
                        image_status="ready", video_status="ready",
                        asset_ids_json="[]", lines_json="[]"))
        await s.commit()
    return admin_token


@pytest.mark.asyncio
async def test_get_etag_and_patch_flow(world):
    token = world
    async with _client(token) as c:
        r = await c.get("/api/drama/content/volume_outline/vol_r")
        assert r.status_code == 200
        etag = r.headers.get("etag")
        assert etag == '"v0-"'
        body = r.json()
        assert body["content"]["summary"] == "旧卷纲"

        # 缺 expected_version → 422 CONTENT_VERSION_REQUIRED
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"content": {"title": "卷一", "summary": "新"}})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "CONTENT_VERSION_REQUIRED"

        # 正常保存 v1
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "新卷纲"},
                                "edit_note": "人工改"})
        assert r.status_code == 200
        out = r.json()
        assert out["version"] == 1 and out["source"] == "human" and out["locked"] is True
        assert out["invalidation"]["status"] == "pending"

        # 用旧版本号再存 → 409
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "又改"}})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["code"] == "CONTENT_VERSION_CONFLICT"
        assert detail["current_version"] == 1

        # If-Match 等价路径
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          headers={"If-Match": f'"{out["etag"]}"'},
                          json={"content": {"title": "卷一", "summary": "用 ETag 改"}})
        assert r.status_code == 200 and r.json()["version"] == 2


@pytest.mark.asyncio
async def test_rollback_endpoint(world):
    token = world
    async with _client(token) as c:
        await c.patch("/api/drama/content/volume_outline/vol_r",
                      json={"expected_version": 0,
                            "content": {"title": "卷一", "summary": "v1"}})
        await c.patch("/api/drama/content/volume_outline/vol_r",
                      json={"expected_version": 1,
                            "content": {"title": "卷一", "summary": "v2"}})
        r = await c.post("/api/drama/content/volume_outline/vol_r/rollback",
                         json={"to_version": 1, "expected_version": 2})
        assert r.status_code == 200
        out = r.json()
        assert out["version"] == 3 and out["source"] == "rollback"
        # 回滚也产生新的 pending 失效
        assert out["invalidation"]["status"] == "pending"
        r = await c.get("/api/drama/content/volume_outline/vol_r/versions")
        assert [x["version"] for x in r.json()["items"]] == [3, 2, 1]


@pytest.mark.asyncio
async def test_invalidations_list_and_resolve(world):
    token = world
    async with _client(token) as c:
        r = await c.patch("/api/drama/content/episode_script/ep_r1",
                          json={"expected_version": 0,
                                "content": {"script": {"hook": "h"},
                                            "scenes": [{"scene_no": "1-1"}]}})
        assert r.status_code == 200
        inv_id = r.json()["invalidation"]["id"]

        r = await c.get("/api/drama/projects/d_r/invalidations?status=pending")
        assert r.status_code == 200
        assert [x["id"] for x in r.json()["items"]] == [inv_id]

        r = await c.post(f"/api/drama/content-invalidations/{inv_id}/resolve",
                         json={"decision": "keep_all"})
        assert r.status_code == 200
        assert r.json()["status"] == "kept_all"
        assert r.json()["text_tasks_submitted"] == 0

        r = await c.post(f"/api/drama/content-invalidations/{inv_id}/resolve",
                         json={"decision": "discard_selected",
                               "episode_ids": ["ep_not_mine"]})
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_shot_prompts_patch_writes_override(world):
    token = world
    async with _client(token) as c:
        r = await c.patch("/api/drama/content/shot_prompts/701",
                          json={"expected_version": 0,
                                "content": {"image_prompt": "人工图",
                                            "video_prompt": "人工视频"}})
        assert r.status_code == 200
        assert r.json()["invalidation"]["affected_shot_ids"] == [701]
        r = await c.get("/api/drama/content/shot_prompts/701")
        assert r.json()["content"]["image_prompt"] == "人工图"
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, 701)
            assert shot.image_prompt == "AI"       # AI 稿未被覆盖
            assert shot.image_status == "stale" and shot.video_status == "stale"


@pytest.mark.asyncio
async def test_human_patch_and_rollback_record_base_version(world):
    """W218：人工保存/回滚都必须记录「基于哪一版」。"""
    token = world
    async with _client(token) as c:
        # 首次保存 v0 → v1，base_version 应为 0（不是 NULL）
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "v1"}})
        assert r.status_code == 200, r.text
        assert r.json()["version"] == 1

        r = await c.get("/api/drama/content/volume_outline/vol_r/versions")
        rows = {x["version"]: x for x in r.json()["items"]}
        assert rows[1]["base_version"] == 0, "人工保存 v1 基于 v0"

        # 旧版本号冲突后，用 current_version 重试 → v2 base=1
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "stale"}})
        assert r.status_code == 409
        current = r.json()["detail"]["current_version"]
        r = await c.patch("/api/drama/content/volume_outline/vol_r",
                          json={"expected_version": current,
                                "content": {"title": "卷一", "summary": "v2"}})
        assert r.status_code == 200 and r.json()["version"] == 2

        # 回滚到 v1 → v3 source=rollback，base=1（被回滚的目标版本）
        r = await c.post("/api/drama/content/volume_outline/vol_r/rollback",
                         json={"to_version": 1, "expected_version": 2})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["version"] == 3 and body["source"] == "rollback"
        assert body["base_version"] == 1

        r = await c.get("/api/drama/content/volume_outline/vol_r/versions")
        rows = {x["version"]: x for x in r.json()["items"]}
        assert rows[2]["base_version"] == 1, "冲突重试后 base=1"
        assert rows[3]["base_version"] == 1, "回滚 base=目标版本"

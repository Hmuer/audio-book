"""W210：前端实测的 4 个后端字段/参数缺口。

1. `GET /projects/{id}/volumes` 返回卷主键 `id`（保留 `seq`）；
2. 资产接口返回 `states[].id/label` 与 `default_state_id`（无 states 时按资产 id 兜底）；
3. 内容 GET 返回 `stale`（与失效表一致）；
4. `PATCH /content/volume_outline/{id}` 接受 `volume_seq`，按 seq 也能定位到卷。

全部走真实路由（ASGI transport），零媒体、零积分。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.db.models import (
    DramaAsset,
    DramaAssetState,
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaVolume,
)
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
        s.add(DramaProject(id="d_w210", owner_user_id=1, title="W210 项目", style="2D",
                           episodes_target=2, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           outline_json=json.dumps(
                               {"synopsis": "旧", "selling_points": ["p"]}),
                           created_at=_now(), updated_at=_now()))
        s.add(DramaVolume(id="vol_w210", drama_id="d_w210", seq=1, title="卷一",
                          summary="旧卷纲", status="ready",
                          created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id="ep_w210_1", owner_user_id=1, drama_id="d_w210",
                           idx=1, title="第1集", status="scripted",
                           volume_id="vol_w210", created_at=_now(), updated_at=_now()))
        s.add(DramaShot(id=9101, owner_user_id=1, drama_id="d_w210",
                        episode_id="ep_w210_1", idx=1, scene_no="1-1",
                        scene_desc="场景", duration_sec=10,
                        image_prompt="AI", video_prompt="AI",
                        image_status="ready", video_status="ready",
                        asset_ids_json="[]", lines_json="[]"))
        # 有 states 的资产：default + 受伤
        asset = DramaAsset(owner_user_id=1, drama_id="d_w210", kind="character",
                           name="林昭", desc_json='{"locked_prompt": "灰色风衣"}',
                           profile_json="{}", status="imaged",
                           created_at=_now(), updated_at=_now())
        s.add(asset)
        await s.flush()
        s.add(DramaAssetState(asset_id=int(asset.id), state_key="default",
                              label="默认", overrides_json="{}",
                              locked_prompt="灰色风衣", version=1,
                              image_status="imaged", created_at=_now()))
        s.add(DramaAssetState(asset_id=int(asset.id), state_key="injured",
                              label="受伤", overrides_json="{}",
                              locked_prompt="灰色风衣，左臂缠绷带", version=1,
                              image_status="pending", created_at=_now()))
        # 占位资产（拉开 id 段，避免测试里资产 id 与状态主键撞号）
        s.add(DramaAsset(owner_user_id=1, drama_id="d_w210", kind="prop",
                         name="占位道具", desc_json="{}", profile_json="{}",
                         status="draft", created_at=_now(), updated_at=_now()))
        # 无 states 的资产（旧数据形态）
        s.add(DramaAsset(owner_user_id=1, drama_id="d_w210", kind="scene",
                         name="旧街口", desc_json='{"locked_prompt": "雨夜街道"}',
                         profile_json="{}", status="draft",
                         created_at=_now(), updated_at=_now()))
        await s.commit()
    return admin_token


# ------------------------------------------------------------ 1) 卷主键 id --

@pytest.mark.asyncio
async def test_volumes_list_has_id_and_patch_by_id_and_seq(world):
    token = world
    async with _client(token) as c:
        r = await c.get("/api/drama/projects/d_w210/volumes")
        assert r.status_code == 200
        items = r.json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == "vol_w210", "卷列表必须返回主键 id"
        assert items[0]["seq"] == 1, "seq 必须保留（加法字段，不改旧结构）"

        # 路径 A：按主键 id 保存（旧客户端，不带 volume_seq）
        r = await c.patch("/api/drama/content/volume_outline/vol_w210",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "按 id 改"}})
        assert r.status_code == 200, r.text
        assert r.json()["target_id"] == "vol_w210"

        # 路径 B：target_id 用的是卷序号 + 体里带 volume_seq
        r = await c.patch("/api/drama/content/volume_outline/1",
                          json={"volume_seq": 1, "expected_version": 1,
                                "content": {"title": "卷一", "summary": "按 seq 改"}})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["target_id"] == "vol_w210", "按 seq 定位后必须回到真实卷主键"
        assert out["version"] == 2

        # 两条路径写到同一对象：按 id 读回看到 seq 路径的内容
        r = await c.get("/api/drama/content/volume_outline/vol_w210")
        assert r.status_code == 200
        assert r.json()["content"]["summary"] == "按 seq 改"
        assert r.json()["target_id"] == "vol_w210"


# -------------------------------------------------- 2) 资产 states 主键 --

@pytest.mark.asyncio
async def test_assets_expose_states_and_default_state_id(world):
    token = world
    async with _client(token) as c:
        r = await c.get("/api/drama/projects/d_w210/assets")
        assert r.status_code == 200
        items = {a["name"]: a for a in r.json()["items"]}

        char = items["林昭"]
        assert char["id"] and char["kind"] == "character"
        assert len(char["states"]) == 2
        ids = {st["id"] for st in char["states"]}
        assert all(isinstance(i, int) for i in ids)
        assert {st["label"] for st in char["states"]} == {"默认", "受伤"}
        default_state = next(st for st in char["states"] if st["state_key"] == "default")
        assert char["default_state_id"] == default_state["id"]

        # 有 states：按状态主键读内容
        r = await c.get(f"/api/drama/content/asset_state/{default_state['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["content"]["locked_prompt"] == "灰色风衣"

        # 无 states：前端退回资产 id，后端不能 500；懒建 default 后返回状态主键
        old = items["旧街口"]
        assert old["states"] == [] and old["default_state_id"] is None
        r = await c.get(f"/api/drama/content/asset_state/{old['id']}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["content"]["locked_prompt"] == "雨夜街道"
        # 生效 target_id 一定是「状态主键」（可能与资产 id 数值相同，不能拿数值不等等价）
        assert body["target_id"].isdigit()
        assert body["content"]["label"] in ("默认", None)

        # 懒建后 PATCH 用资产 id 也能落版本（与 GET 返回的状态主键一致）
        r = await c.patch(f"/api/drama/content/asset_state/{old['id']}",
                          json={"expected_version": 0,
                                "content": {"label": "默认",
                                            "locked_prompt": "雨夜街道，湿反光",
                                            "overrides": {}}})
        assert r.status_code == 200, r.text
        assert r.json()["target_id"] == body["target_id"], "GET/PATCH 必须落在同一状态行"


# ------------------------------------------------------ 3) 内容 GET stale --

@pytest.mark.asyncio
async def test_content_get_stale_matches_invalidations(world):
    token = world
    async with _client(token) as c:
        # 先确认干净态
        r = await c.get("/api/drama/content/episode_script/ep_w210_1")
        assert r.status_code == 200
        assert r.json()["stale"] is False

        # 改全局大纲 → 全季待重生成（该集 stale=true）
        r = await c.patch("/api/drama/content/project_outline/d_w210",
                          json={"expected_version": 0,
                                "content": {"synopsis": "新", "selling_points": ["p1", "p2"]}})
        assert r.status_code == 200, r.text
        assert r.json()["stale"] is True

        r = await c.get("/api/drama/content/episode_script/ep_w210_1")
        assert r.json()["stale"] is True, "改大纲后该集必须 stale=true"
        r = await c.get("/api/drama/content/project_outline/d_w210")
        assert r.json()["stale"] is True

        # keep_all → 清标记，stale 回 false
        r = await c.get("/api/drama/projects/d_w210/invalidations?status=pending")
        inv_id = r.json()["items"][0]["id"]
        r = await c.post(f"/api/drama/content-invalidations/{inv_id}/resolve",
                         json={"decision": "keep_all"})
        assert r.status_code == 200, r.text
        r = await c.get("/api/drama/content/episode_script/ep_w210_1")
        assert r.json()["stale"] is False, "keep_all 后不应再报待重生成"

        # discard_all → pending 已消费，但下游标记在，仍必须 stale=true
        r = await c.patch("/api/drama/content/episode_script/ep_w210_1",
                          json={"expected_version": 0,
                                "content": {"script": {"hook": "h"},
                                            "scenes": [{"scene_no": 1, "content": "c"}]}})
        assert r.status_code == 200, r.text
        inv_id = r.json()["invalidation"]["id"]
        r = await c.post(f"/api/drama/content-invalidations/{inv_id}/resolve",
                         json={"decision": "discard_all"})
        assert r.status_code == 200, r.text
        r = await c.get("/api/drama/content/episode_script/ep_w210_1")
        assert r.json()["stale"] is True, "作废后下游待重生成，stale 不能回 false"


# --------------------------------------------------- 兼容：旧客户端不带字段 --

@pytest.mark.asyncio
async def test_old_client_without_volume_seq_still_works(world):
    token = world
    async with _client(token) as c:
        r = await c.patch("/api/drama/content/volume_outline/vol_w210",
                          json={"expected_version": 0,
                                "content": {"title": "卷一", "summary": "旧客户端"}})
        assert r.status_code == 200, "不带 volume_seq 的旧请求必须继续可用"
        assert r.json()["target_id"] == "vol_w210"
        r = await c.get("/api/drama/content/volume_outline/vol_w210/versions")
        assert r.status_code == 200
        assert [x["version"] for x in r.json()["items"]] == [1]

@pytest.mark.asyncio
async def test_states_expose_current_version_only(admin_token, _isolate_data_dir):
    """同一 state_key 有多个版本时，接口只给当前版本（否则前端按 v1 编辑写进旧快照）。"""
    await cv.ensure_content_schema()
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_vs", owner_user_id=1, title="版本测试", style="2D",
                           budget_cny=8.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        asset = DramaAsset(owner_user_id=1, drama_id="d_vs", kind="character",
                           name="沈砚", desc_json="{}", profile_json="{}",
                           status="imaged", created_at=_now(), updated_at=_now())
        s.add(asset)
        await s.flush()
        s.add(DramaAssetState(asset_id=int(asset.id), state_key="default",
                              label="默认", overrides_json="{}", version=1,
                              locked_prompt="旧外观", image_status="imaged",
                              created_at=_now()))
        s.add(DramaAssetState(asset_id=int(asset.id), state_key="default",
                              label="默认", overrides_json="{}", version=2,
                              locked_prompt="新外观", image_status="pending",
                              created_at=_now()))
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_vs/assets")
        assert r.status_code == 200
        asset = r.json()["items"][0]
        assert len(asset["states"]) == 1, "同 state_key 只暴露当前版本"
        assert asset["states"][0]["version"] == 2
        assert asset["default_state_id"] == asset["states"][0]["id"]
        # 编辑默认状态写的是 v2 的快照
        r = await c.get(f"/api/drama/content/asset_state/{asset['default_state_id']}")
        assert r.status_code == 200, r.text
        assert r.json()["content"]["locked_prompt"] == "新外观"

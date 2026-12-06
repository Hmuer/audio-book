"""AI 漫剧 API 单测：创建/列表/集/阶段依赖链/HITL 乐观锁/状态/成本/降级。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaEpisode, DramaProject, DramaShot


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _create_project(c, title="测试漫剧", **kw) -> dict:
    body = {
        "title": title, "logline": "卖点", "audience": "male",
        "genre_major": "玄幻", "genre_minor": "东方玄幻", "theme": "主题",
        "hook": "钩子", "style": "2D国漫厚涂", "episodes_target": 10,
        "duration_target_sec": 90, "aspect_ratio": "9:16", **kw,
    }
    r = await c.post("/api/drama/projects", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def _add_episode(c, drama_id: str) -> dict:
    r = await c.post(f"/api/drama/projects/{drama_id}/episodes")
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_create_list_and_detail(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create_project(c, script_source_text="原著文本" * 10)
        assert proj["status"] == "draft"
        assert proj["source_type"] == "manual"
        assert proj["budget_cny"] == 8.0

        r = await c.get("/api/drama/projects")
        assert r.status_code == 200
        assert r.json()["total"] == 1

        ep = await _add_episode(c, proj["id"])
        assert ep["idx"] == 1 and ep["status"] == "draft"

        r = await c.get(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200
        detail = r.json()
        assert len(detail["episodes"]) == 1
        assert detail["episodes"][0]["id"] == ep["id"]

        # 状态接口：无视频模型 → video_active False
        r = await c.get("/api/drama/status")
        body = r.json()
        assert body["enabled"] is True
        assert body["video_active"] is False


@pytest.mark.asyncio
async def test_stage_dependency_chain(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import drama_routes

    async def _fake_submit(drama_id, episode_id, stage, owner):
        return {"task_id": "task_x", "status": "queued"}
    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])

        # script on draft → 202
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/script", json={"episode_id": ep["id"]})
        assert r.status_code == 202

        # assets 需 scripted → 422（episode 仍是 draft）
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/assets", json={"episode_id": ep["id"]})
        assert r.status_code == 422

        # 手动把 episode 置 scripted 后 assets → 202
        from backend.app.db.session import get_session_factory
        async with get_session_factory()() as s:
            e = await s.get(DramaEpisode, ep["id"])
            e.status = "scripted"
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/assets", json={"episode_id": ep["id"]})
        assert r.status_code == 202

        # video 未配置 → 409
        async with get_session_factory()() as s:
            e = await s.get(DramaEpisode, ep["id"])
            e.status = "voiced"
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/video", json={"episode_id": ep["id"]})
        assert r.status_code == 409
        assert r.json()["detail"] == "未配置视频模型"

        # compose 需 voiced（图文版）→ 202
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/compose", json={"episode_id": ep["id"]})
        assert r.status_code == 202


@pytest.mark.asyncio
async def test_stage_conflict_when_running(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory
    from backend.app.db.models import DramaGenerationTask

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            s.add(DramaGenerationTask(
                id="task_run", owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                stage="script", status="running", created_at=_now(), updated_at=_now(),
            ))
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/script", json={"episode_id": ep["id"]})
        assert r.status_code == 409


@pytest.mark.asyncio
async def test_shots_hitl_optimistic_lock(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            for i in range(1, 4):
                s.add(DramaShot(owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                                idx=i, scene_desc=f"镜{i}", asset_ids_json="[]", lines_json="[]"))
            await s.commit()
        # 版本不匹配 → 409
        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 99, "shots": [],
        })
        assert r.status_code == 409

        # 版本匹配 → 200 + 版本 +1
        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 0,
            "shots": [
                {"id": None, "scene_desc": "新镜一", "lines": [
                    {"speaker_asset_id": 0, "text": "台词", "emotion": "calm"}],
                 "emotion": "tense", "camera_move": "push_in", "duration_sec": 5,
                 "asset_ids": [], "scene_asset_id": None},
            ],
        })
        assert r.status_code == 200, r.text
        assert r.json()["shots_version"] == 1

        # 旧镜被删 + 新镜入库
        async with get_session_factory()() as s:
            shots = (await s.execute(select(DramaShot).where(DramaShot.episode_id == ep["id"]))).scalars().all()
            assert len(shots) == 1
            assert shots[0].scene_desc == "新镜一"
            assert shots[0].emotion == "tense"


@pytest.mark.asyncio
async def test_unblock_requires_bigger_budget(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        async with get_session_factory()() as s:
            p = await s.get(DramaProject, proj["id"])
            p.spent_cny = 10.0
            p.budget_cny = 8.0
            p.status = "blocked"
            await s.commit()
        # 预算仍不足 → 409
        r = await c.post(f"/api/drama/projects/{proj['id']}/unblock")
        assert r.status_code == 409
        # 调大预算后解除
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={"budget_cny": 20.0})
        assert r.status_code == 200
        r = await c.post(f"/api/drama/projects/{proj['id']}/unblock")
        assert r.status_code == 200
        assert r.json()["status"] != "blocked"


@pytest.mark.asyncio
async def test_patch_episodes_target_cannot_shrink_below_max(_isolate_data_dir, admin_token):

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        await _add_episode(c, proj["id"])
        await _add_episode(c, proj["id"])
        # 有 2 集，缩到 1 → 422
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={"episodes_target": 1})
        assert r.status_code == 422
        # 调到 3 → 200
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={"episodes_target": 3})
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_cross_user_forbidden(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        # 建一个普通用户
        from backend.app.services.auth import create_access_token
        from backend.app.db.models import User
        async with get_session_factory()() as s:
            from backend.app.services.auth import hash_password
            s.add(User(username="other", password_hash=hash_password("pw123456"), is_active=True,
                      must_change_password=False))
            await s.commit()
        token, _ = create_access_token("other")
        async with _client(token) as c2:
            r = await c2.get(f"/api/drama/projects/{proj['id']}")
            assert r.status_code == 403

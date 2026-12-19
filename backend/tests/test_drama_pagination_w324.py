"""W324：分页参数超上限静默截断 + 阶段前置 422 统一错误码。

1. `page_size` / `limit` 超过上限不再 422：按上限截断，并在响应里回显实际使用值；
   仍保留 `>=1` 与非数字的 422（参数本身非法）。
2. 阶段前置条件失败统一 `detail={"code": "STAGE_PREREQUISITE_MISSING", "detail": "<原中文文案>"}`。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.db.models import DramaEpisode, DramaProject
from backend.app.db.session import get_session_factory, init_db


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed(n_episodes: int = 3) -> None:
    await init_db()
    async with get_session_factory()() as s:
        s.add(DramaProject(
            id="d_w324", owner_user_id=1, title="分页测试", style="2D国漫厚涂",
            aspect_ratio="9:16", budget_cny=60.0, spent_cny=0.0,
            created_at=_now(), updated_at=_now(),
        ))
        for i in range(1, n_episodes + 1):
            s.add(DramaEpisode(
                id=f"ep_w324_{i}", owner_user_id=1, drama_id="d_w324", idx=i,
                title=f"第 {i} 集", status="draft",
                created_at=_now(), updated_at=_now(),
            ))
        # 一个非 draft 的集，用于测「阶段状态不满足」的前置 422
        s.add(DramaEpisode(
            id="ep_w324_scripted", owner_user_id=1, drama_id="d_w324", idx=99,
            title="已出剧本", status="scripted",
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()


@pytest.mark.asyncio
async def test_projects_page_size_over_cap_is_clamped(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects?page_size=200")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["page_size"] == 100          # 如实回显实际使用的值
        assert len(data["items"]) <= 100
        assert data["total"] >= 1
        # 上限内正常
        r = await c.get("/api/drama/projects?page_size=100")
        assert r.status_code == 200 and r.json()["page_size"] == 100
        # 参数本身非法仍然 422
        for bad in ("0", "-1", "abc"):
            r = await c.get(f"/api/drama/projects?page_size={bad}")
            assert r.status_code == 422, (bad, r.status_code)


@pytest.mark.asyncio
async def test_tasks_page_size_over_cap_is_clamped(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_w324/tasks?page_size=500")
        assert r.status_code == 200, r.text
        assert r.json()["page_size"] == 100
        r = await c.get("/api/drama/projects/d_w324/tasks?page_size=0")
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_episodes_limit_over_cap_is_clamped(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_w324/episodes?limit=900")
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 4
        assert len(r.json()["items"]) == 4
        r = await c.get("/api/drama/projects/d_w324/episodes?limit=0")
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_authorizations_limit_over_cap_is_clamped(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/authorizations?limit=500")
        assert r.status_code == 200, r.text
        assert r.json()["limit"] == 200
        r = await c.get("/api/drama/authorizations?page_size=999")
        assert r.status_code == 200 and r.json()["limit"] == 200
        r = await c.get("/api/drama/authorizations?limit=0")
        assert r.status_code == 422
        r = await c.get("/api/drama/authorizations?limit=abc")
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_stage_prerequisite_has_code_and_keeps_text(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        # 未生成大纲 → script 前置 422
        r = await c.post("/api/drama/projects/d_w324/stage/script",
                         json={"episode_id": "ep_w324_1"})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "STAGE_PREREQUISITE_MISSING"
        assert "请先生成大纲与设定" in detail["detail"]
        # 项目级 volumes 前置同码
        r = await c.post("/api/drama/projects/d_w324/stage/volumes", json={})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "STAGE_PREREQUISITE_MISSING"
        # 补上大纲后再测「集状态不满足（script 需 draft）」
        async with get_session_factory()() as s:
            project = await s.get(DramaProject, "d_w324")
            project.outline_json = '{"synopsis": "已生成"}'
            await s.commit()
        r = await c.post("/api/drama/projects/d_w324/stage/script",
                         json={"episode_id": "ep_w324_scripted"})
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert detail["code"] == "STAGE_PREREQUISITE_MISSING"
        # W352：文案点名状态与可跑状态（不再笼统说“需为 draft”）
        assert "不能跑「剧本」" in detail["detail"]
        assert "可跑状态：draft" in detail["detail"]


@pytest.mark.asyncio
async def test_unknown_stage_keeps_plain_422(_isolate_data_dir, admin_token):
    """「未知阶段」是参数错误、不是前置缺失：保持裸字符串 422（不套错码）。"""
    await _seed()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_w324/stage/nope", json={})
        assert r.status_code == 422
        assert r.json()["detail"] == "未知阶段"
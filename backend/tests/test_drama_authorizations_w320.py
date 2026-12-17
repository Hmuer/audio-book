"""W320：授权审计查询 + `qa_unblock` 放行留痕 + `budget_raise` 调预算留痕。

三件缺口：
1. `GET /api/drama/authorizations` 只读审计（前端右栏「人工操作记录」的数据源；
   owner 只看自己的项目，admin 看全部；分页/过滤；**无任何写入口**）；
2. 候选页放行（`/shots/{id}/unblock`、`/qa/episodes/{id}/unblock`）改走 `qa_unblock`，
   理由校验与其它动作一致，不合法 422 且不执行；
3. `PATCH /projects/{id}` 改 `budget_cny`（且值真的变化）必须带理由，action=`budget_raise`；
   其它字段更新不要求理由。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import (
    DramaAuthorization, DramaEpisode, DramaProject, DramaShot, User,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import authorizations as auth_mod


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed() -> dict:
    """两个项目：d_a（admin/id=1 拥有）、d_b（owner1/id=2 拥有）。"""
    await init_db()
    from backend.app.services.auth import create_access_token

    async with get_session_factory()() as s:
        owner = User(username="owner1", password_hash="x", is_active=True)
        s.add(owner)
        await s.flush()
        owner_id = int(owner.id)
        for pid, uid in (("d_a", 1), ("d_b", owner_id)):
            s.add(DramaProject(
                id=pid, owner_user_id=uid, title=f"项目{pid}", style="2D国漫厚涂",
                aspect_ratio="9:16", budget_cny=60.0, spent_cny=0.0,
                created_at=_now(), updated_at=_now(),
            ))
        s.add(DramaEpisode(id="ep_a", owner_user_id=1, drama_id="d_a", idx=1,
                           title="第 1 集", created_at=_now(), updated_at=_now()))
        shot = DramaShot(owner_user_id=1, drama_id="d_a", episode_id="ep_a", idx=1,
                         scene_desc="镜一", asset_ids_json="[]", lines_json="[]",
                         image_status="blocked")
        s.add(shot)
        await s.commit()
        shot_id = int(shot.id)
        # 授权行：d_a 两条、d_b 一条
        rows = [
            auth_mod.build_authorization_row(
                action="unblock_project", reason_code="manual_unblock",
                reason="人工确认预算充足放行", actor_user_id=1,
                scope_kind="project", scope_ids=["d_a"]),
            auth_mod.build_authorization_row(
                action="regenerate_paid", reason_code="manual_regen",
                reason="人工确认画面崩坏重出", actor_user_id=1,
                scope_kind="shot", scope_ids=[shot_id, "d_a", "ep_a"]),
            auth_mod.build_authorization_row(
                action="unblock_project", reason_code="manual_unblock",
                reason="人工确认预算充足放行", actor_user_id=owner_id,
                scope_kind="project", scope_ids=["d_b"]),
        ]
        rows[0].created_at = datetime(2026, 12, 17, 10, 0, 0)
        rows[1].created_at = datetime(2026, 12, 18, 10, 0, 0)
        rows[2].created_at = datetime(2026, 12, 18, 11, 0, 0)
        s.add_all(rows)
        await s.commit()
        ids = [int(r.id) for r in rows]
    owner_token, _ = create_access_token("owner1")
    return {"owner_id": owner_id, "owner_token": owner_token, "shot_id": shot_id,
            "auth_ids": ids}


@pytest.mark.asyncio
async def test_authorizations_owner_isolation_and_admin_full(_isolate_data_dir, admin_token):
    ctx = await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/authorizations")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 3
        assert len(data["items"]) == 3
        # 倒序（最新在前）
        assert [x["id"] for x in data["items"]] == ctx["auth_ids"][::-1]
        item = data["items"][0]
        # 字段契约 + 中文标签（前端不硬编码）
        for key in ("id", "action", "action_label", "reason_code", "reason_label",
                    "reason", "actor_user_id", "actor_kind", "scope_kind",
                    "scope_ids", "created_at"):
            assert key in item, key
        assert item["action"] == "unblock_project"
        assert item["action_label"] == "解除预算阻断"
    async with _client(ctx["owner_token"]) as c:
        r = await c.get("/api/drama/authorizations")
        assert r.status_code == 200, r.text
        data = r.json()
        # owner 只看自己项目：d_b 一条
        assert data["total"] == 1
        assert data["items"][0]["scope_ids"] == ["d_b"]
        # 尝试点名看别人的项目 → 空结果，不泄露
        r = await c.get("/api/drama/authorizations?project_id=d_a")
        assert r.status_code == 200 and r.json()["total"] == 0


@pytest.mark.asyncio
async def test_authorizations_filters_pagination_and_empty(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/authorizations?action=regenerate_paid")
        assert r.status_code == 200 and r.json()["total"] == 1
        r = await c.get("/api/drama/authorizations?drama_id=d_a")
        assert r.json()["total"] == 2
        # 前端兼容参数 project_id / page / page_size
        r = await c.get("/api/drama/authorizations?project_id=d_a&page=2&page_size=1")
        data = r.json()
        assert data["total"] == 2 and len(data["items"]) == 1
        assert data["offset"] == 1
        # limit / offset
        r = await c.get("/api/drama/authorizations?limit=1&offset=2")
        assert len(r.json()["items"]) == 1 and r.json()["total"] == 3
        # actor / since / until
        r = await c.get("/api/drama/authorizations?actor_user_id=1")
        assert r.json()["total"] == 2
        r = await c.get("/api/drama/authorizations?since=2026-12-18")
        assert r.json()["total"] == 2
        r = await c.get("/api/drama/authorizations?since=2026-12-18&until=2026-12-18")
        assert r.json()["total"] == 2          # until 取当日末尾，12-18 两条都含
        r = await c.get("/api/drama/authorizations?until=2026-12-17")
        assert r.json()["total"] == 1          # 只有 12-17 那条
        # 空结果 → 200
        r = await c.get("/api/drama/authorizations?action=qa_unblock")
        assert r.status_code == 200 and r.json() == {
            "total": 0, "items": [], "limit": 50, "offset": 0,
        }
        # 非法时间 → 422
        r = await c.get("/api/drama/authorizations?since=not-a-date")
        assert r.status_code == 422
        # 不做理由全文搜索：没有 q/reason 查询参数
        r = await c.get("/api/drama/authorizations?reason=人工确认预算充足放行")
        assert r.status_code == 200 and r.json()["total"] == 3


@pytest.mark.asyncio
async def test_authorizations_is_read_only(_isolate_data_dir, admin_token):
    ctx = await _seed()
    async with _client(admin_token) as c:
        for method in ("patch", "put", "delete"):
            kwargs = {} if method == "delete" else {"json": {"reason": "人工改写尝试"}}
            resp = await getattr(c, method)("/api/drama/authorizations", **kwargs)
            assert resp.status_code in (404, 405), (method, resp.status_code)
        for method in ("patch", "put", "delete"):
            kwargs = {} if method == "delete" else {"json": {"reason": "人工改写尝试"}}
            resp = await getattr(c, method)(
                f"/api/drama/authorizations/{ctx['auth_ids'][0]}", **kwargs)
            assert resp.status_code in (404, 405), (method, resp.status_code)
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, ctx["auth_ids"][0])
        assert row is not None and row.reason == "人工确认预算充足放行"


# --------------------------------------------------------------- qa_unblock --
@pytest.mark.asyncio
async def test_qa_unblock_requires_reason_and_records(_isolate_data_dir, admin_token):
    ctx = await _seed()
    shot_id = ctx["shot_id"]
    async with get_session_factory()() as s:
        before = int((await s.execute(
            select(DramaAuthorization).where(DramaAuthorization.action == "qa_unblock")
        )).scalars().all().__len__())
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/shots/{shot_id}/unblock", json={})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"].startswith("AUTHORIZATION_")
        # 非法理由（纯数字）同样 422
        r = await c.post(f"/api/drama/shots/{shot_id}/unblock",
                         json={"reason_code": "quality_redo", "reason": "12345"})
        assert r.status_code == 422
        # 422 时镜头状态未被改
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, shot_id)
            assert shot.image_status == "blocked"
            after = int((await s.execute(
                select(DramaAuthorization).where(
                    DramaAuthorization.action == "qa_unblock")
            )).scalars().all().__len__())
            assert after == before
        # 合法理由 → 放行 + 写 qa_unblock 行
        r = await c.post(f"/api/drama/shots/{shot_id}/unblock",
                         json={"reason_code": "quality_redo",
                               "reason": "人工确认质检误判，需要放行"})
        assert r.status_code == 200, r.text
        auth_id = r.json()["authorization_id"]
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row.action == "qa_unblock" and row.actor_kind == "user"
        assert row.scope_kind == "shot" and str(shot_id) in row.scope_ids_json
        shot = await s.get(DramaShot, shot_id)
        assert shot.image_status == "pending"


@pytest.mark.asyncio
async def test_qa_unblock_episode_requires_reason(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/qa/episodes/ep_a/unblock", json={})
        assert r.status_code == 422
        r = await c.post("/api/drama/qa/episodes/ep_a/unblock",
                         json={"reason_code": "content_reviewed",
                               "reason": "人工复核整集画面可用"})
        assert r.status_code == 200, r.text
        auth_id = r.json()["authorization_id"]
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row.action == "qa_unblock" and row.scope_kind == "episode"


# --------------------------------------------------------------- budget_raise --
@pytest.mark.asyncio
async def test_budget_raise_requires_reason_only_on_real_change(
    _isolate_data_dir, admin_token,
):
    await _seed()
    async with _client(admin_token) as c:
        # 改其它字段：不要理由
        r = await c.patch("/api/drama/projects/d_a", json={"title": "新标题"})
        assert r.status_code == 200, r.text
        # 传同值预算：不算调预算，不要理由
        r = await c.patch("/api/drama/projects/d_a", json={"budget_cny": 60.0})
        assert r.status_code == 200, r.text
        # 真的调高但缺理由 → 422 且预算不变
        r = await c.patch("/api/drama/projects/d_a", json={"budget_cny": 80.0})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"].startswith("AUTHORIZATION_")
        async with get_session_factory()() as s:
            project = await s.get(DramaProject, "d_a")
            assert float(project.budget_cny) == 60.0
            assert int((await s.execute(
                select(DramaAuthorization).where(
                    DramaAuthorization.action == "budget_raise")
            )).scalars().all().__len__()) == 0
        # 带理由 → 成功并写 budget_raise 行
        r = await c.patch("/api/drama/projects/d_a", json={
            "budget_cny": 80.0, "reason_code": "cost_budget_adjusted",
            "reason": "本集还需再出一版，预算不足"})
        assert r.status_code == 200, r.text
        auth_id = r.json().get("authorization_id")
        assert isinstance(auth_id, int)
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_a")
        assert float(project.budget_cny) == 80.0
        row = await s.get(DramaAuthorization, auth_id)
        assert row.action == "budget_raise" and row.scope_kind == "project"


def test_reason_min_length_and_han_rule():
    """W320 收紧：4–200 字、至少 2 个汉字、单行、禁链接/随机串/价格。"""
    assert auth_mod.normalize_reason("人工确认后放行") == "人工确认后放行"
    for bad, code in (
        ("同意", "AUTHORIZATION_REASON_INVALID"),
        ("12345", "AUTHORIZATION_REASON_INVALID"),
        ("abcd", "AUTHORIZATION_REASON_INVALID"),
        ("人工确认\n放行一下", "AUTHORIZATION_REASON_INVALID"),
        ("见 https://example.com/a", "AUTHORIZATION_REASON_INVALID"),
        ("aaaaaaaaaaaaaaaaaaaaaaaaaaaa", "AUTHORIZATION_REASON_INVALID"),
        ("价格 0.57元/张", "AUTHORIZATION_REASON_SENSITIVE"),
    ):
        with pytest.raises(auth_mod.AuthorizationInvalid) as ei:
            auth_mod.normalize_reason(bad)
        assert ei.value.code == code, bad
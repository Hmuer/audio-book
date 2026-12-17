"""W321：解冻必须授权（`project_unfreeze`）+ `qa_unblock` 默认 reason_code + 动作不混用。

- 冻结中的项目解冻：缺 `reason_code`/`reason` → 422，**项目仍冻结、零写入**；
- 合法 → 解冻 + 同事务写 `project_unfreeze` 行，`authorization_id` 随响应返回；
- 已解冻再解冻 → 幂等成功，**不重复写授权行**；
- 冻结守卫不拦解冻（否则永远解不开）；重复冻结照旧幂等；
- 候选页/整集放行允许省略 `reason_code`（默认 `other`），理由文本仍必填；
- `reset_breaker`（熔断，成本保护）与 `qa_unblock`（质检放行）动作名可区分，不混用。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import (
    DramaAuthorization, DramaEpisode, DramaProject, DramaShot,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import authorizations as auth_mod


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed(*, frozen: bool = True, with_shot: bool = False) -> dict:
    await init_db()
    async with get_session_factory()() as s:
        project = DramaProject(
            id="d_frz", owner_user_id=1, title="解冻测试", style="2D国漫厚涂",
            aspect_ratio="9:16", budget_cny=60.0, spent_cny=0.0,
            created_at=_now(), updated_at=_now(),
        )
        if frozen:
            project.frozen_at = _now()
            project.frozen_reason = "内容要素照搬，停止投入"
        s.add(project)
        out: dict = {}
        if with_shot:
            s.add(DramaEpisode(id="ep_frz", owner_user_id=1, drama_id="d_frz",
                               idx=1, title="第 1 集",
                               created_at=_now(), updated_at=_now()))
            shot = DramaShot(owner_user_id=1, drama_id="d_frz", episode_id="ep_frz",
                             idx=1, scene_desc="镜一", asset_ids_json="[]",
                             lines_json="[]", image_status="blocked")
            s.add(shot)
            await s.commit()
            out["shot_id"] = int(shot.id)
        else:
            await s.commit()
        return out


async def _auth_rows(action: str | None = None) -> list[DramaAuthorization]:
    async with get_session_factory()() as s:
        stmt = select(DramaAuthorization)
        if action:
            stmt = stmt.where(DramaAuthorization.action == action)
        return list((await s.execute(stmt)).scalars().all())


@pytest.mark.asyncio
async def test_unfreeze_requires_reason_and_keeps_frozen(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        # 缺 reason_code / reason → 422
        r = await c.post("/api/drama/projects/d_frz/unfreeze")
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"].startswith("AUTHORIZATION_")
        r = await c.post("/api/drama/projects/d_frz/unfreeze",
                         json={"reason": "人工确认恢复项目投入"})
        assert r.status_code == 422, r.text          # 仍缺 reason_code
        # 理由不合法（纯数字）→ 422
        r = await c.post("/api/drama/projects/d_frz/unfreeze",
                         json={"reason_code": "other", "reason": "12345"})
        assert r.status_code == 422, r.text
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_frz")
        assert project.frozen_at is not None, "422 不许改动冻结状态"
        assert project.frozen_reason == "内容要素照搬，停止投入"
    assert await _auth_rows("project_unfreeze") == [], "422 不许写授权行"


@pytest.mark.asyncio
async def test_unfreeze_writes_authorization_and_is_idempotent(_isolate_data_dir, admin_token):
    await _seed()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_frz/unfreeze",
                         json={"reason_code": "manual_unfreeze",
                               "reason": "人工确认恢复项目投入"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["frozen_at"] is None
        auth_id = body.get("authorization_id")
        assert isinstance(auth_id, int)
        # 已解冻再解冻：幂等成功，不重复记账
        r2 = await c.post("/api/drama/projects/d_frz/unfreeze")
        assert r2.status_code == 200 and r2.json()["frozen_at"] is None
        assert "authorization_id" not in r2.json()
    rows = await _auth_rows("project_unfreeze")
    assert len(rows) == 1, "重复解冻不许重复写授权行"
    row = rows[0]
    assert int(row.id) == auth_id
    assert row.actor_kind == "user" and row.actor_user_id == 1
    assert row.scope_kind == "project" and "d_frz" in row.scope_ids_json
    assert row.reason_code == "manual_unfreeze"
    assert row.reason == "人工确认恢复项目投入"


@pytest.mark.asyncio
async def test_freeze_guard_does_not_block_unfreeze(_isolate_data_dir, admin_token):
    """冻结守卫只拦生成/导出，不拦解冻；重复冻结照旧幂等。"""
    await _seed()
    async with _client(admin_token) as c:
        # 重复冻结：仍 200，不刷新时间
        async with get_session_factory()() as s:
            before = (await s.get(DramaProject, "d_frz")).frozen_at
        r = await c.post("/api/drama/projects/d_frz/freeze", json={"reason": "再看一遍"})
        assert r.status_code == 200
        async with get_session_factory()() as s:
            assert (await s.get(DramaProject, "d_frz")).frozen_at == before
        # 解冻不受冻结守卫影响
        r = await c.post("/api/drama/projects/d_frz/unfreeze",
                         json={"reason_code": "manual_unfreeze",
                               "reason": "人工确认恢复项目投入"})
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_qa_unblock_defaults_reason_code_to_other(_isolate_data_dir, admin_token):
    ctx = await _seed(frozen=False, with_shot=True)
    async with _client(admin_token) as c:
        # 前端当前只发 reason（不带 reason_code）→ 默认 other，不再 422
        r = await c.post(f"/api/drama/shots/{ctx['shot_id']}/unblock",
                         json={"reason": "人工确认质检误判，需要放行"})
        assert r.status_code == 200, r.text
        auth_id = r.json()["authorization_id"]
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row.action == "qa_unblock" and row.reason_code == "other"


@pytest.mark.asyncio
async def test_breaker_and_qa_unblock_actions_are_distinct(_isolate_data_dir, admin_token):
    """候选/整集放行只写 qa_unblock；熔断语义保留 reset_breaker，不混用。"""
    ctx = await _seed(frozen=False, with_shot=True)
    async with _client(admin_token) as c:
        await c.post(f"/api/drama/shots/{ctx['shot_id']}/unblock",
                     json={"reason_code": "quality_redo",
                           "reason": "人工确认质检误判，需要放行"})
        await c.post("/api/drama/qa/episodes/ep_frz/unblock",
                     json={"reason_code": "content_reviewed",
                           "reason": "人工复核整集画面可用"})
    actions = {row.action for row in await _auth_rows()}
    assert actions == {"qa_unblock"}
    assert "reset_breaker" in auth_mod.ACTIONS and "qa_unblock" in auth_mod.ACTIONS
    assert auth_mod.ACTION_LABELS["reset_breaker"] != auth_mod.ACTION_LABELS["qa_unblock"]
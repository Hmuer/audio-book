"""W258：原创闸门分级语义 —— review 可显式人工放行，blocked/unknown 不可。

真实契约：
- `POST /api/inspirations/{item_id}/create`（target_type=drama）是唯一走原创闸门的建项目入口；
- 没有 force：review 仍 409 `ITEM_ORIGINALITY_REVIEW`（默认安全）；
- force=true + 非空 force_reason + 条目 review → 建项目成功，项目写
  `originality_risk=review` 与 `originality_check_id`，并记 `originality_force_override` 日志；
- force=true 但 blocked → 仍 409 `ITEM_ORIGINALITY_HIGH`；unknown → 仍 409 `ORIGINALITY_UNKNOWN`；
- force_reason 空/空白/超长 → 422。

闸门判定用 patched `check_item_originality` 返回固定状态，避免真实检索/LLM。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import DramaProject, InspirationItem
from backend.app.db.session import get_session_factory, init_db


@pytest.fixture(autouse=True)
def _gate_enabled(monkeypatch):
    """conftest 默认把原创闸门关掉；本文件必须开着闸门测语义。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed_item(*, status: str = "review", check_id: int = 74) -> int:
    await init_db()
    async with get_session_factory()() as s:
        item = InspirationItem(
            owner_user_id=1, run_id="run_w258", item_date=_now().date(),
            title="灰烬契约", logline="少年在废土上继承一枚会说话的旧硬币。",
            recommended_type="drama", audience="male", genre_major="玄幻",
            genre_minor="东方玄幻", theme="契约与代价", hook="硬币每晚讲一个死人的故事",
            protagonist_json='{"name": "沈砺"}', scale_json="{}",
            status="new", originality_status=status,
            dedupe_key=f"w258-{status}-{_now().timestamp():.6f}",
            drama_payload_json='{"style": "2D国漫厚涂", "episodes_target": 6}',
            created_at=_now(), updated_at=_now(),
        )
        s.add(item)
        await s.commit()
        return int(item.id)


def _patch_check(monkeypatch, *, status: str, check_id: int = 74, risk: str = "medium"):
    """让闸门拿到固定状态的检查结果（不跑真实检索/LLM）。"""
    from backend.app.services.inspiration import originality as originality_mod

    fake = SimpleNamespace(id=check_id, status=status, risk_level=risk)

    async def _fake_check(*a, **kw):
        return fake

    monkeypatch.setattr(originality_mod, "check_item_originality", _fake_check)
    return fake


async def _projects_for_item(item_id: int) -> list[DramaProject]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaProject).where(DramaProject.source_inspiration_id == item_id)
        )).scalars().all())


@pytest.mark.asyncio
async def test_review_without_force_still_409(_isolate_data_dir, admin_token, monkeypatch):
    item_id = await _seed_item(status="review")
    _patch_check(monkeypatch, status="review")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create",
                         json={"target_type": "drama", "overrides": {}})
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "ITEM_ORIGINALITY_REVIEW"
        assert detail["originality_status"] == "review"
    assert await _projects_for_item(item_id) == []


@pytest.mark.asyncio
async def test_review_force_with_reason_creates_project_and_leaves_trace(
    _isolate_data_dir, admin_token, monkeypatch, caplog,
):
    item_id = await _seed_item(status="review")
    _patch_check(monkeypatch, status="review", check_id=74)
    caplog.set_level(logging.WARNING, logger="backend.app.api.inspiration_routes")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "overrides": {},
            "force": True, "force_reason": "人工核对：同要素仅题材通用，已确认非照搬",
        })
        assert r.status_code in (200, 201), r.text
        project_id = r.json()["project_id"]
        assert r.json()["project_type"] == "drama"

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, project_id)
        item = await s.get(InspirationItem, item_id)
    assert project is not None
    assert project.source_inspiration_id == item_id
    assert project.originality_risk == "review"
    assert project.originality_check_id == 74
    assert item.created_project_type == "drama" and item.created_project_id == project_id

    text = caplog.text
    assert "originality_force_override" in text
    assert project_id in text and "check_id=74" in text
    assert "人工核对" in text


@pytest.mark.asyncio
async def test_blocked_force_still_409_high(_isolate_data_dir, admin_token, monkeypatch):
    item_id = await _seed_item(status="blocked")
    _patch_check(monkeypatch, status="blocked", risk="high")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "force": True, "force_reason": "强行放行",
        })
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "ITEM_ORIGINALITY_HIGH"
    assert await _projects_for_item(item_id) == []


@pytest.mark.asyncio
async def test_unknown_force_still_409(_isolate_data_dir, admin_token, monkeypatch):
    item_id = await _seed_item(status="unknown")
    _patch_check(monkeypatch, status="unknown", risk="unknown")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "force": True, "force_reason": "强行放行",
        })
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "ORIGINALITY_UNKNOWN"
    assert await _projects_for_item(item_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, code", [
    ("", "ORIGINALITY_FORCE_REASON_REQUIRED"),
    ("   \n  ", "ORIGINALITY_FORCE_REASON_REQUIRED"),
    ("x" * 201, "ORIGINALITY_FORCE_REASON_TOO_LONG"),
])
async def test_force_reason_invalid_422(
    _isolate_data_dir, admin_token, monkeypatch, reason, code,
):
    item_id = await _seed_item(status="review")
    _patch_check(monkeypatch, status="review")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "force": True, "force_reason": reason,
        })
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == code
    assert await _projects_for_item(item_id) == []


@pytest.mark.asyncio
async def test_force_does_not_bypass_low_risk_normal_pass(
    _isolate_data_dir, admin_token, monkeypatch,
):
    """low 条目带 force 也照常建项目，不写 review 痕迹。"""
    item_id = await _seed_item(status="low")
    _patch_check(monkeypatch, status="low", risk="low")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "force": True, "force_reason": "顺手带上",
        })
        assert r.status_code in (200, 201), r.text
        project_id = r.json()["project_id"]
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, project_id)
    assert project.originality_risk is None
    assert project.originality_check_id is None
# -*- coding: utf-8 -*-
"""W393 起名 API 契约（前端 W396 只认这 5 个端点）。

覆盖：kinds 形状、generate 不写库、参数错误的 4xx 分支、台账写入/冲突/锁定、
归属隔离（404/403）、未登录 401、`{{` 注入拒绝、ledger-names。
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from backend.app.db.models import InspirationItem

NOW = datetime(2026, 12, 20, 10, 0, 0)
BASE_ITEM = dict(
    owner_user_id=None, run_id="run_naming", item_date=date(2026, 12, 20),
    title="被宗门除名后我靠养猪成圣", logline="一句话卖点",
    recommended_type="drama", audience="male", audience_detail="18-30 男",
    genre_major="玄幻", genre_minor="东方玄幻", theme="核心情绪价值",
    hook="钩子", protagonist_json="{}", scale_json="{}",
    dedupe_key="naming-k1", status="new", created_at=NOW, updated_at=NOW,
)


async def _seed_item(owner_user_id=None, **overrides):
    from backend.app.db.session import get_session_factory

    payload = dict(BASE_ITEM)
    payload["owner_user_id"] = owner_user_id
    payload.update(overrides)
    factory = get_session_factory()
    async with factory() as s:
        item = InspirationItem(**payload)
        s.add(item)
        await s.commit()
        await s.refresh(item)
        return item.id


async def _seed_user(username: str) -> int:
    from backend.app.db.session import get_session_factory
    from backend.app.db.models import User

    factory = get_session_factory()
    async with factory() as s:
        user = User(username=username, password_hash="x", is_active=True)
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user.id


def _client(token: str | None = None):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers=headers)


def _err(resp) -> tuple[str, str]:
    body = resp.json()
    detail = body.get("detail")
    if isinstance(detail, dict):
        return detail.get("code", ""), detail.get("detail", "")
    return "", str(detail)


async def _ledger_count() -> int:
    from backend.app.db.session import get_session_factory
    from backend.app.db.models import NameLedger

    factory = get_session_factory()
    async with factory() as s:
        return (await s.execute(select(func.count()).select_from(NameLedger))).scalar_one()


# ---------------------------------------------------------------------- 鉴权
@pytest.mark.asyncio
async def test_requires_auth(_isolate_data_dir, admin_token):
    async with _client() as c:
        for method, url in (
            ("GET", "/api/naming/kinds"),
            ("POST", "/api/naming/generate"),
            ("GET", "/api/naming/ledger?owner_type=inspiration&owner_id=1"),
        ):
            r = await c.request(method, url)
            assert r.status_code in (401, 403), (method, url, r.status_code)


# ---------------------------------------------------------------------- kinds
@pytest.mark.asyncio
async def test_kinds_contract(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.get("/api/naming/kinds")
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body["naming_version"], str) and len(body["naming_version"]) == 64
    items = body["items"]
    assert {i["kind"] for i in items} == {
        "P", "SECT", "ORG", "PET", "BEAST", "PLACE", "SKILL", "ITEM", "TITLE", "WORK"}
    for item in items:
        assert set(item) >= {"kind", "label", "valid_filters", "quality_tier",
                             "available_count"}
        assert item["quality_tier"] in ("core", "trial")
        assert isinstance(item["available_count"], int) and item["available_count"] >= 1
    core = {i["kind"] for i in items if i["quality_tier"] == "core"}
    assert core == {"P", "SECT", "ORG", "PET", "BEAST", "PLACE"}
    for item in items:
        if item["kind"] in core:
            assert item["available_count"] >= 200, item
    by_kind = {i["kind"]: i for i in items}
    assert "gender" in by_kind["P"]["valid_filters"]
    assert "surname" in by_kind["P"]["valid_filters"]
    assert "gender" not in by_kind["SKILL"]["valid_filters"]
    assert "tone" in by_kind["SECT"]["valid_filters"]


# ------------------------------------------------------------------ generate
@pytest.mark.asyncio
async def test_generate_ok_and_does_not_write_db(_isolate_data_dir, admin_token):
    item_id = await _seed_item(owner_user_id=1)
    async with _client(admin_token) as c:
        r = await c.post("/api/naming/generate",
                         json={"kind": "P", "count": 10, "gender": "female",
                               "era": "modern", "seed": 42})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["seed"] == 42 and isinstance(body["seed"], int)
    assert len(body["naming_version"]) == 64
    assert body["quality_tier"] == "core"
    assert len(body["candidates"]) == 10
    for cand in body["candidates"]:
        assert {"name", "kind", "pinyin", "tone", "length", "tags", "source",
                "score", "why"} <= set(cand)
        assert cand["kind"] == "P" and cand["gender"] == "女"
        assert cand["source"]["license"]
    names = [c["name"] for c in body["candidates"]]
    assert len(set(names)) == len(names), "同批必须去重"
    assert await _ledger_count() == 0, "generate 不得写台账"
    assert item_id  # 只证明这个 owner 存在过，generate 不需要 owner


@pytest.mark.asyncio
async def test_generate_all_kinds(_isolate_data_dir, admin_token):
    kinds = ["P", "SECT", "ORG", "PET", "BEAST", "PLACE", "SKILL", "ITEM", "TITLE", "WORK"]
    async with _client(admin_token) as c:
        for kind in kinds:
            r = await c.post("/api/naming/generate", json={"kind": kind, "count": 3,
                                                           "seed": 5})
            assert r.status_code == 200, (kind, r.text)
            assert len(r.json()["candidates"]) == 3


@pytest.mark.asyncio
async def test_generate_rejects_bad_params(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.post("/api/naming/generate", json={"kind": "NOPE", "count": 5})
        assert r.status_code == 400 and _err(r)[0] == "invalid_kind"

        r = await c.post("/api/naming/generate", json={"kind": "P", "count": 0})
        assert r.status_code == 400 and _err(r)[0] == "invalid_count"

        r = await c.post("/api/naming/generate", json={"kind": "P", "count": 99})
        assert r.status_code == 400 and _err(r)[0] == "invalid_count"

        r = await c.post("/api/naming/generate",
                         json={"kind": "SKILL", "count": 5, "gender": "male"})
        assert r.status_code == 400 and _err(r)[0] == "invalid_filter_value"

        r = await c.post("/api/naming/generate",
                         json={"kind": "P", "count": 5, "length": 9})
        assert r.status_code == 400 and _err(r)[0] == "invalid_filter_value"


@pytest.mark.asyncio
async def test_generate_insufficient_returns_409(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.post("/api/naming/generate",
                         json={"kind": "PET", "count": 50, "tone": "凶萌", "length": 3})
    assert r.status_code == 409
    code, detail = _err(r)
    assert code == "insufficient_candidates" and "50" in detail


# ---------------------------------------------------------------------- 台账
@pytest.mark.asyncio
async def test_ledger_full_flow(_isolate_data_dir, admin_token):
    item_id = await _seed_item(owner_user_id=None)   # owner NULL：任何人可用（旧数据）
    base = f"/api/naming/ledger/inspiration/{item_id}"
    qs = f"/api/naming/ledger?owner_type=inspiration&owner_id={item_id}"
    async with _client(admin_token) as c:
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "name": "陆沉舟"})
        assert r.status_code == 200, r.text
        entry = r.json()["entry"]
        assert entry["name"] == "陆沉舟" and entry["source"] == "manual"
        assert entry["locked"] is False
        assert "normalized_name" not in entry

        # 同槽同名幂等
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "name": "陆沉舟"})
        assert r.status_code == 200 and r.json()["entry"]["id"] == entry["id"]

        # 同项目另一个槽位重名 → 409
        r = await c.put(base, json={"slot": "sect", "kind": "P", "name": "陆沉舟"})
        assert r.status_code == 409 and _err(r)[0] == "name_conflict"

        # 换名
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "name": "林晚晴"})
        assert r.status_code == 200 and r.json()["entry"]["name"] == "林晚晴"

        # 锁定，然后换名被拒
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "action": "lock"})
        assert r.status_code == 200 and r.json()["entry"]["locked"] is True
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "name": "楚风吟"})
        assert r.status_code == 409 and _err(r)[0] == "slot_locked"
        assert "林晚晴" in _err(r)[1]

        # 解锁后可换
        r = await c.put(base, json={"slot": "protagonist", "kind": "P",
                                    "action": "unlock"})
        assert r.status_code == 200 and r.json()["entry"]["locked"] is False
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "name": "楚风吟"})
        assert r.status_code == 200

        # 读台账：活跃 1 条，含历史 3 条
        r = await c.get(qs)
        assert r.status_code == 200
        assert len(r.json()["items"]) == 1
        assert r.json()["items"][0]["name"] == "楚风吟"
        r = await c.get(qs + "&include_superseded=true")
        assert len(r.json()["items"]) == 3

        # ledger-names 只给活跃名字
        r = await c.get(f"/api/naming/ledger-names?owner_type=inspiration&owner_id={item_id}")
        assert r.status_code == 200 and r.json()["names"] == ["楚风吟"]

        # clear
        r = await c.put(base, json={"slot": "protagonist", "kind": "P", "action": "clear"})
        assert r.status_code == 200 and r.json()["entry"]["name"] is None
        r = await c.get(f"/api/naming/ledger-names?owner_type=inspiration&owner_id={item_id}")
        assert r.json()["names"] == []


@pytest.mark.asyncio
async def test_ledger_rejects_template_injection(_isolate_data_dir, admin_token):
    item_id = await _seed_item(owner_user_id=None)
    async with _client(admin_token) as c:
        for bad in ("{{name}}", "}}", "陆\x00沉舟"):
            r = await c.put(f"/api/naming/ledger/inspiration/{item_id}",
                            json={"slot": "protagonist", "kind": "P", "name": bad})
            assert r.status_code == 400, (bad, r.text)
            assert _err(r)[0] == "invalid_name"


@pytest.mark.asyncio
async def test_ledger_unknown_action_and_slot(_isolate_data_dir, admin_token):
    item_id = await _seed_item(owner_user_id=None)
    async with _client(admin_token) as c:
        r = await c.put(f"/api/naming/ledger/inspiration/{item_id}",
                        json={"slot": "protagonist", "kind": "P", "action": "nuke"})
        assert r.status_code == 400
        r = await c.put(f"/api/naming/ledger/inspiration/{item_id}",
                        json={"slot": "ghost", "kind": "P", "action": "lock"})
        assert r.status_code == 400 and "还没有记录" in _err(r)[1]


# ---------------------------------------------------------------------- 归属
@pytest.mark.asyncio
async def test_owner_not_found_is_404(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.get("/api/naming/ledger?owner_type=inspiration&owner_id=999999")
        assert r.status_code == 404
        r = await c.put("/api/naming/ledger/inspiration/999999",
                        json={"slot": "a", "kind": "P", "name": "青云"})
        assert r.status_code == 404
        r = await c.get("/api/naming/ledger?owner_type=bogus&owner_id=1")
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_other_users_item_is_403_and_admin_is_allowed(_isolate_data_dir, admin_token):
    from backend.app.services.auth import create_access_token

    other_id = await _seed_user("naming_other")
    item_id = await _seed_item(owner_user_id=other_id)
    base = f"/api/naming/ledger/inspiration/{item_id}"
    qs = f"/api/naming/ledger?owner_type=inspiration&owner_id={item_id}"
    token, _ = create_access_token("naming_other")
    async with _client(token) as c:
        assert (await c.get(qs)).status_code == 200     # 自己的
    async with _client(admin_token) as c:
        assert (await c.get(qs)).status_code == 200     # admin 放行
    # 另一个普通用户 → 403
    third_id = await _seed_user("naming_third")
    token3, _ = create_access_token("naming_third")
    async with _client(token3) as c:
        r = await c.get(qs)
        assert r.status_code == 403
        r = await c.put(base, json={"slot": "a", "kind": "P", "name": "青云"})
        assert r.status_code == 403
    assert third_id

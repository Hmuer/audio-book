"""W242：按状态版本取定妆图（只读缩略图接口）。

覆盖：
- 有图 200（内容类型正确、字节一致）；
- 无图 404：从未生成 `ASSET_STATE_IMAGE_MISSING` / 在途生成 `IMAGE_PENDING`（DB pending 宽限 + 进程内在途）；
- `state` 不属于该 asset → 404 `ASSET_STATE_NOT_FOUND`；
- 本地文件丢失但对象存储有 key → 回源成功；
- 未登录 401 / 非归属用户 403。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.db.models import DramaAsset, DramaAssetState, DramaProject
from backend.app.db.session import get_session_factory, init_db


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"w242-state-image"


def _client(token: str | None) -> AsyncClient:
    from backend.app.main import app

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers=headers)


async def _make_user(username: str) -> str:
    from backend.app.db.models import User
    from backend.app.services.auth import create_access_token, hash_password

    await init_db()
    async with get_session_factory()() as s:
        s.add(User(username=username, password_hash=hash_password("pw123456"),
                   is_active=True, must_change_password=False))
        await s.commit()
    token, _ = create_access_token(username)
    return token


async def _seed_state(
    *, image_path: str | None = None, image_key: str | None = None,
    image_status: str = "pending", updated_at: datetime | None = None,
) -> dict:
    """建项目 + 资产 + 一个 default 状态行，返回各 id。"""
    await init_db()
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w242", owner_user_id=1, title="状态取图",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        asset = DramaAsset(owner_user_id=1, drama_id="d_w242", kind="character",
                           name="林昭", desc_json='{"locked_prompt": "灰衣"}',
                           profile_json="{}", status="imaged")
        s.add(asset)
        await s.flush()
        state = DramaAssetState(
            asset_id=int(asset.id), state_key="default", label="默认",
            overrides_json="{}", locked_prompt="灰衣", version=1,
            image_path=image_path, image_key=image_key,
            image_status=image_status,
            created_at=_now(), updated_at=updated_at or _now(),
        )
        s.add(state)
        await s.commit()
        return {"asset_id": int(asset.id), "state_id": int(state.id)}


@pytest.mark.asyncio
async def test_state_image_200_content_type(_isolate_data_dir, admin_token, tmp_path):
    png = tmp_path / "state_default.png"
    png.write_bytes(_png_bytes())
    ids = await _seed_state(image_path=str(png), image_status="imaged")
    async with _client(admin_token) as c:
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("image/png")
        assert r.content == png.read_bytes()
        assert "Content-Disposition" in r.headers


@pytest.mark.asyncio
async def test_state_image_missing_returns_code(_isolate_data_dir, admin_token):
    ids = await _seed_state(image_status="pending",
                            updated_at=_now() - timedelta(hours=2))
    async with _client(admin_token) as c:
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image")
        assert r.status_code == 404, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "ASSET_STATE_IMAGE_MISSING"
        assert detail["state_id"] == ids["state_id"]


@pytest.mark.asyncio
async def test_state_image_pending_when_generation_in_flight(
    _isolate_data_dir, admin_token,
):
    ids = await _seed_state(image_status="pending", updated_at=_now())
    async with _client(admin_token) as c:
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image")
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "IMAGE_PENDING"

    # 进程内「正在出图」也应返回 IMAGE_PENDING（即使 DB 行看起来是旧的 pending）
    from backend.app.services.drama import assets as assets_mod

    async with get_session_factory()() as s:
        row = await s.get(DramaAssetState, ids["state_id"])
        row.updated_at = _now() - timedelta(hours=2)
        await s.commit()
    assets_mod.try_begin_asset_run(ids["asset_id"], "default")
    try:
        async with _client(admin_token) as c:
            r = await c.get(
                f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image")
            assert r.status_code == 404
            assert r.json()["detail"]["code"] == "IMAGE_PENDING"
    finally:
        assets_mod.end_asset_run(ids["asset_id"], "default")


@pytest.mark.asyncio
async def test_state_image_cross_asset_is_404(_isolate_data_dir, admin_token):
    ids = await _seed_state(image_status="pending",
                            updated_at=_now() - timedelta(hours=2))
    async with get_session_factory()() as s:
        other = DramaAsset(owner_user_id=1, drama_id="d_w242", kind="character",
                           name="别人", desc_json="{}", profile_json="{}",
                           status="imaged")
        s.add(other)
        await s.flush()
        foreign = DramaAssetState(
            asset_id=int(other.id), state_key="default", label="默认",
            overrides_json="{}", locked_prompt="x", version=1,
            image_status="imaged", created_at=_now(), updated_at=_now(),
        )
        s.add(foreign)
        await s.commit()
        foreign_id = int(foreign.id)

    async with _client(admin_token) as c:
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/{foreign_id}/image")
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "ASSET_STATE_NOT_FOUND"
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/999999/image")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_state_image_falls_back_to_storage_key(
    _isolate_data_dir, admin_token, monkeypatch, tmp_path,
):
    """本地文件缺失但对象存储有 key → 按归档回源取回（不暴露 key）。"""
    from backend.app.services.drama import archive as archive_mod

    missing = tmp_path / "gone.png"  # 不存在
    ids = await _seed_state(image_path=str(missing),
                            image_key="drama/d_w242/assets/state_default.png",
                            image_status="imaged")
    payload = _png_bytes()

    class _FakeStorage:
        async def fetch_to(self, *, key, dest):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(payload)
            return True

    monkeypatch.setattr(archive_mod, "get_storage", lambda: _FakeStorage())
    async with _client(admin_token) as c:
        r = await c.get(
            f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image")
        assert r.status_code == 200, r.text
        assert r.content == payload
        assert "state_default.png" not in r.headers.get("content-disposition", "")
        assert "drama/" not in r.headers.get("content-disposition", "")


@pytest.mark.asyncio
async def test_state_image_requires_login_and_owner(
    _isolate_data_dir, admin_token,
):
    ids = await _seed_state(image_status="pending",
                            updated_at=_now() - timedelta(hours=2))
    url = f"/api/drama/assets/{ids['asset_id']}/states/{ids['state_id']}/image"
    async with _client(None) as c:
        r = await c.get(url)
        assert r.status_code in (401, 403), r.text

    other = await _make_user("w242_other")
    async with _client(other) as c:
        r = await c.get(url)
        assert r.status_code == 403, r.text
"""W231：资产字段化编辑（整块替换防丢键）+ 单目标/单状态出图。

全部离线、零付费：provider 一律 mock，后台任务一律替换为记录器。
覆盖：
1. `asset_profile` / `asset_state` 的 PATCH 是整块替换 → 缺 `desc.locked_prompt` /
   空 `locked_prompt` 返回 422 且点名缺哪个键；完整对象保存成功、未提交的键保持原值；
2. 资产级重出图不再拒绝 prop（道具也出定妆图）；
3. 单状态重出图只排该 state_key 的任务、不影响其它 state；并发重复点击第二次返回 running；
4. 非 default 状态出图失败不改变原有图与资产 status（失败不改变原图）。
"""
from __future__ import annotations

import asyncio
import json
import struct
import zlib
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import (
    DramaAsset,
    DramaAssetState,
    DramaProject,
    DramaUsage,
)
from backend.app.db.session import get_session_factory, init_db


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 64, h: int = 114, rgb=(120, 90, 60)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


class _Image:
    """够用的假图片通道：非 libtv，不触发积分单价 fail-closed。"""

    provider = "fake"
    model = "fake-image"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("上游失败（测试用）")
        return _png()


@pytest.fixture(autouse=True)
def _fresh_runs(monkeypatch):
    """每个用例清空「在途」集合（隔离库的资产 id 会从 1 重来）。"""
    from backend.app.services.drama import assets as assets_mod

    monkeypatch.setattr(assets_mod, "_RUNNING_ASSET_STATES", set())


async def _seed_project(drama_id: str = "d_w231") -> str:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="w231",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        await s.commit()
    return drama_id


async def _seed_asset(drama_id: str, *, kind: str = "character",
                      name: str = "林昭", desc: dict | None = None,
                      profile: dict | None = None, **kw) -> int:
    async with get_session_factory()() as s:
        asset = DramaAsset(
            owner_user_id=1, drama_id=drama_id, kind=kind, name=name,
            desc_json=json.dumps(desc if desc is not None else
                                 {"locked_prompt": "旧锚描述", "desc": "旧说明"},
                                 ensure_ascii=False),
            profile_json=json.dumps(profile or {}, ensure_ascii=False),
            status=kw.pop("status", "imaged"), **kw,
        )
        s.add(asset)
        await s.commit()
        return int(asset.id)


async def _seed_state(asset_id: int, *, state_key: str, label: str,
                      locked_prompt: str, image_path: str | None = None,
                      image_status: str | None = None) -> int:
    async with get_session_factory()() as s:
        st = DramaAssetState(
            asset_id=asset_id, state_key=state_key, label=label,
            overrides_json="{}", locked_prompt=locked_prompt,
            image_path=image_path,
            image_status=image_status or ("imaged" if image_path else "pending"),
            version=1,
        )
        s.add(st)
        await s.commit()
        return int(st.id)


async def _get_asset(asset_id: int) -> DramaAsset:
    async with get_session_factory()() as s:
        return await s.get(DramaAsset, int(asset_id))


async def _get_state(state_id: int) -> DramaAssetState:
    async with get_session_factory()() as s:
        return await s.get(DramaAssetState, int(state_id))


# ---------------------------------------------------------------- 1) 防丢键 --

@pytest.mark.asyncio
async def test_profile_patch_missing_locked_prompt_is_422(
    _isolate_data_dir, admin_token,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did)
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/drama/content/asset_profile/{aid}", json={
            "expected_version": 0,
            # 少了 desc.locked_prompt：整块替换会把出图文字锚清空
            "content": {"name": "林昭", "profile": {}, "desc": {"desc": "只改说明"}},
        })
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert "desc.locked_prompt" in json.dumps(detail, ensure_ascii=False)
        assert detail.get("code") == "CONTENT_INVALID"

        # 未保存成功：业务表保持原值
        r = await c.get(f"/api/drama/content/asset_profile/{aid}")
        assert r.status_code == 200
        assert r.json()["content"]["desc"]["locked_prompt"] == "旧锚描述"


@pytest.mark.asyncio
async def test_profile_patch_complete_object_keeps_other_fields(
    _isolate_data_dir, admin_token,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(
        did, role_type="protagonist", gender="male",
        profile={"speech_style": "旧风格"},
        desc={"locked_prompt": "旧锚", "extra": "保留我"},
    )
    async with get_session_factory()() as s:
        a = await s.get(DramaAsset, aid)
        a.voice_id = "minimax:male-1"
        a.voice_speed = 0.9
        a.voice_pitch = -2.0
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.patch(f"/api/drama/content/asset_profile/{aid}", json={
            "expected_version": 0,
            "content": {
                "name": "林昭（改）",
                "profile": {"speech_style": "新风格"},
                "desc": {"locked_prompt": "新锚", "extra": "保留我"},
            },
        })
        assert r.status_code == 200, r.text

        body = (await c.get(f"/api/drama/content/asset_profile/{aid}")).json()
        content = body["content"]
        assert content["name"] == "林昭（改）"
        assert content["profile"]["speech_style"] == "新风格"
        assert content["desc"]["locked_prompt"] == "新锚"
        # 未提交的顶层字段保持原值（voice 是按键合并）
        assert content["voice"]["voice_id"] == "minimax:male-1"
        assert content["voice"]["speed"] == 0.9 and content["voice"]["pitch"] == -2.0
        assert content["role_type"] == "protagonist"
        assert content["gender"] == "male"


@pytest.mark.asyncio
async def test_state_patch_empty_locked_prompt_is_422(
    _isolate_data_dir, admin_token,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did)
    sid = await _seed_state(aid, state_key="hurt", label="受伤",
                            locked_prompt="左臂缠绷带")
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/drama/content/asset_state/{sid}", json={
            "expected_version": 0,
            "content": {"label": "受伤", "locked_prompt": "", "overrides": {}},
        })
        assert r.status_code == 422, r.text
        assert "locked_prompt" in json.dumps(r.json()["detail"], ensure_ascii=False)

        r = await c.patch(f"/api/drama/content/asset_state/{sid}", json={
            "expected_version": 0,
            "content": {"label": "受伤", "locked_prompt": "左臂缠绷带、额头贴创可贴",
                        "overrides": {}},
        })
        assert r.status_code == 200, r.text
        assert r.json()["version"] == 1


# ------------------------------------------------------- 2) prop 不再被拒 --

def _patch_regen(monkeypatch, prov, recorder):
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import assets as assets_mod

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(assets_mod, "generate_asset_state_image_guarded", recorder)
    monkeypatch.setattr(assets_mod, "asset_run_in_flight",
                        _always_free)


async def _always_free(*a, **kw) -> bool:
    return False


@pytest.mark.asyncio
async def test_prop_regenerate_is_accepted(
    _isolate_data_dir, db_session, admin_token, monkeypatch,
):
    """W231：旧接口对 prop 返回 422「道具不出定妆图」是缺陷，现已修正。"""
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did, kind="prop", name="缺口铜钱", status="imaged",
                            desc={"locked_prompt": "铜钱缺了一角"})
    calls: list[dict] = []

    async def rec(*args, **kwargs):
        calls.append(kwargs)

    _patch_regen(monkeypatch, _Image(), rec)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/assets/{aid}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["status"] == "accepted" and body["accepted"] is True
        assert body["asset_kind"] == "prop" and body["state_key"] == "default"
        await asyncio.sleep(0)
        assert len(calls) == 1
        assert calls[0].get("state_key") == "default"


# ------------------------------------------------- 3) 单状态出图 / 去重 --

@pytest.mark.asyncio
async def test_state_regenerate_targets_only_that_state(
    _isolate_data_dir, db_session, admin_token, monkeypatch, tmp_path,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did, status="imaged")
    default_bg = tmp_path / "default.png"
    default_bg.write_bytes(_png())
    default_sid = await _seed_state(aid, state_key="default", label="默认",
                                    locked_prompt="旧锚", image_path=str(default_bg))
    hurt_sid = await _seed_state(aid, state_key="hurt", label="受伤",
                                 locked_prompt="左臂缠绷带")
    calls: list[dict] = []

    async def rec(*args, **kwargs):
        calls.append(kwargs)

    _patch_regen(monkeypatch, _Image(), rec)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/assets/{aid}/states/{hurt_sid}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["status"] == "accepted"
        assert body["state_key"] == "hurt"
        assert body["state_id"] == hurt_sid
        assert body["version"] == 1, "该状态尚无图，直接落在当前版本"
        await asyncio.sleep(0)
        assert calls and calls[0].get("state_id") == hurt_sid
        assert calls[0].get("state_key") == "hurt"

    # 其它状态（default）与资产整体状态不受影响
    st = await _get_state(default_sid)
    assert st.image_status == "imaged" and st.image_path == str(default_bg)
    assert (await _get_asset(aid)).status == "imaged"


@pytest.mark.asyncio
async def test_state_regenerate_same_state_twice_is_deduplicated(
    _isolate_data_dir, db_session, admin_token, monkeypatch,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did, status="imaged")
    sid = await _seed_state(aid, state_key="hurt", label="受伤", locked_prompt="绷带")
    calls: list[dict] = []

    async def rec(*args, **kwargs):
        calls.append(kwargs)  # 故意不释放在途标记，模拟「还在跑」

    _patch_regen(monkeypatch, _Image(), rec)
    async with _client(admin_token) as c:
        r1 = await c.post(f"/api/drama/assets/{aid}/states/{sid}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        r2 = await c.post(f"/api/drama/assets/{aid}/states/{sid}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r1.json()["status"] == "accepted"
        assert r2.status_code == 202
        assert r2.json()["status"] == "running"
        assert r2.json()["deduplicated"] is True and r2.json()["accepted"] is False
        await asyncio.sleep(0)
        assert len(calls) == 1, "重复点击不得重复排任务（也就不会重复扣费）"


@pytest.mark.asyncio
async def test_state_regenerate_unknown_state_is_404(
    _isolate_data_dir, db_session, admin_token, monkeypatch,
):
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did)
    other = await _seed_asset(did, name="别的资产")
    foreign = await _seed_state(other, state_key="hurt", label="受伤", locked_prompt="x")

    calls: list[dict] = []

    async def rec(*args, **kwargs):
        calls.append(kwargs)

    _patch_regen(monkeypatch, _Image(), rec)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/assets/{aid}/states/{foreign}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "ASSET_STATE_NOT_FOUND"
        r = await c.post(f"/api/drama/assets/{aid}/states/999999/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 404


# ------------------------------------- 4) 失败不改变原图（服务层真实路径） --

def _patch_service(monkeypatch, prov):
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import assets as assets_mod

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(assets_mod, "archive_in_background", lambda *a, **k: None)


@pytest.mark.asyncio
async def test_non_default_state_failure_keeps_original_image(
    _isolate_data_dir, monkeypatch, tmp_path,
):
    from backend.app.services.drama import assets as assets_mod

    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did, status="imaged")
    default_bg = tmp_path / "default.png"
    default_bg.write_bytes(_png())
    default_sid = await _seed_state(aid, state_key="default", label="默认",
                                    locked_prompt="旧锚", image_path=str(default_bg))
    hurt_sid = await _seed_state(aid, state_key="hurt", label="受伤",
                                 locked_prompt="左臂缠绷带")
    prov = _Image(fail=True)
    _patch_service(monkeypatch, prov)

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, did)
    with pytest.raises(RuntimeError):
        await assets_mod.generate_asset_image(
            did, 1, aid, project, state_id=hurt_sid,
        )

    hurt = await _get_state(hurt_sid)
    assert hurt.image_status == "failed" and not hurt.image_path
    default = await _get_state(default_sid)
    assert default.image_status == "imaged" and default.image_path == str(default_bg)
    asset = await _get_asset(aid)
    assert asset.status == "imaged", "非 default 状态失败不得把主资产标 failed"

    async with get_session_factory()() as s:
        usage = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == did)
        )).scalars().all()
    assert usage and all(u.status == "upstream_failed" for u in usage)


@pytest.mark.asyncio
async def test_non_default_state_success_does_not_touch_default(
    _isolate_data_dir, monkeypatch, tmp_path,
):
    from backend.app.services.drama import assets as assets_mod

    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(did, status="imaged")
    default_bg = tmp_path / "default.png"
    default_bg.write_bytes(_png())
    default_sid = await _seed_state(aid, state_key="default", label="默认",
                                    locked_prompt="旧锚", image_path=str(default_bg))
    hurt_sid = await _seed_state(aid, state_key="hurt", label="受伤",
                                 locked_prompt="左臂缠绷带")
    prov = _Image()
    _patch_service(monkeypatch, prov)

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, did)
    await assets_mod.generate_asset_image(did, 1, aid, project, state_id=hurt_sid)

    hurt = await _get_state(hurt_sid)
    assert hurt.image_status == "imaged" and hurt.image_path
    default = await _get_state(default_sid)
    assert default.image_status == "imaged" and default.image_path == str(default_bg)
    asset = await _get_asset(aid)
    # 资产级字段只在 default 成功时回写；这里 default 没重出，所以保持原值（seeded 为空）
    assert asset.image_path is None, "非 default 状态成功不得回写资产级字段"
    assert asset.status == "imaged"

@pytest.mark.asyncio
async def test_profile_technical_keys_survive_and_edited_keys_are_locked(
    _isolate_data_dir, admin_token,
):
    """技术键（_sources/_locked_by_user）由服务端维护；用户改过的键自动进锁定清单。"""
    await init_db()
    did = await _seed_project()
    aid = await _seed_asset(
        did,
        profile={"look": "旧外观", "_sources": {"look": "agent", "arc": "agent"},
                 "_locked_by_user": ["arc"]},
        desc={"locked_prompt": "旧锚", "_note": "服务端备注"},
    )
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/drama/content/asset_profile/{aid}", json={
            "expected_version": 0,
            "content": {"name": "林昭", "profile": {"look": "新外观"},
                        "desc": {"locked_prompt": "新锚"}},
        })
        assert r.status_code == 200, r.text
        content = (await c.get(f"/api/drama/content/asset_profile/{aid}")).json()["content"]
        profile = content["profile"]
        assert profile["look"] == "新外观"
        assert profile["_sources"] == {"look": "agent", "arc": "agent"}, "_sources 不得丢"
        assert set(profile["_locked_by_user"]) == {"arc", "look"}, "改过的键要锁住"
        assert content["desc"]["_note"] == "服务端备注", "desc 技术键不得被整块替换清掉"


@pytest.mark.asyncio
async def test_rollback_is_not_blocked_by_field_loss_guard(
    _isolate_data_dir, admin_token,
):
    """回滚是显式选择历史版本：哪怕那版没有 locked_prompt，也不能被防丢键 422 挡住。"""
    from backend.app.services.drama import content_versions as cv

    await init_db()
    await cv.ensure_content_schema()
    did = await _seed_project()
    aid = await _seed_asset(did, desc={})  # 老资产：desc 里没有 locked_prompt

    async def _save(version: int, desc: dict) -> None:
        async with get_session_factory()() as s:
            await cv.append_content_version(
                s, drama_id=did, target_type="asset_profile", target_id=str(aid),
                content={"name": "林昭", "profile": {}, "desc": desc},
                source="human", expected_version=version,
            )
            await s.commit()

    await _save(0, {})                      # v1：desc 为空（当时合法）
    await _save(1, {"locked_prompt": "新锚"})  # v2：补上文字锚
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/content/asset_profile/{aid}/rollback",
                         json={"to_version": 1, "expected_version": 2})
        assert r.status_code == 200, r.text
        assert r.json()["version"] == 3
        content = (await c.get(f"/api/drama/content/asset_profile/{aid}")).json()["content"]
        assert not content["desc"].get("locked_prompt")

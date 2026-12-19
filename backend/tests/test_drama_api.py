"""AI 漫剧 API 单测：创建/列表/集/阶段依赖链/HITL 乐观锁/状态/成本/降级。"""
from __future__ import annotations

import json
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def volts_fields(item: dict) -> bool:
    return all(
        k in item for k in (
            "seq", "title", "summary", "status", "episode_count",
            "text_ready_count", "media_ready_count", "media_progress_count",
        )
    )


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
    """取一个可用集：项目创建时已建满空集壳，取第一集；没有壳时追加一集。"""
    r = await c.get(f"/api/drama/projects/{drama_id}/episodes?limit=1")
    assert r.status_code == 200, r.text
    items = r.json().get("items") or []
    if items:
        return items[0]
    r = await c.post(f"/api/drama/projects/{drama_id}/episodes")
    assert r.status_code == 200, r.text
    return r.json()["items"][-1]


@pytest.mark.asyncio
async def test_create_list_and_detail(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create_project(c, script_source_text="原著文本" * 10)
        assert proj["status"] == "draft"
        assert proj["source_type"] == "manual"
        # 默认预算取配置项（默认 8.0；生产 .env 可覆盖为 60），不写死字面量
        from backend.app.core.config import settings as _settings
        assert proj["budget_cny"] == float(_settings.DRAMA_BUDGET_CNY_PER_PROJECT)

        r = await c.get("/api/drama/projects")
        assert r.status_code == 200
        assert r.json()["total"] == 1

        ep = await _add_episode(c, proj["id"])
        assert ep["idx"] == 1 and ep["status"] == "draft"

        r = await c.get(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200
        detail = r.json()
        # 一键建满：创建项目即为 episodes_target(10) 个空集壳
        assert len(detail["episodes"]) == 10
        assert detail["episodes"][0]["id"] == ep["id"]
        # 瘦身契约：不含 script_json / prev_summary
        assert "script_json" not in detail["episodes"][0]
        assert "prev_summary" not in detail["episodes"][0]

        # 分页契约
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?volume_seq=1&offset=0&limit=3")
        assert r.status_code == 200
        page = r.json()
        assert page["total"] == 10 and len(page["items"]) == 3
        assert page["items"][0]["text_status"] == "draft"
        assert page["items"][0]["media_status"] == "draft"
        assert page["items"][0]["has_script"] is False
        # 越界 offset → 空 items，total 不变
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?volume_seq=1&offset=999")
        assert r.json()["items"] == [] and r.json()["total"] == 10

        # 卷契约
        r = await c.get(f"/api/drama/projects/{proj['id']}/volumes")
        assert r.status_code == 200
        vols = r.json()["items"]
        assert len(vols) == 1 and vols[0]["seq"] == 1
        assert vols[0]["episode_count"] == 10
        assert volts_fields(vols[0])

        # 状态接口：无视频模型 → video_active False
        r = await c.get("/api/drama/status")
        body = r.json()
        assert body["enabled"] is True
        assert body["video_active"] is False


@pytest.mark.asyncio
async def test_stage_dependency_chain(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import drama_routes

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        return {"task_id": "task_x", "status": "queued"}
    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])

        # 未生成大纲 → script 422「请先生成大纲与设定」
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/script", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "STAGE_PREREQUISITE_MISSING"
        assert "请先生成大纲与设定" in r.json()["detail"]["detail"]

        # 生成 outline 后（直接写 outline_json 模拟）script on draft → 202
        from backend.app.db.session import get_session_factory
        async with get_session_factory()() as s:
            p_row = await s.get(DramaProject, proj["id"])
            p_row.outline_json = '{"synopsis": "测试大纲"}'
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/script", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 202

        # assets 需 scripted → 422（episode 仍是 draft）
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/assets", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 422

        # 手动把 episode 置 scripted 后 assets → 202
        async with get_session_factory()() as s:
            e = await s.get(DramaEpisode, ep["id"])
            e.status = "scripted"
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/assets", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 202

        # video 未配置 → 409
        async with get_session_factory()() as s:
            e = await s.get(DramaEpisode, ep["id"])
            e.status = "voiced"
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/video", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 409
        assert r.json()["detail"].startswith("未配置视频模型")

        # compose 需 voiced（图文版）→ 202
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/compose", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
        assert r.status_code == 202


@pytest.mark.asyncio
async def test_stage_conflict_when_running(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory
    from backend.app.db.models import DramaGenerationTask

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            p_row = await s.get(DramaProject, proj["id"])
            p_row.outline_json = '{"synopsis": "测试大纲"}'
            s.add(DramaGenerationTask(
                id="task_run", owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                stage="script", status="running", created_at=_now(), updated_at=_now(),
            ))
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/script", json={"reason_code": "test", "reason": "自动化测试", "episode_id": ep["id"]})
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
        r = await c.post(f"/api/drama/projects/{proj['id']}/unblock", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 409
        # 调大预算后解除
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={
            "budget_cny": 20.0, "reason_code": "cost_override",
            "reason": "人工核定后调大预算"})
        assert r.status_code == 200
        r = await c.post(f"/api/drama/projects/{proj['id']}/unblock", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 200
        assert r.json()["status"] != "blocked"


@pytest.mark.asyncio
async def test_patch_episodes_target_cannot_shrink_and_fills_new_shells(
    _isolate_data_dir, admin_token,
):
    async with _client(admin_token) as c:
        proj = await _create_project(c)  # target=10 → 10 个空集壳
        # 缩到 1（低于已有最大集号）→ 422
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={"episodes_target": 1})
        assert r.status_code == 422
        # 调到 12 → 200，并自动补齐到 12 个集壳
        r = await c.patch(f"/api/drama/projects/{proj['id']}", json={"episodes_target": 12})
        assert r.status_code == 200
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?limit=50")
        assert r.json()["total"] == 12
        # 11、12 集自动落第 1 卷（默认 20 集/卷）
        r = await c.get(f"/api/drama/projects/{proj['id']}/volumes")
        assert r.json()["items"][0]["episode_count"] == 12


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


# =====================================================================
# 7.9 媒体访问（分镜图 / 配音 / 视频 / 定妆图）
# =====================================================================

async def _make_user(username: str) -> str:
    """建一个普通用户并返回 JWT。"""
    from backend.app.db.models import User
    from backend.app.db.session import get_session_factory, init_db
    from backend.app.services.auth import create_access_token, hash_password

    await init_db()
    async with get_session_factory()() as s:
        s.add(User(username=username, password_hash=hash_password("pw123456"),
                   is_active=True, must_change_password=False))
        await s.commit()
    token, _ = create_access_token(username)
    return token


async def _seed_media_rows(drama_id: str, ep_id: str, *, with_files: bool = True):
    """建角色资产 + 分镜，按需写本地图片/音频文件。返回 (shot_id, asset_id)。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.session import get_session_factory

    data_dir = Path(cfgmod.settings.DATA_DIR) / "drama" / drama_id
    (data_dir / "shots").mkdir(parents=True, exist_ok=True)
    (data_dir / "audio").mkdir(parents=True, exist_ok=True)
    (data_dir / "assets").mkdir(parents=True, exist_ok=True)

    async with get_session_factory()() as s:
        shot = DramaShot(
            owner_user_id=None, drama_id=drama_id, episode_id=ep_id, idx=2,
            scene_desc="天台对峙", asset_ids_json="[]", lines_json="[]",
        )
        asset = DramaAsset(owner_user_id=None, drama_id=drama_id, kind="character",
                           name="林昭", desc_json="{}", status="imaged")
        s.add_all([shot, asset])
        await s.commit()
        await s.refresh(shot)
        await s.refresh(asset)
        shot_id, asset_id = shot.id, asset.id

        if with_files:
            (data_dir / "shots" / f"shot_{shot_id}.png").write_bytes(b"PNGDATA")
            (data_dir / "audio" / f"shot_{shot_id}.mp3").write_bytes(b"MP3DATA")
            (data_dir / "assets" / f"asset_{asset_id}.png").write_bytes(b"ASSETPNG")
            shot.image_path = str(data_dir / "shots" / f"shot_{shot_id}.png")
            shot.audio_path = str(data_dir / "audio" / f"shot_{shot_id}.mp3")
            asset.image_path = str(data_dir / "assets" / f"asset_{asset_id}.png")
            await s.commit()
    return shot_id, asset_id


@pytest.mark.asyncio
async def test_shot_and_asset_media_local_200(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        shot_id, asset_id = await _seed_media_rows(proj["id"], ep["id"])

        r = await c.get(f"/api/drama/shots/{shot_id}/image")
        assert r.status_code == 200, r.text
        assert r.content == b"PNGDATA"
        assert r.headers["content-type"] == "image/png"
        assert "filename*=UTF-8''" in r.headers["content-disposition"]
        assert "分镜2" in urllib.parse.unquote(r.headers["content-disposition"])

        r = await c.get(f"/api/drama/shots/{shot_id}/audio")
        assert r.status_code == 200
        assert r.content == b"MP3DATA"
        assert r.headers["content-type"] == "audio/mpeg"

        r = await c.get(f"/api/drama/assets/{asset_id}/image")
        assert r.status_code == 200
        assert r.content == b"ASSETPNG"

        # 视频未生成 → 404
        r = await c.get(f"/api/drama/shots/{shot_id}/video")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_shot_video_remote_url_redirect(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        shot_id, _asset_id = await _seed_media_rows(proj["id"], ep["id"])
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, shot_id)
            shot.video_path = "https://cdn.example.com/drama/shot.mp4"
            shot.video_status = "ready"
            await s.commit()
        r = await c.get(f"/api/drama/shots/{shot_id}/video")
        assert r.status_code == 302
        assert r.headers["location"] == "https://cdn.example.com/drama/shot.mp4"


@pytest.mark.asyncio
async def test_media_storage_key_redirect(_isolate_data_dir, admin_token, monkeypatch):
    """路径字段是对象存储 key（非本地文件）→ 签名直链 302。"""
    from backend.app.api import drama_routes
    from backend.app.db.session import get_session_factory

    class _FakeStorage:
        archives_remotely = True

        def url(self, key, *, filename=None, disposition="inline"):
            return f"https://cos.example.com/{key}?sign=1"

    monkeypatch.setattr(drama_routes, "get_storage", lambda: _FakeStorage())

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        shot_id, asset_id = await _seed_media_rows(proj["id"], ep["id"], with_files=False)
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, shot_id)
            shot.image_path = "drama/xx/shots/shot_1.png"
            shot.audio_path = "drama/xx/audio/shot_1.mp3"
            asset = await s.get(DramaAsset, asset_id)
            asset.image_path = "drama/xx/assets/asset_1.png"
            await s.commit()

        r = await c.get(f"/api/drama/shots/{shot_id}/image")
        assert r.status_code == 302
        assert "sign=1" in r.headers["location"]
        r = await c.get(f"/api/drama/shots/{shot_id}/audio")
        assert r.status_code == 302
        r = await c.get(f"/api/drama/assets/{asset_id}/image")
        assert r.status_code == 302


@pytest.mark.asyncio
async def test_media_missing_file_404(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        shot_id, asset_id = await _seed_media_rows(proj["id"], ep["id"], with_files=False)
        # 路径为 None → 404
        for path in (
            f"/api/drama/shots/{shot_id}/image",
            f"/api/drama/shots/{shot_id}/audio",
            f"/api/drama/shots/{shot_id}/video",
            f"/api/drama/assets/{asset_id}/image",
        ):
            r = await c.get(path)
            assert r.status_code == 404, path


@pytest.mark.asyncio
async def test_media_owner_check_and_admin(_isolate_data_dir, admin_token):
    other_token = await _make_user("other_media")

    async with _client(admin_token) as admin:
        proj = await _create_project(admin)
        ep = await _add_episode(admin, proj["id"])
        shot_id, asset_id = await _seed_media_rows(proj["id"], ep["id"])

        # 普通用户越权 → 403（4 个接口都校验归属）
        async with _client(other_token) as other:
            for path in (
                f"/api/drama/shots/{shot_id}/image",
                f"/api/drama/shots/{shot_id}/audio",
                f"/api/drama/shots/{shot_id}/video",
                f"/api/drama/assets/{asset_id}/image",
            ):
                r = await other.get(path)
                assert r.status_code == 403, path

        # admin 可访问他人项目
        r = await admin.get(f"/api/drama/shots/{shot_id}/image")
        assert r.status_code == 200

        # 不存在的 shot / asset → 404
        r = await admin.get("/api/drama/shots/999999/image")
        assert r.status_code == 404
        r = await admin.get("/api/drama/assets/999999/image")
        assert r.status_code == 404


# =====================================================================
# 项目删除（级联）
# =====================================================================

async def _seed_delete_related(drama_id: str, ep_id: str) -> None:
    """建齐 6 张子表数据 + 本地产物文件，供级联删除断言。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.models import (
        DramaGenerationTask,
        DramaQueueItem,
        DramaUsage,
    )
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add_all([
            DramaAsset(owner_user_id=None, drama_id=drama_id, kind="character",
                       name="角色A", desc_json="{}", status="imaged"),
            DramaShot(owner_user_id=None, drama_id=drama_id, episode_id=ep_id, idx=1,
                      scene_desc="镜一", asset_ids_json="[]", lines_json="[]"),
            DramaGenerationTask(id="task_del", owner_user_id=1, drama_id=drama_id,
                                episode_id=ep_id, stage="script", status="running",
                                created_at=_now(), updated_at=_now()),
            DramaQueueItem(task_id="task_del", drama_id=drama_id, status="running",
                           created_at=_now(), started_at=_now()),
            DramaUsage(owner_user_id=1, drama_id=drama_id, stage="script", kind="llm",
                       calls=1, chars=10, cost_cny=0.1, estimated=True, created_at=_now()),
        ])
        await s.commit()

    media = Path(cfgmod.settings.DATA_DIR) / "drama" / drama_id / "shots"
    media.mkdir(parents=True, exist_ok=True)
    (media / "shot_1.png").write_bytes(b"PNG")
    (Path(cfgmod.settings.DATA_DIR) / "drama" / drama_id / "compose").mkdir(
        parents=True, exist_ok=True)


async def _count_deleted_rows(drama_id: str) -> dict:
    from backend.app.db.models import (
        DramaGenerationTask,
        DramaQueueItem,
        DramaUsage,
    )
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        return {
            "episodes": len((await s.execute(
                select(DramaEpisode).where(DramaEpisode.drama_id == drama_id))).scalars().all()),
            "assets": len((await s.execute(
                select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()),
            "shots": len((await s.execute(
                select(DramaShot).where(DramaShot.drama_id == drama_id))).scalars().all()),
            "tasks": len((await s.execute(
                select(DramaGenerationTask).where(
                    DramaGenerationTask.drama_id == drama_id))).scalars().all()),
            "queue": len((await s.execute(
                select(DramaQueueItem).where(DramaQueueItem.drama_id == drama_id))).scalars().all()),
            "usage": len((await s.execute(
                select(DramaUsage).where(DramaUsage.drama_id == drama_id))).scalars().all()),
            "project": await s.get(DramaProject, drama_id),
        }


@pytest.mark.asyncio
async def test_delete_project_cascade_owner(_isolate_data_dir):
    """owner 可删：运营性从属表全清 + 项目删除 + 本地产物目录清理；usage 留账。"""
    from backend.app.core import config as cfgmod

    token = await _make_user("owner_del")
    async with _client(token) as c:
        proj = await _create_project(c, title="待删项目")
        ep = await _add_episode(c, proj["id"])
        await _seed_delete_related(proj["id"], ep["id"])

        r = await c.delete(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "drama_id": proj["id"]}

    counts = await _count_deleted_rows(proj["id"])
    assert counts["project"] is None
    # W241：drama_usage 是费用账本，删项目保留（其余运营性表全部清零）
    assert counts == {"episodes": 0, "assets": 0, "shots": 0,
                      "tasks": 0, "queue": 0, "usage": 1, "project": None}
    assert not (Path(cfgmod.settings.DATA_DIR) / "drama" / proj["id"]).exists()

    # 幂等：再删 → 404
    async with _client(token) as c:
        r = await c.delete(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_delete_project_cross_user_403(_isolate_data_dir, admin_token):
    other_token = await _make_user("other_del")
    async with _client(admin_token) as admin:
        proj = await _create_project(admin)
        async with _client(other_token) as other:
            r = await other.delete(f"/api/drama/projects/{proj['id']}")
            assert r.status_code == 403
        # 项目仍在
        r = await admin.get(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_delete_project_admin_can_delete_others(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    token = await _make_user("owner2_del")
    async with _client(token) as c:
        proj = await _create_project(c, title="他人项目")
    async with _client(admin_token) as admin:
        r = await admin.delete(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200
    async with get_session_factory()() as s:
        assert await s.get(DramaProject, proj["id"]) is None


@pytest.mark.asyncio
async def test_delete_missing_project_404(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.delete("/api/drama/projects/does_not_exist")
        assert r.status_code == 404


# =====================================================================
# 五层结构读取（§7.3）
# =====================================================================

@pytest.mark.asyncio
async def test_read_returns_five_layer_fields(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            p = await s.get(DramaProject, proj["id"])
            p.outline_json = '{"synopsis": "五层大纲", "total_episodes": 10}'
            s.add(DramaAsset(
                owner_user_id=1, drama_id=proj["id"], kind="prop", name="缺口铜钱",
                role_type="key", drama_function="身份伏笔",
                profile_json='{"usage_boundary": "不能许愿", "_sources": {"name": "agent"}}',
                desc_json='{"locked_prompt": "黄铜古钱"}', first_episode=1,
                key_episodes_json="[1, 5]",
            ))
            s.add(DramaShot(
                owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"], idx=1,
                scene_no="1-2", scene_desc="镜", asset_ids_json="[]", lines_json="[]",
            ))
            e = await s.get(DramaEpisode, ep["id"])
            e.script_json = '{"hook": "悬念", "beats": ["a", "b", "c"]}'
            e.scenes_json = '[{"scene_no": "1-2", "content": "本场"}]'
            await s.commit()

        r = await c.get(f"/api/drama/projects/{proj['id']}")
        assert r.status_code == 200
        body = r.json()
        assert body["outline_json"]["synopsis"] == "五层大纲"
        prop = next(a for a in body["assets"] if a["kind"] == "prop")
        assert prop["role_type"] == "key"
        assert prop["profile_json"]["usage_boundary"] == "不能许愿"
        assert prop["first_episode"] == 1 and prop["key_episodes"] == [1, 5]

        r = await c.get(f"/api/drama/episodes/{ep['id']}")
        assert r.status_code == 200
        detail = r.json()
        assert detail["script_json"]["hook"] == "悬念"
        assert detail["scenes_json"][0]["scene_no"] == "1-2"
        assert detail["shots"][0]["scene_no"] == "1-2"


@pytest.mark.asyncio
async def test_patch_asset_locks_fields_and_prop_image_accepted(
    _isolate_data_dir, admin_token, monkeypatch,
):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        async with get_session_factory()() as s:
            char = DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                              name="林昭", profile_json='{"speech_style": "旧风格"}',
                              desc_json='{"locked_prompt": "旧锚描述"}', status="imaged")
            prop = DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="prop",
                              name="缺口铜钱", status="draft")
            s.add_all([char, prop])
            await s.commit()
            char_id, prop_id = char.id, prop.id

        r = await c.patch(f"/api/drama/assets/{char_id}", json={
            "speech_style": "用户指定的新风格",
            "memory_hook": "清瘦少年，粗布麻衣，左眉旧疤，腰间挂一枚缺口铜钱，袖口磨破。",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["profile_json"]["speech_style"] == "用户指定的新风格"
        assert set(body["profile_json"]["_locked_by_user"]) == {"speech_style", "memory_hook"}
        assert body["desc_json"]["locked_prompt"] == body["profile_json"]["memory_hook"]

        # W231：道具也出定妆图（旧接口曾 422「道具不出定妆图」，属缺陷，已修正）
        from backend.app.ai import factory as ai_factory
        from backend.app.services.drama import assets as assets_mod

        class _FakeImage:
            provider = "fake"
            model = "fake-image"

            def supports_ref_images(self) -> bool:
                return False

        async def _no_in_flight(*a, **kw) -> bool:
            return False

        recorded: list[dict] = []

        async def _rec(*args, **kwargs):
            recorded.append(kwargs)

        monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())
        monkeypatch.setattr(assets_mod, "generate_asset_state_image_guarded", _rec)
        monkeypatch.setattr(assets_mod, "asset_run_in_flight", _no_in_flight)
        monkeypatch.setattr(assets_mod, "_RUNNING_ASSET_STATES", set())
        r = await c.post(f"/api/drama/assets/{prop_id}/regenerate-image", json={"reason_code": "test", "reason": "自动化测试"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["status"] == "accepted" and body["asset_kind"] == "prop"
        import asyncio
        await asyncio.sleep(0)
        assert len(recorded) == 1 and recorded[0].get("state_key") == "default"


@pytest.mark.asyncio
async def test_drama_voices_and_patch_voice_tuning(_isolate_data_dir, admin_token):
    """GET /api/drama/voices 与 PATCH asset 的 voice_id/voice_speed/voice_pitch。"""
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        async with get_session_factory()() as s:
            char = DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                              name="老者", status="draft")
            s.add(char)
            await s.commit()
            char_id = char.id

        r = await c.get("/api/drama/voices")
        assert r.status_code == 200, r.text
        voices = r.json()
        assert isinstance(voices, list) and voices
        assert all(v.get("id") and "age_band" in v and "timbre" in v for v in voices)

        r = await c.patch(f"/api/drama/assets/{char_id}", json={
            "voice_id": "doubao:zh_male_m191_uranus_bigtts",
            "voice_speed": 0.9,
            "voice_pitch": -2.5,
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["voice_id"] == "doubao:zh_male_m191_uranus_bigtts"
        assert body["voice_speed"] == 0.9
        assert body["voice_pitch"] == -2.5

        # 越界音高被 schema 拒绝
        r = await c.patch(f"/api/drama/assets/{char_id}", json={"voice_pitch": 99})
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_shots_patch_sanitizes_staging_and_eyeline(_isolate_data_dir, admin_token):
    """W123：HITL 提交的站位/视线按真实角色 id 编译、逐项降级后落库并透出。"""
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            s.add(DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                             name="沈砚", desc_json="{}", profile_json="{}"))
            s.add(DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                             name="皇帝", desc_json="{}", profile_json="{}"))
            await s.commit()
            assets = (await s.execute(
                select(DramaAsset).where(DramaAsset.drama_id == proj["id"])
            )).scalars().all()
            aid = {a.name: a.id for a in assets}
            s.add(DramaShot(owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                            idx=1, scene_desc="金銮殿", asset_ids_json=json.dumps(
                                [aid["沈砚"], aid["皇帝"]]),
                            scene_asset_id=None, staging="{}", eyeline="{}",
                            lines_json=json.dumps([{"speaker_asset_id": aid["沈砚"],
                                                    "text": "臣遵旨。", "emotion": "calm"}],
                                                  ensure_ascii=False)))
            await s.commit()

        r = await c.get(f"/api/drama/episodes/{ep['id']}")
        shot = r.json()["shots"][0]
        assert shot["staging"] == {} and shot["eyeline"] == {}

        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 0,
            "shots": [{
                "id": shot["id"], "scene_no": None, "scene_desc": "金銮殿",
                "lines": [{"speaker_asset_id": aid["沈砚"], "text": "臣遵旨。",
                           "emotion": "calm"}],
                "emotion": "calm", "camera_move": "static", "duration_sec": 20,
                "asset_ids": [aid["沈砚"], aid["皇帝"]],
                # 两张清晰正脸 + 未知资产 + 焦点正对镜头
                "staging": {
                    "mode": "over_shoulder", "focusAssetId": aid["沈砚"],
                    "continuity": "keep_relative_positions",
                    "participants": [
                        {"assetId": aid["沈砚"], "screenPosition": "right_middle",
                         "bodyFacing": "camera", "visibility": "single_clear_face"},
                        {"assetId": aid["皇帝"], "screenPosition": "left_foreground",
                         "bodyFacing": "right", "visibility": "single_clear_face"},
                        {"assetId": 99999, "screenPosition": "background",
                         "bodyFacing": "away", "visibility": "background_silhouette"},
                    ],
                },
                # 对象指向自己 + 角度 88 + 允许直视镜头
                "eyeline": {
                    "mode": "partner", "fromAssetId": aid["沈砚"],
                    "toAssetId": aid["沈砚"], "direction": "screen_right",
                    "faceTurnDegrees": 88, "cameraContact": "allowed",
                    "mouthVisibility": "unobstructed",
                },
            }],
        })
        assert r.status_code == 200, r.text

        async with get_session_factory()() as s:
            row = (await s.execute(
                select(DramaShot).where(DramaShot.id == shot["id"])
            )).scalar_one()
            staging = json.loads(row.staging)
            eyeline = json.loads(row.eyeline)
            # 图/视频 stale（站位是视觉变化），音频不受影响
            assert row.image_status == "stale"
            assert row.video_status == "stale"

        ids = [p["assetId"] for p in staging["participants"]]
        assert 99999 not in ids
        clear = [p for p in staging["participants"]
                 if p["visibility"] == "single_clear_face"]
        assert len(clear) == 1 and clear[0]["assetId"] == aid["沈砚"]
        focus = next(p for p in staging["participants"]
                     if p["assetId"] == aid["沈砚"])
        assert focus["bodyFacing"] != "camera"
        assert eyeline["toAssetId"] == aid["皇帝"]
        assert eyeline["direction"] == "screen_left"
        assert eyeline["cameraContact"] == "forbidden"
        assert 20 <= eyeline["faceTurnDegrees"] <= 45

        # 透出解析后的字段（前端可直接展示/编辑）
        r = await c.get(f"/api/drama/episodes/{ep['id']}")
        pub = r.json()["shots"][0]
        assert pub["staging"]["mode"] == "over_shoulder"
        assert pub["eyeline"]["mode"] == "partner"

        # 旧前端不提交两字段时沿用旧值，不被清空
        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 1,
            "shots": [{
                "id": shot["id"], "scene_desc": "金銮殿（改）",
                "asset_ids": [aid["沈砚"], aid["皇帝"]], "duration_sec": 20,
                "lines": [{"speaker_asset_id": aid["沈砚"], "text": "臣遵旨。",
                           "emotion": "calm"}],
            }],
        })
        assert r.status_code == 200, r.text
        async with get_session_factory()() as s:
            row = (await s.execute(
                select(DramaShot).where(DramaShot.id == shot["id"])
            )).scalar_one()
            assert json.loads(row.staging)["mode"] == "over_shoulder"
            assert json.loads(row.eyeline)["mode"] == "partner"


@pytest.mark.asyncio
async def test_shots_patch_hitl_contact_source_preserved(_isolate_data_dir, admin_token):
    """W128：HITL 写 hitl_override 时 API 打 contactSource=hitl，后续读取/PATCH 不洗掉。"""
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            s.add(DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                             name="沈砚", desc_json="{}", profile_json="{}"))
            s.add(DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                             name="皇帝", desc_json="{}", profile_json="{}"))
            await s.commit()
            assets = (await s.execute(
                select(DramaAsset).where(DramaAsset.drama_id == proj["id"])
            )).scalars().all()
            aid = {a.name: a.id for a in assets}
            s.add(DramaShot(owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                            idx=1, scene_desc="对峙",
                            asset_ids_json=json.dumps([aid["沈砚"], aid["皇帝"]]),
                            staging="{}", eyeline="{}",
                            lines_json=json.dumps([{"speaker_asset_id": aid["沈砚"],
                                                    "text": "臣遵旨。",
                                                    "emotion": "calm"}],
                                                  ensure_ascii=False)))
            await s.commit()

        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 0,
            "shots": [{
                "id": None, "scene_desc": "对峙", "duration_sec": 12,
                "asset_ids": [aid["沈砚"], aid["皇帝"]],
                "lines": [{"speaker_asset_id": aid["沈砚"], "text": "臣遵旨。",
                           "emotion": "calm"}],
                # HITL 只写接触意图，不写角度/构图
                "eyeline": {"cameraContact": "hitl_override"},
            }],
        })
        assert r.status_code == 200, r.text

        async with get_session_factory()() as s:
            row = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == ep["id"])
            )).scalar_one()
            ey = json.loads(row.eyeline)
            st = json.loads(row.staging)
        assert ey["cameraContact"] == "hitl_override"
        assert ey["contactSource"] == "hitl"
        assert ey["allowedRangeDegrees"] == [0, 15]
        assert ey["faceTurnDegrees"] == 10
        focus = next(p for p in st["participants"]
                     if p["assetId"] == aid["沈砚"])
        assert focus["bodyFacing"] == "camera"

        # 旧前端后续 PATCH 不带两字段：人工接触不得被覆盖（需带旧镜 id 才会继承）
        async with get_session_factory()() as s:
            shot_id = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == ep["id"])
            )).scalar_one().id
        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 1,
            "shots": [{
                "id": shot_id, "scene_desc": "对峙（改）", "duration_sec": 12,
                "asset_ids": [aid["沈砚"], aid["皇帝"]],
                "lines": [{"speaker_asset_id": aid["沈砚"], "text": "臣遵旨。",
                           "emotion": "calm"}],
            }],
        })
        assert r.status_code == 200, r.text
        async with get_session_factory()() as s:
            row = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == ep["id"])
            )).scalar_one()
            assert json.loads(row.eyeline)["contactSource"] == "hitl"

        # 透出给前端
        r = await c.get(f"/api/drama/episodes/{ep['id']}")
        pub = r.json()["shots"][0]["eyeline"]
        assert pub["cameraContact"] == "hitl_override"
        assert pub["cameraPerspective"] in ("observer", "character_pov", "audience")


@pytest.mark.asyncio
async def test_shots_patch_hitl_invalid_pov_target_keeps_contact(
    _isolate_data_dir, admin_token,
):
    """HITL 改对象后 POV 目标失效：保留人工接触、清除无效目标、转 audience。"""
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create_project(c)
        ep = await _add_episode(c, proj["id"])
        async with get_session_factory()() as s:
            s.add(DramaAsset(owner_user_id=1, drama_id=proj["id"], kind="character",
                             name="沈砚", desc_json="{}", profile_json="{}"))
            await s.commit()
            asset = (await s.execute(
                select(DramaAsset).where(DramaAsset.drama_id == proj["id"])
            )).scalar_one()
            s.add(DramaShot(owner_user_id=1, drama_id=proj["id"], episode_id=ep["id"],
                            idx=1, scene_desc="独白",
                            asset_ids_json=json.dumps([asset.id]),
                            staging="{}", eyeline="{}",
                            lines_json=json.dumps([{"speaker_asset_id": asset.id,
                                                    "text": "这一局。",
                                                    "emotion": "calm"}],
                                                  ensure_ascii=False)))
            await s.commit()
            aid = asset.id

        r = await c.patch(f"/api/drama/episodes/{ep['id']}/shots", json={
            "shots_version": 0,
            "shots": [{
                "id": None, "scene_desc": "独白", "duration_sec": 8,
                "asset_ids": [aid],
                "lines": [{"speaker_asset_id": aid, "text": "这一局。",
                           "emotion": "calm"}],
                "eyeline": {"cameraContact": "hitl_override",
                            "cameraPerspective": "character_pov",
                            "toAssetId": 999999},
            }],
        })
        assert r.status_code == 200, r.text
        async with get_session_factory()() as s:
            row = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == ep["id"])
            )).scalar_one()
            ey = json.loads(row.eyeline)
        assert ey["cameraContact"] == "hitl_override"
        assert ey["contactSource"] == "hitl"
        assert ey["cameraPerspective"] == "audience"
        assert ey["toAssetId"] is None

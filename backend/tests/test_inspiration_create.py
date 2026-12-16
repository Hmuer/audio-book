"""一键创建幂等 + 校验 + 熔断单测（novel / drama）。"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import CreationJob, DramaProject, InspirationItem


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed_item(**overrides):
    from backend.app.db.session import get_session_factory

    base = dict(
        owner_user_id=None, run_id="run_x", item_date=date(2026, 12, 6),
        title="被宗门除名后我靠养猪成圣", logline="一句话卖点",
        recommended_type="drama", audience="male", audience_detail="18-30 男",
        genre_major="玄幻", genre_minor="东方玄幻", theme="核心情绪价值",
        hook="钩子", protagonist_json="{}", scale_json="{}",
        novel_payload_json=json.dumps({
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "长" * 300, "notes": "", "target_chapters": 20,
            "words_per_chapter": 2500,
        }, ensure_ascii=False),
        drama_payload_json=json.dumps({
            "style": "2D国漫厚涂", "episodes_target": 10,
            "duration_target_sec": 90, "aspect_ratio": "9:16",
        }, ensure_ascii=False),
        dedupe_key="k1", status="new", created_at=_now(), updated_at=_now(),
    )
    base.update(overrides)
    factory = get_session_factory()
    async with factory() as s:
        item = InspirationItem(**base)
        s.add(item)
        await s.commit()
        await s.refresh(item)
        return item.id


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_create_novel_idempotent(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
        assert r.status_code == 200
        body = r.json()
        assert body["project_type"] == "novel"
        job_id = body["project_id"]
        assert body["redirect"] == f"#/novel/{job_id}"

        # 重复点击：幂等返回原项目，不重复创建
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
        assert r.status_code == 200
        assert r.json()["project_id"] == job_id

    # 事务内：项目已建 + 灵感已 adopted + created_project_id 已写
    from backend.app.db.session import get_session_factory
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(InspirationItem, item_id)
        assert item.status == "adopted"
        assert item.created_project_type == "novel"
        assert item.created_project_id == job_id
        job = await s.get(CreationJob, job_id)
        assert job is not None
        assert job.content_type == "novel"
        assert job.idempotency_key == f"inspiration:{item_id}:novel"
        # 只创建了一个 novel 任务
        rows = (await s.execute(select(CreationJob).where(CreationJob.content_type == "novel"))).scalars().all()
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_novel_validation_422(_isolate_data_dir, admin_token):
    # theme 过短 → missing theme
    item_id = await _seed_item(novel_payload_json=json.dumps({
        "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
        "theme": "太短", "target_chapters": 20, "words_per_chapter": 2500,
    }))
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
        assert r.status_code == 422
        assert "theme" in r.json()["missing_fields"]

    # audience 非法 → missing audience
    item_id = await _seed_item(novel_payload_json=json.dumps({
        "audience": "general", "genre": "玄幻", "subgenre": "东方玄幻",
        "theme": "长" * 300, "target_chapters": 20, "words_per_chapter": 2500,
    }))
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
        assert r.status_code == 422
        assert "audience" in r.json()["missing_fields"]


@pytest.mark.asyncio
async def test_create_novel_with_overrides(_isolate_data_dir, admin_token):
    item_id = await _seed_item(novel_payload_json=json.dumps({
        "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
        "theme": "", "target_chapters": 20, "words_per_chapter": 2500,
    }))
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "novel",
            "overrides": {"theme": "长" * 300},
        })
        assert r.status_code == 200
        assert r.json()["project_type"] == "novel"


@pytest.mark.asyncio
async def test_create_drama_idempotent(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "drama"})
        assert r.status_code == 200
        body = r.json()
        assert body["project_type"] == "drama"
        drama_id = body["project_id"]
        assert body["redirect"] == f"#/drama/{drama_id}"

        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "drama"})
        assert r.status_code == 200
        assert r.json()["project_id"] == drama_id

    from backend.app.db.session import get_session_factory
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(InspirationItem, item_id)
        assert item.status == "adopted"
        assert item.created_project_type == "drama"
        assert item.created_project_id == drama_id
        drama = await s.get(DramaProject, drama_id)
        assert drama is not None
        assert drama.status == "draft"
        assert drama.source_inspiration_id == item_id
        rows = (await s.execute(select(DramaProject))).scalars().all()
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_invalid_target_type(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "bad"})
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_create_other_type_after_created_is_rejected(_isolate_data_dir, admin_token):
    """一条灵感只对应一个项目：已建小说后不能再建漫剧（避免覆盖 created_project_*）。"""
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
        assert r.status_code == 200
        job_id = r.json()["project_id"]
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "drama"})
        assert r.status_code == 409
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        item = await s.get(InspirationItem, item_id)
        assert item.created_project_type == "novel" and item.created_project_id == job_id


@pytest.mark.asyncio
async def test_create_novel_commits_project_and_item_atomically(_isolate_data_dir, admin_token, monkeypatch):
    """任一步失败整体回滚：不出现「项目已建但灵感未标记」。"""
    from backend.app.api import inspiration_routes
    from backend.app.services.novel import create_job as cj

    item_id = await _seed_item()
    real_create = cj.create_job_row

    def _boom(session, **kw):
        real_create(session, **kw)  # 项目行已加入会话
        raise RuntimeError("模拟入库失败")

    monkeypatch.setattr(inspiration_routes, "create_job_row", _boom)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "novel"})
    # W272：写入失败统一回滚 + 结构化 500（不再把裸异常抛给客户端）
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["code"] == "PROJECT_CREATE_FAILED"

    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        item = await s.get(InspirationItem, item_id)
        assert item.status == "new" and item.created_project_id is None
        jobs = (await s.execute(select(CreationJob))).scalars().all()
        assert jobs == [], "事务回滚：项目不落库"


# ---------------------------------------------------------------------------
# W111：创建漫剧的固定产品规则（画幅 9:16、单集时长默认/上限 120 秒）
# ---------------------------------------------------------------------------

async def _create_drama(item_id, client):
    r = await client.post(f"/api/inspirations/{item_id}/create",
                          json={"target_type": "drama"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_drama_aspect_locked_to_portrait(_isolate_data_dir, admin_token):
    """payload 推断 16:9 也必须在落库时被产品规则覆盖成 9:16。"""
    item_id = await _seed_item(drama_payload_json=json.dumps({
        "style": "2D国漫厚涂", "episodes_target": 10,
        "duration_target_sec": 90, "aspect_ratio": "16:9",
    }, ensure_ascii=False))
    async with _client(admin_token) as c:
        body = await _create_drama(item_id, c)
    assert body["aspect_ratio"] == "9:16"
    async with _client(admin_token):
        pass
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, body["project_id"])
    assert project.aspect_ratio == "9:16"


@pytest.mark.asyncio
async def test_drama_duration_capped_at_120(_isolate_data_dir, admin_token):
    item_id = await _seed_item(drama_payload_json=json.dumps({
        "style": "2D国漫厚涂", "episodes_target": 10,
        "duration_target_sec": 240, "aspect_ratio": "16:9",
    }, ensure_ascii=False))
    async with _client(admin_token) as c:
        body = await _create_drama(item_id, c)
    assert body["duration_target_sec"] == 120
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, body["project_id"])
    assert project.duration_target_sec == 120


@pytest.mark.asyncio
async def test_drama_duration_defaults_to_120_when_missing(_isolate_data_dir, admin_token):
    item_id = await _seed_item(drama_payload_json=json.dumps({
        "style": "2D国漫厚涂", "episodes_target": 10,
    }, ensure_ascii=False))
    async with _client(admin_token) as c:
        body = await _create_drama(item_id, c)
    assert body["duration_target_sec"] == 120


@pytest.mark.asyncio
async def test_drama_duration_short_value_kept_with_floor_30(_isolate_data_dir, admin_token):
    item_id = await _seed_item(drama_payload_json=json.dumps({
        "style": "2D国漫厚涂", "episodes_target": 10,
        "duration_target_sec": 60, "aspect_ratio": "9:16",
    }, ensure_ascii=False))
    async with _client(admin_token) as c:
        body = await _create_drama(item_id, c)
    assert body["duration_target_sec"] == 60  # 推断短于 120 时保留，不强行拉长


@pytest.mark.asyncio
async def test_drama_creation_notes_explain_locked_rules(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        body = await _create_drama(item_id, c)
    notes = body.get("creation_notes") or []
    joined = "".join(notes)
    assert "9:16" in joined and "120" in joined
    # 幂等重复点击也要带上说明，界面不会因为拿到旧项目而丢提示
    async with _client(admin_token) as c:
        again = await _create_drama(item_id, c)
    assert again.get("creation_notes")


@pytest.mark.asyncio
async def test_existing_project_aspect_untouched(_isolate_data_dir, db_session):
    """已有项目（历史横屏）不受新规则影响，仍可正常读回 16:9。"""
    db_session.add(DramaProject(id="d_legacy", owner_user_id=1, title="千秋契",
                                aspect_ratio="16:9", duration_target_sec=240,
                                created_at=_now(), updated_at=_now()))
    await db_session.commit()
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_legacy")
    assert project.aspect_ratio == "16:9" and project.duration_target_sec == 240


# ---------------------------------------------------------------------------
# W118：overrides 并入 drama 分支 + 幂等分支返回既有项目真实参数
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_drama_overrides_duration_and_episodes_applied(_isolate_data_dir, admin_token):
    item_id = await _seed_item(drama_payload_json=json.dumps({
        "style": "2D国漫厚涂", "episodes_target": 10,
        "duration_target_sec": 90, "aspect_ratio": "9:16",
    }, ensure_ascii=False))
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama",
            "overrides": {"duration_target_sec": 240, "episodes_target": 20,
                          "style": "水墨"},
        })
        assert r.status_code == 200, r.text
        body = r.json()
    assert body["duration_target_sec"] == 120      # 240 被 clamp 到 120
    assert body["episodes_target"] == 20
    assert body["style"] == "水墨"
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, body["project_id"])
    assert project.duration_target_sec == 120
    assert project.episodes_target == 20 and project.style == "水墨"


@pytest.mark.asyncio
async def test_drama_overrides_cannot_change_aspect(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama",
            "overrides": {"aspect_ratio": "16:9"},
        })
        assert r.status_code == 200, r.text
        body = r.json()
    assert body["aspect_ratio"] == "9:16"
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        assert (await s.get(DramaProject, body["project_id"])).aspect_ratio == "9:16"


@pytest.mark.asyncio
async def test_drama_overrides_episodes_clamped_to_max(_isolate_data_dir, admin_token):
    from backend.app.core.config import settings

    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama",
            "overrides": {"episodes_target": 99999},
        })
        body = r.json()
    assert body["episodes_target"] == int(settings.DRAMA_MAX_EPISODES)


@pytest.mark.asyncio
async def test_idempotent_drama_returns_existing_project_real_params(
    _isolate_data_dir, db_session, admin_token,
):
    """灵感已绑历史横屏项目时，响应必须是库里的 16:9 / 240，而不是创建常量。"""
    legacy = DramaProject(id="d_legacy_qqq", owner_user_id=1, title="千秋契",
                          aspect_ratio="16:9", duration_target_sec=240,
                          style="写实电影质感", episodes_target=36,
                          created_at=_now(), updated_at=_now())
    db_session.add(legacy)
    await db_session.commit()
    item_id = await _seed_item(
        created_project_type="drama", created_project_id="d_legacy_qqq", status="adopted",
    )
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "drama"})
        assert r.status_code == 200, r.text
        body = r.json()
    assert body["project_type"] == "drama"
    assert body["project_id"] == "d_legacy_qqq"
    assert body["aspect_ratio"] == "16:9"
    assert body["duration_target_sec"] == 240
    assert body["style"] == "写实电影质感" and body["episodes_target"] == 36
    assert any("既有项目" in x for x in body["creation_notes"])


@pytest.mark.asyncio
async def test_novel_branch_overrides_unchanged(_isolate_data_dir, admin_token):
    """小说分支行为不动：overrides 仍按原字段合并。"""
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "novel",
            "overrides": {"target_chapters": 40, "words_per_chapter": 3000},
        })
        assert r.status_code == 200, r.text
        job_id = r.json()["project_id"]
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        job = await s.get(CreationJob, job_id)
    params = json.loads(job.payload_json or "{}").get("params", {})
    assert params["target_chapters"] == 40 and params["words_per_chapter"] == 3000

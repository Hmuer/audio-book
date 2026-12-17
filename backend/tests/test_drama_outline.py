"""五层剧本结构单测：outline 生成 / 幂等 upsert / force 闸门 / 用户锁定 / 引用完整性。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
from backend.app.db.session import get_session_factory
from backend.app.services.drama import assets as assets_mod
from backend.app.services.drama import outline as outline_mod
from backend.app.services.drama import queue as drama_queue
from backend.app.services.drama import script as script_mod
from backend.app.services.drama.schemas import (
    AssetRefs,
    SceneBlock,
    ScriptResult,
    ShotSpec,
    validate_script_result,
)
from backend.app.services.drama.util import jdump, jload


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _make_project(project_id: str = "d_outline", **kw) -> DramaProject:
    project = DramaProject(
        id=project_id, owner_user_id=1, title="老宅铜钱", logline="被逐杂役靠一枚铜钱翻盘",
        audience="male", genre_major="玄幻", genre_minor="东方玄幻", theme="底层逆袭",
        hook="沈砚认出铜钱", style="2D国漫厚涂", episodes_target=10,
        duration_target_sec=90, aspect_ratio="9:16", status="draft",
        created_at=_now(), updated_at=_now(), **kw,
    )
    async with get_session_factory()() as s:
        s.add(project)
        await s.commit()
    return project


async def _assets_by_kind(drama_id: str) -> dict[str, list[DramaAsset]]:
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id).order_by(DramaAsset.id)
        )).scalars().all()
    out: dict[str, list[DramaAsset]] = {"character": [], "scene": [], "prop": []}
    for a in rows:
        out.setdefault(a.kind, []).append(a)
    return out


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


# ---------------------------------------------------------------------------
# outline 生成与落库
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_outline_generates_layers_and_assets(_isolate_data_dir, db_session,
                                                  monkeypatch):
    llm = _isolate_data_dir["llm"]
    project = await _make_project()
    result = await outline_mod.generate_outline(llm, project)
    counts = await outline_mod.persist_outline(project.id, 1, project, result)
    assert counts == {"characters": 2, "scenes": 1, "props": 1}

    async with get_session_factory()() as s:
        p = await s.get(DramaProject, project.id)
        outline = jload(p.outline_json, {})
        assert outline["total_episodes"] == 10
        assert outline["episode_duration_sec"] == 90
        assert outline["creation_mode"] == "original"
        assert outline["_sources"]["creation_mode"] == "user"
        assert outline["_sources"]["synopsis"] == "agent"
        assert outline["selling_points"]

    assets = await _assets_by_kind(project.id)
    char = assets["character"][0]
    profile = jload(char.profile_json, {})
    assert profile["speech_style"] and profile["under_pressure"]
    assert 30 <= len(profile["memory_hook"]) <= 80
    assert jload(char.desc_json, {})["locked_prompt"] == profile["memory_hook"]
    assert profile["_sources"]["memory_hook"] == "agent"
    assert char.first_episode == 1

    scene = assets["scene"][0]
    scene_profile = jload(scene.profile_json, {})
    assert scene_profile["action_constraints"]
    assert scene_profile["reusable_positions"]
    assert jload(scene.desc_json, {})["locked_prompt"] == scene_profile["locked_prompt"]

    prop = assets["prop"][0]
    assert prop.image_path is None
    assert jload(prop.profile_json, {})["usage_boundary"]


@pytest.mark.asyncio
async def test_outline_rerun_keeps_ids_and_locked_fields(_isolate_data_dir, db_session,
                                                         monkeypatch):
    llm = _isolate_data_dir["llm"]
    project = await _make_project("d_upsert")
    first = await outline_mod.generate_outline(llm, project)
    await outline_mod.persist_outline(project.id, 1, project, first)

    before = await _assets_by_kind(project.id)
    ids_before = {a.id for items in before.values() for a in items}
    char = before["character"][0]
    original_hook = jload(char.profile_json, {})["memory_hook"]

    # 用户手动改 speech_style → 锁定
    async with get_session_factory()() as s:
        row = await s.get(DramaAsset, char.id)
        profile = jload(row.profile_json, {})
        profile["speech_style"] = "用户指定的风格"
        profile["_locked_by_user"] = ["speech_style"]
        row.profile_json = jdump(profile)
        await s.commit()

    # 重跑（模拟 Agent 输出变化）
    second = await outline_mod.generate_outline(llm, project)
    second.characters[0].speech_style = "Agent 新风格"
    second.characters[0].memory_hook = "清瘦少年，粗布麻衣，左眉旧疤，腰间挂一枚缺口铜钱，袖口磨破。"
    await outline_mod.persist_outline(project.id, 1, project, second)

    after = await _assets_by_kind(project.id)
    ids_after = {a.id for items in after.values() for a in items}
    assert ids_after == ids_before, "重跑 outline 必须保留资产 id"

    updated = next(a for a in after["character"] if a.id == char.id)
    profile = jload(updated.profile_json, {})
    assert profile["speech_style"] == "用户指定的风格", "锁定字段不得被覆盖"
    assert profile["memory_hook"] == second.characters[0].memory_hook
    assert profile["memory_hook"] != original_hook
    assert jload(updated.desc_json, {})["locked_prompt"] == second.characters[0].memory_hook


# ---------------------------------------------------------------------------
# outline 闸门（API）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_outline_stage_gate_and_force(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import drama_routes

    submitted: list[tuple] = []

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        submitted.append((drama_id, episode_id, stage, owner))
        return {"task_id": f"task_{stage}", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)

    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects", json={"title": "闸门测试"})
        assert r.status_code == 200, r.text
        pid = r.json()["id"]

        # 首次 outline：无需 force，project 级任务（episode_id=None）
        r = await c.post(f"/api/drama/projects/{pid}/stage/outline", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 202, r.text
        assert submitted[-1][1] is None

        # 写入 outline_json 后再提交 → 409
        async with get_session_factory()() as s:
            p = await s.get(DramaProject, pid)
            p.outline_json = '{"synopsis": "已存在"}'
            await s.commit()
        r = await c.post(f"/api/drama/projects/{pid}/stage/outline", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 409
        assert "已存在" in r.json()["detail"]

        # force=true 可重建
        r = await c.post(f"/api/drama/projects/{pid}/stage/outline?force=true", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 202


@pytest.mark.asyncio
async def test_outline_legacy_project_returns_notice(_isolate_data_dir, admin_token,
                                                     monkeypatch):
    from backend.app.api import drama_routes

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        return {"task_id": "t1", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)

    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects", json={"title": "旧结构项目"})
        pid = r.json()["id"]
        async with get_session_factory()() as s:
            # 项目创建时已一键建满集壳，取第 1 集模拟「旧结构」：有分镜但无总纲
            ep = (await s.execute(
                select(DramaEpisode).where(DramaEpisode.drama_id == pid,
                                           DramaEpisode.idx == 1)
            )).scalars().one()
            ep.status = "shots_ready"
            s.add(DramaShot(owner_user_id=1, drama_id=pid, episode_id=ep.id, idx=1,
                            scene_desc="旧镜", asset_ids_json="[]", lines_json="[]"))
            await s.commit()

        r = await c.post(f"/api/drama/projects/{pid}/stage/outline", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 202
        assert "旧结构" in (r.json().get("notice") or "")


# ---------------------------------------------------------------------------
# 引用完整性
# ---------------------------------------------------------------------------

def _script_with_bad_scene() -> ScriptResult:
    shots = [
        ShotSpec(idx=i, scene_no="1-1", scene_desc=f"镜{i}", asset_ids=[1],
                 scene_asset_id=9, emotion="calm", camera_move="static", duration_sec=5,
                 lines=[])
        for i in range(1, 7)
    ]
    return ScriptResult(
        idx=1, title="第 1 集", target_duration_sec=90, genre_taste="玄幻",
        beats=["a", "b", "c"], atmosphere="压抑", carry_over="", hook="钩子",
        asset_refs=AssetRefs(character_ids=[1], scene_ids=[9], prop_ids=[]),
        synopsis="梗概",
        scenes=[
            SceneBlock(scene_no="1-1", scene_asset_id=9, time="夜", characters=[1],
                       content="第一场"),
            SceneBlock(scene_no="1-2", scene_asset_id=9, time="夜", characters=[7],
                       content="第二场"),
        ],
        shots=shots, prev_summary="",
    )


def test_validate_script_reports_missing_character_with_scene_number():
    with pytest.raises(ValueError) as ei:
        validate_script_result(
            _script_with_bad_scene(), idx=1, duration_target_sec=90, max_shots=24,
            character_ids={1, 2}, scene_ids={9}, prop_ids=set(),
        )
    assert "引用完整性校验失败：第 2 场 characters 含不存在的角色 id 7" in str(ei.value)


@pytest.mark.asyncio
async def test_generate_script_fails_on_bad_reference(_isolate_data_dir, db_session,
                                                      monkeypatch):
    project = await _make_project("d_ref")

    class _BadLLM:
        async def chat_structured(self, prompt, schema, **kw):
            return _script_with_bad_scene()

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(script_mod.asyncio, "sleep", _no_sleep)

    class _Asset:
        def __init__(self, aid, kind):
            self.id = aid
            self.kind = kind
            self.name = f"资产{aid}"
            self.first_episode = 1
            self.key_episodes_json = "[]"
            self.profile_json = "{}"
            self.desc_json = "{}"
            self.role_type = ""
            self.drama_function = ""

    with pytest.raises(RuntimeError) as ei:
        await script_mod.generate_script(
            _BadLLM(), project, 1, "",
            characters=[_Asset(1, "character"), _Asset(2, "character")],
            scenes=[_Asset(9, "scene")], props=[],
        )
    assert "引用完整性校验失败" in str(ei.value)


# ---------------------------------------------------------------------------
# assets 阶段只出图，不改资产行
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_assets_stage_only_generates_images(_isolate_data_dir, db_session,
                                                  monkeypatch):
    llm = _isolate_data_dir["llm"]
    project = await _make_project("d_assets")
    result = await outline_mod.generate_outline(llm, project)
    await outline_mod.persist_outline(project.id, 1, project, result)

    async with get_session_factory()() as s:
        s.add(DramaEpisode(
            id="ep_a", owner_user_id=1, drama_id=project.id, idx=1, title="第 1 集",
            status="scripted", video_status="pending_model",
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    before = await _assets_by_kind(project.id)
    snapshot = {
        a.id: (a.kind, a.profile_json, jload(a.desc_json, {}))
        for items in before.values() for a in items
    }

    class _FakeImage:
        name = "fake"

        def supports_ref_images(self) -> bool:
            return False

        async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                           ref_images=None):
            return b"PNGDATA"

    from backend.app.ai import factory as ai_factory

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())

    counts = await assets_mod.generate_episode_assets(
        project.id, 1, "ep_a", project,
    )
    assert counts["imaged"] == 4  # 2 角色 + 1 场景 + 1 道具
    # 道具自一场一镜改造起参与出图（参考图全纳需要道具图），不再是 draft 卡死
    assert counts["imaged_props"] == 1  # 道具也出图（参考图全纳需要）

    after = await _assets_by_kind(project.id)
    for items in after.values():
        for a in items:
            kind, profile, desc = snapshot[a.id]
            assert a.kind == kind
            assert a.profile_json == profile, "assets 阶段不得改写 profile_json"
            assert jload(a.desc_json, {}) == desc
    for item in after["prop"] + after["character"] + after["scene"]:
        assert item.image_path, f"{item.kind} 应有定妆图"

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "ep_a")
        assert ep.status == "assets_ready"


# ---------------------------------------------------------------------------
# 项目级队列任务
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_queue_supports_project_level_task(_isolate_data_dir, db_session):
    first = await drama_queue.submit("d_outline", None, "outline", None)
    second = await drama_queue.submit("d_outline", None, "outline", None)
    assert first["task_id"] == second["task_id"]

    episode_task = await drama_queue.submit("d_outline", "ep1", "outline", None)
    assert episode_task["task_id"] != first["task_id"]


@pytest.mark.asyncio
async def test_pipeline_runs_project_level_outline(_isolate_data_dir, db_session,
                                                  monkeypatch):
    """项目级任务（episode_id=None）经 pipeline.run_stage 正常分派。"""
    from backend.app.db.models import DramaGenerationTask
    from backend.app.services.drama import pipeline as pipeline_mod

    llm = _isolate_data_dir["llm"]
    monkeypatch.setattr(pipeline_mod, "get_llm", lambda: llm)
    project = await _make_project("d_pipe")
    async with get_session_factory()() as s:
        s.add(DramaGenerationTask(
            id="task_outline", owner_user_id=1, drama_id=project.id, episode_id=None,
            stage="outline", status="running", created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    await pipeline_mod.run_stage("task_outline", project.id, None, "outline", 1)

    async with get_session_factory()() as s:
        p = await s.get(DramaProject, project.id)
        assert jload(p.outline_json, {})["synopsis"]
        task = await s.get(DramaGenerationTask, "task_outline")
        progress = json.loads(task.progress_json or "{}")
        assert progress.get("done", {}).get("characters") == 2

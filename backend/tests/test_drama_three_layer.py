"""W66 阶段 1：千集结构 / 三层大纲 / 事实库 / 分页 API 测试。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from backend.app.db.models import (
    DramaEpisode,
    DramaFact,
    DramaFactUsage,
    DramaProject,
    DramaVolume,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _create(c, title="千集剧", target=45) -> dict:
    r = await c.post("/api/drama/projects", json={"title": title, "episodes_target": target})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 一键建满集壳 + 卷自动分配
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bulk_shells_and_volume_allocation(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create(c, target=45)

        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?limit=100")
        assert r.json()["total"] == 45

        r = await c.get(f"/api/drama/projects/{proj['id']}/volumes")
        vols = r.json()["items"]
        assert [(v["seq"], v["episode_count"]) for v in vols] == [(1, 20), (2, 20), (3, 5)]
        assert all(v["status"] == "draft" for v in vols)

        # 已到 target → 追加一集（第 46 集，进第 3 卷）
        r = await c.post(f"/api/drama/projects/{proj['id']}/episodes")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] == 1 and body["total"] == 46
        r = await c.get(f"/api/drama/projects/{proj['id']}/volumes")
        assert r.json()["items"][2]["episode_count"] == 6


@pytest.mark.asyncio
async def test_bulk_fill_endpoint_creates_missing_shells(_isolate_data_dir, admin_token):
    """项目已经有部分集（旧数据）时，POST 只补到 target，不重复建。"""
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create(c, target=5)
        async with get_session_factory()() as s:
            # 删掉 3、4、5 集模拟「只有部分集」的旧项目
            rows = (await s.execute(
                select(DramaEpisode).where(DramaEpisode.drama_id == proj["id"])
            )).scalars().all()
            for e in rows:
                if int(e.idx) > 2:
                    await s.delete(e)
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/episodes")
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 3 and r.json()["total"] == 5
        # 再点一次：已满 target → 追加一集
        r = await c.post(f"/api/drama/projects/{proj['id']}/episodes")
        assert r.json()["created"] == 1 and r.json()["total"] == 6


# ---------------------------------------------------------------------------
# 集纲落库 + degraded 兜底
# ---------------------------------------------------------------------------

async def _seed_project(db_session, target=5):
    from backend.app.services import drama as drama_service

    project, _ = await drama_service.create_drama_project(
        db_session, owner_user_id=1, title="集纲剧", episodes_target=target,
    )
    await db_session.commit()
    return project


@pytest.mark.asyncio
async def test_episode_outline_persist_ready_and_degraded(_isolate_data_dir, db_session):
    from backend.app.services.drama import volumes as volumes_mod
    from backend.app.services.drama.schemas import EpisodeOutlineBatch, EpisodeOutlineItem

    project = await _seed_project(db_session, target=5)
    project_id = project.id
    vol = (await db_session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == project_id, DramaVolume.seq == 1)
    )).scalars().one()
    vol.summary = "第一卷卷纲：起势与第一个反转"
    await db_session.commit()
    eps = list((await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project_id).order_by(DramaEpisode.idx)
    )).scalars().all())

    batch = EpisodeOutlineBatch(volume_seq=1, episodes=[
        EpisodeOutlineItem(idx=1, logline="开局受辱", conflict="被逐出宗门",
                           key_events=["被夺灵根"], closing_hook="捡到缺口铜钱",
                           characters=["林昭"]),
        EpisodeOutlineItem(idx=2, logline="借力复仇", conflict="强敌上门",
                           key_events=["借额度"], closing_hook="日息提醒"),
    ])
    res = await volumes_mod.persist_episode_outlines(
        project_id, vol, eps, batch, prompt_chars=100,
    )
    assert res == {"ready": 2, "degraded": 3}
    db_session.expire_all()

    rows = {e.idx: e for e in (await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project_id)
    )).scalars().all()}
    assert rows[1].text_status == "outline_ready"
    assert rows[1].logline == "开局受辱"
    assert json.loads(rows[1].outline_json)["closing_hook"] == "捡到缺口铜钱"
    for idx in (3, 4, 5):
        assert rows[idx].text_status == "degraded"
        payload = json.loads(rows[idx].outline_json)
        assert payload["_degraded"] is True


@pytest.mark.asyncio
async def test_episode_outline_whole_failure_degrades_without_raise(_isolate_data_dir, db_session):
    from backend.app.services.drama import volumes as volumes_mod

    project = await _seed_project(db_session, target=3)
    project_id = project.id
    vol = (await db_session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == project_id, DramaVolume.seq == 1)
    )).scalars().one()
    vol.summary = "卷纲"
    await db_session.commit()
    eps = list((await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project_id)
    )).scalars().all())
    res = await volumes_mod.persist_episode_outlines(project_id, vol, eps, None)
    assert res["degraded"] == 3
    db_session.expire_all()
    rows = (await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project_id)
    )).scalars().all()
    assert all(e.text_status == "degraded" for e in rows)


# ---------------------------------------------------------------------------
# 上下文件顺序
# ---------------------------------------------------------------------------

def test_context_pack_order():
    from backend.app.services.drama.script import render_context_pack

    pack = render_context_pack({
        "volume_summary": "卷纲内容",
        "episode_outline_json": '{"logline": "集纲"}',
        "facts_block": "- [character] 林昭 = 受伤",
        "prev_state_json": '{"location": "老宅"}',
        "recent_summaries": "第1集摘要：被逐出宗门",
    })
    pos = [pack.index(k) for k in ("【2 本卷卷纲】", "【3 本集集纲】",
                                   "【4 关键事实库", "【5 上一集末状态", "【6 最近 2 集摘要】")]
    assert pos == sorted(pos)


def test_build_script_prompt_injects_context_pack():
    from backend.app.services.drama.script import build_script_prompt

    project = DramaProject(id="d1", title="漫剧", style="2D国漫厚涂",
                           audience="male", genre_major="玄幻", theme="主题")
    prompt = build_script_prompt(
        project, 3, "前情", context={
            "volume_summary": "【卷纲标记】第一卷",
            "episode_outline_json": "【集纲标记】第三集",
            "facts_block": "【事实标记】林昭受伤",
            "prev_state_json": "【状态标记】老宅",
            "recent_summaries": "【摘要标记】第2集",
        },
    )
    markers = ["【卷纲标记】", "【集纲标记】", "【事实标记】", "【状态标记】", "【摘要标记】"]
    assert all(m in prompt for m in markers)
    assert [prompt.index(m) for m in markers] == sorted(prompt.index(m) for m in markers)


# ---------------------------------------------------------------------------
# 事实库：失败不阻塞 / 成功落库幂等
# ---------------------------------------------------------------------------

async def _seed_episode(db_session) -> tuple[str, str, int]:
    from backend.app.services import drama as drama_service

    project, _ = await drama_service.create_drama_project(
        db_session, owner_user_id=1, title="事实剧", episodes_target=3,
    )
    await db_session.commit()
    ep = (await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project.id,
                                   DramaEpisode.idx == 1)
    )).scalars().one()
    ep.status = "scripted"
    ep.text_status = "scripted"
    await db_session.commit()
    return project.id, ep.id, int(ep.idx)


class _BoomLLM:
    async def chat_structured(self, *a, **k):
        raise RuntimeError("llm down")


class _FactLLM:
    def __init__(self):
        self.calls = 0

    async def chat_structured(self, prompt, schema, **k):
        self.calls += 1
        return schema.model_validate({
            "facts": [
                {"fact_key": "character:林昭:状态", "fact_value": "受伤",
                 "fact_type": "character"},
                {"fact_key": "location:当前", "fact_value": "老宅",
                 "fact_type": "location"},
            ],
            "continuity_state": {"characters": [{"name": "林昭", "state": "受伤"}],
                                 "location": "老宅", "open_foreshadows": ["缺口铜钱"]},
        })


@pytest.mark.asyncio
async def test_fact_extract_failure_does_not_block(_isolate_data_dir, db_session):
    from backend.app.services.drama import facts as facts_mod

    drama_id, ep_id, idx = await _seed_episode(db_session)
    res = await facts_mod.update_episode_facts(_BoomLLM(), drama_id, ep_id, idx, None)
    assert res["error"] == "extract_failed"
    assert (await db_session.execute(
        select(DramaFact).where(DramaFact.drama_id == drama_id)
    )).scalars().all() == []


@pytest.mark.asyncio
async def test_fact_persist_updates_usage_and_continuity(_isolate_data_dir, db_session):
    from backend.app.services.drama import facts as facts_mod

    drama_id, ep_id, idx = await _seed_episode(db_session)
    llm = _FactLLM()
    res = await facts_mod.update_episode_facts(llm, drama_id, ep_id, idx, None)
    assert res["facts"] == 2 and res["usage"] == 2 and res["continuity"] is True

    facts = (await db_session.execute(
        select(DramaFact).where(DramaFact.drama_id == drama_id)
    )).scalars().all()
    assert {f.fact_key for f in facts} == {"character:林昭:状态", "location:当前"}
    usages = (await db_session.execute(
        select(DramaFactUsage).where(DramaFactUsage.episode_id == ep_id)
    )).scalars().all()
    assert len(usages) == 2

    db_session.expire_all()
    ep = await db_session.get(DramaEpisode, ep_id)
    assert json.loads(ep.continuity_state_json)["location"] == "老宅"

    # 重跑同一集：usage 不重复累积（先清后写）
    await facts_mod.update_episode_facts(_FactLLM(), drama_id, ep_id, idx, None)
    usages2 = (await db_session.execute(
        select(DramaFactUsage).where(DramaFactUsage.episode_id == ep_id)
    )).scalars().all()
    assert len(usages2) == 2


# ---------------------------------------------------------------------------
# 分页 API 边界
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pagination_empty_volume_and_offset(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create(c, target=25)
        # 空卷（第 3 卷不存在）
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?volume_seq=3")
        assert r.status_code == 200
        assert r.json() == {"total": 0, "items": []}
        # 越界 offset
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?volume_seq=1&offset=100")
        assert r.json()["total"] == 20 and r.json()["items"] == []
        # 不传 volume_seq → 全项目
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?limit=100")
        assert r.json()["total"] == 25
        # limit 越界夹取/422：limit=0 → 422
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?limit=0")
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_project_detail_is_slim(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        proj = await _create(c, target=3)
        r = await c.get(f"/api/drama/projects/{proj['id']}")
        items = r.json()["episodes"]
        assert len(items) == 3
        # W175 契约 §4：原六字段保留，只做加法（派生字段可空但键必须在）
        old_fields = {"id", "idx", "title", "status", "text_status", "media_status"}
        new_fields = {
            "episode_number", "text_state", "media_state", "current_stage",
            "stalled_at_episode", "failure", "cursor", "comparable_ratio",
            # P0 终检三态（W304）：集简报透出 qa_state 供列表/工作台标记
            "qa_state",
            # W346：降级可见（镜头语言未生效等；无标记为 None）
            "degraded",
            # W355：集级事实来源（详情 error）；总览优先用它统一失败原因
            "error",
        }
        assert old_fields <= set(items[0]), items[0]
        assert new_fields <= set(items[0]), items[0]
        # 瘦身口径不变：不许把 script_json/scenes_json/prev_summary 带进列表
        assert set(items[0]) == old_fields | new_fields
        # 完整接口仍返回五层字段
        r = await c.get(f"/api/drama/episodes/{items[0]['id']}")
        body = r.json()
        assert body["text_status"] == "draft"
        assert "script_json" in body and "scenes_json" in body


# ---------------------------------------------------------------------------
# 阶段提交（项目级 volumes / episode_outline）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_project_stage_submit_requires_outline(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import drama_routes

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        assert episode_id is None
        return {"task_id": "t_vol", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    async with _client(admin_token) as c:
        proj = await _create(c, target=3)
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/volumes", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "STAGE_PREREQUISITE_MISSING"
        assert "请先生成大纲" in r.json()["detail"]["detail"]

        from backend.app.db.session import get_session_factory
        async with get_session_factory()() as s:
            p = await s.get(DramaProject, proj["id"])
            p.outline_json = '{"synopsis": "总纲"}'
            await s.commit()
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/volumes", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 202
        r = await c.post(f"/api/drama/projects/{proj['id']}/stage/episode_outline", json={"reason_code": "test", "reason": "自动化测试", })
        assert r.status_code == 202


# ---------------------------------------------------------------------------
# 旧库补列 + 卷回填
# ---------------------------------------------------------------------------

def test_legacy_db_adds_columns_and_backfills_volume(tmp_path):
    from sqlalchemy import create_engine

    from backend.app.db import session as sessmod

    db = tmp_path / "legacy.db"
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drama_episodes ("
            "id VARCHAR(64) PRIMARY KEY, drama_id VARCHAR(64), idx INTEGER, "
            "title VARCHAR(256), script_json TEXT, scenes_json TEXT, status VARCHAR(24))"
        ))
        conn.execute(text(
            "CREATE TABLE drama_volumes ("
            "id VARCHAR(64) PRIMARY KEY, drama_id VARCHAR(64), seq INTEGER, "
            "title VARCHAR(256), summary TEXT, status VARCHAR(16), "
            "created_at DATETIME, updated_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO drama_episodes (id, drama_id, idx, title, script_json, status) "
            "VALUES (:id, :d, :idx, :t, :s, :st)"
        ), {"id": "ep_old21", "d": "d_old", "idx": 21, "t": "第21集",
            "s": '{"a": 1}', "st": "scripted"})

    with eng.begin() as conn:
        sessmod._migrate_existing_sync(conn)
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(drama_episodes)")).fetchall()}
        for name in ("volume_id", "logline", "outline_json",
                     "continuity_state_json", "text_status"):
            assert name in cols, name
        row = conn.execute(text(
            "SELECT volume_id, text_status FROM drama_episodes WHERE id='ep_old21'"
        )).fetchone()
        assert row[1] == "scripted"
        assert row[0], "旧集应回填卷归属"
        seq = conn.execute(text(
            "SELECT seq FROM drama_volumes WHERE id = :v"
        ), {"v": row[0]}).scalar_one()
        assert seq == 2  # 21 集按 20 集/卷 → 第 2 卷
    eng.dispose()

# ---------------------------------------------------------------------------
# stage 串联：volumes → episode_outline → script（含事实抽取）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_volumes_outline_script_with_facts(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaGenerationTask
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import pipeline as pipeline_mod
    from backend.app.services import drama as drama_service

    project, _ = await drama_service.create_drama_project(
        db_session, owner_user_id=1, title="串联剧", episodes_target=5,
    )
    await db_session.commit()
    pid = project.id
    async with get_session_factory()() as s:
        p = await s.get(DramaProject, pid)
        p.outline_json = json.dumps({"synopsis": "总纲", "protagonist": "林昭"})
        await s.commit()

    async def _run(stage, episode_id=None):
        tid = f"t_{stage}"
        async with get_session_factory()() as s:
            s.add(DramaGenerationTask(
                id=tid, owner_user_id=1, drama_id=pid, episode_id=episode_id,
                stage=stage, status="queued", created_at=_now(), updated_at=_now(),
            ))
            await s.commit()
        await pipeline_mod.run_stage(tid, pid, episode_id, stage, 1)

    await _run("volumes")
    async with get_session_factory()() as s:
        vol = (await s.execute(
            select(DramaVolume).where(DramaVolume.drama_id == pid, DramaVolume.seq == 1)
        )).scalars().one()
        assert (vol.summary or "").strip(), "卷纲应已生成"
        assert vol.status == "ready"

    await _run("episode_outline")
    async with get_session_factory()() as s:
        eps = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == pid).order_by(DramaEpisode.idx)
        )).scalars().all())
    assert len(eps) == 5
    assert all(e.text_status == "outline_ready" for e in eps)
    assert json.loads(eps[0].outline_json)["logline"].startswith("第1集")

    await _run("script", eps[0].id)
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, eps[0].id)
        assert ep.text_status == "scripted" and ep.script_json
        facts = list((await s.execute(
            select(DramaFact).where(DramaFact.drama_id == pid)
        )).scalars().all())
        usages = list((await s.execute(
            select(DramaFactUsage).where(DramaFactUsage.episode_id == eps[0].id)
        )).scalars().all())
        assert facts and usages


# ---------------------------------------------------------------------------
# W69 收尾：自动预生成开关 / media 计数口径 / shot prompt 三段
# ---------------------------------------------------------------------------

async def _seed_prefetch(db_session, scripted=16, target=25, summary="第一卷卷纲"):
    from backend.app.services import drama as drama_service

    project, _ = await drama_service.create_drama_project(
        db_session, owner_user_id=1, title="预生成剧", episodes_target=target,
    )
    await db_session.commit()
    pid = project.id
    vol1 = (await db_session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == pid, DramaVolume.seq == 1)
    )).scalars().one()
    vol1.summary = summary
    eps = list((await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == pid,
                                   DramaEpisode.volume_id == vol1.id)
        .order_by(DramaEpisode.idx)
    )).scalars().all())
    for e in eps[:scripted]:
        e.text_status = "scripted"
        e.status = "scripted"
    await db_session.commit()
    return pid


@pytest.mark.asyncio
async def test_auto_prefetch_disabled_by_default_and_can_enable(
    _isolate_data_dir, db_session, monkeypatch, caplog,
):
    from backend.app.core.config import settings
    from backend.app.services.drama import queue as drama_queue
    from backend.app.services.drama import volumes as volumes_mod

    pid = await _seed_prefetch(db_session)
    submitted: list[str] = []

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        submitted.append(stage)
        return {"task_id": "t", "status": "queued"}

    monkeypatch.setattr(drama_queue, "submit", _fake_submit)

    assert settings.DRAMA_AUTO_PREFETCH is False  # 默认关
    with caplog.at_level("INFO", logger="backend.app.services.drama.volumes"):
        res = await volumes_mod.maybe_prefetch_next_volume(pid, 1)
    assert submitted == []
    assert res["reason"] == "auto_prefetch_disabled"
    assert any("自动预生成已关闭" in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(settings, "DRAMA_AUTO_PREFETCH", True)
    res = await volumes_mod.maybe_prefetch_next_volume(pid, 1)
    assert res["triggered"] is True
    assert submitted == ["volumes"]  # 第 2 卷无卷纲 → 先提交 volumes


@pytest.mark.asyncio
async def test_manual_volume_stage_unaffected_by_switch(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama import volumes as volumes_mod
    from backend.app.services.drama.schemas import VolumePlanResult

    pid = await _seed_prefetch(db_session, scripted=0, target=5, summary="")
    monkeypatch.setattr(settings, "DRAMA_AUTO_PREFETCH", False)

    async def _fake_plan(llm, project, seq, volumes, **kwargs):
        return VolumePlanResult(seq=seq, title="手动卷", summary="手动生成的卷纲")

    monkeypatch.setattr(volumes_mod, "generate_volume_plan", _fake_plan)
    res = await volumes_mod.run_volumes_stage(pid, 1)
    assert res["skipped"] is False
    vol = (await db_session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == pid, DramaVolume.seq == 1)
    )).scalars().one()
    assert vol.summary == "手动生成的卷纲"


@pytest.mark.asyncio
async def test_volume_media_ready_vs_progress_counts(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create(c, target=25)
        async with get_session_factory()() as s:
            rows = list((await s.execute(
                select(DramaEpisode).where(DramaEpisode.drama_id == proj["id"])
                .order_by(DramaEpisode.idx).limit(3)
            )).scalars().all())
            rows[0].status = "composed"
            rows[1].status = "video_ready"
            rows[2].status = "voiced"
            await s.commit()
        r = await c.get(f"/api/drama/projects/{proj['id']}/volumes")
        v1 = r.json()["items"][0]
        assert v1["media_ready_count"] == 1        # 只算 composed
        assert v1["media_progress_count"] == 2     # video_ready 及以后（含 composed）


@pytest.mark.asyncio
async def test_shot_public_exposes_prompt_sections(_isolate_data_dir, admin_token):
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory

    async with _client(admin_token) as c:
        proj = await _create(c, target=1)
        r = await c.get(f"/api/drama/projects/{proj['id']}/episodes?limit=1")
        ep_id = r.json()["items"][0]["id"]
        async with get_session_factory()() as s:
            s.add(DramaShot(
                drama_id=proj["id"], episode_id=ep_id, idx=1, scene_desc="镜",
                lines_json="[]", image_prompt="IMG-PROMPT", video_prompt="VID-PROMPT",
            ))
            await s.commit()
        r = await c.get(f"/api/drama/episodes/{ep_id}")
        shot = r.json()["shots"][0]
        assert shot["image_prompt"] == "IMG-PROMPT"
        assert shot["video_prompt"] == "VID-PROMPT"
        assert shot["prompt_json"] == {"style_lock": "", "content_cn": "", "negative": ""}


def test_auto_prefetch_setting_is_editable_and_off():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["DRAMA_AUTO_PREFETCH"][0] == "bool"
    assert _EDITABLE_SETTINGS["DRAMA_AUTO_PREFETCH"][1] == "AI漫剧"
    assert settings.DRAMA_AUTO_PREFETCH is False

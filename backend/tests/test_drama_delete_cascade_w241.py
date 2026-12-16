"""W241：删除路由的级联缺口（项目删除 + 分镜整批重建）。

W240 发现 `DELETE /projects/{id}` 漏了 `drama_asset_states`（SQLite 未开 FK，
DDL 的 ON DELETE CASCADE 不生效）。本测试覆盖：
1. 项目删除后**所有运营性从属表**归零，包括资产状态版本、候选图、内容版本/失效；
2. `drama_usage` 作为费用账本**保留**（删除项目不抹掉已发生的花费）；
3. 其它项目一行不少（防误删）；
4. 分镜整批重建（PATCH /episodes/{ep}/shots）同时清掉旧镜的候选与 `shot_prompts` 版本，
   不把旧数据留给复用自增 id 的新镜。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from backend.app.db.models import (
    DramaAsset,
    DramaAssetState,
    DramaEpisode,
    DramaFact,
    DramaFactUsage,
    DramaGenerationTask,
    DramaProject,
    DramaQueueItem,
    DramaShot,
    DramaShotCandidate,
    DramaUsage,
    DramaVolume,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import content_versions as cv


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed_project_full(
    drama_id: str, *, with_states: int = 2, seed: int = 1,
) -> dict:
    """建一个「什么都有」的项目，返回各对象 id，供删除断言。"""
    ep_id, vol_id = f"{drama_id}_ep1", f"{drama_id}_vol1"
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title=f"项目{seed}",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaVolume(id=vol_id, drama_id=drama_id, seq=1, title="卷一",
                          summary="卷纲", status="ready",
                          created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="scripted", volume_id=vol_id,
                           scenes_json="[]", created_at=_now(), updated_at=_now()))
        asset = DramaAsset(owner_user_id=1, drama_id=drama_id, kind="character",
                           name=f"角色{seed}", desc_json='{"locked_prompt": "灰衣"}',
                           profile_json="{}", status="imaged")
        s.add(asset)
        s.add(DramaFact(drama_id=drama_id, fact_key=f"k{seed}", fact_value="v",
                        fact_type="timeline", first_episode_idx=1,
                        updated_episode_idx=1, created_at=_now(), updated_at=_now()))
        s.add(DramaUsage(owner_user_id=1, drama_id=drama_id, stage="script",
                         kind="llm", calls=1, chars=10, cost_cny=0.1,
                         estimated=True, created_at=_now()))
        s.add(DramaGenerationTask(id=f"task_{drama_id}", owner_user_id=1,
                                  drama_id=drama_id, episode_id=ep_id,
                                  stage="script", status="succeeded",
                                  created_at=_now(), updated_at=_now()))
        s.add(DramaQueueItem(task_id=f"task_{drama_id}", drama_id=drama_id,
                             status="done", created_at=_now()))
        await s.flush()
        asset_id = int(asset.id)
        shot_ids = []
        for i in (1, 2):
            shot = DramaShot(
                owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=i,
                scene_no="1-1", scene_desc=f"镜{i}", duration_sec=5,
                asset_ids_json=json.dumps([asset_id]), lines_json="[]",
                staging="{}", eyeline="{}", shot_size="中景",
            )
            s.add(shot)
            await s.flush()
            shot_ids.append(int(shot.id))
            s.add(DramaShotCandidate(
                drama_id=drama_id, episode_id=ep_id, shot_id=int(shot.id),
                kind="image", attempt=1, path=f"/tmp/{drama_id}_{i}.png",
                prompt_hash="h", model="fake", status="generated",
                created_at=_now(),
            ))
        for version in range(1, with_states + 1):
            s.add(DramaAssetState(
                asset_id=asset_id, state_key="default" if version == 1 else "hurt",
                label="默认" if version == 1 else "受伤",
                overrides_json="{}", locked_prompt="灰衣", version=1,
                image_status="imaged",
            ))
        s.add(DramaFactUsage(episode_id=ep_id, fact_key=f"k{seed}",
                             fact_value_snapshot="v", created_at=_now()))
        await s.commit()

    # 内容版本 / 失效（ORM 未映射，走幂等建表 + 原始 SQL）
    await cv.ensure_content_schema()
    async with get_session_factory()() as s:
        await s.execute(text(
            "INSERT INTO drama_content_version (drama_id, target_type, target_id, "
            "version, content_json, content_hash, source, locked, created_at) "
            "VALUES (:d, 'project_outline', :d, 1, '{}', 'sha256:x', 'human', 1, :now)"
        ), {"d": drama_id, "now": _now()})
        await s.execute(text(
            "INSERT INTO drama_content_invalidation (drama_id, source_version_id, "
            "source_target_type, source_target_id, affected_episode_ids_json, "
            "affected_shot_ids_json, status, created_at) "
            "VALUES (:d, 1, 'project_outline', :d, '[]', '[]', 'pending', :now)"
        ), {"d": drama_id, "now": _now()})
        await s.commit()

    return {"drama_id": drama_id, "episode_id": ep_id, "volume_id": vol_id,
            "asset_id": asset_id, "shot_ids": shot_ids,
            "content_target_id": drama_id}


async def _table_counts(seed: dict) -> dict:
    """按项目维度统计所有从属表行数（状态按资产、事实使用按集）。"""
    drama_id = seed["drama_id"]
    asset_ids = [int(seed["asset_id"])]
    ep_ids = [seed["episode_id"]]
    async with get_session_factory()() as s:
        out: dict[str, int] = {}
        for name, model in (
            ("episodes", DramaEpisode), ("volumes", DramaVolume),
            ("shots", DramaShot), ("assets", DramaAsset),
            ("candidates", DramaShotCandidate), ("tasks", DramaGenerationTask),
            ("queue", DramaQueueItem), ("facts", DramaFact),
            ("usage", DramaUsage),
        ):
            out[name] = int((await s.execute(
                select(func.count()).select_from(model)
                .where(model.drama_id == drama_id)
            )).scalar_one())
        out["asset_states"] = int((await s.execute(
            select(func.count()).select_from(DramaAssetState)
            .where(DramaAssetState.asset_id.in_(asset_ids))
        )).scalar_one())
        out["fact_usage"] = int((await s.execute(
            select(func.count()).select_from(DramaFactUsage)
            .where(DramaFactUsage.episode_id.in_(ep_ids))
        )).scalar_one())
        for table in ("drama_content_version", "drama_content_invalidation"):
            out[table] = int((await s.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE drama_id=:d"),
                {"d": drama_id},
            )).scalar_one())
        out["project"] = int((await s.execute(
            select(func.count()).select_from(DramaProject)
            .where(DramaProject.id == drama_id)
        )).scalar_one())
        return out


@pytest.mark.asyncio
async def test_project_delete_cascades_every_child_table(
    _isolate_data_dir, admin_token,
):
    await init_db()
    a = await _seed_project_full("d_w241_a", with_states=2, seed=1)
    b = await _seed_project_full("d_w241_b", with_states=2, seed=2)
    before_a = await _table_counts(a)
    before_b = await _table_counts(b)
    assert before_a["asset_states"] == 2 and before_a["candidates"] == 2
    assert before_a["usage"] == 1

    async with _client(admin_token) as c:
        r = await c.delete("/api/drama/projects/d_w241_a")
        assert r.status_code == 200, r.text

    after_a = await _table_counts(a)
    # 运营性从属表全部归零（W240 漏掉的 asset_states 也必须在里面）
    for key in ("episodes", "volumes", "shots", "assets", "asset_states",
                "candidates", "tasks", "queue", "facts", "fact_usage",
                "drama_content_version", "drama_content_invalidation", "project"):
        assert after_a[key] == 0, f"{key} 未清干净：{after_a[key]}"
    # 账本保留：删项目不抹掉已发生的花费
    assert after_a["usage"] == before_a["usage"] == 1, "drama_usage 必须留账"

    # 另一个项目一行没少
    after_b = await _table_counts(b)
    assert after_b == before_b, f"误删了别的项目：{before_b} → {after_b}"


@pytest.mark.asyncio
async def test_project_delete_is_idempotent_and_keeps_other_project_usage(
    _isolate_data_dir, admin_token,
):
    await init_db()
    a = await _seed_project_full("d_w241_c", seed=3)
    b = await _seed_project_full("d_w241_d", seed=4)
    async with _client(admin_token) as c:
        assert (await c.delete("/api/drama/projects/d_w241_c")).status_code == 200
        assert (await c.delete("/api/drama/projects/d_w241_c")).status_code == 404
    async with get_session_factory()() as s:
        usage_b = int((await s.execute(
            select(func.count()).select_from(DramaUsage)
            .where(DramaUsage.drama_id == b["drama_id"])
        )).scalar_one())
    assert usage_b == 1
    assert (await _table_counts(a))["project"] == 0


@pytest.mark.asyncio
async def test_shot_rebuild_purges_old_candidates_and_prompt_versions(
    _isolate_data_dir, admin_token,
):
    await init_db()
    other = await _seed_project_full("d_w241_e", seed=5)
    target = await _seed_project_full("d_w241_f", seed=6)
    ep_id = target["episode_id"]
    old_shot_ids = list(target["shot_ids"])
    # 给旧镜落一条 shot_prompts 内容版本（模拟人工改过提示词）
    async with get_session_factory()() as s:
        await s.execute(text(
            "INSERT INTO drama_content_version (drama_id, target_type, target_id, "
            "version, content_json, content_hash, source, locked, created_at) "
            "VALUES (:d, 'shot_prompts', :t, 1, '{}', 'sha256:y', 'human', 1, :now)"
        ), {"d": target["drama_id"], "t": str(old_shot_ids[0]), "now": _now()})
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.patch(f"/api/drama/episodes/{ep_id}/shots", json={
            "shots_version": 0,
            "shots": [{"idx": 1, "scene_desc": "新镜一", "duration_sec": 5,
                       "asset_ids": [], "lines": []}],
        })
        assert r.status_code == 200, r.text

    async with get_session_factory()() as s:
        remaining_candidates = int((await s.execute(
            select(func.count()).select_from(DramaShotCandidate)
            .where(DramaShotCandidate.shot_id.in_(old_shot_ids))
        )).scalar_one())
        remaining_versions = int((await s.execute(
            text("SELECT COUNT(*) FROM drama_content_version WHERE target_type='shot_prompts' "
                 "AND drama_id=:d AND target_id IN (" +
                 ",".join(str(int(x)) for x in old_shot_ids) + ")"),
            {"d": target["drama_id"]},
        )).scalar_one())
        new_shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id)
        )).scalars().all()
        other_candidates = int((await s.execute(
            select(func.count()).select_from(DramaShotCandidate)
            .where(DramaShotCandidate.drama_id == other["drama_id"])
        )).scalar_one())
    assert remaining_candidates == 0, "旧镜候选必须随分镜删除（防自增 id 复用串图）"
    assert remaining_versions == 0, "旧镜的 shot_prompts 版本必须清掉"
    assert len(new_shots) == 1 and new_shots[0].scene_desc == "新镜一"
    assert other_candidates == 2, "别的项目候选图不能被误删"


@pytest.mark.asyncio
async def test_project_delete_without_content_tables_still_works(
    _isolate_data_dir, admin_token,
):
    """全新库没有内容版本表时，删除项目也要能跑通（跳过不存在的表）。"""
    from backend.app.db.session import get_engine
    from sqlalchemy import text as sql_text

    await init_db()
    # 先确保没有内容表：直接 drop（本用例库是隔离的）
    async with get_engine().begin() as conn:
        await conn.execute(sql_text("DROP TABLE IF EXISTS drama_content_version"))
        await conn.execute(sql_text("DROP TABLE IF EXISTS drama_content_invalidation"))
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w241_g", owner_user_id=1, title="无内容表",
                           style="2D", aspect_ratio="9:16", budget_cny=1.0,
                           spent_cny=0.0, created_at=_now(), updated_at=_now()))
        await s.commit()
    async with _client(admin_token) as c:
        r = await c.delete("/api/drama/projects/d_w241_g")
        assert r.status_code == 200, r.text
    async with get_session_factory()() as s:
        assert await s.get(DramaProject, "d_w241_g") is None
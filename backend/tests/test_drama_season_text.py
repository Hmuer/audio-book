"""season_text 主契约：幂等提交、固定任务身份、全流程、无媒体/GVLM（W174-A）。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from backend.app.ai import factory as ai_factory
from backend.app.db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaQueueItem,
    DramaShot,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import pipeline
from backend.app.services.drama import queue as drama_queue
from backend.app.services.drama import season_text as season_text_mod
from backend.app.services.drama.season_text import (
    SEASON_TEXT_STAGE,
    SeasonTextFailure,
    SeasonTextPartial,
    run_season_text,
    submit_season_text,
)
from backend.tests.season_text_testkit import (
    FakeLLM,
    episodes_of,
    install_no_media_guards,
    no_retry_sleep,
    seed_project,
)


async def _task(task_id: str) -> DramaGenerationTask:
    async with get_session_factory()() as s:
        return await s.get(DramaGenerationTask, task_id)


def _cursor(task: DramaGenerationTask) -> dict:
    return (json.loads(task.progress_json or "{}")).get("season_text") or {}


@pytest.mark.asyncio
async def test_submit_is_idempotent_and_identity_fixed(
    _isolate_data_dir, db_session,
):
    project = await seed_project(db_session, episodes_target=2)
    first = await submit_season_text(project.id, 1)
    second = await submit_season_text(project.id, 1)

    assert first["task_id"] == second["task_id"]
    assert second["reused"] is True
    assert first["kind"] == "season_text"
    assert first["progress"]["season_text"]["schema_version"] == "season-text/v1"

    async with get_session_factory()() as s:
        tasks = list((await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == project.id,
                DramaGenerationTask.stage == SEASON_TEXT_STAGE,
            )
        )).scalars().all())
        assert len(tasks) == 1
        assert tasks[0].episode_id is None
        items = list((await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == first["task_id"])
        )).scalars().all())
        assert len(items) == 1
    assert SEASON_TEXT_STAGE not in pipeline.STAGES


@pytest.mark.asyncio
async def test_full_season_text_runs_without_media_and_marks_gvlm_degraded(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W346：批量路径会**尝试**镜头语言增强（LibTV 可用时），但绝不产生媒体调用；
    增强失败只写降级标记，不阻断剧本。"""
    project = await seed_project(
        db_session, episodes_target=2, duration_target_sec=30,
    )
    # 项目有 LibTV 画布 → libtv_ready=True → 批量路径也应尝试 GVLM（W346）
    project.libtv_project_uuid = "fake_canvas"
    await db_session.commit()

    guards = install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    await run_season_text(task_id, project.id, 1)

    task = await _task(task_id)
    assert task.stage == SEASON_TEXT_STAGE, "stage 必须保持 season_text 不被覆写"
    assert task.status == "success"
    cursor = _cursor(task)
    eps = await episodes_of(project.id)
    assert cursor["completed_episodes"] == [e.id for e in eps]
    assert cursor["phase"] == "shots"
    assert cursor["failed"] is None

    assert fake.outline_calls == 1
    assert fake.volume_calls == [1]
    assert fake.episode_outline_calls == [1]
    assert fake.script_calls == [1, 2]

    async with get_session_factory()() as s:
        n_shots = {
            e.id: await s.scalar(select(func.count()).select_from(DramaShot).where(
                DramaShot.episode_id == e.id,
            )) for e in eps
        }
    assert all(v >= 1 for v in n_shots.values()), "每集至少落一镜"
    # 媒体一律零调用；GVLM 允许被尝试，且失败必须落降级标记（不静默）
    assert guards["image"] == guards["video"] == guards["assets"] == 0
    assert guards["shots"] == guards["tts"] == 0
    assert guards["gvlm"] == len(eps), f"每集应尝试一次镜头语言增强：{guards}"
    async with get_session_factory()() as s:
        degraded = []
        for e in eps:
            row = await s.get(DramaEpisode, e.id)
            data = json.loads(getattr(row, "risk_warn_json", None) or "{}")
            degraded.append(((data.get("degraded") or {}).get("shot_language") or {}))
        assert all(d.get("status") == "degraded" for d in degraded)
        assert all("固定景别兜底" in str(d.get("message") or "") for d in degraded)

    # 成功后再次 resume：复用且不再调用任何 LLM
    again = await submit_season_text(project.id, 1)
    assert again["reused"] is True and again["status"] == "success"
    assert fake.outline_calls == 1 and fake.script_calls == [1, 2]


@pytest.mark.asyncio
async def test_queue_claims_season_task_and_run_stage_rejects(
    _isolate_data_dir, db_session,
):
    project = await seed_project(db_session, episodes_target=1)
    res = await submit_season_text(project.id, 1)
    item = await drama_queue._claim_next()
    try:
        assert item is not None
        assert item.task_id == res["task_id"]
        with pytest.raises(RuntimeError):
            await pipeline.run_stage(
                res["task_id"], project.id, None, SEASON_TEXT_STAGE, 1,
            )
    finally:
        drama_queue._RUNNING_DRAMAS.discard(project.id)


@pytest.mark.asyncio
async def test_script_failure_continues_season_and_other_projects(
    _isolate_data_dir, db_session, monkeypatch,
):
    """A 项目第 2 集剧本失败：W343 起**只停本集**，后续集继续；独立 B 项目照常完成。"""
    project_a = await seed_project(
        db_session, episodes_target=3, duration_target_sec=30, title="失败项目",
    )
    project_b = await seed_project(
        db_session, episodes_target=1, duration_target_sec=30, title="正常项目",
    )
    guards = install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    # W377：默认 provider=llm 会真的走项目 LLM 导演增强（不再是媒体/GVLM）；本用例
    # 验证的是「libtv 通道未就绪时不触发」的旧路径，显式固定为 libtv。
    from backend.app.core.config import settings as _settings
    monkeypatch.setattr(_settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")

    fake_a = FakeLLM(drama_id=project_a.id, fail_script_idx=2)
    fake_b = FakeLLM(drama_id=project_b.id)
    holder = {"llm": fake_a}
    monkeypatch.setattr(ai_factory, "get_llm", lambda: holder["llm"])

    task_a = (await submit_season_text(project_a.id, 1))["task_id"]
    # W343：集级失败改为 partial（任务 blocked、可续跑），不再整季 failed
    with pytest.raises(SeasonTextPartial):
        await run_season_text(task_a, project_a.id, 1)

    eps_a = await episodes_of(project_a.id)
    assert eps_a[0].text_status == "scripted"
    assert eps_a[1].text_status != "scripted"
    assert eps_a[1].status == "failed" and "mock_llm_timeout" in (eps_a[1].error or "")
    assert eps_a[2].text_status == "scripted", "失败集之后的集必须继续生成（W343）"
    assert 3 in fake_a.script_calls, "失败后必须继续写后续集（W343）"

    cursor_a = _cursor(await _task(task_a))
    assert cursor_a["failed"]["phase"] == "script"
    assert cursor_a["failed"]["episode_id"] == eps_a[1].id
    assert "mock_llm_timeout" in cursor_a["failed"]["reason"]
    assert [x["episode_idx"] for x in cursor_a["failed_episodes"]] == [2]
    assert eps_a[0].id in cursor_a["completed_episodes"]
    assert eps_a[2].id in cursor_a["completed_episodes"]

    holder["llm"] = fake_b
    task_b = (await submit_season_text(project_b.id, 1))["task_id"]
    await run_season_text(task_b, project_b.id, 1)
    cursor_b = _cursor(await _task(task_b))
    assert cursor_b["completed_episodes"], "独立项目（不依赖失败集）必须继续完成"
    assert all(v == 0 for v in guards.values())


@pytest.mark.asyncio
async def test_restart_requeues_completed_season(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W347 回归锁：全季已完成后 restart **必须**重排全部单元并真正重写。

    缺陷现场：`plan_units` 曾用 `bool(restart_done)` 判断重启模式，而 restart
    首轮 `restart_done` 是空集合 → 已完成单元全按 done_in_db 跳过 → 排出 0 个
    单元、任务直接 success、一集不重写（静默 no-op）。
    """
    project = await seed_project(
        db_session, episodes_target=2, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    await run_season_text(task_id, project.id, 1)
    assert (await _task(task_id)).status == "success"

    state = await season_text_mod._load_state(project.id)
    units = season_text_mod.plan_units(state, restart=True)
    assert units, "restart 对已完成季必须排出单元（不能 0 个）"
    phases = {u.phase for u in units}
    assert {"outline", "volume_outline", "episode_outline", "script", "shots"} <= phases
    assert sorted(u.episode_idx for u in units if u.phase == "script") == [1, 2]

    # 端到端：restart 真的再跑一轮（每集都会重新调用剧本生成）
    before = list(fake.script_calls)
    body = await submit_season_text(
        project.id, 1, mode="restart", confirm_rewrite=True,
    )
    await run_season_text(body["task_id"], project.id, 1)
    assert len(fake.script_calls) == len(before) + 2, "restart 必须真正重写每一集"
    assert (await _task(body["task_id"])).status == "success"


@pytest.mark.asyncio
async def test_resume_skips_completed_season(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W347 回归锁：resume（非 restart）对已完成单元仍然跳过，不得误重跑。"""
    project = await seed_project(
        db_session, episodes_target=2, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    await run_season_text(task_id, project.id, 1)

    state = await season_text_mod._load_state(project.id)
    assert season_text_mod.plan_units(state) == []
    assert season_text_mod.plan_units(state, restart=False) == []
    # resume 复用一个已成功的任务 → 不产生任何新的 LLM 调用
    again = await submit_season_text(project.id, 1)
    assert again["reused"] is True and again["status"] == "success"
    assert fake.script_calls == [1, 2]


@pytest.mark.asyncio
async def test_schema_failure_retry_carries_correction_hint(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W347：schema 校验失败的重试必须把具体违规塞回下一次 prompt（不是原样重发）。"""
    project = await seed_project(
        db_session, episodes_target=1, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)

    class _BadFirstScriptLLM(FakeLLM):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.prompts: list[str] = []
            self._blew_up = False

        async def chat_structured(self, prompt, schema, **kw):
            if schema.__name__ == "ScriptResult":
                self.prompts.append(prompt)
                if not self._blew_up:
                    self._blew_up = True
                    # 触发真实的 pydantic ValidationError（W350：beats 单项 >120 字）
                    schema.model_validate({"idx": 1, "beats": ["林晚" * 61]})
            return await super().chat_structured(prompt, schema, **kw)

    fake = _BadFirstScriptLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    await run_season_text(task_id, project.id, 1)

    assert len(fake.prompts) >= 2, "校验失败后必须重试"
    assert "必须修正后重发" not in fake.prompts[0], "首轮不应带纠偏段"
    assert "必须修正后重发" in fake.prompts[1], "重试必须带纠偏提示，不能原样重发"
    assert "beats" in fake.prompts[1] or "整体" in fake.prompts[1]


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_season_text_api_contract(_isolate_data_dir, db_session, admin_token):
    project = await seed_project(db_session, episodes_target=1)
    async with _client(admin_token) as c:
        base = f"/api/drama/projects/{project.id}/season-text"
        r = await c.post(base, json={"mode": "resume"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert set(body) >= {"task_id", "drama_id", "kind", "status", "reused", "progress"}
        assert body["kind"] == "season_text"
        assert body["progress"]["season_text"]["schema_version"] == "season-text/v1"

        # 契约 §1.1：拒绝任何额外字段（不能传 stage / episode_id / 付费开关）
        r2 = await c.post(base, json={"mode": "resume", "stage": "script"})
        assert r2.status_code == 422, r2.text

        # restart 必须显式 confirm_rewrite
        r3 = await c.post(base, json={"mode": "restart"})
        assert r3.status_code == 409, r3.text

        r4 = await c.post(base, json={"mode": "restart", "confirm_rewrite": True})
        assert r4.status_code == 202, r4.text
        assert r4.json()["task_id"] == body["task_id"], "restart 复用同一逻辑任务"


@pytest.mark.asyncio
async def test_inspiration_create_auto_submits_season_text(
    _isolate_data_dir, db_session, admin_token,
):
    from datetime import date

    from backend.app.db.models import InspirationItem

    item = InspirationItem(
        owner_user_id=1, run_id="run_test_w174", item_date=date.today(),
        title="一键编排测试", logline="卖点", recommended_type="drama",
        audience="male", genre_major="玄幻", genre_minor="东方玄幻",
        theme="主题", hook="钩子", dedupe_key="w174-dedupe-1",
    )
    db_session.add(item)
    await db_session.commit()
    item_id = item.id

    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama",
        })
        assert r.status_code == 200, r.text
        project_id = r.json()["project_id"]
        async with get_session_factory()() as s:
            tasks = list((await s.execute(
                select(DramaGenerationTask).where(
                    DramaGenerationTask.drama_id == project_id,
                    DramaGenerationTask.stage == SEASON_TEXT_STAGE,
                )
            )).scalars().all())
        assert len(tasks) == 1, "一键创建后必须自动提交且只提交一条 season_text"
        first_task = tasks[0].id

        # 幂等重复创建：不再新建项目/任务
        r2 = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama",
        })
        assert r2.status_code == 200 and r2.json()["project_id"] == project_id
    async with get_session_factory()() as s:
        tasks = list((await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == project_id,
                DramaGenerationTask.stage == SEASON_TEXT_STAGE,
            )
        )).scalars().all())
    assert [t.id for t in tasks] == [first_task]

    # 队列项唯一
    async with get_session_factory()() as s:
        items = list((await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == first_task)
        )).scalars().all())
    assert len(items) == 1

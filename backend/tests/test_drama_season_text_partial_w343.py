"""W343：单集文本失败不终止整季 + 从失败集续跑。

旧语义：任一集 script 失败 → 整季 task failed，后续集不再生成、无续跑入口。
新语义：
- 集级（script/shots）失败 → 该集 `status=failed` + `error`，**其余集继续**；
  整季任务置 blocked（`SeasonTextPartial`，可按 resume 续跑），游标写 `failed_episodes`；
- 非集级（outline/卷纲/集纲）失败仍整季 failed（依赖链不成立，不允许半跑）；
- 续跑：`POST /projects/{id}/season-text/resume-failed`（或 `season-text` + mode=resume）。
"""
from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.ai import factory as ai_factory
from backend.app.db.models import DramaGenerationTask
from backend.app.db.session import get_session_factory
from backend.app.services.drama.season_text import (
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


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_single_episode_failure_continues_season(
    _isolate_data_dir, db_session, monkeypatch,
):
    """第 2 集剧本失败：第 1/3 集照常完成，任务以 partial 结束（不整季 failed）。"""
    project = await seed_project(
        db_session, episodes_target=3, duration_target_sec=30,
    )
    guards = install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    # W377：默认 provider=llm 会真的走项目 LLM 导演增强（不是媒体/GVLM）；本用例只锁
    # 「单集失败不终止整季」，固定 libtv 且无画布 → 不触发增强，媒体/GVLM 调用保持 0。
    from backend.app.core.config import settings as _settings
    monkeypatch.setattr(_settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    fake = FakeLLM(drama_id=project.id, fail_script_idx=2)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    with pytest.raises(SeasonTextPartial) as exc:
        await run_season_text(task_id, project.id, 1)
    assert "第2集" in str(exc.value)

    eps = await episodes_of(project.id)
    assert eps[0].text_status == "scripted", "失败集之前的集必须完成"
    assert eps[1].status == "failed" and "mock_llm_timeout" in (eps[1].error or "")
    assert eps[2].text_status == "scripted", "失败集之后的集必须继续生成（新语义）"
    assert 3 in fake.script_calls, "失败后必须继续写后续集"

    cursor = _cursor(await _task(task_id))
    assert [x["episode_idx"] for x in cursor.get("failed_episodes") or []] == [2]
    assert cursor["failed"]["episode_id"] == eps[1].id
    assert cursor["failed"]["phase"] == "script"
    assert eps[0].id in cursor["completed_episodes"]
    assert eps[2].id in cursor["completed_episodes"]
    assert all(v == 0 for v in guards.values())


@pytest.mark.asyncio
async def test_resume_retries_only_failed_episode(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await seed_project(
        db_session, episodes_target=3, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    bad = FakeLLM(drama_id=project.id, fail_script_idx=2)
    holder = {"llm": bad}
    monkeypatch.setattr(ai_factory, "get_llm", lambda: holder["llm"])

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    with pytest.raises(SeasonTextPartial):
        await run_season_text(task_id, project.id, 1)

    # 续跑：同一个任务行复位，换不失败的 LLM
    good = FakeLLM(drama_id=project.id)
    holder["llm"] = good
    res = await submit_season_text(project.id, 1, mode="resume")
    assert res["task_id"] == task_id, "续跑必须复用同一任务行"
    await run_season_text(task_id, project.id, 1)

    eps = await episodes_of(project.id)
    assert all(e.text_status == "scripted" for e in eps)
    assert all((e.status or "") != "failed" for e in eps)
    assert good.script_calls == [2], "只重跑失败集，已完成的集不重复调用"
    cursor = _cursor(await _task(task_id))
    assert cursor["failed"] is None
    assert not cursor.get("failed_episodes")
    assert set(cursor["completed_episodes"]) == {str(e.id) for e in eps}
    task = await _task(task_id)
    assert task.status == "success"


@pytest.mark.asyncio
async def test_resume_failed_api_contract(_isolate_data_dir, db_session, admin_token):
    # 没有全季任务 → 404
    project = await seed_project(db_session, episodes_target=1, duration_target_sec=30)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{project.id}/season-text/resume-failed")
        assert r.status_code == 404, r.text


@pytest.mark.asyncio
async def test_resume_failed_api_rejects_when_no_failed_episode(
    _isolate_data_dir, db_session, admin_token,
):
    project = await seed_project(db_session, episodes_target=1, duration_target_sec=30)
    await submit_season_text(project.id, 1)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{project.id}/season-text/resume-failed")
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "NO_FAILED_EPISODES"
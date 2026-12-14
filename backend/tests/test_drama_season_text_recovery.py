"""season_text 恢复契约：业务已提交、游标未推进时，重启后不重跑已完成单元。"""
from __future__ import annotations

import json

import pytest

from backend.app.ai import factory as ai_factory
from backend.app.db.models import DramaGenerationTask
from backend.app.db.session import get_session_factory
from backend.app.services.drama.season_text import (
    FAULT_ENV,
    SEASON_TEXT_STAGE,
    SeasonTextFailure,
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
async def test_crash_after_episode_outline_resumes_without_regenerating(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await seed_project(
        db_session, episodes_target=2, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]

    # 故障注入点选在「集纲业务已提交、writer 尚未推进游标」之后（模拟 kill -9）
    monkeypatch.setenv(FAULT_ENV, "fail:episode_outline:1")
    with pytest.raises(SeasonTextFailure) as exc_info:
        await run_season_text(task_id, project.id, 1)
    assert "injected_fault:episode_outline:1" in str(exc_info.value)

    eps = await episodes_of(project.id)
    assert [e.text_status for e in eps] == ["outline_ready", "outline_ready"]
    task = await _task(task_id)
    assert task.stage == SEASON_TEXT_STAGE, "重启前后 stage 必须不变"
    assert _cursor(task)["phase"] == "episode_outline"
    assert _cursor(task)["completed_episodes"] == []

    # 重启：同一任务再进独立 runner；业务已提交的单元只补游标，不重复调用
    monkeypatch.delenv(FAULT_ENV, raising=False)
    await run_season_text(task_id, project.id, 1)

    assert fake.outline_calls == 1, "outline 不得因重启重复调用"
    assert fake.volume_calls == [1], "卷纲不得因重启重复生成"
    assert fake.episode_outline_calls == [1], "集纲不得因重启重复生成"
    assert fake.script_calls == [1, 2]

    task = await _task(task_id)
    assert task.stage == SEASON_TEXT_STAGE
    assert task.status == "success"
    cursor = _cursor(task)
    assert cursor["completed_episodes"] == [e.id for e in eps]
    assert cursor["failed"] is None

    # resume 幂等：不新建第二条任务
    again = await submit_season_text(project.id, 1)
    assert again["task_id"] == task_id
    assert again["reused"] is True


@pytest.mark.asyncio
async def test_resume_rebuilds_from_db_when_cursor_is_behind(
    _isolate_data_dir, db_session, monkeypatch,
):
    """业务已全部提交、游标仍是初始值：runner 直接补游标并成功，不重复调用。"""
    project = await seed_project(
        db_session, episodes_target=1, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    await run_season_text(task_id, project.id, 1)
    assert fake.script_calls == [1]

    # 人为把游标退回初始（模拟游标落后/丢写），业务库产物仍在
    async with get_session_factory()() as s:
        task = await s.get(DramaGenerationTask, task_id)
        progress = json.loads(task.progress_json or "{}")
        progress["season_text"] = {
            "schema_version": "season-text/v1",
            "kind": "season_text",
            "phase": "outline",
            "volume_index": None,
            "episode_id": None,
            "completed_episodes": [],
            "failed": None,
            "updated_at": "2026-01-01T00:00:00Z",
        }
        task.progress_json = json.dumps(progress, ensure_ascii=False)
        task.status = "queued"
        await s.commit()

    await run_season_text(task_id, project.id, 1)

    assert fake.outline_calls == 1
    assert fake.script_calls == [1], "游标落后但业务已提交：不得重复调用 LLM"
    cursor = _cursor(await _task(task_id))
    assert cursor["completed_episodes"], "应以业务库为准补齐完成集"
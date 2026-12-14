"""season_text 预算契约：token 到点暂停（blocked），调大后 resume 同一单元继续。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend.app.core import config as cfgmod
from backend.app.ai import factory as ai_factory
from backend.app.db.models import DramaGenerationTask, DramaQueueItem
from backend.app.db.session import get_session_factory
from backend.app.services.drama import queue as drama_queue
from backend.app.services.drama.season_text import (
    SEASON_TEXT_STAGE,
    SeasonTextPaused,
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
async def test_token_budget_pauses_task_and_resume_continues(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await seed_project(
        db_session, episodes_target=2, duration_target_sec=30,
    )
    install_no_media_guards(monkeypatch)
    no_retry_sleep(monkeypatch)
    fake = FakeLLM(drama_id=project.id)
    monkeypatch.setattr(ai_factory, "get_llm", lambda: fake)

    # 预算只够（或不够）第一个单元：outline 跑完就暂停
    monkeypatch.setattr(cfgmod.settings, "DRAMA_SEASON_TEXT_TOKEN_BUDGET", 1)

    task_id = (await submit_season_text(project.id, 1))["task_id"]
    with pytest.raises(SeasonTextPaused) as exc_info:
        await run_season_text(task_id, project.id, 1)
    assert str(exc_info.value) == "text_token_budget"

    # queue 侧把暂停落成 blocked（不标项目全局 blocked）
    async with get_session_factory()() as s:
        item = (await s.execute(
            select(DramaQueueItem).where(DramaQueueItem.task_id == task_id)
        )).scalars().one()
    await drama_queue._finish(item.id, task_id, "blocked", "text_token_budget")

    task = await _task(task_id)
    assert task.status == "blocked"
    assert task.stage == SEASON_TEXT_STAGE
    cursor = _cursor(task)
    assert cursor["failed"]["phase"] == "volume_outline"
    assert cursor["failed"]["reason"] == "text_token_budget"
    assert cursor["completed_episodes"] == []
    assert fake.outline_calls == 1
    assert fake.volume_calls == [], "预算到点后不得继续下一单元"

    # 调大预算 → resume 同一任务、同一单元
    monkeypatch.setattr(cfgmod.settings, "DRAMA_SEASON_TEXT_TOKEN_BUDGET", 0)
    resumed = await submit_season_text(project.id, 1)
    assert resumed["task_id"] == task_id
    assert resumed["status"] == "queued"
    assert resumed["reused"] is True

    await run_season_text(task_id, project.id, 1)

    assert fake.outline_calls == 1, "resume 不得重跑已完成单元"
    assert fake.volume_calls == [1]
    cursor = _cursor(await _task(task_id))
    assert cursor["failed"] is None
    eps = await episodes_of(project.id)
    assert cursor["completed_episodes"] == [e.id for e in eps]
    assert (await _task(task_id)).status == "success"
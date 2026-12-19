"""W352：剧本生成失败的集必须能手动重跑（后端部分）。

覆盖：
- failed 集可提交 script，提交时状态回落到 draft、error 清空、403/409 不写库；
- 重跑成功后 failed → scripted 且 error 仍为空；
- failed 集只能重跑「失败阶段」：非失败阶段 422 且点名先重跑哪一段；
- 各阶段失败态（episode 级任务记录）可重跑自己的阶段；
- 非失败态维持原校验（draft→assets 仍 422 等）。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode, DramaGenerationTask, DramaProject,
)
from backend.app.db.session import get_session_factory


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture
def fake_queue(monkeypatch):
    from backend.app.api import drama_routes

    calls: list[dict] = []

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        calls.append({"drama_id": drama_id, "episode_id": episode_id,
                      "stage": stage, "kw": kw})
        return {"task_id": "task_w352", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    return calls


async def _seed_failed_script(*, status="failed", error="RuntimeError: 剧本生成失败：PrecheckBlocked",
                              script_json="", outline=True, idx=1):
    """建项目 + 一集；按需写入 outline / script 内容 / 失败状态。"""
    async with get_session_factory()() as s:
        from backend.app.services.drama import create_drama_project
        project, _ = await create_drama_project(
            s, owner_user_id=1, title="W352测试", episodes_target=1,
            duration_target_sec=90,
        )
        await s.commit()
        if outline:
            project.outline_json = '{"synopsis": "测试大纲"}'
            await s.commit()
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
        ep.status = status
        ep.error = error
        if script_json:
            ep.script_json = script_json
        await s.commit()
        return project.id, ep.id


async def _get_ep(ep_id: str):
    async with get_session_factory()() as s:
        return await s.get(DramaEpisode, ep_id)


async def _add_task(drama_id, ep_id, stage, status="failed", created=None):
    async with get_session_factory()() as s:
        s.add(DramaGenerationTask(
            id=f"t_{stage}_{int((created or _now()).timestamp() * 1000) % 10**8}",
            owner_user_id=1, drama_id=drama_id, episode_id=ep_id, stage=stage,
            status=status, created_at=created or _now(), updated_at=_now(),
        ))
        await s.commit()


# --------------------------------------------------------------------------- #
# 1) failed 集可重跑 script，提交时复位状态 / 清空 error
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_failed_episode_can_submit_script_and_resets_status(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "剧本失败重跑",
        })
        assert r.status_code == 202, r.text
        assert "已重置为 draft" in (r.json().get("notice") or "")
    assert len(fake_queue) == 1 and fake_queue[0]["stage"] == "script"

    ep = await _get_ep(ep_id)
    assert ep.status == "draft"
    assert not (ep.error or "").strip()


# --------------------------------------------------------------------------- #
# 2) 重跑成功后 failed → scripted、error 仍为空
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_rerun_success_sets_scripted_and_keeps_error_clear(
    _isolate_data_dir, admin_token, fake_queue,
):
    from backend.app.services.drama import pipeline as pipeline_mod

    pid, ep_id = await _seed_failed_script()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "剧本失败重跑",
        })
        assert r.status_code == 202, r.text

    # 真跑一次 script 阶段（conftest 装了离线 MockLLM，不联网、零媒体）
    await _add_task(pid, ep_id, "script", status="queued")
    async with get_session_factory()() as s:
        task = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.episode_id == ep_id,
                DramaGenerationTask.stage == "script",
            ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
        )).scalar_one()
        tid = task.id
    await pipeline_mod.run_stage(tid, pid, ep_id, "script", 1)

    ep = await _get_ep(ep_id)
    assert ep.status == "scripted"
    assert not (ep.error or "").strip()
    assert (ep.script_json or "").strip()


# --------------------------------------------------------------------------- #
# 3) failed 集只能重跑失败阶段，文案点名先跑哪一段
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_failed_script_blocks_other_stages_with_specific_message(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script(script_json='{"beats": ["旧内容"]}')
    async with _client(admin_token) as c:
        for stage in ("assets", "shots", "tts", "compose"):
            r = await c.post(f"/api/drama/projects/{pid}/stage/{stage}", json={
                "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
            })
            assert r.status_code == 422, (stage, r.text)
            detail = r.json()["detail"]
            assert detail["code"] == "STAGE_PREREQUISITE_MISSING"
            assert "「剧本」阶段失败" in detail["detail"]
            assert "请先重跑剧本" in detail["detail"]
    assert fake_queue == []
    # 422 不写库：仍然是 failed、error 还在
    ep = await _get_ep(ep_id)
    assert ep.status == "failed" and (ep.error or "").strip()


@pytest.mark.asyncio
async def test_shots_text_failure_routes_to_script_retry(
    _isolate_data_dir, admin_token, fake_queue,
):
    """season_text 的分镜文本校验失败（episode_shots_invalid）也按「重跑剧本」处理。"""
    pid, ep_id = await _seed_failed_script(
        error="episode_shots_invalid:idx=1", script_json='{"beats": ["旧"]}',
    )
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/shots", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
        })
        assert r.status_code == 422, r.text
        assert "请先重跑剧本" in r.json()["detail"]["detail"]
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
        })
        assert r.status_code == 202, r.text
    ep = await _get_ep(ep_id)
    assert ep.status == "draft" and not (ep.error or "").strip()


# --------------------------------------------------------------------------- #
# 4) 各阶段失败态（episode 级失败任务）可重跑自己的阶段
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_failed_assets_task_allows_assets_retry(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script(script_json='{"beats": ["旧内容"]}')
    await _add_task(pid, ep_id, "assets", status="failed")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/assets", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "设定图失败重跑",
        })
        assert r.status_code == 202, r.text
        assert "已重置为 scripted" in (r.json().get("notice") or "")
    ep = await _get_ep(ep_id)
    assert ep.status == "scripted" and not (ep.error or "").strip()


@pytest.mark.asyncio
async def test_failed_assets_without_script_content_is_rejected(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script(script_json="")
    await _add_task(pid, ep_id, "assets", status="failed")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/assets", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "设定图失败重跑",
        })
        assert r.status_code == 422, r.text
        assert "还没有剧本内容" in r.json()["detail"]["detail"]
    assert fake_queue == []


@pytest.mark.asyncio
async def test_failed_tts_and_video_tasks_can_retry_own_stage(
    _isolate_data_dir, admin_token, fake_queue, monkeypatch,
):
    pid, ep_id = await _seed_failed_script(script_json='{"beats": ["旧"]}')
    await _add_task(pid, ep_id, "tts", status="failed")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/tts", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "配音失败重跑",
        })
        assert r.status_code == 202, r.text
    ep = await _get_ep(ep_id)
    assert ep.status == "shots_ready"

    # video 需要「已配置视频模型」：单独 monkeypatch get_active
    from backend.app.api import drama_routes

    monkeypatch.setattr(drama_routes, "get_active",
                        lambda kind: ("provider_x", "model_x", {}) if kind == "video" else (None, None, {}))
    async with get_session_factory()() as s2:
        row = await s2.get(DramaEpisode, ep_id)
        row.status = "failed"
        row.error = "video failed: upstream timeout"
        await s2.commit()
    await _add_task(pid, ep_id, "video", status="failed")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/video", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "视频失败重跑",
        })
        assert r.status_code == 202, r.text
    ep = await _get_ep(ep_id)
    assert ep.status == "voiced"


# --------------------------------------------------------------------------- #
# 5) 非失败态维持原校验
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_non_failed_states_keep_original_checks(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script(status="draft", error="")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/assets", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
        })
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]["detail"]
        assert "不能跑「设定图」" in detail and "需要先完成本集剧本" in detail
        # script 在 draft 下仍可跑
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
        })
        assert r.status_code == 202, r.text
    # 失败态才复位，正常 draft 不写 notice
    assert not (r.json().get("notice") or "").strip()


@pytest.mark.asyncio
async def test_running_task_conflict_message_names_stage(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed_failed_script(status="draft", error="")
    await _add_task(pid, ep_id, "script", status="running")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "测试重跑",
        })
        assert r.status_code == 409
        assert "「剧本」阶段已有任务在运行" in r.json()["detail"]
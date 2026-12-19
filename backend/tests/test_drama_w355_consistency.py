"""W355：总览/详情失败原因一致 + 文本状态不矛盾 + 首跑不需要理由。

覆盖三件：
1) `episode_brief.failure` 优先集级 `episode.error`（季游标是旧记录时不能覆盖新事实），
   并与详情 `_episode_public(...)["error"]` 逐字一致；
2) `_text_state` 先判 `status == failed`（不再出现「已就绪/已暂停 + 已失败」）；
3) `submit_stage` 只在「已有产物再提交」时强制理由（与前端 stageIsPaidRerun 同口径）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaAuthorization
from backend.app.db.session import get_session_factory
from backend.app.services.drama import EpisodeBriefContext, create_drama_project, episode_brief


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _ep(**kw):
    base = dict(
        id="ep_23", idx=23, title="第23集", status="failed",
        text_status="scripted", error="RuntimeError: 剧本生成失败：122 秒 / ±5%",
        updated_at=datetime(2026, 12, 18, 23, 42), risk_warn_json=None,
        video_status=None, scenes_json=None, compose_key=None, volume_id=None,
        script_json=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _ctx(**kw):
    base = dict(
        season_task_id="drama_task_season", season_status="blocked",
        season_cursor={
            "phase": "script", "volume_index": 1, "episode_id": "ep_23",
            "updated_at": "2026-12-18T20:52:00Z",
            "failed": {"episode_id": "ep_23", "phase": "script",
                       "reason": "各镜时长合计 110 秒，与目标 90 秒偏差超过 10%",
                       "since": "2026-12-18T20:52:00Z"},
        },
        project_status="blocked",
    )
    base.update(kw)
    return EpisodeBriefContext(**base)


# --------------------------------------------------------------------------- #
# 1) 失败原因：集级优先，且与详情逐字一致
# --------------------------------------------------------------------------- #
def test_brief_failure_prefers_episode_error_over_stale_season_cursor():
    ep = _ep(error="RuntimeError: 剧本生成失败：122 秒 / ±5%（85.5–94.5）")
    brief = episode_brief(ep, _ctx())
    assert brief["failure"]["reason"] == ep.error
    assert brief["error"] == ep.error
    # 旧季游标的 110 秒不再出现在总览里
    assert "110" not in json.dumps(brief["failure"], ensure_ascii=False)


def test_brief_failure_falls_back_to_season_cursor_when_episode_unfinished():
    """W364 收紧：非 failed 集只有在「季任务 blocked + 游标点名这一集 + 文本确实没出」
    时回退季游标；文本已就绪的集不得再挂这条旧失败（W363 现场：30 集 scripted 全挂同一条）。
    """
    ep = _ep(status="draft", text_status="draft", error=None)
    brief = episode_brief(ep, _ctx())
    assert brief["failure"]["reason"] == "各镜时长合计 110 秒，与目标 90 秒偏差超过 10%"
    assert brief["error"] is None
    ready = _ep(status="scripted", text_status="scripted", error=None)
    assert episode_brief(ready, _ctx())["failure"] is None


def test_overview_failure_reason_equals_detail_error_verbatim():
    """总览（episode_brief.failure.reason）与详情（_episode_public.error）逐字一致。"""
    from backend.app.api.drama_routes import _episode_public
    from backend.app.db.models import DramaEpisode

    err = "RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集 122 秒 / ±5%"
    ep = DramaEpisode(
        id="ep_23", owner_user_id=1, drama_id="d_w355", idx=23, title="第23集",
        status="failed", text_status="scripted", error=err,
    )
    ep.updated_at = datetime(2026, 12, 18, 23, 42)
    detail_error = _episode_public(ep)["error"]
    overview_reason = episode_brief(ep, _ctx())["failure"]["reason"]
    assert detail_error == err
    assert overview_reason == detail_error
    assert episode_brief(ep, _ctx())["error"] == detail_error


# --------------------------------------------------------------------------- #
# 2) 文本状态：failed 优先
# --------------------------------------------------------------------------- #
def test_text_state_failed_wins_over_ready_and_paused():
    # text_status 还停在 scripted（旧值）+ 集已失败 → failed
    assert episode_brief(_ep(status="failed", text_status="scripted"), _ctx())["text_state"] == "failed"
    # 季任务 blocked（原本会投影成 paused）也不能盖住集级 failed
    assert episode_brief(_ep(status="failed", text_status="draft"), _ctx())["text_state"] == "failed"


def test_text_state_ready_still_ready_for_non_failed():
    ep = _ep(status="scripted", text_status="scripted", error=None)
    assert episode_brief(ep, _ctx(season_status="blocked"))["text_state"] == "ready"


# --------------------------------------------------------------------------- #
# 3) 理由：首跑不强制，重跑强制
# --------------------------------------------------------------------------- #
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
        calls.append({"stage": stage, "episode_id": episode_id,
                      "authorization": kw.get("authorization")})
        return {"task_id": "task_w355", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    return calls


async def _seed(*, status="draft", error=None, outline=True, text_status="draft"):
    async with get_session_factory()() as s:
        project, _ = await create_drama_project(
            s, owner_user_id=1, title="W355测试", episodes_target=1,
            duration_target_sec=90,
        )
        await s.commit()
        if outline:
            project.outline_json = '{"synopsis": "测试大纲"}'
            await s.commit()
        from backend.app.db.models import DramaEpisode
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
        ep.status = status
        ep.text_status = text_status
        ep.error = error
        await s.commit()
        return project.id, ep.id


@pytest.mark.asyncio
async def test_first_run_stage_does_not_require_reason(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed(status="draft", text_status="draft")
    async with _client(admin_token) as c:
        # 首跑剧本：不带任何理由 → 202
        r = await c.post(f"/api/drama/projects/{pid}/stage/script",
                         json={"episode_id": ep_id})
        assert r.status_code == 202, r.text
    assert fake_queue and fake_queue[0]["authorization"] is None


def test_stage_is_paid_rerun_table_matches_frontend():
    """W355：与前端 stageIsPaidRerun 同一口径（reached > stage index / failed / compose 除外）。"""
    from backend.app.api.drama_routes import _stage_is_paid_rerun

    def ep(status):
        return SimpleNamespace(status=status)

    # 首跑：draft + script / scripted + assets / assets_ready + shots … 都不算重跑
    assert _stage_is_paid_rerun(ep("draft"), "script") is False
    assert _stage_is_paid_rerun(ep("scripted"), "assets") is False
    assert _stage_is_paid_rerun(ep("assets_ready"), "shots") is False
    assert _stage_is_paid_rerun(ep("shots_ready"), "tts") is False
    assert _stage_is_paid_rerun(ep("voiced"), "video") is False
    # 已有产物再提交：reached > index → 算重跑
    assert _stage_is_paid_rerun(ep("scripted"), "script") is True
    assert _stage_is_paid_rerun(ep("assets_ready"), "assets") is True
    assert _stage_is_paid_rerun(ep("voiced"), "shots") is True
    # 失败集重跑失败阶段 = 付费重跑
    assert _stage_is_paid_rerun(ep("failed"), "script") is True
    # compose（本地 ffmpeg）与项目级阶段不要求理由
    assert _stage_is_paid_rerun(ep("video_ready"), "compose") is False
    assert _stage_is_paid_rerun(ep("draft"), "outline") is False


@pytest.mark.asyncio
async def test_failed_episode_retry_still_requires_reason(
    _isolate_data_dir, admin_token, fake_queue,
):
    """失败重跑属于付费重跑（与前端一致）：没理由 422，且不写库、不复位状态。"""
    pid, ep_id = await _seed(status="failed", error="剧本失败", text_status="draft")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/script",
                         json={"episode_id": ep_id})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "AUTHORIZATION_CODE_REQUIRED"
    async with get_session_factory()() as s:
        from backend.app.db.models import DramaEpisode
        ep = await s.get(DramaEpisode, ep_id)
        assert ep.status == "failed" and (ep.error or "").strip()
        rows = (await s.execute(select(DramaAuthorization))).scalars().all()
        assert rows == []


@pytest.mark.asyncio
async def test_compose_and_project_stage_do_not_require_reason(
    _isolate_data_dir, admin_token, fake_queue,
):
    pid, ep_id = await _seed(status="voiced", text_status="scripted")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/compose",
                         json={"episode_id": ep_id})
        assert r.status_code == 202, r.text
    # 项目级 volumes：首跑不需要理由（前端 stageIsPaidRerun 对项目级返回 false）
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/volumes", json={})
        assert r.status_code == 202, r.text
    assert all(call["authorization"] is None for call in fake_queue)

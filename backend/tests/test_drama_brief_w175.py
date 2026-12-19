"""W175：episode_brief 契约 §4 字段、qa_report 缺失不标 composed、G2/G5 接入。

覆盖：
1. `episode_brief` 七个派生字段的投影（含空上下文 null，不猜）；
2. 路由把上下文接进去（列表/详情都带新字段）；
3. compose 阶段：报告写失败 → 不标 composed，产物保留，任务进度留痕；
4. `qa_report_state` 只认 sidecar + 库中 report_id 一致；
5. `build_qa_report` 接上 G2/G5（只 L1 观测、不阻断）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
    DramaVolume,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import (
    EpisodeBriefContext,
    episode_brief,
    pipeline,
    postcheck,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _ep(**kw):
    base = dict(
        id="ep_1", drama_id="d_1", idx=1, title="第 1 集", status="scripted",
        text_status="scripted", video_status="pending", volume_id=None,
    )
    base.update(kw)
    return DramaEpisode(
        created_at=_now(), updated_at=_now(), **base,
    )


def _cursor(**kw):
    base = {
        "schema_version": "season-text/v1", "kind": "season_text",
        "phase": "script", "volume_index": 1, "episode_id": None,
        "completed_episodes": [], "failed": None,
        "updated_at": "2026-12-15T02:20:00Z",
    }
    base.update(kw)
    return base


def _ctx(**kw):
    ctx = EpisodeBriefContext(season_task_id="drama_task_season", volume_seq={"v1": 1})
    for key, val in kw.items():
        setattr(ctx, key, val)
    return ctx


# --------------------------------------------------------------------- 字段 --

def test_brief_without_context_returns_nulls_but_keeps_old_fields():
    ep = _ep()
    brief = episode_brief(ep)
    assert brief["id"] == "ep_1" and brief["idx"] == 1
    assert brief["episode_number"] == 1, "集序号必须显式给出（不让前端猜主键）"
    assert brief["status"] == "scripted"
    assert brief["text_status"] == "scripted"
    assert brief["media_status"] == "draft"
    # text_state 由 text_status 可确定（不是猜）；媒体/游标类取不到一律 null
    assert brief["text_state"] == "ready"
    assert brief["media_state"] == "not_started"
    assert brief["current_stage"] is None
    assert brief["stalled_at_episode"] is None
    assert brief["failure"] is None
    assert brief["cursor"] is None
    assert brief["comparable_ratio"] is None


@pytest.mark.parametrize(
    ("text_status", "season_status", "cursor_kw", "want"),
    [
        ("draft", None, {}, "not_started"),
        ("scripted", None, {}, "ready"),
        ("confirmed", None, {}, "ready"),
        ("degraded", None, {}, "degraded"),
        ("draft", "running", {"episode_id": "ep_1"}, "running"),
        ("outline_ready", "running", {"episode_id": "ep_9"}, "queued"),
        ("draft", "queued", {"phase": "outline", "episode_id": None}, "queued"),
        # 已成功的 season_text 里仍是 draft 的集 = 没被纳入编排，不是 queued
        ("draft", "success", {}, "not_started"),
        ("draft", "cancelled", {}, "not_started"),
        ("draft", "blocked", {"episode_id": "ep_1"}, "paused"),
        (
            "draft", "failed",
            {"episode_id": "ep_1",
             "failed": {"episode_id": "ep_1", "phase": "script",
                        "reason": "mock_llm_timeout", "since": "2026-12-15T02:10:00Z"}},
            "failed",
        ),
        (
            "draft", "failed",
            {"phase": "outline", "volume_index": None,
             "failed": {"episode_id": None, "phase": "outline",
                        "reason": "llm_down", "since": "2026-12-15T02:10:00Z"}},
            "paused",
        ),
    ],
)
def test_text_state_projection(text_status, season_status, cursor_kw, want):
    ep = _ep(text_status=text_status)
    ctx = _ctx(season_status=season_status, season_cursor=_cursor(**cursor_kw))
    assert episode_brief(ep, ctx)["text_state"] == want


@pytest.mark.parametrize(
    ("status", "extra", "want"),
    [
        ("draft", {}, "not_started"),
        ("assets_ready", {}, "partial"),
        ("shots_ready", {}, "partial"),
        ("voiced", {}, "partial"),
        ("video_ready", {}, "ready"),
        ("composed", {}, "composed"),
        ("exported", {}, "composed"),
        ("draft", {"media_stage": {"ep_1": "shots"}}, "shots_running"),
        ("draft", {"media_stage": {"ep_1": "video"}}, "video_running"),
        ("draft", {"media_stage": {"ep_1": "assets"}}, "assets_running"),
        ("draft", {"project_status": "blocked"}, "blocked"),
        ("video_ready", {"qa_blocking": True}, "blocked"),
    ],
)
def test_media_state_projection(status, extra, want):
    ep = _ep(status=status)
    kwargs = {k: v for k, v in extra.items() if k != "qa_blocking"}
    ctx = _ctx(**kwargs)
    if extra.get("qa_blocking"):
        ctx.qa_report[ep.id] = {"overall": {"blocking": True, "comparable_ratio": None}}
    assert episode_brief(ep, ctx)["media_state"] == want


def test_media_state_failed_from_shot_video_status():
    ep = _ep(status="video_ready", video_status="dialogue_failed")
    assert episode_brief(ep, _ctx())["media_state"] == "failed"


def test_current_stage_covers_episode_by_phase_and_volume():
    ep = _ep(id="ep_7", idx=7, volume_id="v1", text_status="outline_ready")
    # 卷级游标只覆盖同卷的集
    ctx = _ctx(season_status="running", season_cursor=_cursor(
        phase="episode_outline", volume_index=1, episode_id=None))
    assert episode_brief(ep, ctx)["current_stage"] == "episode_outline"
    # 卷号不符 → 不是当前单元（但仍是排队中）
    ctx2 = _ctx(season_status="running", season_cursor=_cursor(
        phase="episode_outline", volume_index=2, episode_id=None))
    assert episode_brief(ep, ctx2)["current_stage"] is None
    # script 游标只认 episode_id
    ctx3 = _ctx(season_status="running", season_cursor=_cursor(
        phase="script", episode_id="ep_7"))
    assert episode_brief(ep, ctx3)["current_stage"] == "script"
    # 不能从 task.stage=season_text 推出 script：游标 phase=outline 时无当前单元
    ctx4 = _ctx(season_status="running", season_cursor=_cursor(
        phase="outline", volume_index=None, episode_id=None))
    assert episode_brief(ep, ctx4)["current_stage"] is None
    # 媒体任务也能给当前阶段
    ctx5 = _ctx(media_stage={"ep_7": "compose"})
    assert episode_brief(ep, ctx5)["current_stage"] == "compose"


def test_failure_cursor_and_stalled_episode():
    failed = {"episode_id": "ep_2", "phase": "script", "reason": "mock_llm_timeout",
              "since": "2026-12-15T02:10:00Z"}
    # W364：季级游标只在「任务 blocked + 游标点的就是这一集 + 该集还没出文本」时生效，
    # 所以这里把被点名的集做成未完成态（status/text_status=draft）。
    ctx = _ctx(season_status="blocked", season_cursor=_cursor(
        phase="script", episode_id="ep_2", failed=failed))
    brief = episode_brief(_ep(id="ep_2", status="draft", text_status="draft"), ctx)
    assert brief["stalled_at_episode"] == "ep_2"
    assert brief["failure"] == {"phase": "script", "reason": "mock_llm_timeout",
                                "since": "2026-12-15T02:10:00Z"}
    assert brief["cursor"] == {"phase": "script", "volume_index": 1,
                               "episode_id": "ep_2", "task_id": "drama_task_season",
                               "updated_at": "2026-12-15T02:20:00Z"}


def test_cursor_null_when_ready():
    ctx = _ctx(season_status="success", season_cursor=_cursor(
        phase="shots", volume_index=None, episode_id=None))
    brief = episode_brief(_ep(), ctx)
    assert brief["cursor"] is None
    assert brief["failure"] is None
    assert brief["stalled_at_episode"] is None


def test_comparable_ratio_only_from_current_report():
    ctx = _ctx()
    ctx.qa_report["ep_1"] = {"overall": {"blocking": False, "comparable_ratio": 0.8}}
    assert episode_brief(_ep(), ctx)["comparable_ratio"] == 0.8
    ctx.qa_report["ep_1"] = {"overall": {"blocking": False, "comparable_ratio": None}}
    assert episode_brief(_ep(), ctx)["comparable_ratio"] is None, "无分母不得写 0"


# ----------------------------------------------------------------- 路由接线 --

def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _seed_project(db_session):
    project = DramaProject(
        id="d_brief", owner_user_id=1, title="Brief 项目", style="2D国漫厚涂",
        episodes_target=2, duration_target_sec=30, aspect_ratio="9:16",
        status="draft", created_at=_now(), updated_at=_now(),
    )
    vol = DramaVolume(id="v_brief_1", drama_id="d_brief", seq=1, title="第 1 卷",
                      status="draft", created_at=_now(), updated_at=_now())
    ep1 = DramaEpisode(
        id="ep_brief1", drama_id="d_brief", volume_id=vol.id, idx=1, title="第 1 集",
        status="video_ready", text_status="scripted", video_status="ready",
        compose_key="drama/d_brief/compose/ep_brief1_full.mp4",
        created_at=_now(), updated_at=_now(),
    )
    ep2 = DramaEpisode(
        id="ep_brief2", drama_id="d_brief", volume_id=vol.id, idx=2, title="第 2 集",
        status="draft", text_status="draft",
        created_at=_now(), updated_at=_now(),
    )
    db_session.add_all([project, vol, ep1, ep2])
    await db_session.commit()
    return project, ep1, ep2


@pytest.mark.asyncio
async def test_api_episode_brief_exposes_contract_fields(
    _isolate_data_dir, db_session, admin_token,
):
    project, ep1, ep2 = await _seed_project(db_session)
    cursor = _cursor(phase="script", episode_id="ep_brief2")
    season = DramaGenerationTask(
        id="drama_task_season1", drama_id=project.id, episode_id=None,
        stage="season_text", status="running",
        progress_json=json.dumps({"season_text": cursor}),
        created_at=_now(), updated_at=_now(),
    )
    compose_task = DramaGenerationTask(
        id="drama_task_compose1", drama_id=project.id, episode_id=ep1.id,
        stage="compose", status="success",
        progress_json=json.dumps({"qa_report": {
            "report_id": "qa_x", "episode_id": ep1.id,
            "compose_key": ep1.compose_key,
            "overall": {"blocking": False, "comparable_ratio": 0.75},
        }}),
        created_at=_now(), updated_at=_now(),
    )
    db_session.add_all([season, compose_task])
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/projects/{project.id}")
        assert r.status_code == 200, r.text
        items = {e["id"]: e for e in r.json()["episodes"]}
        assert items["ep_brief1"]["text_state"] == "ready"
        assert items["ep_brief1"]["comparable_ratio"] == 0.75
        assert items["ep_brief1"]["episode_number"] == 1
        assert items["ep_brief2"]["text_state"] == "running"
        assert items["ep_brief2"]["current_stage"] == "script"
        assert items["ep_brief2"]["cursor"]["task_id"] == "drama_task_season1"

        r2 = await c.get(f"/api/drama/projects/{project.id}/episodes")
        assert r2.status_code == 200, r2.text
        items2 = {e["id"]: e for e in r2.json()["items"]}
        assert items2["ep_brief2"]["text_state"] == "running"
        assert items2["ep_brief1"]["comparable_ratio"] == 0.75


# --------------------------------------------------- 报告缺失不得标 composed --

@pytest.mark.asyncio
async def test_qa_report_state_requires_sidecar_and_db(
    _isolate_data_dir, db_session, tmp_path,
):
    _, ep1, _ = await _seed_project(db_session)
    out = tmp_path / "ep_brief1_full.mp4"
    out.write_bytes(b"x")
    report = {
        "report_id": "qa_match", "episode_id": ep1.id,
        "compose_key": "drama/d_brief/compose/ep_brief1_full.mp4",
        "overall": {"blocking": False, "comparable_ratio": None},
    }
    # 只有 sidecar，库里没有 → 报告写失败
    postcheck.write_qa_report(out, report)
    state = await postcheck.qa_report_state(
        ep1.id, compose_key=report["compose_key"], video=out)
    assert state["ok"] is False and state["reason"] == "db_report_missing"

    # 库里也写进去 → 一致
    task = DramaGenerationTask(
        id="drama_task_qa_match", drama_id=ep1.drama_id, episode_id=ep1.id,
        stage="compose", status="running",
        progress_json=json.dumps({"qa_report": report}),
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    await db_session.commit()
    state = await postcheck.qa_report_state(
        ep1.id, compose_key=report["compose_key"], video=out)
    assert state["ok"] is True and state["report_id"] == "qa_match"

    # compose_key 变了（旧报告）→ 不算本次报告
    state = await postcheck.qa_report_state(
        ep1.id, compose_key="drama/d_brief/compose/newer_full.mp4", video=out)
    assert state["ok"] is False and state["reason"] == "compose_key_mismatch"

    # sidecar 缺失 → 直接失败
    out2 = tmp_path / "ep_brief1_full2.mp4"
    out2.write_bytes(b"x")
    state = await postcheck.qa_report_state(
        ep1.id, compose_key=report["compose_key"], video=out2)
    assert state["ok"] is False and state["reason"] == "sidecar_missing"


@pytest.mark.asyncio
async def test_compose_stage_keeps_status_when_report_missing(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    _, ep1, _ = await _seed_project(db_session)
    out = tmp_path / "ep_brief1_full.mp4"
    out.write_bytes(b"x")
    task = DramaGenerationTask(
        id="drama_task_compose_missing", drama_id=ep1.drama_id, episode_id=ep1.id,
        stage="compose", status="running", progress_json="{}",
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    await db_session.commit()

    async def _fake_compose(*_a, **_kw):
        return str(out)

    monkeypatch.setattr(pipeline.compose_mod, "compose_video_mp4", _fake_compose)
    monkeypatch.setattr(pipeline.compose_mod, "compose_storyboard_mp4", _fake_compose)

    async def _missing(*_a, **_kw):
        return {"ok": False, "report_id": "qa_x", "reason": "db_report_missing"}

    monkeypatch.setattr(pipeline.postcheck, "qa_report_state", _missing)
    await pipeline.run_stage(task.id, ep1.drama_id, ep1.id, "compose", None)

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, ep1.id)
        row = await s.get(DramaGenerationTask, task.id)
    assert ep.status == "video_ready", "报告写失败不得标 composed（契约 §3.4）"
    assert "qa_report_missing" in (ep.error or "")
    progress = json.loads(row.progress_json)
    assert progress["qa_report_missing"] is True
    assert progress["output"] == str(out), "产物路径仍要记录"


@pytest.mark.asyncio
async def test_compose_stage_marks_composed_when_report_ok(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    _, ep1, _ = await _seed_project(db_session)
    out = tmp_path / "ep_brief1_full.mp4"
    out.write_bytes(b"x")
    task = DramaGenerationTask(
        id="drama_task_compose_ok", drama_id=ep1.drama_id, episode_id=ep1.id,
        stage="compose", status="running", progress_json="{}",
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    await db_session.commit()

    async def _fake_compose(*_a, **_kw):
        return str(out)

    async def _ok(*_a, **_kw):
        return {"ok": True, "report_id": "qa_ok", "reason": None}

    monkeypatch.setattr(pipeline.compose_mod, "compose_video_mp4", _fake_compose)
    monkeypatch.setattr(pipeline.compose_mod, "compose_storyboard_mp4", _fake_compose)
    monkeypatch.setattr(pipeline.postcheck, "qa_report_state", _ok)
    await pipeline.run_stage(task.id, ep1.drama_id, ep1.id, "compose", None)

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, ep1.id)
        row = await s.get(DramaGenerationTask, task.id)
    assert ep.status == "composed"
    progress = json.loads(row.progress_json)
    assert progress["qa_report_missing"] is False
    assert progress["qa_report_id"] == "qa_ok"


# ---------------------------------------------------------------- G2 + G5 --

def _clean_probe(**kw):
    base = {
        "video_seconds": 18.04, "audio_seconds": 18.00, "has_audio": True,
        "video_codec": "h264", "audio_codec": "aac",
        "width": 720, "height": 1280, "bit_rate": "1800000",
    }
    base.update(kw)
    return base


def test_build_qa_report_includes_g2_and_g5(monkeypatch):
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        line_texts=["老人家，您别拦我"],
        scene_descs=["水獭探头问明天狐妖渡劫接不接。"],
        shot_segments={1: [{"text": "老人家，您别拦我", "start_ms": 0,
                            "end_ms": 1000}]},
        g5=True,
        frame_stats={"nb_read_frames": 433, "duration_seconds": 18.04,
                     "r_frame_rate": "24/1"},
        freeze_spans=[],
    )
    ids = [g["id"] for g in report["gates"]]
    assert ids == ["G2", "G3", "G5"], ids
    g2 = next(g for g in report["gates"] if g["id"] == "G2")
    assert g2["level"] == "ok", g2
    g5 = next(g for g in report["gates"] if g["id"] == "G5")
    assert g5["level"] == "ok"
    # W304：overall 变为 {status, missing_items}
    assert report["overall"]["status"] == "pass"
    assert report["overall"]["missing_items"] == []


def test_g2_warn_and_g5_unknown_never_block(monkeypatch):
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    # 把 scene_desc 念出来 → G2 warn
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        line_texts=["老人家，您别拦我"],
        scene_descs=["水獭探头问明天狐妖渡劫接不接。"],
        shot_segments={1: [{"text": "水獭探头问明天狐妖渡劫接不接", "start_ms": 0,
                            "end_ms": 1000}]},
        g5=True,
        frame_stats=None,
        freeze_spans=None,
        g5_error="freezedetect_failed",
    )
    g2 = next(g for g in report["gates"] if g["id"] == "G2")
    g5 = next(g for g in report["gates"] if g["id"] == "G5")
    assert g2["level"] == "warn"
    assert g5["level"] == "unknown"
    # W304：G2/G5 只 L1 观测，绝不 blocked；G5 unknown → status=unknown
    assert report["overall"]["status"] == "unknown"


def test_qa_line_inputs_from_shots():
    from backend.app.services.drama import compose as compose_mod

    shot = _ep()  # 仅用于占位，下面直接构造带 lines_json 的伪对象
    shot.lines_json = json.dumps([{"text": "老人家，您别拦我", "speaker_asset_id": 3},
                                  {"text": "  ", "speaker_asset_id": 0}])
    shot.scene_desc = "金殿复试。"
    assert compose_mod._qa_line_texts([shot]) == ["老人家，您别拦我"]
    assert compose_mod._qa_scene_descs([shot]) == ["金殿复试。"]

def test_detect_freezes_closes_tail_span(monkeypatch):
    """末尾未闭合静帧段（冻到文件结尾）必须按视频时长补齐，否则整片冻住会误判 ok。"""
    class _Proc:
        returncode = 0
        stderr = "[freezedetect @ 0x1] lavfi.freeze_start: 0.5\n"

    monkeypatch.setattr(postcheck.subprocess, "run", lambda *_a, **_kw: _Proc())
    spans, err = postcheck.detect_freezes("/tmp/x.mp4", duration_seconds=3.0)
    assert err is None
    assert spans == [{"start_s": 0.5, "end_s": 3.0, "duration_s": 2.5}]

    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    report = postcheck.build_qa_report(
        video="/tmp/x.mp4", episode_id="ep1", compose_key=None, g5=True,
        frame_stats={"nb_read_frames": 72, "duration_seconds": 3.0,
                     "r_frame_rate": "24/1"},
        freeze_spans=spans,
    )
    g5 = next(g for g in report["gates"] if g["id"] == "G5")
    assert g5["level"] == "warn"
    assert report["overall"]["status"] == "pass", "G5 只观测（L1），不阻断"


def test_report_gates_are_contract_clean(monkeypatch):
    """契约 §3.2：gates 只含契约键（不写 `applicable`）；G1 低可比要留在报告里。"""
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    cues = [{"shot_id": 1, "text": "你还好吗", "start_ms": 0}]
    segments = {1: []}  # 有口播 cue 但 ASR 无可比段 → G1 unknown / low_comparability
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        cues=cues, shot_segments=segments, shot_bases={1: 0},
        line_texts=["你还好吗"], scene_descs=["深夜便利店。"],
    )
    ids = [g["id"] for g in report["gates"]]
    assert ids == ["G1", "G2", "G3"], ids
    for gate in report["gates"]:
        assert set(gate) == {"id", "level", "metric", "threshold", "measured",
                             "evidence_path", "error_kind"}
    g1 = next(g for g in report["gates"] if g["id"] == "G1")
    assert g1["level"] == "unknown" and g1["error_kind"] == "low_comparability"
    assert report["overall"]["status"] == "unknown", "G1 低可比只记 unknown，不 blocked"


def test_report_drops_g1_when_no_eligible_cue(monkeypatch):
    """确认无口播（无 eligible cue）→ 不纳入 G1（plan-v2），全片其它闸门照常。"""
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        cues=[], shot_segments={1: []}, shot_bases={1: 0},
    )
    assert "G1" not in [g["id"] for g in report["gates"]]
    assert report["comparable_ratio"] is None, "无 eligible cue 必须是 null，不得写 0"
    assert report["overall"]["status"] == "pass"

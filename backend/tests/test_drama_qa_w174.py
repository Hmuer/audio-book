"""W174-B：qa_report（G1+G3）、下载闸门、只读接口。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import pipeline, postcheck


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _clean_probe(**kw):
    base = {
        "video_seconds": 18.04, "audio_seconds": 18.00, "has_audio": True,
        "video_codec": "h264", "audio_codec": "aac",
        "width": 720, "height": 1280, "bit_rate": "1800000",
    }
    base.update(kw)
    return base


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _seed(db_session, *, compose_key: str | None = None) -> DramaEpisode:
    project = DramaProject(
        id="d_qa", owner_user_id=1, title="QA 项目", style="2D国漫厚涂",
        episodes_target=1, duration_target_sec=30, aspect_ratio="9:16",
        status="draft", created_at=_now(), updated_at=_now(),
    )
    ep = DramaEpisode(
        id="ep_qa", drama_id="d_qa", idx=1, title="第 1 集", status="video_ready",
        text_status="scripted", video_status="ready", compose_key=compose_key,
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(project)
    db_session.add(ep)
    await db_session.commit()
    return ep


@pytest.mark.asyncio
async def test_build_qa_report_g3_ok_block_and_unknown(monkeypatch):
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
    )
    assert report["schema_version"] == "drama-qa/v1"
    assert report["report_id"].startswith("qa_")
    g3 = next(g for g in report["gates"] if g["id"] == "G3")
    assert g3["level"] == "ok"
    assert g3["metric"] == "av_duration_delta_seconds"
    # W304：overall = {status, missing_items}；comparable_ratio 在顶层
    assert report["overall"]["status"] == "pass"
    assert report["overall"]["missing_items"] == []
    assert report["comparable_ratio"] is None

    monkeypatch.setattr(postcheck, "probe_av_spec",
                        lambda _p: _clean_probe(video_seconds=20.0, audio_seconds=18.0))
    blocked = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
    )
    assert blocked["overall"]["status"] == "blocked"

    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: None)
    unknown = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
    )
    g3 = next(g for g in unknown["gates"] if g["id"] == "G3")
    assert g3["level"] == "unknown"
    assert g3["error_kind"]
    # G3 unknown 按契约写死 blocking → W304 的三态里是 blocked
    assert unknown["overall"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_g1_warn_never_blocks(monkeypatch):
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: _clean_probe())
    cues = [{"shot_id": 1, "text": "老人家，您别拦我", "start_ms": 0}]
    segments = {1: [{"text": "老人家，您别拦我", "start_ms": 2000, "end_ms": 3000}]}
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        cues=cues, shot_segments=segments, shot_bases={1: 0},
    )
    g1 = next(g for g in report["gates"] if g["id"] == "G1")
    assert g1["level"] in ("warn", "unknown")
    assert report["overall"]["status"] in ("pass", "unknown"), "P0 的 G1 只 L1，绝不 block"


@pytest.mark.asyncio
async def test_write_sidecar_and_attach_to_compose_task(
    _isolate_data_dir, db_session, tmp_path,
):
    ep = await _seed(db_session)
    task = DramaGenerationTask(
        id="drama_task_qa", drama_id=ep.drama_id, episode_id=ep.id,
        stage="compose", status="running", progress_json=json.dumps({"step": "ffmpeg"}),
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    await db_session.commit()

    video = tmp_path / "ep_qa_full.mp4"
    video.write_bytes(b"not-a-real-video")
    report = {
        "schema_version": "drama-qa/v1", "report_id": "qa_test", "episode_id": ep.id,
        "created_at": "2026-12-15T00:00:00Z",
        "compose_key": "drama/d_qa/compose/ep_qa_full.mp4",
        "media_sha256": None, "comparable_ratio": None,
        "gates": [], "overall": {"blocking": False, "unknown": False,
                                 "comparable_ratio": None},
    }
    sidecar = postcheck.write_qa_report(video, report)
    assert sidecar.name == "ep_qa_full.qa.json"
    assert json.loads(sidecar.read_text())["report_id"] == "qa_test"

    task_id = await postcheck.attach_qa_report(ep.id, report)
    assert task_id == "drama_task_qa"
    async with get_session_factory()() as s:
        row = await s.get(DramaGenerationTask, task_id)
        progress = json.loads(row.progress_json)
    assert progress["qa_report"]["report_id"] == "qa_test"
    assert progress["step"] == "ffmpeg", "合并不得清掉已有进度键"

    # 通用 _progress 是覆写；compose 最终摘要必须用合并版保留 qa_report
    await pipeline._progress_merge(task_id, "compose", {"step": "ffmpeg", "output": "x"})
    async with get_session_factory()() as s:
        row = await s.get(DramaGenerationTask, task_id)
        progress = json.loads(row.progress_json)
    assert progress["qa_report"]["report_id"] == "qa_test"
    assert progress["output"] == "x"


@pytest.mark.asyncio
async def test_download_gate_only_blocks_current_blocking_report(
    _isolate_data_dir, db_session, admin_token,
):
    from backend.tests.media_fixtures import seed_ready_episode, write_local_compose

    ep = await _seed(db_session, compose_key=None)
    # W304：完整版下载要求分镜/每镜视频/成片/字幕都可核验
    await seed_ready_episode(db_session, drama_id="d_qa", ep_id=ep.id, count=1,
                             images=True, videos=True, dialogue=False)
    write_local_compose("d_qa", ep.id, "full")
    key = f"drama/d_qa/compose/ep{ep.id[:8]}_full.mp4"
    async with get_session_factory()() as s:
        row = await s.get(DramaEpisode, ep.id)
        row.compose_key = key
        await s.commit()
    report = {
        "schema_version": "drama-qa/v1", "report_id": "qa_block", "episode_id": ep.id,
        "created_at": "2026-12-15T00:00:00Z",
        "compose_key": key, "media_sha256": None, "comparable_ratio": None,
        "gates": [{"id": "G3", "level": "block", "metric": "av_duration_delta_seconds",
                   "measured": {"reasons": ["av_delta_block"]},
                   "error_kind": None, "threshold": {}, "evidence_path": "x"}],
        "overall": {"status": "blocked", "missing_items": []},
    }
    task = DramaGenerationTask(
        id="drama_task_qa2", drama_id=ep.drama_id, episode_id=ep.id,
        stage="compose", status="success",
        progress_json=json.dumps({"qa_report": report}),
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(task)
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/episodes/{ep.id}/download-ticket",
                         params={"variant": "full"})
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "DRAMA_QA_BLOCKED"
        assert detail["status"] == "blocked"
        assert any(x["kind"] == "qa_report" and x["state"] == "defective"
                   for x in detail["items"])

        # 只读接口：当前报告存在
        r2 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r2.status_code == 200
        assert r2.json()["status"] == "ok"
        assert r2.json()["report"]["report_id"] == "qa_block"

        # 换成新 compose_key：旧阻断报告不得误拦新成片；本集在切点前创建，
        # 无报告按 legacy「历史未检」放行（切点后的新片才会判 incomplete）。
        # 切点用固定日期（LEGACY_CUTOFF=2026-12-18），所以这里必须显式把 created_at
        # 固定到切点之前——不能指望"测试运行当天恰好还没过切点"（2026-12-18 起该假设失效）。
        async with get_session_factory()() as s:
            row = await s.get(DramaEpisode, ep.id)
            row.compose_key = f"drama/d_qa/compose/ep{ep.id[:8]}_full_v2.mp4"
            row.created_at = datetime(2026, 12, 10, tzinfo=UTC)
            await s.commit()
        r3 = await c.post(f"/api/drama/episodes/{ep.id}/download-ticket",
                          params={"variant": "full"})
        assert r3.status_code == 200, r3.text
        r4 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r4.status_code == 200 and r4.json()["status"] == "missing"


@pytest.mark.asyncio
async def test_download_without_report_new_episode_is_incomplete(
    _isolate_data_dir, db_session, admin_token, monkeypatch,
):
    """W304：新片没有 qa_report → incomplete；历史未检只适用于切点前的旧片。"""
    from backend.tests.media_fixtures import seed_ready_episode, write_local_compose

    ep = await _seed(db_session, compose_key=None)
    await seed_ready_episode(db_session, drama_id="d_qa", ep_id=ep.id, count=1,
                             images=True, videos=True, dialogue=False)
    write_local_compose("d_qa", ep.id, "full")
    # 切点之后的新片：没有 qa_report 必须判 incomplete（切点前旧片才走 legacy）。
    # 当前时钟还在 2026-12-17，把切点前移到 2026-12-17 00:00 让本用例确定性地落在「切点后」。
    from backend.app.services.drama import completeness as _completeness
    from datetime import datetime as _dt

    monkeypatch.setattr(_completeness, "LEGACY_CUTOFF", _dt(2026, 12, 17, tzinfo=UTC))
    async with get_session_factory()() as s:
        row = await s.get(DramaEpisode, ep.id)
        row.created_at = datetime(2026, 12, 19)
        row.updated_at = datetime(2026, 12, 19)
        await s.commit()
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/episodes/{ep.id}/download-ticket",
                         params={"variant": "full"})
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "DRAMA_QA_INCOMPLETE"
        r2 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r2.status_code == 200 and r2.json()["status"] == "missing"

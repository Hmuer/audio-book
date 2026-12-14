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
    assert report["overall"]["blocking"] is False
    assert report["comparable_ratio"] is None

    monkeypatch.setattr(postcheck, "probe_av_spec",
                        lambda _p: _clean_probe(video_seconds=20.0, audio_seconds=18.0))
    blocked = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
    )
    assert blocked["overall"]["blocking"] is True

    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: None)
    unknown = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
    )
    g3 = next(g for g in unknown["gates"] if g["id"] == "G3")
    assert g3["level"] == "unknown"
    assert g3["error_kind"]
    assert unknown["overall"]["blocking"] is True, "G3 unknown 契约写死 blocking"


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
    assert report["overall"]["blocking"] is False, "P0 的 G1 只 L1，绝不 block"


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
    key = "drama/d_qa/compose/ep_qa_full.mp4"
    ep = await _seed(db_session, compose_key=key)
    report = {
        "schema_version": "drama-qa/v1", "report_id": "qa_block", "episode_id": ep.id,
        "created_at": "2026-12-15T00:00:00Z",
        "compose_key": key, "media_sha256": None, "comparable_ratio": None,
        "gates": [{"id": "G3", "level": "block", "metric": "av_duration_delta_seconds",
                   "measured": {"reasons": ["av_delta_block"]},
                   "error_kind": None, "threshold": {}, "evidence_path": "x"}],
        "overall": {"blocking": True, "unknown": False, "comparable_ratio": None},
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
        assert detail["report_id"] == "qa_block"
        assert "av_delta_block" in detail["message"]

        # 只读接口：当前报告存在
        r2 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r2.status_code == 200
        assert r2.json()["status"] == "ok"
        assert r2.json()["report"]["report_id"] == "qa_block"

        # 换成新 compose_key：旧阻断报告不得误拦新成片
        async with get_session_factory()() as s:
            row = await s.get(DramaEpisode, ep.id)
            row.compose_key = "drama/d_qa/compose/newer_full.mp4"
            await s.commit()
        r3 = await c.post(f"/api/drama/episodes/{ep.id}/download-ticket",
                          params={"variant": "full"})
        assert r3.status_code == 200, r3.text
        r4 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r4.status_code == 200 and r4.json()["status"] == "missing"


@pytest.mark.asyncio
async def test_download_without_report_passes(_isolate_data_dir, db_session, admin_token):
    ep = await _seed(db_session, compose_key=None)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/episodes/{ep.id}/download-ticket",
                         params={"variant": "full"})
        assert r.status_code == 200, "历史无报告必须放行（旧片不追溯）"
        r2 = await c.get(f"/api/drama/episodes/{ep.id}/qa-report")
        assert r2.status_code == 200 and r2.json()["status"] == "missing"
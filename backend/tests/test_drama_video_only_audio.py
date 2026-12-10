"""W95：成片只用视频自带对白（video_only 默认）+ TTS 阶段开关。"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.core.mp3_util import make_silent_mp3


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _touch(path: Path, data: bytes = b"x") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


def _install_ffmpeg(monkeypatch, calls, *, probe=None):
    from backend.app.services.drama import compose as compose_mod

    monkeypatch.setattr(compose_mod, "archive_in_background", lambda *a, **k: None)

    def fake_run(args, cwd):
        calls.append((list(args), str(cwd)))
        out = Path(args[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"FAKE")

    monkeypatch.setattr(compose_mod, "_run_ffmpeg", fake_run)
    if probe is not None:
        monkeypatch.setattr(compose_mod, "_ffprobe_media", probe)
    return compose_mod


async def _seed_episode(db_session, specs, *, status="shots_ready"):
    from backend.app.db.models import DramaEpisode, DramaShot

    db_session.add(DramaEpisode(id="ep12345678", drama_id="d1", idx=1, status=status))
    await db_session.commit()
    for i, spec in enumerate(specs):
        shot = DramaShot(
            drama_id="d1", episode_id="ep12345678", idx=i + 1, scene_desc="x",
            duration_sec=spec.get("dur", 5), lines_json="[]",
        )
        shot.image_path = spec.get("image")
        shot.video_path = spec.get("video")
        shot.audio_path = spec.get("audio")
        shot.audio_status = "ready" if spec.get("audio") else "pending"
        db_session.add(shot)
    await db_session.commit()


# ---------------------------------------------------------------------------
# 默认值 / 开关登记
# ---------------------------------------------------------------------------

def test_audio_mode_defaults_to_video_only(monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama import compose as compose_mod

    assert settings.DRAMA_COMPOSE_AUDIO_MODE == "video_only"
    assert compose_mod._compose_audio_mode() == "video_only"
    # 空值/未知值也按 video_only 处理，不再回落到混 TTS 的 mix
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "")
    assert compose_mod._compose_audio_mode() == "video_only"
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "bogus")
    assert compose_mod._compose_audio_mode() == "video_only"


def test_tts_switch_is_editable_and_off():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["DRAMA_TTS_ENABLED"][0] == "bool"
    assert _EDITABLE_SETTINGS["DRAMA_TTS_ENABLED"][1] == "AI漫剧"
    assert settings.DRAMA_TTS_ENABLED is False


# ---------------------------------------------------------------------------
# video_only：命令行不带 TTS / 不做 ducking，只映射一条音轨
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_video_only_ignores_tts_in_segment_command(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.core.config import settings

    video = tmp_path / "v.mp4"
    tts = tmp_path / "a.mp3"
    _touch(video, b"VIDEO")
    _touch(tts, make_silent_mp3(3000))
    await _seed_episode(db_session, [{"video": str(video), "audio": str(tts), "dur": 5}])
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "video_only")

    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": True, "duration_s": 4.0})
    await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    seg = next(args for args, _ in calls if "-filter_complex" in args)
    joined = " ".join(seg)
    assert "[0:a]" in joined and "[va]" in joined
    assert "[1:a]" not in joined and "amix" not in joined and "sidechaincompress" not in joined
    # 只有一路输入（视频），TTS 文件不参与合成
    assert str(tts) not in joined
    assert joined.count("-map [a]") == 1


@pytest.mark.asyncio
async def test_video_only_audio_check_uses_video_track_not_tts(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, caplog,
):
    """video_only 下音轨检查看视频有没有音轨；TTS 再长也不该报 TTS 超长。"""
    from backend.app.core.config import settings

    video = tmp_path / "v.mp4"
    tts = tmp_path / "a.mp3"
    _touch(video, b"VIDEO")
    _touch(tts, make_silent_mp3(6000))  # 6s > 5s 镜长，旧逻辑会报 overlong
    await _seed_episode(db_session, [{"video": str(video), "audio": str(tts), "dur": 5}])
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "video_only")

    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": False, "duration_s": 4.0})
    with caplog.at_level("INFO", logger="backend.app.services.drama.compose"):
        await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    msgs = [r.getMessage() for r in caplog.records]
    assert any("audio=off" in m and "no_audio" in m for m in msgs), msgs
    assert not any("TTS 长于段长" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 真实 ffmpeg：成片只有一条音轨、时长按镜头规划
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_real_ffmpeg_video_only_keeps_single_audio_track(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe 不可用")

    from backend.app.core.config import settings

    video = tmp_path / "v.mp4"
    tts = tmp_path / "a.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(video)],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "sine=frequency=1000:duration=2", "-c:a", "libmp3lame", str(tts)],
        check=True, capture_output=True,
    )
    # 第二镜模拟 TTS 已 skip（audio_path 为空）：video_only 仍应正常出片
    await _seed_episode(db_session, [
        {"video": str(video), "audio": str(tts), "dur": 3},
        {"video": str(video), "dur": 2},
    ])
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "video_only")

    from backend.app.services.drama import compose as cm
    monkeypatch.setattr(cm, "archive_in_background", lambda *a, **k: None)
    out = await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
         "-of", "json", out],
        check=True, capture_output=True, text=True,
    ).stdout)
    types = [s["codec_type"] for s in probe["streams"]]
    assert types.count("video") == 1
    assert types.count("audio") == 1, types  # TTS 混入会多一条音轨
    dur = float(probe["format"]["duration"])
    assert 4.3 <= dur <= 5.7, dur  # 3s + 2s，按镜头规划时长


# ---------------------------------------------------------------------------
# TTS 阶段开关
# ---------------------------------------------------------------------------

async def _seed_pipeline(db_session, tmp_path):
    from backend.app.db.models import DramaEpisode, DramaGenerationTask, DramaProject, DramaShot

    video = tmp_path / "v.mp4"
    _touch(video, b"VIDEO")
    db_session.add(DramaProject(id="d_tts_sw", owner_user_id=1, title="p",
                                budget_cny=8.0, spent_cny=0.0,
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaEpisode(id="ep_tts_sw", drama_id="d_tts_sw", idx=1,
                                status="shots_ready", created_at=_now(), updated_at=_now()))
    db_session.add(DramaGenerationTask(
        id="task_tts_sw", owner_user_id=1, drama_id="d_tts_sw", episode_id="ep_tts_sw",
        stage="tts", status="running", created_at=_now(), updated_at=_now(),
    ))
    for i in range(2):
        db_session.add(DramaShot(drama_id="d_tts_sw", episode_id="ep_tts_sw", idx=i + 1,
                                 scene_desc="x", duration_sec=5, lines_json="[]",
                                 audio_status="pending"))
    await db_session.commit()


@pytest.mark.asyncio
async def test_tts_disabled_marks_skipped_without_synthesizing(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.core.config import settings
    from backend.app.db.models import DramaEpisode, DramaGenerationTask, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import pipeline as pipeline_mod
    from backend.app.services.drama import tts as tts_mod

    await _seed_pipeline(db_session, tmp_path)
    monkeypatch.setattr(settings, "DRAMA_TTS_ENABLED", False)

    async def _boom(*a, **k):
        raise AssertionError("TTS 关闭时不应调用合成")

    monkeypatch.setattr(tts_mod, "synthesize_shot", _boom)
    await pipeline_mod.run_stage("task_tts_sw", "d_tts_sw", "ep_tts_sw", "tts", 1)

    async with get_session_factory()() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "ep_tts_sw")
        )).scalars().all()
        ep = await s.get(DramaEpisode, "ep_tts_sw")
        task = await s.get(DramaGenerationTask, "task_tts_sw")
    assert [x.audio_status for x in shots] == ["skipped", "skipped"]
    assert ep.status == "voiced"  # 放行 video/compose 阶段
    progress = json.loads(task.progress_json or "{}")
    assert progress.get("tts_disabled") is True and progress.get("skipped") == 2


@pytest.mark.asyncio
async def test_tts_enabled_still_runs_synthesis(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.core.config import settings
    from backend.app.services.drama import pipeline as pipeline_mod
    from backend.app.services.drama import tts as tts_mod

    await _seed_pipeline(db_session, tmp_path)
    monkeypatch.setattr(settings, "DRAMA_TTS_ENABLED", True)
    called: list = []

    async def _fake(drama_id, owner, episode_id, narrator):
        called.append((drama_id, episode_id, narrator))
        return {"ready": 2, "failed": 0, "total": 2}

    monkeypatch.setattr(tts_mod, "generate_episode_tts", _fake)
    await pipeline_mod.run_stage("task_tts_sw", "d_tts_sw", "ep_tts_sw", "tts", 1)
    assert called == [("d_tts_sw", "ep_tts_sw", None)]

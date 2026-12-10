"""W105：字幕时间轴改用 ASR 段落真实对齐（缓存 / 对齐 / 逐镜回退 / 实际片段基址）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _shot(shot_id: int, idx: int, lines: list[str], dur: int = 10, video: str | None = None):
    return SimpleNamespace(
        id=shot_id, idx=idx, duration_sec=dur, audio_path=None,
        video_path=video, scene_no=1,
        lines_json=json.dumps([{"text": t} for t in lines], ensure_ascii=False),
    )


def _seg(start_ms, end_ms, text):
    return {"start_ms": start_ms, "end_ms": end_ms, "text": text}


# ---------------------------------------------------------------------------
# ASR 段落缓存
# ---------------------------------------------------------------------------

def _fake_model(segments, counter):
    class _M:
        def transcribe(self, *a, **k):
            counter["calls"] += 1
            return [SimpleNamespace(**s) for s in segments], None

    return _M()


def test_transcribe_segments_caches_with_fingerprint(tmp_path, monkeypatch):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "shot_1.mp4"
    video.write_bytes(b"VIDEO-A")
    counter = {"calls": 0}
    monkeypatch.setattr(dc, "_load_model", lambda: _fake_model([
        {"text": "第一句。", "start": 0.4, "end": 2.0},
        {"text": "第二句。", "start": 2.2, "end": 4.0},
    ], counter))

    first = dc.transcribe_segments(video)
    assert [x["text"] for x in first] == ["第一句。", "第二句。"]
    assert first[0]["start_ms"] == 400 and first[1]["end_ms"] == 4000
    cache = tmp_path / "shot_1.asr.json"
    assert cache.is_file()
    body = json.loads(cache.read_text(encoding="utf-8"))
    assert body["fingerprint"]["size"] == video.stat().st_size
    assert len(body["fingerprint"]["sha256"]) == 64
    assert counter["calls"] == 1

    # 指纹一致 → 不再转写
    second = dc.transcribe_segments(video)
    assert second == first and counter["calls"] == 1
    assert dc.load_cached_segments(video) == first


def test_cache_invalidated_when_video_changes(tmp_path, monkeypatch):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "shot_2.mp4"
    video.write_bytes(b"VIDEO-A")
    counter = {"calls": 0}
    monkeypatch.setattr(dc, "_load_model", lambda: _fake_model([
        {"text": "旧内容。", "start": 0.0, "end": 1.0},
    ], counter))
    dc.transcribe_segments(video)
    assert counter["calls"] == 1

    # 视频重出：内容变了，指纹不匹配 → 必须重转，不许沿用旧时间轴
    video.write_bytes(b"VIDEO-B-DIFFERENT")
    assert dc.load_cached_segments(video) is None
    monkeypatch.setattr(dc, "_load_model", lambda: _fake_model([
        {"text": "新内容。", "start": 0.2, "end": 1.5},
    ], counter))
    fresh = dc.transcribe_segments(video)
    assert fresh[0]["text"] == "新内容。" and counter["calls"] == 2


def test_broken_cache_returns_none(tmp_path):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "shot_3.mp4"
    video.write_bytes(b"V")
    (tmp_path / "shot_3.asr.json").write_text("{not json", encoding="utf-8")
    assert dc.load_cached_segments(video) is None


def test_real_asr_segments_are_cached(tmp_path):
    """真机 slow：确认 faster-whisper 的段落自带起止时间，并落缓存。"""
    pytest.importorskip("faster_whisper")
    from backend.app.core.config import settings
    from backend.app.services.drama import dialogue_check as dc

    model_dir = Path(settings.DRAMA_ASR_MODEL_DIR)
    src = Path("/root/.novel-tts/data/drama/4f5ec60ba9df463085744507da82bb2d/video/shot_78.mp4")
    if not src.is_file() or not model_dir.is_dir():
        pytest.skip("本机缺少真实分镜视频或 ASR 模型")
    video = tmp_path / "shot_78.mp4"
    video.write_bytes(src.read_bytes())
    segments = dc.transcribe_segments(video)
    assert len(segments) >= 4
    assert segments[0]["start_ms"] >= 0 and segments[-1]["end_ms"] > segments[0]["start_ms"]
    assert (tmp_path / "shot_78.asr.json").is_file()
    assert dc.load_cached_segments(video) == segments


# ---------------------------------------------------------------------------
# 对齐与回退
# ---------------------------------------------------------------------------

def test_aligns_lines_to_segments():
    from backend.app.services.drama.compose import compute_cues_from_asr

    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。", "沈师兄，我根骨是差了点，可我能吃苦。"], dur=12)
    asr = {1: [
        _seg(500, 4000, "第七次了，这回总该轮到我了吧。"),
        _seg(4200, 9000, "沈师兄，我根骨是差了点，可我能吃苦。"),
    ]}
    cues = compute_cues_from_asr([shot], asr, {1: {"base_ms": 0, "duration_ms": 12000}})
    assert [c["source"] for c in cues] == ["asr", "asr"]
    assert cues[0]["start_ms"] == 500 and cues[0]["end_ms"] == 4000
    assert cues[1]["start_ms"] == 4200 and cues[1]["end_ms"] == 9000


def test_line_split_into_two_segments_is_merged():
    from backend.app.services.drama.compose import compute_cues_from_asr

    line = "老人家，您别拦我，我还能再争一句。"
    shot = _shot(2, 1, [line], dur=8)
    asr = {2: [_seg(300, 2000, "老人家，您别拦我"), _seg(2000, 4200, "我还能再争一句。")]}
    cues = compute_cues_from_asr([shot], asr, {2: {"base_ms": 0, "duration_ms": 8000}})
    assert cues[0]["source"] == "asr"
    assert cues[0]["start_ms"] == 300 and cues[0]["end_ms"] == 4200


def test_low_coverage_falls_back_to_proportional_for_that_shot_only():
    from backend.app.services.drama.compose import compute_cues_from_asr

    good = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10)
    bad = _shot(2, 2, ["这句视频里根本没说过，完全对不上。"], dur=10)
    asr = {
        1: [_seg(500, 4000, "第七次了，这回总该轮到我了吧。")],
        2: [_seg(0, 3000, "完全无关的一句话内容")],
    }
    bases = {1: {"base_ms": 0, "duration_ms": 10000},
             2: {"base_ms": 10000, "duration_ms": 10000}}
    cues = compute_cues_from_asr([good, bad], asr, bases)
    assert [c["source"] for c in cues] == ["asr", "proportional"]
    assert cues[1]["start_ms"] == 10000  # 回退后仍在第二镜的时间窗内


def test_no_asr_falls_back_entirely():
    from backend.app.services.drama.compose import compute_cues_from_asr

    shots = [_shot(1, 1, ["甲，乙。"], dur=5), _shot(2, 2, ["丙。"], dur=5)]
    cues = compute_cues_from_asr(shots, {}, {})
    assert [c["source"] for c in cues] == ["proportional", "proportional"]
    assert cues[0]["start_ms"] == 0 and cues[1]["start_ms"] == 5000


def test_narration_flag_survives_alignment():
    from backend.app.services.drama.compose import compute_cues_from_asr

    shot = _shot(1, 1, ["万年前，孤峰石台，云海翻涌。"], dur=8)
    cues = compute_cues_from_asr([shot], {1: [_seg(100, 2500, "万年前孤峰石台云海翻涌")]},
                                 {1: {"base_ms": 0, "duration_ms": 8000}})
    assert cues[0]["narration"] is True


# ---------------------------------------------------------------------------
# 基址用实际片段时长
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_segment_bases_use_actual_durations(monkeypatch):
    from backend.app.services.drama import compose as cm

    shorts = [
        (_shot(1, 1, [], dur=10), Path("/x/seg_000.mp4")),
        (_shot(2, 2, [], dur=10), Path("/x/seg_001.mp4")),
    ]
    real = {"/x/seg_000.mp4": 7.4, "/x/seg_001.mp4": 11.6}

    def _probe(path):
        return {"has_video": True, "has_audio": True,
                "duration_s": real[str(path)]}

    monkeypatch.setattr(cm, "_ffprobe_media", _probe)
    bases = await cm._segment_bases(shorts)
    assert bases[1] == {"base_ms": 0, "duration_ms": 7400}
    assert bases[2] == {"base_ms": 7400, "duration_ms": 11600}


@pytest.mark.asyncio
async def test_segment_bases_fall_back_to_planned_duration(monkeypatch):
    from backend.app.services.drama import compose as cm

    def _probe(path):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(cm, "_ffprobe_media", _probe)
    bases = await cm._segment_bases([(_shot(1, 1, [], dur=5), Path("/x/seg_000.mp4"))])
    assert bases[1]["duration_ms"] == 5000


# ---------------------------------------------------------------------------
# 自检：ASR 与比例法差异 >1.5 秒告警
# ---------------------------------------------------------------------------

def test_cue_drift_warning(caplog):
    from backend.app.services.drama import compose as cm

    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10)
    asr = {1: [_seg(4000, 9000, "第七次了，这回总该轮到我了吧。")]}
    bases = {1: {"base_ms": 0, "duration_ms": 10000}}
    cues = cm.compute_cues_from_asr([shot], asr, bases)  # ASR 起点 4s，比例法 0s
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        cm._warn_cue_drift("ep_drift", [shot], asr, bases, cues)
    assert any("字幕时间轴校验" in r.getMessage() for r in caplog.records)

    caplog.clear()
    near = {1: [_seg(600, 9000, "第七次了，这回总该轮到我了吧。")]}
    cues2 = cm.compute_cues_from_asr([shot], near, bases)
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        cm._warn_cue_drift("ep_drift", [shot], near, bases, cues2)
    assert not caplog.records


# ---------------------------------------------------------------------------
# compose 端到端：用缓存里的 ASR 时间轴烧字幕
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_compose_uses_asr_timeline_from_cache(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import compose as cm
    from backend.app.services.drama import dialogue_check as dc
    from sqlalchemy import select

    video = tmp_path / "shot.mp4"
    video.write_bytes(b"VIDEO")
    db_session.add(DramaEpisode(id="ep_asr1234", drama_id="d_asr", idx=1, status="voiced",
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaShot(drama_id="d_asr", episode_id="ep_asr1234", idx=1,
                             scene_desc="x", duration_sec=10,
                             lines_json=json.dumps([{"text": "第七次了，这回总该轮到我了吧。"}],
                                                   ensure_ascii=False)))
    await db_session.commit()

    calls: list[list[str]] = []

    def _fake_ffmpeg(args, cwd):
        calls.append(list(args))
        Path(cwd, args[-1]).write_bytes(b"FAKE")

    monkeypatch.setattr(cm, "_run_ffmpeg", _fake_ffmpeg)
    monkeypatch.setattr(cm, "archive_in_background", lambda *a, **k: None)
    monkeypatch.setattr(cm, "_ffprobe_media",
                        lambda p: {"has_video": True, "has_audio": True, "duration_s": 10.0})
    monkeypatch.setattr(cm, "_burn_subtitles_enabled", lambda: True)
    # 预置 ASR 缓存（真实本项目由 video 阶段写入）
    monkeypatch.setattr(dc, "load_cached_segments", lambda p: [
        {"start_ms": 4000, "end_ms": 9000, "text": "第七次了，这回总该轮到我了吧。"},
    ])

    # 绑定真实视频路径（video 阶段产物），compose 才会用视频段而不是静帧
    async with get_session_factory()() as s2:
        shot = (await s2.execute(select(DramaShot))).scalars().one()
        shot.video_path = str(video)
        shot.video_status = "ready"
        await s2.commit()
    db_session.expire_all()
    captured: dict = {}

    def _fake_burn(out, cues, w, h, keywords=None):
        captured["cues"] = cues
        return None

    monkeypatch.setattr(cm, "_burn_subtitles", _fake_burn)
    monkeypatch.setattr(cm, "_verify_subtitle_burn", lambda *a, **k: None)
    await cm.compose_video_mp4("d_asr", "ep_asr1234", "9:16")

    cues = captured["cues"]
    assert cues and cues[0]["start_ms"] == 4000 and cues[0]["source"] == "asr"
    assert Path(cm.__file__).with_name("compose.py").is_file()
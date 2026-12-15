"""完整版合成（分镜视频 + 配音 + 字幕）单测：mock ffmpeg 断言命令行。"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.app.core.mp3_util import make_silent_mp3


def _install_ffmpeg(monkeypatch, calls, *, probe=None):
    """把 ffmpeg/ffprobe/归档替换掉，并记录每次命令行；fake 会写出产物。"""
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

    # W213 合成闸门需要真实可解码图片；本文件只测 ffmpeg 命令行，闸门另有专测
    async def _no_media_issues(shots, **kw):
        return []

    monkeypatch.setattr(compose_mod.image_qa, "compose_media_issues", _no_media_issues)
    return compose_mod


def _touch(path: Path, data: bytes = b"x") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


async def _seed(db_session, specs):
    from backend.app.db.models import DramaEpisode, DramaShot

    db_session.add(DramaEpisode(id="ep12345678", drama_id="d1", idx=1, status="voiced"))
    await db_session.commit()
    for i, spec in enumerate(specs):
        s = DramaShot(
            drama_id="d1", episode_id="ep12345678", idx=i + 1, scene_desc="x",
            duration_sec=spec.get("dur", 5), lines_json="[]",
        )
        s.image_path = spec.get("image")
        s.video_path = spec.get("video")
        s.audio_path = spec.get("audio")
        db_session.add(s)
    await db_session.commit()


def _seg_call(calls):
    return next(args for args, _cwd in calls if "-filter_complex" in args)


def _joined(args):
    return " ".join(args)


@pytest.mark.asyncio
async def test_uses_video_path_and_falls_back_to_image(_isolate_data_dir, db_session, tmp_path, monkeypatch):
    video = tmp_path / "v1.mp4"
    img1 = tmp_path / "i1.png"
    img2 = tmp_path / "i2.png"
    _touch(video, b"VIDEO")
    _touch(img1)
    _touch(img2)
    await _seed(db_session, [
        {"video": str(video), "image": str(img1), "dur": 5},
        {"video": None, "image": str(img2), "dur": 4},
    ])
    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": True, "duration_s": 4.0})
    out = await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    segs = [args for args, _ in calls if "-filter_complex" in args]
    assert len(segs) == 2, calls
    assert str(video) in segs[0] and "-loop" not in segs[0]
    assert str(img2) in segs[1] and "-loop" in segs[1]
    assert out.endswith("epep123456_full.mp4")
    assert Path(out).is_file()


@pytest.mark.asyncio
async def test_storyboard_path_unchanged(_isolate_data_dir, db_session, tmp_path, monkeypatch):
    img = tmp_path / "i.png"
    _touch(img)
    await _seed(db_session, [{"image": str(img), "dur": 5}])
    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls)
    out = await cm.compose_storyboard_mp4("d1", "ep12345678", "9:16", "storyboard")

    seg = calls[0][0]
    assert "-loop" in seg and "-tune" in seg and "stillimage" in seg
    assert "-filter_complex" not in seg
    assert out.endswith("epep123456_storyboard.mp4")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,seg_expect,seg_absent", [
    ("mix", ["volume=0.35", "sidechaincompress", "amix=inputs=2"],
     ["[0:a]volume=1.0"]),
    ("tts_only", ["[1:a]", "volume=1.0[ta]"],
     ["[0:a]", "amix", "sidechaincompress"]),
    ("video_only", ["[0:a]", "volume=1.0[va]"],
     ["[1:a]", "amix", "sidechaincompress"]),
])
async def test_audio_mode_commands(_isolate_data_dir, db_session, tmp_path, monkeypatch,
                                   mode, seg_expect, seg_absent):
    from backend.app.core.config import settings

    video = tmp_path / "v.mp4"
    _touch(video, b"VIDEO")
    tts = tmp_path / "a.mp3"
    _touch(tts, make_silent_mp3(1000))
    await _seed(db_session, [{"video": str(video), "audio": str(tts), "dur": 5}])
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", mode)

    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": True, "duration_s": 4.0})
    await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    seg = _joined(_seg_call(calls))
    all_cmd = " ".join(" ".join(a) for a, _c in calls)
    for token in seg_expect:
        assert token in seg, f"{mode} 缺少 {token}: {seg}"
    for token in seg_absent:
        assert token not in seg, f"{mode} 不应出现 {token}: {seg}"
    # 终混 master 必须含 loudnorm（三种模式都要）
    assert "loudnorm=I=-16:TP=-1:LRA=11" in all_cmd
    assert "-c:v copy" in all_cmd


@pytest.mark.asyncio
async def test_video_without_tts_keeps_original_audio_in_mix(_isolate_data_dir, db_session, tmp_path, monkeypatch):
    """无 TTS 时 mix 不应把视频音轨静音/压 0.2。"""
    video = tmp_path / "v.mp4"
    _touch(video, b"VIDEO")
    await _seed(db_session, [{"video": str(video), "dur": 5}])
    from backend.app.core.config import settings
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "mix")
    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": True, "duration_s": 4.0})
    await cm.compose_video_mp4("d1", "ep12345678", "9:16")
    seg = _joined(_seg_call(calls))
    all_cmd = " ".join(" ".join(a) for a, _c in calls)
    assert "volume=1.0[va]" in seg
    assert "volume=0.35" not in seg
    assert "amix" not in seg and "sidechaincompress" not in seg
    assert "loudnorm=I=-16:TP=-1:LRA=11" in all_cmd


@pytest.mark.asyncio
async def test_tts_shorter_padded_longer_truncated_with_warning(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, caplog,
):
    video = tmp_path / "v.mp4"
    _touch(video, b"VIDEO")
    short = tmp_path / "short.mp3"
    long = tmp_path / "long.mp3"
    _touch(short, make_silent_mp3(800))
    _touch(long, make_silent_mp3(9000))
    from backend.app.core.config import settings
    # 默认 video_only 不读 TTS；本用例验证 TTS 模式的截断告警，显式切回 mix
    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "mix")
    await _seed(db_session, [
        {"video": str(video), "audio": str(short), "dur": 5},
        {"video": str(video), "audio": str(long), "dur": 5},
    ])
    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls,
                         probe=lambda p: {"has_video": True, "has_audio": True, "duration_s": 4.0})
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    segs = [args for args, _ in calls if "-filter_complex" in args]
    assert len(segs) == 2
    for args in segs:
        j = _joined(args)
        assert "apad=whole_dur=5" in j and "atrim=duration=5" in j
    assert any("TTS 长于段长" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_corrupt_video_falls_back_to_image(_isolate_data_dir, db_session, tmp_path, monkeypatch, caplog):
    bad = tmp_path / "bad.mp4"
    img = tmp_path / "i.png"
    _touch(bad, b"NOT-A-VIDEO")
    _touch(img)
    await _seed(db_session, [{"video": str(bad), "image": str(img), "dur": 5}])

    def _probe(_p):
        raise RuntimeError("moov atom not found")

    calls: list = []
    cm = _install_ffmpeg(monkeypatch, calls, probe=_probe)
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        out = await cm.compose_video_mp4("d1", "ep12345678", "9:16")

    seg = _seg_call(calls)
    assert str(img) in seg and "-loop" in seg
    assert any("视频损坏" in r.getMessage() for r in caplog.records)
    assert Path(out).is_file()

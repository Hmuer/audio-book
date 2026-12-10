"""W106：成片体检 postcheck（B1–B6 / 纯报告模式 / 报告归档 / 不改集状态）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeRun:
    """按命令内容返回预设的 ffmpeg/ffprobe 输出。"""

    def __init__(self, *, streams=None, duration=120.0, decode_err="", decode_rc=0,
                 black="", silence="", volume="mean_volume: -22.0 dB\nmax_volume: -3.0 dB",
                 transcode_rc=0, transcode_err="", band_std=12.0):
        self.streams = streams if streams is not None else [
            {"codec_type": "video", "codec_name": "h264", "width": 720, "height": 1280},
            {"codec_type": "audio", "codec_name": "aac"},
        ]
        self.duration = duration
        self.decode_err = decode_err
        self.decode_rc = decode_rc
        self.black = black
        self.silence = silence
        self.volume = volume
        self.transcode_rc = transcode_rc
        self.transcode_err = transcode_err
        self.band_std = band_std

    def __call__(self, cmd, *, binary: bool = False):
        joined = " ".join(cmd)
        if cmd[0] == "ffprobe" and "stream=" in joined:
            return SimpleNamespace(returncode=0,
                                   stdout=json.dumps({"streams": self.streams}), stderr="")
        if cmd[0] == "ffprobe":
            return SimpleNamespace(returncode=0, stdout=f"{self.duration}\n", stderr="")
        if "blackdetect" in joined:
            return SimpleNamespace(returncode=0, stdout="", stderr=self.black)
        if "silencedetect" in joined:
            return SimpleNamespace(returncode=0, stdout="", stderr=self.silence)
        if "volumedetect" in joined:
            return SimpleNamespace(returncode=0, stdout="", stderr=self.volume)
        if "format=gray" in joined:
            std = self.band_std
            # 灰度 0..255，构造给定标准差的样本
            import math
            mean = 40.0
            n = 64
            values = [int(max(0, min(255, mean + std * math.cos(2 * math.pi * i / n))))
                      for i in range(n)]
            return SimpleNamespace(returncode=0, stdout=bytes(values), stderr="")
        if "libx264" in joined:
            return SimpleNamespace(returncode=self.transcode_rc, stdout="",
                                   stderr=self.transcode_err)
        # B1 全程解码（-map 0 -f null -）
        return SimpleNamespace(returncode=self.decode_rc, stdout="",
                               stderr=self.decode_err)


def _install(monkeypatch, fake):
    from backend.app.services.drama import postcheck as pc

    monkeypatch.setattr(pc, "_run", fake)
    return pc


def _video(tmp_path: Path) -> Path:
    path = tmp_path / "ep_test_full.mp4"
    path.write_bytes(b"MP4")
    return path


# ---------------------------------------------------------------------------
# 解析函数
# ---------------------------------------------------------------------------

def test_parse_blackdetect_and_silencedetect():
    from backend.app.services.drama import postcheck as pc

    black = ("[blackdetect @ 0x1] black_start:1.2 black_end:2.5 black_duration:1.3\n"
             "[blackdetect @ 0x1] black_start:9 black_end:9.3 black_duration:0.3")
    assert pc.parse_blackdetect(black) == [1.3, 0.3]

    silence = ("[silencedetect @ 0x1] silence_start: 2.0\n"
               "[silencedetect @ 0x1] silence_end: 3.1 | silence_duration: 1.1\n"
               "[silencedetect @ 0x1] silence_start: 10.0\n"
               "[silencedetect @ 0x1] silence_end: 13.2 | silence_duration: 3.2")
    assert pc.parse_silencedetect(silence) == [pytest.approx(1.1), pytest.approx(3.2)]


# ---------------------------------------------------------------------------
# B1/B2/B6
# ---------------------------------------------------------------------------

def test_b1_ok(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun())
    item = pc.check_streams(_video(tmp_path), 720, 1280)
    assert item["level"] == "pass" and not item["block_reasons"]


def test_b1_missing_audio_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(streams=[
        {"codec_type": "video", "codec_name": "h264", "width": 720, "height": 1280},
    ]))
    item = pc.check_streams(_video(tmp_path), 720, 1280)
    assert item["level"] == "block" and any("音频流" in x for x in item["block_reasons"])


def test_b1_wrong_size_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(streams=[
        {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
        {"codec_type": "audio", "codec_name": "aac"},
    ]))
    item = pc.check_streams(_video(tmp_path), 720, 1280)
    assert item["level"] == "block" and any("分辨率" in x for x in item["block_reasons"])


def test_b1_decode_error_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(decode_rc=1, decode_err="Invalid NAL unit"))
    item = pc.check_streams(_video(tmp_path), 720, 1280)
    assert item["level"] == "block"


def test_b2_thresholds(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(duration=124.0))
    assert pc.check_duration(_video(tmp_path), 120.0)["level"] == "pass"

    pc = _install(monkeypatch, _FakeRun(duration=128.0))
    item = pc.check_duration(_video(tmp_path), 120.0)
    assert item["level"] == "warn" and ">5%" in item["warnings"][0]

    pc = _install(monkeypatch, _FakeRun(duration=140.0))
    item = pc.check_duration(_video(tmp_path), 120.0)
    assert item["level"] == "block"


def test_b6_transcode_failure_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(transcode_rc=1, transcode_err="conversion failed"))
    item = pc.check_transcode(_video(tmp_path))
    assert item["level"] == "block"


# ---------------------------------------------------------------------------
# B3/B4（含已知好片 EP1 1.1s / EP2 1.5s 不拦的纪律）
# ---------------------------------------------------------------------------

def test_b3_black_block_and_warn(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(
        black="black_start:0 black_end:1.4 black_duration:1.4"))
    assert pc.check_black(_video(tmp_path))["level"] == "block"

    pc = _install(monkeypatch, _FakeRun(
        black="black_start:0 black_end:0.4 black_duration:0.4"))
    item = pc.check_black(_video(tmp_path))
    assert item["level"] == "warn" and "≥0.2s" in item["warnings"][0]


def test_b4_known_good_short_silence_only_warns(tmp_path, monkeypatch):
    """EP1 1.1s、EP2 1.5s 静音在已知好片里存在——只能告警，绝不能拦。"""
    silence = ("silence_start: 3.0\nsilence_end: 4.1 | silence_duration: 1.1\n"
               "silence_start: 20.0\nsilence_end: 21.5 | silence_duration: 1.5")
    pc = _install(monkeypatch, _FakeRun(silence=silence))
    item = pc.check_audio(_video(tmp_path), 120.0)
    assert item["level"] == "warn" and not item["block_reasons"]
    assert item["silence_total_s"] == pytest.approx(2.6)


def test_b4_long_silence_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(
        silence="silence_start: 0\nsilence_end: 3.4 | silence_duration: 3.4"))
    item = pc.check_audio(_video(tmp_path), 120.0)
    assert item["level"] == "block" and any("≥3.0s" in x for x in item["block_reasons"])


def test_b4_silence_ratio_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(
        silence="silence_start: 0\nsilence_end: 2.0 | silence_duration: 2.0"))
    item = pc.check_audio(_video(tmp_path), 5.0)  # 2/5 = 40%
    assert item["level"] == "block" and any(">30%" in x for x in item["block_reasons"])


def test_b4_clipping_blocks(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(volume="mean_volume: -8.0 dB\nmax_volume: 0.0 dB"))
    item = pc.check_audio(_video(tmp_path), 120.0)
    assert item["level"] == "block" and any("削波" in x for x in item["block_reasons"])


def test_b4_loudness_out_of_range_warns(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(volume="mean_volume: -45.0 dB\nmax_volume: -6.0 dB"))
    item = pc.check_audio(_video(tmp_path), 120.0)
    assert item["level"] == "warn" and any("响度" in x for x in item["warnings"])


# ---------------------------------------------------------------------------
# B5 字幕带（用 ASR 真实 cue 时间点）
# ---------------------------------------------------------------------------

def test_b5_uses_cue_midpoints_and_passes(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(band_std=20.0))
    calls: list[list[str]] = []
    original = pc._run

    def _spy(cmd, *, binary: bool = False):
        calls.append(list(cmd))
        return original(cmd, binary=binary)

    monkeypatch.setattr(pc, "_run", _spy)
    cues = [{"start_ms": 4000, "end_ms": 9000, "text": "甲"},
            {"start_ms": 20000, "end_ms": 24000, "text": "乙"},
            {"start_ms": 50000, "end_ms": 56000, "text": "丙"},
            {"start_ms": 90000, "end_ms": 96000, "text": "丁"}]
    item = pc.check_subtitle_band(_video(tmp_path), cues, 720, 1280)
    assert item["level"] == "pass" and item["ok"] == 4
    ss_args = [c[c.index("-ss") + 1] for c in calls if "-ss" in c]
    assert ss_args and all(float(x) in {6.5, 22.0, 53.0, 93.0} for x in ss_args)


def test_b5_low_band_warns(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(band_std=1.0))
    cues = [{"start_ms": i * 5000, "end_ms": i * 5000 + 3000, "text": "甲"} for i in range(4)]
    item = pc.check_subtitle_band(_video(tmp_path), cues, 720, 1280)
    assert item["level"] == "warn" and item["ok"] == 0


def test_b5_no_cues_skipped(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun())
    item = pc.check_subtitle_band(_video(tmp_path), [], 720, 1280)
    assert item["level"] == "pass" and "skipped" in item


# ---------------------------------------------------------------------------
# 汇总与落库
# ---------------------------------------------------------------------------

def test_run_postcheck_aggregates(tmp_path, monkeypatch):
    pc = _install(monkeypatch, _FakeRun(
        duration=140.0,
        silence="silence_start:0\nsilence_end:4.0 | silence_duration:4.0"))
    result = pc.run_postcheck(_video(tmp_path), planned_seconds=120.0,
                              cues=[{"start_ms": 0, "end_ms": 3000, "text": "甲"}],
                              width=720, height=1280)
    assert result["blocked"] is True
    assert len(result["block_reasons"]) >= 2
    assert set(result["checks"]) >= {"b1_streams", "b2_duration", "b3_black",
                                     "b4_audio", "b5_subtitle_band", "b6_transcode"}


@pytest.mark.asyncio
async def test_maybe_postcheck_writes_report_and_does_not_fail_episode(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.core.config import settings
    from backend.app.db.models import DramaEpisode
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import postcheck as pc

    db_session.add(DramaEpisode(id="ep_pc1", drama_id="d_pc", idx=1, status="composed",
                                created_at=_now(), updated_at=_now()))
    await db_session.commit()
    _install(monkeypatch, _FakeRun(duration=140.0))
    monkeypatch.setattr(settings, "DRAMA_POSTCHECK_BLOCK", False)
    video = _video(tmp_path)

    result = await pc.maybe_postcheck(video, episode_id="ep_pc1", planned_seconds=120.0,
                                      cues=[{"start_ms": 0, "end_ms": 3000, "text": "甲"}])
    assert result["blocked"] is True
    report = video.with_suffix(".check.json")
    assert report.is_file()
    body = json.loads(report.read_text(encoding="utf-8"))
    assert body["blocked"] is True and "checks" in body

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "ep_pc1")
        assert ep.status == "composed"          # 绝不改成 failed
        assert "成片体检未通过" in (ep.error or "")


@pytest.mark.asyncio
async def test_block_switch_raises(_isolate_data_dir, db_session, tmp_path, monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama import postcheck as pc

    _install(monkeypatch, _FakeRun(duration=140.0))
    monkeypatch.setattr(settings, "DRAMA_POSTCHECK_BLOCK", True)
    with pytest.raises(RuntimeError, match="成片体检未通过"):
        await pc.maybe_postcheck(_video(tmp_path), episode_id="", planned_seconds=120.0)


def test_postcheck_settings_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    for key in ("DRAMA_POSTCHECK_ENABLED", "DRAMA_POSTCHECK_BLOCK"):
        assert _EDITABLE_SETTINGS[key][0] == "bool"
        assert _EDITABLE_SETTINGS[key][1] == "AI漫剧"
    assert settings.DRAMA_POSTCHECK_ENABLED is True
    assert settings.DRAMA_POSTCHECK_BLOCK is False


@pytest.mark.asyncio
async def test_compose_archives_sidecars_including_check_report(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    """合成后 mp4 + srt + ass + check.json 都要归档。"""
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import compose as cm
    from backend.app.services.drama import postcheck as pc
    from sqlalchemy import select

    video = tmp_path / "shot.mp4"
    video.write_bytes(b"VIDEO")
    db_session.add(DramaEpisode(id="ep_arch9", drama_id="d_arch9", idx=1, status="voiced",
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaShot(drama_id="d_arch9", episode_id="ep_arch9", idx=1,
                             scene_desc="x", duration_sec=5,
                             lines_json=json.dumps([{"text": "甲，乙。"}], ensure_ascii=False)))
    await db_session.commit()
    async with get_session_factory()() as s2:
        shot = (await s2.execute(select(DramaShot))).scalars().one()
        shot.video_path = str(video)
        shot.video_status = "ready"
        await s2.commit()

    archived: list[str] = []
    monkeypatch.setattr(cm, "archive_in_background",
                        lambda drama_id, kind, path, **k: archived.append(Path(path).name))
    monkeypatch.setattr(cm, "_run_ffmpeg", lambda args, cwd: Path(cwd, args[-1]).write_bytes(b"X"))
    monkeypatch.setattr(cm, "_ffprobe_media",
                        lambda p: {"has_video": True, "has_audio": True, "duration_s": 5.0})
    monkeypatch.setattr(cm, "_burn_subtitles", lambda out, cues, w, h, keywords=None: None)
    monkeypatch.setattr(cm, "_verify_subtitle_burn", lambda *a, **k: None)
    monkeypatch.setattr(cm, "_episode_keywords", lambda drama_id: _async_value([]))
    monkeypatch.setattr(pc, "maybe_postcheck", lambda *a, **k: _async_value(None))

    await cm.compose_video_mp4("d_arch9", "ep_arch9", "9:16")
    assert archived[0].endswith("_full.mp4")
    assert any(x.endswith(".srt") for x in archived)
    assert any(x.endswith(".json") for x in archived)  # sidecar


async def _async_value(value):
    return value


# ---------------------------------------------------------------------------
# 真实 ffmpeg（slow）
# ---------------------------------------------------------------------------

@pytest.mark.slow
def test_real_postcheck_on_known_good_video(tmp_path):
    """对已知好片跑一次全量体检：不该被拦。"""
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg 不可用")
    from backend.app.services.drama import postcheck as pc

    src = Path("/root/.novel-tts/data/drama/4f5ec60ba9df463085744507da82bb2d/compose/epep_3d9c6_full.mp4")
    if not src.is_file():
        pytest.skip("缺少真实成片")
    video = tmp_path / "composed.mp4"
    shutil.copy(src, video)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", str(video)],
        capture_output=True, text=True, check=True).stdout)
    stream = [x for x in probe["streams"] if x.get("width")][0]
    width, height = int(stream["width"]), int(stream["height"])
    planned = float(probe["format"]["duration"])
    cues = [{"start_ms": i * 5000, "end_ms": i * 5000 + 4000, "text": "甲"} for i in range(4)]
    result = pc.run_postcheck(video, planned_seconds=planned, cues=cues,
                              width=width, height=height)
    assert result["checks"]["b1_streams"]["level"] == "pass", result["checks"]["b1_streams"]
    assert result["checks"]["b6_transcode"]["level"] == "pass"
    assert result["blocked"] is False, result["block_reasons"]
    assert result["checks"]["b2_duration"]["level"] == "pass"
"""W98：合成烧字幕（ASS 渲染 / 折行拆 cue / 无 cue 跳过 / 真实 ffmpeg 烧录）。"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# ASS 结构
# ---------------------------------------------------------------------------

def test_ass_style_line_has_exactly_23_fields():
    from backend.app.services.drama.compose import render_ass

    ass = render_ass([(0, 3000, "你好，世界。")], 720, 1280)
    assert "[Script Info]" in ass and "[V4+ Styles]" in ass and "[Events]" in ass
    assert "ScriptType: v4.00+" in ass
    lines = ass.splitlines()
    fmt_style = next(x for x in lines if x.startswith("Format:") and "Fontname" in x)
    style = next(x for x in lines if x.startswith("Style: Default"))
    assert len(fmt_style.split(":", 1)[1].split(",")) == 23
    assert len(style.split(":", 1)[1].split(",")) == 23
    assert "Noto Sans CJK SC" in style
    # 白字 + 黑描边 + 半透明阴影 + 底部居中（Alignment=2）
    assert "&H00FFFFFF" in style and "&H00000000" in style
    fields = style.split(":", 1)[1].split(",")
    assert fields[18] == "2"
    dialogue = [x for x in lines if x.startswith("Dialogue:")]
    assert dialogue and dialogue[0].split(",")[0] == "Dialogue: 0"


def test_subtitle_layout_portrait_and_landscape():
    from backend.app.services.drama.compose import subtitle_layout

    portrait = subtitle_layout(720, 1280)
    assert 40 <= portrait["font_size"] <= 44
    assert portrait["margin_lr"] == 24
    assert portrait["margin_v"] == 90          # 1280 * 0.07
    assert 2 <= portrait["outline"] <= 3
    assert 1 <= portrait["shadow"] <= 2

    landscape = subtitle_layout(1280, 720)
    assert 40 <= landscape["font_size"] <= 44
    assert landscape["margin_lr"] == 32       # 1280 * 0.025
    assert landscape["margin_v"] == 50        # 720 * 0.07


def test_wrap_at_most_two_lines_by_width():
    from backend.app.services.drama.compose import _split_cue, subtitle_layout

    layout = subtitle_layout(720, 1280)  # 每行约 16 个全角字
    text = "第七次了，这回总该轮到我了吧。"  # 15 字 → 一行
    cue = _split_cue((0, 3000, text), layout["max_units"])
    assert len(cue) == 1 and "\\N" not in cue[0][2]

    long_text = "沈师兄，我根骨是差了点，可我能吃苦，这次一定行。"  # >16 字 → 两行
    cue = _split_cue((0, 5000, long_text), layout["max_units"])
    assert len(cue) == 1 and cue[0][2].count("\\N") == 1
    for line in cue[0][2].split("\\N"):
        assert len(line) <= 17


def test_overlong_text_splits_cues_within_same_window():
    from backend.app.services.drama.compose import _split_cue, subtitle_layout

    layout = subtitle_layout(720, 1280)
    text = "这是非常长的一句台词，" * 8  # 88 字 → 6 行 → 应拆 3 条 cue
    cues = _split_cue((0, 12000, text), layout["max_units"])
    assert len(cues) >= 3
    assert cues[0][0] == 0 and cues[-1][1] == 12000  # 不改变时间窗
    assert all(b[0] == a[1] for a, b in zip(cues, cues[1:]))  # 首尾相接
    assert all(end > start for start, end, _ in cues)
    for _s, _e, body in cues:
        assert body.count("\\N") <= 1  # 每条 ≤2 行


def test_ass_escapes_control_chars():
    from backend.app.services.drama.compose import _ass_escape, render_ass

    assert _ass_escape("a{b}\\c") == "a｛b｝＼c"
    ass = render_ass([(0, 1000, "别念{\\i1}这句")], 720, 1280)
    assert "{\\i1}" not in ass
    assert "｛＼i1｝" in ass


# ---------------------------------------------------------------------------
# 烧录/跳过
# ---------------------------------------------------------------------------

def test_no_cues_skips_burn(tmp_path, monkeypatch):
    from backend.app.services.drama import compose as cm

    def _boom(*a, **k):
        raise AssertionError("无 cue 不应调用 ffmpeg")

    monkeypatch.setattr(cm, "_run_ffmpeg", _boom)
    out = tmp_path / "ep.mp4"
    out.write_bytes(b"x")
    assert cm._burn_subtitles(out, [], 720, 1280) is None


def test_burn_command_uses_ass_filter(tmp_path, monkeypatch):
    from backend.app.services.drama import compose as cm

    calls: list[list[str]] = []

    def _fake(args, cwd):
        calls.append(list(args))
        Path(cwd, args[-1]).write_bytes(b"BURNED")

    monkeypatch.setattr(cm, "_run_ffmpeg", _fake)
    out = tmp_path / "ep_full.mp4"
    out.write_bytes(b"x")
    ass = cm._burn_subtitles(out, [(0, 3000, "你好")], 720, 1280)

    assert ass is not None and ass.is_file()
    args = calls[0]
    assert "ass=ep_full.ass" in args
    assert "-c:v" in args and "libx264" in args
    assert "-crf" in args and "20" in args
    assert "veryfast" in args and "-c:a" in args and "copy" in args
    assert out.read_bytes() == b"BURNED"  # 临时文件替换回原路径


@pytest.mark.asyncio
async def test_storyboard_compose_without_cues_does_not_burn(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.services.drama import compose as cm

    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    db_session.add(DramaEpisode(id="ep_ep12345", drama_id="d_sb", idx=1, status="voiced",
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaShot(drama_id="d_sb", episode_id="ep_ep12345", idx=1,
                             scene_desc="x", duration_sec=5, lines_json="[]",
                             image_path=str(img)))
    await db_session.commit()

    calls: list[list[str]] = []

    def _fake(args, cwd):
        calls.append(list(args))
        Path(cwd, args[-1]).write_bytes(b"FAKE")

    monkeypatch.setattr(cm, "_run_ffmpeg", _fake)
    monkeypatch.setattr(cm, "archive_in_background", lambda *a, **k: None)
    await cm.compose_storyboard_mp4("d_sb", "ep_ep12345", "9:16", "storyboard")
    assert not any("ass=" in a for args in calls for a in args)


def test_burn_switch_registered_and_default_on():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["DRAMA_BURN_SUBTITLES"][0] == "bool"
    assert _EDITABLE_SETTINGS["DRAMA_BURN_SUBTITLES"][1] == "AI漫剧"
    assert settings.DRAMA_BURN_SUBTITLES is True


def test_subtitle_selfcheck_warns_on_low_variance(tmp_path, monkeypatch, caplog):
    from backend.app.services.drama import compose as cm

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    cues = [(0, 3000, "你好")]
    monkeypatch.setattr(cm, "_subtitle_region_variance", lambda *a, **k: 5.0)
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        cm._verify_subtitle_burn(video, cues, 720, 1280)
    assert any("字幕自检可疑" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(cm, "_subtitle_region_variance", lambda *a, **k: 900.0)
    with caplog.at_level("WARNING", logger="backend.app.services.drama.compose"):
        cm._verify_subtitle_burn(video, cues, 720, 1280)
    assert not caplog.records


# ---------------------------------------------------------------------------
# 真实 ffmpeg：compose 端到端（concat → 烧字幕 → 终混）也要带字幕（slow）
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.asyncio
async def test_real_compose_video_burns_subtitles_end_to_end(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg 不可用")
    from backend.app.core.config import settings
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.services.drama import compose as cm

    video = tmp_path / "v.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "color=c=0x203040:s=320x240:d=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(video)],
        check=True, capture_output=True,
    )
    db_session.add(DramaEpisode(id="ep_burn1234", drama_id="d_burn", idx=1, status="voiced",
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaShot(drama_id="d_burn", episode_id="ep_burn1234", idx=1,
                             scene_desc="x", duration_sec=3,
                             lines_json=json.dumps([{"text": "这是端到端烧录的字幕"}],
                                                   ensure_ascii=False),
                             image_path=None))
    await db_session.commit()
    # 绑定真实视频路径（seed 后补，避免 image/video 混淆）
    from backend.app.db.session import get_session_factory
    from sqlalchemy import select

    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().one()
        shot.video_path = str(video)
        shot.video_status = "ready"
        await s.commit()

    monkeypatch.setattr(settings, "DRAMA_COMPOSE_AUDIO_MODE", "video_only")
    monkeypatch.setattr(cm, "archive_in_background", lambda *a, **k: None)
    out = await cm.compose_video_mp4("d_burn", "ep_burn1234", "9:16")

    out_path = Path(out)
    assert out_path.is_file()
    assert out_path.with_suffix(".ass").is_file()
    assert out_path.with_suffix(".srt").is_file()  # 旁挂 SRT 继续写
    var = cm._subtitle_region_variance(out_path, 1.5, 720, 1280)
    assert var is not None and var >= cm._SUBTITLE_MIN_VARIANCE, var


# ---------------------------------------------------------------------------
# 真实 ffmpeg：烧录后字幕区方差显著变化（slow）
# ---------------------------------------------------------------------------

@pytest.mark.slow
def test_real_ffmpeg_burn_raises_subtitle_area_variance(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg 不可用")
    from backend.app.services.drama import compose as cm

    src = tmp_path / "src.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "color=c=0x203040:s=1280x720:d=3",
         "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
         "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)],
        check=True, capture_output=True,
    )
    before = cm._subtitle_region_variance(src, 1.5, 1280, 720)
    burned = tmp_path / "burned.mp4"
    shutil.copy(src, burned)
    ass = cm._burn_subtitles(burned, [(0, 3000, "这是烧进画面的字幕")], 1280, 720)
    assert ass is not None
    after = cm._subtitle_region_variance(burned, 1.5, 1280, 720)
    assert before is not None and after is not None
    assert after > before + 200  # 白字+黑描边显著拉高底部方差
    assert after >= cm._SUBTITLE_MIN_VARIANCE

    # 产物真的是 1280x720、带一条音轨
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_type",
         "-of", "json", str(burned)],
        check=True, capture_output=True, text=True,
    ).stdout)
    video = [s for s in probe["streams"] if s["codec_type"] == "video"]
    assert video and video[0]["width"] == 1280 and video[0]["height"] == 720
    assert len([s for s in probe["streams"] if s["codec_type"] == "audio"]) == 1

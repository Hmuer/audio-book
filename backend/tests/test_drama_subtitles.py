"""W98/W102：合成烧字幕（ASS 渲染 / 分句装行 / 分档配色 / 关键词高亮 / 真实烧录）。"""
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
# ASS 结构与短剧标准排版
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
    fields = style.split(":", 1)[1].split(",")
    assert fields[18] == "2"  # 底部居中
    assert "&H00FFFFFF" in style and "&H00000000" in style


def test_portrait_layout_matches_short_drama_standard():
    from backend.app.services.drama.compose import subtitle_layout

    layout = subtitle_layout(720, 1280)
    assert layout["font_size"] == 54          # 约画面高 4.2%
    assert layout["margin_v"] == 140          # 距底 140px
    assert layout["max_chars"] == 13          # 每行 ≤13 字
    assert 2.5 <= layout["outline"] <= 3.0    # 黑描边 2.5–3px
    assert 1.0 <= layout["shadow"] <= 2.0     # 轻阴影
    assert layout["fade_ms"] == (100, 80)


def test_landscape_layout_matches_short_drama_standard():
    from backend.app.services.drama.compose import subtitle_layout

    layout = subtitle_layout(1280, 720)
    assert 40 <= layout["font_size"] <= 44
    assert 80 <= layout["margin_v"] <= 90
    assert layout["max_chars"] >= 13 and layout["max_chars"] <= 20


def test_layout_settings_override(monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama.compose import subtitle_layout

    monkeypatch.setattr(settings, "DRAMA_SUB_FONT_SIZE", 60)
    monkeypatch.setattr(settings, "DRAMA_SUB_MARGIN_V", 160)
    monkeypatch.setattr(settings, "DRAMA_SUB_MAX_CHARS", 11)
    layout = subtitle_layout(720, 1280)
    assert layout["font_size"] == 60
    assert layout["margin_v"] == 160
    assert layout["max_chars"] == 11


def test_punctuation_first_packing_never_starts_line_with_punct():
    from backend.app.services.drama.compose import _pack_lines, _split_sentences

    sentences = _split_sentences("沈砚抬头看向皇帝，说：臣，请旨。万年前云海翻涌。")
    assert sentences[0].endswith("，")  # 标点留在句尾
    lines = _pack_lines(sentences, 13)
    assert all(len(x) <= 13 for x in lines)
    assert all(x[:1] not in "。！？；，、）」』】…—" for x in lines)


def test_cue_at_most_two_lines_and_long_text_splits_without_extending():
    from backend.app.services.drama.compose import _split_cue

    one = _split_cue((0, 3000, "第七次了，这回总该轮到我了吧。"), 13)
    assert len(one) == 1 and len(one[0]["lines"]) <= 2

    text = "这是很长的一句台词，" * 8
    cues = _split_cue((0, 12000, text), 13)
    assert cues[0]["start"] == 0 and cues[-1]["end"] == 12000
    assert all(len(c["lines"]) <= 2 for c in cues)
    assert all(b["start"] == a["end"] for a, b in zip(cues, cues[1:]))


def test_text_with_existing_newline_is_not_rewrapped():
    from backend.app.services.drama.compose import _wrap_for_cue

    text = "第一行已经排好\\N第二行也已经排好"
    assert _wrap_for_cue(text, 13) == ["第一行已经排好", "第二行也已经排好"]
    # 不做二次换行：结果里不会出现 `\N` 再叠加
    assert all("\\N" not in x for x in _wrap_for_cue(text, 13))


def test_narration_uses_gray_and_dialogue_white():
    from backend.app.services.drama.compose import _ASS_NARRATION, _ASS_WHITE, render_ass

    ass = render_ass([
        {"start_ms": 0, "end_ms": 2000, "text": "沈砚开口。", "narration": False},
        {"start_ms": 2000, "end_ms": 4000, "text": "万年前，云海翻涌。", "narration": True},
    ], 720, 1280)
    events = [x for x in ass.splitlines() if x.startswith("Dialogue:")]
    assert len(events) == 2
    assert f"\\c{_ASS_WHITE}&" in events[0]
    assert f"\\c{_ASS_NARRATION}&" in events[1]


def test_keyword_highlight_gold_and_capped_at_two():
    from backend.app.services.drama.compose import _ASS_KEYWORD, render_ass

    ass = render_ass([{
        "start_ms": 0, "end_ms": 3000,
        "text": "沈砚与玉符与沈砚又与玉符又来了一次沈砚。",
        "narration": False,
    }], 720, 1280, keywords=["沈砚", "玉符"])
    body = next(x for x in ass.splitlines() if x.startswith("Dialogue:"))
    assert body.count(f"\\c{_ASS_KEYWORD}&") <= 2  # 每句最多 2 处高亮
    assert "沈砚" in body

    # 匹配不到不硬凑
    plain = render_ass([{"start_ms": 0, "end_ms": 2000, "text": "无关内容。",
                         "narration": False}], 720, 1280, keywords=["沈砚"])
    assert f"\\c{_ASS_KEYWORD}&" not in plain


def test_fade_in_out_present_on_every_event():
    from backend.app.services.drama.compose import render_ass

    ass = render_ass([(0, 2000, "甲。"), (2000, 4000, "乙。")], 720, 1280)
    events = [x for x in ass.splitlines() if x.startswith("Dialogue:")]
    assert events and all("\\fad(100,80)" in x for x in events)


def test_ass_escapes_control_chars():
    from backend.app.services.drama.compose import _ass_escape, render_ass

    assert _ass_escape("a{b}\\c") == "a｛b｝＼c"
    ass = render_ass([(0, 1000, "别念{\\i1}这句")], 720, 1280)
    assert "{\\i1}" not in ass
    assert "｛＼i1｝" in ass


# ---------------------------------------------------------------------------
# 说话人分档（compute_cues_meta）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_compute_cues_meta_marks_narration(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama.compose import compute_cues, compute_cues_meta

    db_session.add(DramaShot(drama_id="d_meta", episode_id="ep_meta", idx=1,
                             scene_desc="x", duration_sec=5,
                             lines_json=json.dumps([
                                 {"text": "臣请旨。", "speaker_asset_id": 7},
                                 {"text": "万年前，云海翻涌。", "speaker_asset_id": 0},
                             ], ensure_ascii=False)))
    await db_session.commit()
    shots = (await db_session.execute(
        __import__("sqlalchemy").select(DramaShot).where(DramaShot.episode_id == "ep_meta")
    )).scalars().all()
    meta = compute_cues_meta(shots)
    assert [m["text"] for m in meta] == ["臣请旨。", "万年前，云海翻涌。"]
    assert [m["narration"] for m in meta] == [False, True]
    assert compute_cues(shots) == [(m["start_ms"], m["end_ms"], m["text"]) for m in meta]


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
    assert out.read_bytes() == b"BURNED"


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

    # W213 合成闸门需要真实可解码图片；本用例只验字幕参数，闸门另有专测
    async def _no_media_issues(shots, **kw):
        return []

    monkeypatch.setattr(cm.image_qa, "compose_media_issues", _no_media_issues)
    await cm.compose_storyboard_mp4("d_sb", "ep_ep12345", "9:16", "storyboard")
    assert not any("ass=" in a for args in calls for a in args)


def test_subtitle_settings_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    for key, typ in (
        ("DRAMA_BURN_SUBTITLES", "bool"),
        ("DRAMA_SUB_FONT_SIZE", "int"),
        ("DRAMA_SUB_MARGIN_V", "int"),
        ("DRAMA_SUB_MAX_CHARS", "int"),
    ):
        assert _EDITABLE_SETTINGS[key][0] == typ
        assert _EDITABLE_SETTINGS[key][1] == "AI漫剧"
    assert settings.DRAMA_BURN_SUBTITLES is True
    assert settings.DRAMA_SUB_FONT_SIZE == 0
    assert settings.DRAMA_SUB_MARGIN_V == 0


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
# 真实 ffmpeg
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
                             lines_json=json.dumps([{"text": "这是端到端烧录的字幕",
                                                      "speaker_asset_id": 1}],
                                                   ensure_ascii=False),
                             image_path=None))
    await db_session.commit()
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
    assert after > before + 200
    assert after >= cm._SUBTITLE_MIN_VARIANCE

    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_type",
         "-of", "json", str(burned)],
        check=True, capture_output=True, text=True,
    ).stdout)
    video = [s for s in probe["streams"] if s["codec_type"] == "video"]
    assert video and video[0]["width"] == 1280 and video[0]["height"] == 720
    assert len([s for s in probe["streams"] if s["codec_type"] == "audio"]) == 1
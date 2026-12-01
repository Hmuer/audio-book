"""SRT 字幕渲染单元测试。"""
from __future__ import annotations

from backend.app.services.subtitles import _fmt_srt_ts, _render_srt


def test_fmt_srt_ts():
    assert _fmt_srt_ts(0) == "00:00:00,000"
    assert _fmt_srt_ts(4_164) == "00:00:04,164"
    assert _fmt_srt_ts(3_661_005) == "01:01:01,005"


def test_render_srt_basic_and_speaker():
    segs = [
        {"kind": "narrator", "text": "你好\n世界", "start_ms": 0, "dur_ms": 2000},
        {"kind": "dialogue", "speaker": "周元", "text": "走吧。", "start_ms": 2000, "dur_ms": 1000},
    ]
    out = _render_srt(segs, with_speaker=True)
    lines = out.strip().split("\n")
    assert lines[0] == "1"
    assert lines[1] == "00:00:00,000 --> 00:00:01,000"
    assert lines[2] == "你好"
    assert "3\n00:00:02,000 --> 00:00:03,000" in out
    assert "周元：走吧" in out


def test_render_srt_dedup_dialogue_in_narrator():
    segs = [
        {"kind": "narrator", "text": "走吧。", "start_ms": 0, "dur_ms": 1000},
        {"kind": "dialogue", "speaker": "周元", "text": "走吧。", "start_ms": 1000, "dur_ms": 1000},
    ]
    out = _render_srt(segs, with_speaker=False)
    assert out.count("走吧") == 1

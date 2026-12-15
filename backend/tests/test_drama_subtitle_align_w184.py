"""W184：字幕时间轴跟真实语音对齐（音源选择 / 镜内单调 / 越窗与静默回退 / 样式不动）。

对应契约与工单要点：
- 对齐音源 = 观众实际听到的那条音轨（video_only → 镜视频；tts_only/mix → TTS mp3）；
- 镜级单调对齐（cue 只在本镜窗内），不跨镜贪心；
- 对不齐逐镜回退到旧的按字数比例法，并显式标 `alignment=planned_fallback`；
- ASS 样式一字不改：只允许时间轴数值变化。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _shot(shot_id: int, idx: int, lines: list[str], dur: int = 10,
          video: str | None = None, audio: str | None = None):
    return SimpleNamespace(
        id=shot_id, idx=idx, duration_sec=dur, audio_path=audio, video_path=video,
        scene_no=1, lines_json=json.dumps([{"text": t} for t in lines], ensure_ascii=False),
    )


def _seg(start_ms, end_ms, text):
    return {"start_ms": start_ms, "end_ms": end_ms, "text": text}


# ------------------------------------------------------------------ 对齐基本面 --

def test_aligned_cues_are_monotonic_inside_shot_windows():
    """对齐后：镜内单调、不重叠、不越镜窗，且时间来自 ASR 而不是字数。"""
    from backend.app.services.drama.compose import compute_cues_from_asr

    shots = [
        _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10),
        _shot(2, 2, ["沈师兄，我根骨是差了点，可我能吃苦。"], dur=8),
    ]
    asr = {
        1: [_seg(1500, 4200, "第七次了，这回总该轮到我了吧。")],
        2: [_seg(300, 5200, "沈师兄，我根骨是差了点，可我能吃苦。")],
    }
    bases = {1: {"base_ms": 0, "duration_ms": 10000},
             2: {"base_ms": 10000, "duration_ms": 8000}}
    cues = compute_cues_from_asr(shots, asr, bases)

    assert [c["alignment"] for c in cues] == ["asr_aligned", "asr_aligned"]
    assert cues[0]["start_ms"] == 1500 and cues[0]["end_ms"] == 4200
    assert cues[1]["start_ms"] == 10300 and cues[1]["end_ms"] == 15200
    windows = {1: (0, 10000), 2: (10000, 18000)}
    prev_end = 0
    for cue in cues:
        lo, hi = windows[cue["shot_id"]]
        assert lo <= cue["start_ms"] < cue["end_ms"] <= hi, cue
        assert cue["start_ms"] >= prev_end, "全集 cue 必须单调不重叠"
        prev_end = cue["end_ms"]


def test_baseline_proportional_output_is_unchanged():
    """无任何音频/ASR 时，回退结果必须与旧「按字数平均铺」逐字段一致。"""
    from backend.app.services.drama import compose as cm

    shots = [_shot(1, 1, ["甲乙", "丙丁戊"], dur=10)]
    cues = cm.compute_cues_meta(shots)
    # 旧实现：权重 2/3 → 4000/6000
    assert [(c["start_ms"], c["end_ms"]) for c in cues] == [(0, 4000), (4000, 10000)]
    assert all(c["alignment"] == cm.ALIGN_PLANNED for c in cues)
    assert cm.compute_cues(shots) == [(0, 4000, "甲乙"), (4000, 10000, "丙丁戊")]


def test_low_coverage_falls_back_only_for_that_shot():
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
    assert [c["alignment"] for c in cues] == ["asr_aligned", "planned_fallback"]
    assert cues[1]["start_ms"] == 10000, "回退后仍落在第二镜窗内"


def test_silent_shot_falls_back_and_keeps_subtitles():
    """有台词但该镜没有 ASR 段（静默/纯环境音）→ 回退，不许让字幕消失。"""
    from backend.app.services.drama.compose import compute_cues_from_asr

    shot = _shot(1, 1, ["万年前，孤峰石台，云海翻涌。"], dur=8)
    cues = compute_cues_from_asr([shot], {1: []}, {1: {"base_ms": 0, "duration_ms": 8000}})
    assert len(cues) == 1 and cues[0]["alignment"] == "planned_fallback"
    assert cues[0]["start_ms"] == 0 and cues[0]["end_ms"] == 8000


def test_line_outside_shot_window_falls_back():
    """单句被切到镜外（ASR 起点贴到窗尾/出窗）→ 整镜回退，不错位。"""
    from backend.app.services.drama.compose import compute_cues_from_asr

    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=6)
    asr = {1: [_seg(7000, 9000, "第七次了，这回总该轮到我了吧。")]}  # 起点已出 6s 窗
    cues = compute_cues_from_asr([shot], asr, {1: {"base_ms": 0, "duration_ms": 6000}})
    assert cues[0]["alignment"] == "planned_fallback"
    assert 0 <= cues[0]["start_ms"] < cues[0]["end_ms"] <= 6000


def test_aligned_segment_beyond_window_is_clamped_not_dropped():
    """ASR 段尾越过镜窗（音频比片段长）→ 钳到窗内，字幕不越镜。"""
    from backend.app.services.drama.compose import compute_cues_from_asr

    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=5)
    asr = {1: [_seg(0, 7000, "第七次了，这回总该轮到我了吧。")]}
    cues = compute_cues_from_asr([shot], asr, {1: {"base_ms": 0, "duration_ms": 5000}})
    assert cues[0]["alignment"] == "asr_aligned"
    assert cues[0]["end_ms"] == 5000, "越窗段必须钳制到镜窗内"


def test_long_line_gets_min_display_without_overlap():
    """超长句被拆成多条：每条至少 ~700ms，但不压下一句起点、不越窗。"""
    from backend.app.services.drama import compose as cm

    shot = _shot(1, 1, ["第一句台词。", "第二句台词。"], dur=10)
    asr = {1: [_seg(0, 200, "第一句台词。"), _seg(400, 500, "第二句台词。")]}
    cues = cm.compute_cues_from_asr([shot], asr, {1: {"base_ms": 0, "duration_ms": 10000}})
    assert [c["alignment"] for c in cues] == ["asr_aligned", "asr_aligned"]
    # 第 1 句被 ASR 判成 200ms：补时长时被下一句起点(400ms)压住 → 不得重叠
    assert cues[0]["end_ms"] == 400 and cues[1]["start_ms"] == 400
    # 最后一句可以补到最短展示 700ms
    assert cues[1]["end_ms"] - cues[1]["start_ms"] >= 700
    assert cues[1]["end_ms"] <= 10000, "补时长不得越镜窗"


# ------------------------------------------------------------------ 音源选择 --

def test_alignment_media_picks_the_heard_track(tmp_path):
    from backend.app.services.drama import compose as cm

    video = tmp_path / "shot_1.mp4"
    tts = tmp_path / "shot_1.mp3"
    video.write_bytes(b"v")
    tts.write_bytes(b"a")
    shot = _shot(1, 1, ["x"], video=str(video), audio=str(tts))

    assert cm._alignment_media(shot, "video_only") == video, "原生对白片听的是视频音轨"
    assert cm._alignment_media(shot, "tts_only") == tts, "TTS 片听的是 TTS"
    assert cm._alignment_media(shot, "mix") == tts, "mix 的对白来自 TTS"

    # TTS 缺失 → 合成实际用视频音轨，对齐也跟着换
    missing = _shot(1, 1, ["x"], video=str(video), audio=str(tmp_path / "nope.mp3"))
    assert cm._alignment_media(missing, "tts_only") == video


def test_compute_cues_meta_uses_injected_segments_without_io(monkeypatch):
    """给了 segments 就不再读缓存/转写（compose 已按音源取好）。"""
    from backend.app.services.drama import compose as cm

    def _boom(*_a, **_kw):
        raise AssertionError("不应触碰 IO")

    monkeypatch.setattr(cm, "_alignment_media", _boom)
    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10)
    cues = cm.compute_cues_meta(
        [shot], segments={1: [_seg(800, 3000, "第七次了，这回总该轮到我了吧。")]},
    )
    assert cues[0]["start_ms"] == 800 and cues[0]["alignment"] == "asr_aligned"


@pytest.mark.asyncio
async def test_build_episode_cues_reports_audio_mode_and_marker(monkeypatch):
    from backend.app.services.drama import compose as cm

    shot = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10)
    monkeypatch.setattr(cm, "_compose_audio_mode", lambda: "video_only")

    async def _fake_load(shots):
        return {1: [_seg(600, 3400, "第七次了，这回总该轮到我了吧。")]}, {
            "audio_mode": "video_only", "shots": 1, "aligned_sources": 1,
            "transcribed": [], "missing_media": [],
        }

    monkeypatch.setattr(cm, "_load_alignment_segments", _fake_load)
    cues, info = await cm._build_episode_cues(
        [(shot, Path("/x/seg_000.mp4"))], "ep_w184",
        {1: {"base_ms": 0, "duration_ms": 10000}},
    )
    assert info["alignment"] == "asr_aligned" and info["aligned_shots"] == 1
    assert info["fallback_shots"] == 0 and info["audio_mode"] == "video_only"
    assert cues[0]["start_ms"] == 600


@pytest.mark.asyncio
async def test_build_episode_cues_marks_partial_fallback(monkeypatch):
    from backend.app.services.drama import compose as cm

    good = _shot(1, 1, ["第七次了，这回总该轮到我了吧。"], dur=10)
    bad = _shot(2, 2, ["这句视频里根本没说过。"], dur=10)

    async def _fake_load(shots):
        return {
            1: [_seg(500, 3000, "第七次了，这回总该轮到我了吧。")],
            2: [_seg(0, 3000, "完全无关的一句话内容")],
        }, {"audio_mode": "video_only", "shots": 2, "aligned_sources": 2,
            "transcribed": [], "missing_media": []}

    monkeypatch.setattr(cm, "_load_alignment_segments", _fake_load)
    cues, info = await cm._build_episode_cues(
        [(good, Path("/x/seg_000.mp4")), (bad, Path("/x/seg_001.mp4"))], "ep_w184b",
        {1: {"base_ms": 0, "duration_ms": 10000},
         2: {"base_ms": 10000, "duration_ms": 10000}},
    )
    assert info["alignment"] == "partial_fallback"
    assert info["aligned_shots"] == 1 and info["fallback_shots"] == 1


# ------------------------------------------------------------------ 样式不动 --

_GOLDEN_STYLE = (
    "Style: Default,Noto Sans CJK SC,54,&H00FFFFFF,&H000000FF,&H00000000,"
    "&H80000000,0,0,0,0,100,100,0,0,1,2.7,1.6,2,24,24,140,1"
)


def test_ass_style_is_frozen_only_timestamps_change():
    """W184 只许改时间轴：竖屏 54px / 距底 140 / 23 字段 / 白·灰·金 / 淡入淡出。"""
    from backend.app.services.drama import compose as cm

    old_cues = [{"start_ms": 0, "end_ms": 10000, "text": "第七次了。", "narration": False}]
    new_cues = [{"start_ms": 1650, "end_ms": 4300, "text": "第七次了。", "narration": False}]
    old_ass = cm.render_ass(old_cues, 720, 1280)
    new_ass = cm.render_ass(new_cues, 720, 1280)

    def _head(ass: str) -> list[str]:
        return [ln for ln in ass.splitlines() if not ln.startswith("Dialogue:")]

    assert _head(old_ass) == _head(new_ass), "除时间轴外 ASS 头部/样式必须逐字相同"
    style = next(ln for ln in new_ass.splitlines() if ln.startswith("Style:"))
    assert style == _GOLDEN_STYLE
    assert style.count(",") == 22, "Style 行必须 23 个字段"
    dialogue = next(ln for ln in new_ass.splitlines() if ln.startswith("Dialogue:"))
    assert dialogue.startswith("Dialogue: 0,0:00:01.65,0:00:04.30,Default,,0,0,0,,"
                               "{\\fad(100,80)}{\\c&H00FFFFFF&}")
    # 旁白灰 / 角色名金 不变
    narration = cm.render_ass(
        [{"start_ms": 0, "end_ms": 900, "text": "云海翻涌。", "narration": True}], 720, 1280)
    assert "{\\c&H00D9D9D9&}" in narration
    keyword = cm.render_ass(
        [{"start_ms": 0, "end_ms": 900, "text": "沈砚来了。", "narration": False}],
        720, 1280, keywords=["沈砚"])
    assert "{\\c&H004AD2FF&}沈砚" in keyword


def test_landscape_layout_unchanged():
    from backend.app.services.drama import compose as cm

    ass = cm.render_ass([{"start_ms": 0, "end_ms": 800, "text": "甲乙。", "narration": False}],
                        1280, 720)
    style = next(ln for ln in ass.splitlines() if ln.startswith("Style:"))
    assert style.startswith("Style: Default,Noto Sans CJK SC,42,")
    assert style.endswith(",85,1"), "横屏距底仍是 85px"
"""P0 质检闸门（qa_gates）单元测试：每个 gate 的正例 / 反例 / unknown。

覆盖：
- 契约形状（`drama-qa/v1` 七字段）与四态枚举；
- G1 镜级单调对齐（不跨镜、不跳段、cov<0.45 不可比、stop_on_fail 语义）；
- G1 的 L0 需显式开启 + `>3s` 且 `comparable_ratio>=0.8` 双条件；
- G2 scene_desc 误念命中 / 干净 / 输入缺失；
- G3 时长 warn/block、无音轨、分辨率、probe 缺失；
- G5 帧数自洽 / 静帧 / 输入缺失；
- `overall_from_gates` 的 blocking / unknown / comparable_ratio。

全部为纯函数 fixture，不读库、不转写、不跑 ffmpeg。
"""
from __future__ import annotations

import pytest

from backend.app.services.drama import qa_gates as qg

CONTRACT_KEYS = {"id", "level", "metric", "threshold", "measured",
                 "evidence_path", "error_kind"}


def _cue(text, start_ms, shot_id=1):
    return {"shot_id": shot_id, "text": text, "start_ms": start_ms}


def _seg(text, start_ms, end_ms=None):
    return {"text": text, "start_ms": start_ms, "end_ms": end_ms or start_ms + 800}


def _contract_shape(gate):
    assert CONTRACT_KEYS.issubset(gate.keys())
    assert gate["level"] in (qg.LEVEL_OK, qg.LEVEL_WARN, qg.LEVEL_BLOCK, qg.LEVEL_UNKNOWN)
    if gate["level"] == qg.LEVEL_UNKNOWN:
        assert gate["error_kind"]
    return True


# ------------------------------------------------------------------ 公共形状 --

def test_gate_requires_error_kind_when_unknown():
    with pytest.raises(ValueError):
        qg._gate("G1", qg.LEVEL_UNKNOWN, metric="m", threshold={}, measured=None)


def test_gate_rejects_null_measured_for_non_unknown():
    with pytest.raises(ValueError):
        qg._gate("G3", qg.LEVEL_OK, metric="m", threshold={}, measured=None)


def test_contract_keys_present_everywhere():
    gates = [
        qg.gate_g1_subtitle_drift(alignments=[]),
        qg.gate_g2_scene_desc_misread(segments=None, line_texts=[], scene_desc=""),
        qg.gate_g3_av_spec(probe=None),
        qg.gate_g5_frames_freeze(probe=None),
    ]
    for g in gates:
        _contract_shape(g)


def test_gate_status_alias_matches_level():
    g = qg.gate_g3_av_spec(probe={"video_seconds": 10.0, "audio_seconds": 10.0,
                                  "has_audio": True})
    assert qg.gate_status(g) == g["level"] == qg.LEVEL_OK


# ---------------------------------------------------------------- G1 对齐 --

def test_align_basic_two_lines_one_segment_each():
    texts = ["第一句台词", "第二句台词"]
    segs = [_seg("第一句台词", 500), _seg("第二句台词", 3000)]
    rows = qg.align_shot_monotonic_v1(texts, segs)
    assert [r["matched"] for r in rows] == [True, True]
    assert rows[0]["seg_start_ms"] == 500
    assert rows[1]["seg_start_ms"] == 3000
    assert rows[0]["coverage"] >= qg.G1_MIN_COVERAGE


def test_align_low_coverage_is_not_comparable():
    texts = ["完全不同的内容啊"]
    segs = [_seg("毫不相干的另一段话", 0)]
    rows = qg.align_shot_monotonic_v1(texts, segs)
    assert rows[0]["matched"] is False
    assert rows[0]["seg_start_ms"] is None


def test_align_never_goes_backwards_across_cues():
    """单调性：第 2 句只从第 1 句吃掉的位置往后找，不会回头配到第 1 段的段。"""
    texts = ["甲句", "乙句"]
    segs = [_seg("甲句", 100), _seg("乙句", 900)]
    rows = qg.align_shot_monotonic_v1(texts, segs)
    assert rows[0]["seg_index"] == 0
    assert rows[1]["seg_index"] == 1


def test_align_stop_on_fail_marks_rest_unmatched():
    texts = ["对得上的一句台词", "这句故意写成完全对不上"]
    segs = [_seg("对得上的一句台词", 0)]
    soft = qg.align_shot_monotonic_v1(texts, segs, stop_on_fail=False)
    hard = qg.align_shot_monotonic_v1(texts, segs, stop_on_fail=True)
    assert soft[0]["matched"] is True
    assert hard[0]["matched"] is True
    assert hard[1]["matched"] is False and soft[1]["matched"] is False


def test_align_shots_groups_by_shot_and_applies_base():
    cues = [_cue("甲句", 5000, shot_id=11), _cue("乙句", 6900, shot_id=11),
            _cue("丙句", 20000, shot_id=22)]
    segs = {11: [_seg("甲句", 400), _seg("乙句", 2300)],
            22: [_seg("丙句", 1000)]}
    bases = {11: 4600, 22: 19000}
    als = qg.align_shots_monotonic_v1(cues, segs, bases)
    by_shot = {a["shot_id"]: a for a in als}
    assert set(by_shot) == {"11", "22"}
    # 11: cue 5000 vs base 4600 + seg 400 = 5000 → 0
    assert by_shot["11"]["matches"][0]["deviation_ms"] == 0
    assert by_shot["11"]["matches"][1]["deviation_ms"] == 0
    assert by_shot["22"]["matches"][0]["deviation_ms"] == 0


def test_align_shot_without_segments_cannot_match():
    cues = [_cue("有台词但没 ASR 段", 1000, shot_id=1)]
    als = qg.align_shots_monotonic_v1(cues, {1: []}, {1: 0})
    assert als[0]["matches"][0]["matched"] is False
    assert als[0]["matches"][0]["usable"] is False


# ------------------------------------------------------------------- G1 闸门 --

def _g1_with_deviations(devs, *, allow_block=False, ratio_ok=True):
    matches = []
    for i, d in enumerate(devs):
        matches.append({"text": f"台词{i}", "cue_start_ms": d, "matched": True,
                        "coverage": 1.0, "seg_start_ms": 0, "seg_end_ms": 800,
                        "deviation_ms": int(d), "usable": True})
    return qg.gate_g1_subtitle_drift(
        alignments=[{"shot_id": "1", "base_ms": 0, "matches": matches}],
        allow_block=allow_block,
    )


def test_g1_ok_when_all_within_warn():
    g = _g1_with_deviations([0, 300, 1200])
    assert g["level"] == qg.LEVEL_OK
    assert g["measured"]["eligible_cue_count"] == 3
    assert g["measured"]["comparable_cue_count"] == 3
    assert g["measured"]["max_deviation_ms"] == 1200


def test_g1_warn_at_1501ms_by_default():
    g = _g1_with_deviations([1600])
    assert g["level"] == qg.LEVEL_WARN
    assert g["measured"]["warn_cue_count"] == 1


def test_g1_never_blocks_by_default_p0_is_l1_only():
    """P0 只启用 L1：即使 >3s 也不得 block（allow_block=False 是默认值）。"""
    g = _g1_with_deviations([5000], allow_block=False)
    assert g["level"] == qg.LEVEL_WARN
    assert g["measured"]["block_cue_count"] == 1


def test_g1_blocks_only_when_enabled_and_ratio_high_enough():
    g = _g1_with_deviations([5000] + [0] * 9, allow_block=True)  # ratio 1.0
    assert g["level"] == qg.LEVEL_BLOCK


def test_g1_respects_block_min_comparable_ratio():
    """>3s 但可比率 0.5 < 0.8 → 只 warn，不能 block（低可比时无法证明不是错配）。"""
    g = qg.gate_g1_subtitle_drift(
        alignments=[{"shot_id": "1", "base_ms": 0, "matches": [
            {"text": "a", "cue_start_ms": 9000, "matched": True, "coverage": 1.0,
             "seg_start_ms": 0, "seg_end_ms": 800, "deviation_ms": 9000, "usable": True},
            {"text": "b", "cue_start_ms": 0, "matched": False, "coverage": None,
             "seg_start_ms": None, "seg_end_ms": None, "deviation_ms": None, "usable": False},
        ]}],
        allow_block=True,
    )
    assert g["level"] == qg.LEVEL_WARN
    assert round(g["measured"]["comparable_ratio"], 4) == 0.5


def test_g1_unknown_when_no_eligible_cue_and_not_applicable():
    g = qg.gate_g1_subtitle_drift(alignments=[])
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_NO_ELIGIBLE_CUE
    assert g["measured"] is None
    assert g["applicable"] is False


def test_g1_unknown_on_asr_environment_error():
    g = qg.gate_g1_subtitle_drift(alignments=[], asr_error="WhisperModel 加载失败")
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_ASR_ENVIRONMENT
    # W304：overall 改为三态；G1 的 unknown 只让状态变 unknown，不是 blocked
    assert qg.overall_from_gates([g])["status"] == "unknown"


def test_g1_unknown_when_nothing_comparable():
    g = qg.gate_g1_subtitle_drift(
        alignments=[{"shot_id": "1", "base_ms": 0, "matches": [
            {"text": "有台词", "cue_start_ms": 0, "matched": False, "coverage": None,
             "seg_start_ms": None, "seg_end_ms": None, "deviation_ms": None,
             "usable": False},
        ]}],
    )
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_LOW_COMPARABILITY
    assert g["measured"]["comparable_cue_count"] == 0


def test_g1_blank_text_not_counted_as_eligible():
    g = qg.gate_g1_subtitle_drift(
        alignments=[{"shot_id": "1", "base_ms": 0, "matches": [
            {"text": "   ", "cue_start_ms": 0, "matched": False, "coverage": None,
             "seg_start_ms": None, "seg_end_ms": None, "deviation_ms": None, "usable": False},
            {"text": "真台词", "cue_start_ms": 0, "matched": True, "coverage": 1.0,
             "seg_start_ms": 0, "seg_end_ms": 800, "deviation_ms": 0, "usable": True},
        ]}],
    )
    assert g["measured"]["eligible_cue_count"] == 1


def test_g1_median_and_p95_use_nearest_rank():
    g = _g1_with_deviations([100, 200, 300, 400, 5000])
    m = g["measured"]
    assert m["median_deviation_ms"] == 300
    assert m["p95_deviation_ms"] == 5000
    assert m["max_deviation_ms"] == 5000


# ------------------------------------------------------------------- G2 闸门 --

def test_g2_detects_scene_desc_read_aloud():
    """取 W132 真实误念形态：scene_desc 尾部被念出，当拍台词是别的内容。

    注意阈值必须先「与台词无关」才成立——若台词本身与 scene_desc 共用大量
    字词（例如「冷柜结霜」两边都有），line_cov 会 >0.45 而漏判，
    这属于已知的相邻语义混淆，不是闸门 bug（见 qa-calibration.md §误报）。
    """
    segs = [_seg("明天胡邀度劫接不接", 27620),
            _seg("等一下你会说话", 12300)]
    g = qg.gate_g2_scene_desc_misread(
        segments=segs,
        line_texts=["等一下，你会说话？你是妖修？"],
        scene_desc="水獭探头问明天狐妖渡劫接不接。",
    )
    assert g["level"] == qg.LEVEL_WARN
    assert g["measured"]["misread_segment_count"] >= 1
    assert "明天胡邀度劫接不接" in g["measured"]["examples"][0].replace(" ", "")
    assert g["id"] == "G2"


def test_g2_clean_when_only_dialogue_spoken():
    segs = [_seg("这冷柜结霜结得跟考场答题卡似的", 0)]
    g = qg.gate_g2_scene_desc_misread(
        segments=segs, line_texts=["这冷柜结霜结得跟考场答题卡似的"],
        scene_desc="周游走进便利店，冷柜异常结霜。",
    )
    assert g["level"] == qg.LEVEL_OK
    assert g["measured"]["misread_segment_count"] == 0


def test_g2_unknown_without_segments():
    g = qg.gate_g2_scene_desc_misread(segments=None, line_texts=["x"], scene_desc="y")
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_ASR_ENVIRONMENT


def test_g2_unknown_without_scene_desc():
    g = qg.gate_g2_scene_desc_misread(segments=[_seg("随便一句", 0)],
                                     line_texts=["随便一句"], scene_desc="")
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_SCENE_DESC_UNAVAILABLE


def test_g2_never_blocks_even_with_many_misreads():
    segs = [_seg("周游走进便利店冷柜异常结霜", i * 1000) for i in range(5)]
    g = qg.gate_g2_scene_desc_misread(
        segments=segs, line_texts=["无关台词"],
        scene_desc="周游走进便利店，冷柜异常结霜。")
    assert g["level"] in (qg.LEVEL_OK, qg.LEVEL_WARN)


# ------------------------------------------------------------------- G3 闸门 --

def _probe(**kw):
    base = {"video_seconds": 120.041, "audio_seconds": 120.0,
            "has_audio": True, "width": 720, "height": 1280,
            "video_codec": "h264", "audio_codec": "aac", "bit_rate": 1200000}
    base.update(kw)
    return base


def test_g3_ok_on_clean_media():
    g = qg.gate_g3_av_spec(probe=_probe())
    assert g["level"] == qg.LEVEL_OK
    assert g["measured"]["delta_seconds"] == pytest.approx(0.041, abs=0.001)
    assert g["metric"] == "av_duration_delta_seconds"


def test_g3_warn_between_03_and_1s():
    g = qg.gate_g3_av_spec(probe=_probe(audio_seconds=119.4))
    assert g["level"] == qg.LEVEL_WARN
    assert "av_delta_warn" in g["measured"]["reasons"]


def test_g3_block_over_1s():
    g = qg.gate_g3_av_spec(probe=_probe(audio_seconds=118.0))
    assert g["level"] == qg.LEVEL_BLOCK
    assert "av_delta_block" in g["measured"]["reasons"]


def test_g3_block_when_audio_stream_missing():
    g = qg.gate_g3_av_spec(probe=_probe(has_audio=False, audio_seconds=0.0))
    assert g["level"] == qg.LEVEL_BLOCK
    assert "missing_audio_stream" in g["measured"]["reasons"]


def test_g3_unknown_when_probe_missing():
    g = qg.gate_g3_av_spec(probe=None)
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_PROBE_UNAVAILABLE
    # 契约：G3 unknown 必须按 blocking 处理（W304：status=blocked）
    assert qg.overall_from_gates([g])["status"] == "blocked"


def test_g3_unknown_when_durations_unparsable():
    g = qg.gate_g3_av_spec(probe={"video_seconds": "abc", "audio_seconds": 1.0})
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_PROBE_UNAVAILABLE


def test_g3_warns_on_resolution_mismatch_only_when_expected_given():
    g = qg.gate_g3_av_spec(probe=_probe(),
                           threshold={**qg.DEFAULT_G3_THRESHOLD,
                                      "expected_width": 1080, "expected_height": 1920})
    assert g["level"] == qg.LEVEL_WARN
    assert "width_mismatch" in g["measured"]["reasons"]


def test_g3_warns_on_low_bit_rate():
    g = qg.gate_g3_av_spec(probe=_probe(bit_rate=100000),
                           threshold={**qg.DEFAULT_G3_THRESHOLD, "min_bit_rate": 500000})
    assert g["level"] == qg.LEVEL_WARN
    assert "bit_rate_low" in g["measured"]["reasons"]


# ------------------------------------------------------------------- G5 闸门 --

def test_parse_freezedetect_spans():
    stderr = ("[freezedetect @ 0x1] lavfi.freeze_start: 3.04\n"
              "[freezedetect @ 0x1] lavfi.freeze_duration: 2.10\n"
              "[freezedetect @ 0x1] lavfi.freeze_end: 5.14\n")
    rows = qg.parse_freezedetect(stderr)
    assert len(rows) == 1
    assert rows[0]["start_s"] == pytest.approx(3.04, abs=0.001)
    assert rows[0]["duration_s"] == pytest.approx(2.10, abs=0.001)


def test_parse_freezedetect_ignores_garbage():
    assert qg.parse_freezedetect("") == []
    assert qg.parse_freezedetect("freeze_start: not-a-number") == []


def test_g5_ok_when_frames_match_and_no_freeze():
    g = qg.gate_g5_frames_freeze(
        probe={"nb_read_frames": 2881, "duration_seconds": 120.041667,
               "r_frame_rate": "24/1"},
        freeze_spans=[],
    )
    assert g["level"] == qg.LEVEL_OK
    assert g["measured"]["frame_delta"] == 0


def test_g5_warn_on_frame_count_mismatch():
    g = qg.gate_g5_frames_freeze(
        probe={"nb_read_frames": 2600, "duration_seconds": 120.0, "r_frame_rate": "24/1"},
        freeze_spans=[],
    )
    assert g["level"] == qg.LEVEL_WARN
    assert "frame_count_mismatch" in g["measured"]["reasons"]


def test_g5_warn_on_long_freeze():
    g = qg.gate_g5_frames_freeze(
        probe={"nb_read_frames": 2880, "duration_seconds": 120.0, "r_frame_rate": "24/1"},
        freeze_spans=[{"start_s": 10.0, "end_s": 13.5, "duration_s": 3.5}],
    )
    assert g["level"] == qg.LEVEL_WARN
    assert "freeze_detected" in g["measured"]["reasons"]


def test_g5_short_freeze_is_ok():
    g = qg.gate_g5_frames_freeze(
        probe={"nb_read_frames": 2880, "duration_seconds": 120.0, "r_frame_rate": "24/1"},
        freeze_spans=[{"start_s": 10.0, "end_s": 10.5, "duration_s": 0.5}],
    )
    assert g["level"] == qg.LEVEL_OK


def test_g5_never_blocks():
    g = qg.gate_g5_frames_freeze(probe={}, freeze_spans=[])
    assert g["level"] in (qg.LEVEL_UNKNOWN, qg.LEVEL_WARN, qg.LEVEL_OK)
    assert g["level"] != qg.LEVEL_BLOCK


def test_g5_unknown_without_probe():
    g = qg.gate_g5_frames_freeze(probe=None)
    assert g["level"] == qg.LEVEL_UNKNOWN
    assert g["error_kind"] == qg.ERROR_FRAME_INPUT_UNAVAILABLE


# -------------------------------------------------------------- 报告聚合 --

def test_overall_none_ratio_when_no_denominator():
    g = qg.gate_g1_subtitle_drift(alignments=[])
    # W304：comparable_ratio 移到报告顶层，不再放在 overall 里
    assert qg.report_comparable_ratio([g]) is None
    assert "comparable_ratio" not in qg.overall_from_gates([g])


def test_overall_flags_unknown_but_not_blocking_for_g1():
    g1 = qg.gate_g1_subtitle_drift(alignments=[], asr_error="boom")
    g3 = qg.gate_g3_av_spec(probe=_probe())
    overall = qg.overall_from_gates([g1, g3])
    assert overall["status"] == "unknown"
    assert overall["missing_items"] == []


def test_overall_blocking_from_g3_alone():
    g3 = qg.gate_g3_av_spec(probe=_probe(audio_seconds=100.0))
    overall = qg.overall_from_gates([g3])
    assert overall["status"] == "blocked"


def test_overall_ratio_is_cue_weighted_not_averaged():
    """两镜 1/1 与 1/9：按 cue 加权 = 2/10 = 0.2，不能平均成 (1.0+0.111)/2。"""
    # shot a: 1 可比 / 1 条；shot b: 1 可比 / 9 条 → 2/10
    g = qg.gate_g1_subtitle_drift(
        alignments=[
            {"shot_id": "a", "base_ms": 0, "matches": [
                {"text": "x", "cue_start_ms": 0, "matched": True, "coverage": 1.0,
                 "seg_start_ms": 0, "seg_end_ms": 1, "deviation_ms": 0, "usable": True}]},
            {"shot_id": "b", "base_ms": 0, "matches": (
                [{"text": "y", "cue_start_ms": 0, "matched": True, "coverage": 1.0,
                  "seg_start_ms": 0, "seg_end_ms": 1, "deviation_ms": 0, "usable": True}]
                + [{"text": "z", "cue_start_ms": 0, "matched": False, "coverage": None,
                    "seg_start_ms": None, "seg_end_ms": None, "deviation_ms": None,
                    "usable": False}] * 8)},
        ],
    )
    assert round(g["measured"]["comparable_ratio"], 4) == 0.2
    assert qg.comparable_ratio_of(g) == 0.2


def test_schema_version_and_gate_ids():
    assert qg.SCHEMA_VERSION == "drama-qa/v1"
    assert set(qg.GATE_IDS) == {"G1", "G2", "G3", "G5"}
    assert qg.DEFAULT_G1_THRESHOLD == {"warn_ms": 1500, "block_ms": 3000,
                                       "block_min_comparable_ratio": 0.8}

def test_g2_segment_normalized_handles_long_scene_desc():
    """scene_desc 很长、误念只出在尾部时，也必须能命中（段归一，不是描述归一）。"""
    desc = ("周游走进便利店，冷柜异常结霜，蓝光刺眼。他听见冷柜里传来水獭妖的求救声，"
            "犹豫后凑近，水獭从冷柜缝隙探出脑袋，开口就是帮帮忙，我请你吃关东煮。"
            "水獭探头问明天狐妖渡劫接不接。")
    segs = [_seg("明天狐妖渡劫接不接", 27620)]
    g = qg.gate_g2_scene_desc_misread(
        segments=segs, line_texts=["等一下，你会说话？你是妖修？"], scene_desc=desc)
    assert g["level"] == qg.LEVEL_WARN
    assert g["measured"]["misread_segment_count"] == 1


def test_g2_does_not_flag_pure_dialogue_segment():
    desc = "周游走进便利店，冷柜异常结霜，蓝光刺眼。"
    segs = [_seg("我请你吃关东煮", 10000)]
    g = qg.gate_g2_scene_desc_misread(
        segments=segs, line_texts=["帮帮忙，我请你吃关东煮。"], scene_desc=desc)
    assert g["level"] == qg.LEVEL_OK


# ------------------------------------------------- W304：三态 + 缺件优先 --

def test_overall_defective_wins_over_missing():
    """产品口径：判定顺序「先坏后缺」——有 defective/阻断就是 blocked，不是 incomplete。"""
    g3 = qg.gate_g3_av_spec(probe=_probe(audio_seconds=100.0))
    assert qg.overall_from_gates([g3])["status"] == "blocked"
    overall = qg.overall_from_gates(
        [g3], missing_items=[{"kind": "shot_video", "expected": 8, "actual": 6}],
    )
    assert overall["status"] == "blocked"
    # 只有缺件（无阻断）才是 incomplete
    only_missing = qg.overall_from_gates(
        [], items=[{"kind": "subtitle", "state": "missing"}],
    )
    assert only_missing["status"] == "incomplete"
    # defective 单项即使没有闸门也是 blocked
    defective = qg.overall_from_gates(
        [], items=[{"kind": "final_video", "state": "defective"}],
    )
    assert defective["status"] == "blocked"
    # unverifiable（无法确认）不是 pass
    unver = qg.overall_from_gates(
        [], items=[{"kind": "archive", "state": "unverifiable"}],
    )
    assert unver["status"] == "incomplete"
    assert unver["missing_items"][0]["kind"] == "archive"


def test_overall_pass_and_legacy_status_mapping():
    good = qg.gate_g3_av_spec(probe=_probe())
    assert qg.overall_from_gates([good])["status"] == "pass"
    # 旧报告（W304 之前）仍能映射，不得当 pass 放行未知
    assert qg.overall_status({"blocking": True, "unknown": False}) == "blocked"
    assert qg.overall_status({"blocking": False, "unknown": True}) == "unknown"
    assert qg.overall_status({"blocking": False, "unknown": False}) == "pass"
    assert qg.overall_status({}) == "unknown"
    assert qg.overall_status(None) == "unknown"

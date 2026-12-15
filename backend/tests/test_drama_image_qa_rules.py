"""IQ1–IQ6 确定性图像质检规则的单测（不依赖生产数据、不调模型、不装新依赖）。

设计：绝大多数用例直接构造 numpy 数组测纯函数，不需要图片文件；
涉及 IO（`probe_image` / `decode_rgb24`）的用例在临时目录用 ffmpeg 生成极小的
纯色/渐变 PNG，缺 ffmpeg 时 skip（本环境已确认有 ffmpeg）。
"""
from __future__ import annotations

import shutil
import subprocess

import numpy as np
import pytest

from backend.app.services.drama import image_qa_rules as R

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
CONTRACT_KEYS = {"id", "level", "metric", "threshold", "measured", "evidence_path",
                 "error_kind", "applicable"}


# ---------------------------------------------------------------- fixtures --

def solid(value: int, h: int = 64, w: int = 64) -> np.ndarray:
    return np.full((h, w, 3), value, dtype=np.uint8)


def noise(h: int = 64, w: int = 64, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)


def gradient(h: int = 64, w: int = 64) -> np.ndarray:
    ramp = np.linspace(0, 255, w, dtype=np.float32)
    return np.tile(ramp, (h, 1))[:, :, None].repeat(3, axis=2).astype(np.uint8)


def make_png(path, size: str = "96x64", color: str = "green") -> str:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", f"color=c={color}:s={size}", "-frames:v", "1", str(path)],
                   check=True)
    return str(path)


# ------------------------------------------------------------------ 契约 --

def assert_gate_shape(gate: dict) -> None:
    assert CONTRACT_KEYS <= set(gate), gate
    assert gate["level"] in (R.LEVEL_OK, R.LEVEL_WARN, R.LEVEL_BLOCK, R.LEVEL_UNKNOWN)
    assert isinstance(gate["threshold"], dict)
    if gate["level"] == R.LEVEL_UNKNOWN:
        assert gate["measured"] is None and gate["error_kind"]


def test_schema_and_rule_ids():
    assert R.SCHEMA_VERSION == "drama-image-qa/v1"
    assert R.RULE_IDS == ("IQ1_spec", "IQ2_dark_blown", "IQ3_blur",
                          "IQ4_color", "IQ5_duplicate", "IQ6_text_regions")
    assert R.WEAK_RULE_IDS == ("IQ6_text_regions",)


def test_gate_unknown_requires_error_kind():
    with pytest.raises(ValueError):
        R._gate("IX", R.LEVEL_UNKNOWN, metric="m", threshold={}, measured=None)


def test_gate_measured_none_only_for_unknown():
    with pytest.raises(ValueError):
        R._gate("IX", R.LEVEL_OK, metric="m", threshold={}, measured=None)


# ------------------------------------------------------------ IQ1 规格 --

def test_spec_missing_file_is_block():
    gate = R.check_spec({"exists": False, "bytes": 0, "width": 0, "height": 0,
                         "decodable": False})
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_BLOCK
    assert gate["error_kind"] == R.ERROR_DECODE


def test_spec_zero_bytes_is_block():
    gate = R.check_spec({"exists": True, "bytes": 0, "width": 0, "height": 0,
                         "decodable": False})
    assert gate["level"] == R.LEVEL_BLOCK


def test_spec_undecodable_is_block():
    gate = R.check_spec({"exists": True, "bytes": 200_000, "width": 0, "height": 0,
                         "decodable": False})
    assert gate["level"] == R.LEVEL_BLOCK


def test_spec_normal_portrait_ok():
    gate = R.check_spec({"exists": True, "bytes": 2_000_000, "width": 832, "height": 1472,
                         "decodable": True, "sha256": "x"})
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_OK
    assert gate["measured"]["aspect_ok"] is True


def test_spec_landscape_ok():
    gate = R.check_spec({"exists": True, "bytes": 200_000, "width": 1344, "height": 756,
                         "decodable": True})
    assert gate["level"] == R.LEVEL_OK


def test_spec_odd_aspect_is_warn():
    gate = R.check_spec({"exists": True, "bytes": 200_000, "width": 800, "height": 400,
                         "decodable": True})
    assert gate["level"] == R.LEVEL_WARN
    assert gate["measured"]["aspect_ok"] is False


def test_spec_too_small_is_warn():
    gate = R.check_spec({"exists": True, "bytes": 50_000, "width": 128, "height": 227,
                         "decodable": True})
    assert gate["level"] == R.LEVEL_WARN


def test_spec_threshold_override():
    gate = R.check_spec({"exists": True, "bytes": 200_000, "width": 800, "height": 400,
                         "decodable": True},
                        threshold={"allowed_aspects": (2.0,), "aspect_tol": 0.01})
    assert gate["level"] == R.LEVEL_OK


# ------------------------------------------------------ IQ2 黑屏/过曝 --

def test_dark_all_black_is_warn():
    a = solid(0)
    gate = R.check_dark_blown(R.to_gray(a), a)
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_WARN
    assert gate["metric"] == "near_black"


def test_dark_all_white_is_warn():
    a = solid(255)
    gate = R.check_dark_blown(R.to_gray(a), a)
    assert gate["level"] == R.LEVEL_WARN
    assert gate["metric"] == "overexposed"


def test_dark_normal_image_ok():
    a = gradient()
    gate = R.check_dark_blown(R.to_gray(a), a)
    assert gate["level"] == R.LEVEL_OK


def test_dark_night_scene_below_threshold_not_flagged():
    """标定回归：评测集最暗一张灰度均值 17.87（正常夜景），阈值必须低于它。"""
    a = solid(18)
    gate = R.check_dark_blown(R.to_gray(a), a)
    assert gate["level"] == R.LEVEL_OK


def test_dark_empty_input_unknown():
    gate = R.check_dark_blown(np.zeros((0, 0), dtype=np.float32), None)
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_UNKNOWN
    assert gate["error_kind"] == R.ERROR_NO_INPUT


# ---------------------------------------------------------------- IQ3 模糊 --

def test_blur_flat_image_is_warn():
    gate = R.check_blur(np.full((64, 64), 128.0, dtype=np.float32))
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_WARN
    assert gate["measured"]["lap_var"] == pytest.approx(0.0, abs=1e-6)


def test_blur_noise_image_ok():
    gate = R.check_blur(R.to_gray(noise()))
    assert gate["level"] == R.LEVEL_OK


def test_blur_gradient_is_low_variance():
    """渐变图（模拟失焦/大面积平滑）拉普拉斯响应接近 0。"""
    gate = R.check_blur(R.to_gray(gradient()))
    assert gate["level"] == R.LEVEL_WARN


def test_blur_too_small_unknown():
    gate = R.check_blur(np.zeros((2, 2), dtype=np.float32))
    assert gate["level"] == R.LEVEL_UNKNOWN


def test_laplacian_variance_monotonic_with_detail():
    low = R.laplacian_variance(R.to_gray(gradient()))
    high = R.laplacian_variance(R.to_gray(noise()))
    assert high > low


# ---------------------------------------------------------------- IQ4 颜色 --

def test_parse_color_words_longest_first():
    exps = R.parse_color_expectations("灰蓝弟子服，墨绿衣带")
    words = [e["word"] for e in exps]
    assert "灰蓝" in words and "墨绿" in words
    assert len(words) == len(set(words))


def test_parse_color_alias_maps_to_canonical():
    exps = R.parse_color_expectations("他穿玄色劲装")
    assert any(e["word"] == "玄色" for e in exps)


def test_parse_color_empty_text():
    assert R.parse_color_expectations("") == []
    assert R.parse_color_expectations("没有颜色的句子") == []


def test_color_present_returns_high_fraction():
    img = np.zeros((32, 32, 3), dtype=np.uint8)
    img[:] = R.COLOR_TABLE["墨绿"]
    lab = R.srgb_to_lab(img)
    exps = R.parse_color_expectations("墨绿长袍")
    gate = R.check_color(lab, exps)
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_OK
    assert gate["measured"]["expected"][0]["presence"] > 0.99


def test_color_absent_is_warn():
    img = np.zeros((32, 32, 3), dtype=np.uint8)
    img[:] = (250, 250, 250)  # 素白
    lab = R.srgb_to_lab(img)
    exps = R.parse_color_expectations("墨绿长袍")
    gate = R.check_color(lab, exps)
    assert gate["level"] == R.LEVEL_WARN
    assert gate["measured"]["absent"] == ["墨绿"]


def test_color_no_expectation_is_unknown():
    lab = R.srgb_to_lab(solid(128))
    gate = R.check_color(lab, [])
    assert gate["level"] == R.LEVEL_UNKNOWN
    assert gate["error_kind"] == "no_color_expectation"


def test_color_empty_input_unknown():
    gate = R.check_color(np.zeros((0, 0, 3)), R.parse_color_expectations("墨绿"))
    assert gate["level"] == R.LEVEL_UNKNOWN
    assert gate["error_kind"] == R.ERROR_NO_INPUT


def test_srgb_to_lab_white_and_black():
    lab = R.srgb_to_lab(np.array([[[255, 255, 255], [0, 0, 0]]], dtype=np.uint8))
    assert lab[0][0][0] == pytest.approx(100.0, abs=0.5)
    assert lab[0][1][0] == pytest.approx(0.0, abs=0.5)


def test_srgb_to_lab_green_b_channel_negative():
    lab = R.srgb_to_lab(np.array([[[24, 92, 48]]], dtype=np.uint8))
    assert lab[0][0][1] < 0  # a* 为负（偏绿）
    assert lab[0][0][2] > 0  # b* 为正（偏黄）


# ---------------------------------------------------------------- IQ5 复用 --

def test_duplicate_identical_is_warn():
    g = R.downsample_gray(R.to_gray(noise(seed=1)), 64)
    sig = R.thumbnail_signature(g)
    gate = R.check_duplicate(sig, {"other_shot": sig})
    assert_gate_shape(gate)
    assert gate["level"] == R.LEVEL_WARN
    assert gate["measured"]["hits"][0]["key"] == "other_shot"


def test_duplicate_different_image_ok():
    sig_a = R.thumbnail_signature(R.downsample_gray(R.to_gray(noise(seed=1)), 64))
    sig_b = R.thumbnail_signature(R.downsample_gray(R.to_gray(noise(seed=2)), 64))
    gate = R.check_duplicate(sig_a, {"other": sig_b})
    assert gate["level"] == R.LEVEL_OK


def test_duplicate_no_references_ok():
    sig = R.thumbnail_signature(R.downsample_gray(R.to_gray(noise()), 64))
    gate = R.check_duplicate(sig, {})
    assert gate["level"] == R.LEVEL_OK
    assert gate["measured"]["compared"] == 0


def test_duplicate_missing_signature_unknown():
    gate = R.check_duplicate({}, {"other": {"thumb": np.zeros((64, 64))}})
    assert gate["level"] == R.LEVEL_UNKNOWN
    assert gate["error_kind"] == R.ERROR_NO_INPUT


def test_hamming64_same_and_different():
    assert R.hamming64(0b1010, 0b1010) == 0
    assert R.hamming64(0b1010, 0b0101) == 4
    assert R.hamming64(0, (1 << 64) - 1) == 64


def test_dhash64_deterministic():
    g = R.downsample_gray(R.to_gray(noise(seed=3)), 64)
    assert R.dhash64(g) == R.dhash64(g)


def test_duplicate_threshold_override():
    sig_a = R.thumbnail_signature(R.downsample_gray(R.to_gray(noise(seed=1)), 64))
    sig_b = R.thumbnail_signature(R.downsample_gray(R.to_gray(noise(seed=2)), 64))
    gate = R.check_duplicate(sig_a, {"x": sig_b},
                             threshold={"hamming_max": 64, "mae_max": 999.0})
    assert gate["level"] == R.LEVEL_WARN


# ------------------------------------------------------------ IQ6 文字区 --

def test_text_region_dense_edges_suspect():
    """棋盘格 = 极密边缘，作「疑似文字区」的正向 fixture。"""
    h = w = 64
    grid = (np.indices((h, w)).sum(axis=0) % 2) * 200
    gate = R.check_text_regions(grid.astype(np.float32),
                                threshold={"edge_frac_min": 0.05})
    assert_gate_shape(gate)
    assert gate["measured"]["suspect_text_region"] is True
    assert gate["measured"]["weak_signal"] is True


def test_text_region_flat_not_suspect():
    gate = R.check_text_regions(np.full((64, 64), 120.0, dtype=np.float32))
    assert gate["measured"]["suspect_text_region"] is False


def test_text_region_never_warn_or_block():
    """弱信号铁律：无论密度多高都不能输出 warn/block（不参与拦截）。"""
    grid = (np.indices((64, 64)).sum(axis=0) % 2) * 255
    gate = R.check_text_regions(grid.astype(np.float32),
                                threshold={"edge_frac_min": 0.0})
    assert gate["level"] == R.LEVEL_OK
    assert gate["measured"]["weak_signal"] is True


def test_text_region_empty_unknown():
    gate = R.check_text_regions(np.zeros((0, 0), dtype=np.float32))
    assert gate["level"] == R.LEVEL_UNKNOWN


# ---------------------------------------------------------------- 汇总 --

def test_overall_block_from_spec_only():
    gate = R.check_spec({"exists": False, "bytes": 0})
    assert R.overall_from_rules([gate])["blocking"] is True


def test_overall_warn_lists_fired_ids():
    a = solid(0)
    gates = [R.check_dark_blown(R.to_gray(a), a),
             R.check_blur(np.full((64, 64), 100.0, dtype=np.float32))]
    overall = R.overall_from_rules(gates)
    assert overall["warn"] is True and overall["blocking"] is False
    assert set(overall["fired"]) == {"IQ2_dark_blown", "IQ3_blur"}


def test_overall_ignores_weak_rule_in_fired():
    grid = (np.indices((64, 64)).sum(axis=0) % 2) * 200
    gates = [R.check_text_regions(grid.astype(np.float32),
                                  threshold={"edge_frac_min": 0.0})]
    overall = R.overall_from_rules(gates)
    assert overall["fired"] == [] and overall["warn"] is False


def test_overall_all_ok():
    gates = [R.check_spec({"exists": True, "bytes": 2_000_000, "width": 832,
                           "height": 1472, "decodable": True})]
    overall = R.overall_from_rules(gates)
    assert overall == {"blocking": False, "warn": False, "unknown": False, "fired": []}


def test_gate_status_alias():
    gate = R.check_spec({"exists": False})
    assert R.gate_status(gate) == gate["level"]


# ------------------------------------------------------------ IO（ffmpeg）--

@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_decode_rgb24_real_png(tmp_path):
    p = make_png(tmp_path / "green.png", "96x64", "green")
    arr = R.decode_rgb24(p, width=48)
    assert arr.ndim == 3 and arr.shape[2] == 3 and arr.dtype == np.uint8
    assert arr.shape[1] == 48
    assert arr.shape[0] % 2 == 0


@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_probe_image_real_png(tmp_path):
    p = make_png(tmp_path / "a.png", "96x64", "black")
    probe = R.probe_image(p)
    assert probe["exists"] is True and probe["decodable"] is True
    assert (probe["width"], probe["height"]) == (96, 64)
    assert probe["bytes"] > 0 and len(probe["sha256"]) == 64


@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_decode_missing_file_raises(tmp_path):
    with pytest.raises(R.ImageDecodeError) as ei:
        R.decode_rgb24(tmp_path / "nope.png")
    assert ei.value.code == R.ERROR_DECODE


@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_decode_zero_byte_raises(tmp_path):
    p = tmp_path / "empty.png"
    p.write_bytes(b"")
    with pytest.raises(R.ImageDecodeError):
        R.decode_rgb24(p)


@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_run_rules_for_image_end_to_end(tmp_path):
    p = make_png(tmp_path / "b.png", "96x64", "black")
    out = R.run_rules_for_image(p, prompt_text="墨绿长袍")
    assert [g["id"] for g in out["gates"]] == list(R.RULE_IDS)
    for gate in out["gates"]:
        assert_gate_shape(gate)
    # 纯黑图：黑屏命中；颜色期望缺失也命中
    assert out["overall"]["warn"] is True
    assert set(out["overall"]["fired"]) >= {"IQ2_dark_blown", "IQ4_color"}


@pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg")
def test_run_rules_undecodable_all_unknown(tmp_path):
    p = tmp_path / "bad.png"
    p.write_bytes(b"not an image")
    out = R.run_rules_for_image(p)
    levels = {g["id"]: g["level"] for g in out["gates"]}
    assert levels["IQ1_spec"] == R.LEVEL_BLOCK
    assert all(levels[rid] == R.LEVEL_UNKNOWN for rid in R.RULE_IDS if rid != "IQ1_spec")
    assert out["overall"]["blocking"] is True
"""确定性图像质检规则（IQ1–IQ6，不依赖视觉模型、不依赖 PIL/cv2）。

设计文档：`docs/research/drama-2026-12/qa.md`、`verify/w195_vision_qa/report-v3.md`。

适用场景（W209）：视觉模型判准率 46%、误杀 93.5%，已判不合格；这里只做**能确定性判定**的
那部分缺陷，用 numpy + ffmpeg 就能算，零额外依赖、零 API 费用、CPU 毫秒级。

设计约束（不可改）：
- **不装新依赖**：环境 venv 里只有 numpy；图像解码一律 `ffmpeg → rawvideo → numpy.frombuffer`；
- **纯函数**：`check_*` 只接收已解码数据/探测结果，不读 DB、不发请求、不写文件。
  唯一的 IO 在 `probe_image()` / `decode_rgb24()`（显式文档标注），供调用方取数据后再交给 check；
- **字段沿用 `qa_gates` 的 `drama-qa/v1` 形状**：`{id, level, metric, threshold, measured,
  evidence_path, error_kind}` + 非契约键 `applicable`，便于 P4 与 G1/G2/G3/G5 混排；
- **弱信号不参与拦截**：`IQ6_text_regions` 只能提示「这里有疑似文字区」，无法判真伪，
  一律 `level="ok"` + `measured.weak_signal=True`，**不得用于自动重试**；
- **阈值来源必须可追溯**：能标定的写标定值（`CALIBRATION` 常量里记样本与数据），
  没有阳性样本的规则明确写 `positives=0`，不许假装标定过。

规则 → 缺陷类型映射（见 report-v3.md §2）：

| 规则 | 目标缺陷 | 本评测集阳性数 |
|---|---|---|
| IQ1_spec | 0 字节/无法解码/分辨率异常 | 0 |
| IQ2_dark_blown | 近全黑、过曝 | 0 |
| IQ3_blur | 运动模糊/失焦（光学层面） | 0 |
| IQ4_color | prompt 期望色在画面里基本不存在 | 3（costume_color_drift） |
| IQ5_duplicate | 同项目跨镜复用同一张图 | 2 对（89/90、92/93） |
| IQ6_text_regions | 疑似文字/水印区域（仅定位，**不判乱码**） | 7（弱信号） |
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

__all__ = [
    "SCHEMA_VERSION",
    "LEVEL_OK", "LEVEL_WARN", "LEVEL_BLOCK", "LEVEL_UNKNOWN",
    "RULE_IDS", "WEAK_RULE_IDS", "CALIBRATION",
    "DEFAULT_SPEC_THRESHOLD", "DEFAULT_DARK_BLOWN_THRESHOLD",
    "DEFAULT_BLUR_THRESHOLD", "DEFAULT_COLOR_THRESHOLD",
    "DEFAULT_DUPLICATE_THRESHOLD", "DEFAULT_TEXT_REGION_THRESHOLD",
    "ImageDecodeError", "ImageProbeError",
    "probe_image", "decode_rgb24", "to_gray", "downsample_gray",
    "laplacian_variance", "srgb_to_lab",
    "parse_color_expectations", "color_presence_fraction",
    "dhash64", "hamming64", "thumbnail_signature",
    "check_spec", "check_dark_blown", "check_blur", "check_color",
    "check_duplicate", "check_text_regions",
    "gate_status", "overall_from_rules",
    "run_rules_for_image",
]

#: 报告 schema 版本：与 drama-qa/v1 同形，但本模块自成一组规则（IQ），便于混排时区分
SCHEMA_VERSION = "drama-image-qa/v1"

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_BLOCK = "block"
LEVEL_UNKNOWN = "unknown"

RULE_IDS = (
    "IQ1_spec", "IQ2_dark_blown", "IQ3_blur",
    "IQ4_color", "IQ5_duplicate", "IQ6_text_regions",
)
#: 只作提示、**永不参与拦截**的弱信号规则
WEAK_RULE_IDS = ("IQ6_text_regions",)

ERROR_DECODE = "image_decode_failed"
ERROR_PROBE_UNAVAILABLE = "probe_unavailable"
ERROR_NO_INPUT = "image_input_unavailable"

#: 解码统一宽度：所有像素级指标都在这个宽度上算，保证不同分辨率可比较
DECODE_WIDTH = 416


# ---------------------------------------------------------------- 阈值/标定 --

DEFAULT_SPEC_THRESHOLD: dict[str, Any] = {
    # 分镜图正常是 1K 级（832×1472 / 756×1344），低于下面的值视为可疑（不是硬错）
    "min_width": 256,
    "min_height": 256,
    "min_bytes": 4096,
    # 宽高比必须落在允许集合里（9:16、16:9 各 ±0.06）；不在集合里 → warn
    "allowed_aspects": (0.5625, 0.5652, 1.7778, 1.0),
    "aspect_tol": 0.06,
}

DEFAULT_DARK_BLOWN_THRESHOLD: dict[str, Any] = {
    # 灰度均值 < 12 且 97% 像素 < 26 → 近全黑。
    # 标定：评测集 61 张最暗一张均值 17.87（52#，正常夜景），阈值必须低于它才不误杀。
    "dark_mean_max": 12.0,
    "dark_pixel_level": 26,
    "dark_pixel_frac": 0.97,
    # 45% 像素三通道都 ≥ 250 → 过曝
    "blown_level": 250,
    "blown_pixel_frac": 0.45,
}

DEFAULT_BLUR_THRESHOLD: dict[str, Any] = {
    # 3×3 拉普拉斯方差（灰度、统一缩放到 416 宽后的浮点尺度）。
    # 标定：61 张最小 156.5（p0）、p5=332；阈值 120 在语料下界之下，
    # 保证「对现有产物零误报」，同时真·失焦图（通常 <50）仍会被拦下。
    "lap_var_warn": 120.0,
}

DEFAULT_COLOR_THRESHOLD: dict[str, Any] = {
    # 期望色在画面里的像素占比低于此值 → 判「明显不符」
    "min_presence_frac": 0.005,
    # Lab 色距容差（CIE76，ΔE≈25 约等于「同色系」）
    "delta_e": 25.0,
    # 单色描述至少覆盖的像素比（低于此不算有效期望，避免"金色光效"这种小面积误报）
    "min_expect_area": 0.0,
}

DEFAULT_DUPLICATE_THRESHOLD: dict[str, Any] = {
    # 64bit dHash 汉明距离 ≤ 4 且 64×64 灰度 MAE ≤ 6 → 像素级同图复用。
    # 标定：ham=1/mae≤2.7 两对（81/82、92/93）人工核对确为同图复用；
    # 下一档 ham=5–7/mae 5–11 是同场景相似构图（78/79、85/87、86/88），
    # 放宽到 6/10 会把它们误判成复用，故收紧到 4/6。
    "hamming_max": 4,
    "mae_max": 6.0,
}

DEFAULT_TEXT_REGION_THRESHOLD: dict[str, Any] = {
    # 高频边缘像素占比（双轴差分 > 40 的像素比）高于此值 → 「疑似有文字/水印」。
    # 标定：61 张实测 p75=0.1085 → 取 p75 作粗筛阈值（保留前 25% 疑似文字区）。
    # 注意：该指标与「文字乱码」真值 AUC=0.505（等同随机），只能做 OCR 前置定位，不能判真伪。
    "edge_frac_min": 0.1085,
}

#: 阈值来源记录（每条规则在评测集上的实测分布，见 report-v3.md §3）
CALIBRATION: dict[str, Any] = {
    "IQ1_spec": {"positives": 0, "source": "无阳性样本；阈值取分镜图正常规格的保守下界"},
    "IQ2_dark_blown": {"positives": 0, "source": "无阳性样本；阈值取「肉眼可辨黑屏/白屏」的经验值"},
    "IQ3_blur": {"positives": 0,
                 "source": "无光学模糊样本（p0=156.5 / p5=332，阈值 120 在语料下界之下）；"
                           "「糊/崩」实为语义崩坏，拉普拉斯方差反而偏高，本规则抓不到"},
    "IQ4_color": {"positives": 3,
                  "source": "26/41/48 costume_color_drift；实测「期望色缺失」阈值 0.005 与"
                            "「服装主色漂移」不是同一回事，precision 极低（见 report-v3.md §3.4）"},
    "IQ5_duplicate": {"positives": 4,
                      "source": "81/82、92/93 两对像素级同图复用（81/82 已看图确认；"
                                "92/93 为 ham=1、mae=2.7）"},
    "IQ6_text_regions": {"positives": 7,
                         "source": "仅弱提示；阈值取语料 p75=0.1085 作粗筛；"
                                   "边缘密度 vs 文字乱码真值 AUC=0.505（无区分力）"},
}


# ------------------------------------------------------------------ 异常 --

class ImageDecodeError(RuntimeError):
    """图片无法解码（ffmpeg 失败或输出为空）。`code` 与契约的 error_kind 对齐。"""
    code = ERROR_DECODE

    def __init__(self, path: str | Path, detail: str = "") -> None:
        self.path = str(path)
        self.detail = detail[:400]
        super().__init__(f"图片解码失败: {self.path} {self.detail}".strip())


class ImageProbeError(RuntimeError):
    code = ERROR_PROBE_UNAVAILABLE

    def __init__(self, path: str | Path, detail: str = "") -> None:
        self.path = str(path)
        self.detail = detail[:400]
        super().__init__(f"图片探测失败: {self.path} {self.detail}".strip())


# ---------------------------------------------------------------- IO 层 --

def probe_image(path: str | Path) -> dict:
    """探测图片基本信息（**IO**）：{width, height, bytes, sha256, decodable}。

    `decodable` 用 ffprobe 能否读出 1 个视频流判定；文件不存在/0 字节不抛异常，
    由 `check_spec` 判 warn/block（探测本身要能报告「文件坏了」而不是先崩掉）。
    """
    p = Path(path)
    info: dict[str, Any] = {
        "path": str(p), "exists": p.is_file(), "bytes": 0,
        "width": 0, "height": 0, "sha256": "", "decodable": False,
    }
    if not info["exists"]:
        return info
    try:
        info["bytes"] = p.stat().st_size
    except OSError:
        info["bytes"] = 0
    if info["bytes"] <= 0:
        return info
    try:
        info["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        info["sha256"] = ""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(p)],
        capture_output=True, text=True, timeout=30,
    )
    raw = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not raw:
        return info
    try:
        w, h = raw[0].split(",")[:2]
        info["width"], info["height"] = int(w), int(h)
        info["decodable"] = info["width"] > 0 and info["height"] > 0
    except (ValueError, IndexError):
        pass
    return info


def decode_rgb24(path: str | Path, *, width: int = DECODE_WIDTH) -> np.ndarray:
    """用 ffmpeg 解码成 `(H, W, 3) uint8` RGB 数组（**IO**）。

    统一缩放到 `width`（宽高比保持、高度取偶数），让不同分辨率的图可直接比较。
    失败抛 `ImageDecodeError`（不要返回空数组假装成功）。
    """
    p = Path(path)
    if not p.is_file():
        raise ImageDecodeError(p, "文件不存在")
    if p.stat().st_size <= 0:
        raise ImageDecodeError(p, "文件 0 字节")
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(p), "-vf", f"scale={int(width)}:-2",
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, timeout=120,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise ImageDecodeError(p, proc.stderr.decode("utf-8", "replace"))
    buf = np.frombuffer(proc.stdout, dtype=np.uint8)
    if buf.size % 3:
        raise ImageDecodeError(p, f"字节数不是 3 的倍数: {buf.size}")
    h = buf.size // (3 * int(width))
    if h <= 0:
        raise ImageDecodeError(p, f"解码高度为 0（宽 {width}）")
    return buf[: h * int(width) * 3].reshape(h, int(width), 3)


# ---------------------------------------------------------------- 图像基元 --

def to_gray(rgb: np.ndarray) -> np.ndarray:
    """RGB(0–255) → 灰度 float32（Rec.601 权重，与常见实现一致）。"""
    a = np.asarray(rgb)
    if a.ndim == 2:
        return a.astype(np.float32)
    if a.shape[-1] < 3:
        raise ValueError(f"需要 3 通道 RGB，收到 shape={a.shape}")
    f = a[..., :3].astype(np.float32)
    return f[..., 0] * 0.299 + f[..., 1] * 0.587 + f[..., 2] * 0.114


def downsample_gray(gray: np.ndarray, size: int = 64) -> np.ndarray:
    """块平均降采样到 `size×size`（只用 numpy，不依赖 PIL/cv2）。"""
    g = np.asarray(gray, dtype=np.float32)
    if g.ndim != 2:
        raise ValueError("需要二维灰度图")
    h, w = g.shape
    if h <= 0 or w <= 0:
        raise ValueError("空图")
    ys = np.linspace(0, h, size + 1).astype(int)
    xs = np.linspace(0, w, size + 1).astype(int)
    out = np.empty((size, size), dtype=np.float32)
    for i in range(size):
        y0, y1 = ys[i], max(ys[i] + 1, ys[i + 1])
        for j in range(size):
            x0, x1 = xs[j], max(xs[j] + 1, xs[j + 1])
            out[i, j] = g[y0:y1, x0:x1].mean()
    return out


def laplacian_variance(gray: np.ndarray) -> float:
    """3×3 拉普拉斯卷积后的方差（numpy 手写，越模糊越小）。"""
    g = np.asarray(gray, dtype=np.float32)
    if g.ndim != 2:
        raise ValueError("需要二维灰度图")
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = (
        -4.0 * g[1:-1, 1:-1]
        + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    )
    return float(lap.var())


def srgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB(0–255) → CIE Lab(D65)，向量化实现（CIE76 色距用）。"""
    c = np.asarray(rgb, dtype=np.float64)[..., :3] / 255.0
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]], dtype=np.float64)
    xyz = c @ m.T
    white = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
    t = xyz / white
    f = np.where(t > 0.008856, np.cbrt(t), (7.787 * t) + (16.0 / 116.0))
    lab = np.empty_like(f)
    lab[..., 0] = 116.0 * f[..., 1] - 16.0
    lab[..., 1] = 500.0 * (f[..., 0] - f[..., 1])
    lab[..., 2] = 200.0 * (f[..., 1] - f[..., 2])
    return lab


# ---------------------------------------------------------------- 颜色词典 --

#: 中文颜色词 → 参考 sRGB（取该色的中间调，避免极端明暗）
COLOR_TABLE: dict[str, tuple[int, int, int]] = {
    "墨绿": (24, 74, 56),
    "深绿": (24, 74, 56),
    "青绿": (52, 116, 96),
    "孔雀蓝": (30, 90, 130),
    "藏青": (30, 48, 76),
    "靛蓝": (40, 62, 120),
    "灰蓝": (118, 138, 156),
    "月白": (232, 240, 244),
    "素白": (236, 236, 230),
    "雪白": (250, 250, 250),
    "玄色": (28, 28, 32),
    "漆黑": (18, 18, 20),
    "墨色": (32, 32, 36),
    "深青": (36, 72, 78),
    "青色": (96, 158, 168),
    "金色": (196, 158, 62),
    "暗金": (140, 110, 40),
    "鎏金": (200, 166, 74),
    "朱红": (176, 42, 44),
    "绯红": (190, 60, 70),
    "赭石": (150, 90, 56),
    "赭红": (150, 90, 56),
    "土黄": (168, 132, 68),
    "灰白": (208, 208, 204),
    "银灰": (176, 180, 184),
    "深褐": (74, 52, 40),
    "褐色": (108, 76, 52),
}

#: 同义/易混写法（归一化到表内主词）
_COLOR_ALIASES: dict[str, str] = {
    "黑": "玄色", "黑色": "玄色", "玄": "玄色",
    "白": "素白", "白色": "素白",
    "金": "金色", "金黄": "金色", "金光": "金色",
    "红": "朱红", "红色": "朱红",
    "蓝": "靛蓝", "蓝色": "靛蓝",
    "绿": "深绿", "绿色": "深绿",
    "青": "青色",
    "灰": "银灰", "灰色": "银灰",
    "褐": "褐色", "棕": "褐色", "棕色": "褐色",
}


def parse_color_expectations(text: str) -> list[dict]:
    """从文本（prompt/scene_desc/要求）里解析出期望颜色词。

    返回 `[{word, ref_rgb, ref_lab, source}]`，按出现顺序去重。
    只认表内词与别名；**别名不得落在已匹配的词内部**（否则「墨绿长袍」会多解析出
    「深绿」——这是 `绿`→`深绿` 的别名重叠 bug，单测 `test_color_absent_is_warn` 抓到的）。
    """
    s = str(text or "")
    if not s:
        return []
    occupied = [False] * len(s)
    found: list[dict] = []

    def _take(word: str, pos: int, source: str) -> None:
        for i in range(pos, pos + len(word)):
            occupied[i] = True
        found.append({
            "word": word, "ref_rgb": COLOR_TABLE[word],
            "ref_lab": srgb_to_lab(np.array([COLOR_TABLE[word]], dtype=np.float32))[0].tolist(),
            "source": source,
        })

    # 1) 表内词（长词优先，避免「灰蓝」被「灰」抢）
    for w in sorted(COLOR_TABLE.keys(), key=len, reverse=True):
        if w in [f["word"] for f in found]:
            continue
        idx = s.find(w)
        if idx >= 0 and not any(occupied[idx: idx + len(w)]):
            _take(w, idx, "table")
    # 2) 别名：只在未占用区间生效
    for alias in sorted(_COLOR_ALIASES.keys(), key=len, reverse=True):
        canon = _COLOR_ALIASES[alias]
        if canon in [f["word"] for f in found]:
            continue
        idx = 0
        while True:
            idx = s.find(alias, idx)
            if idx < 0:
                break
            if not any(occupied[idx: idx + len(alias)]):
                _take(canon, idx, f"alias:{alias}")
                break
            idx += 1
    return found


def color_presence_fraction(lab_img: np.ndarray, ref_lab: Sequence[float],
                            *, delta_e: float = 25.0) -> float:
    """画面中与参考色 Lab 距离 ≤ delta_e 的像素占比（0–1）。"""
    lab = np.asarray(lab_img, dtype=np.float64)
    ref = np.asarray(list(ref_lab)[:3], dtype=np.float64)
    d = np.sqrt(((lab - ref) ** 2).sum(axis=-1))
    return float((d <= float(delta_e)).mean())


# ---------------------------------------------------------------- 哈希 --

def dhash64(gray: np.ndarray) -> int:
    """64bit 差值哈希：9×8 灰度比较相邻像素，对缩放/压缩稳健。"""
    g = downsample_gray(gray, 9)
    bits = (g[:, 1:] > g[:, :-1]).reshape(-1)
    out = 0
    for b in bits:
        out = (out << 1) | (1 if b else 0)
    return out


def hamming64(a: int, b: int) -> int:
    """两个 64bit 哈希的汉明距离。"""
    return int(bin(int(a) ^ int(b)).count("1"))


def thumbnail_signature(gray: np.ndarray, size: int = 64) -> dict:
    """供跨图比对用的签名：dHash + 64×64 灰度缩略（MAE 用）。"""
    return {"dhash": dhash64(gray), "thumb": downsample_gray(gray, size)}


# ---------------------------------------------------------------- 规则 1 --

def check_spec(
    probe: Mapping[str, Any],
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ1 规格/完整性：0 字节、无法解码 → block；分辨率/宽高比异常 → warn。

    `probe` 来自 `probe_image()`。`decodable=False` 且字节数=0 视为硬失败（block），
    因为这类图无法进入任何后续流程。
    """
    th = dict(DEFAULT_SPEC_THRESHOLD)
    if threshold:
        th.update(threshold)
    size = int(probe.get("bytes") or 0)
    w = int(probe.get("width") or 0)
    h = int(probe.get("height") or 0)
    aspects = [float(x) for x in th["allowed_aspects"]]
    tol = float(th["aspect_tol"])
    aspect = (w / h) if h else 0.0
    aspect_ok = any(abs(aspect - a) <= tol for a in aspects)

    measured = {
        "bytes": size, "width": w, "height": h,
        "aspect": round(aspect, 4), "aspect_ok": aspect_ok,
        "decodable": bool(probe.get("decodable")),
        "sha256": probe.get("sha256") or "",
    }
    if not probe.get("exists"):
        return _gate("IQ1_spec", LEVEL_BLOCK, metric="file_exists", threshold=th,
                     measured=measured, evidence_path=evidence_path,
                     error_kind=ERROR_DECODE)
    if size <= 0:
        return _gate("IQ1_spec", LEVEL_BLOCK, metric="file_bytes", threshold=th,
                     measured=measured, evidence_path=evidence_path,
                     error_kind=ERROR_DECODE)
    if not probe.get("decodable"):
        return _gate("IQ1_spec", LEVEL_BLOCK, metric="decodable", threshold=th,
                     measured=measured, evidence_path=evidence_path,
                     error_kind=ERROR_DECODE)
    warn = (
        size < int(th["min_bytes"])
        or w < int(th["min_width"])
        or h < int(th["min_height"])
        or not aspect_ok
    )
    return _gate("IQ1_spec", LEVEL_WARN if warn else LEVEL_OK, metric="spec_ok",
                 threshold=th, measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 规则 2 --

def check_dark_blown(
    gray: np.ndarray,
    rgb: np.ndarray | None = None,
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ2 近全黑/过曝。过曝判定用 RGB 三通道同时 ≥ blown_level 的像素占比。"""
    th = dict(DEFAULT_DARK_BLOWN_THRESHOLD)
    if threshold:
        th.update(threshold)
    g = np.asarray(gray, dtype=np.float32)
    if g.size == 0:
        return _gate("IQ2_dark_blown", LEVEL_UNKNOWN, metric="gray_stats", threshold=th,
                     measured=None, evidence_path=evidence_path, error_kind=ERROR_NO_INPUT)
    mean = float(g.mean())
    dark_frac = float((g < float(th["dark_pixel_level"])).mean())
    if rgb is not None:
        a = np.asarray(rgb)
        blown_frac = float((a[..., :3] >= int(th["blown_level"])).all(axis=-1).mean())
    else:
        blown_frac = float((g >= float(th["blown_level"])).mean())
    measured = {"gray_mean": round(mean, 2), "dark_frac": round(dark_frac, 4),
                "blown_frac": round(blown_frac, 4)}
    is_dark = mean < float(th["dark_mean_max"]) and dark_frac >= float(th["dark_pixel_frac"])
    is_blown = blown_frac >= float(th["blown_pixel_frac"])
    if is_dark:
        return _gate("IQ2_dark_blown", LEVEL_WARN, metric="near_black", threshold=th,
                     measured=measured, evidence_path=evidence_path)
    if is_blown:
        return _gate("IQ2_dark_blown", LEVEL_WARN, metric="overexposed", threshold=th,
                     measured=measured, evidence_path=evidence_path)
    return _gate("IQ2_dark_blown", LEVEL_OK, metric="exposure_ok", threshold=th,
                 measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 规则 3 --

def check_blur(
    gray: np.ndarray,
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ3 光学模糊（运动模糊/失焦）：拉普拉斯方差低于阈值 → warn。

    注意：**语义崩坏（手部畸形、糊成一团的画风）不在本规则能力范围内**，
    这类图边缘依然丰富，方差偏高。
    """
    th = dict(DEFAULT_BLUR_THRESHOLD)
    if threshold:
        th.update(threshold)
    g = np.asarray(gray, dtype=np.float32)
    if g.size == 0 or g.shape[0] < 3 or g.shape[1] < 3:
        return _gate("IQ3_blur", LEVEL_UNKNOWN, metric="laplacian_variance", threshold=th,
                     measured=None, evidence_path=evidence_path, error_kind=ERROR_NO_INPUT)
    var = laplacian_variance(g)
    measured = {"lap_var": round(var, 2), "decode_width": int(g.shape[1])}
    level = LEVEL_WARN if var < float(th["lap_var_warn"]) else LEVEL_OK
    return _gate("IQ3_blur", level, metric="laplacian_variance", threshold=th,
                 measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 规则 4 --

def check_color(
    lab: np.ndarray,
    expectations: Sequence[Mapping[str, Any]],
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ4 期望色缺失：prompt 里点名的颜色在画面里基本不存在 → warn。

    只判「**不存在**」（presence < min_presence_frac），不判「偏色/色差」——
    后者需要目标区域分割，确定性规则做不了。没有可解析的颜色词 → unknown。
    """
    th = dict(DEFAULT_COLOR_THRESHOLD)
    if threshold:
        th.update(threshold)
    exps = [e for e in (expectations or []) if e.get("ref_lab")]
    if lab is None or np.asarray(lab).size == 0:
        return _gate("IQ4_color", LEVEL_UNKNOWN, metric="color_presence", threshold=th,
                     measured=None, evidence_path=evidence_path, error_kind=ERROR_NO_INPUT)
    if not exps:
        return _gate("IQ4_color", LEVEL_UNKNOWN, metric="color_presence", threshold=th,
                     measured={"expected": []}, evidence_path=evidence_path,
                     error_kind="no_color_expectation")
    rows = []
    absent: list[str] = []
    for e in exps:
        frac = color_presence_fraction(lab, e["ref_lab"], delta_e=float(th["delta_e"]))
        rows.append({"word": e["word"], "presence": round(frac, 5)})
        if frac < float(th["min_presence_frac"]):
            absent.append(e["word"])
    measured = {"expected": rows, "absent": absent}
    level = LEVEL_WARN if absent else LEVEL_OK
    return _gate("IQ4_color", level, metric="expected_color_presence", threshold=th,
                 measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 规则 5 --

def check_duplicate(
    signature: Mapping[str, Any],
    references: Mapping[str, Mapping[str, Any]],
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ5 同图复用：与本项目其它镜的签名比对，命中即 warn。

    `references`：`{shot_key: signature}`（同项目、其它镜）。这条规则判的是
    **「两张图几乎一样」**，至于这算不算缺陷由调用方决定（同场不同镜复用=缺陷；
    同镜不同版本重出=正常，调用方应把同镜变体排除在 references 之外）。
    """
    th = dict(DEFAULT_DUPLICATE_THRESHOLD)
    if threshold:
        th.update(threshold)
    if not signature or "thumb" not in signature:
        return _gate("IQ5_duplicate", LEVEL_UNKNOWN, metric="same_as_other_shot",
                     threshold=th, measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_NO_INPUT)
    thumb = np.asarray(signature["thumb"], dtype=np.float32)
    hits = []
    best: dict[str, Any] = {"key": None, "hamming": None, "mae": None}
    for key, ref in (references or {}).items():
        if not ref or "thumb" not in ref:
            continue
        ham = hamming64(signature["dhash"], ref["dhash"])
        rthumb = np.asarray(ref["thumb"], dtype=np.float32)
        if rthumb.shape != thumb.shape:
            continue
        mae = float(np.abs(thumb - rthumb).mean())
        if best["hamming"] is None or ham < best["hamming"]:
            best = {"key": key, "hamming": ham, "mae": round(mae, 2)}
        if ham <= int(th["hamming_max"]) and mae <= float(th["mae_max"]):
            hits.append({"key": key, "hamming": ham, "mae": round(mae, 2)})
    measured = {"hits": hits, "nearest": best, "compared": len(references or {})}
    level = LEVEL_WARN if hits else LEVEL_OK
    return _gate("IQ5_duplicate", level, metric="same_as_other_shot", threshold=th,
                 measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 规则 6 --

def check_text_regions(
    gray: np.ndarray,
    *,
    threshold: Mapping[str, Any] | None = None,
    evidence_path: str = "",
) -> dict:
    """IQ6 疑似文字/水印区域（**弱信号，不参与拦截**）。

    无 OCR 时只能算高频边缘密度：密度高说明「画面里有大量细密笔画」，可能是有文字的
    招牌/条款/卷纸。它**不能**判断文字是否乱码/错字，`level` 恒为 ok，
    结论写在 `measured.weak_signal=True`，调用方不得据此自动重试。
    """
    th = dict(DEFAULT_TEXT_REGION_THRESHOLD)
    if threshold:
        th.update(threshold)
    g = np.asarray(gray, dtype=np.float32)
    if g.size == 0 or g.shape[0] < 3 or g.shape[1] < 3:
        return _gate("IQ6_text_regions", LEVEL_UNKNOWN, metric="highfre_edge_frac",
                     threshold=th, measured=None, evidence_path=evidence_path,
                     error_kind=ERROR_NO_INPUT)
    gx = np.abs(np.diff(g, axis=1))
    gy = np.abs(np.diff(g, axis=0))
    edge = np.zeros_like(g)
    edge[:, :-1] += gx
    edge[:-1, :] += gy
    frac = float((edge > 40.0).mean())
    measured = {"highfre_edge_frac": round(frac, 5),
                "suspect_text_region": frac >= float(th["edge_frac_min"]),
                "weak_signal": True,
                "note": "只能定位疑似文字区，无法判真伪/乱码；不参与拦截"}
    return _gate("IQ6_text_regions", LEVEL_OK, metric="highfre_edge_frac",
                 threshold=th, measured=measured, evidence_path=evidence_path)


# ---------------------------------------------------------------- 汇总 --

def _gate(
    gate_id: str,
    level: str,
    *,
    metric: str,
    threshold: Mapping[str, Any],
    measured: dict | None,
    evidence_path: str = "",
    error_kind: str | None = None,
) -> dict:
    """按 `drama-qa/v1` 组装一个 rule gate（与 qa_gates._gate 同形）。"""
    if level == LEVEL_UNKNOWN and not error_kind:
        raise ValueError(f"{gate_id}: level=unknown 必须给 error_kind")
    if measured is None and level != LEVEL_UNKNOWN:
        raise ValueError(f"{gate_id}: measured 为 None 只能是 unknown")
    return {
        "id": gate_id,
        "level": level,
        "metric": metric,
        "threshold": _jsonable(threshold),
        "measured": measured,
        "evidence_path": evidence_path or "",
        "error_kind": error_kind,
        "applicable": True,
    }


def _jsonable(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return float(v)
    return v


def gate_status(gate: Mapping[str, Any]) -> str:
    """工作单口径的 `status`（与 `level` 同值）。"""
    return str(gate.get("level") or LEVEL_UNKNOWN)


def overall_from_rules(gates: Sequence[Mapping[str, Any]]) -> dict:
    """汇总规则结果：`{blocking, warn, unknown, fired}`。

    - blocking：任一**非弱信号**规则 level=block（当前只有 IQ1 能产生 block）；
    - warn：任一非弱规则 warn；`fired` 列出命中规则 id；
    - 弱信号（IQ6）不计入 blocking/warn，只在报告里并列。
    """
    actual = [g for g in gates if g.get("applicable", True)]
    strong = [g for g in actual if g.get("id") not in WEAK_RULE_IDS]
    fired = [g["id"] for g in strong if g.get("level") in (LEVEL_WARN, LEVEL_BLOCK)]
    return {
        "blocking": any(g.get("level") == LEVEL_BLOCK for g in strong),
        "warn": any(g.get("level") == LEVEL_WARN for g in strong),
        "unknown": any(g.get("level") == LEVEL_UNKNOWN for g in actual),
        "fired": fired,
    }


# ---------------------------------------------------------------- 编排 --

def run_rules_for_image(
    path: str | Path,
    *,
    prompt_text: str = "",
    references: Mapping[str, Mapping[str, Any]] | None = None,
    decode_width: int = DECODE_WIDTH,
) -> dict:
    """对一张图跑全部规则（**IO 编排层**，供 P4/评测脚本调用）。

    `prompt_text`：该镜的 prompt/scene_desc/要求（用于 IQ4 的颜色词解析）；
    `references`：同项目其它镜的签名（用于 IQ5），没给则 IQ5 返回 unknown。
    返回 `{"gates": [...], "overall": {...}, "probe": {...}}`。
    """
    probe = probe_image(path)
    gates: list[dict] = [check_spec(probe, evidence_path=str(path))]
    if not probe.get("decodable"):
        for rid in ("IQ2_dark_blown", "IQ3_blur", "IQ4_color", "IQ5_duplicate",
                    "IQ6_text_regions"):
            gates.append(_gate(rid, LEVEL_UNKNOWN, metric="image_decode", threshold={},
                               measured=None, evidence_path=str(path),
                               error_kind=ERROR_DECODE))
        return {"gates": gates, "overall": overall_from_rules(gates), "probe": probe}

    rgb = decode_rgb24(path, width=decode_width)
    gray = to_gray(rgb)
    lab = srgb_to_lab(rgb)
    exps = parse_color_expectations(prompt_text)
    sig = thumbnail_signature(gray)
    gates.extend([
        check_dark_blown(gray, rgb, evidence_path=str(path)),
        check_blur(gray, evidence_path=str(path)),
        check_color(lab, exps, evidence_path=str(path)),
        check_duplicate(sig, references or {}, evidence_path=str(path)),
        check_text_regions(gray, evidence_path=str(path)),
    ])
    return {"gates": gates, "overall": overall_from_rules(gates), "probe": probe,
            "signature": sig, "gray": gray}
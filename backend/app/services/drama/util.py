"""漫剧共享工具：稳定 hash（seed 锚）、路径、JSON 安全读写。"""
from __future__ import annotations

import hashlib
import json


def stable_hash(*parts) -> int:
    """确定性 31-bit seed：hash 任意字段，重生成只增 seed_offset 不改其他镜。"""
    raw = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 2_000_000_000


def jload(raw: str | None, default=None):
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return default if default is not None else {}


def jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# 画幅 → 目标像素尺寸（分镜图 / 参考图裁剪 / 合成统一口径）
SIZE_BY_ASPECT = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (1080, 1080)}


def aspect_size(aspect_ratio: str | None) -> tuple[int, int]:
    return SIZE_BY_ASPECT.get(str(aspect_ratio or "9:16"), (720, 1280))


def sha256_short(data: bytes | str, n: int = 12) -> str:
    """内容短 hash：用于幂等键 / seed 锚，让「上游图变了」能被识别。"""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()[:n]


def fit_image_to(data: bytes, width: int, height: int) -> bytes:
    """把任意图等比缩放 + 居中留白到精确像素尺寸（不裁切，避免切头切脚）。

    ffmpeg 不可用或失败时原样返回，调用方不得依赖一定成功。
    """
    import subprocess

    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
                "-vf", (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x141619"),
                "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
            ],
            input=data, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return data
    return proc.stdout if proc.returncode == 0 and proc.stdout else data

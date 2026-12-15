"""图片消息工具（W197）：把本地图片压到视觉预算内并转成 OpenAI 兼容 image_url 片段。

约束：
- **仅接受本地文件路径或 `data:image/...;base64,` 字符串**；拒绝 http(s)/file 等 URL
  （避免把服务端变成任意 URL 抓取器）。
- 长边压到 ≤768（省 token）；用项目已有的 ffmpeg 通道，失败时回退原图并记 warning
  （宁可多花 token，也不能因为转码失败丢掉图片）。
"""
from __future__ import annotations

import base64
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_EDGE = 768
MAX_IMAGES = 2

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)

_MIME_BY_SUFFIX = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".webp": "image/webp"}

_FFMPEG_FILTER = "scale='min({e},iw)':'min({e},ih)':force_original_aspect_ratio=decrease"


def _read_source(src: str | Path) -> bytes:
    """读取图片字节：本地路径或 data URL；其它形式直接拒绝。"""
    text = str(src or "").strip()
    if not text:
        raise ValueError("图片参数为空")
    if text.startswith("data:"):
        header, sep, payload = text.partition(",")
        if not sep or "base64" not in header:
            raise ValueError("只接受 base64 编码的 data URL")
        try:
            return base64.b64decode(payload, validate=False)
        except (ValueError, TypeError) as e:
            raise ValueError(f"data URL 解码失败: {e}") from e
    lowered = text.lower()
    if lowered.startswith(("http://", "https://", "file:", "ftp:")):
        raise ValueError(f"不接受远程图片 URL（只支持本地文件或 data URL）: {text[:80]}")
    path = Path(text)
    if not path.is_file():
        raise ValueError(f"图片文件不存在: {text}")
    return path.read_bytes()


def _mime_of(raw: bytes) -> str:
    for magic, mime in _IMAGE_MAGIC:
        if raw.startswith(magic):
            return mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def downscale_png(raw: bytes, *, max_edge: int = MAX_EDGE) -> bytes:
    """用 ffmpeg 等比缩放到长边 ≤max_edge 并转 PNG；失败原样返回。"""
    if not raw:
        return raw
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
             "-vf", _FFMPEG_FILTER.format(e=int(max_edge)),
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            input=raw, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("[vision] ffmpeg 缩放失败，使用原图: %s: %s", type(e).__name__, e)
        return raw
    if proc.returncode != 0 or not proc.stdout:
        logger.warning("[vision] ffmpeg 缩放失败（exit=%s），使用原图", proc.returncode)
        return raw
    return proc.stdout


def encode_image_data_url(src: str | Path, *, max_edge: int = MAX_EDGE) -> str:
    """本地图片 → `data:image/png;base64,...`（长边 ≤max_edge）。"""
    raw = _read_source(src)
    if not _mime_of(raw):
        raise ValueError(f"不是可识别的图片（支持 PNG/JPEG/WebP）: {str(src)[:120]}")
    scaled = downscale_png(raw, max_edge=max_edge)
    mime = "image/png" if scaled is not raw else (_mime_of(scaled) or "image/png")
    return f"data:{mime};base64," + base64.b64encode(scaled).decode("ascii")


def build_image_parts(images: list[str | Path], *, max_edge: int = MAX_EDGE) -> list[dict]:
    """构造 OpenAI 兼容的 image_url 片段；校验 1–2 张图。"""
    items = [str(x) for x in (images or []) if str(x or "").strip()]
    if not items:
        raise ValueError("至少需要 1 张图片")
    if len(items) > MAX_IMAGES:
        raise ValueError(f"最多支持 {MAX_IMAGES} 张图片，收到 {len(items)} 张")
    return [
        {"type": "image_url", "image_url": {"url": encode_image_data_url(item, max_edge=max_edge)}}
        for item in items
    ]
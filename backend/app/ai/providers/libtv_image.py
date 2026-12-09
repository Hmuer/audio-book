"""LibTV 图片 provider（W71 P0）：本地 CLI 画布 + 多参考图，解决角色一致性。"""
from __future__ import annotations

import hashlib
import logging
import shutil
import tempfile
import uuid
from pathlib import Path

from ...core.config import settings
from ..base import BaseImageProvider
from ..image_context import current_drama_id, current_request_key
from ...services.drama.util import aspect_size, fit_image_to
from .image import _looks_like_image
from .libtv_cli import (
    LibTVCliError, ensure_project_uuid, new_node_name, pick_downloaded,
    run_libtv, watermark_flag,
)

logger = logging.getLogger(__name__)

_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
_UPLOAD_EXISTS_MARKERS = ("已存在", "重复", "exists", "duplicate", "unique", "非唯一")


class LibTVImageProvider(BaseImageProvider):
    """走 `libtv upload` → `node create --run` → `download` 三步命令链。

    `--run` 同步阻塞到终态，本类不再外包轮询；每次调用独立子进程 + 进程组超时清理。
    """

    name = "libtv-image"
    provider = "libtv"

    def __init__(self, model: str, *, drama_id: str | None = None,
                 request_key: str = "") -> None:
        self.model = model
        self.drama_id = drama_id or current_drama_id()
        self.request_key = request_key or current_request_key()

    def supports_ref_images(self) -> bool:
        return True

    def ref_image_channel(self) -> str | None:
        return "libtv"

    def _fit_ref(self, data: bytes, aspect: str) -> bytes:
        w, h = aspect_size(aspect)
        return fit_image_to(data, w, h)

    async def _upload_ref(self, work: Path, data: bytes, aspect: str, index: int) -> str:
        fitted = self._fit_ref(data, aspect)
        digest = hashlib.sha256(fitted).hexdigest()[:12]
        # 画布节点名需唯一；重复内容若同名上传，--left 会指向歧义节点，故带随机后缀
        name = f"ab_ref_{digest}_{uuid.uuid4().hex[:6]}"
        path = work / f"ref_{index}_{digest}.png"
        path.write_bytes(fitted)
        try:
            await run_libtv(
                ["upload", name, "-f", str(path), "-p", self.project_uuid],
                timeout=180,
            )
        except LibTVCliError as e:
            # 同一内容重复上传时 CLI 可能因节点名唯一而拒绝；视为已存在即可
            if any(m in str(e) for m in _UPLOAD_EXISTS_MARKERS):
                logger.info("[libtv] 参考图已存在，复用节点 %s", name)
            else:
                raise
        return name

    async def generate(
        self, prompt: str, *, aspect_ratio: str = "9:16",
        negative_prompt: str = "", ref_images: list[bytes] | None = None,
    ) -> bytes:
        self.project_uuid = await ensure_project_uuid(self.drama_id)
        work = Path(tempfile.mkdtemp(prefix="libtv_img_"))
        try:
            ref_names: list[str] = []
            for i, raw in enumerate(ref_images or []):
                if not raw:
                    continue
                ref_names.append(await self._upload_ref(work, raw, aspect_ratio, i))

            node_name = new_node_name("ab_img", self.drama_id or "", self.request_key)
            full_prompt = prompt
            if (negative_prompt or "").strip():
                full_prompt = f"{prompt}\n负向要求（不要出现）：{negative_prompt.strip()}"
            args = [
                "node", "create", node_name, "-t", "image",
                "-p", self.project_uuid,
                "-s", f"model={self.model}",
                "-s", f"ratio={aspect_ratio}",
                # General Image 3 的 schema 字段是 resolution（1K/2K/4K/8K），不是 quality；
                # 传 quality 会留在顶层未知参数里，settings.resolution 仍用默认 2K。
                "-s", f"resolution={settings.LIBTV_IMAGE_QUALITY or '1K'}",
                "--prompt", full_prompt,
            ]
            if ref_names:
                # CLI 新建图片节点默认 text2image；带参考图入边时必须显式切图生图模式，
                # 否则 CLI 校验报「图片生成节点须为图生图模式（params.modeType=image2image）」
                args += ["-s", "modeType=image2image"]
            if ref_names:
                # CLI 新建图片节点默认 text2image；带参考图入边时必须显式切图生图模式
                args += ["-s", "modeType=image2image"]
            for name in ref_names:
                args += ["--left", name]
            args += ["--run"]
            timeout = float(getattr(settings, "LIBTV_IMAGE_TIMEOUT_SECONDS", 300) or 300)
            await run_libtv(args, timeout=timeout)

            out_dir = work / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            await run_libtv(
                ["download", "-n", node_name, "-p", self.project_uuid,
                 "-o", str(out_dir), "--watermark", await watermark_flag()],
                timeout=180,
            )
            path = pick_downloaded(out_dir, kinds=_IMAGE_SUFFIXES)
            data = path.read_bytes()
            if not _looks_like_image(data):
                raise LibTVCliError("LibTV 下载的产物不是有效图片（PNG/JPEG/WebP）")
            logger.info(
                "[libtv] 图片生成完成 drama=%s model=%s refs=%d bytes=%d",
                (self.drama_id or "")[:8], self.model, len(ref_names), len(data),
            )
            return data
        finally:
            shutil.rmtree(work, ignore_errors=True)

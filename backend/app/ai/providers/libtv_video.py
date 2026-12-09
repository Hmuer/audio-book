"""LibTV 视频 provider（W71 P1）：本地 CLI 画布 --run 同步出片，异步任务包装。

视频很长（数十分钟），`submit` 不阻塞事件循环：起 asyncio 后台任务跑 CLI，
`poll` 只读内存状态；`download` 把后台任务落好的 MP4 拷贝到 drama 产物目录。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import tempfile
import uuid
from pathlib import Path

from ...core.config import settings
from ..base import BaseVideoProvider
from ..image_context import current_drama_id
from ...services.drama.util import aspect_size, fit_image_to
from .libtv_cli import (
    LibTVCliError, ensure_project_uuid, new_node_name, pick_downloaded,
    run_libtv, watermark_flag,
)

logger = logging.getLogger(__name__)

_VIDEO_SUFFIXES = (".mp4", ".mov")
_TASKS: dict[str, dict] = {}
_BG: set[asyncio.Task] = set()


def _ratio_for(width: int, height: int) -> str:
    if not width or not height:
        return "9:16"
    r = width / height
    if r < 0.85:
        return "9:16"
    if r > 1.15:
        return "16:9"
    return "1:1"


def _probe_size(path: str) -> tuple[int, int]:
    """ffprobe 取首帧尺寸；失败返回 (0,0)（后续按 9:16 处理）。"""
    import subprocess
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", path],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = proc.stdout.strip().split("x")
            return int(parts[0]), int(parts[1])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 0, 0


class LibTVVideoProvider(BaseVideoProvider):
    name = "libtv-video"
    provider = "libtv"

    def __init__(self, model: str, *, drama_id: str | None = None) -> None:
        self.model = model
        self.drama_id = drama_id or current_drama_id()

    async def submit(
        self, prompt: str, image_path: str | None = None, seconds: int = 5,
        *, idem_key: str | None = None, **kwargs,
    ) -> str:
        if not self.drama_id:
            raise LibTVCliError("LibTV 视频通道需要 drama 项目上下文")
        task_id = f"libtv_{uuid.uuid4().hex[:16]}"
        _TASKS[task_id] = {"status": "pending", "path": "", "error": ""}
        task = asyncio.create_task(
            self._run(task_id, prompt, image_path, int(seconds or 5), idem_key or ""),
            name=f"libtv_video:{task_id}",
        )
        _BG.add(task)
        task.add_done_callback(_BG.discard)
        return task_id

    async def _run(self, task_id: str, prompt: str, image_path: str | None,
                   seconds: int, idem_key: str) -> None:
        state = _TASKS[task_id]
        work = Path(tempfile.mkdtemp(prefix="libtv_vid_"))
        try:
            project_uuid = await ensure_project_uuid(self.drama_id)
            width, height = (0, 0)
            ref_name = ""
            ratio = "9:16"
            if image_path and Path(image_path).is_file():
                width, height = await asyncio.to_thread(_probe_size, image_path)
                ratio = _ratio_for(width, height)
                w, h = aspect_size(ratio)
                fitted = await asyncio.to_thread(
                    fit_image_to, Path(image_path).read_bytes(), w, h,
                )
                digest = hashlib.sha256(fitted).hexdigest()[:16]
                ref_name = f"ab_ref_{digest}"
                ref_path = work / f"ref_{digest}.png"
                ref_path.write_bytes(fitted)
                try:
                    await run_libtv(
                        ["upload", ref_name, "-f", str(ref_path), "-p", project_uuid],
                        timeout=180,
                    )
                except LibTVCliError as e:
                    if not any(m in str(e) for m in ("已存在", "exists", "unique", "重复")):
                        raise
            node_name = new_node_name("ab_vid", self.drama_id or "", idem_key or task_id)
            args = [
                "node", "create", node_name, "-t", "video",
                "-p", project_uuid,
                "-s", f"model={self.model}",
                "-s", f"duration={max(1, seconds)}",
                "-s", f"ratio={ratio}",
                "--prompt", prompt,
            ]
            if ref_name:
                # 带首帧入边必须切「首帧生视频」模式；happywan 实测该模式名为 frames2video，
                # 不指定时节点默认按文生视频建，--left 入边会校验失败
                args += ["-s", "modeType=frames2video", "--left", ref_name]
            args += ["--run"]
            timeout = float(getattr(settings, "LIBTV_VIDEO_TIMEOUT_SECONDS", 4200) or 4200)
            await run_libtv(args, timeout=timeout)

            out_dir = work / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            await run_libtv(
                ["download", "-n", node_name, "-p", project_uuid,
                 "-o", str(out_dir), "--watermark", await watermark_flag()],
                timeout=300,
            )
            path = pick_downloaded(out_dir, kinds=_VIDEO_SUFFIXES)
            target_dir = (Path(settings.DATA_DIR) / "drama" / str(self.drama_id)
                          / "libtv_video" / task_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"video{path.suffix.lower()}"
            shutil.copy2(path, target)
            state.update({"status": "ready", "path": str(target), "error": ""})
            logger.info("[libtv] 视频生成完成 shot_task=%s bytes=%d", task_id,
                        target.stat().st_size)
        except asyncio.CancelledError:
            state.update({"status": "failed", "error": "LibTV 视频任务已取消"})
            raise
        except Exception as e:  # noqa: BLE001
            state.update({"status": "failed", "error": f"{type(e).__name__}: {e}"})
            logger.warning("[libtv] 视频生成失败 task=%s: %s: %s",
                           task_id, type(e).__name__, e)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def poll(self, task_id: str) -> dict:
        state = _TASKS.get(task_id)
        if state is None:
            return {"status": "gone", "error": "LibTV 任务状态已丢失（服务重启或未知任务）"}
        if state["status"] == "ready":
            return {"status": "ready", "url": state.get("path") or ""}
        if state["status"] == "failed":
            return {"status": "failed", "error": state.get("error") or "LibTV 视频生成失败"}
        return {"status": "rendering"}

    async def download(self, task_id: str, dest_dir: str, filename: str | None = None) -> str:
        state = _TASKS.get(task_id) or {}
        src = Path(str(state.get("path") or ""))
        if not src.is_file():
            raise LibTVCliError("LibTV 视频产物尚未就绪或已丢失")
        target_dir = Path(dest_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / (filename or src.name)
        if src.resolve() != target.resolve():
            shutil.copy2(src, target)
        return str(target)

    async def cancel(self, task_id: str) -> None:
        state = _TASKS.get(task_id)
        if state and state.get("status") in ("pending", "rendering"):
            state.update({"status": "failed", "error": "已取消"})

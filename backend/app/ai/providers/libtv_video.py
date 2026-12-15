"""LibTV 视频 provider（W72 重构）：节点持久化 + 画布查询，重启不重复扣费。

CLI 语义（真实 `libtv node --help` / 反查内嵌 JS 确认）：
- `node create -t video ...` 只建节点，不花钱；
- 已有节点 `node <名> --run` 触发生成并**阻塞到终态**；提交成功后**立刻**把
  `data.taskInfo = {taskId, loading:true, status:1, progressPercent:0}` 写回画布；
- `node <名>` 查询返回节点 JSON（含 taskInfo）；节点不存在才报错；
- TASK_STATUS: 0=PENDING, 1=RUNNING, 2=SUCCESS, 3=FAILED, 4=TIMEOUT。

因此：
- `submit` 只建节点，返回可持久化的 task_id（画布 UUID + 节点名 + 创建时间戳）；
- 触发 `--run` 放在后台任务里（CLI 自身阻塞轮询，服务不被阻塞）；
- `poll` 只查画布节点，不读进程内存；服务重启后照常恢复，只有节点真不存在才 gone；
- 触发前先查 taskInfo，已触发过就绝不重复 `--run`，避免重复扣费。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from ...core.config import settings
from ..base import BaseVideoProvider
from ...services.drama.util import aspect_size, fit_image_to
from .libtv_cli import (
    LibTVCliError, ensure_project_uuid, new_node_name, pick_downloaded,
    run_libtv, watermark_flag,
)

logger = logging.getLogger(__name__)

_VIDEO_SUFFIXES = (".mp4", ".mov")
#: 触发后到 taskInfo 可见之间的宽限（秒）：期间只等待，不重复 --run
_TRIGGER_GRACE_SECONDS = 180
#: status=2 但产物 URL 为空时，先等这么久再判失败（避免「ready 却无文件」静默丢镜）
_EMPTY_READY_GRACE_SECONDS = 150
#: node 名 → 首次看到「任务成功但产物为空」的时间戳
_EMPTY_READY: dict[str, float] = {}
#: node 名 → 正在跑的触发任务（进程内去重；跨重启由画布 taskInfo 兜底）
_TRIGGERS: dict[str, asyncio.Task] = {}
_LAST_TRIGGER: dict[str, float] = {}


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
    """ffprobe 取首帧尺寸；失败返回 (0,0)（按 9:16 处理）。"""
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


def _parse_task_id(task_id: str) -> tuple[str, str, int] | None:
    parts = (task_id or "").split(":")
    if len(parts) != 4 or parts[0] != "libtv":
        return None
    try:
        return parts[1], parts[2], int(parts[3])
    except ValueError:
        return None


def _node_url(data: dict) -> str:
    payload = data.get("data") or {}
    urls = payload.get("url") or []
    if isinstance(urls, list):
        for u in urls:
            if isinstance(u, str) and u.startswith("http"):
                return u
    result = (payload.get("taskInfo") or {}).get("taskResult")
    if isinstance(result, str) and result.strip():
        try:
            parsed = json.loads(result)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            for video in parsed.get("videos") or []:
                if not isinstance(video, dict):
                    continue
                for key in ("originalPath", "previewPath", "url"):
                    value = video.get(key)
                    if isinstance(value, str) and value.startswith("http"):
                        return value
    return ""


class LibTVVideoProvider(BaseVideoProvider):
    name = "libtv-video"
    provider = "libtv"

    def __init__(self, model: str, *, drama_id: str | None = None) -> None:
        self.model = model
        self.drama_id = drama_id

    # ------------------------------------------------------------------
    # 提交：只建节点（不 run），立刻返回持久化标识
    # ------------------------------------------------------------------
    async def submit(
        self, prompt: str, image_path: str | None = None, seconds: int = 5,
        *, idem_key: str | None = None, **kwargs,
    ) -> str:
        if not self.drama_id:
            raise LibTVCliError("LibTV 视频通道需要 drama 项目上下文")
        # W190 fail-closed：**无有效首帧一律拒绝**，绝不静默降级为纯文生。
        # LibTV Arena 实测 HappyWan 参考生视频第 1（71.7%）、纯文生倒数第 1（41.2%）。
        # 这里的检查放在 ensure_project_uuid 之前：不建画布、不建节点、不产生任何上游动作。
        frame_path = str(image_path or "").strip()
        if not frame_path:
            raise LibTVCliError(
                "HappyWan 无首帧会走纯文生且质量最差（Arena 纯文生榜倒数第一），"
                "已拒绝提交：本镜缺少首帧图（请先用 ensure_first_frame 补首帧）"
            )
        if not Path(frame_path).is_file():
            raise LibTVCliError(
                f"HappyWan 无首帧会走纯文生且质量最差，已拒绝提交：首帧文件不存在（{frame_path}）"
            )
        width, height = await asyncio.to_thread(_probe_size, frame_path)
        if int(width) <= 0 or int(height) <= 0:
            raise LibTVCliError(
                f"HappyWan 无首帧会走纯文生且质量最差，已拒绝提交：首帧图读不出尺寸（{frame_path}）"
            )
        project_uuid = await ensure_project_uuid(self.drama_id)
        work = Path(tempfile.mkdtemp(prefix="libtv_vid_"))
        try:
            ratio = _ratio_for(width, height)
            w, h = aspect_size(ratio)
            fitted = await asyncio.to_thread(
                fit_image_to, Path(frame_path).read_bytes(), w, h,
            )
            digest = hashlib.sha256(fitted).hexdigest()[:12]
            ref_name = f"ab_ref_{digest}_{uuid.uuid4().hex[:6]}"
            ref_path = work / f"ref_{digest}.png"
            ref_path.write_bytes(fitted)
            await run_libtv(
                ["upload", ref_name, "-f", str(ref_path), "-p", project_uuid],
                timeout=180,
            )

            node_name = new_node_name("ab_vid", self.drama_id or "", idem_key or "")
            args = [
                "node", "create", node_name, "-t", "video",
                "-p", project_uuid,
                "-s", f"model={self.model}",
                "-s", f"duration={max(1, int(seconds or 5))}",
                "-s", f"ratio={ratio}",
                "-s", f"resolution={settings.LIBTV_VIDEO_RESOLUTION or '480P'}",
                "--prompt", prompt,
            ]
            # 带首帧入边必须切「首帧生视频」；happywan 实测模式名 frames2video
            # （W190 之后走到这里必然有首帧，不存在纯文生分支）
            args += ["-s", "modeType=frames2video", "--left", ref_name]
            # 关键：只建节点，不带 --run（此时不产生费用）
            await run_libtv(args, timeout=180)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        created = int(time.time())
        task_id = f"libtv:{project_uuid}:{node_name}:{created}"
        logger.info("[libtv] 视频节点已创建 node=%s（未 run）", node_name)
        self._ensure_trigger(project_uuid, node_name)
        return task_id

    # ------------------------------------------------------------------
    # 触发 --run：后台跑（CLI 自己阻塞轮询），触发前查 taskInfo 防重复
    # ------------------------------------------------------------------
    def _ensure_trigger(self, project_uuid: str, node_name: str) -> None:
        running = _TRIGGERS.get(node_name)
        if running is not None and not running.done():
            return
        now = time.time()
        if now - _LAST_TRIGGER.get(node_name, 0.0) < 30:
            return
        _LAST_TRIGGER[node_name] = now
        task = asyncio.create_task(
            self._trigger(project_uuid, node_name),
            name=f"libtv_video_run:{node_name}",
        )
        _TRIGGERS[node_name] = task
        task.add_done_callback(lambda _: _TRIGGERS.pop(node_name, None))

    async def _trigger(self, project_uuid: str, node_name: str) -> None:
        try:
            data = await self._query_node(project_uuid, node_name)
            if data is not None and (data.get("data") or {}).get("taskInfo"):
                # 已触发过（可能另一个进程/上一次重启前），绝不重复 run
                logger.info("[libtv] 节点已有 taskInfo，跳过重复触发 node=%s", node_name)
                return
            timeout = float(getattr(settings, "LIBTV_VIDEO_TIMEOUT_SECONDS", 4200) or 4200)
            logger.info("[libtv] 触发视频生成 node=%s timeout=%.0fs", node_name, timeout + 600)
            await run_libtv(
                ["node", node_name, "-p", project_uuid, "--run"],
                timeout=timeout + 600,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # 触发失败不致命：poll 仍可读画布；若始终无 taskInfo 会按宽限期重试
            logger.warning("[libtv] 触发视频生成失败 node=%s: %s: %s",
                           node_name, type(e).__name__, e)

    async def _query_node(self, project_uuid: str, node_name: str) -> dict | None:
        """查询画布节点；确认不存在返回 None，其它 CLI 错误原样抛出。"""
        try:
            out = await run_libtv(
                ["node", node_name, "-p", project_uuid], timeout=90,
            )
        except LibTVCliError as e:
            msg = str(e)
            if any(m in msg for m in ("不存在", "未找到", "not found", "NOT_FOUND", "404")):
                return None
            raise
        try:
            data = json.loads(out)
        except (ValueError, TypeError) as e:
            raise LibTVCliError(f"LibTV 节点查询返回非 JSON：{out[:200]}") from e
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------
    # 轮询：只查画布 taskInfo（进程重启不影响）
    # ------------------------------------------------------------------
    async def poll(self, task_id: str) -> dict:
        parsed = _parse_task_id(task_id)
        if parsed is None:
            return {"status": "gone", "error": "LibTV 任务标识无法解析（旧版内存任务）"}
        project_uuid, node_name, created = parsed
        data = await self._query_node(project_uuid, node_name)
        if data is None:
            return {"status": "gone", "error": f"画布节点不存在：{node_name}"}

        task_info = (data.get("data") or {}).get("taskInfo") or {}
        if not task_info:
            # 触发后 taskInfo 可能晚几秒才写回；宽限期内只等，避免重复 --run
            if time.time() - created >= _TRIGGER_GRACE_SECONDS:
                self._ensure_trigger(project_uuid, node_name)
            return {"status": "rendering", "progress": 0}

        status = task_info.get("status")
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 0
        percent = task_info.get("progressPercent") or 0
        if status in (0, 1):
            return {"status": "rendering", "progress": percent}
        if status == 2:
            url = _node_url(data)
            if url:
                _EMPTY_READY.pop(node_name, None)
                return {"status": "ready", "url": url}
            # 上游把任务标成成功（status=2、progress=100）却没有产物（url=[]）。
            # 实测出现过：直接返回 ready 会让 video_status=ready 而本地无文件，后续合成静默丢镜。
            # 先给一段宽限等产物落盘，仍为空则明确判失败，让重跑逻辑接管。
            first = _EMPTY_READY.setdefault(node_name, time.time())
            if time.time() - first < _EMPTY_READY_GRACE_SECONDS:
                return {"status": "rendering", "progress": 99}
            return {"status": "failed",
                    "error": "LibTV 报任务成功但产物为空（节点无可下载资源），需重跑"}
        reason = str(task_info.get("failedReason") or "").strip()
        if status == 4:
            reason = reason or "生成超时"
        return {"status": "failed", "error": reason or f"LibTV 视频任务失败（status={status}）"}

    # ------------------------------------------------------------------
    # 下载：走 CLI download
    # ------------------------------------------------------------------
    async def download(self, task_id: str, dest_dir: str, filename: str | None = None) -> str:
        parsed = _parse_task_id(task_id)
        if parsed is None:
            raise LibTVCliError("LibTV 任务标识无法解析，不能下载")
        project_uuid, node_name, _ = parsed
        work = Path(tempfile.mkdtemp(prefix="libtv_dl_"))
        try:
            await run_libtv(
                ["download", "-n", node_name, "-p", project_uuid,
                 "-o", str(work), "--watermark", await watermark_flag()],
                timeout=600,
            )
            src = pick_downloaded(work, kinds=_VIDEO_SUFFIXES)
            target_dir = Path(dest_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / (filename or src.name)
            shutil.copy2(src, target)
            return str(target)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def cancel(self, task_id: str) -> None:
        parsed = _parse_task_id(task_id)
        if parsed is None:
            return
        project_uuid, node_name, _ = parsed
        task = _TRIGGERS.get(node_name)
        if task is not None and not task.done():
            task.cancel()

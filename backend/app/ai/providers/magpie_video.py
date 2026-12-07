"""magpie 网关视频 provider（OpenAI 兼容 /v1/videos 异步任务制）。

对接 magpie 翻译到 OpenDesign 的统一媒体任务 API：
- POST {base}/v1/videos            提交任务，返回 video id
- GET  {base}/v1/videos/{id}       查状态
- GET  {base}/v1/videos/{id}/content  取 MP4

实测约束（2026-12-07，magpie 网关 / OpenDesign 视频通道）：
- `prompt` 必填（空则 400 "say what to film in prompt"）；
- 请求体只接受 `{model, prompt, duration, resolution, input_reference}`；
- **不要传 `ratio`**：实测 2026-12-07 带 `ratio`（单独带也 400）会被网关翻译成上游
  `invalid_request`，整单被拒；画幅由首帧图决定（竖屏首帧 → 720x1280 竖屏输出）；
- 图生视频：`input_reference` **必须是对象** `{"image_url": "data:image/png;base64,..."}`；
  传字符串（data URL 或裸 base64）会被 400 拒绝；
- 首帧图必须是真实尺寸（如 720x1280）；1x1 图会提交成功但任务最终 failed；
- `duration` 按模型能力夹取：Seedance 2.5/Flash 4–30 秒，MAGI-2 只能 4 或 5 秒；
- `resolution`：Seedance Flash 720p/480p，MAGI-2 只能 1080p，Wan 2.7 720p/1080p；
- 状态值为 `queued` / `in_progress` / `completed` / `failed`；
- 实测耗时：Seedance 2.5 Flash 约 40–60 秒/5 秒镜头；MAGI-2 约 3.5 分钟；
- 报文为 OpenAI 风格 `{"error": {"message": ..., "type": "invalid_request_error"}}`；
- 网络 / 5xx 失败时用同一个 Idempotency-Key 重试（最多 3 次），不会重复提交任务。

base_url / api_key 取法：优先用激活视频厂商自身的配置；该厂商没配 key 时回退到
「base_url 含 magpie 且带 key」的厂商（漫剧视频统一走 magpie 通道）。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from pathlib import Path
from typing import Any

import httpx

from ..base import BaseVideoProvider

logger = logging.getLogger(__name__)

DEFAULT_MODEL = ""


def _new_client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    """httpx 客户端工厂（测试替换点；生产直接构造真实客户端）。"""
    return httpx.AsyncClient(timeout=timeout)
_SUBMIT_RETRIES = 3
_IMAGE_MIME = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}

#: 各模型的实测能力（按 model id 子串匹配，未知模型用保守默认）
_MODEL_CAPS: tuple[tuple[str, dict], ...] = (
    ("seedance", {"duration_min": 4, "duration_max": 30,
                  "resolutions": ("480p", "720p"), "default_resolution": "720p"}),
    ("magi-2", {"duration_min": 4, "duration_max": 5,
                "resolutions": ("1080p",), "default_resolution": "1080p"}),
    ("wan-2.7", {"duration_min": 4, "duration_max": 10,
                 "resolutions": ("720p", "1080p"), "default_resolution": "720p"}),
)
_FALLBACK_CAPS = {"duration_min": 4, "duration_max": 5,
                  "resolutions": ("480p", "720p", "1080p"), "default_resolution": "720p"}


def model_caps(model: str) -> dict:
    """按模型 id 返回能力（duration 范围 / resolution 列表 / 默认分辨率）。"""
    name = (model or "").lower()
    for key, caps in _MODEL_CAPS:
        if key in name:
            return dict(caps)
    return dict(_FALLBACK_CAPS)


def clamp_duration(seconds: int, model: str = "") -> int:
    """按模型能力夹取时长（Seedance 4–30，MAGI-2 4–5，未知模型保守 4–5）。"""
    caps = model_caps(model)
    try:
        n = int(seconds or 5)
    except (TypeError, ValueError):
        n = 5
    return max(caps["duration_min"], min(caps["duration_max"], n))


def resolve_resolution(model: str, requested: str) -> str:
    """配置的 resolution 不在模型支持列表时，回退到该模型默认分辨率。"""
    caps = model_caps(model)
    want = (requested or "").strip()
    if want in caps["resolutions"]:
        return want
    if want:
        logger.info("[drama] 模型 %s 不支持 resolution=%s，改用 %s",
                    model, want, caps["default_resolution"])
    return caps["default_resolution"]


def build_image_reference(image_path: str) -> dict:
    """首帧参考图：网关要求对象形式 `{"image_url": data URL}`（传字符串会 400）。"""
    return {"image_url": image_to_data_url(image_path)}


def image_to_data_url(image_path: str) -> str:
    """读本地图片 → base64 data URL（网关不接受 http URL 作为首帧）。"""
    data = Path(image_path).read_bytes()
    mime = "image/png"
    for magic, candidate in _IMAGE_MIME.items():
        if data.startswith(magic):
            mime = candidate
            break
    else:
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            mime = "image/webp"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def idempotency_key(*parts) -> str:
    """稳定幂等键：同 (drama, episode, shot, seed) 的重试共用一个 key。"""
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def _error_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str):
            return err
    except (ValueError, AttributeError):
        pass
    return resp.text[:500]


def _is_retryable(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


class MagpieVideoProvider(BaseVideoProvider):
    """magpie /v1/videos（OpenAI 兼容异步任务制）。"""

    name = "magpie-video"
    provider = "magpie"

    def __init__(self, model: str, api_key: str, base_url: str, timeout: float = 240.0):
        self.model = (model or DEFAULT_MODEL).strip()
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------
    def _headers(self, idem_key: str | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if idem_key:
            h["Idempotency-Key"] = idem_key
        return h

    async def _request(self, method: str, url: str, *, json_body: dict | None = None,
                       idem_key: str | None = None, timeout: float | None = None) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(_SUBMIT_RETRIES):
            try:
                async with _new_client(
                    httpx.Timeout(timeout or self.timeout, connect=15.0),
                ) as client:
                    resp = await client.request(method, url, headers=self._headers(idem_key),
                                                json=json_body)
                if resp.status_code < 400:
                    return resp
                if not _is_retryable(resp.status_code):
                    # 4xx：不可重试，原样抛出网关报文（不绕过）
                    raise RuntimeError(
                        f"视频模型请求失败（HTTP {resp.status_code}）：{_error_message(resp)}"
                    )
                last = RuntimeError(
                    f"视频模型请求失败（HTTP {resp.status_code}）：{_error_message(resp)}"
                )
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = e
            if attempt < _SUBMIT_RETRIES - 1:
                await asyncio.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise RuntimeError(f"视频模型请求失败（已重试 {_SUBMIT_RETRIES} 次）：{last}") from last

    # ------------------------------------------------------------------
    async def submit(self, prompt: str, image_path: str | None = None,
                     seconds: int = 5, *, idem_key: str | None = None) -> str:
        """提交图生视频任务，返回 task_id。

        首帧图转 data URL 后以对象形式放入 `input_reference`：
        `{"image_url": "data:image/png;base64,..."}`（传字符串会被网关 400）。
        duration 按模型能力夹取；ratio/resolution 读设置（不支持的 resolution 自动回退）。
        网络 / 5xx 失败用同一个 Idempotency-Key 重试，不会重复建任务。
        """
        from ...core.config import settings

        if not (prompt or "").strip():
            raise ValueError("视频提示词不能为空（网关要求 prompt 必填）")
        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "duration": clamp_duration(seconds, self.model),
            "resolution": resolve_resolution(
                self.model, settings.DRAMA_VIDEO_RESOLUTION or "720p",
            ),
        }
        if image_path:
            body["input_reference"] = build_image_reference(image_path)
        key = idem_key or idempotency_key(self.model, prompt, image_path, seconds)
        resp = await self._request("POST", f"{self.base_url}/videos", json_body=body,
                                   idem_key=key)
        payload = resp.json()
        task_id = payload.get("id") or payload.get("task_id") or payload.get("video_id")
        if not task_id:
            raise RuntimeError("视频模型未返回任务 id")
        return str(task_id)

    async def poll(self, task_id: str) -> dict[str, Any]:
        """轮询状态 → {"status": pending|rendering|ready|failed, "url"?, "error"?}。"""
        resp = await self._request("GET", f"{self.base_url}/videos/{task_id}", timeout=60.0)
        payload = resp.json()
        status = _map_status(payload.get("status"))
        out: dict[str, Any] = {"status": status}
        error = payload.get("error")
        if isinstance(error, dict):
            error = error.get("message")
        if error:
            out["error"] = str(error)[:500]
        url = payload.get("url") or payload.get("video_url")
        if url:
            out["url"] = str(url)
        if payload.get("progress") is not None:
            out["progress"] = payload.get("progress")
        return out

    async def download(self, task_id: str, dest_dir: str, filename: str | None = None) -> str:
        """取回 MP4 落本地（drama 产物目录），返回文件路径。"""
        url = f"{self.base_url}/videos/{task_id}/content"
        last: Exception | None = None
        for attempt in range(_SUBMIT_RETRIES):
            try:
                async with _new_client(
                    httpx.Timeout(self.timeout, connect=15.0),
                ) as client:
                    resp = await client.get(url, headers=self._headers())
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"取回视频失败（HTTP {resp.status_code}）：{_error_message(resp)}"
                    )
                if not resp.content:
                    raise RuntimeError("取回视频为空")
                target_dir = Path(dest_dir)
                target_dir.mkdir(parents=True, exist_ok=True)
                name = filename or f"{task_id}.mp4"
                target = target_dir / name
                target.write_bytes(resp.content)
                return str(target)
            except (httpx.TimeoutException, httpx.TransportError, RuntimeError) as e:
                last = e
                if "HTTP 4" in str(e):
                    break
            if attempt < _SUBMIT_RETRIES - 1:
                await asyncio.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise RuntimeError(f"取回视频失败：{last}") from last

    async def cancel(self, task_id: str) -> None:
        try:
            await self._request("POST", f"{self.base_url}/videos/{task_id}/cancel", timeout=30.0)
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 视频任务取消失败 task_id=%s: %s", task_id, e)


# 实测状态值：queued / in_progress / completed / failed（兼容其它厂商的常见命名）
_STATUS_MAP = {
    "queued": "pending", "pending": "pending", "created": "pending", "submitted": "pending",
    "in_progress": "rendering", "processing": "rendering", "running": "rendering",
    "rendering": "rendering",
    "completed": "ready", "succeeded": "ready", "success": "ready", "done": "ready",
    "ready": "ready",
    "failed": "failed", "error": "failed", "cancelled": "failed", "canceled": "failed",
}


def _map_status(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return _STATUS_MAP.get(text, "rendering" if text else "pending")


def resolve_magpie_credentials() -> dict[str, str] | None:
    """取 magpie 通道的 base_url / api_key / model。

    优先激活视频厂商自身配置；缺 key 时回退到 base_url 含 magpie 且带 key 的厂商。
    拿不到返回 None（video 阶段保持「未配置视频模型」）。
    """
    from ...core.config import get_active, list_providers

    pid, mid, prov = get_active("video")
    if prov and (prov.get("api_key") or "").strip() and (prov.get("base_url") or "").strip():
        return {
            "base_url": str(prov["base_url"]).rstrip("/"),
            "api_key": str(prov["api_key"]).strip(),
            "model": str(mid or ""),
            "provider_id": str(pid or ""),
        }
    for p in list_providers():
        base = str(p.get("base_url") or "")
        if "magpie" not in base.lower():
            continue
        key = (p.get("api_key") or "").strip()
        if not key:
            continue
        return {"base_url": base.rstrip("/"), "api_key": key, "model": str(mid or ""),
                "provider_id": str(p.get("id") or "")}
    return None

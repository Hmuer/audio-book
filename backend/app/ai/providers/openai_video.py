"""OpenAI 兼容视频 provider 草案（§8.6）：POST /videos 提交 + GET /videos/{id} 轮询。

仅草案，不接真实厂商、不注册到 _VIDEO_REGISTRY（PS 硬约束：本期不验收真实出片）。
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from ..base import BaseVideoProvider

logger = logging.getLogger(__name__)


class OpenAICompatibleVideoProvider(BaseVideoProvider):
    """OpenAI 兼容视频异步任务制（POST /videos → task_id；GET /videos/{task_id} 轮询）。"""

    name = "openai-video"
    provider = "openai-video"

    def __init__(self, model: str, api_key: str, base_url: str, timeout: float = 240.0):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    async def submit(self, prompt, image_path=None, seconds=5) -> str:
        import base64

        body: dict[str, Any] = {"model": self.model, "prompt": prompt, "seconds": seconds}
        if image_path:
            try:
                with open(image_path, "rb") as f:
                    body["image"] = base64.b64encode(f.read()).decode()
            except OSError:
                body["image"] = None
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=15.0)) as client:
            resp = await client.post(
                f"{self.base_url}/videos",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"视频模型提交失败（HTTP {resp.status_code}）：{resp.text[:300]}")
            payload = resp.json()
            task_id = payload.get("task_id") or payload.get("id")
            if not task_id:
                raise RuntimeError("视频模型未返回 task_id")
            return str(task_id)

    async def poll(self, task_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
            resp = await client.get(
                f"{self.base_url}/videos/{task_id}",
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            if resp.status_code >= 400:
                return {"status": "failed", "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
            payload = resp.json()
            return {
                "status": payload.get("status", "rendering"),
                "url": payload.get("url") or payload.get("video_url"),
                "error": payload.get("error"),
            }

    async def cancel(self, task_id: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                await client.post(
                    f"{self.base_url}/videos/{task_id}/cancel",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 视频任务取消失败 task_id=%s: %s", task_id, type(e).__name__)

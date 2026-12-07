"""图片生成 provider：Gemini（AIHubMix 原生）/ MiniMax / OpenAI 兼容。

从 cover.py 的图片调用核心抽出，封面与漫剧分镜图共用。
画幅与参考图输入通道参数化；封面调用保持 1:1 / 1024x1024 原值不变。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from urllib.parse import ParseResult, urlparse

import httpx

from ..base import BaseImageProvider

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 8 * 1024 * 1024
_DOWNLOAD_TIMEOUT_SECONDS = 120.0
# magpie/opendesign 偶发 404 model_not_found（上游路由命中未加载该模型的节点），
# 同一模型同一 key 下一次往往成功。仅该形态重试，其它 4xx 不重试。
_MAX_MODEL_NOT_FOUND_RETRIES = 3
_MODEL_NOT_FOUND_DELAYS = (1.0, 2.0, 4.0)

# OpenAI 兼容分支 size 映射：封面 1:1 原值；分镜画幅参数化
_SIZE_BY_ASPECT = {
    "1:1": "1024x1024",
    "9:16": "832x1472",
    "16:9": "1472x832",
}

_IMAGE_MIME = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}


def _looks_like_image(data: bytes) -> bool:
    """按文件头判断是否 PNG / JPEG / WebP。"""
    if any(data.startswith(magic) for magic in _IMAGE_MIME):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _mime(data: bytes) -> str:
    for magic, mime in _IMAGE_MIME.items():
        if data.startswith(magic):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


async def _sleep(seconds: float) -> None:
    """独立 sleep（便于测试替换，避免 monkeypatch 全局 asyncio.sleep）。"""
    await asyncio.sleep(seconds)


class ImageHTTPError(RuntimeError):
    """图片接口 HTTP 错误：保留状态码与上游 detail，供按形态重试。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(f"图片模型请求失败（HTTP {status_code}）：{detail}")
        self.status_code = int(status_code)
        self.detail = detail


class _BaseHttpImage(BaseImageProvider):
    """共享的流式 POST + 错误提取。"""

    timeout: float = 240.0

    async def _post_stream(self, endpoint: str, headers: dict, body: dict) -> dict:
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=15.0)) as client:
            async with client.stream("POST", endpoint, headers=headers, json=body) as response:
                if response.status_code >= 400:
                    raw_error = await response.aread()
                    detail = raw_error[:500].decode("utf-8", errors="replace")
                    try:
                        err_payload = json.loads(raw_error)
                        err = err_payload.get("error")
                        if isinstance(err, dict) and err.get("message"):
                            detail = str(err["message"])
                        elif isinstance(err, str):
                            detail = err
                    except (ValueError, TypeError):
                        pass
                    raise ImageHTTPError(response.status_code, detail)
                parts, total = [], 0
                async for part in response.aiter_bytes():
                    total += len(part)
                    if total > MAX_IMAGE_BYTES * 2:
                        raise ValueError("图片模型返回内容超过大小限制")
                    parts.append(part)
        return json.loads(b"".join(parts))

    def _decode(self, encoded) -> bytes:
        if not isinstance(encoded, str) or len(encoded) > MAX_IMAGE_BYTES * 2:
            raise ValueError("图片模型未返回有效的 Base64 图片")
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("图片模型返回的图片编码无效") from exc


class GeminiImageProvider(_BaseHttpImage):
    """AIHubMix 的 Gemini 原生 generateContent 接口（支持参考图 inlineData 多图）。"""

    name = "gemini"
    provider = "aihubmix"

    def __init__(self, model: str, api_key: str, netloc: ParseResult, extra_headers: dict | None = None):
        self.model = model
        self.api_key = api_key
        self._scheme = netloc.scheme or "https"
        self._netloc = netloc.netloc
        self.extra_headers = extra_headers or {}

    def supports_ref_images(self) -> bool:
        return True

    def _endpoint(self) -> str:
        return f"{self._scheme}://{self._netloc}/gemini/v1beta/models/{self.model}:generateContent"

    async def generate(self, prompt, *, aspect_ratio="1:1", negative_prompt="", ref_images=None) -> bytes:
        headers = {"x-goog-api-key": self.api_key}
        headers.update({str(k): str(v) for k, v in self.extra_headers.items()})

        gemini_prompt = prompt
        if negative_prompt:
            gemini_prompt += f"\n\nAvoid: {negative_prompt}"

        parts: list[dict] = []
        for img in (ref_images or []):
            if isinstance(img, bytes) and img:
                parts.append({"inlineData": {"mimeType": _mime(img), "data": base64.b64encode(img).decode()}})
        parts.append({"text": gemini_prompt})

        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"aspectRatio": aspect_ratio},
            },
        }
        payload = await self._post_stream(self._endpoint(), headers, body)

        err = payload.get("error")
        if err:
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"AIHubMix Gemini 图片生成失败：{msg or '未知错误'}")
        candidates = payload.get("candidates") or []
        inline_images: list[dict] = []
        thought_images: list[dict] = []
        for cand in candidates:
            content = (cand or {}).get("content") or {}
            for part in content.get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if not isinstance(inline, dict) or not inline.get("data"):
                    continue
                if part.get("thought") is True:
                    thought_images.append(inline)
                else:
                    inline_images.append(inline)
        chosen = inline_images or thought_images
        if not chosen:
            texts = [
                str(part.get("text") or "")
                for cand in candidates
                for part in ((cand or {}).get("content") or {}).get("parts") or []
                if part.get("text")
            ]
            detail = " ".join(texts).strip()[:300]
            raise RuntimeError("Gemini 图片生成未返回图片" + (f"：{detail}" if detail else ""))
        return self._decode(chosen[-1].get("data"))


class MiniMaxImageProvider(_BaseHttpImage):
    """MiniMax 图片生成（官方图片 API 位于 cn 域名）。"""

    name = "minimax"
    provider = "minimax"

    def __init__(self, model: str, api_key: str, base_url: str, extra_headers: dict | None = None):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.extra_headers = extra_headers or {}

    async def generate(self, prompt, *, aspect_ratio="1:1", negative_prompt="", ref_images=None) -> bytes:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        headers.update({str(k): str(v) for k, v in self.extra_headers.items()})
        body = {
            "model": self.model, "prompt": prompt[:1500], "aspect_ratio": aspect_ratio,
            "response_format": "base64", "n": 1,
        }
        payload = await self._post_stream(f"{self.base_url}/image_generation", headers, body)
        base_resp = payload.get("base_resp") or {}
        if base_resp.get("status_code") != 0:
            raise RuntimeError(
                f"MiniMax 图片生成失败（{base_resp.get('status_code', '未知状态')}）："
                f"{base_resp.get('status_msg') or '请检查模型、额度及提示词'}"
            )
        images = (payload.get("data") or {}).get("image_base64") or []
        if not images:
            raise RuntimeError("MiniMax 图片生成未返回图片")
        return self._decode(images[0])


class OpenAIImageProvider(_BaseHttpImage):
    """OpenAI 兼容 /images/generations（不支持参考图）。"""

    name = "openai"
    provider = "openai"

    def __init__(self, model: str, api_key: str, base_url: str, extra_headers: dict | None = None):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.extra_headers = extra_headers or {}

    async def generate(self, prompt, *, aspect_ratio="1:1", negative_prompt="", ref_images=None) -> bytes:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        headers.update({str(k): str(v) for k, v in self.extra_headers.items()})
        body = {
            "model": self.model, "prompt": prompt,
            "size": _SIZE_BY_ASPECT.get(aspect_ratio, "1024x1024"),
            "n": 1,
        }
        endpoint = f"{self.base_url}/images/generations"
        payload: dict | None = None
        for attempt in range(_MAX_MODEL_NOT_FOUND_RETRIES + 1):
            try:
                payload = await self._post_stream(endpoint, headers, body)
                break
            except ImageHTTPError as e:
                retryable = (
                    e.status_code == 404
                    and "model_not_found" in (e.detail or "").lower()
                )
                if not retryable or attempt >= _MAX_MODEL_NOT_FOUND_RETRIES:
                    # 非该形态或重试耗尽：原样透传最后一次错误（含上游 detail）
                    raise
                delay = _MODEL_NOT_FOUND_DELAYS[attempt]
                logger.warning(
                    "[image] 404 model_not_found，重试 %d/%d（%.0fs 后）：model=%s",
                    attempt + 1, _MAX_MODEL_NOT_FOUND_RETRIES, delay, self.model,
                )
                await _sleep(delay)
        assert payload is not None
        images = payload.get("data") or []
        if not images:
            raise RuntimeError("图片模型未返回图片数据")
        item = images[0] if isinstance(images[0], dict) else {}
        encoded = item.get("b64_json")
        if encoded:
            return self._decode(encoded)
        url = item.get("url")
        if not url:
            raise RuntimeError("图片模型未返回图片数据（响应既无 b64_json 也无 url）")
        return await self._download_image(str(url))

    async def _download_image(self, url: str) -> bytes:
        """下载 url 形式的生成图（magpie/opendesign 等只返回 url）。

        只允许 http/https；限制 8MB 与格式；失败文案明确是「下载生成图失败」，
        不要与「模型未返回图片」混淆。
        """
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"图片模型返回的图片 URL 协议不受支持：{parsed.scheme or '空'}")
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(_DOWNLOAD_TIMEOUT_SECONDS, connect=15.0),
            ) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise RuntimeError(
                            f"下载生成图失败（HTTP {response.status_code}）"
                        )
                    parts: list[bytes] = []
                    total = 0
                    async for part in response.aiter_bytes():
                        total += len(part)
                        if total > MAX_IMAGE_BYTES:
                            raise ValueError("下载生成图失败：图片超过 8MB 限制")
                        parts.append(part)
        except httpx.TimeoutException as exc:
            raise RuntimeError("下载生成图失败：请求超时") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"下载生成图失败：{type(exc).__name__}") from exc
        data = b"".join(parts)
        if not data:
            raise RuntimeError("下载生成图失败：内容为空")
        if not _looks_like_image(data):
            raise ValueError("下载生成图失败：不是有效的图片格式")
        return data


def build_image_provider(provider_id: str, model: str, provider_cfg: dict) -> BaseImageProvider:
    """按激活图片厂商 / 模型构造 provider 实例。

    沿用 cover.py 的路由判断：minimax → 官方图片 API（cn 域名）；
    aihubmix + gemini 模型 → Gemini 原生 generateContent；其余 → OpenAI 兼容。
    """
    is_minimax = provider_id == "minimax"
    base_url = "https://api.minimax.cn/v1" if is_minimax else str(provider_cfg["base_url"]).rstrip("/")
    if not base_url.startswith("https://"):
        raise ValueError("图片模型 Base URL 必须使用 HTTPS")
    parsed = urlparse(base_url)
    is_aihubmix = provider_id == "aihubmix" or "aihubmix.com" in (parsed.hostname or "")
    is_gemini = is_aihubmix and ("gemini" in model.lower() or "nano-banana" in model.lower())
    api_key = str(provider_cfg.get("api_key") or "")
    extra = {str(k): str(v) for k, v in (provider_cfg.get("extra_headers") or {}).items()}
    if is_gemini:
        return GeminiImageProvider(model, api_key, parsed, extra)
    if is_minimax:
        return MiniMaxImageProvider(model, api_key, base_url, extra)
    return OpenAIImageProvider(model, api_key, base_url, extra)

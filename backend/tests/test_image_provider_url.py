"""OpenAI 兼容图片 provider：b64 与 url 两种响应（mock httpx，离线）。"""
from __future__ import annotations

import base64
import json
import struct
import zlib

import httpx
import pytest

from backend.app.ai.providers import image as image_mod
from backend.app.ai.providers.image import MAX_IMAGE_BYTES, OpenAIImageProvider


def _png(w=8, h=8, rgb=(30, 60, 120)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _provider(model="opendesign/nano-banana-2") -> OpenAIImageProvider:
    return OpenAIImageProvider(model=model, api_key="k", base_url="https://magpie.test/v1")


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch(monkeypatch, handler):
    monkeypatch.setattr(
        image_mod.httpx, "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.asyncio
async def test_url_response_downloads_bytes(monkeypatch):
    png = _png()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "opendesign/nano-banana-2"
            assert body["size"] == "1024x1024"
            assert "response_format" not in body, "magpie 实测 body 不带 response_format"
            return httpx.Response(200, json={"data": [{"url": "https://cdn.test/a.png"}]})
        return httpx.Response(200, content=png)

    _patch(monkeypatch, handler)
    data = await _provider().generate("封面：夜海灯塔", aspect_ratio="1:1")

    assert data == png
    assert ("GET", "https://cdn.test/a.png") in seen


@pytest.mark.asyncio
async def test_b64_response_unchanged(monkeypatch):
    png = _png()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        return httpx.Response(200, json={
            "data": [{"b64_json": base64.b64encode(png).decode()}],
        })

    _patch(monkeypatch, handler)
    data = await _provider().generate("封面", aspect_ratio="9:16")

    assert data == png
    assert seen == ["POST"], "b64 分支不应发起下载请求"


@pytest.mark.asyncio
async def test_download_failure_message(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.test/missing.png"}]})
        return httpx.Response(500, text="cdn error")

    _patch(monkeypatch, handler)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面")
    msg = str(ei.value)
    assert "下载生成图失败（HTTP 500）" in msg
    assert "Base64" not in msg


@pytest.mark.asyncio
async def test_download_rejects_oversize(monkeypatch):
    big = b"\x89PNG\r\n\x1a\n" + b"x" * (MAX_IMAGE_BYTES + 1)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.test/big.png"}]})
        return httpx.Response(200, content=big)

    _patch(monkeypatch, handler)
    with pytest.raises(ValueError) as ei:
        await _provider().generate("封面")
    assert "超过 8MB" in str(ei.value)


@pytest.mark.asyncio
async def test_download_rejects_non_http_scheme(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"data": [{"url": "file:///etc/passwd"}]})

    _patch(monkeypatch, handler)
    with pytest.raises(ValueError) as ei:
        await _provider().generate("封面")
    assert "协议不受支持" in str(ei.value)
    assert len(calls) == 1, "非 http(s) 不得发起下载"


@pytest.mark.asyncio
async def test_download_rejects_non_image_bytes(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.test/x.bin"}]})
        return httpx.Response(200, content=b"not an image")

    _patch(monkeypatch, handler)
    with pytest.raises(ValueError) as ei:
        await _provider().generate("封面")
    assert "不是有效的图片格式" in str(ei.value)


@pytest.mark.asyncio
async def test_upstream_400_surfaces_provider_message(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "size 1024x1536 not supported"}})

    _patch(monkeypatch, handler)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面", aspect_ratio="9:16")
    assert "HTTP 400" in str(ei.value)
    assert "size 1024x1536 not supported" in str(ei.value)


@pytest.mark.asyncio
async def test_empty_or_unknown_response_errors(monkeypatch):
    def empty_handler(request):
        return httpx.Response(200, json={"data": []})

    _patch(monkeypatch, empty_handler)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面")
    assert "未返回图片数据" in str(ei.value)

    def unknown_handler(request):
        return httpx.Response(200, json={"data": [{}]})

    _patch(monkeypatch, unknown_handler)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面")
    assert "既无 b64_json 也无 url" in str(ei.value)


@pytest.mark.asyncio
async def test_size_mapping_kept(monkeypatch):
    sizes = []

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(json.loads(request.content)["size"])
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}]})

    _patch(monkeypatch, handler)
    p = _provider()
    await p.generate("a", aspect_ratio="9:16")
    await p.generate("b", aspect_ratio="16:9")
    assert sizes == ["832x1472", "1472x832"]


# ---------------------------------------------------------------------------
# Bug 2：404 model_not_found（magpie 上游路由偶发命中未加载模型的节点）
# ---------------------------------------------------------------------------

def _patch_sleep(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(image_mod, "_sleep", fake_sleep)
    return sleeps


@pytest.mark.asyncio
async def test_404_model_not_found_retries_then_success(monkeypatch):
    png = _png()
    posts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        posts["n"] += 1
        if posts["n"] <= 3:
            return httpx.Response(404, json={"code": "model_not_found",
                                             "error": {"message": "model_not_found"}})
        return httpx.Response(200, json={
            "data": [{"b64_json": base64.b64encode(png).decode()}],
        })

    _patch(monkeypatch, handler)
    sleeps = _patch_sleep(monkeypatch)
    data = await _provider().generate("封面")

    assert data == png
    assert posts["n"] == 4          # 1 次原始 + 3 次重试
    assert sleeps == [1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_404_model_not_found_exhausted_passes_through(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": "model_not_found",
                                         "error": {"message": "model_not_found"}})

    _patch(monkeypatch, handler)
    sleeps = _patch_sleep(monkeypatch)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面")

    msg = str(ei.value)
    assert "HTTP 404" in msg and "model_not_found" in msg
    assert sleeps == [1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_404_other_reason_not_retried(monkeypatch):
    posts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        posts["n"] += 1
        return httpx.Response(404, json={"error": {"message": "no such route"}})

    _patch(monkeypatch, handler)
    sleeps = _patch_sleep(monkeypatch)
    with pytest.raises(RuntimeError) as ei:
        await _provider().generate("封面")

    assert posts["n"] == 1
    assert sleeps == []
    assert "no such route" in str(ei.value)

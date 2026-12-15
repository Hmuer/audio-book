"""W197：LLM 图片消息通道（chat_structured_with_images）测试。

覆盖：两张图的消息体构造（image_url data URL、压缩后长边 ≤768）、
模型不支持图片时的明确错误码（配置声明 / 网关 400 两种路径）、
结构化解析失败时带图重试。
"""
from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel


class _Verdict(BaseModel):
    verdict: str = "pass"
    reason: str = ""


def _png(path: Path, w: int = 64, h: int = 48) -> Path:
    """用 ffmpeg 生成一张真实 PNG（项目运行环境已有 ffmpeg）。"""
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
             "-i", f"color=c=red:s={w}x{h}", "-frames:v", "1", str(path)],
            check=True, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:  # pragma: no cover
        pytest.skip(f"ffmpeg 不可用，跳过图片测试: {e}")
    return path


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _cfg(model_id: str = "group/book", *, vision=None, base_url: str = "https://magpie.test/v1") -> str:
    entry: dict = {"id": model_id, "label": model_id, "kind": "llm", "thinking": False}
    if vision is not None:
        entry["vision"] = vision
    return json.dumps({
        "providers": [{
            "id": "magpie", "label": "magpie", "enabled": True,
            "api_key": "sk-test", "base_url": base_url, "models": [entry],
        }],
        "active": {"llm": {"provider_id": "magpie", "model_id": model_id}},
    }, ensure_ascii=False)


class _Resp:
    def __init__(self, status_code=200, content="{\"verdict\": \"pass\", \"reason\": \"ok\"}"):
        self.status_code = status_code
        self.headers: dict = {}
        if status_code >= 400:
            self._body = {"error": {"message": content}}
        else:
            self._body = {
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230},
            }
        self.text = json.dumps(self._body, ensure_ascii=False)

    def json(self):
        return self._body


def _install(monkeypatch, llm_mod, responses):
    calls: list[dict] = []

    class _FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kw):
            calls.append({"url": url, "json": kw.get("json")})
            return responses[min(len(calls), len(responses)) - 1]

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", _FakeClient)
    return calls


def _provider(monkeypatch, llm_mod, cfg_json):
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "PROVIDERS_CONFIG", cfg_json)
    monkeypatch.setattr(settings, "ACTIVE_LLM_PROVIDER", "magpie")
    monkeypatch.setattr(settings, "ACTIVE_LLM_MODEL", "group/book")
    llm_mod.reset_quota_breaker()
    llm_mod.reset_rate_cap()
    return llm_mod.MiniMaxLLMProvider()


# ---------------------------------------------------------------------------
# 消息体构造：两张图 + 压缩
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_images_body_has_text_and_two_image_parts(monkeypatch, tmp_path):
    from backend.app.ai.providers.minimax import llm as llm_mod

    big = _png(tmp_path / "gen.png", 1600, 900)
    ref = _png(tmp_path / "ref.png", 64, 48)
    prov = _provider(monkeypatch, llm_mod, _cfg())
    calls = _install(monkeypatch, llm_mod, [_Resp()])
    usage: list = []

    out = await prov.chat_structured_with_images(
        "判断这张分镜图", [str(big), str(ref)], _Verdict,
        system_prompt="质检员", max_retries=1, usage_sink=usage.append,
    )
    assert out.verdict == "pass"

    body = calls[0]["json"]
    assert body["model"] == "group/book"
    user = next(m for m in body["messages"] if m["role"] == "user")
    assert isinstance(user["content"], list)
    kinds = [p["type"] for p in user["content"]]
    assert kinds == ["text", "image_url", "image_url"]
    assert user["content"][0]["text"] == "判断这张分镜图"
    # system 仍是文本
    sys_msg = next(m for m in body["messages"] if m["role"] == "system")
    assert isinstance(sys_msg["content"], str)

    parts = [p["image_url"]["url"] for p in user["content"][1:]]
    for url in parts:
        assert url.startswith("data:image/png;base64,")
        raw = base64.b64decode(url.split(",", 1)[1])
        w, h = _png_size(raw)
        assert max(w, h) <= 768, f"压缩后长边应 ≤768，实际 {w}x{h}"
    # 1600x900 被等比缩到 768 长边
    w0, h0 = _png_size(base64.b64decode(parts[0].split(",", 1)[1]))
    assert (w0, h0) == (768, 432)
    assert usage and usage[0].tokens_in == 1200 and usage[0].tokens_out == 30


@pytest.mark.asyncio
async def test_plain_text_call_body_is_unchanged(monkeypatch):
    """没有图片时 user.content 仍是字符串（不能破坏所有既有文本调用）。"""
    from backend.app.ai.providers.minimax import llm as llm_mod

    prov = _provider(monkeypatch, llm_mod, _cfg())
    calls = _install(monkeypatch, llm_mod, [_Resp()])
    await prov.chat_structured("只返回 JSON", _Verdict, max_retries=1)
    user = next(m for m in calls[0]["json"]["messages"] if m["role"] == "user")
    assert isinstance(user["content"], str)


def test_image_limits_and_url_rejection(tmp_path):
    from backend.app.ai.vision import build_image_parts

    img = _png(tmp_path / "a.png")
    with pytest.raises(ValueError, match="最多支持 2 张"):
        build_image_parts([str(img), str(img), str(img)])
    with pytest.raises(ValueError, match="至少需要 1 张"):
        build_image_parts([])
    with pytest.raises(ValueError, match="远程图片"):
        build_image_parts(["https://example.com/a.png"])
    # data URL 输入也支持
    from backend.app.ai.vision import encode_image_data_url

    data_url = encode_image_data_url(img)
    parts = build_image_parts([data_url])
    assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


# ---------------------------------------------------------------------------
# 能力探测 / 错误码
# ---------------------------------------------------------------------------

def test_image_input_capability_reads_provider_flag_and_heuristics():
    from backend.app.ai.base import image_input_capability
    from backend.app.core import config as cfgmod

    old = cfgmod.settings.PROVIDERS_CONFIG
    try:
        cfgmod.settings.PROVIDERS_CONFIG = _cfg("group/book", vision=True)
        assert image_input_capability() is True
        cfgmod.settings.PROVIDERS_CONFIG = _cfg("group/book", vision=False)
        assert image_input_capability() is False
        cfgmod.settings.PROVIDERS_CONFIG = _cfg("gpt-4o-mini")
        assert image_input_capability() is True
        cfgmod.settings.PROVIDERS_CONFIG = _cfg("group/book")
        assert image_input_capability() is None  # 未知：允许尝试，由网关 400 兜底
    finally:
        cfgmod.settings.PROVIDERS_CONFIG = old


@pytest.mark.asyncio
async def test_unsupported_model_raises_code_without_http(monkeypatch, tmp_path):
    from backend.app.ai.base import LLMImageUnsupportedError
    from backend.app.ai.providers.minimax import llm as llm_mod

    img = _png(tmp_path / "a.png")
    prov = _provider(monkeypatch, llm_mod, _cfg("group/book", vision=False))
    calls = _install(monkeypatch, llm_mod, [_Resp()])

    with pytest.raises(LLMImageUnsupportedError) as ei:
        await prov.chat_structured_with_images("看图", [str(img)], _Verdict)
    assert ei.value.code == "llm_image_unsupported"
    assert "group/book" in str(ei.value)
    assert calls == [], "能力已声明不支持时不应发 HTTP"


@pytest.mark.asyncio
async def test_gateway_400_image_rejected_maps_to_code_and_no_retry(monkeypatch, tmp_path):
    from backend.app.ai.base import LLMImageUnsupportedError
    from backend.app.ai.providers.minimax import llm as llm_mod

    img = _png(tmp_path / "a.png")
    prov = _provider(monkeypatch, llm_mod, _cfg())
    calls = _install(monkeypatch, llm_mod, [
        _Resp(400, "This model does not support image input (image_url)"),
    ])

    with pytest.raises(LLMImageUnsupportedError) as ei:
        await prov.chat_structured_with_images(
            "看图", [str(img)], _Verdict, max_retries=3,
        )
    assert ei.value.code == "llm_image_unsupported"
    assert len(calls) == 1, "确定性不支持，不应重试 3 次"


@pytest.mark.asyncio
async def test_gateway_400_non_image_error_still_plain_runtime_error(monkeypatch, tmp_path):
    """400 与图片无关（如参数错）不能被误判成「不支持图片」。"""
    from backend.app.ai.base import LLMImageUnsupportedError
    from backend.app.ai.providers.minimax import llm as llm_mod

    img = _png(tmp_path / "a.png")
    prov = _provider(monkeypatch, llm_mod, _cfg())
    _install(monkeypatch, llm_mod, [_Resp(400, "invalid temperature value")])

    with pytest.raises(RuntimeError) as ei:
        await prov.chat_structured_with_images(
            "看图", [str(img)], _Verdict, max_retries=1,
        )
    assert not isinstance(ei.value, LLMImageUnsupportedError)


# ---------------------------------------------------------------------------
# 结构化解析失败重试（带图请求体每次都带图）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_structured_parse_failure_retries_and_keeps_images(monkeypatch, tmp_path):
    from backend.app.ai.providers.minimax import llm as llm_mod

    img = _png(tmp_path / "a.png")
    prov = _provider(monkeypatch, llm_mod, _cfg())
    calls = _install(monkeypatch, llm_mod, [
        _Resp(200, "这不是 JSON"),                          # 第 1 次解析失败
        _Resp(200, '{"verdict": "reject", "reason": "缺元素"}'),  # 第 2 次成功
    ])

    out = await prov.chat_structured_with_images(
        "看图", [str(img)], _Verdict, max_retries=3,
    )
    assert out.verdict == "reject" and out.reason == "缺元素"
    assert len(calls) == 2
    for c in calls:
        user = next(m for m in c["json"]["messages"] if m["role"] == "user")
        assert isinstance(user["content"], list)
        assert any(p["type"] == "image_url" for p in user["content"])
    # 第 2 次带格式纠正提示（复用原重试机制）
    user2 = next(m for m in calls[1]["json"]["messages"] if m["role"] == "user")
    assert "格式纠正" in user2["content"][0]["text"] or "JSON" in user2["content"][0]["text"]


def test_base_default_raises_not_implemented():
    """未实现多模态的 provider/Mock 仍可实例化，调用时明确抛 NotImplementedError。"""
    import asyncio as _asyncio

    from backend.app.ai.base import BaseLLMProvider

    class _OnlyText(BaseLLMProvider):
        name = "only-text"

        async def chat_structured(self, prompt, output_schema, **kw):
            return output_schema()

    p = _OnlyText()
    with pytest.raises(NotImplementedError):
        _asyncio.run(p.chat_structured_with_images("x", ["a.png"], _Verdict))
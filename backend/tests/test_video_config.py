"""视频模型配置地基单测（AI 漫剧 §6.3）：kind=video、get_active("video")、BaseVideoProvider / get_video。"""
from __future__ import annotations

import json

import pytest

from backend.app.core import config as cfgmod
from backend.app.core.config import (
    get_active,
    get_active_video_provider,
    list_providers,
)
from backend.app.ai.base import BaseVideoProvider
from backend.app.ai import factory


def _cfg(providers, active):
    return json.dumps({"providers": providers, "active": active}, ensure_ascii=False)


VIDEO_PROVIDER = {
    "id": "kling", "label": "可灵", "enabled": True, "api_key": "sk-x",
    "base_url": "https://api.klingai.com",
    "models": [{"id": "kling-v1", "label": "可灵 1.0", "kind": "video"}],
}


def test_kind_video_model_is_listable(monkeypatch):
    monkeypatch.setattr(
        cfgmod.settings, "PROVIDERS_CONFIG",
        _cfg([VIDEO_PROVIDER], {"tts": {}, "llm": {}, "image": {}, "video": {}}),
    )
    providers = list_providers()
    assert any(m.get("kind") == "video" for p in providers for m in p.get("models", []))


def test_get_active_video_reads_active_pointer(monkeypatch):
    monkeypatch.setattr(
        cfgmod.settings, "PROVIDERS_CONFIG",
        _cfg([VIDEO_PROVIDER], {"tts": {}, "llm": {}, "image": {},
                                "video": {"provider_id": "kling", "model_id": "kling-v1"}}),
    )
    pid, mid, prov = get_active("video")
    assert (pid, mid) == ("kling", "kling-v1")
    assert prov is not None and prov["id"] == "kling"
    assert get_active_video_provider() is not None


def test_get_active_video_flat_fallback(monkeypatch):
    """active.video 缺失 → 回退扁平 ACTIVE_VIDEO_*（与 tts/llm 相同的 fallback 顺序）。"""
    monkeypatch.setattr(
        cfgmod.settings, "PROVIDERS_CONFIG",
        _cfg([VIDEO_PROVIDER], {"tts": {}, "llm": {}, "image": {}}),
    )
    monkeypatch.setattr(cfgmod.settings, "ACTIVE_VIDEO_PROVIDER", "kling")
    monkeypatch.setattr(cfgmod.settings, "ACTIVE_VIDEO_MODEL", "kling-v1")
    pid, mid, _ = get_active("video")
    assert (pid, mid) == ("kling", "kling-v1")


def test_get_active_video_unconfigured_returns_none(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG", _cfg([], {"tts": {}, "llm": {}, "image": {}}))
    monkeypatch.setattr(cfgmod.settings, "ACTIVE_VIDEO_PROVIDER", "")
    monkeypatch.setattr(cfgmod.settings, "ACTIVE_VIDEO_MODEL", "")
    assert get_active("video") == (None, None, None)
    assert get_active_video_provider() is None


def test_get_video_returns_none_unactivated(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG", _cfg([], {"tts": {}, "llm": {}, "image": {}}))
    assert factory.get_video() is None


def test_get_video_returns_instance_when_registered(monkeypatch):
    class _FakeVideo(BaseVideoProvider):
        provider = "kling"

        async def submit(self, prompt, image_path=None, seconds=5):
            return "task-1"

        async def poll(self, task_id):
            return {"status": "ready", "url": "http://cdn/v.mp4"}

    factory.register_video_provider("kling", lambda: _FakeVideo())
    try:
        monkeypatch.setattr(
            cfgmod.settings, "PROVIDERS_CONFIG",
            _cfg([VIDEO_PROVIDER], {"tts": {}, "llm": {}, "image": {},
                                    "video": {"provider_id": "kling", "model_id": "kling-v1"}}),
        )
        v = factory.get_video()
        assert isinstance(v, BaseVideoProvider)
        assert v.provider == "kling"
    finally:
        factory._VIDEO_REGISTRY.clear()


def test_base_video_provider_default_cancel_noop():
    class _P(BaseVideoProvider):
        async def submit(self, prompt, image_path=None, seconds=5):
            return "t"

        async def poll(self, task_id):
            return {"status": "ready"}

    import asyncio
    assert asyncio.run(_P().cancel("t")) is None


# ---------------------------------------------------------------------------
# HTTP：PUT /api/providers 可保存 kind=video 并同步 ACTIVE_VIDEO_*
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_providers_api_saves_video_kind(_isolate_data_dir, admin_token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app

    payload = {
        "providers": [VIDEO_PROVIDER],
        "active": {"tts": {}, "llm": {}, "image": {},
                   "video": {"provider_id": "kling", "model_id": "kling-v1"}},
    }
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as c:
            r = await c.put("/api/providers", json=payload)
            assert r.status_code == 200, r.text
        assert cfgmod.settings.ACTIVE_VIDEO_PROVIDER == "kling"
        assert cfgmod.settings.ACTIVE_VIDEO_MODEL == "kling-v1"
        pid, mid, _ = get_active("video")
        assert (pid, mid) == ("kling", "kling-v1")
    finally:
        cfgmod.settings.ACTIVE_VIDEO_PROVIDER = ""
        cfgmod.settings.ACTIVE_VIDEO_MODEL = ""

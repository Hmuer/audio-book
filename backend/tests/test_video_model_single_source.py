"""视频模型单一入口（W54）：ACTIVE_VIDEO_MODEL 优先，DRAMA_VIDEO_MODEL 仅回退。"""
from __future__ import annotations

import pytest

from backend.app.core.config import settings


def _creds():
    return {"api_key": "k", "base_url": "https://magpie.test/v1", "model": "",
            "provider_id": "magpie"}


def _patch(monkeypatch, *, active: str, drama: str):
    """active 表示 get_active("video") 解析出的激活模型（PROVIDERS_CONFIG 优先）。"""
    from backend.app.ai import factory as ai_factory
    from backend.app.ai.providers import magpie_video
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod, "get_active", lambda kind: (
        "magpie", active,
        {"id": "magpie", "base_url": "https://magpie.test/v1", "api_key": "k"},
    ))
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", drama)
    monkeypatch.setattr(magpie_video, "resolve_magpie_credentials", _creds)
    return ai_factory


def test_active_video_model_wins(monkeypatch):
    ai_factory = _patch(monkeypatch, active="opendesign/doubao-seedance-2-5-flash-261115",
                        drama="opendesign/magi-2")
    prov = ai_factory._magpie_video_factory()
    assert prov is not None and prov.model == "opendesign/doubao-seedance-2-5-flash-261115"


def test_falls_back_to_drama_model_when_active_empty(monkeypatch):
    ai_factory = _patch(monkeypatch, active="", drama="opendesign/magi-2")
    prov = ai_factory._magpie_video_factory()
    assert prov is not None and prov.model == "opendesign/magi-2"


def test_active_from_providers_config_wins_even_if_flat_setting_empty(monkeypatch):
    """重启后扁平 ACTIVE_VIDEO_MODEL 可能为空，但 PROVIDERS_CONFIG.active.video 有值。"""
    from backend.app.core import config as cfgmod
    from backend.app.ai.providers import magpie_video

    monkeypatch.setattr(cfgmod.settings, "ACTIVE_VIDEO_MODEL", "")  # 扁平字段为空
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", "opendesign/magi-2")
    monkeypatch.setattr(cfgmod, "get_active", lambda kind: (
        "magpie", "opendesign/doubao-seedance-2-5-flash-261115",
        {"id": "magpie", "base_url": "https://magpie.test/v1", "api_key": "k"},
    ))
    monkeypatch.setattr(magpie_video, "resolve_magpie_credentials", _creds)
    from backend.app.ai import factory as ai_factory
    prov = ai_factory._magpie_video_factory()
    assert prov.model == "opendesign/doubao-seedance-2-5-flash-261115"


def test_both_empty_returns_none(monkeypatch):
    ai_factory = _patch(monkeypatch, active="", drama="")
    assert ai_factory._magpie_video_factory() is None


@pytest.mark.asyncio
async def test_put_providers_syncs_drama_video_model(_isolate_data_dir, admin_token,
                                                     monkeypatch):
    """保存「激活视频」后 DRAMA_VIDEO_MODEL 与之一致，设置页回显同步。"""
    monkeypatch.setattr(settings, "DRAMA_VIDEO_MODEL", "stale/old-model")
    cfg = {
        "providers": [{
            "id": "magpie", "label": "magpie 网关", "enabled": True,
            "api_key": "test-key", "base_url": "https://magpie.test/v1",
            "models": [
                {"id": "opendesign/magi-2", "label": "magi-2", "kind": "video"},
                {"id": "opendesign/doubao-seedance-2-5-flash-261115",
                 "label": "seedance", "kind": "video"},
            ],
        }],
        "active": {
            "tts": {}, "llm": {}, "image": {},
            "video": {"provider_id": "magpie",
                      "model_id": "opendesign/doubao-seedance-2-5-flash-261115"},
        },
    }
    async with _client(admin_token) as c:
        r = await c.put("/api/providers", json=cfg)
        assert r.status_code == 200, r.text
        # 切到另一个模型也会同步
        cfg["active"]["video"]["model_id"] = "opendesign/magi-2"
        r = await c.put("/api/providers", json=cfg)
        assert r.status_code == 200, r.text

        rows = {x["key"]: x for x in (await c.get("/api/settings")).json()}

    from backend.app.core import config as cfgmod
    assert cfgmod.settings.ACTIVE_VIDEO_MODEL == "opendesign/magi-2"
    assert cfgmod.settings.DRAMA_VIDEO_MODEL == "opendesign/magi-2"
    assert rows["DRAMA_VIDEO_MODEL"]["value"] == "opendesign/magi-2"


@pytest.mark.asyncio
async def test_put_providers_clearing_video_clears_override(_isolate_data_dir, admin_token,
                                                            monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_VIDEO_MODEL", "opendesign/magi-2")
    cfg = {
        "providers": [{
            "id": "magpie", "label": "magpie", "enabled": True,
            "api_key": "k", "base_url": "https://magpie.test/v1",
            "models": [{"id": "opendesign/magi-2", "label": "magi-2", "kind": "video"}],
        }],
        "active": {"tts": {}, "llm": {}, "image": {}, "video": {}},
    }
    async with _client(admin_token) as c:
        r = await c.put("/api/providers", json=cfg)
        assert r.status_code == 200, r.text
    from backend.app.core import config as cfgmod
    assert cfgmod.settings.ACTIVE_VIDEO_MODEL == ""
    assert cfgmod.settings.DRAMA_VIDEO_MODEL == ""


def test_label_explains_following_active_video():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    label = _EDITABLE_SETTINGS["DRAMA_VIDEO_MODEL"][2]
    assert "跟随" in label and "覆盖" in label


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )

"""GET /api/settings 的 PROVIDERS_CONFIG 必须脱敏；PUT 收到掩码不得覆盖真实 key。"""
from __future__ import annotations

import json

import pytest


PROVIDERS = {
    "providers": [
        {
            "id": "magpie", "label": "magpie 网关", "enabled": True,
            "api_key": "sk-magpie-SECRET-9a8b", "secret": "sk-secret-XYZ",
            "app_id": "1234567890",
            "base_url": "https://magpie.example.com",
            "models": [{"id": "opendesign/nano-banana-2", "label": "nano", "kind": "image"}],
        },
        {
            "id": "doubao", "label": "豆包", "enabled": False,
            "api_key": "", "secret": "", "app_id": "",
            "base_url": "https://openspeech.bytedance.com",
            "models": [{"id": "volcano_tts", "label": "豆包 TTS", "kind": "tts"}],
        },
    ],
    "active": {
        "tts": {"provider_id": "doubao", "model_id": "volcano_tts"},
        "llm": {"provider_id": "", "model_id": ""},
        "image": {"provider_id": "magpie", "model_id": "opendesign/nano-banana-2"},
        "video": {"provider_id": "", "model_id": ""},
    },
}


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


def _row(rows, key):
    return next(x for x in rows if x["key"] == key)


def _providers_config_value(rows) -> str:
    row = _row(rows, "PROVIDERS_CONFIG")
    assert isinstance(row["value"], str)
    return row["value"]


@pytest.mark.asyncio
async def test_get_settings_masks_provider_secrets(_isolate_data_dir, admin_token,
                                                  monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        json.dumps(PROVIDERS, ensure_ascii=False))
    async with _client(admin_token) as c:
        r = await c.get("/api/settings")
        assert r.status_code == 200
        body = r.text  # 整段响应都不得出现明文
        for plain in ("sk-magpie-SECRET-9a8b", "sk-secret-XYZ", "1234567890"):
            assert plain not in body, plain

        cfg = json.loads(_providers_config_value(r.json()))

    provs = {p["id"]: p for p in cfg["providers"]}
    assert provs["magpie"]["api_key"] == "***"
    assert provs["magpie"]["secret"] == "***"
    assert provs["magpie"]["app_id"] == "***"
    # 其它字段原样
    assert provs["magpie"]["base_url"] == "https://magpie.example.com"
    assert provs["magpie"]["models"][0]["id"] == "opendesign/nano-banana-2"
    assert cfg["active"]["image"]["model_id"] == "opendesign/nano-banana-2"
    # 未配置 key 的厂商保持空串，不变成掩码
    assert provs["doubao"]["api_key"] == ""


@pytest.mark.asyncio
async def test_put_settings_masked_key_keeps_existing(_isolate_data_dir, admin_token,
                                                      monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        json.dumps(PROVIDERS, ensure_ascii=False))
    async with _client(admin_token) as c:
        rows = (await c.get("/api/settings")).json()
        masked = json.loads(_providers_config_value(rows))
        # 前端把 GET 到的掩码原样回传（只改了一个无关字段）
        masked["providers"][0]["label"] = "magpie 网关（改名）"
        r = await c.put("/api/settings", json={"updates": {"PROVIDERS_CONFIG": masked}})
        assert r.status_code == 200
        assert "PROVIDERS_CONFIG" in r.json()["updated"]

    saved = json.loads(cfgmod.settings.PROVIDERS_CONFIG)
    magpie = next(p for p in saved["providers"] if p["id"] == "magpie")
    assert magpie["api_key"] == "sk-magpie-SECRET-9a8b"
    assert magpie["secret"] == "sk-secret-XYZ"
    assert magpie["app_id"] == "1234567890"
    assert magpie["label"] == "magpie 网关（改名）"


@pytest.mark.asyncio
async def test_put_settings_real_key_overwrites(_isolate_data_dir, admin_token,
                                                monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        json.dumps(PROVIDERS, ensure_ascii=False))
    async with _client(admin_token) as c:
        new_cfg = json.loads(json.dumps(PROVIDERS, ensure_ascii=False))
        new_cfg["providers"][0]["api_key"] = "sk-brand-new-KEY"
        r = await c.put("/api/settings", json={"updates": {"PROVIDERS_CONFIG": new_cfg}})
        assert r.status_code == 200

    saved = json.loads(cfgmod.settings.PROVIDERS_CONFIG)
    magpie = next(p for p in saved["providers"] if p["id"] == "magpie")
    assert magpie["api_key"] == "sk-brand-new-KEY"
    # 没动的 secret 保持原值（真实值，不是掩码）
    assert magpie["secret"] == "sk-secret-XYZ"


@pytest.mark.asyncio
async def test_put_settings_new_provider_with_mask_becomes_empty(_isolate_data_dir,
                                                                admin_token, monkeypatch):
    """新增厂商无法还原掩码，回落空串而不是把「***」当 key 存进库。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        json.dumps(PROVIDERS, ensure_ascii=False))
    async with _client(admin_token) as c:
        new_cfg = json.loads(json.dumps(PROVIDERS, ensure_ascii=False))
        new_cfg["providers"].append({
            "id": "newvendor", "label": "新厂商", "enabled": True,
            "api_key": "***", "base_url": "https://new.example.com", "models": [],
        })
        r = await c.put("/api/settings", json={"updates": {"PROVIDERS_CONFIG": new_cfg}})
        assert r.status_code == 200

    saved = json.loads(cfgmod.settings.PROVIDERS_CONFIG)
    newv = next(p for p in saved["providers"] if p["id"] == "newvendor")
    assert newv["api_key"] == ""


@pytest.mark.asyncio
async def test_providers_endpoint_still_redacts(_isolate_data_dir, admin_token,
                                                monkeypatch):
    """/api/providers 本来就脱敏，改动不能让它回显明文。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        json.dumps(PROVIDERS, ensure_ascii=False))
    async with _client(admin_token) as c:
        r = await c.get("/api/providers")
        assert r.status_code == 200
        assert "sk-magpie-SECRET-9a8b" not in r.text
        provs = {p["id"]: p for p in r.json()["providers"]}
        assert provs["magpie"]["api_key"] == "***9a8b"
        assert provs["magpie"]["api_key_configured"] is True

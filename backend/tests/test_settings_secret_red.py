"""W147：`GET/PUT /api/settings` 对凭据键必须脱敏；非敏感键回真实值。"""
from __future__ import annotations

import pytest

S3_AK = "AKID-test-ACCESS-SECRET-abcd1234"
S3_SK = "sk-s3-secret-0123456789"
LLM_KEY = "sk-llm-legacy-0123456789"


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_get_settings_masks_secret_keys(_isolate_data_dir, admin_token, monkeypatch):
    """洞 1：S3_* / LLM_API_KEY 等不得明文回显；非敏感键仍是真值。"""
    from backend.app.core import config as cfg

    monkeypatch.setattr(cfg.settings, "S3_ACCESS_KEY", S3_AK)
    monkeypatch.setattr(cfg.settings, "S3_SECRET_KEY", S3_SK)
    monkeypatch.setattr(cfg.settings, "LLM_API_KEY", LLM_KEY)
    monkeypatch.setattr(cfg.settings, "NOVEL_CHAPTER_WORDS", 4321)

    async with _client(admin_token) as c:
        r = await c.get("/api/settings")
        assert r.status_code == 200
        assert S3_AK not in r.text and S3_SK not in r.text and LLM_KEY not in r.text, (
            "响应体里绝不能出现凭据明文"
        )
        rows = {x["key"]: x["value"] for x in r.json()}

    assert rows["S3_ACCESS_KEY"] == "***" + S3_AK[-4:] == "***1234"
    assert rows["S3_SECRET_KEY"] == "***" + S3_SK[-4:]
    assert rows["LLM_API_KEY"] == "***" + LLM_KEY[-4:]
    # 非敏感键照旧返回真值
    assert rows["NOVEL_CHAPTER_WORDS"] == 4321


@pytest.mark.asyncio
async def test_get_settings_unset_secret_is_empty(_isolate_data_dir, admin_token, monkeypatch):
    """未配置时不回显空掩码（避免显示「***」误导成已配置）。"""
    from backend.app.core import config as cfg

    monkeypatch.setattr(cfg.settings, "S3_SECRET_KEY", "")
    async with _client(admin_token) as c:
        rows = {x["key"]: x["value"] for x in (await c.get("/api/settings")).json()}
    assert rows["S3_SECRET_KEY"] == ""


@pytest.mark.asyncio
async def test_put_settings_echo_is_masked_and_not_persisted(
    _isolate_data_dir, admin_token, monkeypatch,
):
    """洞 1/2：PUT 回显不带明文，且敏感键不回写 app_settings。"""
    from sqlalchemy import select

    from backend.app.db.models import AppSetting
    from backend.app.db.session import get_session_factory
    from backend.app.core import config as cfg

    new_ak = "AKID-new-value-" + "z" * 12
    monkeypatch.setattr(cfg.settings, "S3_ACCESS_KEY", S3_AK)

    async with _client(admin_token) as c:
        r = await c.put("/api/settings", json={"updates": {"S3_ACCESS_KEY": new_ak}})
        assert r.status_code == 200
        assert new_ak not in r.text, "PUT 响应不得回显明文"
        assert "S3_ACCESS_KEY" in r.json()["updated"]
        assert "不入库" in r.json()["note"], "要明确告知敏感键未持久化"

        rows = {x["key"]: x["value"] for x in (await c.get("/api/settings")).json()}
        assert rows["S3_ACCESS_KEY"].startswith("***"), "PUT 后 GET 仍必须脱敏"

    async with get_session_factory()() as s:
        key = (
            await s.execute(select(AppSetting.key).where(AppSetting.key == "S3_ACCESS_KEY"))
        ).scalar_one_or_none()
    assert key is None, "敏感键不得写入 app_settings"


@pytest.mark.asyncio
async def test_masked_placeholder_keeps_existing_secret(_isolate_data_dir, admin_token, monkeypatch):
    """前端把掩码原样回传时，不得把「***1234」当成新密钥保存。"""
    from backend.app.core import config as cfg

    monkeypatch.setattr(cfg.settings, "S3_ACCESS_KEY", S3_AK)
    async with _client(admin_token) as c:
        masked = "***" + S3_AK[-4:]
        r = await c.put("/api/settings", json={"updates": {"S3_ACCESS_KEY": masked}})
        assert r.status_code == 200
        assert cfg.settings.S3_ACCESS_KEY == S3_AK, "掩码回传必须保留原值"
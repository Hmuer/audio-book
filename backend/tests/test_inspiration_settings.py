"""设置项：INSPIRATION_* 进入可编辑分组，搜索 API Key 脱敏回显 + 占位符不覆盖。"""
from __future__ import annotations

import json

import pytest

from backend.app.api.routes import _EDITABLE_SETTINGS
from backend.app.core.config import settings


EXPECTED = {
    "INSPIRATION_ENABLED": "bool",
    "INSPIRATION_DAILY_TIME": "str",
    "INSPIRATION_TIMEZONE": "str",
    "INSPIRATION_ITEMS_PER_RUN": "int",
    "INSPIRATION_DEDUPE_DAYS": "int",
    "INSPIRATION_SIGNAL_WINDOW_HOURS": "int",
    "INSPIRATION_MAX_SIGNALS": "int",
    "INSPIRATION_FETCH_TIMEOUT_SECONDS": "int",
    "INSPIRATION_LLM_MODEL": "str",
    "INSPIRATION_SEARCH_QUERIES_JSON": "json",
    "INSPIRATION_CIRCUIT_FAILURES": "int",
    "INSPIRATION_ALERT_WEBHOOK": "str",
    "INSPIRATION_RETENTION_DAYS": "int",
}


def test_all_inspiration_settings_are_editable_in_group():
    for key, typ in EXPECTED.items():
        assert key in _EDITABLE_SETTINGS, key
        entry = _EDITABLE_SETTINGS[key]
        assert entry[0] == typ, (key, entry[0])
        assert entry[1] == "灵感", (key, entry[1])
        assert hasattr(settings, key), key


def test_min_sources_setting_removed():
    """选题不再按来源数量设门槛：INSPIRATION_MIN_SOURCES 必须从设置项与 Settings 移除。"""
    assert "INSPIRATION_MIN_SOURCES" not in _EDITABLE_SETTINGS
    assert not hasattr(settings, "INSPIRATION_MIN_SOURCES")


def test_search_provider_settings_removed():
    """Tavily/Bocha 已替换为 magpie web_search：这两个设置项必须移除。"""
    for key in ("INSPIRATION_SEARCH_PROVIDER", "INSPIRATION_SEARCH_API_KEY"):
        assert key not in _EDITABLE_SETTINGS, key
        assert not hasattr(settings, key), key


def test_default_search_queries():
    queries = json.loads(settings.INSPIRATION_SEARCH_QUERIES_JSON)
    assert isinstance(queries, list) and len(queries) == 5
    assert queries[0] == "漫剧 爆款 题材 2026"


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_settings_endpoint_has_inspiration_group_without_search_keys(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.get("/api/settings")
        assert r.status_code == 200
        rows = {x["key"]: x for x in r.json()}
        assert rows["INSPIRATION_DAILY_TIME"]["value"] == "05:00"
        assert rows["INSPIRATION_TIMEZONE"]["value"] == "Asia/Shanghai"
        assert rows["INSPIRATION_DAILY_TIME"]["group"] == "灵感"
        # 已移除的搜索设置不得再暴露
        assert "INSPIRATION_SEARCH_PROVIDER" not in rows
        assert "INSPIRATION_SEARCH_API_KEY" not in rows
        # 保存一个灵感设置仍可用（证明分组未破坏）
        r = await c.put("/api/settings", json={"updates": {"INSPIRATION_CIRCUIT_FAILURES": 3}})
        assert r.status_code == 200
        assert settings.INSPIRATION_CIRCUIT_FAILURES == 3


@pytest.mark.asyncio
async def test_json_array_setting_can_be_saved(_isolate_data_dir, admin_token, monkeypatch):
    monkeypatch.setattr(settings, "INSPIRATION_SEARCH_QUERIES_JSON", "[]")
    async with _client(admin_token) as c:
        r = await c.put("/api/settings", json={"updates": {
            "INSPIRATION_SEARCH_QUERIES_JSON": ["漫剧 爆款", "短剧 分账"],
        }})
        assert r.status_code == 200
        assert "INSPIRATION_SEARCH_QUERIES_JSON" in r.json()["updated"]
    assert json.loads(settings.INSPIRATION_SEARCH_QUERIES_JSON) == ["漫剧 爆款", "短剧 分账"]

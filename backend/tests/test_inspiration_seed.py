"""默认来源 seed 单测：空表 seed N 条（每条一个查询词）、非空不 seed、owner 归属。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from backend.app.db.models import InspirationSource, User
from backend.app.services.inspiration import scheduler
from backend.app.services.inspiration.scheduler import (
    DEFAULT_SOURCE_URL,
    _default_queries,
)


async def _sources(session) -> list[InspirationSource]:
    return (
        await session.execute(
            select(InspirationSource).order_by(InspirationSource.id)
        )
    ).scalars().all()


async def _source_count(session) -> int:
    return (
        await session.execute(select(func.count()).select_from(InspirationSource))
    ).scalar_one()


@pytest.mark.asyncio
async def test_seed_empty_table_creates_sources_per_query_plus_html_ranks(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    queries = _default_queries()
    html_templates = scheduler.HTML_RANK_SOURCES
    assert len(queries) == 5, "默认查询词应为 5 条"
    expected_total = len(queries) + len(html_templates)
    assert await scheduler.seed_default_sources() == expected_total

    async with get_session_factory()() as s:
        rows = await _sources(s)
        assert len(rows) == expected_total, "5 条 api + N 条 html 榜单"
        admin = (
            await s.execute(select(User).where(User.username == "admin"))
        ).scalar_one()

        source_ids = {r.id for r in rows}
        assert len(source_ids) == expected_total, "每个来源独立 source_id"

        api_rows = [r for r in rows if r.source_type == "api"]
        html_rows = [r for r in rows if r.source_type == "html"]
        assert len(api_rows) == 5
        assert len(html_rows) == len(html_templates)

        for r, q in zip(api_rows, queries):
            assert r.owner_user_id == admin.id
            assert r.url == DEFAULT_SOURCE_URL
            assert r.enabled is True and r.weight == 1.0
            assert r.name == f"灵感搜索 · {q}"
            assert json.loads(r.config_json) == {"query": q, "max_results": 20}

        for r, tpl in zip(html_rows, html_templates):
            assert r.owner_user_id == admin.id
            assert r.enabled is True and r.weight == float(tpl.get("weight") or 1.0)
            assert r.url == tpl["url"]
            assert r.name == tpl["name"]
            cfg = json.loads(r.config_json)
            assert cfg["item_selector"] == tpl["config_json"]["item_selector"]
            assert cfg["title_selector"] == tpl["config_json"]["title_selector"]
            assert json.loads(r.headers_json) == (tpl.get("headers_json") or {})

    # 幂等：再次调用不重复插入
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == expected_total


@pytest.mark.asyncio
async def test_seed_skips_when_table_not_empty(_isolate_data_dir, admin_token):
    """表里已有来源（如用户手动插入的 api 来源）→ 不再 seed。"""
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        admin = (
            await s.execute(select(User).where(User.username == "admin"))
        ).scalar_one()
        s.add(InspirationSource(
            owner_user_id=admin.id, name="用户自建", source_type="rss",
            url="https://example.com/rss", enabled=True, weight=1.0,
            config_json="{}", headers_json="{}",
        ))
        await s.commit()

    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 1
        row = (await _sources(s))[0]
        assert row.name == "用户自建"


@pytest.mark.asyncio
async def test_seed_skips_without_admin(_isolate_data_dir, db_session):
    """没有 admin 用户时不 seed，也不抛错。"""
    from backend.app.db.session import get_session_factory

    # db_session 只 init_db、不 seed admin；此时 users 表为空
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 0


@pytest.mark.asyncio
async def test_seed_skips_when_no_default_queries(_isolate_data_dir, admin_token, monkeypatch):
    """默认查询词为空时不 seed。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_QUERIES_JSON", "[]")
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 0

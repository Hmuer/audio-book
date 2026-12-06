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
async def test_seed_empty_table_creates_one_source_per_query(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    queries = _default_queries()
    assert len(queries) == 5, "默认查询词应为 5 条"
    assert await scheduler.seed_default_sources() == 5

    async with get_session_factory()() as s:
        rows = await _sources(s)
        assert len(rows) == 5, "每条默认查询词一条来源"
        admin = (
            await s.execute(select(User).where(User.username == "admin"))
        ).scalar_one()

        source_ids = {r.id for r in rows}
        assert len(source_ids) == 5, "5 个独立 source_id"
        for r, q in zip(rows, queries):
            assert r.owner_user_id == admin.id
            assert r.source_type == "api"
            assert r.url == DEFAULT_SOURCE_URL
            assert r.enabled is True
            assert r.weight == 1.0
            assert r.name == f"灵感搜索 · {q}"
            assert len(r.name) <= 128
            assert json.loads(r.config_json) == {"query": q, "max_results": 20}

    # 幂等：再次调用不重复插入
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 5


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

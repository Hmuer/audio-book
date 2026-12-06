"""默认来源 seed 单测：空表 seed、非空不 seed、owner 归属。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from backend.app.db.models import InspirationSource, User
from backend.app.services.inspiration import scheduler
from backend.app.services.inspiration.scheduler import (
    DEFAULT_SOURCE_NAME,
    DEFAULT_SOURCE_URL,
)


async def _source_count(session) -> int:
    return (
        await session.execute(select(func.count()).select_from(InspirationSource))
    ).scalar_one()


@pytest.mark.asyncio
async def test_seed_empty_table_creates_one_api_source(_isolate_data_dir, admin_token):
    from backend.app.db.session import get_session_factory

    assert await scheduler.seed_default_sources() == 1

    async with get_session_factory()() as s:
        total = await _source_count(s)
        assert total == 1
        row = (await s.execute(select(InspirationSource))).scalar_one()
        assert row.name == DEFAULT_SOURCE_NAME
        assert row.source_type == "api"
        assert row.url == DEFAULT_SOURCE_URL
        assert row.enabled is True
        assert row.weight == 1.0
        cfg = json.loads(row.config_json)
        assert cfg == {"query": "", "max_results": 20}

        # owner 归属：第一个管理员用户（seed admin）
        admin = (
            await s.execute(select(User).where(User.username == "admin"))
        ).scalar_one()
        assert row.owner_user_id == admin.id

    # 幂等：再次调用不重复插入
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 1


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
        row = (await s.execute(select(InspirationSource))).scalar_one()
        assert row.name == "用户自建"


@pytest.mark.asyncio
async def test_seed_skips_without_admin(_isolate_data_dir, db_session):
    """没有 admin 用户时不 seed，也不抛错。"""
    from backend.app.db.session import get_session_factory

    # db_session 只 init_db、不 seed admin；此时 users 表为空
    assert await scheduler.seed_default_sources() == 0
    async with get_session_factory()() as s:
        assert await _source_count(s) == 0

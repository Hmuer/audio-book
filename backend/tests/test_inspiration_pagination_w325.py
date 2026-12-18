"""W325：灵感列表/运行列表的分页上限改为静默截断，不再 422。"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from backend.app.db.models import InspirationItem


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed_items(n: int) -> None:
    from backend.app.db.session import get_session_factory

    base = dict(
        owner_user_id=None, run_id="run_x", item_date=date(2026, 12, 6),
        title="被宗门除名后我靠养猪成圣", logline="一句话卖点",
        recommended_type="drama", audience="male", audience_detail="18-30 男",
        genre_major="玄幻", genre_minor="东方玄幻", theme="核心情绪价值",
        hook="钩子", protagonist_json="{}", scale_json="{}",
        novel_payload_json=json.dumps({
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "长" * 300, "notes": "", "target_chapters": 20,
            "words_per_chapter": 2500,
        }, ensure_ascii=False),
        drama_payload_json=json.dumps({
            "style": "2D国漫厚涂", "episodes_target": 10,
            "duration_target_sec": 90, "aspect_ratio": "9:16",
        }, ensure_ascii=False),
        status="new", created_at=_now(), updated_at=_now(),
    )
    factory = get_session_factory()
    async with factory() as s:
        for i in range(n):
            s.add(InspirationItem(**{**base, "dedupe_key": f"k{i}"}))
        await s.commit()


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_list_page_size_over_cap_is_truncated(_isolate_data_dir, admin_token):
    await _seed_items(105)
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations", params={"page_size": 200})
        assert r.status_code == 200
        body = r.json()
        assert body["page_size"] == 100
        assert len(body["items"]) == 100
        assert body["total"] == 105

        # 上限内保持原值
        r = await c.get("/api/inspirations", params={"page_size": 50})
        assert r.status_code == 200
        assert r.json()["page_size"] == 50


@pytest.mark.asyncio
async def test_list_page_size_invalid_still_422(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        for value in (0, -1, "abc"):
            r = await c.get("/api/inspirations", params={"page_size": value})
            assert r.status_code == 422, value


@pytest.mark.asyncio
async def test_runs_page_size_over_cap_is_truncated(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/runs", params={"page_size": 200})
        assert r.status_code == 200
        body = r.json()
        assert body["page_size"] == 100
        assert body["items"] == []

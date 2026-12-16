"""W277：灵感计数接口 `GET /api/inspirations/stats` 的口径与权限隔离。

锁住的契约（见 README「灵感计数接口」）：
- `total` 与 `GET /api/inspirations`（不带参数、默认不含重复项）的 total 一致；
- `pending` 与列表页筛选「待评估」（status=new，默认不含重复项）的 total 一致；
- `adopted` 含被合并的重复项；
- `duplicate_count` = duplicate_of_id IS NOT NULL 的条数；
- 普通用户之间零泄漏，admin 看全部（且与列表 admin 视角一致）；
- 空库返回 200 + 全 0，而不是 404（顺带锁住 /stats 没被 /{item_id} 吞掉，那会 422）。
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _make_user(username: str) -> str:
    """建普通用户，返回 JWT。"""
    from backend.app.db.models import User
    from backend.app.db.session import get_session_factory, init_db
    from backend.app.services.auth import create_access_token, hash_password

    await init_db()
    async with get_session_factory()() as s:
        s.add(User(username=username, password_hash=hash_password("pw123456"),
                   is_active=True, must_change_password=False))
        await s.commit()
    token, _ = create_access_token(username)
    return token


async def _uid_of(token: str) -> int:
    """从 token 解出 username，再取 user_id。"""
    from backend.app.db.models import User
    from backend.app.db.session import get_session_factory
    from backend.app.services.auth import decode_token

    username = decode_token(token)
    assert username
    async with get_session_factory()() as s:
        uid = (await s.execute(select(User.id).where(User.username == username))).scalar_one()
    return int(uid)


async def _seed_item(
    owner_user_id: int | None,
    *,
    key: str,
    status: str = "new",
    duplicate_of_id: int | None = None,
) -> int:
    from backend.app.db.models import InspirationItem
    from backend.app.db.session import get_session_factory

    factory = get_session_factory()
    async with factory() as s:
        item = InspirationItem(
            owner_user_id=owner_user_id,
            run_id="run_w277",
            item_date=date(2026, 12, 17),
            title=f"灵感-{key}",
            logline="一句话卖点",
            recommended_type="drama",
            audience="male",
            genre_major="玄幻",
            genre_minor="东方玄幻",
            theme="核心情绪价值",
            hook="钩子",
            dedupe_key=key,
            status=status,
            duplicate_of_id=duplicate_of_id,
            created_at=_now(),
            updated_at=_now(),
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)
        return item.id


def _client(token: str):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _get_stats(token: str) -> dict:
    async with _client(token) as c:
        r = await c.get("/api/inspirations/stats")
        assert r.status_code == 200, r.text
        return r.json()


async def _list_total(token: str, **params) -> int:
    async with _client(token) as c:
        r = await c.get("/api/inspirations", params=params)
        assert r.status_code == 200, r.text
        return r.json()["total"]


@pytest.mark.asyncio
async def test_stats_empty_returns_zeros(_isolate_data_dir, admin_token):
    """空库 200 + 全 0（不是 404）。"""
    token = await _make_user("w277_empty")
    d = await _get_stats(token)
    assert d == {"total": 0, "pending": 0, "adopted": 0, "duplicate_count": 0}


@pytest.mark.asyncio
async def test_stats_contract_keys(_isolate_data_dir, admin_token):
    token = await _make_user("w277_keys")
    d = await _get_stats(token)
    assert set(d) == {"total", "pending", "adopted", "duplicate_count"}
    assert all(isinstance(v, int) for v in d.values())


@pytest.mark.asyncio
async def test_stats_total_matches_list_default(_isolate_data_dir, admin_token):
    """total == 列表默认 total：重复项不计、跨用户不计。"""
    token = await _make_user("w277_owner")
    uid = await _uid_of(token)
    await _seed_item(uid, key="a1")
    await _seed_item(uid, key="a2")
    await _seed_item(uid, key="a3", status="rejected")
    await _seed_item(uid, key="a4", status="adopted")
    # 两条被合并的重复项：不进 total，但进 duplicate_count
    await _seed_item(uid, key="a5", duplicate_of_id=1)
    await _seed_item(uid, key="a6", duplicate_of_id=1)
    # 另一个用户的数据
    other = await _make_user("w277_other")
    await _seed_item(await _uid_of(other), key="b1")

    stats = await _get_stats(token)
    assert stats["total"] == await _list_total(token)
    assert stats["total"] == 4
    assert stats["duplicate_count"] == 2


@pytest.mark.asyncio
async def test_stats_pending_matches_list_status_filter(_isolate_data_dir, admin_token):
    """pending == 列表「待评估」筛选（status=new）的 total，重复项同样不计。"""
    token = await _make_user("w277_pending")
    uid = await _uid_of(token)
    await _seed_item(uid, key="n1")
    await _seed_item(uid, key="n2")
    await _seed_item(uid, key="n3", status="adopted")
    await _seed_item(uid, key="n4", status="rejected")
    # 一条「待评估」但已被合并到别处的重复项：列表看不到，pending 也不能算
    await _seed_item(uid, key="n5", status="new", duplicate_of_id=1)

    stats = await _get_stats(token)
    assert stats["pending"] == await _list_total(token, status="new")
    assert stats["pending"] == 2


@pytest.mark.asyncio
async def test_stats_adopted_includes_duplicates(_isolate_data_dir, admin_token):
    """已采用含重复项：被合并的条目只要 status=adopted 就计入。"""
    token = await _make_user("w277_adopted")
    uid = await _uid_of(token)
    await _seed_item(uid, key="d1", status="adopted")
    await _seed_item(uid, key="d2", status="adopted", duplicate_of_id=1)
    await _seed_item(uid, key="d3", status="new")
    stats = await _get_stats(token)
    assert stats["adopted"] == 2
    assert stats["total"] == 2  # d1 + d3，重复项 d2 不进 total


@pytest.mark.asyncio
async def test_stats_isolation_no_leak(_isolate_data_dir, admin_token):
    """普通用户之间零泄漏：各自只看到自己的数；admin 看全部。"""
    alice = await _make_user("w277_alice")
    bob = await _make_user("w277_bob")
    uid_a = await _uid_of(alice)
    uid_b = await _uid_of(bob)
    await _seed_item(uid_a, key="ia1")
    await _seed_item(uid_a, key="ia2")
    await _seed_item(uid_a, key="ia3", status="adopted")
    await _seed_item(uid_b, key="ib1")

    sa = await _get_stats(alice)
    sb = await _get_stats(bob)
    assert sa == {"total": 3, "pending": 2, "adopted": 1, "duplicate_count": 0}
    assert sb == {"total": 1, "pending": 1, "adopted": 0, "duplicate_count": 0}

    # admin 视角 = 两人之和，且与列表 admin 视角的 total 一致
    sadm = await _get_stats(admin_token)
    assert sadm["total"] == 4
    assert sadm["total"] == await _list_total(admin_token)
    assert sadm["pending"] == 3

"""W302：需求地图统计接口（契约、缺数据 null、换手率算法、降级）。

覆盖：
- 空库 → forms 为空而不是 500；
- 只有 1 天 → 换手率/新面孔/名次变动为 null 且 note 正确；
- 两天 → turnover_top_n = 对称差/2N、new_faces = 今日 topN 中历史未出现数；
- 未归类（起点分类不在 v0.1 字典）、coarse 映射、L2 主题分格；
- CSV 坏掉 → 降级为未归类不 500；
- CSV mtime 变更 → 内存缓存失效；
- 未登录 401、days 越界 422。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from backend.app.core.config import settings
from backend.app.db.models import InspirationSnapshot
from backend.app.services import demand_map as dm


def _today() -> date:
    return datetime.now(ZoneInfo(settings.INSPIRATION_TIMEZONE)).date()


def _client(token: str | None = None) -> AsyncClient:
    from backend.app.main import app

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)


async def _seed(session, source_key: str, day: date, entries) -> None:
    """entries: [(item_key, rank, fields_dict)]"""
    for item_key, rank, fields in entries:
        session.add(
            InspirationSnapshot(
                source_key=source_key,
                snapshot_date=day,
                item_key=item_key,
                platform="test",
                rank_pos=rank,
                list_size=max(20, len(entries)),
                fields_json=json.dumps(fields, ensure_ascii=False),
                status="ok",
            )
        )
    await session.commit()


def _iqiyi_anime(key: str, rank: int, tag: str = "悬疑") -> tuple[str, int, dict]:
    return key, rank, {
        "title": f"漫剧{key}",
        "url": f"https://iqiyi.test/{key}",
        "board_filter": "",
        "genre_tags": [tag],
        "list_name": "漫剧热播榜",
        "metric_name": "实时热度",
        "metric_value": 1000 + rank,
    }


async def _query(session, days: int = 7) -> dict:
    return await dm.build_demand_map(session, days=days)


@pytest.mark.asyncio
async def test_empty_database_returns_empty_forms(db_session, admin_token):
    async with _client(admin_token) as c:
        r = await c.get("/api/demand-map")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["forms"] == []
    assert body["sufficiency"]["days_available"] == 0
    assert body["sufficiency"]["ready"] is False
    assert body["window"]["days"] == 7
    assert [u["key"] for u in body["unavailable"]] == [
        "supply_total", "gap", "vacancy_days", "revenue_share"
    ]
    assert set(body["legend"]) == {"turnover_top_n", "new_faces"}


@pytest.mark.asyncio
async def test_unauthenticated_401(admin_token):
    async with _client() as c:
        r = await c.get("/api/demand-map")
    assert r.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, 31, -1])
async def test_days_out_of_range_422(admin_token, days):
    async with _client(admin_token) as c:
        r = await c.get("/api/demand-map", params={"days": days})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_one_day_metrics_null_with_note(db_session):
    today = _today()
    await _seed(db_session, "iqiyi_anime", today, [
        _iqiyi_anime(f"a{i}", i, "悬疑") for i in range(1, 26)
    ])
    body = await _query(db_session, days=7)
    manju = next(f for f in body["forms"] if f["form"] == "manju")
    cells = [c for c in manju["cells"] if c["genre_l2"] == "悬疑"]
    assert len(cells) == 1
    cell = cells[0]
    assert cell["genre_l1"] == dm.L2_GROUP_LABEL
    m = cell["metrics"]
    assert m["samples"] == 25 and m["days"] == 1 and m["top_n"] == 20
    assert m["turnover_top_n"] is None
    assert m["new_faces"] is None
    assert m["rank_churn"] is None
    assert m["heat_median"] is not None
    items = cell["items"]
    assert len(items) == 20
    assert [item["rank"] for item in items] == list(range(1, 21))
    assert all(item["platform"] == "爱奇艺" for item in items)
    assert all(item["date"] == today.isoformat() for item in items)
    assert items[0]["title"] == "漫剧a1"
    assert items[0]["url"] == "https://iqiyi.test/a1"
    assert cell["entries"] == items
    assert "仅 1 天样本" in cell["quality"]["note"]
    assert "L2 主题分格" in cell["quality"]["note"]
    assert body["sufficiency"]["days_available"] == 1
    assert body["sufficiency"]["ready"] is False


@pytest.mark.asyncio
async def test_two_days_turnover_and_new_faces(db_session):
    today = _today()
    day1 = today - timedelta(days=1)
    day2 = today
    # 第 1 天 top20：a1..a20；第 2 天：a1..a15 原位保留，a16..a20 掉出，b1..b5 新进。
    await _seed(db_session, "iqiyi_anime", day1, [
        _iqiyi_anime(f"a{i}", i) for i in range(1, 21)
    ])
    await _seed(db_session, "iqiyi_anime", day2, [
        *[_iqiyi_anime(f"a{i}", i) for i in range(1, 16)],
        *[_iqiyi_anime(f"b{i}", 15 + i) for i in range(1, 6)],
    ])
    body = await _query(db_session, days=7)
    cell = next(
        c for c in next(f for f in body["forms"] if f["form"] == "manju")["cells"]
        if c["genre_l2"] == "悬疑"
    )
    m = cell["metrics"]
    # 对称差：{a16..a20} ∪ {b1..b5} = 10 → 10 / (2*20) = 0.25
    assert m["turnover_top_n"] == pytest.approx(0.25)
    assert m["new_faces"] == 5
    assert m["rank_churn"] == pytest.approx(0.0)
    assert m["samples"] == 25 and m["days"] == 2
    assert body["sufficiency"]["days_available"] == 2
    assert body["sufficiency"]["ready"] is True
    assert "历史不足 7 天" in cell["quality"]["note"]


@pytest.mark.asyncio
async def test_new_faces_counts_only_top_n(db_session):
    today = _today()
    day1 = today - timedelta(days=1)
    # 第 1 天：a1..a20；第 2 天 top20 全是新条目，另有排名 21 的新条目不应计入 new_faces。
    await _seed(db_session, "iqiyi_anime", day1, [
        _iqiyi_anime(f"a{i}", i) for i in range(1, 21)
    ])
    await _seed(db_session, "iqiyi_anime", today, [
        *[_iqiyi_anime(f"c{i}", i) for i in range(1, 21)],
        _iqiyi_anime("c21", 21),
    ])
    body = await _query(db_session)
    cell = next(
        c for c in next(f for f in body["forms"] if f["form"] == "manju")["cells"]
        if c["genre_l2"] == "悬疑"
    )
    assert cell["metrics"]["new_faces"] == 20
    assert cell["metrics"]["turnover_top_n"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_items_empty_when_no_real_title(db_session):
    today = _today()
    key, rank, fields = _iqiyi_anime("a1", 1, "悬疑")
    fields["title"] = ""
    await _seed(db_session, "iqiyi_anime", today, [(key, rank, fields)])
    body = await _query(db_session)
    cell = next(f for f in body["forms"] if f["form"] == "manju")["cells"][0]
    assert cell["metrics"]["samples"] == 1
    assert cell["items"] == []
    assert cell["entries"] == []


@pytest.mark.asyncio
async def test_items_include_below_top_n_when_present(db_session):
    today = _today()
    await _seed(db_session, "iqiyi_anime", today, [
        _iqiyi_anime(f"a{i}", i, "悬疑") for i in range(21, 26)
    ])
    body = await _query(db_session)
    cell = next(f for f in body["forms"] if f["form"] == "manju")["cells"][0]
    assert cell["metrics"]["samples"] == 5
    assert [item["rank"] for item in cell["items"]] == [21, 22, 23, 24, 25]


@pytest.mark.asyncio
async def test_unclassified_qidian(db_session):
    today = _today()
    await _seed(db_session, "qidian_newbook", today, [
        (f"q{i}", i, {
            "title": f"小说{i}",
            "category_path": "玄幻/东方玄幻",
            "genre_major": "玄幻",
            "votes": 500 + i,
        })
        for i in range(1, 6)
    ])
    body = await _query(db_session)
    novel = next(f for f in body["forms"] if f["form"] == "novel")
    assert len(novel["cells"]) == 1
    cell = novel["cells"][0]
    assert cell["genre_l1"] == dm.UNCLASSIFIED_LABEL
    assert cell["genre_l2"] == ""
    assert cell["metrics"]["samples"] == 5
    assert cell["metrics"]["heat_median"] == 503
    assert "分类未对齐 taxonomy" in cell["quality"]["note"]


@pytest.mark.asyncio
async def test_coarse_mapping_marks_approx(db_session):
    today = _today()
    await _seed(db_session, "iqiyi_short", today, [
        (f"s{i}", i, {
            "title": f"短剧{i}",
            "board_filter": "",
            "genre_tags": ["爱情"],
            "list_name": "短剧热播榜",
            "metric_name": "实时热度",
            "metric_value": 100 + i,
        })
        for i in range(1, 4)
    ])
    body = await _query(db_session)
    short = next(f for f in body["forms"] if f["form"] == "short_drama")
    cell = next(c for c in short["cells"] if c["genre_l1"] == "言情")
    assert cell["quality"]["approx"] is True
    assert "coarse" in cell["quality"]["note"]


@pytest.mark.asyncio
async def test_broken_taxonomy_degrades_to_unclassified(db_session, tmp_path, monkeypatch):
    today = _today()
    bad = tmp_path / "bad.csv"
    bad.write_text("not,a,valid,csv\n1,2,3\n", encoding="utf-8")
    monkeypatch.setattr(dm, "_TAXONOMY_PATH", bad)
    dm._reset_taxonomy_cache()
    try:
        await _seed(db_session, "iqiyi_anime", today, [
            _iqiyi_anime(f"a{i}", i, "悬疑") for i in range(1, 6)
        ])
        body = await _query(db_session)
        manju = next(f for f in body["forms"] if f["form"] == "manju")
        assert len(manju["cells"]) == 1
        assert manju["cells"][0]["genre_l1"] == dm.UNCLASSIFIED_LABEL
        assert manju["cells"][0]["metrics"]["samples"] == 5
    finally:
        dm._reset_taxonomy_cache()


@pytest.mark.asyncio
async def test_taxonomy_cache_invalidated_on_mtime(db_session, tmp_path, monkeypatch):
    today = _today()
    csv_path = tmp_path / "tax.csv"
    header = "canonical_id,canonical_name,level,source,source_key,source_name,mapping_type,note\n"
    csv_path.write_text(header + "L2-14,悬疑,L2,iqiyi,anime/悬疑,悬疑,exact,\n", encoding="utf-8")
    monkeypatch.setattr(dm, "_TAXONOMY_PATH", csv_path)
    dm._reset_taxonomy_cache()
    try:
        await _seed(db_session, "iqiyi_anime", today, [
            _iqiyi_anime(f"a{i}", i, "悬疑") for i in range(1, 4)
        ])
        first = await _query(db_session)
        cell = next(f for f in first["forms"] if f["form"] == "manju")["cells"][0]
        assert cell["genre_l2"] == "悬疑"

        # 改字典（换成另一节点）并让 mtime/size 变化 → 缓存必须失效。
        csv_path.write_text(header + "L2-13,古代,L2,iqiyi,anime/悬疑,悬疑,exact,\n", encoding="utf-8")
        os.utime(csv_path, (datetime.now().timestamp() + 5,) * 2)
        second = await _query(db_session)
        cell2 = next(f for f in second["forms"] if f["form"] == "manju")["cells"][0]
        assert cell2["genre_l2"] == "古代"
    finally:
        dm._reset_taxonomy_cache()


@pytest.mark.asyncio
async def test_bad_fields_json_skipped_without_500(db_session):
    today = _today()
    db_session.add(
        InspirationSnapshot(
            source_key="iqiyi_anime",
            snapshot_date=today,
            item_key="bad1",
            platform="test",
            rank_pos=1,
            list_size=20,
            fields_json="{not-json",
            status="ok",
        )
    )
    await db_session.commit()
    body = await _query(db_session)
    assert body["forms"] == []
    assert body["sufficiency"]["days_available"] == 0

"""W300：红果「体裁×题材」路径切片日差分（题材级疑似上新）。

口径：这是「某题材切片前 120 名里的新面孔数（疑似上新）」，
不是该题材全部新增，也不是全站题材新增；站点每切片 800 条封顶。
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from backend.app.db.models import InspirationSnapshotRun
from backend.app.services.inspiration import snapshots as snapshots_mod
from backend.app.services.inspiration.snapshots import (
    CAT_STATE_RETENTION_DAYS,
    HONGGUO_CAT_GENRES,
    HONGGUO_CAT_TOPICS,
    HONGGUO_CAT_PAGES,
    HONGGUO_CAT_PAGE_SIZE,
    SOURCE_BLUEPRINTS,
    SourceResult,
    available_source_keys,
    assert_robots_allowed,
    build_sources,
    cat_item_key,
    cat_run_note,
    cat_slice_path,
    cat_slice_state_dir,
    cat_slice_url,
    cat_state_base,
    fetch_hongguo_cat,
    find_previous_sitemap_state,
    parse_cat_slice_ids,
    save_cat_sidecars,
    save_sitemap_state,
    sitemap_state_path,
    upsert_results,
)

DAY = date(2026, 12, 17)


def _slice_html(ids: list[str]) -> bytes:
    cards = "".join(
        f'<a class="pc-card" href="/detail?series_id={sid}">'
        f'<div class="pc-title">占位</div></a>'
        for sid in ids
    )
    return f"<html><body><div class='pc-list'>{cards}</div></body></html>".encode()


def _ids(start: int, count: int = HONGGUO_CAT_PAGE_SIZE) -> list[str]:
    return [str(start + i) for i in range(count)]


def _pages(pairs, *, first_id: int = 1, pages: int = HONGGUO_CAT_PAGES,
           per: int = HONGGUO_CAT_PAGE_SIZE) -> dict[str, bytes]:
    """给每个路径铺满 pages 页（每页 per 条），返回 url→HTML 映射。"""
    mapping: dict[str, bytes] = {}
    base = first_id
    for genre, topic in pairs:
        for page in range(1, pages + 1):
            mapping[cat_slice_url(genre, topic, page)] = _slice_html(
                _ids(base + (page - 1) * per, per)
            )
        base += pages * per
    return mapping


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200):
        self.content = body
        self.status_code = status
        self.headers: dict[str, str] = {}
        self.url = None


def _patch_get(monkeypatch, mapping: dict[str, bytes | tuple[bytes, int]]) -> None:
    async def fake_safe_get(client, url, *, headers=None, timeout=0.0, max_redirects=3):
        value = mapping.get(url)
        if isinstance(value, tuple):
            return _FakeResp(value[0], value[1])
        if value is None:
            return _FakeResp(b"not-found", 404)
        return _FakeResp(value)

    monkeypatch.setattr(snapshots_mod, "_safe_get", fake_safe_get)


def _spec():
    return build_sources(DAY, keys=["hongguo_cat"])[0]


def _fast(monkeypatch) -> None:
    monkeypatch.setattr(snapshots_mod, "HONGGUO_CAT_INTERVAL", 0.0)


# ---------------------------------------------------------------------------
# 注册表、URL 合规
# ---------------------------------------------------------------------------

def test_registry_has_independent_cat_source():
    assert "hongguo_cat" in available_source_keys()
    blueprint = next(b for b in SOURCE_BLUEPRINTS if b.key == "hongguo_cat")
    assert blueprint.runner is fetch_hongguo_cat
    assert blueprint.parser is None, "多请求+状态差分，逻辑全在 runner 里"
    assert blueprint.record_key == "hongguo_cat_new"
    assert blueprint.platform == "hongguo"
    spec = blueprint.build(DAY)
    assert spec.key == "hongguo_cat" and spec.record_key == "hongguo_cat_new"
    # 这是新增独立源，不许借用 hongguo_sitemap 的入库名/状态目录。
    sitemap = next(b for b in SOURCE_BLUEPRINTS if b.key == "hongguo_sitemap")
    assert sitemap.record_key != spec.record_key


def test_paths_cover_two_genres_six_topics():
    pairs = [(g, t) for g in HONGGUO_CAT_GENRES for t in HONGGUO_CAT_TOPICS]
    assert pairs == list(snapshots_mod._CAT_PATH_PAIRS)
    assert len(pairs) == 12
    assert set(HONGGUO_CAT_GENRES) == {"ai-drama", "comic-drama"}
    assert {"romance", "suspense", "costume", "urban", "fantasy",
            "supernatural"} == set(HONGGUO_CAT_TOPICS)


def test_urls_only_use_path_style_and_page_param():
    forbidden = ("topic=", "sort_type=", "time=", "gender=", "background=",
                 "setting=")
    for genre in HONGGUO_CAT_GENRES:
        for topic in HONGGUO_CAT_TOPICS:
            for page in range(1, HONGGUO_CAT_PAGES + 1):
                url = cat_slice_url(genre, topic, page)
                assert cat_slice_path(genre, topic) in url
                assert f"?page={page}" in url
                for bad in forbidden:
                    assert bad not in url, f"robots 禁止的 query 参数出现在 {url}"
                assert assert_robots_allowed(url) is None


def test_url_rejects_unregistered_paths_and_pages():
    with pytest.raises(ValueError):
        cat_slice_url("real-drama", "romance", 1)
    with pytest.raises(ValueError):
        cat_slice_url("ai-drama", "not-a-topic", 1)
    with pytest.raises(ValueError):
        cat_slice_url("ai-drama", "romance", 0)
    with pytest.raises(ValueError):
        cat_slice_url("ai-drama", "romance", HONGGUO_CAT_PAGES + 1)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def test_parse_keeps_page_order_and_dedupes():
    html = _slice_html(["9", "2", "9", "10"])
    assert parse_cat_slice_ids(html) == ["9", "2", "10"]


def test_parse_ignores_non_detail_links_and_entities():
    html = (b'<a href="/rank/hot-ai-drama">x</a>'
            b'<a href="/detail?series_id=11&amp;from=list">y</a>')
    assert parse_cat_slice_ids(html) == ["11"]


# ---------------------------------------------------------------------------
# 日差分
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_first_day_has_no_baseline_and_zero_rows(tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"), ("comic-drama", "suspense"))
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    _patch_get(monkeypatch, _pages(pairs))
    spec = _spec()
    result = await fetch_hongguo_cat(
        object(), spec, day=DAY, timeout=5, state_dir=tmp_path)

    assert result.status == "empty" and result.rows == []
    meta = result.meta or {}
    assert meta["paths_total"] == 2 and meta["paths_ok"] == 2
    assert meta["new_total"] == 0 and meta["selected"] == 0
    assert meta["requests"] == 2 * HONGGUO_CAT_PAGES
    assert all(p["state_missing"] is True for p in meta["path_results"])
    assert [p["ids"] for p in meta["path_results"]] == [
        HONGGUO_CAT_PAGES * HONGGUO_CAT_PAGE_SIZE,
        HONGGUO_CAT_PAGES * HONGGUO_CAT_PAGE_SIZE,
    ]
    # 状态文件只由 sidecar 落，runner 只给清单；首日也要有全集供次日差分。
    assert len(result.state_files or []) == 2
    assert "cat_slice" in (result.run_note or "")


@pytest.mark.asyncio
async def test_second_day_diff_only_new_ids_with_required_fields(
        tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"),)
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    mapping = _pages(pairs)
    _patch_get(monkeypatch, mapping)
    base = cat_state_base(tmp_path)
    slice_dir = cat_slice_state_dir(base, "ai-drama", "romance")
    # 昨日基线：今天 120 条里除 47、48 之外都见过，新面孔正好 2 条。
    baseline = [str(i) for i in range(1, 121) if i not in (47, 48)]
    save_sitemap_state(slice_dir, DAY - timedelta(days=1), baseline, {})

    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)

    assert result.status == "ok"
    assert len(result.rows) == 2, "只有新出现的 2 条入库，不重复写存量"
    fields = result.rows[0].fields
    for key in ("genre", "topic", "path", "detail_url", "rank_in_slice",
                "series_id", "page"):
        assert key in fields
    assert fields["genre"] == "ai-drama" and fields["topic"] == "romance"
    assert fields["path"] == "/category/ai-drama/romance"
    assert fields["detail_url"].endswith(f"series_id={fields['series_id']}")
    assert [r.fields["series_id"] for r in result.rows] == ["47", "48"]
    assert [r.fields["rank_in_slice"] for r in result.rows] == [47, 48]
    assert all(r.rank_pos == r.fields["rank_in_slice"] for r in result.rows)
    assert all(r.source_key == "hongguo_cat_new" for r in result.rows)
    assert all(r.platform == "hongguo" for r in result.rows)
    assert result.rows[0].list_size == 120
    assert result.meta["new_total"] == 2
    assert result.meta["path_results"][0]["previous_date"] == \
        (DAY - timedelta(days=1)).isoformat()


@pytest.mark.asyncio
async def test_rank_in_slice_uses_global_position_across_pages(
        tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"),)
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    first = _ids(1)
    second = _ids(25)
    mapping = {
        cat_slice_url("ai-drama", "romance", 1): _slice_html(first),
        cat_slice_url("ai-drama", "romance", 2): _slice_html(second + ["1"]),
        cat_slice_url("ai-drama", "romance", 3): _slice_html([]),
    }
    _patch_get(monkeypatch, mapping)
    base = cat_state_base(tmp_path)
    save_sitemap_state(cat_slice_state_dir(base, "ai-drama", "romance"),
                       DAY - timedelta(days=1), [str(i) for i in range(2, 13)], {})

    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)

    ranks = {r.fields["series_id"]: r.fields["rank_in_slice"] for r in result.rows}
    assert ranks["13"] == 13
    assert ranks["25"] == 25, "第 2 页第 1 条是切片第 25 名"
    assert ranks["1"] == 1, "同一 ID 跨页重复只认首次出现的名次"
    assert result.meta["path_results"][0]["page_404"] is None
    assert result.meta["path_results"][0]["empty_page"] == 3, "200 空列表即到底"


@pytest.mark.asyncio
async def test_404_stops_path_early_and_records_flag(tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"),)
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    mapping = {
        cat_slice_url("ai-drama", "romance", 1): _slice_html(_ids(1)),
        cat_slice_url("ai-drama", "romance", 2): _slice_html(_ids(25)),
        cat_slice_url("ai-drama", "romance", 3): (b"404 page", 404),
    }
    _patch_get(monkeypatch, mapping)
    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)

    path_meta = result.meta["path_results"][0]
    assert path_meta["status"] == "ok"
    assert path_meta["page_404"] == 3
    assert path_meta["pages_ok"] == 2
    assert result.meta["requests"] == 3, "404 之后一页都不许再翻，也不许重试"
    assert result.meta["page_404"] == ["ai-drama/romance@p3"]
    assert result.meta["paths_ok"] == 1 and result.meta["paths_failed"] == 0


@pytest.mark.asyncio
async def test_failed_path_is_isolated_and_never_overwrites_state(
        tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"), ("ai-drama", "suspense"))
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    mapping = _pages(pairs)
    # romance 第 2 页炸了；suspense 正常。
    mapping[cat_slice_url("ai-drama", "romance", 2)] = (b"boom", 500)
    _patch_get(monkeypatch, mapping)
    base = cat_state_base(tmp_path)
    romance_dir = cat_slice_state_dir(base, "ai-drama", "romance")
    suspense_dir = cat_slice_state_dir(base, "ai-drama", "suspense")
    save_sitemap_state(romance_dir, DAY - timedelta(days=1), _ids(1, 48)[:46], {})
    save_sitemap_state(suspense_dir, DAY - timedelta(days=1), _ids(49, 20), {})

    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)

    by_topic = {p["topic"]: p for p in result.meta["path_results"]}
    assert by_topic["romance"]["status"] == "failed"
    assert by_topic["romance"]["new"] == 0
    assert by_topic["suspense"]["status"] == "ok"
    assert by_topic["suspense"]["new"] > 0
    # 失败路径不产行、不落状态；成功路径照常产行。
    wrote = {item["dir"] for item in result.state_files or []}
    assert str(romance_dir) not in wrote
    assert str(suspense_dir) in wrote
    assert all(r.fields["topic"] == "suspense" for r in result.rows)
    assert result.meta["paths_failed"] == 1
    assert result.status == "ok"
    # 昨天的 romance 状态仍在，不会被一份残缺/空全集覆盖。
    assert find_previous_sitemap_state(romance_dir, DAY)[1] is not None


@pytest.mark.asyncio
async def test_all_paths_failed_yields_failed_run(tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"),)
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    _patch_get(monkeypatch, {
        cat_slice_url("ai-drama", "romance", 1): (b"boom", 503),
    })
    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)
    assert result.status == "failed"
    assert result.rows == [] and result.state_files == []
    assert "ai-drama/romance" in (result.error or "")


@pytest.mark.asyncio
async def test_same_series_in_two_slices_gets_two_rows(tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"), ("ai-drama", "suspense"))
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    mapping: dict[str, bytes] = {}
    for genre, topic in pairs:
        for page in range(1, HONGGUO_CAT_PAGES + 1):
            mapping[cat_slice_url(genre, topic, page)] = _slice_html(
                _ids(1 + (page - 1) * HONGGUO_CAT_PAGE_SIZE)
            )
    _patch_get(monkeypatch, mapping)
    base = cat_state_base(tmp_path)
    # 两个切片各自有昨日基线（都见过 999999，今天没有它）。
    for genre, topic in pairs:
        save_sitemap_state(cat_slice_state_dir(base, genre, topic),
                           DAY - timedelta(days=1), ["999999"], {})

    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)
    keys = [r.item_key for r in result.rows]
    # 同一 series_id 在两个题材下各算一次，item_key 不能互相吞掉。
    same = [r for r in result.rows if r.fields["series_id"] == "1"]
    assert {r.fields["topic"] for r in same} == {"romance", "suspense"}
    assert len({r.item_key for r in same}) == 2
    assert cat_item_key("ai-drama", "romance", "1") != \
        cat_item_key("ai-drama", "suspense", "1")
    assert len(keys) == len(set(keys))


# ---------------------------------------------------------------------------
# 状态文件
# ---------------------------------------------------------------------------

def test_each_path_keeps_own_state_and_three_days(tmp_path):
    base = cat_state_base(tmp_path)
    for genre, topic in (("ai-drama", "romance"), ("comic-drama", "costume")):
        direction = cat_slice_state_dir(base, genre, topic)
        for back in range(5):
            save_sitemap_state(direction, DAY - timedelta(days=back), ["1"], {})
    kept = sorted(p.name for p in
                  cat_slice_state_dir(base, "ai-drama", "romance").glob("ids-*.json.gz"))
    assert len(kept) == CAT_STATE_RETENTION_DAYS == 3
    other = cat_slice_state_dir(base, "comic-drama", "costume")
    assert (other / "ids-2026-12-17.json.gz").is_file()
    assert not (other / "ids-2026-12-13.json.gz").exists()
    assert (cat_slice_state_dir(base, "ai-drama", "romance")
            / "ids-2026-12-17.json.gz").is_file()


def test_save_cat_sidecars_writes_only_successful_paths(tmp_path):
    base = cat_state_base(tmp_path)
    ok_dir = cat_slice_state_dir(base, "ai-drama", "romance")
    bad_dir = cat_slice_state_dir(base, "ai-drama", "suspense")
    ok = SourceResult(
        source_key="hongguo_cat", status="empty", snapshot_date=DAY,
        state_files=[{"dir": str(ok_dir), "ids": ["1", "2"],
                      "meta": {"genre": "ai-drama", "topic": "romance"}}],
    )
    failed = SourceResult(
        source_key="hongguo_cat", status="failed", snapshot_date=DAY,
        state_files=[{"dir": str(bad_dir), "ids": ["9"],
                      "meta": {"genre": "ai-drama", "topic": "suspense"}}],
    )
    written = save_cat_sidecars([ok, failed])
    assert [str(p) for p in written] == [str(ok_dir / "ids-2026-12-17.json.gz")]
    assert sitemap_state_path(ok_dir, DAY).is_file()
    assert not sitemap_state_path(bad_dir, DAY).exists(), "失败路径绝不动旧状态"
    meta = json.loads((ok_dir / "runs-2026-12-17.json").read_text())
    assert meta["topic"] == "romance"


# ---------------------------------------------------------------------------
# 运行摘要（runs 表没有 meta 列，复用 error 列）
# ---------------------------------------------------------------------------

def test_run_note_is_one_line_and_bounded():
    meta = {
        "paths_total": 12, "paths_ok": 11, "paths_failed": 1,
        "new_total": 37, "requests": 60, "elapsed_ms": 142000,
        "page_404": ["ai-drama/suspense@p4"], "truncated": False,
        "path_results": [
            {"genre": "ai-drama", "topic": "romance", "status": "ok",
             "ids": 120, "new": 3},
            {"genre": "ai-drama", "topic": "supernatural", "status": "failed",
             "ids": 96, "new": 0},
        ],
    }
    note = cat_run_note(meta)
    assert len(note) <= 512
    assert "paths=12" in note and "new=37" in note and "req=60" in note
    assert "ai-drama/romance:ok,120,3" in note
    assert "ai-drama/supernatural:fail,96,0" in note


@pytest.mark.asyncio
async def test_upsert_writes_run_note_into_error_column(db_session):
    note = ("cat_slice paths=12 ok=12 fail=0 new=3 req=60 elapsed_ms=1000 "
            "404=0 trunc=0; ai-drama/romance:ok,120,3")
    assert len(note) <= 512
    result = SourceResult(
        source_key="hongguo_cat", status="empty", snapshot_date=DAY,
        run_note=note, record_key="hongguo_cat_new",
    )
    await upsert_results(db_session, [result])
    row = (await db_session.execute(
        select(InspirationSnapshotRun).where(
            InspirationSnapshotRun.source_key == "hongguo_cat_new",
            InspirationSnapshotRun.snapshot_date == DAY,
        )
    )).scalar_one()
    assert row.error == note, "运行元信息必须留在 runs 表（复用 error 列）"
    assert row.item_count == 0 and row.status == "empty"


@pytest.mark.asyncio
async def test_new_limit_caps_selected_rows(tmp_path, monkeypatch):
    pairs = (("ai-drama", "romance"),)
    monkeypatch.setattr(snapshots_mod, "_CAT_PATH_PAIRS", pairs)
    _fast(monkeypatch)
    monkeypatch.setattr(snapshots_mod, "HONGGUO_CAT_NEW_LIMIT", 10)
    _patch_get(monkeypatch, _pages(pairs))
    base = cat_state_base(tmp_path)
    save_sitemap_state(cat_slice_state_dir(base, "ai-drama", "romance"),
                       DAY - timedelta(days=1), ["999999"], {})
    result = await fetch_hongguo_cat(
        object(), _spec(), day=DAY, timeout=5, state_dir=tmp_path)
    assert len(result.rows) == 10
    assert result.meta["new_total"] == 120
    assert result.meta["truncated"] is True
    assert result.meta["path_results"][0]["truncated"] is True

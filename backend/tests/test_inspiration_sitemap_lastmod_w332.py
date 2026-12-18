"""W332：sitemap 的 `lastmod` 口径 —— 解析、`new_by_lastmod` 的切点、截断取最新。

背景（W331 查实）：分片里每个 `<loc>` 都带 `<lastmod>`（秒级、+08:00），
旧解析器只取 id，于是只能算全景差集；差集会被分片窗口位移放大（11,246 vs 真新剧上界 52）。
本文件的用例锁三件事：
1. `lastmod` 必须被解析并保留；
2. `new_by_lastmod` 的切点必须是「上次抓取时刻」（拿不到时退「上一日 00:00」并标记 basis）；
3. 截断时保留的是**最新**的一批，不是最小 id。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
import httpx

from backend.app.services.inspiration import snapshots as snapshots_mod
from backend.app.services.inspiration.snapshots import (
    build_sources,
    fetch_hongguo_sitemap,
    normalize_lastmod,
    parse_sitemap_detail_urls,
    pick_newest_sitemap_ids,
    sitemap_meta_path,
    sitemap_run_note,
    sitemap_state_path,
    save_sitemap_state,
)

DAY = date(2026, 12, 18)
PREV = DAY - timedelta(days=1)
SHARD_URLS = [f"https://hongguoduanju.com/sitemap/hongguoduanju/index{i}.xml" for i in (1, 2)]


# ---------- 脚手架（离线，不碰网络） ----------
class _FakeResp:
    def __init__(self, body: bytes, status: int = 200):
        self.content = body
        self.status_code = status
        self.headers: dict[str, str] = {}
        self.url = httpx.URL("https://hongguoduanju.com/x")


def _patch_get(monkeypatch, mapping: dict[str, bytes]) -> None:
    async def fake_safe_get(client, url, *, headers=None, timeout=0.0, max_redirects=3):
        body = mapping.get(url)
        return _FakeResp(b"not-found", 404) if body is None else _FakeResp(body)

    monkeypatch.setattr(snapshots_mod, "_safe_get", fake_safe_get)


def _index_xml() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><sitemapindex>'
        + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in SHARD_URLS)
        + "</sitemapindex>"
    ).encode()


def _shard_xml(entries: list[tuple[int, str]]) -> bytes:
    body = []
    for sid, lastmod in entries:
        lm = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        body.append(
            f"<url><loc>https://hongguoduanju.com/detail?series_id={sid}</loc>{lm}</url>"
            f"<url><loc>https://hongguoduanju.com/player/{sid}/1</loc></url>"
        )
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset>'
            + "".join(body) + "</urlset>").encode()


def _mapping(entries: list[tuple[int, str]], *, shard_size: int = 100) -> dict[str, bytes]:
    return {
        snapshots_mod.build_sources(DAY, keys=["hongguo_sitemap"])[0].url: _index_xml(),
        SHARD_URLS[0]: _shard_xml(entries[:shard_size]),
        SHARD_URLS[1]: _shard_xml(entries[shard_size:]),
    }


# ---------- 1. 解析器 ----------
def test_parse_detail_urls_keeps_lastmod_and_ignores_players():
    body = _shard_xml([
        (101, "2026-12-17T11:21:24+08:00"),
        (102, ""),                    # 缺 lastmod → 空串，不猜
        (103, "not-a-date"),          # 非法 → 空串
        (101, "2026-12-17T12:00:00+08:00"),  # 同 id 重复出现，调用方取较晚的
    ])
    lastmods, players = parse_sitemap_detail_urls(body)
    assert players == 4, "player URL 一个都不取，但要记账"
    assert lastmods == {
        "101": "2026-12-17T12:00:00+08:00",
        "102": "",
        "103": "",
    }


def test_normalize_lastmod_accepts_date_only_and_rejects_garbage():
    assert normalize_lastmod("2026-12-17") == "2026-12-17T00:00:00+08:00"
    assert normalize_lastmod("2026-12-17T11:21:24+08:00") == "2026-12-17T11:21:24+08:00"
    assert normalize_lastmod("2026-12-17T11:21:24Z").endswith("+00:00")
    assert normalize_lastmod("昨天") == ""
    assert normalize_lastmod("") == ""


def test_parse_detail_urls_falls_back_when_no_url_blocks():
    """兼容没有 <url> 包裹的 XML（旧格式/测试 fixture）：仍能拿到 id，lastmod 记空。"""
    body = (
        b'<urlset><url><loc>https://hongguoduanju.com/detail?series_id=7</loc></url>'
        b'<url><loc>https://hongguoduanju.com/player/7/1</loc></url></urlset>'
    )
    lastmods, players = parse_sitemap_detail_urls(body)
    assert lastmods == {"7": ""} and players == 1


# ---------- 2. new_by_lastmod：切点用「上次抓取时刻」 ----------
@pytest.mark.asyncio
async def test_new_by_lastmod_uses_previous_crawl_time(tmp_path, monkeypatch):
    """有上次抓取时刻时，切点精确到秒：只算「抓完之后被写过」的条目。"""
    save_sitemap_state(
        tmp_path, PREV, [str(i) for i in range(1, 11)],
        {"fetched_at": "2026-12-17T09:05:00+08:00"},
    )
    entries = [(i, "2026-12-10T00:00:00+08:00") for i in range(1, 11)]
    entries += [
        (11, "2026-12-17T03:00:00+08:00"),   # 抓取前写的：appeared 里有、lastmod 口径不算
        (12, "2026-12-17T04:00:00+08:00"),
        (13, "2026-12-17T11:00:00+08:00"),   # 抓取后写的：两个口径都算
        (14, "2026-12-17T23:59:59+08:00"),
    ]
    _patch_get(monkeypatch, _mapping(entries))
    spec = build_sources(DAY, keys=["hongguo_sitemap"])[0]
    result = await fetch_hongguo_sitemap(object(), spec, day=DAY, timeout=5, state_dir=tmp_path)

    meta = result.meta or {}
    assert meta["new_ids"] == 4, "appeared 口径照旧：全量差集"
    assert meta["new_by_lastmod"] == 2, "lastmod 口径排除上次抓取前就已写完的两条"
    assert meta["lastmod_basis"] == "prev_crawl"
    assert meta["lastmod_cutoff"] == "2026-12-17T09:05:00+08:00"
    assert meta["lastmod_missing"] == 0
    note = sitemap_run_note(meta)
    assert "new(appeared)=4" in note and "new(lastmod)=2" in note, "两个数必须分开叫"


@pytest.mark.asyncio
async def test_new_by_lastmod_falls_back_to_prev_day_and_says_so(tmp_path, monkeypatch):
    """没有上次抓取时刻（历史状态文件）→ 退「上一日 00:00」，并在 note 里标 basis=prev_day。"""
    save_sitemap_state(tmp_path, PREV, [str(i) for i in range(1, 11)], {})
    sitemap_meta_path(tmp_path, PREV).unlink()   # 连 runs 文件 mtime 都拿不到
    entries = [(i, "2026-12-10T00:00:00+08:00") for i in range(1, 11)]
    entries += [
        (11, "2026-12-17T03:00:00+08:00"),
        (13, "2026-12-17T11:00:00+08:00"),
        (15, "2026-12-16T23:00:00+08:00"),   # 前一日之前 → 不算
    ]
    _patch_get(monkeypatch, _mapping(entries))
    spec = build_sources(DAY, keys=["hongguo_sitemap"])[0]
    result = await fetch_hongguo_sitemap(object(), spec, day=DAY, timeout=5, state_dir=tmp_path)

    meta = result.meta or {}
    assert meta["new_ids"] == 3
    assert meta["lastmod_basis"] == "prev_day"
    assert meta["lastmod_cutoff"] == "2026-12-17T00:00:00+08:00"
    assert meta["new_by_lastmod"] == 2, "按天切点是上界：抓取前写的也算进来"
    assert "basis=prev_day" in sitemap_run_note(meta)


@pytest.mark.asyncio
async def test_new_by_lastmod_is_na_without_previous_state(tmp_path, monkeypatch):
    """没有上一日全集 → new_by_lastmod 也是 n/a，绝不猜。"""
    _patch_get(monkeypatch, _mapping([(1, "2026-12-17T11:00:00+08:00")]))
    spec = build_sources(DAY, keys=["hongguo_sitemap"])[0]
    result = await fetch_hongguo_sitemap(object(), spec, day=DAY, timeout=5, state_dir=tmp_path)

    meta = result.meta or {}
    assert meta["new_ids"] == 0 and meta["state_missing"] is True
    assert meta["new_by_lastmod"] is None
    assert meta["lastmod_basis"] == "no_prev"
    assert "new(lastmod)=n/a" in sitemap_run_note(meta)


# ---------- 3. 截断取最新 ----------
def test_pick_newest_takes_largest_ids():
    """按 id 降序取最新（lastmod 是批量写时间戳，不拿它排序，见函数 docstring）。"""
    assert pick_newest_sitemap_ids(["100", "999", "2000", "9"], 2) == ["999", "2000"]
    assert pick_newest_sitemap_ids(["1", "20", "300"], 2) == ["20", "300"], "返回仍按 id 升序"
    assert pick_newest_sitemap_ids(["1", "2"], 5) == ["1", "2"], "没超限就全留"


@pytest.mark.asyncio
async def test_truncated_rows_are_the_newest_not_the_smallest(tmp_path, monkeypatch):
    """截断时落库的必须是最新一批（旧实现留最小 id = 最老的回补条目）。"""
    save_sitemap_state(tmp_path, PREV, [str(i) for i in range(1, 11)],
                       {"fetched_at": "2026-12-17T00:00:00+08:00"})
    entries = [(i, "") for i in range(1, 11)]
    entries += [
        (i, "2026-12-10T00:00:00+08:00") for i in range(11, 111)
    ]
    entries += [(i, f"2026-12-17T{10 + (i % 12):02d}:00:00+08:00") for i in range(111, 311)]
    _patch_get(monkeypatch, _mapping(entries, shard_size=155))
    spec = build_sources(DAY, keys=["hongguo_sitemap"])[0]
    result = await fetch_hongguo_sitemap(object(), spec, day=DAY, timeout=5, state_dir=tmp_path)

    meta = result.meta or {}
    assert meta["new_ids"] == 300 and meta["truncated"] is True and meta["selected"] == 200
    kept = [r.fields["series_id"] for r in result.rows]
    assert kept == sorted(kept, key=int)
    assert all(int(s) >= 111 for s in kept), "落库的是最大 id 那批（111…），不是 11…110"
    assert meta["detail_probes"] and all(
        int(p["id"]) >= 111 for p in meta["detail_probes"]
    ), "详情探测也针对最新那批（探的是真新剧候选）"

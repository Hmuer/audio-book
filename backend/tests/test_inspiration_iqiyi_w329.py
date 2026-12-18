"""W329：爱奇艺短剧源「空返回」分档 + 一次重试 + 留痕。

事故：2026-12-18 05:15 `iqiyi_short` 状态 `empty`、0 条、HTTP 200、**25ms**（前一天 590 条 /
21s）。25ms 不可能是 13 个子榜串行抓完，只能说明根页拿到的是几十字节的空壳，
`discover` 一个子榜都没取到 → 解析 0 条 → 静默 `empty`，短剧半边需求地图全空。

本文件锁住修复：空返回必须分档（`empty_body` / `no_boards` / `parse_empty`），
前两档（疑似抖动）重试一次，结果写进 run 的 error/run_note，以后一眼可辨。
"""
from __future__ import annotations

from datetime import date

import httpx
import pytest

from backend.app.services.inspiration import snapshots
from backend.app.services.inspiration.snapshots import (
    Board,
    MIN_ROOT_BYTES,
    SourceSpec,
    classify_empty_result,
    fetch_source,
    parse_iqiyi_snapshot,
    parse_iqiyi_subboards,
)

DAY = date(2026, 12, 18)
ENTRY = "https://www.iqiyi.com/ranks1/35/0"
TINY = "<html><body><p>请稍后再试</p></body></html>".encode("utf-8")


def _item(idx: int, *, base: int) -> str:
    aid = base + idx
    return (
        f'<a class="rvi__box" href="//www.iqiyi.com/v_{aid}.html" data-pb-v2="aid={aid}"'
        f' data-block-v2="detailrank.{idx}">'
        f'<div class="rvi__No">{idx + 1}</div>'
        f'<div class="rvi__tit1" title="原创短剧{aid}">原创短剧{aid}</div>'
        f'<div class="rvi__tag">热播</div>'
        f'<span class="rvi__num">{1000 + idx}</span>'
        "</a>"
    )


def _page(*, items: int = 0, base: int = 100, subs: bool = False,
          subs_href: str = "/ranks1/35/-5", filler: int = 0) -> bytes:
    """迷你榜单页；`filler` 用来把体量撑到 MIN_ROOT_BYTES 以上。"""
    sub_html = (
        f'<a class="rtab__sub__link" href="{subs_href}">上新榜</a>'
        '<a class="rtab__sub__link" href="/ranks1/35/-6">必看榜</a>'
        if subs else ""
    )
    body = (
        "<html><head><title>短剧风云榜-爱奇艺风云榜</title></head><body>"
        + sub_html
        + "".join(_item(i, base=base) for i in range(items))
        + "<p>" + ("填充" * (filler // 2)) + "</p>"
        + "</body></html>"
    )
    return body.encode("utf-8")


def _resp(url: str, body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, request=httpx.Request("GET", url))


def _spec(**kw) -> SourceSpec:
    base = dict(
        key="iqiyi_short", url=ENTRY, platform="iqiyi",
        headers={"User-Agent": "Mozilla/5.0 test"},
        parser=parse_iqiyi_snapshot, discover=parse_iqiyi_subboards,
        filter_by_board=True,
    )
    base.update(kw)
    return SourceSpec(**base)


@pytest.fixture(autouse=True)
def _fast_network(monkeypatch):
    monkeypatch.setattr(snapshots, "EMPTY_RETRY_DELAY", 0.01)
    monkeypatch.setattr(snapshots, "MIN_SOURCE_INTERVAL", 0.01)


@pytest.fixture
def net(monkeypatch):
    """装上假 `_safe_get`：按请求序列返回响应，并记录每个 URL。"""
    calls: list[str] = []

    def install(responder):
        async def _safe_get(client, url, *, headers=None, timeout=None, max_redirects=0):
            calls.append(url)
            return responder(len(calls), url)
        monkeypatch.setattr(snapshots, "_safe_get", _safe_get)
        return calls

    return install


async def _run() -> snapshots.SourceResult:
    async with httpx.AsyncClient() as client:
        return await fetch_source(client, _spec(), day=DAY, timeout=20.0)


# --- 纯分档函数 -------------------------------------------------------------

def test_classify_empty_result_table():
    rows = [object()]
    assert classify_empty_result(root_bytes=100, boards=[], rows=rows) == ("", False)
    # 体量太小 → 空壳（可重试），与有没有子榜无关
    assert classify_empty_result(root_bytes=100, boards=[], rows=[]) == ("empty_body", True)
    assert classify_empty_result(
        root_bytes=MIN_ROOT_BYTES - 1,
        boards=[Board("/ranks1/35/-5", "上新榜", "u")], rows=[],
    ) == ("empty_body", True)
    # 体量正常但一个子榜都没发现 → no_boards（可重试）
    assert classify_empty_result(
        root_bytes=MIN_ROOT_BYTES, boards=[Board("/ranks1/35/0", "", "u")], rows=[],
        multi_board=True,
    ) == ("no_boards", True)
    assert classify_empty_result(
        root_bytes=120000, boards=[Board("/ranks1/35/0", "", "u")], rows=[],
        multi_board=True,
    ) == ("no_boards", True)
    # 单页源（无 discover）体量正常解析 0 条 → parse_empty，不误判成没子榜
    assert classify_empty_result(root_bytes=120000, boards=[], rows=[]) == ("parse_empty", False)
    # 体量正常、子榜也取到 → 解析器问题（确定性，不重试）
    assert classify_empty_result(
        root_bytes=MIN_ROOT_BYTES,
        boards=[Board("/ranks1/35/-5", "上新榜", "u")], rows=[],
    ) == ("parse_empty", False)


# --- 抓取：空壳 → 重试自愈 ---------------------------------------------------

@pytest.mark.asyncio
async def test_empty_shell_recovers_on_retry(net):
    def responder(n, url):
        if n == 1:
            return _resp(url, TINY)          # 第一次：几十字节的空壳
        if url.rstrip("/") == ENTRY:
            return _resp(url, _page(items=1, base=100, subs=True))
        if url.endswith("-5"):
            return _resp(url, _page(items=2, base=200))
        return _resp(url, _page(items=2, base=300))

    calls = net(responder)
    r = await _run()
    assert r.status == "ok"
    assert len(r.rows) == 5, [row.fields.get("title") for row in r.rows]
    assert r.run_note and r.run_note.startswith("retry_recovered:empty_body")
    assert r.meta["retried"] == 1
    assert r.meta["boards"] >= 2
    assert len(calls) == 4, calls          # 空壳 + 重试的根页 + 2 个子榜


# --- 抓取：持续空壳 → 写明 empty_body ---------------------------------------

@pytest.mark.asyncio
async def test_persistent_empty_shell_labelled_empty_body(net):
    calls = net(lambda n, url: _resp(url, TINY))
    r = await _run()
    assert r.status == "empty"
    assert r.rows == []
    assert r.run_note and r.run_note.startswith("empty:empty_body")
    assert f"root_bytes={len(TINY)}" in r.run_note
    assert "retried=1" in r.run_note
    assert r.meta["empty_kind"] == "empty_body"
    assert len(calls) == 2, "空壳只重试一次，绝不打第三次"


# --- 抓取：页面没有子榜链接 → no_boards -------------------------------------

@pytest.mark.asyncio
async def test_page_without_sub_links_labelled_no_boards(net):
    body = _page(items=0, subs=False, filler=9000)
    assert len(body) > MIN_ROOT_BYTES
    calls = net(lambda n, url: _resp(url, body))
    r = await _run()
    assert r.status == "empty"
    assert r.run_note and r.run_note.startswith("empty:no_boards")
    assert "retried=1" in r.run_note
    assert len(calls) == 2


# --- 抓取：有内容但解析 0 条 → parse_empty（不重试） -------------------------

@pytest.mark.asyncio
async def test_parse_empty_is_labelled_and_not_retried(net):
    # 子榜都取到了（3 个），但各页都没有任何 .rvi__box → 解析器该修
    body = _page(items=0, subs=True, filler=9000)
    calls = net(lambda n, url: _resp(url, body))
    r = await _run()
    assert r.status == "empty"
    assert r.run_note and r.run_note.startswith("empty:parse_empty")
    assert "retried=0" in r.run_note
    assert r.meta["empty_kind"] == "parse_empty"
    assert len(calls) == 3, "解析器问题是确定性的，重试只会多打源站（入口 + 2 子榜）"


# --- 抓取：HTTP 错误仍然是 failed，不被「重试空壳」吞掉 ----------------------

@pytest.mark.asyncio
async def test_http_error_still_failed(net):
    calls = net(lambda n, url: _resp(url, TINY, status=403))
    r = await _run()
    assert r.status == "failed"
    assert r.http_status == 403
    assert r.error and "HTTP" in r.error
    assert len(calls) == 1


# --- 健康路径：不留 note、不动语义 ------------------------------------------

@pytest.mark.asyncio
async def test_healthy_page_has_no_note(net):
    def responder(n, url):
        if url.rstrip("/") == ENTRY:
            return _resp(url, _page(items=2, base=100, subs=True))
        base = 400 if url.endswith("-5") else 500
        return _resp(url, _page(items=1, base=base))

    calls = net(responder)
    r = await _run()
    assert r.status == "ok" and len(r.rows) == 4
    assert r.run_note is None, "正常抓取不能往 error 列写噪音"
    assert r.meta["empty_kind"] is None


# --- 真实页面形状的回归：真 HTML 片段能解析出条目 ----------------------------

def test_parser_still_handles_real_node_shape():
    """真实 `.rvi__box` 是 a 标签（href + data-pb-v2 + .rvi__tit1[title]）。"""
    html = _page(items=1, base=777).decode("utf-8")
    soup_rows = parse_iqiyi_snapshot(
        html, spec=_spec(), day=DAY, request_url=ENTRY, http_status=200,
        fetched_at=snapshots._fetched_at_now(), latency_ms=1, raw_hash=None,
        board=Board("/ranks1/35/0", "热播榜", ENTRY),
    )
    assert len(soup_rows) == 1
    fields = soup_rows[0].fields
    assert fields["title"] == "原创短剧777"
    assert fields["aid"] == "777"
    assert fields["list_name"] == "热播榜"

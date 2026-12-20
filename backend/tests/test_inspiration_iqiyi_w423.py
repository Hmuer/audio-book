"""W423：iqiyi 子榜「半失败」（root 正常、多个子榜静默降级）留痕与整源重试。

现象：降级窗口里 root（CDN 边缘缓存）正常、11 个子榜（动态 SSR）全退化成 ~14.8KB
SPA 空壳。旧代码只看「整源 0 行」才判 empty，这种半失败会以 `status=ok` 静默入账，
条数骤降却没有任何痕迹（生产 12-20 那次若 root 命中缓存就会是这种形态）。
"""
from __future__ import annotations

from datetime import date

import httpx
import pytest

from backend.app.services.inspiration import snapshots
from backend.app.services.inspiration.snapshots import (
    SHELL_BOARD_BYTES,
    SourceSpec,
    fetch_source,
    parse_iqiyi_snapshot,
    parse_iqiyi_subboards,
)

#: 模块导入时（早于 autouse fixture 的 monkeypatch）抓默认值，锁住 W423 的等待时长
_DEFAULT_EMPTY_RETRY_DELAY = snapshots.EMPTY_RETRY_DELAY

DAY = date(2026, 12, 20)
ENTRY = "https://www.iqiyi.com/ranks1/35/0"
SUB5 = "https://www.iqiyi.com/ranks1/35/-5"
SUB6 = "https://www.iqiyi.com/ranks1/35/-6"


def _item(idx: int, base: int) -> str:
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


def _page(*, items: int = 0, base: int = 100, subs: bool = False, filler: int = 0) -> bytes:
    """迷你榜单页；`filler` 近似字节数（每个「填充」3 字节）。

    `filler=10000` → 约 30KB（子榜空壳体量档，< `SHELL_BOARD_BYTES`）；
    `filler=40000` → 约 120KB（正常子榜体量档）。
    """
    sub_html = (
        '<a class="rtab__sub__link" href="/ranks1/35/-5">上新榜</a>'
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
    """按 URL 顺序回放响应；每个 URL 拿到自己那条队列的下一条。"""
    calls: list[str] = []

    def install(mapping: dict[str, list[bytes]]):
        queues = {url: list(bodies) for url, bodies in mapping.items()}

        async def _safe_get(client, url, *, headers=None, timeout=None, max_redirects=0):
            calls.append(url)
            queue = queues.get(url) or []
            assert queue, f"未预期的请求（队列已空）：{url}"
            return _resp(url, queue.pop(0))

        monkeypatch.setattr(snapshots, "_safe_get", _safe_get)
        return calls

    return install


async def _run() -> snapshots.SourceResult:
    async with httpx.AsyncClient() as client:
        return await fetch_source(client, _spec(), day=DAY, timeout=20.0)


def test_shell_board_threshold_is_above_real_shell_size():
    """14.8KB 的空壳 < 32KB 门槛 < 正常子榜 100KB+，别把正常页误判成空壳。"""
    assert SHELL_BOARD_BYTES >= 16384
    assert SHELL_BOARD_BYTES <= 65536


def test_longer_retry_delay_than_the_degradation_window():
    """2.5s 的两次尝试落在同一次降级里（生产 12-20 总跨度 2651ms）→ 必须拉开。"""
    assert _DEFAULT_EMPTY_RETRY_DELAY >= 10.0


async def test_single_shell_board_is_noted_without_retry(net):
    net({
        ENTRY: [_page(items=3, subs=True, filler=40000)],
        SUB5: [_page(items=2, base=500, filler=40000)],
        SUB6: [_page(items=0, filler=10000)],  # 空壳
    })
    r = await _run()
    assert r.status == "ok"
    assert len(r.rows) == 5
    assert r.meta["shell_boards"] == 1
    assert r.meta["retried"] == 0
    assert r.run_note.startswith("partial:shell_boards=1"), r.run_note


async def test_two_shell_boards_retry_once_and_recover(net):
    net({
        ENTRY: [
            _page(items=3, subs=True, filler=40000),
            _page(items=3, subs=True, filler=40000),  # 第二次尝试
        ],
        SUB5: [
            _page(items=0, filler=10000),              # 首次：空壳
            _page(items=2, base=500, filler=40000),    # 重试：恢复
        ],
        SUB6: [
            _page(items=0, filler=10000),
            _page(items=1, base=900, filler=40000),
        ],
    })
    r = await _run()
    assert r.status == "ok"
    assert r.meta["retried"] == 1
    assert r.meta["shell_boards"] == 0
    assert len(r.rows) == 6
    assert r.run_note.startswith("retry_recovered:partial_shell"), r.run_note


async def test_persistent_shell_boards_marked_partial_shell(net):
    net({
        ENTRY: [
            _page(items=3, subs=True, filler=40000),
            _page(items=3, subs=True, filler=40000),
        ],
        SUB5: [_page(items=0, filler=10000), _page(items=0, filler=10000)],
        SUB6: [_page(items=0, filler=10000), _page(items=0, filler=10000)],
    })
    r = await _run()
    # 部分成功：不判 empty（根页有行），但必须留痕，不能静默 ok
    assert r.status == "ok"
    assert r.meta["retried"] == 1
    assert r.meta["shell_boards"] == 2
    assert r.meta["empty_kind"] == "partial_shell"
    assert r.run_note.startswith("partial_shell:boards=3 shell_boards=2"), r.run_note
    assert len(r.rows) == 3

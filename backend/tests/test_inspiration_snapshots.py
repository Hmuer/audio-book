"""W255：历史快照表、解析器、幂等、单源隔离、dry-run、prompt 隔离。"""
from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.db.models import InspirationSnapshot, InspirationSnapshotRun
from backend.app.services.inspiration.profile import LLM_SIGNAL_KEYS
from backend.app.services.inspiration.snapshots import (
    PARSE_VERSION,
    SOURCE_BLUEPRINTS,
    Board,
    SourceResult,
    SourceSpec,
    available_source_keys,
    build_sources,
    collect_all,
    collect_and_persist,
    fetch_source,
    item_key,
    normalize_url,
    parse_baidu_hot_snapshot,
    parse_hongguo_snapshot,
    parse_iqiyi_snapshot,
    parse_iqiyi_subboards,
    parse_qidian_snapshot,
)

DAY = date(2026, 12, 17)
NOW = datetime(2026, 12, 17, 3, 0, 0)


def _row(source_key: str = "qidian_yuepiao", *, rank: int = 1,
         key: str = "item001", fields: dict | None = None):
    from backend.app.services.inspiration.snapshots import SnapshotRow

    return SnapshotRow(
        source_key=source_key, snapshot_date=DAY, item_key=key,
        platform="qidian" if source_key.startswith("qidian") else "test",
        rank_pos=rank, list_size=3,
        fields=fields or {"title": "库内标题", "url": "https://example.com/a",
                          "summary": "库内摘要"},
        raw_hash="h" * 64, http_status=200, fetched_at=NOW,
        latency_ms=120, parse_version=PARSE_VERSION,
    )


def _result(source_key: str = "qidian_yuepiao", *, status: str = "ok",
            rows: list | None = None, error: str | None = None) -> SourceResult:
    return SourceResult(
        source_key=source_key, status=status,
        rows=rows if rows is not None else ([_row(source_key)] if status == "ok" else []),
        http_status=200 if status != "failed" else 500,
        error=error, latency_ms=100, fetched_at=NOW, snapshot_date=DAY,
        url="https://example.com",
    )


# ---------------------------------------------------------------------------
# 表：CRUD / 幂等 / dry-run
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_same_source_date_item_is_idempotent_and_updates_rank(db_session):
    first = _result(rows=[_row(rank=1)])
    await collect_and_persist(db_session, [first], dry_run=False)
    count = (await db_session.execute(
        select(InspirationSnapshot).where(InspirationSnapshot.item_key == "item001")
    )).scalars().all()
    assert len(count) == 1

    # 同日重复采集：同一 item_key，名次变化只更新，不新增。
    second = _result(rows=[_row(rank=2)])
    await collect_and_persist(db_session, [second], dry_run=False)
    rows = (await db_session.execute(
        select(InspirationSnapshot).where(InspirationSnapshot.item_key == "item001")
    )).scalars().all()
    assert len(rows) == 1
    await db_session.refresh(rows[0])
    assert rows[0].rank_pos == 2
    assert json.loads(rows[0].fields_json)["title"] == "库内标题"

    runs = (await db_session.execute(
        select(InspirationSnapshotRun).where(
            InspirationSnapshotRun.source_key == "qidian_yuepiao"
        )
    )).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == "ok"
    assert runs[0].item_count == 1


@pytest.mark.asyncio
async def test_same_item_key_allowed_across_sources(db_session):
    await collect_and_persist(
        db_session,
        [_result("qidian_yuepiao", rows=[_row("qidian_yuepiao", key="same")]),
         _result("baidu_hot", rows=[_row("baidu_hot", key="same")])],
        dry_run=False,
    )
    assert len((await db_session.execute(
        select(InspirationSnapshot).where(InspirationSnapshot.item_key == "same")
    )).scalars().all()) == 2


@pytest.mark.asyncio
async def test_dry_run_never_writes(db_session):
    await collect_and_persist(db_session, [_result()], dry_run=True)
    assert (await db_session.execute(select(InspirationSnapshot))).scalars().all() == []
    assert (await db_session.execute(select(InspirationSnapshotRun))).scalars().all() == []


@pytest.mark.asyncio
async def test_failed_and_empty_sources_still_leave_run_status(db_session):
    await collect_and_persist(
        db_session,
        [_result("qidian_yuepiao", status="failed", rows=[], error="HTTP 403"),
         _result("baidu_hot", status="empty", rows=[])],
        dry_run=False,
    )
    runs = (await db_session.execute(select(InspirationSnapshotRun))).scalars().all()
    assert {r.source_key for r in runs} == {"qidian_yuepiao", "baidu_hot"}
    assert {r.status for r in runs} == {"failed", "empty"}
    assert (await db_session.execute(select(InspirationSnapshot))) .scalars().all() == []


# ---------------------------------------------------------------------------
# 单源失败隔离 / exit 语义
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_collect_all_isolates_failed_source():
    specs = build_sources(DAY, keys=["qidian_yuepiao", "baidu_hot"])

    async def fake(client, spec: SourceSpec, *, day, timeout):
        if spec.key == "baidu_hot":
            raise RuntimeError("模拟单源异常")
        return _result("qidian_yuepiao", rows=[_row()])

    results = await collect_all(
        day=DAY, keys=["qidian_yuepiao", "baidu_hot"], interval=0,
        client=object(), fetcher=fake,
    )
    assert [r.source_key for r in results] == [s.key for s in specs]
    assert results[0].status == "ok"
    assert results[0].item_count == 1
    assert results[1].status == "failed"
    assert "RuntimeError" in (results[1].error or "")
    assert all(r.snapshot_date == DAY for r in results)


def test_exit_code_only_nonzero_when_all_sources_failed():
    import scripts.collect_snapshots as cli

    assert cli._exit_code([_result()]) == 0
    assert cli._exit_code([_result(), _result("baidu_hot", status="failed", rows=[])]) == 0
    assert cli._exit_code([_result("qidian_yuepiao", status="failed", rows=[]),
                           _result("baidu_hot", status="failed", rows=[])]) == 2


@pytest.mark.asyncio
async def test_cli_dry_run_does_not_create_db(tmp_path, monkeypatch, capsys):
    import scripts.collect_snapshots as cli

    async def fake_collect(**kwargs):
        return [_result()]

    monkeypatch.setattr(cli, "collect_all", fake_collect)
    db = tmp_path / "must-not-exist.db"
    rc = await cli.main(["--db", str(db), "--source", "qidian_yuepiao"])
    assert rc == 0
    assert not db.exists()
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "未写库" in out


@pytest.mark.asyncio
async def test_http_403_records_failure_and_never_retries():
    """403/429 不做高频重试：一次请求即失败，把错误留给上层/运维。"""
    import httpx

    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(403, text="forbidden")

    spec = build_sources(DAY, keys=["qidian_yuepiao"])[0]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False,
    ) as client:
        result = await fetch_source(client, spec, day=DAY, timeout=5)
    assert calls == 1, "403 不得自动重试打源站"
    assert result.status == "failed"
    assert result.http_status == 403
    assert "403" in (result.error or "")


# ---------------------------------------------------------------------------
# 解析器（真实页面结构的最小夹具）
# ---------------------------------------------------------------------------

QIDIAN_HTML = """
<div class="y-list__item"><a href="//m.qidian.com/book/1/" class="_bookItem_x">
<div class="_ranking_x">第1名</div><h2 class="_title_x">书名甲</h2>
<div class="_bookTitleR_x">2.9万月票</div>
<p class="_bookDesc_x">简介甲</p><p class="_subTitle_x">玄幻 · 作者甲 · 120万字</p>
</a></div>
<div class="y-list__item"><a href="//m.qidian.com/book/2/" class="_bookItem_x">
<div class="_ranking_x">2</div><h2 class="_title_x">书名乙</h2>
<div class="_bookTitleR_x">1.2万月票</div>
<p class="_bookDesc_x">简介乙</p><p class="_subTitle_x">都市 · 作者乙</p>
</a></div>
"""


def test_parse_qidian_snapshot_fields():
    spec = build_sources(DAY, keys=["qidian_yuepiao"])[0]
    rows = parse_qidian_snapshot(
        QIDIAN_HTML, spec=spec, day=DAY, request_url=spec.url,
        http_status=200, fetched_at=NOW, latency_ms=10, raw_hash="r" * 64,
    )
    assert len(rows) == 2
    assert rows[0].rank_pos == 1 and rows[0].list_size == 2
    f = rows[0].fields
    assert f["title"] == "书名甲" and f["summary"] == "简介甲"
    assert f["votes"] == 29000 and f["word_count"] == 1200000
    assert f["author"] == "作者甲" and f["category_path"] == "玄幻"
    assert f["rank_channel"] == "yuepiao"
    assert rows[1].rank_pos == 2


HONGGUO_HTML = """
<article class="pc-item-x"><a class="pc-cover-x" href="/detail?series_id=1"></a>
<div class="pc-content-x"><div class="pc-heading-x"><a href="/detail?series_id=1">
<h2 class="pc-title-x">短剧甲</h2></a><p class="pc-metrics-x">6587万热度</p></div>
<ul class="pc-engagement-x"><li>8.1分</li><li>67.6万收藏</li><li>127.7万点赞</li></ul>
<p class="pc-categories-x">古装 · 人物甲 · 人物乙</p>
<p class="pc-description-x">简介甲</p>
<div class="pc-episodes-x"><div class="pc-episode-list-x">
<a class="pc-episode-x" href="/player/1"></a><a class="pc-episode-x" href="/player/1/v1"></a>
</div></div></div></article>
<article class="pc-item-x"><a href="/detail?series_id=2"><h2 class="pc-title-x">短剧乙</h2></a>
<p class="pc-description-x">简介乙</p></article>
"""


def test_parse_hongguo_snapshot_real_shape():
    spec = build_sources(DAY, keys=["hongguo_hot_ai"])[0]
    rows = parse_hongguo_snapshot(
        HONGGUO_HTML, spec=spec, day=DAY, request_url="https://hongguoduanju.com/rank/hot-ai-drama",
        http_status=200, fetched_at=NOW, latency_ms=10, raw_hash="r" * 64,
    )
    assert len(rows) == 2
    f = rows[0].fields
    assert f["title"] == "短剧甲" and f["summary"] == "简介甲"
    assert f["heat"] == 65870000
    assert f["score"] == 8.1 and f["favorites"] == 676000 and f["likes"] == 1277000
    assert f["genre"] == "古装"
    assert f["published"] is None, "页面无日期字段，不能编造"
    assert f["episode_links"] == 2, "只记录观测到的分集链接，不当集数"
    assert "episode_count" not in f
    assert rows[0].rank_pos == 1 and rows[0].list_size == 2


BAIDU_HTML = """
<div class="row_x"><a class="cover_x" href="https://www.baidu.com/s?wd=hero"></a>
<a class="body_x" href="https://www.baidu.com/s?wd=hero"><div class="text_x">
<div class="row-head_x">无排名 hero</div><span class="desc_x">摘要</span></div></a></div>
<div class="row_x"><a class="cover_x" href="https://www.baidu.com/s?wd=a"></a>
<a class="body_x" href="https://www.baidu.com/s?wd=a"><div class="text_x">
<div class="row-head_x">1 热词甲</div><span class="desc_x">摘要甲</span></div>
<span class="sep_x"></span><div class="count_x"><div class="count-num_x">780.97万</div>
<div class="count-label_x">热搜指数</div></div></a></div>
<div class="row_x"><a class="body_x" href="https://www.baidu.com/s?wd=b">
<div class="text_x"><div class="row-head_x">2 热词乙</div></div></a></div>
"""


def test_parse_baidu_skips_unranked_hero_and_parses_heat():
    spec = build_sources(DAY, keys=["baidu_hot"])[0]
    rows = parse_baidu_hot_snapshot(
        BAIDU_HTML, spec=spec, day=DAY, request_url=spec.url,
        http_status=200, fetched_at=NOW, latency_ms=10, raw_hash="r" * 64,
    )
    assert len(rows) == 2, "首条无排名 hero 不得进入快照"
    assert [r.rank_pos for r in rows] == [1, 2]
    assert rows[0].list_size == 2
    assert rows[0].fields["title"] == "热词甲"
    assert rows[0].fields["heat"] == 7809700
    assert rows[1].fields["title"] == "热词乙"


# ---------------------------------------------------------------------------
# 源注册表 / 爱奇艺双榜
# ---------------------------------------------------------------------------

def test_source_registry_is_the_only_source_list():
    assert available_source_keys() == [
        "qidian_yuepiao", "qidian_newbook", "qidian_category:catid21",
        "hongguo_hot_ai", "baidu_hot", "iqiyi_anime", "iqiyi_short",
    ]
    assert len(SOURCE_BLUEPRINTS) == 7
    assert all(b.key for b in SOURCE_BLUEPRINTS)


IQIYI_SUB_HTML = """
<a class="rtab__sub__link" href="/ranks1/35/0">热播榜</a>
<a class="rtab__sub__link" href="/ranks1/35/-1">飙升榜</a>
<a class="rtab__sub__link" href="/ranks1/35/9999999999999999">玄幻榜</a>
"""


def test_iqiyi_subboards_come_from_page_not_hardcoded_ids():
    boards = parse_iqiyi_subboards(
        IQIYI_SUB_HTML, "https://www.iqiyi.com/ranks1/35/0",
    )
    assert [b.list_id for b in boards] == [
        "/ranks1/35/0", "/ranks1/35/-1", "/ranks1/35/9999999999999999",
    ]
    assert [b.list_name for b in boards] == ["热播榜", "飙升榜", "玄幻榜"]


IQIYI_HTML = """
<div class="rvi__box" href="//www.iqiyi.com/v_a.html" data-pb-v2="aid=1001">
<picture class="rvi__img rvi__img--v260" id="//pic1.iqiyipic.com/image/20261124/a.jpg">
<img src="//pic1.iqiyipic.com/image/20261124/a.jpg"></picture>
<span class="rvi__No">1</span>
<div class="rvi__tit1" title="标题甲"><span>1</span>标题甲</div>
<div class="rvi__type1">2026 / 玄幻 仙侠</div>
<span class="rvi__tag" style="display:none;">隐藏徽章</span>
<span class="rvi__tag" style="display:;">新上</span>
<div class="rvi__index__num">1234</div><div class="rvi__index__txt">实时热度</div>
</div>
<div class="rvi__box" href="//www.iqiyi.com/v_b.html" data-pb-v2="aid=1002">
<span class="rvi__No">2</span>
<div class="rvi__tit1" title="标题乙"><span>2</span>标题乙</div>
<div class="rvi__type1">2026 / 现代言情</div>
<div class="rvi__index__num">12%</div><div class="rvi__index__txt">飙升幅度</div>
</div>
"""


def test_iqiyi_parser_uses_title_attr_aid_and_metric_name():
    spec = build_sources(DAY, keys=["iqiyi_anime"])[0]
    board = Board("/ranks1/37/0", "热播榜", spec.url)
    rows = parse_iqiyi_snapshot(
        IQIYI_HTML, spec=spec, day=DAY, request_url=spec.url,
        http_status=200, fetched_at=NOW, latency_ms=10, raw_hash="r" * 64,
        board=board,
    )
    assert len(rows) == 2
    first = rows[0]
    assert first.item_key == "iqiyi:1001", "爱奇艺用 aid 作去重键"
    assert first.fields["title"] == "标题甲", "标题必须取 title 属性，不能带名次"
    assert first.fields["metric_name"] == "实时热度"
    assert first.fields["metric_value"] == 1234.0
    assert first.fields["metric_kind"] == "heat"
    assert first.fields["genre_tags"] == ["玄幻", "仙侠"]
    assert first.fields["cover_host"] == "pic1.iqiyipic.com"
    assert first.fields["badges"] == ["新上"]
    assert "标题甲" not in json.dumps(first.fields["boards"], ensure_ascii=False)
    assert rows[1].fields["metric_kind"] == "rise_pct"
    assert rows[1].fields["metric_unit"] == "%"


def test_iqiyi_subject_board_filters_by_type_words_and_records_source():
    spec = build_sources(DAY, keys=["iqiyi_short"])[0]
    board = Board("/ranks1/35/2951669507454533", "玄幻榜", spec.url)
    rows = parse_iqiyi_snapshot(
        IQIYI_HTML, spec=spec, day=DAY, request_url=spec.url,
        http_status=200, fetched_at=NOW, latency_ms=10, raw_hash="r" * 64,
        board=board,
    )
    assert len(rows) == 1, "玄幻榜必须按 type1 的「玄幻」二次过滤"
    assert rows[0].fields["board_filter"] == "玄幻"
    assert rows[0].fields["list_name"] == "玄幻榜"
    assert rows[0].fields["list_id"] == "/ranks1/35/2951669507454533"


@pytest.mark.asyncio
async def test_iqiyi_multi_board_reuses_root_page_and_dedupes_aid(monkeypatch):
    import httpx
    import backend.app.services.inspiration.snapshots as snapshots

    root_html = """
    <a class="rtab__sub__link" href="/ranks1/37/0">热播榜</a>
    <a class="rtab__sub__link" href="/ranks1/37/-1">飙升榜</a>
    """ + IQIYI_HTML.split("</div>")[0] + "</div>"
    board_html = """
    <div class="rvi__box" href="//www.iqiyi.com/v_a.html" data-pb-v2="aid=1001">
    <span class="rvi__No">2</span>
    <div class="rvi__tit1" title="标题甲"><span>2</span>标题甲</div>
    <div class="rvi__type1">2026 / 玄幻 仙侠</div>
    <div class="rvi__index__num">99</div><div class="rvi__index__txt">实时热度</div>
    </div>
    """
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, text=root_html if request.url.path.endswith("/37/0") else board_html)

    spec = build_sources(DAY, keys=["iqiyi_anime"])[0]
    monkeypatch.setattr(snapshots, "MIN_SOURCE_INTERVAL", 0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False,
    ) as client:
        result = await fetch_source(client, spec, day=DAY, timeout=5)
    assert calls == ["/ranks1/37/0", "/ranks1/37/-1"], "首页复用，子榜再抓"
    assert result.status == "ok"
    assert result.item_count == 1, "同一 aid 跨子榜只保留一行"
    fields = result.rows[0].fields
    assert len(fields["boards"]) == 2, "根页 + 子榜两个来源都要留痕"


# ---------------------------------------------------------------------------
# URL 归一化 / prompt 隔离红线
# ---------------------------------------------------------------------------

def test_item_key_uses_normalized_url_and_platform():
    a = item_key("qidian", "https://M.QIDIAN.COM/book/1/?utm_source=x#frag")
    b = item_key("qidian", "https://m.qidian.com/book/1")
    assert a == b
    assert a != item_key("hongguo", "https://m.qidian.com/book/1")
    assert len(a) == 16
    assert normalize_url("https://m.qidian.com/book/1/?utm_source=x#frag") == \
        "https://m.qidian.com/book/1"


PROMPT_FILES = (
    "prompts.py", "distill.py", "score.py", "tagging.py", "profile.py",
    "originality.py", "pipeline.py",
)


def test_prompt_modules_never_read_snapshot_table():
    root = Path(__file__).resolve().parent.parent / "app" / "services" / "inspiration"
    for name in PROMPT_FILES:
        text = (root / name).read_text(encoding="utf-8")
        assert "InspirationSnapshot" not in text, f"{name} 不得 import 快照模型"
        assert "inspiration_snapshots" not in text, f"{name} 不得读取快照表"


def test_snapshot_module_does_not_import_prompt_modules():
    path = Path(__file__).resolve().parent.parent / "app" / "services" / "inspiration" / "snapshots.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
        elif isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
    forbidden = ("prompts", "distill", "score", "tagging", "originality")
    assert not any(
        mod.split(".")[-1] in forbidden for mod in imported
    ), f"快照模块不得依赖提示词/判定模块：{imported}"


def test_snapshot_payload_fields_are_not_llm_whitelist():
    # 快照允许存标题/摘要/链接，但白名单里绝不允许出现这些键。
    for key in ("title", "summary", "excerpt", "url", "author"):
        assert key not in LLM_SIGNAL_KEYS
    assert {"rank_pos", "list_size", "category_path", "word_count"} <= set(LLM_SIGNAL_KEYS)

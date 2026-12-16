"""W248 A/C 验收测试：输入端隔离、query 矩阵、配额、跨天去重、榜单元数据。

这些用例只测「字段白名单 / 零泄漏 / 确定性规则」这类可离线复算的契约，
不依赖真实 LLM、不联网。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.db.models import InspirationItem, InspirationRun
from backend.app.db.session import get_session_factory
from backend.app.services.inspiration import (
    collect, dedupe, matrix, pipeline, profile, prompts, tagging,
)
from backend.app.services.inspiration.profile import (
    LLM_CELL_KEYS,
    LLM_SIGNAL_KEYS,
    TAG_VOCAB,
    DemandCell,
    assert_no_title_leak,
    build_cells,
    title_fragments,
    to_llm_view,
)
from backend.app.services.inspiration.dedupe import find_cross_day_duplicate
from backend.app.services.inspiration.types import (
    InspirationError,
    Signal,
    TagBatchResult,
    TagItem,
)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _signal(
    sid: str = "s1_aaaa0001",
    *,
    title: str = "绝色神医流落荒岛",
    excerpt: str = "主角被仇家推下悬崖，醒来后获得一本残缺医书。",
    meta: dict | None = None,
) -> Signal:
    return Signal(
        sid=sid, title=title, url=f"https://example.com/{sid}",
        excerpt=excerpt, source_id=1, source_name="起点月票榜",
        source_type="html", weight=1.0, published=NOW, fetched_at=NOW,
        credibility=0.8, meta_json=dict(meta or {}),
    )


# ---------------------------------------------------------------------------
# A3：唯一漏斗 / 字段白名单
# ---------------------------------------------------------------------------

def test_to_llm_view_only_whitelist_keys_and_no_identity():
    sig = profile.finalize_signal(
        _signal(meta={
            "rank_pos": 3, "list_size": 20, "votes": 56000,
            "category_path": "都市", "word_count": 760900,
            "author": "最白的乌鸦",
        }),
        platform="qidian", source_kind="rank",
        audience_channel="male_qidian", rank_channel="",
    )
    view = to_llm_view(sig)
    assert set(view) <= LLM_SIGNAL_KEYS
    assert set(view) == LLM_SIGNAL_KEYS
    dumped = json.dumps(view, ensure_ascii=False)
    for secret in (sig.title, sig.excerpt, sig.url, "最白的乌鸦"):
        assert secret not in dumped
    assert "title" not in view and "excerpt" not in view and "author" not in view


def test_demand_cell_view_has_no_title():
    sig = profile.finalize_signal(
        _signal(meta={"category_path": "都市", "tags": ["复仇"], "audience_channel": "male_qidian"}),
        platform="qidian", source_kind="rank", audience_channel="male_qidian",
    )
    cells = build_cells([sig])
    assert len(cells) == 1
    view = cells[0].to_view()
    assert set(view) <= LLM_CELL_KEYS
    dumped = json.dumps(view, ensure_ascii=False)
    assert sig.title not in dumped
    # 需求格只保留标签，不保留任何书名/摘录
    assert view["tags"] == ["复仇"]


# ---------------------------------------------------------------------------
# A5：标题零泄漏 + 同 meta 不同 title 的 prompt 无差异
# ---------------------------------------------------------------------------

def _cell_of(*signals: Signal) -> DemandCell:
    return build_cells(list(signals))[0]


def test_distill_prompt_has_zero_title_leak_and_detects_injection():
    sig = profile.finalize_signal(
        _signal(title="绝色神医流落荒岛", excerpt="荒岛求生，靠一根银针翻盘。"),
        platform="qidian", source_kind="rank", audience_channel="male_qidian",
    )
    cell = _cell_of(sig)
    prompt = prompts.render_distill_prompt(cell.to_view())
    baseline = prompts.render_distill_prompt({})
    assert_no_title_leak(prompt, [sig.title], baseline_prompt=baseline)

    # 人为把标题塞进 prompt → 断言必须失败（证明扫描不是空转）
    with pytest.raises(InspirationError) as ei:
        assert_no_title_leak(prompt + f"\n参考：{sig.title}", [sig.title],
                             baseline_prompt=baseline)
    assert "泄漏" in str(ei.value)
    assert title_fragments(sig.title)


def test_same_meta_different_titles_render_identical_prompt():
    first = profile.finalize_signal(
        _signal("s1_aaaa0001", title="绝色神医流落荒岛",
                meta={"category_path": "都市", "tags": ["逆袭"], "rank_pos": 1, "list_size": 10}),
        platform="qidian", source_kind="rank", audience_channel="male_qidian",
    )
    second = profile.finalize_signal(
        _signal("s2_bbbb0002", title="另一个完全不同的书名",
                excerpt="另一段完全不同的简介。",
                meta={"category_path": "都市", "tags": ["逆袭"], "rank_pos": 1, "list_size": 10}),
        platform="qidian", source_kind="rank", audience_channel="male_qidian",
    )
    # 两条信号的题材/标签/渠道/热度一致 → 落进同一格；标题不参与视图
    assert _cell_of(first).cell_id == _cell_of(second).cell_id
    assert (prompts.render_distill_prompt(_cell_of(first).to_view())
            == prompts.render_distill_prompt(_cell_of(second).to_view()))


# ---------------------------------------------------------------------------
# A2：爽点标签封闭词表 + 越界整批作废
# ---------------------------------------------------------------------------

class _FixedTagLLM:
    def __init__(self, tags: list[str]):
        self.tags = tags

    async def chat_structured(self, prompt, schema, **kwargs):
        # 用真实 schema 校验，同时保留测试指定的越界标签
        return TagBatchResult(items=[
            TagItem(id=f"s{i}_aaaa000{i}", tags=list(self.tags)) for i in range(1, 3)
        ])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tags", [
    ["书名党"],              # 不在封闭词表
    ["逆袭", "复仇", "系统", "穿越"],  # 超过 3 个
    ["绝色神医流落荒岛"],     # 直接抄本批书名
])
async def test_tag_batch_out_of_vocab_voids_whole_batch(bad_tags):
    sigs = [_signal(f"s{i}_aaaa000{i}") for i in range(1, 3)]
    llm = _FixedTagLLM(bad_tags)
    assert await tagging.classify_tags(sigs, llm) == {}


@pytest.mark.asyncio
async def test_tag_batch_valid_tags_pass_through():
    sigs = [_signal(f"s{i}_aaaa000{i}") for i in range(1, 3)]
    llm = _FixedTagLLM(["逆袭", "复仇"])
    out = await tagging.classify_tags(sigs, llm)
    assert set(out) == {s.sid for s in sigs}
    assert all(tags == ["逆袭", "复仇"] for tags in out.values())
    assert all(tag in TAG_VOCAB for tags in out.values() for tag in tags)


# ---------------------------------------------------------------------------
# C3：query 矩阵 7 天不重复 & 可复算
# ---------------------------------------------------------------------------

def test_query_matrix_7_days_no_duplicate_combo():
    start = date(2026, 12, 14)
    seen: set[tuple[str, str]] = set()
    total = 0
    for offset in range(7):
        day = start.fromordinal(start.toordinal() + offset)
        plan = matrix.plan_queries(day)
        assert len(plan) == 3
        for q in plan:
            assert q.query == f"{q.channel} {q.window} {q.genre} 热榜"
            combo = (q.channel, q.genre)
            assert combo not in seen
            seen.add(combo)
            total += 1
    assert total == 21 and len(seen) == 21
    # 同日同序号必须完全可复算
    assert [q.to_dict() for q in matrix.plan_queries(start)] == [
        q.to_dict() for q in matrix.plan_queries(start)
    ]


# ---------------------------------------------------------------------------
# C1：单源配额
# ---------------------------------------------------------------------------

def test_source_quota_ceil_and_40_percent_cap():
    sources = [{"id": 1}, {"id": 2}, {"id": 3}]
    # 无历史偏差：target=60 / 3 源 → 每源 20
    assert pipeline._source_quotas(sources, {}, target=60) == {1: 20, 2: 20, 3: 20}
    # 某源近 7 天占比 ≥40% → 夹到 floor(60*0.4)=24，且不高于等额配额
    assert pipeline._source_quotas(
        sources, {1: 50, 2: 10, 3: 10}, target=60,
    ) == {1: 20, 2: 20, 3: 20}
    # 源数少于 3 时 40% 上限才真正生效（base 30 > cap 24）
    assert pipeline._source_quotas(
        [{"id": 1}, {"id": 2}], {1: 40, 2: 10}, target=60,
    ) == {1: 24, 2: 30}


# ---------------------------------------------------------------------------
# C5：跨天三通道 + duplicate_of_id 落库
# ---------------------------------------------------------------------------

def _story(**kw):
    base = {
        "id": 1,
        "title": "绝色神医流落荒岛",
        "logline": "被推下悬崖的医生在荒岛靠一根银针重建秩序。",
        "theme": "荒岛求生与医者仁心",
        "genre_major": "都市",
        "genre_minor": "都市异能",
        "protagonist_json": json.dumps({
            "identity": "落难医生", "desire": "回到大陆复仇",
            "obstacle": "荒岛无药无粮", "golden_finger": "祖传银针",
        }, ensure_ascii=False),
    }
    base.update(kw)
    return base


def test_cross_day_three_channels_each_hit():
    base = _story(id=100)
    # 1) 标题通道 ≥0.85
    assert find_cross_day_duplicate(
        _story(id=None, logline="完全不同的一句话", theme="完全不同的主题",
               protagonist_json="{}"), [base],
    )["id"] == 100
    # 2) logline 通道 ≥0.65（标题/要素都不同）
    assert find_cross_day_duplicate(
        _story(id=None, title="另一本毫不相干的书", theme="另一个主题",
               protagonist_json="{}"), [base],
    )["id"] == 100
    # 3) 要素重合 ≥3（标题/logline/theme 全不同）
    assert find_cross_day_duplicate(
        _story(id=None, title="另一本毫不相干的书", logline="另一段毫不相干的梗概",
               theme="另一个主题"), [base],
    )["id"] == 100
    # 三通道全不命中 → None
    assert find_cross_day_duplicate(
        _story(id=None, title="完全无关的作品", logline="完全无关的梗概",
               theme="完全无关的主题",
               protagonist_json=json.dumps({"identity": "外星来客"})), [base],
    ) is None


def _dummy_distilled(title: str) -> SimpleNamespace:
    return SimpleNamespace(
        title=title, logline="一句话梗概", recommended_type="novel",
        audience="male", audience_detail="", genre_major="都市", genre_minor="都市异能",
        theme=f"主题-{title}", hook="钩子", protagonist_json={"identity": "主角"},
        rhythm="", platform_advice="", monetization_advice="", scale_json={},
        novel_payload={}, drama_payload={}, scores={},
        inference_notes="", inference_missing=False, inference_missing_fields=[],
        demand_cell_id="",
    )


@pytest.mark.asyncio
async def test_duplicate_item_persisted_with_duplicate_of_id(_isolate_data_dir, db_session):
    run_date = date(2026, 12, 16)
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add(InspirationRun(
        id="run_dup", run_date=run_date, trigger="manual", status="running",
        stage="collect", progress=0, started_at=now, created_at=now, log_tail="",
    ))
    await db_session.commit()

    cell = DemandCell(
        cell_id="c_dup", genre_major="都市", tag="逆袭", audience="male",
        audience_channel="male_qidian", story_engine="爽感升级",
    )
    old_id = await pipeline._persist_items(
        "run_dup", None, run_date,
        [{"distilled": _dummy_distilled("最早的条目"), "cell": cell,
          "status": "new", "duplicate_of": None}],
    )
    assert old_id > 0

    new_id = await pipeline._persist_items(
        "run_dup", None, run_date,
        [
            {"distilled": _dummy_distilled("本轮可见条目"), "cell": cell,
             "status": "new", "duplicate_of": None},
            {"distilled": _dummy_distilled("本轮重复条目"), "cell": cell,
             "status": "new", "duplicate_of": ("db", old_id)},
        ],
    )
    async with get_session_factory()() as s:
        rows = (await s.execute(select(InspirationItem))).scalars().all()
        old = await s.get(InspirationItem, old_id)
        dup = next(r for r in rows if r.title == "本轮重复条目")
        assert new_id == old_id + 1
        assert old.status == "new"
        # W250 D：重复合并只用 duplicate_of_id，不把 status 写成 superseded
        assert dup.status == "new"
        assert dup.duplicate_of_id == old_id
        assert len(rows) == 3


# ---------------------------------------------------------------------------
# A1：榜单真实元数据解析（起点 / 短剧）
# ---------------------------------------------------------------------------

_QIDIAN_HTML = """
<div class="y-list__item">
  <div class="_ranking_x">第 1 名</div>
  <div class="_bookTitleR_x">5.67万月票</div>
  <h2 class="_title_x"><a class="_bookItem_x" href="//m.qidian.com/book/1/">绝色神医流落荒岛</a></h2>
  <p class="_subTitle_x">最白的乌鸦 · 都市 · 76.09万字</p>
  <p class="_bookDesc_x">荒岛求生，靠一根银针翻盘。</p>
</div>
<div class="y-list__item">
  <div class="_ranking_x">第 2 名</div>
  <div class="_bookTitleR_x">5万月票</div>
  <h2 class="_title_x"><a class="_bookItem_x" href="//m.qidian.com/book/2/">另一本上榜书</a></h2>
  <p class="_subTitle_x">某作者 · 玄幻 · 20万字</p>
  <p class="_bookDesc_x">宗门杂役逆袭。</p>
</div>
"""


def test_qidian_rank_meta_parsed_from_real_selectors():
    config = {
        "item_selector": "div.y-list__item",
        "title_selector": 'h2[class*="_title_"]',
        "link_selector": 'a[class*="_bookItem_"]',
        "summary_selector": 'p[class*="_bookDesc_"]',
        "base_url": "https://m.qidian.com",
    }
    signals = collect.parse_html_signals(
        _QIDIAN_HTML, config=config, source_id=4, source_name="起点月票榜",
        weight=1.0, fetched_at=NOW, request_url="https://m.qidian.com/rank/yuepiao/",
    )
    first = signals[0]
    meta = first.meta_json
    assert meta["rank_pos"] == 1 and meta["list_size"] == 2
    assert meta["votes"] == 56700
    assert meta["category_path"] == "都市"
    assert meta["word_count"] == 760900
    assert meta["author"] == "最白的乌鸦"
    assert meta["heat_percentile"] == 0.5
    assert meta["newness"] == "rising"
    assert meta["platform"] == "qidian"
    assert meta["audience_channel"] == "male_qidian"
    # 作者只留库内溯源，不进 LLM 视图
    assert "author" not in to_llm_view(first)


_SHORT_DRAMA_HTML = """
<li class="rank-row">
  <span class="rank-no">第 2 名</span>
  <span class="rank-heat">5231.2万播放</span>
  <span class="rank-cat">都市</span>
  <div class="rank-work-title"><h2><a href="/drama/1">总裁的替身新娘</a></h2></div>
  <p class="rank-work-summary">替身新娘反杀豪门。</p>
</li>
<li class="rank-row">
  <span class="rank-no">第 1 名</span>
  <span class="rank-heat">8000万播放</span>
  <span class="rank-cat">悬疑</span>
  <div class="rank-work-title"><h2><a href="/drama/2">雨夜无名尸</a></h2></div>
  <p class="rank-work-summary">一具尸体牵出旧案。</p>
</li>
"""


def test_short_drama_rank_and_heat_parsed():
    config = {
        "item_selector": "li.rank-row",
        "title_selector": "div.rank-work-title h2 a",
        "link_selector": "div.rank-work-title h2 a",
        "summary_selector": "p.rank-work-summary",
        "rank_selector": "span.rank-no",
        "heat_selector": "span.rank-heat",
        "category_selector": "span.rank-cat",
        "base_url": "https://www.zongyimi.com",
    }
    signals = collect.parse_html_signals(
        _SHORT_DRAMA_HTML, config=config, source_id=5, source_name="原生短剧热播榜",
        weight=1.0, fetched_at=NOW,
        request_url="https://www.zongyimi.com/drama/rankings/native/",
    )
    first = signals[0]
    meta = first.meta_json
    assert meta["rank_pos"] == 2 and meta["list_size"] == 2
    assert meta["heat"] == 52312000
    assert meta["category_path"] == "都市"
    assert meta["platform"] == "zongyimi"
    assert meta["audience_channel"] == "short_drama"
    assert meta["newness"] == "unknown"

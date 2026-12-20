"""去重、需求格打分、提炼校验单测（不依赖 LLM / 网络）。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration.constants import NOVEL_GENRES, validate_genre
from backend.app.services.inspiration.dedupe import (
    dedupe_signals,
    find_cross_day_duplicate,
    normalize_url,
    topic_dedupe_key,
    is_topic_duplicate,
)
from backend.app.services.inspiration.distill import validate_distilled
from backend.app.services.inspiration.profile import TAG_TO_ENGINE, DemandCell
from backend.app.services.inspiration.score import (
    ScoredCell,
    select_cells,
    total_score,
)
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    Signal,
)


def _sig(sid, title, url, source_id, excerpt="", genre=None, tags=None):
    t = (genre or "") + " " + title if genre else title
    meta = {"tags": list(tags or []), "genre_major": genre or ""}
    return Signal(
        sid=sid, title=t, url=url, excerpt=excerpt, source_id=source_id,
        source_name=f"src{source_id}", source_type="rss", weight=1.0,
        published=datetime.now(UTC), fetched_at=datetime.now(UTC),
        meta_json=meta,
    )


def _cell(genre="玄幻", tag="系统", audience="male", channel="general_web", signals=None):
    return DemandCell(
        cell_id=f"c_{genre}-{tag}", genre_major=genre, tag=tag, audience=audience,
        audience_channel=channel,
        story_engine=TAG_TO_ENGINE.get(tag, "其他"),
        signals=list(signals or []),
    )


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------

def test_normalize_url_strips_tracking_and_fragment():
    assert normalize_url("https://Example.COM/path/?utm_source=x&id=3#frag") == "https://example.com/path?id=3"
    assert normalize_url("https://example.com/path/") == "https://example.com/path"


def test_dedupe_exact_url_and_similar_title():
    signals = [
        _sig("s0", "被宗门除名后我靠养猪成圣", "https://a.com/1", 1),
        _sig("s1", "被宗门除名后我靠养猪成圣", "https://a.com/1?utm=1", 2),  # URL 精确去重
        _sig("s2", "被宗门除名后我靠养猪成圣了", "https://b.com/2", 3),      # 标题近似 ≥0.88
        _sig("s3", "完全不同的另一个选题", "https://c.com/3", 4),
    ]
    kept = dedupe_signals(signals)
    assert len(kept) == 2
    assert {s.url for s in kept} == {"https://a.com/1", "https://c.com/3"}


def test_topic_dedupe_key_deterministic():
    assert topic_dedupe_key("玄幻", "底层逆袭") == topic_dedupe_key("玄幻", "底层逆袭")
    assert topic_dedupe_key("玄幻", "底层逆袭") != topic_dedupe_key("都市", "底层逆袭")
    assert is_topic_duplicate(topic_dedupe_key("玄幻", "x"), {topic_dedupe_key("玄幻", "x")})


# ---------------------------------------------------------------------------
# 需求格打分
# ---------------------------------------------------------------------------

def test_total_score_formula():
    # §14.2 示例：heat=88, competition=62, gap=79, feasibility=90 → 76
    assert total_score(88, 79, 62, 90) == 76


def _scored(cell, total, *, gap=None):
    return ScoredCell(
        cell=cell, heat=total, gap=total if gap is None else gap,
        competition=50, feasibility=total,
    )


def test_select_cells_top_and_unique_genre_engine():
    cells = [
        _scored(_cell("玄幻", "系统"), 91),
        _scored(_cell("玄幻", "升级"), 90),   # 同题材，必须被同轮唯一性挡掉
        _scored(_cell("都市", "复仇"), 85),
        _scored(_cell("悬疑", "悬疑"), 80),
    ]
    picked = select_cells(cells, count=3)
    assert [c.cell.genre_major for c in picked] == ["玄幻", "都市", "悬疑"]
    assert all(c.cell.genre_major in {"玄幻", "都市", "悬疑"} for c in picked)


def test_select_cells_excludes_recent_genre_but_allows_high_gap():
    recent = _scored(_cell("玄幻", "系统"), 90, gap=80)
    high_gap = _scored(_cell("玄幻", "升级"), 88, gap=90)
    other = _scored(_cell("都市", "复仇"), 70, gap=70)
    # gap 不高于 85 → 题材近 7 天 ≥2 条直接降备选
    assert select_cells([recent, other], count=2, exclude_genres={"玄幻"}) == [other]
    # gap > 85 的格子例外放行
    assert select_cells([high_gap, other], count=2, exclude_genres={"玄幻"})[0] is high_gap


# ---------------------------------------------------------------------------
# 跨天去重三通道
# ---------------------------------------------------------------------------

def _row(id_, title, logline="", theme="", elements=None):
    return {
        "id": id_, "title": title, "logline": logline, "theme": theme,
        "protagonist_json": elements or {}, "genre_minor": "",
    }


def test_cross_day_title_channel_returns_earliest():
    old = _row(1, "被宗门除名后我靠养猪成圣")
    new = _row(None, "被宗门除名后我靠养猪成圣了")
    assert find_cross_day_duplicate(new, [old]) is old


def test_cross_day_logline_and_theme_channels():
    old = _row(1, "旧标题甲", logline="杂役弟子被逐出宗门后靠一头会说话的猪逆袭")
    assert find_cross_day_duplicate(
        _row(None, "完全不同标题", logline="杂役弟子被逐出宗门后靠一头会说话的猪翻盘"),
        [old],
    ) is old
    old2 = _row(2, "旧标题乙", theme="至亲背叛后的隐忍反杀")
    assert find_cross_day_duplicate(
        _row(None, "另一个标题", theme="至亲背叛后的隐忍反杀与复仇"),
        [old2],
    ) is old2


def test_cross_day_element_overlap_channel():
    elements = {
        "identity": "青云宗杂役弟子", "desire": "重新修炼证明自己",
        "obstacle": "灵根被废宗门驱逐", "golden_finger": "一头会说话的猪",
    }
    old = _row(1, "旧标题", elements=elements)
    # 标题/logline/theme 全不同，但四要素 ≥3 相同
    new = _row(
        None, "新标题", logline="另一个卖点", theme="另一种情绪",
        elements={**elements, "golden_finger": "一枚会说话的铜钱"},
    )
    assert find_cross_day_duplicate(new, [old]) is old


def test_cross_day_no_match_returns_none():
    old = _row(1, "养猪成圣", logline="宗门杂役翻身", theme="底层逆袭")
    new = _row(None, "星际拾荒", logline="废土少年捡到飞船", theme="孤独远航")
    assert find_cross_day_duplicate(new, [old]) is None


# ---------------------------------------------------------------------------
# W423：繁简折叠（「同作品两种写法」不能算两条）
# ---------------------------------------------------------------------------

def test_dedupe_same_title_traditional_and_simplified_collapses():
    """无折叠时 0.571（低于 0.88），折叠后视为同一作品。"""
    signals = [
        _sig("s0_a1b2c3d4", "重生之將門毒後", "https://a.example/1", 1),
        _sig("s1_a1b2c3d4", "重生之将门毒后", "https://b.example/2", 2),
    ]
    kept = dedupe_signals(signals)
    assert len(kept) == 1


def test_topic_dedupe_key_folds_traditional():
    assert topic_dedupe_key("古代言情", "後宮甄嬛傳") == topic_dedupe_key("古代言情", "后宫甄嬛传")
    assert topic_dedupe_key("古代言情", "慶餘年") == topic_dedupe_key("古代言情", "庆余年")
    # 不同题材仍不同
    assert topic_dedupe_key("玄幻", "後宮甄嬛傳") != topic_dedupe_key("古代言情", "后宫甄嬛传")


def test_cross_day_matches_traditional_prev_title():
    old = _row(1, "重生之將門毒後")
    assert find_cross_day_duplicate(_row(None, "重生之将门毒后"), [old]) is old


# ---------------------------------------------------------------------------
# 提炼校验
# ---------------------------------------------------------------------------

def _distilled(**overrides) -> DistilledInspiration:
    base = dict(
        title="测试标题",
        logline="卖点",
        recommended_type="drama",
        audience="male",
        genre_major="玄幻",
        genre_minor="东方玄幻",
        theme="核心情绪价值",
        hook="钩子",
        source_ids=["s0", "s1", "s2"],
        novel_payload={"theme": "长" * 300, "genre": "玄幻", "subgenre": "东方玄幻", "audience": "male", "target_chapters": 20, "words_per_chapter": 2500},
    )
    base.update(overrides)
    return DistilledInspiration(**base)


def _cell_with_signals():
    return _cell("玄幻", "系统", signals=[
        _sig("s0", "一", "https://a.com/1", 1, genre="玄幻"),
        _sig("s1", "二", "https://b.com/2", 2, genre="玄幻"),
        _sig("s2", "三", "https://c.com/3", 3, genre="玄幻"),
    ])


def test_validate_distilled_ok():
    validate_distilled(_distilled(), cell=_cell_with_signals())


def test_validate_distilled_bad_audience():
    with pytest.raises(InspirationError):
        validate_distilled(_distilled(audience="general"), cell=_cell_with_signals())


def test_validate_distilled_forces_cell_genre_and_audience():
    """W248：题材/受众由需求格强制，模型写别的也以格子为准。"""
    d = _distilled(genre_major="不存在题材", audience="female")
    validate_distilled(d, cell=_cell_with_signals())
    assert d.genre_major == "玄幻" and d.audience == "male"
    d2 = _distilled(genre_major="都市")
    validate_distilled(d2, cell=_cell_with_signals())
    assert d2.genre_major == "玄幻"


def test_validate_distilled_bad_subgenre_falls_back():
    """细分题材非法 → 修正为该一级的合法细分，不 raise。"""
    d = _distilled(genre_minor="错误细分")
    validate_distilled(d, cell=_cell_with_signals())
    assert d.genre_major == "玄幻"
    assert d.genre_minor in NOVEL_GENRES["玄幻"]


def test_validate_distilled_empty_subgenre_falls_back_to_first():
    d = _distilled(genre_major="玄幻", genre_minor="")
    validate_distilled(d, cell=_cell_with_signals())
    assert d.genre_minor == NOVEL_GENRES["玄幻"][0]


def test_validate_distilled_backfills_source_ids():
    """证据由代码从格子内信号回填，模型返回空也落真实 sid。"""
    d = _distilled(source_ids=[])
    validate_distilled(d, cell=_cell_with_signals())
    assert d.source_ids == ["s0", "s1", "s2"]


def test_validate_distilled_rejects_title_equal_to_signal_title():
    """轻量原创闸门：生成标题等于任一输入信号标题 → 拒绝。"""
    with pytest.raises(InspirationError):
        validate_distilled(
            _distilled(title="玄幻 一"), cell=_cell_with_signals(),
        )


def test_validate_distilled_theme_too_short():
    with pytest.raises(InspirationError):
        validate_distilled(
            _distilled(novel_payload={"theme": "太短", "genre": "玄幻"}),
            cell=_cell_with_signals(),
        )


def test_validate_genre_helper():
    assert validate_genre("玄幻", "东方玄幻") == (True, "")
    assert validate_genre("不存在", None)[0] is False
    assert validate_genre("玄幻", "错误细分")[0] is False

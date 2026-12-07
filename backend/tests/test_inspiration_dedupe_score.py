"""去重、打分、提炼校验单测（不依赖 LLM / 网络）。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration.constants import NOVEL_GENRES, validate_genre
from backend.app.services.inspiration.dedupe import (
    dedupe_signals,
    normalize_url,
    topic_dedupe_key,
    is_topic_duplicate,
)
from backend.app.services.inspiration.distill import validate_distilled
from backend.app.services.inspiration.score import select_topic, total_score
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    ScoredSignal,
    Signal,
    TopicCluster,
)


def _sig(sid, title, url, source_id, excerpt="", genre=None):
    t = (genre or "") + " " + title if genre else title
    return Signal(
        sid=sid, title=t, url=url, excerpt=excerpt, source_id=source_id,
        source_name=f"src{source_id}", source_type="rss", weight=1.0,
        published=datetime.now(UTC), fetched_at=datetime.now(UTC),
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
# 打分
# ---------------------------------------------------------------------------

def test_total_score_formula():
    # §14.2 示例：heat=88, competition=62, gap=79, feasibility=90 → 76
    assert total_score(88, 79, 62, 90) == 76


def _scored(seed_signal, total):
    return ScoredSignal(seed_signal, heat=total, gap=total, competition=50, feasibility=total)


def test_select_topic_picks_top_scoring_cluster():
    signals = [
        _sig("s0", "某玄幻爆款一", "https://a.com/1", 1, genre="玄幻"),
        _sig("s1", "某玄幻爆款二", "https://b.com/2", 2, genre="玄幻"),
        _sig("s2", "某玄幻爆款三", "https://c.com/3", 3, genre="玄幻"),
        _sig("s3", "都市题材另一条", "https://d.com/4", 4, genre="都市"),
    ]
    # 玄幻三条分更高 → 最高分 seed 落在玄幻簇，按题材聚类带上同题材其他信号
    scored = [_scored(s, 80 + i) for i, s in enumerate(signals[:3])]
    scored.append(_scored(signals[3], 60))
    cluster = select_topic(scored)
    assert len(cluster.source_ids) == 3
    assert {s.title for s in cluster.signals} == {
        "玄幻 某玄幻爆款一", "玄幻 某玄幻爆款二", "玄幻 某玄幻爆款三",
    }
    assert cluster.primary is not None


def test_select_topic_single_source_succeeds():
    """单来源（同一 source_id）不再被卡：直接返回最高分主题簇。"""
    signals = [
        _sig("s0", "某玄幻一", "https://a.com/1", 1, genre="玄幻"),
        _sig("s1", "某玄幻二", "https://a.com/2", 1, genre="玄幻"),
    ]
    scored = [_scored(s, 80) for s in signals]
    cluster = select_topic(scored)
    assert cluster.source_ids == [1]
    assert len(cluster.signals) >= 1
    assert cluster.primary is not None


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


def _cluster():
    return TopicCluster(signals=[
        _sig("s0", "一", "https://a.com/1", 1, genre="玄幻"),
        _sig("s1", "二", "https://b.com/2", 2, genre="玄幻"),
        _sig("s2", "三", "https://c.com/3", 3, genre="玄幻"),
    ])


def test_validate_distilled_ok():
    validate_distilled(_distilled(), _cluster())


def test_validate_distilled_bad_audience():
    with pytest.raises(InspirationError):
        validate_distilled(_distilled(audience="general"), _cluster())


def test_validate_distilled_bad_genre_falls_back():
    """一级题材非法 → 从标题文本扫描合法题材，扫不到取第一个题材大类，不 raise。"""
    d = _distilled(genre_major="不存在题材")
    validate_distilled(d, _cluster())
    assert d.genre_major in NOVEL_GENRES


def test_validate_distilled_bad_genre_hint_from_title():
    """标题含题材词时，修正为该题材。"""
    d = _distilled(title="某科幻爆款", genre_major="不存在题材")
    validate_distilled(d, _cluster())
    assert d.genre_major == "科幻"


def test_validate_distilled_bad_subgenre_falls_back():
    """细分题材非法 → 修正为该一级的合法细分，不 raise。"""
    d = _distilled(genre_minor="错误细分")
    validate_distilled(d, _cluster())
    assert d.genre_major == "玄幻"
    assert d.genre_minor in NOVEL_GENRES["玄幻"]


def test_validate_distilled_subgenre_fuzzy_match():
    """LLM 措辞波动（乡村年代）→ difflib 修正到最接近的合法细分。"""
    d = _distilled(genre_major="年代种田", genre_minor="乡村年代")
    validate_distilled(d, _cluster())
    assert d.genre_major == "年代种田"
    assert d.genre_minor in NOVEL_GENRES["年代种田"]
    # 乡村年代 与 年代文 最接近（共享「年代」），与乡村生活共享「乡村」
    assert d.genre_minor in ("年代文", "乡村生活")


def test_validate_distilled_empty_subgenre_falls_back_to_first():
    d = _distilled(genre_major="玄幻", genre_minor="")
    validate_distilled(d, _cluster())
    assert d.genre_minor == NOVEL_GENRES["玄幻"][0]


def test_validate_distilled_requires_half_source_ids():
    """不再要求 ≥ min_sources：引用 1 条即可，0 条才失败。"""
    validate_distilled(_distilled(source_ids=["s0"]), _cluster())
    with pytest.raises(InspirationError):
        validate_distilled(_distilled(source_ids=[]), _cluster())


def test_validate_distilled_theme_too_short():
    with pytest.raises(InspirationError):
        validate_distilled(
            _distilled(novel_payload={"theme": "太短", "genre": "玄幻"}),
            _cluster(),
        )


def test_validate_genre_helper():
    assert validate_genre("玄幻", "东方玄幻") == (True, "")
    assert validate_genre("不存在", None)[0] is False
    assert validate_genre("玄幻", "错误细分")[0] is False

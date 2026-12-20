"""W423：繁简折叠表（比较键专用）单测。

为什么要折叠：`difflib.SequenceMatcher` 对同一作品的繁/简两种写法只给 0.33–0.75，
低于同日去重 0.88 与跨天去重 0.85，同一作品会被算成两条灵感（白占 7 天题材配额）。
"""
from __future__ import annotations

import pytest

from backend.app.services.inspiration.hanzi_fold import (
    _TS_CHARS,
    fold_traditional,
    fold_traditional_cached,
)


@pytest.mark.parametrize(
    ("traditional", "simplified"),
    [
        ("重生之將門毒後", "重生之将门毒后"),
        ("後宮甄嬛傳", "后宫甄嬛传"),
        ("慶餘年", "庆余年"),
        ("羋月傳", "芈月传"),
        ("神醫有毒", "神医有毒"),
        ("斗羅大陸", "斗罗大陆"),
        ("水滸傳", "水浒传"),
        ("說劍", "说剑"),
        ("十國千嬌", "十国千娇"),
        ("三體", "三体"),
        ("盜墓筆記", "盗墓笔记"),
        ("鬼吹燈", "鬼吹灯"),
    ],
)
def test_fold_traditional_known_pairs(traditional, simplified):
    assert fold_traditional(traditional) == simplified


@pytest.mark.parametrize(
    ("traditional", "simplified"),
    [
        ("重生之將門毒後", "重生之将门毒后"),
        # 「乾」被 OpenCC 单字档映射成「干」（乾燥/乾隆/乾坤 三义共用一字），
        # 折叠会改写字面（乾坤 → 干坤）。这只影响比较键：繁简两侧折出同一形态，
        # 去重结论仍然正确，故这里锁的是「两侧一致」而不是字面正确。
        ("武動乾坤", "武动乾坤"),
        ("Another 世界 將夜", "Another 世界 将夜"),
    ],
)
def test_fold_is_symmetric_between_variants(traditional, simplified):
    """关键性质：同一作品的繁/简两种写法必须折成同一个比较键。"""
    assert fold_traditional(traditional) == fold_traditional(simplified)


def test_fold_traditional_leaves_simplified_and_non_chinese_untouched():
    for text in ("庆余年", "斗罗大陆", "全球高武", "琅琊榜", "Squid Game season 3",
                 "Arcane S2 / 2026", "123 —— !?", "", "   "):
        assert fold_traditional(text) == text


def test_fold_traditional_is_idempotent():
    for text in ("重生之將門毒後", "後宮甄嬛傳出第二季", "慶餘年第三季劇情" "混合 Simp 简体"):
        once = fold_traditional(text)
        assert fold_traditional(once) == once


def test_fold_traditional_handles_empty_and_none():
    assert fold_traditional("") == ""
    assert fold_traditional(None) == ""


def test_fold_traditional_cached_matches_uncached_and_caches():
    text = "重生之將門毒後"
    fold_traditional_cached.cache_clear()
    first = fold_traditional_cached(text)
    second = fold_traditional_cached(text)
    assert first == second == fold_traditional(text)
    info = fold_traditional_cached.cache_info()
    assert info.hits >= 1 and info.currsize >= 1


def test_ts_chars_table_sanity():
    """表规模与形状锁死：单字→单字、无自映射、规模在 OpenCC 全量档位。"""
    assert len(_TS_CHARS) >= 3000, "OpenCC TSCharacters 单字档位约 3200 条，别退化成语料筛子集"
    for key, value in _TS_CHARS.items():
        assert len(key) == 1 and len(value) == 1, (key, value)
        assert key != value, f"自映射无意义：{key}"

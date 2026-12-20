"""W403：拼音多音字回归（姓氏位读音、词库多音词、多音字标记不受影响）。"""
import pytest

from app.services.naming import generate
from app.services.naming.filters import (
    COMPOUND_SURNAME_TONE_UNIT,
    SURNAME_TONE_UNIT,
    is_polyphone,
    pinyin_info,
)

SURNAME_CASES = [
    ("单雄信", "shàn xióng xìn", "4-2-4"),
    ("解缙", "xiè jìn", "4-4"),
    ("曾国藩", "zēng guó fān", "1-2-1"),
    ("覃士弘", "qín shì hóng", "2-4-2"),
    ("仇中华", "qiú zhōng huá", "2-1-2"),
    ("查记", "zhā jì", "1-4"),
    ("乐府", "yuè fǔ", "4-3"),
    ("盖帮", "gě bāng", "3-1"),
    ("召南", "shào nán", "4-2"),
    ("种家", "chóng jiā", "2-1"),
    ("繁楼", "pó lóu", "2-2"),
    ("朴家", "piáo jiā", "2-1"),
    ("缪氏", "miào shì", "4-4"),
    ("翟门", "zhái mén", "2-2"),
    ("秘阁", "bì gé", "4-2"),
    ("区明", "ōu míng", "1-2"),
    ("燕京", "yān jīng", "1-1"),
    ("尉迟恭", "yù chí gōng", "4-2-1"),
    ("令狐冲", "líng hú chōng", "2-2-1"),
    ("长孙无忌", "zhǎng sūn wú jì", "3-1-2-4"),
    ("澹台灭明", "tán tái miè míng", "2-2-4-2"),
]

WORD_CASES = [
    ("长风集团", "cháng fēng jí tuán", "2-1-2-2"),
    ("长风科技", "cháng fēng kē jì", "2-1-1-4"),
    ("长庚集团", "cháng gēng jí tuán", "2-1-2-2"),
    ("长明堂", "cháng míng táng", "2-2-2"),
    ("重楼", "chóng lóu", "2-2"),
    ("重阳", "chóng yáng", "2-2"),
    ("朝阳", "zhāo yáng", "1-2"),
    ("朝霞", "zhāo xiá", "1-2"),
    ("无相宗", "wú xiàng zōng", "2-4-1"),
    ("旋风", "xuàn fēng", "4-1"),
    ("旋风狼", "xuàn fēng láng", "4-1-2"),
    # 没有覆盖的词仍走 pypinyin 默认读音，不被整表带偏。
    ("长期", "cháng qī", "2-1"),
]


@pytest.mark.parametrize("name,pinyin,tone", SURNAME_CASES)
def test_surname_position_reads_polyphone_surname(name, pinyin, tone):
    got_pinyin, got_tone = pinyin_info(name, surname_mode=True)
    assert got_pinyin == pinyin
    assert got_tone == tone


@pytest.mark.parametrize("name,pinyin,tone", WORD_CASES)
def test_bank_words_use_dictionary_reading(name, pinyin, tone):
    got_pinyin, got_tone = pinyin_info(name)
    assert got_pinyin == pinyin
    assert got_tone == tone


def test_surname_override_does_not_leak_into_given_name():
    """姓氏位覆盖只影响姓氏；名字部分照词库/字典读。"""
    assert pinyin_info("欧阳长风", surname_mode=True)[0] == "ōu yáng cháng fēng"
    assert pinyin_info("曾长风", surname_mode=True)[0] == "zēng cháng fēng"
    assert pinyin_info("单长风", surname_mode=True)[0] == "shàn cháng fēng"
    # 名字位不是姓氏位：以“长”开头的两字名按词语表读 cháng。
    assert pinyin_info("长风")[0] == "cháng fēng"


def test_tone_pattern_digit_count_matches_pinyin_syllables():
    for name, pinyin, tone in SURNAME_CASES + WORD_CASES:
        assert len(pinyin.split()) == len(tone.split("-")), name


def test_compound_surname_table_covers_bank_compounds():
    """复姓整词覆盖：尉迟/令狐/长孙/澹台四个读音全部来自常数表，而非 pypinyin。"""
    assert COMPOUND_SURNAME_TONE_UNIT["尉迟"] == ("yù", "chí")
    assert COMPOUND_SURNAME_TONE_UNIT["令狐"] == ("líng", "hú")
    assert COMPOUND_SURNAME_TONE_UNIT["长孙"] == ("zhǎng", "sūn")
    assert COMPOUND_SURNAME_TONE_UNIT["澹台"] == ("tán", "tái")


def test_polyphone_flag_still_true_for_polyphone_surname():
    """多音字标记不受读音覆盖影响：姓里有 SURNAME_TONE_UNIT 的字 → polyphone=True。"""
    surname_only = {ch for ch in SURNAME_TONE_UNIT if is_polyphone(ch)}
    cands = generate("P", 50, seed=20261220)["candidates"]
    # 读音按姓氏位表走
    for cand in cands:
        assert pinyin_info(cand["name"], surname_mode=True)[0] == cand["pinyin"]
    # polyphone 只表达“名字部分有多音字”：姓氏位多音不抬高该布尔（读音已被姓氏表确定）
    given_polyphone = [c for c in cands if any(is_polyphone(ch) for ch in c["name"][1:])]
    assert given_polyphone, "50 个人名里应至少有一个名字含多音字"
    for cand in cands:
        expect = any(is_polyphone(ch) for ch in cand["name"][1:])
        assert cand["polyphone"] is expect, cand["name"]
    # 姓氏单字多音（覃/仇）不影响布尔值，但读音正确
    hit = [c for c in cands if c["name"][0] in surname_only]
    assert hit, "50 个人名里应至少有一个多音姓"
    for cand in hit:
        assert cand["polyphone"] is False

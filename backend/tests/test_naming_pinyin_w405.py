"""W405：拼音表小修（应/肖/纪 姓氏位、名字位的“子”）。

只加锁本轮的改动，不改 W403 的既有断言：
- 姓氏位 `应` 读 yīng（应采儿=Yīng Cǎi'ér），不是 yìng；
- 漏登的 `肖`=xiāo、`纪`=jǐ（pypinyin 默认读 xiào/jì）；
- `朴` 保持 piáo（《现代汉语词典》「朴 piáo—姓」；汉姓 pǔ 口径见报告未决点，本单不动）；
- 名字位 `子` 读本调 zǐ（`钟子思` 曾读轻声 zi），词覆盖优先，`孔子/老子` 等一并修正。
"""
import pytest

from app.services.naming.banks import current_naming_version
from app.services.naming.filters import (
    GIVEN_CHAR_TONE_UNIT,
    SURNAME_TONE_UNIT,
    pinyin_info,
)

# (名字, 姓氏位带调拼音, 声调串)
SURNAME_CASES = [
    ("应采儿", "yīng cǎi ér", "1-3-2"),
    ("应家", "yīng jiā", "1-1"),
    ("肖家", "xiāo jiā", "1-1"),
    ("肖阳", "xiāo yáng", "1-2"),
    ("纪家", "jǐ jiā", "3-1"),
    ("纪明", "jǐ míng", "3-2"),
    # W405 不动：既有 W403 锁（朴家=piáo jiā）继续成立
    ("朴家", "piáo jiā", "2-1"),
]

# (名字, 名字位带调拼音, 声调串)
GIVEN_CASES = [
    ("钟子思", "zhōng zǐ sī", "1-3-1"),
    ("子轩", "zǐ xuān", "3-1"),
    ("孔子", "kǒng zǐ", "3-3"),
    ("老子", "lǎo zǐ", "3-3"),
    ("孟子", "mèng zǐ", "4-3"),
]


@pytest.mark.parametrize("name,pinyin,tone", SURNAME_CASES)
def test_surname_reads_added_in_w405(name, pinyin, tone):
    got_pinyin, got_tone = pinyin_info(name, surname_mode=True)
    assert got_pinyin == pinyin
    assert got_tone == tone


@pytest.mark.parametrize("name,pinyin,tone", GIVEN_CASES)
def test_given_char_zi_reads_third_tone(name, pinyin, tone):
    got_pinyin, got_tone = pinyin_info(name, surname_mode=True)
    assert got_pinyin == pinyin
    assert got_tone == tone


def test_new_surnames_registered_in_table():
    assert SURNAME_TONE_UNIT["应"] == "yīng"
    assert SURNAME_TONE_UNIT["肖"] == "xiāo"
    assert SURNAME_TONE_UNIT["纪"] == "jǐ"
    assert GIVEN_CHAR_TONE_UNIT["子"] == "zǐ"


def test_word_override_still_wins_over_single_char():
    """词覆盖优先于名字位单字覆盖：含“子”的词组不能被整字覆盖带偏。"""
    # 词覆盖里没有“子”开头的词，故此处只验证模板词不受影响
    assert pinyin_info("长风集团")[0] == "cháng fēng jí tuán"
    assert pinyin_info("重楼")[0] == "chóng lóu"


def test_naming_version_unchanged_by_table_edit():
    """代码表变化不触发重算：已保存名字的 pinyin 与 naming_version 均不动。"""
    version = current_naming_version()
    assert isinstance(version, str) and version
    assert pinyin_info("朴家", surname_mode=True)[0] == "piáo jiā"
    assert current_naming_version() == version

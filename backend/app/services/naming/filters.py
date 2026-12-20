# -*- coding: utf-8 -*-
"""六级过滤的实现（W393 P0）。

| 级 | 内容 | 处理方式 |
|---|------|---------|
| ① | 常用字 | **只作用在人名的用字池**（语料自动派生是唯一会带进生僻字的入场口）；其余 9 类词根 100% 来自人工词库，不再做字表闸（偏离说明见 report） |
| ② | 多音字 | `pypinyin(heteronym=True)` 检测，标 `polyphone:true` 且默认降权（不静默删） |
| ③ | 谐音/歧义黑名单 | 整名无声调音节序列，连续 2–3 音节窗口匹配，命中即拦 |
| ④ | 惯用名禁词 | 生成侧**整名相等**匹配（不误杀 陆沉舟/林晚晴/楚风吟）；自由文本仍用子串版 |
| ⑤ | 库内已用名 | 跨项目只软降权（-25），不硬拦 |
| ⑥ | 同批去重 / 同项目重名 | 由 `core.generate` 与 `ledger` 负责，本模块只提供归一化 |
"""

from __future__ import annotations

import re
import unicodedata

from pypinyin import Style, lazy_pinyin, pinyin

from ..inspiration.cliche_names import (
    CLICHE_PATTERNS,
    CLICHE_TERMS,
    DISCOURAGED_SURNAMES,
)
from .banks import homophones, naming_version, person, weights
from .errors import NamingError
from .kinds import ERROR_INVALID_NAME, ERROR_INVALID_VALUE, UNIVERSAL_CHARS

#: 禁词整名集合（④ 的"整名相等"口径）。
CLICHE_EXACT: frozenset[str] = frozenset(term for terms in CLICHE_TERMS.values() for term in terms)

UNIVERSAL_SET: frozenset[str] = frozenset(UNIVERSAL_CHARS)
DISCOURAGED_SURNAME_SET: frozenset[str] = frozenset(DISCOURAGED_SURNAMES)

#: 带调元音 → 声调数字。pinyin_info 用**显示拼音**反推声调串，避免再跑一次 TONE3。
_TONE_MARKS: dict[str, str] = {
    "ā": "1", "á": "2", "ǎ": "3", "à": "4",
    "ē": "1", "é": "2", "ě": "3", "è": "4",
    "ī": "1", "í": "2", "ǐ": "3", "ì": "4",
    "ō": "1", "ó": "2", "ǒ": "3", "ò": "4",
    "ū": "1", "ú": "2", "ǔ": "3", "ù": "4",
    "ǖ": "1", "ǘ": "2", "ǚ": "3", "ǜ": "4",
}

#: 多音姓读音表（**人工核对**，只用于姓氏位置；W403）。
#: pypinyin 0.55.0 的默认读音在姓氏里读错，值一律是带调拼音。
SURNAME_TONE_UNIT: dict[str, str] = {
    "单": "shàn",  "解": "xiè",   "仇": "qiú",   "区": "ōu",
    "查": "zhā",   "曾": "zēng",  "乐": "yuè",   "燕": "yān",
    "盖": "gě",    "召": "shào",  "种": "chóng", "繁": "pó",
    "朴": "piáo",  "缪": "miào",  "覃": "qín",   "翟": "zhái",
    "秘": "bì",    "任": "rén",   "华": "huà",   # W405：姓氏「应」读 yīng（应采儿=Yīng Cǎi'ér），不是 yìng
    "应": "yīng",
    "卜": "bǔ",    "过": "guō",   "藏": "zàng",  "祭": "zhài",
    # W405：漏登的两个常见多音姓（pypinyin 默认读错）
    "肖": "xiāo",  "纪": "jǐ",
}

#: 复姓整词覆盖（按 2 字整体读，单字逐个读会错；只收白名单里读音有歧义的）。
COMPOUND_SURNAME_TONE_UNIT: dict[str, tuple[str, ...]] = {
    "尉迟": ("yù", "chí"),
    "令狐": ("líng", "hú"),
    "长孙": ("zhǎng", "sūn"),
    "澹台": ("tán", "tái"),
}

#: 词覆盖：词库里真实出现的多音词（最长优先匹配，适用任意位置）。
#: 例：`长风集团` 曾读成 zhǎng fēng，`重楼` 曾读成 zhòng lóu。
WORD_TONE_UNIT: dict[str, tuple[str, ...]] = {
    "长风": ("cháng", "fēng"),
    "长明": ("cháng", "míng"),
    "长歌": ("cháng", "gē"),
    "长夜": ("cháng", "yè"),
    "长生": ("cháng", "shēng"),
    "长庚": ("cháng", "gēng"),
    "长林": ("cháng", "lín"),
    "长华": ("cháng", "huá"),
    "长空": ("cháng", "kōng"),
    "长河": ("cháng", "hé"),
    "长宁": ("cháng", "níng"),
    "长平": ("cháng", "píng"),
    "长春": ("cháng", "chūn"),
    "长卿": ("cháng", "qīng"),
    "长安": ("cháng", "ān"),
    "长阳": ("cháng", "yáng"),
    "重楼": ("chóng", "lóu"),
    "重阳": ("chóng", "yáng"),
    "重光": ("chóng", "guāng"),
    "重明": ("chóng", "míng"),
    "重华": ("chóng", "huá"),
    "朝阳": ("zhāo", "yáng"),
    "朝辉": ("zhāo", "huī"),
    "朝晖": ("zhāo", "huī"),
    "朝霞": ("zhāo", "xiá"),
    # 无相（佛教语，无相禅师）：相读 xiàng，不读 xiāng。
    "无相": ("wú", "xiàng"),
    # 旋风：词典读 xuàn fēng（不是 xuán fēng）。
    "旋风": ("xuàn", "fēng"),
}

#: 名字位单字覆盖（人名给定名里这些字按这个读；姓氏位另有 SURNAME_TONE_UNIT）。
GIVEN_CHAR_TONE_UNIT: dict[str, str] = {
    "长": "cháng",
    "朝": "zhāo",
    # W405：名字位的「子」读本调 zǐ（pypinyin 在常用词里给轻声 zi，如「钟子思」）；
    # 词覆盖（WORD_TONE_UNIT）优先命中，故「孔子/老子」等既有短语不受影响。
    "子": "zǐ",
}

_MAX_NAME_LEN = 24
_TONE3_DIGIT = re.compile(r"(\d)$")

# 缓存按 naming_version 失效：词库换了一版，派生数据必须重算。
_STATE: dict[str, object] = {"version": None, "data": {}}


def _data() -> dict:
    version = naming_version()
    if _STATE["version"] != version:
        _STATE["version"] = version
        _STATE["data"] = {}
    return _STATE["data"]  # type: ignore[return-value]


def clear_cache() -> None:
    """词库热更新/测试用。"""
    _STATE["version"] = None
    _STATE["data"] = {}


def normalize_name(name: str) -> str:
    """台账唯一性/同批去重口径：NFKC + 去空白 + 拉丁小写。"""
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKC", name)
    text = re.sub(r"\s+", "", text)
    return text.casefold()


def sanitize_user_name(raw) -> str:
    """用户手填名：拒绝 `{{`、`}}`、控制字符（防止渲染期被当成模板占位符/注入）。"""
    if not isinstance(raw, str):
        raise NamingError(ERROR_INVALID_NAME, "名字必须是字符串")
    text = raw.strip()
    if not text:
        raise NamingError(ERROR_INVALID_NAME, "名字不能为空")
    if "{{" in text or "}}" in text:
        raise NamingError(ERROR_INVALID_NAME, "名字不能包含 {{ 或 }}")
    if any((ord(ch) < 32 or ord(ch) == 127) for ch in text):
        raise NamingError(ERROR_INVALID_NAME, "名字不能包含控制字符")
    if len(text) > _MAX_NAME_LEN:
        raise NamingError(ERROR_INVALID_NAME, f"名字过长（上限 {_MAX_NAME_LEN} 字）")
    return text


# --------------------------------------------------------------------------- ① 常用字
def _common_chars() -> frozenset[str]:
    data = _data()
    if "common" not in data:
        data["common"] = frozenset(weights()["common_chars"])
    return data["common"]  # type: ignore[return-value]


def is_common_char(ch: str) -> bool:
    return ch in _common_chars()


# --------------------------------------------------------------------------- ② 多音字
def _person_chars() -> tuple[str, ...]:
    """人名用字全集（常用字 + 三性别名用字 + 人工补字），按码位排序保证顺序稳定。"""
    data = _data()
    if "person_chars" not in data:
        chars: set[str] = set(_common_chars())
        for sex in ("male", "female", "neutral"):
            chars.update(weights()["given"][sex])
        chars.update(person().get("char_tags") or {})
        for extra in (person().get("supplement") or {}).values():
            chars.update(extra)
        data["person_chars"] = tuple(sorted(ch for ch in chars if len(ch) == 1))
    return data["person_chars"]  # type: ignore[return-value]


def _polyphones() -> dict[str, tuple[str, ...]]:
    data = _data()
    if "polyphones" not in data:
        chars = _person_chars()
        # 批量查询：逐字调用 pypinyin 会慢一个数量级
        readings = pinyin(list(chars), heteronym=True, style=Style.NORMAL)
        data["polyphones"] = {
            ch: tuple(readings[i]) for i, ch in enumerate(chars)
        }
    return data["polyphones"]  # type: ignore[return-value]


def is_polyphone(ch: str) -> bool:
    """`heteronym=True` 返回多个读音即多音字。"""
    readings = _polyphones().get(ch)
    return bool(readings) and len(readings) > 1


# --------------------------------------------------------------------------- 读音
_COMPOUND_SURNAME_BY_LEN: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    sorted(COMPOUND_SURNAME_TONE_UNIT.items(), key=lambda kv: (-len(kv[0]), kv[0]))
)
_WORD_BY_LEN: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    sorted(WORD_TONE_UNIT.items(), key=lambda kv: (-len(kv[0]), kv[0]))
)
_WORD_LENS: tuple[int, ...] = tuple(sorted({len(k) for k, _ in _WORD_BY_LEN}, reverse=True))


def _tone_digit(unit: str) -> str:
    """带调拼音 → 声调数字；无声调标记（轻声/非汉语拼音）记 '5'。"""
    for mark, digit in _TONE_MARKS.items():
        if mark in unit:
            return digit
    return "5"


def _surname_units(name: str) -> tuple[tuple[str, ...], int]:
    """姓氏位读音：复姓整词优先（长度降序），再查单字多音姓表；未命中返回 ((), 0)。"""
    for compound, units in _COMPOUND_SURNAME_BY_LEN:
        if name.startswith(compound):
            return units, len(compound)
    head = name[:1]
    unit = SURNAME_TONE_UNIT.get(head)
    if unit:
        return (unit,), 1
    return (), 0


def _word_units(text: str, char_unit: dict[str, str]) -> list[str]:
    """按「词覆盖 → 选定单字覆盖 → pypinyin 整段」切分取读音。

    未命中的连续片段整段交给 pypinyin，保留它自带的多字短语表（如「长庚」以外的
    常见词组、复姓后半段），只有命中覆盖表的片段才按人工核对结果拼装。
    """
    units: list[str] = []
    index, length = 0, len(text)
    while index < length:
        for size in _WORD_LENS:
            frag = text[index:index + size]
            if len(frag) == size and frag in WORD_TONE_UNIT:
                units.extend(WORD_TONE_UNIT[frag])
                index += size
                break
        else:
            ch = text[index]
            if ch in char_unit:
                units.append(char_unit[ch])
                index += 1
                continue
            end = index + 1
            while end < length and not _at_override(text, end, char_unit):
                end += 1
            units.extend(lazy_pinyin(text[index:end], style=Style.TONE))
            index = end
    return units


def _at_override(text: str, index: int, char_unit: dict[str, str]) -> bool:
    for size in _WORD_LENS:
        if text[index:index + size] in WORD_TONE_UNIT:
            return True
    return text[index:index + 1] in char_unit


def pinyin_info(name: str, *, surname_mode: bool = False) -> tuple[str, str]:
    """返回 (带声调拼音, 声调串如 '4-2-1')。

    `surname_mode=True`（人名）时首位按姓氏读音覆盖（多音姓表 + 复姓整词），
    名字部分仍按词语读音（`WORD_TONE_UNIT` / `GIVEN_CHAR_TONE_UNIT`）。
    未命中任何覆盖的名字行为与旧实现逐字相同（整段交给 pypinyin）。
    """
    name = str(name or "")
    if surname_mode:
        head, used = _surname_units(name)
    else:
        head, used = (), 0
    body = _word_units(name[used:], GIVEN_CHAR_TONE_UNIT if surname_mode else {})
    units = [*head, *body]
    if not units:
        return "", ""
    tones = "-".join(_tone_digit(unit) for unit in units)
    return " ".join(units), tones


# --------------------------------------------------------------------------- ③ 谐音
def homophone_hit(name: str) -> str | None:
    """整名连续 2–3 音节窗口命中谐音黑名单时返回说明，否则 None。"""
    data = _data()
    if "homophone_table" not in data:
        data["homophone_table"] = homophones()
    table = data["homophone_table"]
    syllables = [s for s in lazy_pinyin(name, style=Style.NORMAL) if s.isascii() and s.isalpha()]
    if len(syllables) < 2:
        return None
    for size in (2, 3):
        for start in range(0, len(syllables) - size + 1):
            window = " ".join(syllables[start:start + size])
            note = table.get(window)
            if note is not None:
                return note or window
    return None


# --------------------------------------------------------------------------- ④ 禁词
def cliche_hit(name: str) -> str | None:
    """生成侧禁词：**整名相等**匹配（子串口径只留给自由文本校验）。"""
    if name in CLICHE_EXACT:
        return name
    for _kind, pattern in CLICHE_PATTERNS:
        if pattern.fullmatch(name):
            return name
    return None


# --------------------------------------------------------------------------- ⑤ 已用名
def is_used_name(name: str, used: frozenset[str]) -> bool:
    """跨项目已用名：命中只降权（-25），不拦。"""
    return normalize_name(name) in used


# --------------------------------------------------------------------------- 姓氏
def surname_rank(surname: str) -> int:
    """姓氏在语料频次表中的名次（1 = 最常见）；不在表里返回 0。"""
    data = _data()
    if "surname_order" not in data:
        table = weights()["surnames"]
        data["surname_order"] = [
            name for name, _ in sorted(table.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        data["surname_rank"] = {
            name: idx + 1 for idx, name in enumerate(data["surname_order"])
        }
    return data["surname_rank"].get(surname, 0)  # type: ignore[index]


def ordered_surnames() -> list[str]:
    """姓氏按频次降序（同频按码位），供生成侧抽样。"""
    data = _data()
    if "surname_order" not in data:
        table = weights()["surnames"]
        data["surname_order"] = [
            name for name, _ in sorted(table.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        data["surname_rank"] = {
            name: idx + 1 for idx, name in enumerate(data["surname_order"])
        }
    return data["surname_order"]  # type: ignore[return-value]


def is_discouraged_surname(surname: str) -> bool:
    """复姓只劝不拦（W388 口径），这里用于软降权。"""
    return surname in DISCOURAGED_SURNAME_SET

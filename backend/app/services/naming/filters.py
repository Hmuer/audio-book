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
def pinyin_info(name: str) -> tuple[str, str]:
    """返回 (带声调拼音, 声调串如 '4-2-1')。"""
    toned = lazy_pinyin(name, style=Style.TONE3, neutral_tone_with_five=True)
    tones: list[str] = []
    for seg in toned:
        match = _TONE3_DIGIT.search(seg)
        tones.append(match.group(1) if match else "?")
    display = lazy_pinyin(name, style=Style.TONE)
    return " ".join(display), "-".join(tones)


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

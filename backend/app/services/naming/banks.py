# -*- coding: utf-8 -*-
"""词库加载与 `naming_version`（W393 P0）。

两条硬约束：

1. **fail closed**：`weights.json` 的 sha256 与 `WEIGHTS_SHA256` 不符就加载失败。
   权重是"能起出什么名字"的核心数据，静默改动比报错危险得多。
2. **`naming_version` = 全部词库文件（含 weights.json）集合的 sha256**，随候选返回并写入
   台账；以后改词库不会让旧项目"同一个 seed 起出另一个名字"（历史词库快照由 P1 固化）。

词库文件全部在 `backend/app/resources/naming/`，是纯数据、不含任何代码。
"""

from __future__ import annotations

import hashlib
import json
import string
from pathlib import Path
from typing import Any

from .errors import NamingError
from .kinds import ERROR_BANKS, KINDS

RESOURCES_DIR = Path(__file__).resolve().parents[2] / "resources" / "naming"

#: 模板类 kind 的词库文件；人名（P）走 `weights.json` + `person_names.json` + `person.json`，不在其中。
BANK_FILES: dict[str, str] = {kind: f"{kind.lower()}.json" for kind in KINDS if kind != "P"}
WEIGHTS_FILE = "weights.json"
PERSON_NAMES_FILE = "person_names.json"
PERSON_FILE = "person.json"
HOMOPHONE_FILE = "homophones.json"

SCHEMA_WEIGHTS = "naming-weights/1"
SCHEMA_PERSON_NAMES = "naming-person-names/1"
SCHEMA_BANK = "naming-bank/1"

# 与 `backend/scripts/build_naming_weights.py` 的产物严格对应；改 weights.json 必须同步这里。
WEIGHTS_SHA256 = "5a10315d7cd6776f35ba6ff256666c9fae0a75431a8d025d732d88ee0ba32ad6"
# 真实名字组合池同样 fail closed：它是"起出来像不像真人"的核心数据。
PERSON_NAMES_SHA256 = "66b3a264a57646fdd23325f04be5e9d984d3414a682cd00a63e5921559d7e82c"

_CACHE: dict[str, Any] = {}


def _path(name: str) -> Path:
    return RESOURCES_DIR / name


def _read_bytes(name: str) -> bytes:
    path = _path(name)
    try:
        return path.read_bytes()
    except OSError as exc:  # 文件缺失 / 权限问题都算词库不可用
        raise NamingError(ERROR_BANKS, f"读取词库失败：{name}（{exc.__class__.__name__}）") from exc


def _load_json(name: str) -> dict:
    raw = _read_bytes(name)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NamingError(ERROR_BANKS, f"词库不是合法 JSON：{name}") from exc
    if not isinstance(data, dict):
        raise NamingError(ERROR_BANKS, f"词库顶层必须是对象：{name}")
    return data


def current_naming_version() -> str:
    """全部词库文件集合的 sha256（缓存；文件变化需调用 `reset_cache()`）。"""
    if "version" in _CACHE:
        return _CACHE["version"]
    lines: list[str] = []
    for name in sorted({*BANK_FILES.values(), WEIGHTS_FILE, PERSON_NAMES_FILE, PERSON_FILE, HOMOPHONE_FILE}):
        lines.append(f"{name}\x00{hashlib.sha256(_read_bytes(name)).hexdigest()}")
    version = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    _CACHE["version"] = version
    return version


def naming_version() -> str:
    return current_naming_version()


def weights() -> dict:
    """姓氏/用字/常用字权重表（sha256 fail closed）。"""
    if "weights" in _CACHE:
        return _CACHE["weights"]
    raw = _read_bytes(WEIGHTS_FILE)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != WEIGHTS_SHA256:
        raise NamingError(
            ERROR_BANKS,
            f"{WEIGHTS_FILE} 校验失败（期望 {WEIGHTS_SHA256[:12]}…，实际 {digest[:12]}…），"
            "拒绝加载可能被篡改的权重表",
        )
    data = _load_json(WEIGHTS_FILE)
    if data.get("schema") != SCHEMA_WEIGHTS:
        raise NamingError(ERROR_BANKS, f"{WEIGHTS_FILE} schema 不符：{data.get('schema')!r}")
    surnames = data.get("surnames")
    if not isinstance(surnames, dict) or not surnames:
        raise NamingError(ERROR_BANKS, f"{WEIGHTS_FILE} 缺 surnames")
    given = data.get("given")
    if not isinstance(given, dict) or not {"male", "female", "neutral"} <= set(given):
        raise NamingError(ERROR_BANKS, f"{WEIGHTS_FILE} 缺 given.male/female/neutral")
    common = data.get("common_chars")
    if not isinstance(common, list) or len(common) < 500:
        raise NamingError(ERROR_BANKS, f"{WEIGHTS_FILE} 的 common_chars 异常")
    _CACHE["weights"] = data
    return data


def bank(kind: str) -> dict:
    """取某 kind 的词库（含 templates / parts），并校验结构。"""
    kind = kind.upper()
    key = f"bank:{kind}"
    if key in _CACHE:
        return _CACHE[key]
    if kind not in BANK_FILES:
        raise NamingError("invalid_kind", f"未知 kind：{kind}")
    data = _load_json(BANK_FILES[kind])
    _validate_bank(kind, data)
    _CACHE[key] = data
    return data


def _validate_bank(kind: str, data: dict) -> None:
    name = BANK_FILES[kind]
    if data.get("schema") != SCHEMA_BANK:
        raise NamingError(ERROR_BANKS, f"{name} schema 不符：{data.get('schema')!r}")
    if data.get("kind") != kind:
        raise NamingError(ERROR_BANKS, f"{name} 的 kind 字段是 {data.get('kind')!r}，应为 {kind!r}")
    templates = data.get("templates")
    parts = data.get("parts")
    if not isinstance(templates, list) or not templates:
        raise NamingError(ERROR_BANKS, f"{name} 缺 templates")
    if not isinstance(parts, dict) or not parts:
        raise NamingError(ERROR_BANKS, f"{name} 缺 parts")
    for part_name, part in parts.items():
        items = (part or {}).get("items")
        if not isinstance(items, list) or not items:
            raise NamingError(ERROR_BANKS, f"{name} 的 parts.{part_name} 为空")
        for item in items:
            text = item.get("t")
            if not isinstance(text, str) or not text:
                raise NamingError(ERROR_BANKS, f"{name} 的 parts.{part_name} 有空词条")
            weight = item.get("w", 1)
            if not isinstance(weight, (int, float)) or weight < 0:
                raise NamingError(ERROR_BANKS, f"{name} 的 {text!r} 权重非法：{weight!r}")
            tags = item.get("tags", [])
            if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
                raise NamingError(ERROR_BANKS, f"{name} 的 {text!r} tags 非法")
    for template in templates:
        if not isinstance(template, str) or not template:
            raise NamingError(ERROR_BANKS, f"{name} 有空模板")
        for part_name in _template_parts(template):
            if part_name not in parts:
                raise NamingError(ERROR_BANKS, f"{name} 模板 {template!r} 引用了不存在的 parts.{part_name}")


def _template_parts(template: str) -> list[str]:
    seen: list[str] = []
    for _literal, field, _spec, _conv in string.Formatter().parse(template):
        if field and field not in seen:
            seen.append(field)
    return seen


def person() -> dict:
    """人名补充数据：性别补充字、用字气质标注、注记。"""
    if "person" in _CACHE:
        return _CACHE["person"]
    data = _load_json(PERSON_FILE)
    if data.get("kind") != "P":
        raise NamingError(ERROR_BANKS, f"{PERSON_FILE} 的 kind 字段应为 'P'")
    supplement = data.get("supplement")
    if not isinstance(supplement, dict) or not {"male", "female", "neutral"} <= set(supplement):
        raise NamingError(ERROR_BANKS, f"{PERSON_FILE} 缺 supplement.male/female/neutral")
    if not isinstance(data.get("char_tags"), dict):
        raise NamingError(ERROR_BANKS, f"{PERSON_FILE} 缺 char_tags")
    _CACHE["person"] = data
    return data


def person_names() -> dict:
    """真实名字组合池（按性别/年代，只含组合与聚合频次，不含语料原文；sha256 fail closed）。"""
    if "person_names" in _CACHE:
        return _CACHE["person_names"]
    raw = _read_bytes(PERSON_NAMES_FILE)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != PERSON_NAMES_SHA256:
        raise NamingError(
            ERROR_BANKS,
            f"{PERSON_NAMES_FILE} 校验失败（期望 {PERSON_NAMES_SHA256[:12]}…，实际 {digest[:12]}…），"
            "拒绝加载可能被篡改的名字组合池",
        )
    data = _load_json(PERSON_NAMES_FILE)
    if data.get("schema") != SCHEMA_PERSON_NAMES:
        raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} schema 不符：{data.get('schema')!r}")
    pools = data.get("pools")
    if not isinstance(pools, dict) or not {"modern", "ancient"} <= set(pools):
        raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} 缺 pools.modern/ancient")
    for era_name, era_pools in pools.items():
        if not isinstance(era_pools, dict):
            raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} pools.{era_name} 非法")
        for sex in ("male", "female", "neutral"):
            sex_pools = era_pools.get(sex)
            if not isinstance(sex_pools, dict):
                raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} 缺 pools.{era_name}.{sex}")
            for length_key in ("1", "2"):
                entries = sex_pools.get(length_key)
                if not isinstance(entries, dict) or not entries:
                    raise NamingError(
                        ERROR_BANKS,
                        f"{PERSON_NAMES_FILE} 的 pools.{era_name}.{sex}.{length_key} 为空",
                    )
                for given, freq in entries.items():
                    if len(given) != int(length_key):
                        raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} 池里有非 {length_key} 字条目 {given!r}")
                    if not isinstance(freq, int) or freq < 1:
                        raise NamingError(ERROR_BANKS, f"{PERSON_NAMES_FILE} 的 {given!r} 频次非法：{freq!r}")
    _CACHE["person_names"] = data
    return data


def homophones() -> dict[str, str]:
    """谐音/歧义黑名单：无声调拼音（音节用空格分隔）→ 说明。"""
    if "homophones" in _CACHE:
        return _CACHE["homophones"]
    data = _load_json(HOMOPHONE_FILE)
    items = data.get("entries")
    if not isinstance(items, list) or len(items) < 50:
        raise NamingError(ERROR_BANKS, f"{HOMOPHONE_FILE} 条目不足（要求 ≥50）")
    out: dict[str, str] = {}
    for item in items:
        pinyin = (item or {}).get("pinyin")
        if not isinstance(pinyin, str) or not pinyin.strip():
            raise NamingError(ERROR_BANKS, f"{HOMOPHONE_FILE} 有非法条目")
        out[" ".join(pinyin.split())] = str((item or {}).get("note") or "")
    _CACHE["homophones"] = out
    return out


def reset_cache() -> None:
    """测试/热更新用：清空全部缓存（含 naming_version）。"""
    _CACHE.clear()


def sources(kind: str) -> dict[str, str]:
    """候选里的 `source` 字段：bank 文件名 + 许可说明（前端展示/合规追溯）。"""
    kind = kind.upper()
    if kind == "P":
        return {
            "bank": f"{WEIGHTS_FILE}+{PERSON_NAMES_FILE}+{PERSON_FILE}",
            "license": "Apache-2.0 (weights/person_names, Chinese-Names-Corpus) / 本项目手写标注",
        }
    return {
        "bank": BANK_FILES[kind],
        "license": "MIT (random_chinese_fantasy_names 词根种子) + 本项目手补",
    }

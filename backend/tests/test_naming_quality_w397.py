# -*- coding: utf-8 -*-
"""W397 起名质量 v2：真实名字共现、同批多样性、长度范围、中文报错、公开字段清理。

W393 的内核测试管"能不能用"，这里管"起出来像不像人写的"：

- P 的给定名必须来自 `person_names.json` 里**真实出现过的组合**，不能是逐字拼出来的；
- 同一批里同一姓氏 ≤2、同一给定名 ≤ `_person_batch_cap`，且显式指定姓氏时不被上限卡死；
- 模板类同一批里同一词根/后缀受限量约束（count≤30 时不重复）；
- 相邻 part 直接拼接且首尾同字（空山+山→空山山、经+经→霜经经）不入候选；
- `GET /api/naming/kinds` 的 `length_range` 与 `LENGTH_RANGE` 一致；
- 长度越界、姓氏过长报中文可读文案（不出现 P/SECT 类别代码，机器错误码不变）；
- 公开 `tags` 只放 `tone:*`/`era:*`，内部备注（polyphone/used_name_avoided）不进 tags；
- `person_names.json` 的 sha256 同样 fail closed。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app.services.naming import (
    KINDS,
    NamingError,
    generate,
    kinds_info,
    banks,
    core,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 模板类（非 P）kind；两段式模板（词根+后缀）用它验证同批限量。
_TWO_PART_KINDS = ("SECT", "ORG", "BEAST", "PLACE", "ITEM", "TITLE", "WORK")


def _pool_sets() -> dict[tuple[str, str], set[str]]:
    """把 person_names 的池拍平成 `(era, 名长)` → 给定名集合（各性别取并集）。"""
    data = banks.person_names()
    merged: dict[tuple[str, str], set[str]] = {}
    for era, by_gender in data["pools"].items():
        for length in ("1", "2"):
            names: set[str] = set()
            for gender in by_gender:
                names.update(by_gender[gender].get(length) or {})
            merged[(era, length)] = names
    return merged


def _given_of(name: str, surname: str | None = None) -> str:
    """从候选名里剥出给定名（姓氏默认取首字，显式传入时按长度剥）。"""
    if surname:
        return name[len(surname):]
    return name[1:]


def _era_pool_of(era: str) -> set[str]:
    return {"古风": {"ancient"}, "现代": {"modern"}, "民国": {"modern"}, "": {"modern", "ancient"}}[era]


# ------------------------------------------------------------------ 真实名字共现


def test_person_names_come_from_real_corpus_combinations():
    """给定名必须是语料里真实出现过的组合（按年代分池），不能逐字独立拼。"""
    pools = _pool_sets()
    for era, era_keys in (("现代", {"modern"}), ("古风", {"ancient"}), ("", {"modern", "ancient"})):
        result = generate("P", 20, seed=722, era=era or None)
        assert len(result["candidates"]) == 20
        for cand in result["candidates"]:
            name = cand["name"]
            given = _given_of(name)
            assert len(given) in (1, 2), f"给定名长度异常：{name}"
            hit = any(given in pools[(key, str(len(given)))] for key in era_keys)
            assert hit, f"「{name}」的给定名「{given}」不在真实语料组合池里（era={era or '不限'}）"


def test_person_two_char_given_never_glued_from_single_chars():
    """两字给定名必须整条命中，不能是两个各自独立的字拼起来。"""
    pools = _pool_sets()
    result = generate("P", 20, seed=723, length=3, era="现代")
    for cand in result["candidates"]:
        given = cand["name"][1:]
        assert len(given) == 2
        assert given in pools[("modern", "2")], f"「{cand['name']}」不是真实双字名组合"


# ------------------------------------------------------------------ 同批多样性


def test_person_same_surname_within_two():
    result = generate("P", 20, seed=724)
    surnames = [c["name"][0] for c in result["candidates"]]
    assert len(set(surnames)) >= 10, f"20 个候选只用了 {len(set(surnames))} 个姓，太单调"
    for surname in set(surnames):
        assert surnames.count(surname) <= 2, f"「{surname}」在同批出现了 {surnames.count(surname)} 次"


def test_person_given_name_cap_matches_batch_cap():
    result = generate("P", 20, seed=725)
    cap = core._person_batch_cap(20)
    givens = [c["name"][1:] for c in result["candidates"]]
    for given in set(givens):
        assert givens.count(given) <= cap, f"给定名「{given}」重复 {givens.count(given)} 次（上限 {cap}）"


def test_explicit_surname_is_not_capped_by_batch_limit():
    """显式指定姓氏时不能套「同姓 ≤2/≤cap」：史×4 之后就被上限卡死报不足。"""
    result = generate("P", 20, seed=5, surname="史")
    assert len(result["candidates"]) == 20
    assert all(c["name"].startswith("史") for c in result["candidates"])


def _split_two_part(kind: str, name: str) -> tuple[str, str, str, str] | None:
    """把两段式模板名拆回 `(part1, 文本1, part2, 文本2)`；拆不动返回 None。"""
    parts = core.bank(kind)["parts"]
    keys = list(parts)
    if len(keys) != 2:
        return None
    first, second = keys
    for a in parts[first]["items"]:
        for b in parts[second]["items"]:
            if a["t"] + b["t"] == name:
                return first, a["t"], second, b["t"]
    return None


def test_template_roots_and_tails_limited_within_batch():
    """count=10 时同一批不出现同一词根/后缀（紫府×3、剑骨×4、霜岚×2、狼/虎 超量）。"""
    for kind in _TWO_PART_KINDS:
        result = generate(kind, 10, seed=726)
        assert len(result["candidates"]) == 10, f"{kind} 只出了 {len(result['candidates'])} 个"
        roots: list[str] = []
        tails: list[str] = []
        for cand in result["candidates"]:
            split = _split_two_part(kind, cand["name"])
            assert split, f"{kind}「{cand['name']}」不是词库里的词根+后缀组合"
            _p1, root, _p2, tail = split
            roots.append(root)
            tails.append(tail)
        assert len(set(roots)) == 10, f"{kind} 同批词根重复：{roots}"
        assert len(set(tails)) == 10, f"{kind} 同批后缀重复：{tails}"


def test_template_caps_scale_with_count():
    """限量口径：count≤30 时下限 1，count≥40 时放宽到 2（否则 SECT50 会卡在 49）。"""
    assert core._template_caps("SECT", 10) == {"head": 1, "tail": 1}
    assert core._template_caps("BEAST", 30) == {"attr": 1, "form": 2}
    assert core._template_caps("SECT", 50) == {"head": 2, "tail": 4}


def test_template_kinds_fill_counts():
    """count=10/20/30 都要凑满；凑不满必须抛 insufficient，不静默少给。"""
    for kind in ("SECT", "BEAST", "WORK", "ORG"):
        for count in (10, 20, 30):
            result = generate(kind, count, seed=727)
            names = [c["name"] for c in result["candidates"]]
            assert len(names) == count, f"{kind} count={count} 只出了 {len(names)}"
            assert len(set(names)) == count, f"{kind} count={count} 有重名"


def test_redundant_join_filtered():
    """相邻 part 首尾同字不入候选：空山+山、经+经 这类冗余拼接要挡掉。"""
    place_names = [c["name"] for c in generate("PLACE", 30, seed=728)["candidates"]]
    assert "空山山" not in place_names
    for name in place_names:
        split = _split_two_part("PLACE", name)
        assert split, f"PLACE「{name}」拆不回词根+后缀"
        _p1, root, _p2, tail = split
        assert root[-1] != tail[0], f"「{name}」存在冗余拼接（{root}+{tail}）"

    skill_names = [c["name"] for c in generate("SKILL", 30, seed=729)["candidates"]]
    assert "霜经经" not in skill_names

    assert core._redundant_join("{head}{form}", ({"t": "空山"}, {"t": "山"})) is True
    # 叠字 PET 模板是同一个 part 出现两次，不能被误杀
    assert core._redundant_join("{char}{char}", ({"t": "奶"},)) is False


# ------------------------------------------------------------------ 长度与报错


def test_kinds_info_exposes_length_range():
    items = kinds_info()
    by_kind = {i["kind"]: i for i in items}
    assert set(by_kind) == set(KINDS)
    for kind in KINDS:
        assert by_kind[kind]["length_range"] == list(core.LENGTH_RANGE[kind]), kind
    assert by_kind["P"]["length_range"] == [2, 3]


def test_length_out_of_range_message_is_chinese():
    with pytest.raises(NamingError) as excinfo:
        generate("P", 10, length=6)
    assert excinfo.value.code == "invalid_filter_value"
    message = str(excinfo.value)
    assert "人名" in message and "字数" in message
    assert "P" not in message and "SECT" not in message, f"报错泄漏了类别代码：{message}"


def test_surname_too_long_message_is_chinese():
    with pytest.raises(NamingError) as excinfo:
        generate("P", 10, surname="欧阳锋")
    assert excinfo.value.code == "invalid_surname"
    assert "姓氏" in str(excinfo.value)


def test_surname_with_two_chars_and_three_char_name_fits():
    """`length` 是整名长度：复姓（2 字）+ 单字名 = 3 字名，要能出。"""
    result = generate("P", 10, seed=730, surname="欧阳", length=3)
    assert len(result["candidates"]) == 10
    for cand in result["candidates"]:
        assert cand["name"].startswith("欧阳")
        assert len(cand["name"]) == 3


def test_two_char_surname_cannot_fill_two_char_name():
    """2 字姓 + 2 字整名放不下，报中文可读文案（不出现类别代码）。"""
    with pytest.raises(NamingError) as excinfo:
        generate("P", 10, surname="欧阳", length=2)
    message = str(excinfo.value)
    assert "姓氏" in message and "放不下" in message
    assert "P" not in message and "SECT" not in message


# ------------------------------------------------------------------ 公开字段清理


def test_public_tags_have_no_internal_notes():
    result = generate("P", 30, seed=731)
    for cand in result["candidates"]:
        tags = {t.split(":", 1)[0] for t in cand["tags"]}
        assert tags <= {"tone", "era"}, f"tags 混入内部备注：{cand['tags']}"
        assert "polyphone" not in cand["tags"]
        assert "used_name_avoided" not in cand["tags"]
        assert isinstance(cand.get("polyphone"), bool)


# ------------------------------------------------------------------ 数据 fail closed


def test_person_names_sha256_matches_file():
    actual = hashlib.sha256(
        (banks.RESOURCES_DIR / banks.PERSON_NAMES_FILE).read_bytes()
    ).hexdigest()
    assert actual == banks.PERSON_NAMES_SHA256, "person_names.json 变了但 banks.py 的 sha256 没同步"


def test_person_names_sha256_fail_closed(monkeypatch):
    real = banks.PERSON_NAMES_SHA256
    monkeypatch.setattr(banks, "PERSON_NAMES_SHA256", "0" * 64)
    banks.reset_cache()
    with pytest.raises(NamingError):
        banks.person_names()
    monkeypatch.setattr(banks, "PERSON_NAMES_SHA256", real)
    banks.reset_cache()


# ------------------------------------------------------------------ 可复现


_REPRO_SCRIPT = """
import json
from backend.app.services.naming import generate
out = {}
for kind, kwargs in (("P", {"era": "现代"}), ("SECT", {}), ("WORK", {})):
    r = generate(kind, 10, seed=20261220, **kwargs)
    out[kind] = {"seed": r["seed"], "version": r["naming_version"],
                 "names": [c["name"] for c in r["candidates"]],
                 "tags": [c["tags"] for c in r["candidates"]]}
print(json.dumps(out, ensure_ascii=False, sort_keys=True))
"""


def test_person_and_template_reproducible_across_hash_seed():
    outputs = []
    for hashseed in ("0", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": hashseed, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-c", _REPRO_SCRIPT],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=240,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        outputs.append(proc.stdout.strip())
    assert outputs[0] == outputs[1], "不同 PYTHONHASHSEED 下起名结果不一致（有非确定性来源）"

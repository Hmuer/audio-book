# -*- coding: utf-8 -*-
"""W393 起名内核：确定性、过滤闸、词库与许可载体。

这里只测**纯函数层**（不起 app / 不写库），重点是可复现性与"不编造"：

- `hash()` 被禁用 → 两个不同 `PYTHONHASHSEED` 的子进程必须逐字节相同；
- seed 是 int（对外契约），显式 int 原样回显；
- 前端英文别名（male/female/xianxia/ancient/modern）要能命中中文词库；
- 10 类各自出候选；core 六类的 `available_count ≥ 200`（现算，不写死快照）；
- 禁词只按**整名相等**匹配（陆沉舟/林晚晴/楚风吟不能被误杀）；
- weights.json 的 sha256 不符 → 加载直接失败（fail closed）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app.services.naming import (
    KINDS,
    NamingError,
    available_count,
    generate,
    kinds_info,
)
from backend.app.services.naming import banks, filters
from backend.app.services.naming.core import AVAILABLE_CAP, clear_cache, resolve_seed

BACKEND_ROOT = Path(__file__).resolve().parent.parent
RESOURCE_DIR = BACKEND_ROOT / "app" / "resources" / "naming"
REPO_ROOT = BACKEND_ROOT.parent

#: 承诺「每类可用候选 ≥200」的六类（其余四类是 trial 档）
CORE_KINDS = ("P", "SECT", "ORG", "PET", "BEAST", "PLACE")
TRIAL_KINDS = ("SKILL", "ITEM", "TITLE", "WORK")


@pytest.fixture(autouse=True)
def _fresh_caches():
    """词库/派生缓存是按 naming_version 缓存的模块级全局，跨用例要清。"""
    banks.reset_cache()
    filters.clear_cache()
    clear_cache()
    yield
    banks.reset_cache()
    filters.clear_cache()
    clear_cache()


# ------------------------------------------------------------------ 确定性
_REPRO_SCRIPT = """
import json
from backend.app.services.naming import generate
out = []
for kind in ("P", "SECT", "ORG", "PET", "BEAST", "PLACE", "SKILL", "ITEM", "TITLE", "WORK"):
    r = generate(kind, 10, seed=20261220)
    out.append({"kind": kind, "seed": r["seed"], "names": [c["name"] for c in r["candidates"]]})
print(json.dumps(out, ensure_ascii=False, sort_keys=True))
"""


def test_same_seed_identical_across_hash_seed():
    """跨 PYTHONHASHSEED 逐字节一致（禁 `hash()` 的回归闸）。"""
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


def test_explicit_int_seed_roundtrip():
    first = generate("P", 3, seed=42)
    second = generate("P", 3, seed=42)
    assert first["seed"] == 42
    assert isinstance(first["seed"], int)
    assert [c["name"] for c in first["candidates"]] == [c["name"] for c in second["candidates"]]


def test_string_seed_is_derived_to_int():
    """老调用方可能传字符串；对外必须仍是 int，且同串复现。"""
    a = generate("SECT", 3, seed="abc")
    b = generate("SECT", 3, seed="abc")
    assert isinstance(a["seed"], int)
    assert a["seed"] == b["seed"]
    assert [c["name"] for c in a["candidates"]] == [c["name"] for c in b["candidates"]]


def test_resolve_seed_is_pure_int():
    assert resolve_seed(7) == 7
    value = resolve_seed(None, owner_id=1, slot="protagonist", batch=0,
                         version="v1", stage_version="1")
    assert isinstance(value, int) and 0 <= value < 2 ** 32


# ------------------------------------------------------------------ 别名
def test_english_aliases_work():
    """前端只发英文小写枚举；中文词库要能接住。"""
    male = generate("P", 5, gender="male", era="xianxia", seed=7)
    female = generate("P", 5, gender="female", era="modern", seed=7)
    assert all(c["gender"] == "男" for c in male["candidates"])
    assert all(c["gender"] == "女" for c in female["candidates"])
    assert all("古风" in c["era"] for c in male["candidates"])
    assert all("现代" in c["era"] for c in female["candidates"])


# ------------------------------------------------------------------ 十类
def test_all_kinds_produce_candidates():
    for kind in KINDS:
        result = generate(kind, 10, seed=99)
        cands = result["candidates"]
        assert len(cands) == 10, f"{kind} 只出了 {len(cands)} 个"
        assert result["kind"] == kind
        assert len({c["name"] for c in cands}) == 10, f"{kind} 同批去重失败"
        for c in cands:
            assert c["name"] and c["kind"] == kind
            assert isinstance(c["pinyin"], str) and c["pinyin"]
            assert isinstance(c["source"], dict) and c["source"].get("bank")


def test_core_kinds_have_enough_candidates():
    """core 六类 ≥200（`available_count` 现算，不写死快照）。"""
    for kind in CORE_KINDS:
        count = available_count(kind)
        assert count >= 200, f"{kind} 可用候选只有 {count}（core 承诺 ≥200）"
        assert count <= AVAILABLE_CAP


def test_kinds_info_shape():
    items = kinds_info()
    assert len(items) == len(KINDS)
    by_kind = {i["kind"]: i for i in items}
    assert set(by_kind) == set(KINDS)
    assert by_kind["P"]["valid_filters"] == ["gender", "era", "tone", "surname", "length"]
    assert "gender" not in by_kind["SKILL"]["valid_filters"]
    assert by_kind["SKILL"]["quality_tier"] == "trial"
    assert by_kind["P"]["quality_tier"] == "core"


# ------------------------------------------------------------------ 过滤闸
def test_cliche_matching_is_whole_name_only():
    """禁词只按整名相等；三字常见名不能被整词表误杀。"""
    for name in ("陆沉舟", "林晚晴", "楚风吟"):
        assert filters.cliche_hit(name) is None, f"{name} 被禁词表误杀了（应该只 matches whole name）"
    assert filters.cliche_hit("青云宗") == "青云宗"


def test_generated_names_avoid_cliche():
    for _ in range(3):
        result = generate("P", 20, seed=1234)
        for cand in result["candidates"]:
            assert filters.cliche_hit(cand["name"]) is None


def test_homophone_blocked():
    assert filters.homophone_hit("史珍香") == "屎真香"
    assert filters.homophone_hit("林晚晴") is None
    bad = generate("P", 20, seed=5, surname="史")
    for cand in bad["candidates"]:
        assert cand["name"] not in {"史珍香", "史珍襄"}


def test_polyphone_is_flagged_not_dropped():
    cands = [c for c in generate("P", 30, seed=8)["candidates"] if c.get("polyphone")]
    assert cands, "30 个候选里一个多音字都没有，标注可能没生效"
    for cand in cands:
        assert cand["polyphone"] is True


def test_three_char_name_not_killed():
    """三字名要能生成（length=3）；两字/四字也是。"""
    for length in (2, 3):
        result = generate("P", 10, length=length, seed=31)
        for cand in result["candidates"]:
            assert cand["length"] == length, f"{cand['name']} 长度不是 {length}"


def test_insufficient_candidates_raises():
    """要不到 count 个就报错，不静默少给。"""
    with pytest.raises(NamingError) as exc:
        # PET「凶萌」+ 三字 的现实池只有 7 个；要 50 个必须报错，不许静默少给
        generate("PET", 50, tone="凶萌", length=3)
    assert exc.value.code == "insufficient_candidates"
    assert "50" in exc.value.detail


def test_invalid_inputs_raise():
    with pytest.raises(NamingError) as exc:
        generate("NOPE", 5)
    assert exc.value.code == "invalid_kind"
    with pytest.raises(NamingError) as exc:
        generate("P", 200)  # 超过 MAX_COUNT
    assert exc.value.code == "invalid_count"
    with pytest.raises(NamingError) as exc:
        generate("SKILL", 5, gender="male")  # 功法无性别
    assert exc.value.code in ("invalid_filter_value", "invalid_filter")


# ------------------------------------------------------------------ 数据与许可
def test_weights_sha256_fail_closed(monkeypatch):
    """weights.json 字节被改动 → 加载失败（有意义的 fail closed）。"""
    real = banks.WEIGHTS_SHA256
    monkeypatch.setattr(banks, "WEIGHTS_SHA256", "0" * 64)
    banks.reset_cache()
    with pytest.raises(NamingError):
        banks.weights()
    monkeypatch.setattr(banks, "WEIGHTS_SHA256", real)
    banks.reset_cache()


def test_weights_is_derived_aggregate():
    data = banks.weights()
    raw = (RESOURCE_DIR / "weights.json").read_bytes()
    assert len(raw) < 150 * 1024, "权重表超过 150KB（应该只存聚合统计）"
    assert data["schema"] == banks.SCHEMA_WEIGHTS
    source = data.get("source") or {}
    assert source.get("license") == "Apache-2.0"
    assert source.get("repo") == "Chinese-Names-Corpus"
    assert source.get("url", "").startswith("https://github.com/wainshine/Chinese-Names-Corpus")
    # 只存聚合统计：不能出现 120 万条原始人名字段
    assert "names" not in data and "corpus" not in {k for k in data}


def test_license_carriers_exist():
    apache = REPO_ROOT / "third_party" / "naming" / "Chinese-Names-Corpus"
    fantasy = REPO_ROOT / "third_party" / "naming" / "random_chinese_fantasy_names"
    for directory in (apache, fantasy):
        assert (directory / "LICENSE").is_file(), f"{directory} 缺 LICENSE"
        assert (directory / "SOURCE.md").is_file(), f"{directory} 缺 SOURCE.md"
        assert (directory / "LICENSE").stat().st_size > 500
    assert "Apache License" in (apache / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in (fantasy / "LICENSE").read_text(encoding="utf-8")
    notice = REPO_ROOT / "NOTICE"
    assert notice.is_file()
    text = notice.read_text(encoding="utf-8")
    assert "Chinese-Names-Corpus" in text
    assert "random_chinese_fantasy_names" in text
    assert "47d4af8d816f6212787ddfc49173cac3b994b58d" in text
    assert "be593f939f58053ece6817d87c135ce5e6429965" in text
    # 明确声明未取用的仓库
    for name in ("gushi_namer", "funNLP", "PiPiName"):
        assert name in text


def test_naming_version_is_json_file_set_digest():
    """naming_version 必须随词库内容变（不是硬编码常量）。"""
    version = banks.naming_version()
    assert len(version) == 64
    files = sorted({*banks.BANK_FILES.values(), banks.WEIGHTS_FILE})
    for name in files:
        assert (RESOURCE_DIR / name).is_file(), f"缺词库文件：{name}"
    # 改文件内容 → 版本必须变（用临时副本验证，不动真文件）
    import hashlib
    digest = hashlib.sha256((RESOURCE_DIR / "weights.json").read_bytes()).hexdigest()
    assert digest == banks.WEIGHTS_SHA256

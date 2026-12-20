#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建起名词库权重表 `backend/app/resources/naming/weights.json`（W393 P0）。

数据来源：Chinese-Names-Corpus（Apache-2.0）
    https://github.com/wainshine/Chinese-Names-Corpus
    固定 commit 见 `third_party/naming/Chinese-Names-Corpus/SOURCE.md`

只做离线聚合：把 120 万人名语料里的「姓频次 / 名用字频次」统计出来，语料原文不进仓库、
不进 SQLite。产物是本脚本唯一的输出，任何人可用同一 commit 复现同字节结果。

用法（离线、幂等）：
    git clone https://github.com/wainshine/Chinese-Names-Corpus /tmp/naming/Chinese-Names-Corpus
    git -C /tmp/naming/Chinese-Names-Corpus checkout 47d4af8d816f6212787ddfc49173cac3b994b58d
    /root/.novel-tts/.venv/bin/python backend/scripts/build_naming_weights.py \\
        --corpus-dir /tmp/naming/Chinese-Names-Corpus/Chinese_Names_Corpus

产物结构（schema `naming-weights/1`）：
    source        来源仓库 / commit / 取用日期 / 文件 / 许可 / 改动声明
    params        聚合门槛（常用字 >=5 次、名用字 >=2 次）
    counts        语料行数与性别分布（自证聚合口径）
    surnames      {姓: 频次}，来自仓库自带姓氏频率表
    given         {male/female/neutral: {字: 频次}}，剥姓后的名字用字统计
    common_chars  常用字集合（"常用规范汉字"的离线代理，见 report 偏离说明）

⚠ weights.json 的 sha256 被硬编码在 `app/services/naming/banks.py` 的 `WEIGHTS_SHA256`，
   改本文件内容必须同步改那里，否则加载 fail closed（刻意防静默篡改）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from collections import Counter
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "app" / "resources" / "naming" / "weights.json"
PERSON_JSON = REPO_ROOT / "app" / "resources" / "naming" / "person.json"

SOURCE = {
    "repo": "Chinese-Names-Corpus",
    "url": "https://github.com/wainshine/Chinese-Names-Corpus",
    "commit": "47d4af8d816f6212787ddfc49173cac3b994b58d",
    "license": "Apache-2.0",
    "notice": (
        "Derived from Chinese-Names-Corpus (Apache-2.0). 本文件只含聚合后的姓氏频次与"
        "名字用字频次，不含任何一条语料原文；算法见 backend/scripts/build_naming_weights.py。"
        "原始语料版权归其作者所有，本文件不主张自有产权。"
    ),
}

GENDER_CORPUS = "Chinese_Names_Corpus_Gender（120W）.txt"
FAMILY_XLSX = "Chinese_Family_Name（1k）.xlsx"

COMMON_MIN_FREQ = 5      # 名字用字 >=5 次才进 common_chars
GIVEN_MIN_FREQ = 5       # 名用字 >=5 次才进 given 权重表（与常用字同一口径，避免留下必被滤掉的字）
SURNAME_KEEP = 1200      # 姓氏表全留（仓库本身 1074 条）
SEXES = {"男": "male", "女": "female", "未知": "neutral"}


def _strip_tags(xml: str) -> str:
    return re.sub(r"<[^>]+>", "", xml)


def read_family_xlsx(path: Path) -> dict[str, int]:
    """读仓库自带《姓氏频率表》xlsx（纯 stdlib，不给后端加 openpyxl 依赖）。"""
    with zipfile.ZipFile(path) as z:
        shared = [
            _strip_tags(si)
            for si in re.findall(
                r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8"), re.S
            )
        ]
        sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")

    out: dict[str, int] = {}
    for row in re.findall(r"<row[^>]*>(.*?)</row>", sheet, re.S):
        cells: dict[str, str] = {}
        for col, is_str, val in re.findall(
            r'<c r="([A-Z]+)\d+"(?:[^>]*t="([^"]*)")?[^>]*>(?:<v>([^<]*)</v>)?', row
        ):
            if not val:
                continue
            cells[col] = shared[int(val)] if is_str == "s" else val
        name, freq = cells.get("A"), cells.get("B")
        if not name or name == "NameB":
            continue
        try:
            # 表里混有浮点频次（如 73.900000000000006），四舍五入成整数
            n = int(round(float(freq or 0)))
        except ValueError:
            continue
        if n > 0:
            out[name] = max(out.get(name, 0), n)
    return out


def read_gender_corpus(path: Path, surnames: set[str]):
    """流式读 120W 语料，剥姓后统计名用字频次。返 (总行数, 性别行数, 三性别字频)。"""
    total = 0
    sex_rows = {"male": 0, "female": 0, "neutral": 0}
    given = {k: Counter() for k in sex_rows}
    two = {s for s in surnames if len(s) >= 2}
    one = {s for s in surnames if len(s) == 1}

    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip().lstrip("\ufeff")
            if not line or "," not in line:
                continue
            name, _, sex = line.partition(",")
            name, sex = name.strip(), sex.strip()
            bucket = SEXES.get(sex)
            if not name or bucket is None:
                continue
            total += 1
            sex_rows[bucket] += 1
            # 最长前缀剥姓：先看两字复姓，再看单姓；剥不掉就整名当"名字"（少数外族名）
            rest = None
            if len(name) >= 3 and name[:2] in two:
                rest = name[2:]
            elif len(name) >= 2 and name[0] in one:
                rest = name[1:]
            elif len(name) >= 2:
                rest = name[1:]
            if rest:
                given[bucket].update(rest)
    return total, sex_rows, given


def build(corpus_dir: Path, taken_at: str | None = None) -> dict:
    corpus_path = corpus_dir / GENDER_CORPUS
    family_path = corpus_dir / FAMILY_XLSX
    for p in (corpus_path, family_path):
        if not p.exists():
            raise SystemExit(f"缺少源文件：{p}")

    surnames_raw = read_family_xlsx(family_path)
    surnames = dict(
        sorted(surnames_raw.items(), key=lambda kv: (-kv[1], kv[0]))[:SURNAME_KEEP]
    )
    total, sex_rows, given = read_gender_corpus(corpus_path, set(surnames_raw))

    supplement: list[str] = []
    if PERSON_JSON.exists():
        person = json.loads(PERSON_JSON.read_text(encoding="utf-8"))
        for chars in (person.get("supplement") or {}).values():
            supplement.extend(chars)
        supplement.extend((person.get("char_tags") or {}).keys())

    def _keep(counter: Counter, min_freq: int) -> dict[str, int]:
        return {
            ch: n
            for ch, n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
            if n >= min_freq and len(ch) == 1
        }

    given_out = {sex: _keep(given[sex], GIVEN_MIN_FREQ) for sex in ("male", "female", "neutral")}

    common: set[str] = set()
    for sex in ("male", "female", "neutral"):
        common.update(ch for ch, n in given[sex].items() if n >= COMMON_MIN_FREQ and len(ch) == 1)
    common.update(surnames_raw)
    common.update(ch for ch in supplement if len(ch) == 1)

    return {
        "schema": "naming-weights/1",
        "source": {**SOURCE, "files": [GENDER_CORPUS, FAMILY_XLSX],
                   "taken_at": taken_at or date.today().isoformat()},
        "params": {"common_min_freq": COMMON_MIN_FREQ, "given_min_freq": GIVEN_MIN_FREQ},
        "counts": {
            "corpus_rows": total,
            "male": sex_rows["male"],
            "female": sex_rows["female"],
            "unknown": sex_rows["neutral"],
            "surnames": len(surnames),
            "given_chars": {k: len(v) for k, v in given_out.items()},
        },
        "surnames": surnames,
        "given": given_out,
        "common_chars": sorted(common),
    }


def check_banks(payload: dict) -> int:
    """统计词库用字超出「人名常用字集」的条目数（**提示，不阻断**）。

    口径说明：六级过滤的 ①常用字闸只作用在**人名的用字池**上——语料自动派生是唯一
    会把生僻字带进入口的路径。其余 9 类的词根 100% 来自人工审定词库（人也只用手写字），
    因此不再对它们做字表闸；书名/妖兽名里的「破、残、烬」是刻意选词，不是语料噪声。
    """
    banks_dir = REPO_ROOT / "app" / "resources" / "naming"
    common = set(payload["common_chars"])
    total = 0
    for path in sorted(banks_dir.glob("*.json")):
        if path.name in ("weights.json", "homophones.json", "person.json"):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        outside = 0
        for part in (data.get("parts") or {}).values():
            for item in part.get("items") or []:
                if set(item.get("t") or "") - common:
                    outside += 1
        total += outside
        print(f"  · {path.name:14s} 词条 {sum(len(p.get('items') or []) for p in (data.get('parts') or {}).values()):>4d}"
              f"，非人名字表用字 {outside:>3d} 条（按口径放行）")
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="聚合 Chinese-Names-Corpus 为起名权重表")
    ap.add_argument("--corpus-dir", required=True, help="仓库 Chinese_Names_Corpus 目录")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出 weights.json")
    ap.add_argument("--taken-at", default=None, help="取用日期 YYYY-MM-DD（默认今天）")
    args = ap.parse_args(argv)

    payload = build(Path(args.corpus_dir), args.taken_at)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n"
    out = Path(args.out)
    out.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    c = payload["counts"]
    print(f"写出 {out}  {out.stat().st_size} bytes")
    print(f"语料 {c['corpus_rows']} 行 (男 {c['male']} / 女 {c['female']} / 未知 {c['unknown']})")
    print(f"姓氏 {c['surnames']} 个；名用字 {c['given_chars']}；常用字 {len(payload['common_chars'])} 个")
    print(f"sha256: {digest}")
    check_banks(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())

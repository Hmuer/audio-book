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
import math
import re
import sys
import zipfile
from collections import Counter
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "app" / "resources" / "naming" / "weights.json"
PERSON_NAMES_OUT = REPO_ROOT / "app" / "resources" / "naming" / "person_names.json"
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
ANCIENT_CORPUS = "Ancient_Names_Corpus（25W）.txt"
FAMILY_XLSX = "Chinese_Family_Name（1k）.xlsx"

COMMON_MIN_FREQ = 5      # 名字用字 >=5 次才进 common_chars
GIVEN_MIN_FREQ = 5       # 名用字 >=5 次才进 given 权重表（与常用字同一口径，避免留下必被滤掉的字）
SURNAME_KEEP = 1200      # 姓氏表全留（仓库本身 1074 条）
SEXES = {"男": "male", "女": "female", "未知": "neutral"}

# ---- person_names.json（W397：真实名字组合池）口径 ----
# 现代池：只留「用字全部是常用字 + 出现次数够」的真实组合；按 1 字 / 2 字名分池。
NAME_MIN_FREQ = 20
MODERN_KEEP = {"male": (300, 1200), "female": (260, 900), "neutral": (200, 400)}
# 古风池：Ancient_Names_Corpus 里剥姓后的 2 字名，按现代 1 字名的男女字频做性别推断。
ANCIENT_KEEP = {"male": 800, "female": 300, "neutral": 300}
ANCIENT_CHAR_KEEP = {"male": 250, "female": 120, "neutral": 200}
ANCIENT_CHAR_MIN_FREQ = 20   # 派生 1 字名：该字现代 1 字名频次下限（防「之/汝/弼」类只能当表字的字）
ANCIENT_FEMALE_CHAR_MIN_FREQ = 10
GENDER_THRESHOLD = 0.8
UNIVERSAL_CHARS = "青玄天云霄辰轩凡婉雪"
# 古风语料里大量「帝/后/妃/夫人/府君」等称谓，先按硬黑名单剔掉再分池。
ANCIENT_TITLE_CHARS = "帝后妃妾奴婢氏"
ANCIENT_TOKENS = (
    "夫人", "府君", "皇帝", "皇后", "太后", "公主", "郎君", "太君", "娘子",
    "上人", "秀才", "真人", "羽客", "仙客", "仙童", "不花", "娘娘", "王后", "帝君",
)
# 单字名池的黑名单（只作用于 **1 字名**，2 字名不受影响）：
# 称谓/表字字（公/叔/伯/仲/季/君/侯…）、虚词数词（也/或/其/二/三…）、
# 明显不像名字的字（生/想/阁/术/委/霸…）、以及剥姓残留的姓氏（李/陈/魏…）。
# 证据：W397 冒烟里出现过「黄公」「陈叔」「张曰」「陈名」「李好」「王普」这类。
GIVEN_CHAR_STOP = set(
    "公叔伯仲季君侯王帝后妃妾奴婢氏郎娘姑嫂翁叟祖曰名甫父母兄弟姊妹"
    "的了着地得和与或也及而乃其里前中后上下多少今"
    "生想阁术委霸二三四五九朋拉鸽丝引频好巴"
    "李陈魏严秦王田辛韦陶杨"
    "式期求于表"
)
# 女性池的用字倾向（手写集，报告中说明为启发式口径）；男性表字常用字则排除。
FEMALE_CHARS = (
    "花桂芳玉梅秀淑英兰珍珠琴香芬媛娥姬婉静慧惠敏真素宝瑶琳瑛瑾璧"
    "妹娇媚娆晓月霞丽红燕婷雪洁玲莉萍荣云"
)
MALE_COURTESY = "臣卿道德仁义礼智信忠孝敬恭让谦逊良弼辅佐相公伯仲叔季甫父君元亨利贞恒泰"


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


def _strip_surname(name: str, two: set[str], one: set[str]) -> tuple[str, str]:
    """剥姓（最长前缀，先复姓后单姓）；返回 (姓, 名)。剥不掉就按首字当姓。"""
    if len(name) >= 3 and name[:2] in two:
        return name[:2], name[2:]
    if len(name) >= 2 and name[0] in one:
        return name[0], name[1:]
    if len(name) >= 2:
        return name[0], name[1:]
    return name, ""


def read_ancient_corpus(path: Path, surnames: set[str]) -> Counter:
    """读 Ancient_Names_Corpus，剥姓后返回 2 字名计数（只统计「姓+2 字」的真实组合）。"""
    two = {s for s in surnames if len(s) >= 2}
    one = {s for s in surnames if len(s) == 1}
    counter: Counter = Counter()
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            name = line.strip().lstrip("\ufeff")
            if not name or "," in name or name.startswith("By@"):
                continue
            if re.match(r"\d{4}\.\d{1,2}\.\d{1,2}", name):  # 语料头部日期行
                continue
            _, given = _strip_surname(name, two, one)
            if len(given) == 2:
                counter[given] += 1
    return counter


def _gender_score(given: str, single: dict[str, Counter]) -> float:
    """古风名性别推断：两字在**现代 1 字名**里的男女频次对数比，取平均。

    加 5 平滑避免「只在一侧出现」时比值爆炸；阈值 ±0.8 的实测分布见报告。
    """
    out = 0.0
    for ch in given:
        m = single["male"].get(ch, 0)
        f = single["female"].get(ch, 0)
        out += math.log((m + 5) / (f + 5))
    return out / max(len(given), 1)


def build_person_names(
    corpus_dir: Path,
    surnames: set[str],
    common: set[str],
    given_counts: dict[str, Counter],
    ancient_path: Path | None,
    taken_at: str | None = None,
) -> dict:
    """聚合出「真实名字组合池」person_names.json（schema naming-person-names/1）。"""
    one = {s for s in surnames if len(s) == 1}
    two = {s for s in surnames if len(s) >= 2}
    universal = set(UNIVERSAL_CHARS)
    title = set(ANCIENT_TITLE_CHARS)
    single = {sex: Counter({ch: n for ch, n in given_counts[sex].items() if len(ch) == 1})
              for sex in ("male", "female", "neutral")}

    def _keep_char(ch: str) -> bool:
        return ch in common and ch not in universal

    def _top(counter: Counter, keep: int, min_freq: int, single_char: bool = True) -> dict[str, int]:
        def _ok(key: str) -> bool:
            return _keep_char(key) if single_char else all(_keep_char(ch) for ch in key)

        return {
            name: n
            for name, n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
            if n >= min_freq and _ok(name)
        }  # 保持频次降序（同频按码位），json 里顺序即权重排序

    # ---- 现代池：剥姓后的 1 字 / 2 字真实名
    modern_raw = {sex: Counter() for sex in ("male", "female", "neutral")}
    modern_total = Counter()
    with (corpus_dir / GENDER_CORPUS).open("r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip().lstrip("\ufeff")
            if not line or "," not in line:
                continue
            name, _, sex = line.partition(",")
            name, sex = name.strip(), sex.strip()
            bucket = SEXES.get(sex)
            if not name or bucket is None:
                continue
            modern_total[bucket] += 1
            _, given = _strip_surname(name, two, one)
            if len(given) in (1, 2):
                modern_raw[bucket][given] += 1

    modern_pools: dict[str, dict[str, dict[str, int]]] = {}
    for sex, (keep1, keep2) in MODERN_KEEP.items():
        raw = modern_raw[sex]
        # 单字名里有一类噪声：语料里「姓+名」被剥错时把姓当成了名（黄/谭/胡/那…）。
        # 规则：该字本身是语料姓氏、且单字名频次 <100 → 不入池（林/宁 这类高频真名不受影响）。
        c1 = Counter({
            k: v for k, v in raw.items()
            if len(k) == 1 and k not in GIVEN_CHAR_STOP and not (k in surnames and v < 100)
        })
        c2 = Counter()
        for name, n in raw.items():
            if len(name) == 2 and all(_keep_char(ch) for ch in name):
                c2[name] += n
        modern_pools[sex] = {
            "1": dict(list(_top(c1, keep1, NAME_MIN_FREQ).items())[:keep1]),
            "2": dict(list(_top(c2, keep2, NAME_MIN_FREQ, single_char=False).items())[:keep2]),
        }

    # ---- 古风池：Ancient_Names_Corpus 的 2 字名，按性别推断分池
    ancient_raw: Counter = read_ancient_corpus(ancient_path, surnames) if ancient_path else Counter()
    ancient_valid: Counter = Counter()
    for name, n in ancient_raw.items():
        if not all(_keep_char(ch) for ch in name):
            continue
        if any(ch in title for ch in name):
            continue
        if any(tok in name for tok in ANCIENT_TOKENS):
            continue
        ancient_valid[name] = n

    ancient_pools: dict[str, dict[str, dict[str, int]]] = {"male": {}, "female": {}, "neutral": {}}
    scored: list[tuple[float, str, int]] = [
        (_gender_score(name, single), name, n) for name, n in ancient_valid.items()
    ]
    for sex in ("male", "female", "neutral"):
        picked: Counter = Counter()
        for g, name, n in scored:
            if sex == "male" and g > GENDER_THRESHOLD:
                picked[name] = n
            elif sex == "female" and g < -GENDER_THRESHOLD:
                if any(ch in FEMALE_CHARS for ch in name) and not any(ch in MALE_COURTESY for ch in name):
                    picked[name] = n
            elif sex == "neutral" and -GENDER_THRESHOLD <= g <= GENDER_THRESHOLD:
                picked[name] = n
        keep = ANCIENT_KEEP[sex]
        ancient_pools[sex]["2"] = dict(
            list(_top(picked, keep, 1, single_char=False).items())[:keep]
        )
        # 1 字名：由**本池全部** 2 字名（不只是裁剪后的 top）的字频累加派生；古风语料里的
        # 1 字名噪声太大（含 丑/哈/拉/客/姐 等），不能直取。再要求该字在现代确实被用作
        # 1 字名，避免「之/汝/弼」这类只能当表字的字。
        char_w: Counter = Counter()
        for name, n in picked.items():
            for ch in name:
                char_w[ch] += n
        for ch in GIVEN_CHAR_STOP:
            char_w.pop(ch, None)
        if sex == "female":
            ok = {ch: n for ch, n in char_w.items()
                  if ch in FEMALE_CHARS and ch not in MALE_COURTESY and ch not in title
                  and single["female"].get(ch, 0) >= ANCIENT_FEMALE_CHAR_MIN_FREQ}
        else:
            sex_key = "male" if sex == "male" else None
            ok = {}
            for ch, n in char_w.items():
                if ch in title:
                    continue
                if sex_key:
                    if single[sex_key].get(ch, 0) >= ANCIENT_CHAR_MIN_FREQ:
                        ok[ch] = n
                else:
                    if max(single["male"].get(ch, 0), single["female"].get(ch, 0)) >= ANCIENT_CHAR_MIN_FREQ:
                        ok[ch] = n
        cap = ANCIENT_CHAR_KEEP[sex]
        ancient_pools[sex]["1"] = dict(list(_top(Counter(ok), cap, 1).items())[:cap])

    return {
        "schema": "naming-person-names/1",
        "source": {
            **SOURCE,
            "files": [GENDER_CORPUS, ANCIENT_CORPUS, FAMILY_XLSX],
            "taken_at": taken_at or date.today().isoformat(),
            "notice": (
                "Derived from Chinese-Names-Corpus (Apache-2.0)。本文件只含「真实名字组合 + 聚合频次」，"
                "不含任何一条语料原文与注释；古风池由 Ancient_Names_Corpus 剥姓聚合、性别按现代 1 字名"
                "字频推断（启发式，口径见 backend/scripts/build_naming_weights.py 与 verify/naming-v2/report.md）。"
            ),
        },
        "params": {
            "name_min_freq": NAME_MIN_FREQ,
            "modern_keep": {k: {"1": v[0], "2": v[1]} for k, v in MODERN_KEEP.items()},
            "ancient_keep": ANCIENT_KEEP,
            "ancient_char_keep": ANCIENT_CHAR_KEEP,
            "ancient_char_min_freq": ANCIENT_CHAR_MIN_FREQ,
            "ancient_female_char_min_freq": ANCIENT_FEMALE_CHAR_MIN_FREQ,
            "gender_threshold": GENDER_THRESHOLD,
            "universal_chars": UNIVERSAL_CHARS,
            "ancient_title_chars": ANCIENT_TITLE_CHARS,
            "ancient_tokens": list(ANCIENT_TOKENS),
            "given_char_stop": sorted(GIVEN_CHAR_STOP),
            "female_chars": FEMALE_CHARS,
            "male_courtesy": MALE_COURTESY,
        },
        "counts": {
            "modern_rows": {k: modern_total.get(k, 0) for k in ("male", "female", "neutral")},
            "modern_pool_chars": {sex: {k: len(v) for k, v in pools.items()}
                                  for sex, pools in modern_pools.items()},
            "ancient_rows": len(ancient_raw),
            "ancient_valid": len(ancient_valid),
            "ancient_pools": {sex: {k: len(v) for k, v in pools.items()}
                              for sex, pools in ancient_pools.items()},
        },
        "pools": {"modern": modern_pools, "ancient": ancient_pools},
    }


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
    ap.add_argument("--names-out", default=str(PERSON_NAMES_OUT), help="输出 person_names.json")
    ap.add_argument("--taken-at", default=None, help="取用日期 YYYY-MM-DD（默认今天）")
    args = ap.parse_args(argv)

    corpus_dir = Path(args.corpus_dir)
    payload = build(corpus_dir, args.taken_at)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n"
    out = Path(args.out)
    out.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    c = payload["counts"]
    print(f"写出 {out}  {out.stat().st_size} bytes")
    print(f"语料 {c['corpus_rows']} 行 (男 {c['male']} / 女 {c['female']} / 未知 {c['unknown']})")
    print(f"姓氏 {c['surnames']} 个；名用字 {c['given_chars']}；常用字 {len(payload['common_chars'])} 个")
    print(f"sha256: {digest}")

    ancient_path = corpus_dir / ANCIENT_CORPUS
    if not ancient_path.exists():
        raise SystemExit(f"缺少源文件：{ancient_path}")
    # person_names 用**未裁剪**的性别字频做推断（weights.json 那份已按 >=5 过滤）
    _, _, raw_given = read_gender_corpus(corpus_dir / GENDER_CORPUS, set(payload["surnames"]))
    names = build_person_names(
        corpus_dir,
        set(payload["surnames"]),
        set(payload["common_chars"]),
        raw_given,
        ancient_path,
        args.taken_at,
    )
    names_text = json.dumps(names, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n"
    names_out = Path(args.names_out)
    names_out.write_text(names_text, encoding="utf-8")
    names_digest = hashlib.sha256(names_text.encode("utf-8")).hexdigest()
    nc = names["counts"]
    print(f"写出 {names_out}  {names_out.stat().st_size} bytes")
    print(f"现代池 {nc['modern_pool_chars']}")
    print(f"古风有效 2 字名 {nc['ancient_valid']}（原始 {nc['ancient_rows']}）；池 {nc['ancient_pools']}")
    print(f"person_names sha256: {names_digest}")
    check_banks(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())

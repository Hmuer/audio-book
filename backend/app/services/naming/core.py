# -*- coding: utf-8 -*-
"""确定性起名内核（W393 P0）。

设计要点：

- **零 LLM、零网络**：候选全部由词库枚举/抽样得到，打分是固定公式。
- **确定性**：禁 `hash()`；seed 走 sha256；同一 seed + 同一词库 → 逐字节相同的候选列表。
  `PYTHONHASHSEED` 变化不影响结果（用过的地方只有排序键与 sha256）。
- **显式 seed 不掺 `naming_version`**：项目可以记住一个 seed 长期复用；词库升级后
  "同一个 seed 起出一组新名字"是可接受的行为，但**同词库同 seed 必须完全相同**。
  派生 seed（`owner_id|slot|batch|naming_version|stage_version`）里带版本，是为了让
  "同一个槽位重新生成"在不同词库版本下自然换一批，而不是复读上一次。
- **质量与多样性**：人名先按真实名字组合加权抽样出一个候选池，再用 seed 驱动的加权
  无放回抽样 + 同批同姓/同名上限（10→2、20→4…）取 `count` 个；模板类按 score 取
  top-K 后同样加权抽样，并在枚举阶段对同一词根/后缀按 `ceil(count/条目数)` 限量。
  既保证不给出明显差名，又不会每次都给同样三个"最优解"。
"""

from __future__ import annotations

import hashlib
import itertools
import random
import string
from typing import Any, Iterable

from .banks import bank, naming_version, person, person_names, sources, weights
from .errors import NamingError
from .filters import (
    UNIVERSAL_SET,
    cliche_hit,
    homophone_hit,
    is_discouraged_surname,
    is_polyphone,
    is_used_name,
    normalize_name,
    ordered_surnames,
    pinyin_info,
    surname_rank,
)
from .kinds import (
    ERROR_COUNT_RANGE,
    ERROR_INSUFFICIENT,
    ERROR_INVALID_KIND,
    ERROR_INVALID_VALUE,
    ERROR_SURNAME,
    ERA_OPTIONS,
    GENDER_OPTIONS,
    KINDS,
    LABELS,
    LENGTH_RANGE,
    filter_options,
    filters_for,
    normalize_era,
    normalize_gender,
    normalize_kind,
    tier_for,
    tone_vocab,
)

MAX_COUNT = 50
MIN_COUNT = 1
AVAILABLE_CAP = 20000          # available_count 的上界（组合空间可能远大于此）
P_ATTEMPTS = 6000              # 人名抽样最大尝试次数
_SELECT_RATIO = 6               # top-K = max(count*6, 60)
_SEED_MODULUS = 2 ** 32          # 对外 seed 是 32 位整数，JS Number 可无损表示

_cache: dict[str, Any] = {"version": None, "data": {}}


def _data() -> dict:
    version = naming_version()
    if _cache["version"] != version:
        _cache["version"] = version
        _cache["data"] = {}
    return _cache["data"]


def clear_cache() -> None:
    _cache["version"] = None
    _cache["data"] = {}


# ---------------------------------------------------------------- seed
def _digest(*parts: object) -> int:
    text = "\x1f".join("" if p is None else str(p) for p in parts)
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16)


def resolve_seed(
    explicit: object = None,
    *,
    owner_id: int | str | None = None,
    slot: str | None = None,
    batch: int = 0,
    version: str | None = None,
    stage_version: str | None = "1",
) -> int:
    """返回 32 位整数 seed（前端合同 `seed: number`，可直接回填再生成）。

    - 显式整数 seed 原样返回（用户能看到、能记住、能复用）；
    - 显式字符串 seed 走 sha256 派生（仍完全确定）；
    - 无显式 seed 时由 `owner_id|slot|batch|naming_version|stage_version` 派生
      （带 naming_version，换词库版本自然换一批，而不是复读）。
    """
    if isinstance(explicit, bool):
        explicit = int(explicit)
    if isinstance(explicit, int):
        return abs(explicit) % _SEED_MODULUS
    if explicit is not None and str(explicit).strip() != "":
        return _digest("explicit", str(explicit).strip()) % _SEED_MODULUS
    return _digest(
        "derived",
        owner_id,
        slot,
        batch,
        version if version is not None else naming_version(),
        stage_version,
    ) % _SEED_MODULUS


# ---------------------------------------------------------------- 参数校验
def _validate(kind: str, count: int, gender, era, tone, surname, length):
    kind = normalize_kind(kind)
    gender = normalize_gender(gender)
    era = normalize_era(era)
    label = LABELS.get(kind, str(kind))
    if kind not in KINDS:
        raise NamingError(ERROR_INVALID_KIND, f"未知 kind：{kind}")
    if not isinstance(count, int) or isinstance(count, bool) or not (MIN_COUNT <= count <= MAX_COUNT):
        raise NamingError(ERROR_COUNT_RANGE, f"count 必须是 {MIN_COUNT}–{MAX_COUNT} 的整数")
    keys = filters_for(kind)
    if gender is not None:
        if "gender" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{label}不支持筛选性别")
        if gender not in GENDER_OPTIONS:
            raise NamingError(ERROR_INVALID_VALUE, f"gender 只能是 {'/'.join(GENDER_OPTIONS)}")
    if era is not None:
        if "era" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{label}不支持筛选年代")
        if era not in ERA_OPTIONS:
            raise NamingError(ERROR_INVALID_VALUE, f"era 只能是 {'/'.join(ERA_OPTIONS)}")
    if tone is not None:
        if "tone" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{label}不支持筛选气质")
        if tone not in tone_vocab(kind):
            raise NamingError(ERROR_INVALID_VALUE, f"{label}的气质只能取 {'/'.join(tone_vocab(kind))}")
    if surname is not None:
        if "surname" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{label}不支持指定姓氏")
        surname = str(surname).strip()
        if not (1 <= len(surname) <= 2) or not all(_is_han(ch) for ch in surname):
            raise NamingError(ERROR_SURNAME, "姓氏必须是 1–2 个汉字")
    lo, hi = LENGTH_RANGE[kind]
    if length is not None:
        if not isinstance(length, int) or isinstance(length, bool) or not (lo <= length <= hi):
            raise NamingError(ERROR_INVALID_VALUE, f"{label}的字数只能是 {lo}–{hi} 字")
    if surname and length is not None and length < len(surname) + 1:
        raise NamingError(ERROR_INVALID_VALUE, f"姓氏「{surname}」放不下 {length} 字的名字")
    return kind, surname, gender, era


def _is_han(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


# ---------------------------------------------------------------- 人名
#: 词库年代 → person_names 池名。民国沿用现代池，但对外标签仍写「民国」。
_ERA_POOL = {"古风": "ancient", "现代": "modern", "民国": "modern"}

#: 性别 → (person_names 池名, 抽样权重, 对外标签)。中性字池按 0.6/0.8 混入。
_SEX_POOLS = {
    "男": (("male", 1.0, "男"), ("neutral", 0.6, "中性")),
    "女": (("female", 1.0, "女"), ("neutral", 0.6, "中性")),
    None: (("male", 1.0, "男"), ("female", 1.0, "女"), ("neutral", 0.8, "中性")),
}


def _percent_score(idx: int, total: int) -> float:
    """分位分：头部 10%（俗套高频名）降到 75–100，尾部 10%（低频噪声）降到 60–100，中段满分。"""
    p = idx / max(total - 1, 1)
    if p < 0.10:
        return 100.0 - 25.0 * (1.0 - p / 0.10)
    if p > 0.90:
        return 100.0 - 40.0 * ((p - 0.90) / 0.10)
    return 100.0


def _person_name_pools(gender: str | None, era: str | None) -> dict[int, list[dict]]:
    """真实名字组合池：1 字名 / 2 字名分开，条目是语料里**整条出现过的名字**。

    抽样权重 = `freq**0.5` × 性别权重 × 年代权重：`freq**0.5` 压掉「明明/志强」这类
    高频俗套的头部优势，同时保住真实共现；两字名不再逐字独立拼。
    """
    key = f"person_pools:{gender}:{era}"
    data = _data()
    if key in data:
        return data[key]

    pn = person_names()
    pdata = person()
    ctags: dict[str, list[str]] = pdata.get("char_tags") or {}
    sexes = _SEX_POOLS[gender]
    if era:
        era_pools = ((_ERA_POOL[era], era, 1.0),)
    else:
        era_pools = (("modern", "现代", 1.0), ("ancient", "古风", 1.0))

    merged: dict[int, dict[str, dict]] = {1: {}, 2: {}}
    for sex, mult, label in sexes:
        for pool_name, era_label, emult in era_pools:
            sex_pool = pn["pools"][pool_name][sex]
            for length_key in ("1", "2"):
                entries = list(sex_pool[length_key].items())
                for idx, (given, freq) in enumerate(entries):
                    weight = (float(freq) ** 0.5) * mult * emult
                    cur = merged[int(length_key)].get(given)
                    if cur is None or weight > cur["w"]:
                        merged[int(length_key)][given] = {
                            "given": given,
                            "w": weight,
                            "freq": int(freq),
                            "score": _percent_score(idx, len(entries)),
                            "gender": label,
                            "era": era_label,
                            "tags": [tag for ch in given for tag in ctags.get(ch, [])],
                        }
    pools = {
        n: sorted(items.values(), key=lambda it: (-it["score"], -it["w"], it["given"]))
        for n, items in merged.items()
    }
    data[key] = pools
    return pools


#: 语料里的姓氏表有 1074 条，尾部大量 freq=5 的条目其实是分词噪声（蕾/京/藤/飞/首/鸥…），
#: 直接拿来随机会起出「蕾晨光」这种半假名。随机路径只取 freq>=30 的姓（267 条，够 count=50
#: 用 cap=3 凑满），复姓在语料里几乎全是 freq=5，用白名单补回（否则随机永远起不出 慕容/上官）。
SURNAME_MIN_FREQ = 30
COMPOUND_SURNAMES: tuple[str, ...] = (
    "欧阳", "上官", "司马", "诸葛", "慕容", "东方", "南宫", "西门", "皇甫", "令狐",
    "夏侯", "公孙", "宇文", "司徒", "司空", "尉迟", "独孤", "轩辕", "端木", "百里",
    "濮阳", "长孙", "赫连", "澹台", "闻人", "呼延", "钟离", "闾丘", "南门", "第五",
)


def _surname_pool() -> list[str]:
    data = _data()
    if "surnames" not in data:
        table = weights()["surnames"]
        data["surnames"] = [
            name
            for name in ordered_surnames()
            if table.get(name, 0) >= SURNAME_MIN_FREQ or name in COMPOUND_SURNAMES
        ]
    return data["surnames"]


def _surname_weights(surnames: Iterable[str]) -> list[float]:
    # 常见姓略占优，但长尾也要起得出来：权重 ∝ 1/(rank+10)
    return [1.0 / (surname_rank(s) + 10) for s in surnames]


def _person_candidate(surname: str, item: dict, *, gender_label: str, era_label: str, tone) -> dict:
    given = item["given"]
    name = surname + given
    tags_all = [t for t in item["tags"] if t.startswith(("tone:", "era:"))]
    if era_label and f"era:{era_label}" not in tags_all:
        tags_all.append(f"era:{era_label}")
    tags = sorted(set(tags_all))
    tones = sorted({t.split(":", 1)[1] for t in tags if t.startswith("tone:")})

    char_score = item["score"]
    rank = surname_rank(surname)
    if rank == 0:
        surname_score = 58.0          # 生僻姓：能用但不优先
    else:
        surname_score = 100.0 - 40.0 * min(rank, 1000) / 1000.0
    # 名字组合与姓氏各占一半：避免"姓极常见 + 名极普通"被抬到 100 分，也让长尾姓能被起出来
    score = 0.5 * char_score + 0.5 * surname_score
    if is_discouraged_surname(surname):
        score -= 15.0
    notes: list[str] = []
    if tone:
        if tone in tones:
            score += 18.0
        else:
            notes.append("tone_mismatch")
    if era_label:
        score += 14.0                  # 池已按年代硬筛，这里只做统一加权
    if any(is_polyphone(ch) for ch in given):
        score -= 8.0
        notes.append("polyphone")
    score = max(0.0, score)
    return {
        "name": name,
        "kind": "P",
        "gender": gender_label,
        "era": era_label,
        "tone": tones,
        "tags": tags,
        "_score": score,
        "_rank": rank,
        "_notes": notes,
        "_given": given,
        "_freq": item["freq"],
        "_surname": surname,
    }


def _person_batch_cap(count: int) -> int:
    """同批「同一个给定名」的上限：10→2、20→4、30→6、50→10。

    给定名池比姓氏池小得多（古风 1 字名只有几十个），所以按 count 放宽；姓氏池有 1000+
    条，单独用更紧的 `_person_surname_cap`，避免 50 个候选里出现「王×6」。
    """
    return max(2, (count + 4) // 5)


def _person_surname_cap(count: int) -> int:
    """同批「同一个姓」的上限：10/20/30→2、50→3（姓氏池 1074 条，收得很紧也很容易凑满）。"""
    return 3 if count >= 40 else 2


def _select_with_caps(rng: random.Random, items: list[dict], k: int, *,
                      surname_cap: int, given_cap: int) -> list[dict]:
    """质量优先 + seed 定多样性 + 硬性同批限量（姓 ≤surname_cap、给定名 ≤given_cap）。

    用户显式指定姓氏时 `surname_cap` 要放成 count：否则固定姓会被上限卡死（史×4 后就再
    也选不出来），而「同批同姓 ≤2」本来就只是默认给随机姓氏用的多样性约束。

    取 top-N（N 放大到 `max(k*10, 200)`，给限量留足余量），按 `1/(rank+1)` 权重无放回抽样；
    抽样权重再乘 `1/(1+2*已用姓次数+2*已用名次数)`，让同批姓氏/名字自然散开。
    """
    ordered = sorted(items, key=lambda c: (-c["_score"], c["name"]))
    top = ordered[: min(len(ordered), max(k * 10, 200))]
    pool = list(top)
    picked: list[dict] = []
    surname_used: dict[str, int] = {}
    given_used: dict[str, int] = {}
    while pool and len(picked) < k:
        base = [1.0 / (idx + 1) for idx in range(len(pool))]
        weights = [
            base[idx]
            / (1.0 + 2.0 * surname_used.get(c["_surname"], 0) + 2.0 * given_used.get(c["_given"], 0))
            for idx, c in enumerate(pool)
        ]
        total = sum(weights)
        pick = rng.random() * total
        acc = 0.0
        chosen = len(pool) - 1
        for idx, weight in enumerate(weights):
            acc += weight
            if pick <= acc:
                chosen = idx
                break
        cand = pool[chosen]
        pool.pop(chosen)
        if surname_used.get(cand["_surname"], 0) >= surname_cap:
            continue
        if given_used.get(cand["_given"], 0) >= given_cap:
            continue
        surname_used[cand["_surname"]] = surname_used.get(cand["_surname"], 0) + 1
        given_used[cand["_given"]] = given_used.get(cand["_given"], 0) + 1
        picked.append(cand)
    if len(picked) < k:
        raise NamingError(
            ERROR_INSUFFICIENT,
            f"可用候选不足（要 {k} 个，受同批同姓/同名上限约束只能凑出 {len(picked)} 个）",
        )
    return sorted(picked, key=lambda c: (-c["_score"], c["name"]))


def _generate_person(rng: random.Random, count: int, *, gender, era, tone, surname, length,
                     exclude: frozenset[str], used: frozenset[str]) -> list[dict]:
    pools = _person_name_pools(gender, era)
    surnames = _surname_pool()
    if surname:
        surname_options, surname_weights = [surname], [1.0]
    else:
        surname_options = surnames
        surname_weights = _surname_weights(surnames)

    need = max(count * _SELECT_RATIO, 60)
    found: list[dict] = []
    seen: set[str] = set()
    attempts = 0
    while len(found) < need and attempts < P_ATTEMPTS:
        attempts += 1
        surname_choice = rng.choices(surname_options, weights=surname_weights, k=1)[0]
        name_length = length or rng.choice((2, 2, 3, 3))
        given_len = name_length - len(surname_choice)
        if given_len not in (1, 2):
            continue
        items = pools[given_len]
        if not items:
            continue
        item = rng.choices(items, weights=[it["w"] for it in items], k=1)[0]
        name = surname_choice + item["given"]
        norm = normalize_name(name)
        if norm in seen or norm in exclude:
            continue
        if cliche_hit(name) or homophone_hit(name):
            continue
        cand = _person_candidate(
            surname_choice, item,
            gender_label=gender or item["gender"],
            era_label=era or item["era"],
            tone=tone,
        )
        if used and is_used_name(name, used):
            cand["_score"] = max(0.0, cand["_score"] - 25.0)
            cand["_notes"].append("used_name_avoided")
        seen.add(norm)
        found.append(cand)
    if len(found) < count:
        raise NamingError(
            ERROR_INSUFFICIENT,
            f"可用候选不足（要 {count} 个，只凑出 {len(found)} 个，尝试 {attempts} 次）",
        )
    cap = _person_batch_cap(count)
    return _select_with_caps(
        rng, found, count,
        surname_cap=count if surname else _person_surname_cap(count),
        given_cap=cap,
    )


# ---------------------------------------------------------------- 模板类 kind
def _template_names(kind: str) -> list[tuple[str, tuple[str, ...], tuple[dict, ...]]]:
    """枚举模板组合：按词库文件里的顺序，结果完全确定。"""
    key = f"enum:{kind}"
    data = _data()
    if key in data:
        return data[key]
    bank_data = bank(kind)
    parts = bank_data["parts"]
    out: list[tuple[str, tuple[str, ...], tuple[dict, ...]]] = []
    for template in bank_data["templates"]:
        part_names = _template_parts(template)
        for combo in itertools.product(*(parts[p]["items"] for p in part_names)):
            if _redundant_join(template, combo):
                continue
            out.append((template, tuple(part_names), tuple(combo)))
    data[key] = out
    return out


#: 模板里相邻两个 part 直接拼接时的字面片段缓存（`{mod}{noun}{tail}` → 空串）。
_JOIN_SEPS: dict[str, list[tuple[str, str]]] = {}


def _join_seps(template: str) -> list[tuple[str, str]]:
    """按模板出现顺序拆出 `(字段名, 该字段之后紧跟的字面串)`。"""
    cached = _JOIN_SEPS.get(template)
    if cached is None:
        cached = [
            (field, literal)
            for literal, field, _spec, _conv in string.Formatter().parse(template)
            if field
        ]
        _JOIN_SEPS[template] = cached
    return cached


def _redundant_join(template: str, combo: tuple[dict, ...]) -> bool:
    """相邻 part 直接拼接且**首尾同字**时判为冗余（空山+山→空山山、经+经→霜经经）。

    `{char}{char}` 这类叠字模板是同一个 part 出现两次（`_template_parts` 已去重），
    这里只在两个**不同** part 之间判定，所以「咕咕/啾啾」不会被误杀。
    """
    occ = _join_seps(template)
    order: list[str] = []
    for field, _literal in occ:
        if field not in order:
            order.append(field)
    by_field = {name: item for name, item in zip(order, combo)}
    for idx in range(len(occ) - 1):
        cur_field, literal = occ[idx]
        nxt_field = occ[idx + 1][0]
        if literal:
            continue
        if cur_field == nxt_field:
            continue
        cur_text = by_field[cur_field]["t"]
        nxt_text = by_field[nxt_field]["t"]
        if cur_text and nxt_text and cur_text[-1] == nxt_text[0]:
            return True
    return False


def _template_parts(template: str) -> list[str]:
    """模板里的占位符名，按出现顺序、去重（`{char}{char}` 视为同一个 part）。"""
    seen: list[str] = []
    for _literal, field, _spec, _conv in string.Formatter().parse(template):
        if field and field not in seen:
            seen.append(field)
    return seen


def _template_candidate(kind: str, template: str, part_names: tuple[str, ...],
                        combo: tuple[dict, ...], *, era, tone) -> dict:
    name = template.format(**{name_: item["t"] for name_, item in zip(part_names, combo)})
    weights_list = [float(item.get("w", 1)) for item in combo]
    tags_all: list[str] = []
    for item in combo:
        tags_all.extend(item.get("tags", []))
    tones = sorted({t.split(":", 1)[1] for t in tags_all if t.startswith("tone:")})
    eras = sorted({t.split(":", 1)[1] for t in tags_all if t.startswith("era:")})

    score = sum(weights_list) / len(weights_list)
    notes: list[str] = []
    if tone:
        if tone in tones:
            score += 18.0
        else:
            notes.append("tone_mismatch")
    if era:
        if era in eras:
            score += 14.0
        else:
            notes.append("era_mismatch")
    if any(ch in UNIVERSAL_SET for ch in name):
        score -= 12.0
        notes.append("universal_char")
    if any(is_polyphone(ch) for ch in name):
        score -= 8.0
        notes.append("polyphone")
    score = max(0.0, score)
    return {
        "name": name,
        "kind": kind,
        "era": eras[0] if eras else "",
        "tone": tones,
        "tags": sorted({t for t in tags_all if t.startswith(("tone:", "era:"))}),
        "_score": score,
        "_notes": notes,
        "_template": template,
        "_parts": [item["t"] for item in combo],
        "_part_keys": [f"{part}:{item['t']}" for part, item in zip(part_names, combo)],
    }


def _template_filtered_entries(kind: str, *, era, tone) -> list[tuple[str, tuple[str, ...], tuple[dict, ...]]]:
    """tone/era 命中的组合；没有足够的命中时退回全量（由调用方判断）。"""
    entries = _template_names(kind)
    out = []
    for template, part_names, combo in entries:
        tags_all = [tag for item in combo for tag in item.get("tags", [])]
        if tone and f"tone:{tone}" not in tags_all:
            continue
        if era and f"era:{era}" not in tags_all:
            continue
        out.append((template, part_names, combo))
    return out


def _generate_template_kind(rng, kind: str, count: int, *, era, tone, length,
                            exclude: frozenset[str], used: frozenset[str]) -> list[dict]:
    entries = _template_names(kind)
    if tone or era:
        filtered = _template_filtered_entries(kind, era=era, tone=tone)
        if len(filtered) >= count:
            entries = filtered
    found: list[dict] = []
    seen: set[str] = set()
    for template, part_names, combo in entries:
        cand = _template_candidate(kind, template, part_names, combo, era=era, tone=tone)
        name = cand["name"]
        norm = normalize_name(name)
        if norm in seen or norm in exclude:
            continue
        if cliche_hit(name) or homophone_hit(name):
            continue
        if length is not None and len(name) != length:
            continue
        if used and is_used_name(name, used):
            cand["_score"] = max(0.0, cand["_score"] - 25.0)
            cand["_notes"].append("used_name_avoided")
        seen.add(norm)
        found.append(cand)
    if len(found) < count:
        raise NamingError(
            ERROR_INSUFFICIENT,
            f"可用候选不足（要 {count} 个，只凑出 {len(found)} 个）",
        )
    return found


def _template_caps(kind: str, count: int) -> dict[str, int]:
    """同批各 part 的限量：`cap=max(floor, ceil(count/该 part 条目数))`。

    `floor` 取 1 还是 2 是实测口径：count≤30 用 1（同一批不出现紫府×2、剑骨×2）；
    count≥40 放宽到 2，否则 SECT 这类「词根数≈count、后缀只有十几条」的库会在 49 个卡住
    （词根 50×后缀 13 的容量刚好等于 50，任一条候选被过滤就凑不满）。
    """
    part_items = bank(kind)["parts"]
    floor = 1 if count <= 30 else 2
    return {
        part: max(floor, -(-count // max(len(data["items"]), 1)))
        for part, data in part_items.items()
    }


def _select_template_candidates(rng: random.Random, items: list[dict], k: int, *,
                                caps: dict[str, int],
                                doubled_cap: int | None = None,
                                edge_caps: int | None = None) -> list[dict]:
    """质量优先 + seed 多样 + 同批词根/后缀限量（超限的候选直接跳过）。

    `doubled_cap` 是叠字名（团团/糖糖）整批上限（PET 用：不超过约 1/3，且不分模板，
    因为叠字既来自 `{char}{char}`，也来自 alias 里的「糖糖/球球」）；
    `edge_caps` 是首字/尾字限量（同批同一首字或尾字不超过 N 个，PET 用）。
    """
    ordered = sorted(items, key=lambda c: (-c["_score"], c["name"]))
    # 候选池不截断：限量会跳过大量候选，只看 top-200 会提前耗尽（SECT/SKILL 都踩过）。
    pool = list(ordered)
    picked: list[dict] = []
    part_used: dict[str, int] = {}
    doubled_used = 0
    head_used: dict[str, int] = {}
    tail_used: dict[str, int] = {}
    while pool and len(picked) < k:
        base = [1.0 / (idx + 1) for idx in range(len(pool))]
        weights = [
            base[idx] / (1.0 + 2.0 * sum(part_used.get(pk, 0) for pk in c["_part_keys"]))
            for idx, c in enumerate(pool)
        ]
        total = sum(weights)
        pick = rng.random() * total
        acc = 0.0
        chosen = len(pool) - 1
        for idx, weight in enumerate(weights):
            acc += weight
            if pick <= acc:
                chosen = idx
                break
        cand = pool.pop(chosen)
        part_keys = cand["_part_keys"]
        if any(part_used.get(pk, 0) >= caps[pk.split(":", 1)[0]] for pk in part_keys):
            continue
        name = cand["name"]
        doubled = len(name) == 2 and name[0] == name[1]
        if doubled and doubled_cap is not None and doubled_used >= doubled_cap:
            continue
        if edge_caps:
            if head_used.get(name[:1], 0) >= edge_caps or tail_used.get(name[-1:], 0) >= edge_caps:
                continue
            head_used[name[:1]] = head_used.get(name[:1], 0) + 1
            tail_used[name[-1:]] = tail_used.get(name[-1:], 0) + 1
        if doubled:
            doubled_used += 1
        for pk in part_keys:
            part_used[pk] = part_used.get(pk, 0) + 1
        picked.append(cand)
    if len(picked) < k:
        raise NamingError(
            ERROR_INSUFFICIENT,
            f"可用候选不足（要 {k} 个，受同批词根/后缀限量约束只能凑出 {len(picked)} 个）",
        )
    return sorted(picked, key=lambda c: (-c["_score"], c["name"]))


def _pet_doubled_cap(count: int, n_doubled: int, n_total: int) -> int:
    """PET 叠字名整批上限：≤ 约 1/3，且不超过实际叠字候选数。

    还要保证留够非叠字名额：凶萌这类小池里叠字占比偏高，光按 1/3 卡会把自己
    卡成凑不满，所以必要时放宽到 `count - 非叠字数`。
    """
    non_doubled = max(0, n_total - n_doubled)
    need = max(0, count - non_doubled)      # 非叠字不够时，叠字至少要顶上的名额
    return max(1, min(n_doubled, max(count // 3, need)))


def _pet_edge_cap(count: int, pool_size: int) -> int | None:
    """PET 首字/尾字限量；池子不够宽松时返回 None（避免限量把小池卡成凑不满）。

    count≤30 时同一首字/尾字整批只出现 1 次；count≥40 放宽到 2。池子必须至少有
    3×count 的余量，否则 `小X`/`阿X` 这类共享首字的模板会把批次数凑不齐。
    """
    if pool_size < 3 * count:
        return None
    return 1 if count <= 30 else 2


# ---------------------------------------------------------------- 选取
def _render(cand: dict) -> dict:
    name = cand["name"]
    kind = cand["kind"]
    # 人名首位是姓氏位：多音姓（曾/单/解/仇…）按姓读，名字部分仍按词语读。
    pinyin, tone_pattern = pinyin_info(name, surname_mode=(kind == "P"))
    polyphone = "polyphone" in cand["_notes"]
    out = {
        "name": name,
        "kind": kind,
        "pinyin": pinyin,
        "tone_pattern": tone_pattern,
        "era": cand.get("era") or "",
        "tone": cand.get("tone") or [],
        "length": len(name),
        # 公开 tags 只放语义标签（气质/年代），内部备注（polyphone/used_name_avoided/
        # tone_mismatch 等）不外泄；多音字单独用 polyphone 布尔字段表达。
        "tags": list(cand.get("tags") or []),
        "source": sources(kind),
        "score": round(min(100.0, max(0.0, float(cand["_score"])), ), 1),
        "why": _why(cand),
        # 恒定布尔：前端只读真值，不靠"字段缺失"兜底。
        "polyphone": polyphone,
    }
    if kind == "P":
        out["gender"] = cand.get("gender") or "中性"
    return out


def _why(cand: dict) -> str:
    kind = cand["kind"]
    tones = "、".join(cand.get("tone") or []) or "中性"
    if kind == "P":
        rank = cand.get("_rank") or 0
        rank_text = f"语料第 {rank} 常见姓" if rank else "生僻姓"
        surname = cand.get("_surname") or cand["name"][0]
        given = cand.get("_given") or cand["name"][len(surname):]
        freq = cand.get("_freq") or 0
        parts = [f"名「{given}」取自真实人名语料（{cand.get('gender') or '中性'}·{cand.get('era') or '不限'}，出现 {freq} 次）",
                 f"姓「{surname}」为{rank_text}",
                 f"气质 {tones}"]
        if "used_name_avoided" in (cand.get("_notes") or []):
            parts.append("库内已用过，已降权（跨项目不阻断）")
        if "tone_mismatch" in (cand.get("_notes") or []):
            parts.append("气质词未命中，已降权")
        return "；".join(parts)
    parts = "＋".join(cand.get("_parts") or [])
    why = f"由「{parts}」组合；气质 {tones}"
    if "used_name_avoided" in (cand.get("_notes") or []):
        why += "；库内已用过，已降权（跨项目不阻断）"
    return why


def generate(
    kind: str,
    count: int = 1,
    *,
    gender: str | None = None,
    era: str | None = None,
    tone: str | None = None,
    surname: str | None = None,
    length: int | None = None,
    exclude: Iterable[str] | None = None,
    seed: object = None,
    used_names: Iterable[str] | None = None,
    owner_id: int | str | None = None,
    slot: str | None = None,
    batch: int = 0,
    stage_version: str | None = "1",
    version: str | None = None,
) -> dict:
    """生成候选。**不写库**，纯函数（除了词库缓存）。"""
    kind, surname, gender, era = _validate(kind, count, gender, era, tone, surname, length)
    exclude_set = frozenset(normalize_name(str(e)) for e in (exclude or []) if str(e).strip())
    used_set = frozenset(normalize_name(str(n)) for n in (used_names or []) if str(n).strip())

    version_text = version or naming_version()
    seed_value = resolve_seed(
        seed, owner_id=owner_id, slot=slot, batch=batch, version=version_text,
        stage_version=stage_version,
    )
    rng = random.Random(seed_value)

    if kind == "P":
        picked = _generate_person(rng, count, gender=gender, era=era, tone=tone, surname=surname,
                                  length=length, exclude=exclude_set, used=used_set)
    else:
        found = _generate_template_kind(rng, kind, count, era=era, tone=tone, length=length,
                                        exclude=exclude_set, used=used_set)
        if kind == "PET":
            # 宠物名最怕"一批全是叠字"：叠字整批限量 + 首字/尾字不重复。
            n_doubled = sum(1 for c in found if len(c["name"]) == 2 and c["name"][0] == c["name"][1])
            picked = _select_template_candidates(
                rng, found, count, caps=_template_caps(kind, count),
                doubled_cap=_pet_doubled_cap(count, n_doubled, len(found)),
                edge_caps=_pet_edge_cap(count, len(found)),
            )
        else:
            picked = _select_template_candidates(rng, found, count, caps=_template_caps(kind, count))
    return {
        "candidates": [_render(c) for c in picked],
        "seed": seed_value,
        "naming_version": version_text,
        "quality_tier": tier_for(kind),
        "kind": kind,
        "count": len(picked),
    }


def available_count(kind: str) -> int:
    """可用候选数：模板类按"过滤后真实条数"算；人名按组合空间上界（cap 20000）。

    人名不做全量枚举（1074 姓 × ~1500 名用字），所以这里给的是**上界**，docstring 与
    report 都写明口径：它不代表"当前这一组筛选下一定能凑出这么多"。
    """
    kind = normalize_kind(kind)
    if kind not in KINDS:
        raise NamingError(ERROR_INVALID_KIND, f"未知 kind：{kind}")
    data = _data()
    key = f"available:{kind}"
    if key in data:
        return data[key]
    if kind == "P":
        pools = _person_name_pools(None, None)
        surnames = len(_surname_pool())
        lo, hi = LENGTH_RANGE["P"]
        space = sum(surnames * len(pools[length - 1]) for length in range(lo, hi + 1))
        value = min(space, AVAILABLE_CAP)
    else:
        # 独立枚举：不受同批限量影响（否则 BEAST 会掉到十几条），只去掉重名/禁词/谐音。
        seen: set[str] = set()
        for _template, _parts, combo in _template_names(kind):
            cand = _template_candidate(kind, _template, _parts, combo, era=None, tone=None)
            name = cand["name"]
            norm = normalize_name(name)
            if norm in seen or cliche_hit(name) or homophone_hit(name):
                continue
            seen.add(norm)
        value = len(seen)
    data[key] = value
    return value


def kinds_info() -> list[dict]:
    return [
        {
            "kind": kind,
            "label": LABELS[kind],
            "valid_filters": list(filters_for(kind)),
            "quality_tier": tier_for(kind),
            "available_count": available_count(kind),
            "length_range": list(LENGTH_RANGE[kind]),
            "filter_options": filter_options(kind),
        }
        for kind in KINDS
    ]


def kinds_payload() -> dict:
    """`GET /api/naming/kinds` 的响应体；按 naming_version 缓存（首次算 available_count 略慢）。"""
    data = _data()
    if "kinds_payload" not in data:
        data["kinds_payload"] = {"items": kinds_info(), "naming_version": naming_version()}
    return data["kinds_payload"]

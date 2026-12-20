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
- **质量与多样性**：先按 score 取 top-K（`K=max(count*6,60)`），再用 seed 驱动的
  权重 `1/(rank+1)` 无放回抽样，取 `count` 个——既保证不给出明显差名，又不会每次都给
  同样三个"最优解"。
"""

from __future__ import annotations

import hashlib
import itertools
import random
import string
from typing import Any, Iterable

from .banks import bank, naming_version, person, sources, weights
from .errors import NamingError
from .filters import (
    UNIVERSAL_SET,
    cliche_hit,
    homophone_hit,
    is_common_char,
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
    if kind not in KINDS:
        raise NamingError(ERROR_INVALID_KIND, f"未知 kind：{kind}")
    if not isinstance(count, int) or isinstance(count, bool) or not (MIN_COUNT <= count <= MAX_COUNT):
        raise NamingError(ERROR_COUNT_RANGE, f"count 必须是 {MIN_COUNT}–{MAX_COUNT} 的整数")
    keys = filters_for(kind)
    if gender is not None:
        if "gender" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 不支持 gender")
        if gender not in GENDER_OPTIONS:
            raise NamingError(ERROR_INVALID_VALUE, f"gender 只能是 {'/'.join(GENDER_OPTIONS)}")
    if era is not None:
        if "era" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 不支持 era")
        if era not in ERA_OPTIONS:
            raise NamingError(ERROR_INVALID_VALUE, f"era 只能是 {'/'.join(ERA_OPTIONS)}")
    if tone is not None:
        if "tone" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 不支持 tone")
        if tone not in tone_vocab(kind):
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 的 tone 只能取 {'/'.join(tone_vocab(kind))}")
    if surname is not None:
        if "surname" not in keys:
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 不支持 surname")
        surname = str(surname).strip()
        if not (1 <= len(surname) <= 2) or not all(_is_han(ch) for ch in surname):
            raise NamingError(ERROR_SURNAME, "姓氏必须是 1–2 个汉字")
    lo, hi = LENGTH_RANGE[kind]
    if length is not None:
        if not isinstance(length, int) or isinstance(length, bool) or not (lo <= length <= hi):
            raise NamingError(ERROR_INVALID_VALUE, f"{kind} 的 length 只能是 {lo}–{hi}")
    if surname and length is not None and length < len(surname) + 1:
        raise NamingError(ERROR_INVALID_VALUE, f"length={length} 放不下姓氏「{surname}」")
    return kind, surname, gender, era


def _is_han(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


# ---------------------------------------------------------------- 人名
def _person_pools(gender: str | None) -> list[dict]:
    """按性别组织名用字池（weight 是语料频次乘权，tags 来自人工标注）。"""
    key = f"pools:{gender}"
    data = _data()
    if key in data:
        return data[key]

    given = weights()["given"]
    pdata = person()
    ctags: dict[str, list[str]] = pdata.get("char_tags") or {}
    if gender == "男":
        pools = (("male", 1.0, "男"), ("neutral", 0.75, "中性"))
    elif gender == "女":
        pools = (("female", 1.0, "女"), ("neutral", 0.75, "中性"))
    else:
        pools = (("neutral", 1.0, "中性"), ("male", 0.55, "男"), ("female", 0.55, "女"))

    merged: dict[str, dict] = {}
    for sex, mult, label in pools:
        for ch, freq in given[sex].items():
            if len(ch) != 1 or ch in UNIVERSAL_SET or not is_common_char(ch):
                continue
            weight = float(freq) * mult
            cur = merged.get(ch)
            if cur is None or weight > cur["w"]:
                merged[ch] = {"ch": ch, "w": weight, "gender": label, "tags": list(ctags.get(ch, []))}
    # 人工补字兜底：保证"古风/清冷"这类筛得出来
    for sex, mult in (("male", 1.0), ("female", 1.0), ("neutral", 1.0)):
        for ch in (pdata.get("supplement") or {}).get(sex, []):
            if len(ch) != 1 or ch in UNIVERSAL_SET or not is_common_char(ch):
                continue
            weight = 80.0 * mult
            cur = merged.get(ch)
            if cur is None or weight > cur["w"]:
                merged[ch] = {"ch": ch, "w": weight, "gender": {"male": "男", "female": "女", "neutral": "中性"}[sex],
                              "tags": list(ctags.get(ch, []))}
    pool = sorted(merged.values(), key=lambda item: (-item["w"], item["ch"]))
    for idx, item in enumerate(pool):
        # 频次→0..100 的分位分（排名越前越高，不直接用频次避免长尾压死）
        item["score"] = 100.0 - 50.0 * (idx / max(len(pool) - 1, 1))
    data[key] = pool
    return pool


def _surname_pool() -> list[str]:
    data = _data()
    if "surnames" not in data:
        data["surnames"] = ordered_surnames()
    return data["surnames"]


def _surname_weights(surnames: Iterable[str]) -> list[float]:
    # 常见姓略占优，但长尾也要起得出来：权重 ∝ 1/(rank+10)
    return [1.0 / (surname_rank(s) + 10) for s in surnames]


def _person_candidate(surname: str, chars: list[dict], *, gender_label: str, era, tone) -> dict:
    name = surname + "".join(c["ch"] for c in chars)
    tags_all: list[str] = []
    for c in chars:
        tags_all.extend(c["tags"])
    tones = sorted({t.split(":", 1)[1] for t in tags_all if t.startswith("tone:")})
    eras = sorted({t.split(":", 1)[1] for t in tags_all if t.startswith("era:")})

    char_score = sum(c["score"] for c in chars) / len(chars)
    rank = surname_rank(surname)
    if rank == 0:
        surname_score = 58.0          # 生僻姓：能用但不优先
    else:
        surname_score = 100.0 - 40.0 * min(rank, 1000) / 1000.0
    # 名用字与姓氏各占一半：避免"姓极常见 + 名极普通"被抬到 100 分，也让长尾姓能被起出来
    score = 0.5 * char_score + 0.5 * surname_score
    if is_discouraged_surname(surname):
        score -= 15.0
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
    if any(is_polyphone(c["ch"]) for c in chars):
        score -= 8.0
        notes.append("polyphone")
    score = max(0.0, score)
    # 显示年代优先用用户请求的那个（它本身就在这批字的标签集合里），
    # 否则排序会给出「民国」这种相邻年代，前端会以为筛选没生效
    era_label = era if (era and era in eras) else (eras[0] if eras else "")
    return {
        "name": name,
        "kind": "P",
        "gender": gender_label,
        "era": era_label,
        "tone": tones,
        "_score": score,
        "_rank": rank,
        "_notes": notes,
        "_chars": [c["ch"] for c in chars],
        "_surname": surname,
    }


def _tagged_pool(pool: list[dict], *, era, tone) -> list[dict]:
    """按气质/年代收窄用字池；收窄后少于 12 个字就放弃收窄（宁可软匹配也不报错）。"""
    selected = pool
    if tone:
        narrowed = [c for c in selected if f"tone:{tone}" in c["tags"]]
        if len(narrowed) >= 12:
            selected = narrowed
    if era:
        narrowed = [c for c in selected if f"era:{era}" in c["tags"]]
        if len(narrowed) >= 12:
            selected = narrowed
    return selected


def _generate_person(rng: random.Random, count: int, *, gender, era, tone, surname, length,
                     exclude: frozenset[str], used: frozenset[str]) -> list[dict]:
    pool = _tagged_pool(_person_pools(gender), era=era, tone=tone)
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
        if given_len < 1 or given_len > 2:
            continue
        chars = [rng.choices(pool, weights=[c["w"] for c in pool], k=1)[0] for _ in range(given_len)]
        name = surname_choice + "".join(c["ch"] for c in chars)
        norm = normalize_name(name)
        if norm in seen or norm in exclude:
            continue
        if cliche_hit(name) or homophone_hit(name):
            continue
        if gender:
            gender_label = gender
        else:
            labels = {c["gender"] for c in chars}
            gender_label = labels.pop() if len(labels) == 1 else "中性"
        cand = _person_candidate(surname_choice, chars, gender_label=gender_label, era=era, tone=tone)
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
    return found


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
            out.append((template, tuple(part_names), tuple(combo)))
    data[key] = out
    return out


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
        "_score": score,
        "_notes": notes,
        "_template": template,
        "_parts": [item["t"] for item in combo],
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


# ---------------------------------------------------------------- 选取
def _weighted_sample(rng: random.Random, items: list[dict], k: int) -> list[dict]:
    """先按 score 排 top-K，再按 1/(rank+1) 权重无放回抽样（质量优先 + seed 定多样性）。"""
    ordered = sorted(items, key=lambda c: (-c["_score"], c["name"]))
    top = ordered[: min(len(ordered), max(k * _SELECT_RATIO, 60))]
    picked: list[dict] = []
    pool = list(top)
    weights = [1.0 / (idx + 1) for idx in range(len(pool))]
    for _ in range(min(k, len(pool))):
        total = sum(weights)
        pick = rng.random() * total
        acc = 0.0
        chosen = len(pool) - 1
        for idx, item_weight in enumerate(weights):
            acc += item_weight
            if pick <= acc:
                chosen = idx
                break
        picked.append(pool[chosen])
        pool.pop(chosen)
        weights.pop(chosen)
    return sorted(picked, key=lambda c: (-c["_score"], c["name"]))


# ---------------------------------------------------------------- 对外
def _render(cand: dict) -> dict:
    name = cand["name"]
    pinyin, tone_pattern = pinyin_info(name)
    kind = cand["kind"]
    polyphone = "polyphone" in cand["_notes"]
    out = {
        "name": name,
        "kind": kind,
        "pinyin": pinyin,
        "tone_pattern": tone_pattern,
        "era": cand.get("era") or "",
        "tone": cand.get("tone") or [],
        "length": len(name),
        "tags": sorted(cand["_notes"]),
        "source": sources(kind),
        "score": round(min(100.0, max(0.0, float(cand["_score"])), ), 1),
        "why": _why(cand),
    }
    if kind == "P":
        out["gender"] = cand.get("gender") or "中性"
    if polyphone:
        out["polyphone"] = True
    return out


def _why(cand: dict) -> str:
    kind = cand["kind"]
    tones = "、".join(cand.get("tone") or []) or "中性"
    if kind == "P":
        rank = cand.get("_rank") or 0
        rank_text = f"语料第 {rank} 常见姓" if rank else "生僻姓"
        surname = cand.get("_surname") or cand["name"][0]
        chars = "、".join(cand.get("_chars") or [])
        return f"姓「{surname}」为{rank_text}；名用字 {chars}；气质 {tones}"
    parts = "＋".join(cand.get("_parts") or [])
    return f"由「{parts}」组合；气质 {tones}"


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
        found = _generate_person(rng, count, gender=gender, era=era, tone=tone, surname=surname,
                                 length=length, exclude=exclude_set, used=used_set)
    else:
        found = _generate_template_kind(rng, kind, count, era=era, tone=tone, length=length,
                                        exclude=exclude_set, used=used_set)
    picked = _weighted_sample(rng, found, count)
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
        pool = len(_person_pools(None))
        surnames = len(_surname_pool())
        lo, hi = LENGTH_RANGE["P"]
        space = sum(surnames * (pool ** (length - 1)) for length in range(lo, hi + 1))
        value = min(space, AVAILABLE_CAP)
    else:
        found = _generate_template_kind(random.Random(0), kind, 1, era=None, tone=None,
                                        length=None, exclude=frozenset(), used=frozenset())
        value = len(found)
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

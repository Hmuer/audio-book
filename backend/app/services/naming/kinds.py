# -*- coding: utf-8 -*-
"""起名内核的 kind 定义（W393 P0）。

10 个 kind、质量分档、每个 kind 允许的筛选键、气质/年代词表都在这里集中定义，
`api/naming_routes.py` 只做「参数透传 + 归属校验」，不做任何业务判断。
"""

from __future__ import annotations

# ---------------------------------------------------------------- kind
KINDS: tuple[str, ...] = (
    "P",      # 人名
    "SECT",   # 宗门/门派
    "ORG",    # 组织/公司
    "PET",    # 宠物
    "BEAST",  # 妖兽/怪兽
    "PLACE",  # 地名
    "SKILL",  # 功法/技能
    "ITEM",   # 法宝/道具
    "TITLE",  # 称号
    "WORK",   # 书名/剧名
)

LABELS: dict[str, str] = {
    "P": "人名",
    "SECT": "宗门/门派",
    "ORG": "组织/公司",
    "PET": "宠物",
    "BEAST": "妖兽/怪兽",
    "PLACE": "地名",
    "SKILL": "功法/技能",
    "ITEM": "法宝/道具",
    "TITLE": "称号",
    "WORK": "书名/剧名",
}

# core = 每类可用候选 ≥200、优先进生产；trial = 试运行，基础量够用、后续再扩。
QUALITY_TIER: dict[str, str] = {
    "P": "core",
    "SECT": "core",
    "ORG": "core",
    "PET": "core",
    "BEAST": "core",
    "PLACE": "core",
    "SKILL": "trial",
    "ITEM": "trial",
    "TITLE": "trial",
    "WORK": "trial",
}

# 每个 kind 接受的筛选键（前端按这个渲染控件；不在这里的键一律 400）。
FILTERS: dict[str, tuple[str, ...]] = {
    "P": ("gender", "era", "tone", "surname", "length"),
    "SECT": ("era", "tone", "length"),
    "ORG": ("era", "tone", "length"),
    "PET": ("tone", "length"),
    "BEAST": ("tone", "length"),
    "PLACE": ("era", "tone", "length"),
    "SKILL": ("tone", "length"),
    "ITEM": ("tone", "length"),
    "TITLE": ("tone", "length"),
    "WORK": ("tone", "length"),
}

ALL_FILTERS: tuple[str, ...] = ("gender", "era", "tone", "surname", "length")

# 人名的硬过滤：性别决定用字池；era/tone 是软偏好（无匹配不空结果，只降权 + tag）。
HARD_FILTERS = frozenset({"gender", "surname", "length"})
SOFT_FILTERS = frozenset({"era", "tone"})

GENDER_OPTIONS: tuple[str, ...] = ("男", "女", "中性")
ERA_OPTIONS: tuple[str, ...] = ("古风", "现代", "民国")

# 别名：前端（W396）用 male/female 与 modern/ancient/xianxia；两种写法都收，
# 免得"合同字段没改、值域对不上"导致 400。
GENDER_ALIASES: dict[str, str] = {
    "男": "男", "male": "男", "m": "男",
    "女": "女", "female": "女", "f": "女",
    "中性": "中性", "unknown": "中性", "neutral": "中性", "any": "中性",
}
ERA_ALIASES: dict[str, str] = {
    "古风": "古风", "古代": "古风", "ancient": "古风", "xianxia": "古风", "仙侠": "古风",
    "现代": "现代", "modern": "现代", "contemporary": "现代",
    "民国": "民国", "republic": "民国", "republican": "民国",
}

# 气质词表随 kind（宗门/妖兽/组织确实各说各话；功法/法宝/称号不带性别）。
TONE_VOCAB: dict[str, tuple[str, ...]] = {
    "P": ("清冷", "温润", "锋利", "沉稳", "灵动"),
    "SECT": ("正道", "邪道", "中立", "隐世"),
    "ORG": ("正统", "黑灰", "新潮"),
    "PET": ("萌", "憨", "凶萌"),
    "BEAST": ("火", "冰", "雷", "风", "土", "毒", "光", "暗", "水", "金", "木"),
    "PLACE": ("仙", "幽", "荒", "市", "秘境"),
    "SKILL": ("刚", "柔", "奇", "毒", "阵"),
    "ITEM": ("攻", "守", "辅", "邪", "正"),
    "TITLE": ("尊", "邪", "隐", "战", "文"),
    "WORK": ("热血", "悬疑", "甜宠", "虐", "爽"),
}

# 名字长度限制（含姓氏的整名长度）。
LENGTH_RANGE: dict[str, tuple[int, int]] = {
    "P": (2, 3),
    "SECT": (2, 4),
    "ORG": (3, 6),
    "PET": (2, 3),
    "BEAST": (3, 4),
    "PLACE": (2, 4),
    "SKILL": (2, 4),
    "ITEM": (2, 4),
    "TITLE": (2, 4),
    "WORK": (4, 4),
}

# 「万能字」：把角色名撑起来但没信息量的字。人名用字池直接剔除（派单要求），
# 其他 kind 只降权 + 打 tag（否则「天剑宗」「九霄诀」这类词根会被整片砍掉）。
UNIVERSAL_CHARS: tuple[str, ...] = ("青", "玄", "天", "云", "霄", "辰", "轩", "凡", "婉", "雪")

# 生成侧对「整名」做禁词相等匹配（不误杀 陆沉舟/林晚晴/楚风吟）。
CLICHE_MATCH_MODE = "exact"

# 候选不足时对外错误码（不静默少给）。
ERROR_INSUFFICIENT = "insufficient_candidates"
ERROR_INVALID_KIND = "invalid_kind"
ERROR_INVALID_FILTER = "invalid_filter"
ERROR_INVALID_VALUE = "invalid_filter_value"
ERROR_COUNT_RANGE = "invalid_count"
ERROR_SURNAME = "invalid_surname"
ERROR_BANKS = "naming_banks_unavailable"
# 台账（W393 §3）：同项目重名 / 槽位已锁定 / 名字本身不可用
ERROR_NAME_CONFLICT = "name_conflict"
ERROR_SLOT_LOCKED = "slot_locked"
ERROR_INVALID_NAME = "invalid_name"


def normalize_gender(gender: object) -> str | None:
    """性别别名归一；空值返回 None（不限）。未知值原样返回，由校验报错。"""
    text = str(gender if gender is not None else "").strip()
    if not text:
        return None
    return GENDER_ALIASES.get(text) or GENDER_ALIASES.get(text.lower()) or text


def normalize_era(era: object) -> str | None:
    """年代别名归一（xianxia → 古风）；空值返回 None。"""
    text = str(era if era is not None else "").strip()
    if not text:
        return None
    return ERA_ALIASES.get(text) or ERA_ALIASES.get(text.lower()) or text


def normalize_kind(kind: str) -> str:
    """大小写不敏感（前端偶发传 'p'）。未知 kind 返回原值，由上层报错。"""
    return (kind or "").strip().upper()


def filters_for(kind: str) -> tuple[str, ...]:
    return FILTERS.get(normalize_kind(kind), ())


def tier_for(kind: str) -> str:
    return QUALITY_TIER.get(normalize_kind(kind), "trial")


def tone_vocab(kind: str) -> tuple[str, ...]:
    return TONE_VOCAB.get(normalize_kind(kind), ())


def filter_options(kind: str) -> dict[str, list]:
    """给前端的附加字段（新增，不改 valid_filters 的任何既有字段名）。

    surname 不给全量 1074 个姓（那是词库不是 UI 选项），前端按输入框处理。
    """
    kind = normalize_kind(kind)
    keys = filters_for(kind)
    out: dict[str, list] = {}
    if "gender" in keys:
        out["gender"] = list(GENDER_OPTIONS)
    if "era" in keys:
        out["era"] = list(ERA_OPTIONS)
    if "tone" in keys:
        out["tone"] = list(tone_vocab(kind))
    return out

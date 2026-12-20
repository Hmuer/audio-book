"""W388：AI 惯用专名的统一禁词表 + 确定性校验。

背景：`DISTILL_PROMPT` 只约束题材/尺度/受众，人名、宗门、功法全靠模型自由发挥，
几乎每次都写出「青云宗」「林晚」这类训练语料里被反复咀嚼的名字——不是抄袭，但读起来
一眼就是模板腔。这个模块是**唯一**的禁词来源：prompt 里注入的紧凑清单与落库前的
确定性校验都从这里取，避免两处口径漂移。

三条判断口径（有意收窄，宁严勿滥）：

1. **只拦整词与整模板**。`林`/`苏`/`云`/`青云` 单字、题材词（修真/宗门/门派/灵根/
   丹田/筑基）、真实机构与真实地名一律不拦——误杀一个合法专名，代价是整次付费生成
   被重试甚至作废；漏拦一个惯用名的代价只是没改掉，可以下一轮改进表。
2. **2 字人名按子串命中**（林晚、陈默、陆沉、楚风…）：中文没有词边界，做边界判断只能
   靠词表外挂，反而引入更多不确定性。已知风险是少数合法搭配会被打到
   （例如「楚风汉韵」「王朝陆沉」），用 `SAFE_PHRASES` 显式放行已知的这类短语；
   其余漏网的偶发误报由重试链路消化（见 `distill.distill` 的纠正段）。
3. **复姓只劝不拦**。慕容/南宫/欧阳/上官/轩辕/独孤/东方/西门… 是真实姓氏，
   历史/武侠题材确需使用；把它写进 prompt 的「不鼓励」段，不进硬校验
   （`DISCOURAGED_SURNAMES` 由 `render_cliche_block` 渲染成建议，不参与匹配）。

`青云山` 是真实地名（江西上饶），仍在硬禁表内，理由是本模块只作用于**网文/漫剧选题
生成**：模型在组合虚构世界时用它，基本都是「青云宗所在那座山」的模板延续；真实地名
语境的误报概率低，且 prompt 里已提前告知禁用，真遇上会退化成一次可纠正的重试。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator, Mapping

from .types import InspirationError

# ---------------------------------------------------------------------------
# 禁词表
# ---------------------------------------------------------------------------

#: 分组禁词：key 只用于错误信息与 prompt 渲染的分组标题。
CLICHE_TERMS: dict[str, tuple[str, ...]] = {
    # 宗门 / 组织 / 势力
    "sect": (
        "青云宗", "玄天宗", "天剑宗", "万剑宗", "昊天宗", "凌霄宗", "苍云宗",
        "合欢宗", "血魔宗", "天魔宗", "幽冥宗", "血煞宗", "无极宗", "太虚宗",
        "药王谷", "青云门", "天机阁", "玄天殿",
    ),
    # 人名（2 字为主，按子串命中；见模块 docstring 的取舍）
    "person": (
        "叶辰", "叶尘", "叶凡", "叶玄", "林动", "林轩", "林凡", "林晚", "林萧",
        "苏小满", "苏婉", "苏清雪", "苏辰", "萧炎", "萧寒", "楚风", "楚尘",
        "陈默", "陆沉", "顾衍", "江辰", "龙傲天", "白浅", "夜华",
    ),
    # 功法 / 宝物 / 地名
    "artifact": (
        "九转玄功", "混沌珠", "纳戒", "玄天大陆", "天玄大陆", "青云山",
        "混沌钟", "玄天剑", "太虚剑",
    ),
}

#: 词根 + 建制后缀的固定模板（硬禁）。词根表故意不含「天」「云」这类单字，
#: 否则会连真实机构（白云宗、天台宗）一起打到；也不含「凌霄」「凌云」——
#: 「凌霄殿/凌霄宝殿」是神话地名（天庭题材必需），「凌云寺/凌云山」是真实寺名与地名。
#: 这两个词根下最高频的组织名（凌霄宗）在 `CLICHE_TERMS` 里按整词拦，命中率不受影响。
CLICHE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "sect",
        re.compile(
            r"(?:青云|玄天|天玄|苍云|万剑|太虚|幽冥|血煞|九天|无极|昊天"
            r"|天魔|合欢|星辰)(?:宗|门|派|殿|阁|楼|谷|教|帮|盟)"
        ),
    ),
)

#: 复姓模板：只放进 prompt 的「不鼓励」段，**不参与硬校验**（见 docstring 第 3 条）。
DISCOURAGED_SURNAMES: tuple[str, ...] = (
    "慕容", "南宫", "欧阳", "上官", "轩辕", "独孤", "东方", "西门",
    "司徒", "公孙", "皇甫", "宇文", "长孙", "端木", "夏侯", "令狐", "百里",
)

#: 含禁词子串、但本身是合法表达的短语：匹配前先遮蔽，避免误杀。
#: 新增条目的判断标准是「真实汉语里常见、且与惯用名完全无关」。
SAFE_PHRASES: tuple[str, ...] = (
    "楚风汉韵",  # 「楚地风俗」，历史/地域描写常用
)

_GROUP_TITLES = {"sect": "宗门/组织", "person": "人名", "artifact": "功法/宝物/地名"}
_MASK = "\u0000"


class ClicheNameError(InspirationError):
    """命中禁词表：可预期错误，触发提炼重试；重试仍命中则整次失败、不落库。

    `terms` / `fields` 供 `distill` 拼纠正段，`hits` 供诊断与只读审计使用。
    """

    def __init__(self, message: str, *, hits: list["ClicheHit"]) -> None:
        super().__init__(message)
        self.hits = hits
        self.terms = sorted({h.term for h in hits})
        self.fields = sorted({h.field.split(".")[0].split("[")[0] for h in hits})


@dataclass(frozen=True, slots=True)
class ClicheHit:
    """一次命中：命中的词、类别、所在字段路径（`protagonist_json.identity` 形态）。"""

    term: str
    kind: str
    field: str


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def _flatten(value, path: str) -> Iterator[tuple[str, str]]:
    """递归展开任意 JSON 形态，产出 (字段路径, 文本)。

    `DistilledInspiration`、DB 里的 JSON 列（dict/list/str/数字混合）都能直接扫，
    这样审计脚本与运行期校验用的是同一套遍历口径。
    """
    if isinstance(value, str):
        if value.strip():
            yield path, value
        return
    if hasattr(value, "model_dump") and callable(value.model_dump):  # pydantic 模型
        yield from _flatten(value.model_dump(), path)
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            yield from _flatten(child, child_path)
        return
    if isinstance(value, (list, tuple)):
        for idx, child in enumerate(value):
            yield from _flatten(child, f"{path}[{idx}]")
        return
    # 数字 / 布尔 / None 不含专名，忽略


def _mask_safe(text: str) -> str:
    for phrase in SAFE_PHRASES:
        if phrase in text:
            text = text.replace(phrase, _MASK)
    return text


def _scan_text(text: str, *, field: str) -> list[ClicheHit]:
    masked = _mask_safe(text)
    hits: list[ClicheHit] = []
    for kind, terms in CLICHE_TERMS.items():
        for term in terms:
            if term in masked:
                hits.append(ClicheHit(term=term, kind=kind, field=field))
    for kind, pattern in CLICHE_PATTERNS:
        for match in pattern.finditer(masked):
            hits.append(ClicheHit(term=match.group(0), kind=kind, field=field))
    return hits


def find_cliche_names(payload) -> list[ClicheHit]:
    """扫描提炼结果（模型对象或 DB 里的 dict），返回全部命中（按字段路径去重）。

    DB 存量审计直接用这个函数；`check_cliche_names` 只是它 + 抛错。
    """
    seen: set[tuple[str, str]] = set()
    hits: list[ClicheHit] = []
    for field, text in _flatten(payload, ""):
        for hit in _scan_text(text, field=field or "unknown"):
            key = (hit.term, hit.field)
            if key in seen:
                continue
            seen.add(key)
            hits.append(hit)
    return hits


def check_cliche_names(payload) -> None:
    """命中禁词表即抛 `ClicheNameError`；干净则静默返回。

    错误信息列出命中词与涉及字段，既给人看，也给 `distill` 拼下一次的纠正段。
    """
    hits = find_cliche_names(payload)
    if not hits:
        return
    terms = sorted({h.term for h in hits})
    fields = sorted({h.field.split(".")[0].split("[")[0] for h in hits})
    raise ClicheNameError(
        f"出现 AI 惯用名：{'、'.join(terms)}（涉及字段：{'、'.join(fields)}）；"
        f"请更换为贴合本次题材的原创专名",
        hits=hits,
    )


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------


def render_cliche_block() -> str:
    """渲染进 prompt 的紧凑禁词清单（全表校验兜底，这里只求模型看得进去）。

    只列词、不列「可用示例名」——给了示例就等于让模型照抄。
    """
    lines: list[str] = []
    for kind, terms in CLICHE_TERMS.items():
        lines.append(f"- {_GROUP_TITLES[kind]}禁用：{'、'.join(terms)}")
    lines.append(
        "- 固定模板禁用：上述词根，以及「词根 + 宗/门/派/殿/阁/楼/谷/教/帮/盟」整词"
        "（如「X宗」「X阁」式起名）；不要换个前缀继续套同一个模板"
    )
    lines.append(
        f"- 复姓不鼓励（{('、'.join(DISCOURAGED_SURNAMES))}）：确属历史/武侠题材才用，"
        "每张卡最多一人，不要整组人都堆复姓"
    )
    return "\n".join(lines)

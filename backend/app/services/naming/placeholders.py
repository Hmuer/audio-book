"""W398：灵感占位符契约（纯函数，不碰 DB / 网络 / LLM）。

新生成的灵感文本**一律不写实名**：人名 / 宗门 / 组织 / 宠物 / 妖兽 / 地名 /
功法 / 法宝 / 称号 / 书名都用 ASCII 双花括号占位符表示，起名阶段按
`inspiration_items.name_slots_json` 的槽位规格确定性生成真名后渲染替换。

契约（与 docs 报告 `verify/insp-placeholders/report.md` 一致）：

- 占位符：`{{<KIND><n>}}`，KIND ∈ 10 类，同类从 1 编号（≤99）；
- 槽位规格字段（`name_slots_json`，UI 不可回写）：
  `slot / kind / role / gender / era / tone / count`；
- `title` 是「工作标题」：**零占位符、不得含人名/宗门/书名号《》**；
  需要书名时用 `{{WORK1}}` 在起名阶段选；
- 落库前 L0 硬校验（`validate_payload`）：占位符语法、slot 与文本一一对应
  （未引用 slot 自动裁掉不整条拒；文本引用了但 slots 里没有则拒）、
  slot 前缀与 kind 一致、role/gender/era 枚举合法、title 规则；
- L2 软校验（`lint_payload`）：用 `drama.proper_collision.extract_names_from_text`
  扫「后缀型专名」+ 姓氏启发式查未占位专名，只告警不拦，不宣称 100%；
- 比对归一化（`normalize_for_comparison`）：把占位符替换成不可比 token（空串），
  避免不同新条目之间 elements_hash / 要素重合因为 `{{P1}}` 之类文本相同而全撞；
- 渲染后长度估算：`estimate_rendered_length` = 文本长度 − 3 × 占位符次数
  （占位符 `{{P1}}` 6 字符，渲染成约 3 字名字）；
- 旧 31 条 `name_slots_json IS NULL`：调用方跳过占位符校验，本模块所有函数
  对空 slots 都安全（不抛错，返回空/原样）。

中英枚举映射（写进报告，UI/起名 API 用）：

  slot.kind     : P / SECT / ORG / PET / BEAST / PLACE / SKILL / ITEM / TITLE / WORK
  slot.role     : 见 ROLES_BY_KIND（每 kind 固定子集）与 ROLE_LABELS
  slot.gender   : male=男 / female=女 / unknown=中性（null=不限）
  slot.era      : modern=现代 / ancient=古风 / xianxia=古风（null=不限）
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Mapping

# ---------------------------------------------------------------------------
# 枚举与常量
# ---------------------------------------------------------------------------

KINDS: tuple[str, ...] = (
    "P", "SECT", "ORG", "PET", "BEAST", "PLACE", "SKILL", "ITEM", "TITLE", "WORK",
)

#: `{{<KIND><n>}}`：同类从 1 编号，n ≤ 99（1–2 位、不以 0 开头）。
PLACEHOLDER_RE = re.compile(
    r"\{\{(P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK)([1-9][0-9]?)\}\}"
)
#: 任意「双花括号体」：用于发现语法错误（半角/全角混用、小写 kind、P0 等）。
ANY_BRACE_RE = re.compile(r"\{\{[^{}\n]*\}\}")
#: 单独的 `{{` 或 `}}` 也会破坏语法，做兜底检测。
SLOT_NAME_RE = re.compile(
    r"^(P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK)([1-9][0-9]?)$"
)

SLOT_FIELDS: tuple[str, ...] = (
    "slot", "kind", "role", "gender", "era", "tone", "count",
)

GENDERS: tuple[str, ...] = ("male", "female", "unknown")
ERAS: tuple[str, ...] = ("modern", "ancient", "xianxia")

#: 每类 kind 允许的 role（固定枚举，模型只能从这里选）。中英映射见 ROLE_LABELS。
ROLES_BY_KIND: dict[str, tuple[str, ...]] = {
    "P": ("protagonist", "antagonist", "supporting", "functional"),
    "SECT": ("protagonist_faction", "antagonist_faction", "neutral_faction"),
    "ORG": ("protagonist_org", "antagonist_org", "neutral_org"),
    "PET": ("companion", "mascot", "antagonist_pet"),
    "BEAST": ("ally", "enemy", "mount", "monster"),
    "PLACE": ("core_scene", "recurring_scene", "backdrop"),
    "SKILL": ("protagonist_skill", "antagonist_skill", "support_skill"),
    "ITEM": ("key_item", "clue_item", "macguffin"),
    "TITLE": ("protagonist_title", "antagonist_title", "honorific"),
    "WORK": ("core_work", "referenced_work"),
}

ROLE_LABELS: dict[str, str] = {
    "protagonist": "主角",
    "antagonist": "反派",
    "supporting": "配角",
    "functional": "功能角色",
    "protagonist_faction": "主角阵营",
    "antagonist_faction": "反派阵营",
    "neutral_faction": "中立势力",
    "protagonist_org": "主角组织",
    "antagonist_org": "反派组织",
    "neutral_org": "中立组织",
    "companion": "伙伴宠物",
    "mascot": "萌宠",
    "antagonist_pet": "敌方灵宠",
    "ally": "友方妖兽",
    "enemy": "敌对妖兽",
    "mount": "坐骑",
    "monster": "凶兽",
    "core_scene": "核心场景",
    "recurring_scene": "常驻场景",
    "backdrop": "背景地点",
    "protagonist_skill": "主角功法",
    "antagonist_skill": "反派功法",
    "support_skill": "辅助功法",
    "key_item": "关键道具",
    "clue_item": "线索道具",
    "macguffin": "核心宝物",
    "protagonist_title": "主角称号",
    "antagonist_title": "反派称号",
    "honorific": "尊称",
    "core_work": "核心作品",
    "referenced_work": "引用作品",
}

KIND_LABELS: dict[str, str] = {
    "P": "人名", "SECT": "宗门/门派", "ORG": "组织/公司", "PET": "宠物",
    "BEAST": "妖兽/怪兽", "PLACE": "地名", "SKILL": "功法/技能",
    "ITEM": "法宝/道具", "TITLE": "称号", "WORK": "书名/剧名",
}

#: 槽位枚举 → 起名 API 的「中文筛选值」（naming/kinds.py 的 GENDER_OPTIONS/ERA_OPTIONS）。
#: unknown 映射为「中性」；xianxia 与 ancient 都映射为「古风」；None = 不限（不传该筛选）。
GENDER_TO_FILTER: dict[str, str] = {"male": "男", "female": "女", "unknown": "中性"}
ERA_TO_FILTER: dict[str, str] = {"modern": "现代", "ancient": "古风", "xianxia": "古风"}

#: 比对时把占位符替换成「不可比 token」：控制字符分隔，不含任何汉字/字母数字，
#: 归一化（normalize_text 去标点后）会消失；整串全是占位符 → 归一化为空串 → 不参与比较。
_NONCOMPARABLE = "\u2063"


class PlaceholderValidationError(ValueError):
    """L0 占位符硬校验失败：`errors` 是可读的逐条原因（供重试纠正段）。"""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("；".join(self.errors))


@dataclass
class SlotValidation:
    """一次 L0 校验的结果。"""

    errors: list[str] = field(default_factory=list)
    kept_slots: list[dict] = field(default_factory=list)
    dropped_slots: list[str] = field(default_factory=list)
    referenced: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------------------
# 基础解析
# ---------------------------------------------------------------------------

def find_placeholders(text: Any) -> list[str]:
    """按出现顺序返回合法占位符的 slot 名（含重复，如 ["P1","SECT1","P1"]）。"""
    return [f"{m.group(1)}{m.group(2)}" for m in PLACEHOLDER_RE.finditer(str(text or ""))]


def find_bad_placeholders(text: Any) -> list[str]:
    """返回不合法的「双花括号体」/裸花括号片段（用于 L0 语法报错）。"""
    raw = str(text or "")
    if not raw:
        return []
    bad: list[str] = []
    good_spans = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(raw)]
    for m in ANY_BRACE_RE.finditer(raw):
        if any(s <= m.start() and m.end() <= e for s, e in good_spans):
            continue
        bad.append(m.group(0))
    # 去掉合法与非法 `{{...}}` 后，若还剩孤立的 `{{` / `}}` 也记下
    stripped = ANY_BRACE_RE.sub("", raw)
    if "{{" in stripped or "}}" in stripped:
        bad.append("halves:{{/}}")
    return bad


def contains_placeholder(text: Any) -> bool:
    return bool(PLACEHOLDER_RE.search(str(text or "")))


def iter_text_values(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """递归展开任意 JSON 形态（模型 / dict / list），产出 (字段路径, 非空字符串)。"""
    if value is None:
        return
    if isinstance(value, str):
        if value.strip():
            yield path, value
        return
    if hasattr(value, "model_dump") and callable(value.model_dump):
        yield from iter_text_values(value.model_dump(), path)
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            if key == "name_slots":
                continue  # 槽位规格本身不是正文文本
            child_path = f"{path}.{key}" if path else str(key)
            yield from iter_text_values(child, child_path)
        return
    if isinstance(value, (list, tuple)):
        for idx, child in enumerate(value):
            yield from iter_text_values(child, f"{path}[{idx}]")
        return


def extract_referenced_slots(payload: Any) -> set[str]:
    """payload 所有文本里引用到的合法 slot 集合。"""
    out: set[str] = set()
    for _path, text in iter_text_values(payload):
        out.update(find_placeholders(text))
    return out


def parse_name_slots(raw: Any) -> list[dict] | None:
    """解析 DB 里的 `name_slots_json` / LLM 的 `name_slots`。

    - None / "" → None（旧行：跳过占位符校验，不显示）；
    - JSON 字符串 → 解析成 list；
    - 其它类型 → 抛 PlaceholderValidationError。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            raise PlaceholderValidationError(["name_slots 不是合法 JSON"]) from None
    if not isinstance(raw, list):
        raise PlaceholderValidationError(["name_slots 必须是数组"])
    return raw


# ---------------------------------------------------------------------------
# 槽位规格校验
# ---------------------------------------------------------------------------

def slot_spec_errors(slots: Iterable[Any]) -> list[str]:
    """校验 name_slots 的字段与枚举（不含「是否被文本引用」，那条由 payload 校验管）。"""
    errors: list[str] = []
    seen: set[str] = set()
    for idx, spec in enumerate(slots or []):
        where = f"name_slots[{idx}]"
        if not isinstance(spec, Mapping):
            errors.append(f"{where} 不是对象")
            continue
        extra = sorted(set(spec.keys()) - set(SLOT_FIELDS))
        if extra:
            errors.append(f"{where} 含未知字段：{'、'.join(extra)}")
        missing = [f for f in ("slot", "kind", "role") if not str(spec.get(f) or "").strip()]
        if missing:
            errors.append(f"{where} 缺必填字段：{'、'.join(missing)}")
        slot = str(spec.get("slot") or "").strip()
        kind = str(spec.get("kind") or "").strip().upper()
        match = SLOT_NAME_RE.match(slot)
        if not match:
            errors.append(f"{where}.slot={slot!r} 不是合法占位符名（应为 KIND+序号，如 P1/SECT2）")
        elif kind and kind != match.group(1):
            errors.append(
                f"{where}.slot 前缀 {match.group(1)} 与 kind={kind} 不一致"
            )
        if kind and kind not in KINDS:
            errors.append(f"{where}.kind={kind!r} 不在 10 类占位符内")
        elif kind and match:
            allowed = ROLES_BY_KIND.get(kind, ())
            role = str(spec.get("role") or "").strip()
            if role and role not in allowed:
                errors.append(
                    f"{where}.role={role!r} 非法（{kind} 允许：{', '.join(allowed)}）"
                )
        gender = spec.get("gender")
        if gender is not None and str(gender) not in GENDERS:
            errors.append(f"{where}.gender={gender!r} 非法（允许：{'/'.join(GENDERS)} 或 null）")
        era = spec.get("era")
        if era is not None and str(era) not in ERAS:
            errors.append(f"{where}.era={era!r} 非法（允许：{'/'.join(ERAS)} 或 null）")
        tone = spec.get("tone")
        if tone is not None:
            if not isinstance(tone, (list, tuple)) or not all(
                isinstance(t, str) and t.strip() for t in tone
            ):
                errors.append(f"{where}.tone 必须是字符串数组或 null")
        count = spec.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            errors.append(f"{where}.count={count!r} 必须是 ≥1 的整数")
        if slot:
            if slot in seen:
                errors.append(f"{where}.slot={slot} 重复定义")
            seen.add(slot)
    return errors


# ---------------------------------------------------------------------------
# title（工作标题）规则
# ---------------------------------------------------------------------------

_TITLE_FORBIDDEN = ("《", "》")


def validate_title(title: Any) -> list[str]:
    """title 是「工作标题」：零占位符、不得含书名号、不得含未占位专名（启发式）。"""
    text = str(title or "").strip()
    if not text:
        return ["title 为空"]
    errors: list[str] = []
    if find_placeholders(text) or find_bad_placeholders(text) or "{{" in text:
        errors.append("title 不得包含占位符（书名请用 {{WORK1}} 放到正文/slots 里）")
    if any(ch in text for ch in _TITLE_FORBIDDEN):
        errors.append("title 不得包含书名号《》（书名在起名阶段用 {{WORK1}} 选）")
    # 注意：姓氏启发式只用于 L2 软告警——「王牌」「江南」这类合法主题词也会命中
    # 姓氏表，放进 L0 硬拒会误杀；title 硬校验只用结构性的后缀/引号抽取。
    suspects = suspected_unplaced_names(text, include_surname=False)
    if suspects:
        errors.append(f"title 疑似含未占位专名：{'、'.join(suspects[:5])}（请改用主题短语）")
    return errors


# ---------------------------------------------------------------------------
# L2 软校验：未占位专名启发式（只警告不拦）
# ---------------------------------------------------------------------------

def _surname_chars(limit: int = 120) -> set[str]:
    """常见姓氏表（按权重的 Top N，取 naming 词库；加载失败降级为空集）。"""
    try:
        from .banks import weights

        surnames = weights().get("surnames") or {}
        ordered = sorted(surnames.items(), key=lambda kv: -float(kv[1] or 0))
        return {str(k) for k, _ in ordered[:limit] if k}
    except Exception:  # noqa: BLE001  词库不可用时退回内置少量常见姓
        return set("王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤")


_SURNAME_HEURISTIC_RE = re.compile(r"[\u4e00-\u9fff]{2,3}")


def suspected_unplaced_names(text: Any, *, include_surname: bool = True) -> list[str]:
    """启发式找「未占位专名」：后缀型专名/引号名 + 常见姓 + 2–3 字人名。

    只做 L2 告警，绝不阻断（中文无词边界，误报会误杀合法描述）。
    `include_surname=False` 时只保留结构性抽取（后缀/书名号/引号），用于 title 硬校验。
    """
    raw = str(text or "")
    if not raw.strip():
        return []
    found: list[str] = []
    try:
        from ..drama.proper_collision import extract_names_from_text

        for row in extract_names_from_text(raw, source="l2"):
            name = str(row.get("name") or "").strip()
            if name and 2 <= len(name) <= 12 and name not in found:
                found.append(name)
    except Exception:  # noqa: BLE001  抽取器不可用只少一种告警来源
        pass
    if not include_surname:
        return found
    surnames = _surname_chars()
    # 只对「像人名的 2–3 字连续串」做姓氏启发式；已抽到的后缀名不重复报
    for m in _SURNAME_HEURISTIC_RE.finditer(raw):
        token = m.group(0)
        if len(token) < 2 or token[0] not in surnames:
            continue
        if token in found:
            continue
        # 排除「第一/第二…」这类明显不是人名的序号词与常见虚词组合
        if token[0] in "第":
            continue
        found.append(token)
    return found


def lint_payload(payload: Any, slots: list[dict] | None) -> list[str]:
    """L2 软校验：扫所有文本里的未占位专名，返回告警列表（不抛错）。

    `slots` 为 None（旧行）时直接返回空——旧条目不追溯。
    """
    if slots is None:
        return []
    warnings: list[str] = []
    seen: set[str] = set()
    for path, text in iter_text_values(payload):
        for name in suspected_unplaced_names(text):
            if name in seen:
                continue
            seen.add(name)
            warnings.append(f"疑似未占位专名「{name}」（字段：{path or 'unknown'}）")
    return warnings


# ---------------------------------------------------------------------------
# L0 总校验
# ---------------------------------------------------------------------------

def validate_payload(
    payload: Any,
    slots: Any,
    *,
    check_title: bool = True,
) -> SlotValidation:
    """L0 硬校验（占位符语法 / 一一对应 / 枚举 / title 规则）。

    - 未引用的 slot 自动裁掉（放进 `dropped_slots`，不整条拒）；
    - 文本引用了但 slots 里没有的 slot → 错误；
    - 返回 kept_slots（裁剪后的规格），调用方用 `apply_validation` 写回模型。
    """
    if hasattr(payload, "model_dump") and callable(payload.model_dump):
        payload = payload.model_dump()
    spec_errors: list[str] = []
    slot_list: list[dict] = []
    if slots is None:
        # 旧行路径：调用方应在入口跳过；到这里按「空规格 + 文本不得含占位符」处理
        slot_list = []
    elif isinstance(slots, (list, tuple)):
        slot_list = [dict(s) if isinstance(s, Mapping) else s for s in slots]
    else:
        spec_errors.append("name_slots 必须是数组")
    spec_errors.extend(slot_spec_errors(slot_list))

    syntax_errors: list[str] = []
    referenced: set[str] = set()
    for path, text in iter_text_values(payload):
        for bad in find_bad_placeholders(text):
            syntax_errors.append(f"{path or 'unknown'} 含非法占位符语法：{bad}")
        referenced.update(find_placeholders(text))

    if check_title and isinstance(payload, Mapping):
        title = payload.get("title")
        if title is not None:
            syntax_errors.extend(validate_title(title))

    slot_names = {
        str(s.get("slot") or "").strip() for s in slot_list if isinstance(s, Mapping)
    }
    unknown_refs = sorted(r for r in referenced if r not in slot_names)
    ref_errors = [
        f"文本引用了未在 name_slots 声明的占位符：{', '.join(unknown_refs)}"
    ] if unknown_refs else []

    kept: list[dict] = []
    dropped: list[str] = []
    for spec in slot_list:
        if not isinstance(spec, Mapping):
            continue
        name = str(spec.get("slot") or "").strip()
        if name in referenced:
            kept.append(dict(spec))
        elif name:
            dropped.append(name)

    errors = [*spec_errors, *syntax_errors, *ref_errors]
    return SlotValidation(
        errors=errors, kept_slots=kept, dropped_slots=dropped, referenced=referenced,
    )


def apply_validation(target: Any, validation: SlotValidation) -> None:
    """把裁剪后的 slots 写回模型/dict（`name_slots` 字段）。"""
    if isinstance(target, Mapping):
        target["name_slots"] = validation.kept_slots  # type: ignore[index]
    else:
        setattr(target, "name_slots", validation.kept_slots)


# ---------------------------------------------------------------------------
# 渲染 / 保留校验
# ---------------------------------------------------------------------------

def render_text(text: Any, mapping: Mapping[str, str], *, missing: str = "keep") -> str:
    """把 `{{SLOT}}` 替换为 mapping 里的真名。

    - 名字按 `str` 原样插入；缺失时 `missing="keep"` 保留占位符、
      `"empty"` 替换为空串、`"raise"` 抛 PlaceholderValidationError。
    """
    raw = str(text or "")

    def _sub(m: re.Match) -> str:
        token = m.group(0)
        slot = f"{m.group(1)}{m.group(2)}"
        if slot in mapping:
            return str(mapping[slot])
        if token in mapping:
            return str(mapping[token])
        if missing == "empty":
            return ""
        if missing == "raise":
            raise PlaceholderValidationError([f"缺少槽位名称：{token}"])
        return token

    return PLACEHOLDER_RE.sub(_sub, raw)


def render_payload(payload: Any, mapping: Mapping[str, str], *, missing: str = "keep") -> Any:
    """递归渲染整个 payload（str/dict/list；pydantic 模型先 model_dump）。"""
    if isinstance(payload, str):
        return render_text(payload, mapping, missing=missing)
    if hasattr(payload, "model_dump") and callable(payload.model_dump):
        return render_payload(payload.model_dump(), mapping, missing=missing)
    if isinstance(payload, Mapping):
        return {
            k: (v if k == "name_slots" else render_payload(v, mapping, missing=missing))
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [render_payload(v, mapping, missing=missing) for v in payload]
    return payload


def check_slots_preserved(before: Any, after: Any) -> list[str]:
    """LLM 下游改写后的 slot 保留校验：原引用不许丢、不许凭空新增、语法不许坏。

    只比对占位符集合（返回错误列表；`before` 可为模型或 dict）。
    """
    before_texts = [t for _p, t in iter_text_values(before)]
    after_texts = [t for _p, t in iter_text_values(after)]
    before_refs: set[str] = set()
    after_refs: set[str] = set()
    errors: list[str] = []
    for text in before_texts:
        before_refs.update(find_placeholders(text))
    for text in after_texts:
        bad = find_bad_placeholders(text)
        if bad:
            errors.append(f"改写后出现非法占位符语法：{'、'.join(bad[:3])}")
        after_refs.update(find_placeholders(text))
    lost = sorted(before_refs - after_refs)
    added = sorted(after_refs - before_refs)
    if lost:
        errors.append(f"改写后丢失占位符：{', '.join(lost)}")
    if added:
        errors.append(f"改写后新增了未授权占位符：{', '.join(added)}")
    return errors


# ---------------------------------------------------------------------------
# 比对归一化 / 长度估算
# ---------------------------------------------------------------------------

def normalize_for_comparison(text: Any) -> str:
    """比对前把占位符替换成不可比 token（空串）。

    `{{P1}}` 之类的文本在不同新条目里完全相同；不归一会让 elements_hash、
    要素重合、主题去重 key 全部互相撞车（把新条目误判为彼此重复）。
    全占位符的文本归一化为空串，调用方（相似度/重合）应把空串跳过。
    """
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = PLACEHOLDER_RE.sub(_NONCOMPARABLE, raw)
    return cleaned.replace(_NONCOMPARABLE, "")


def estimate_rendered_length(text: Any) -> int:
    """渲染后长度估算：文本长度 − 3 × 占位符出现次数（`{{P1}}` 6 字符 → ≈3 字名）。"""
    raw = str(text or "")
    count = len(find_placeholders(raw))
    return max(0, len(raw) - 3 * count)


# ---------------------------------------------------------------------------
# 起名 API 参数映射（把槽位规格翻译成 /api/naming/generate 的筛选值）
# ---------------------------------------------------------------------------

def slot_kind(slot: Mapping[str, Any]) -> str:
    """从规格取 kind（优先 kind 字段，其次从 slot 前缀推）。"""
    kind = str(slot.get("kind") or "").strip().upper()
    if kind:
        return kind
    m = SLOT_NAME_RE.match(str(slot.get("slot") or "").strip())
    return m.group(1) if m else ""


def _kind_tone_vocab(kind: str) -> tuple[str, ...]:
    """该 kind 的合法 tone 词表（来自 naming.kinds.filter_options / TONE_VOCAB）。

    `POST /api/naming/generate` 的 tone 只收**单个**字符串且在词表内；灵感里的 tone
    是模型写的 1–3 个气质词（可能不在词表，如 PLACE 的「孤绝」），必须过滤后再传。
    词库加载失败返回空（调用方不传 tone，不让整单失败）。
    """
    try:
        from . import kinds as naming_kinds

        options = naming_kinds.filter_options(kind)
        vocab = options.get("tone") if isinstance(options, dict) else None
        if not vocab:
            vocab = naming_kinds.tone_vocab(kind)
        return tuple(str(v) for v in (vocab or ()))
    except Exception:  # noqa: BLE001
        return ()


def slots_to_naming_params(slot: Mapping[str, Any]) -> dict[str, Any]:
    """槽位规格 → 可直接喂给 `POST /api/naming/generate` 的参数。

    返回 `{kind, count, gender?, era?, tone?}`：
    - gender/era 输出**中文筛选值**（与 naming/kinds.py 的 GENDER_OPTIONS/ERA_OPTIONS 对齐）：
      male→男 / female→女 / unknown→中性；modern→现代 / ancient→古风 / xianxia→古风；
      null/缺省 → 不传该筛选；
    - tone 只收单个字符串且必须在该 kind 的固定词表（`naming.kinds.filter_options` /
      `TONE_VOCAB` 动态判断）：从槽位 tone 数组里取**第一个合法值**；没有合法值/未提供
      → 不传 tone（不传非法值，避免 generate 400）。
    """
    kind = slot_kind(slot)
    params: dict[str, Any] = {
        "kind": kind,
        "count": int(slot.get("count") or 1),
    }
    gender = slot.get("gender")
    if gender is not None and str(gender) in GENDER_TO_FILTER:
        params["gender"] = GENDER_TO_FILTER[str(gender)]
    era = slot.get("era")
    if era is not None and str(era) in ERA_TO_FILTER:
        params["era"] = ERA_TO_FILTER[str(era)]
    tone = slot.get("tone")
    if isinstance(tone, (list, tuple)) and tone:
        vocab = _kind_tone_vocab(kind)
        for value in tone:
            text = str(value)
            if text in vocab:
                params["tone"] = text
                break
    return params


def slot_label(slot: Mapping[str, Any]) -> str:
    """占位符 chip 的人读标签（例：`待命名·主角（女·古风）`）。"""
    role = str(slot.get("role") or "")
    kind = slot_kind(slot)
    name = ROLE_LABELS.get(role) or KIND_LABELS.get(kind) or kind
    bits: list[str] = []
    gender = slot.get("gender")
    if gender in GENDER_TO_FILTER:
        bits.append({"male": "男", "female": "女", "unknown": "中性"}[str(gender)])
    era = slot.get("era")
    if era in ERA_TO_FILTER:
        bits.append(ERA_TO_FILTER[str(era)])
    suffix = f"（{'·'.join(bits)}）" if bits else ""
    return f"待命名·{name}{suffix}"

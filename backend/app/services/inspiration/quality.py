"""W452：灵感内容质量——确定性校验（零 LLM）+ LLM 编辑审校（audit/rewrite/re-audit）。

设计依据：`/opt/audio-book/verify/w451/report.md` §1（内容规范）、§2（反模板）、
§4（生成后质检）。三层口径：

1. **确定性校验**（`check_deterministic`，纯函数、零成本、可单测）：HTML / 禁用句式 /
   连续同开头 / 内部统计词 / 占位符密度 / 字段长度与完整性 / 数值一致 / story_arc
   结构 / 单点事件标长集数 / 画幅固定。失败抛 `QualityError`，复用到 distill 现有的
   2 次纠正重试（不额外增加 LLM 调用）。
2. **LLM 编辑审校**（`audit_card`，每卡 1 次必经）：逻辑/可信/文风/标题吸引力与诚信/
   长线目标；输出 `QaVerdict`。预算 4000 → 截断升档 6000。
3. **重写 + 复审**（`rewrite_card` + `reaudit_card`）：只有 must_fix 才重写 1 次（预算
   10000/14000），复审 1 次（3000/6000）。每卡最多 3 次 QA 调用，最多重写 1 次；
   冻结字段清单见 `WRITABLE_CARD_FIELDS` / `WRITABLE_ARC_FIELDS`。

成本纪律（W446/W447 教训）：reasoning 模型会先吃掉大量输出预算，所有预算都留足
并带「截断 → 升档一次」；**升档不追加「请精简」纠正段**（预算问题重复原 prompt）。
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from pydantic import BaseModel, Field

from ...ai.base import BaseLLMProvider, LLMTruncatedError
from ..naming.placeholders import estimate_rendered_length
from . import prompts as prompts_mod
from .types import DistilledInspiration, InspirationError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 预算（§4.5，Chief 已拍板）
# ---------------------------------------------------------------------------

#: 首次审校输出预算（W458：当前激活模型是 reasoning 模型，4000/6000 会被思考
#: 吃满并返回空回复「whole output spent on reasoning」；按实测给到 8000/12000）
QA_AUDIT_MAX_TOKENS = 8000
QA_AUDIT_MAX_TOKENS_CEILING = 12000
#: 重写与 distill 同级预算（要吐整卡）
QA_REWRITE_MAX_TOKENS = 12000
QA_REWRITE_MAX_TOKENS_CEILING = 16000
#: 复审只复核原 must_fix 项，预算可以更低，但 reasoning 仍需留余量
QA_REAUDIT_MAX_TOKENS = 8000
QA_REAUDIT_MAX_TOKENS_CEILING = 12000
#: 每卡最多 QA 调用次数（audit + rewrite + re-audit）
MAX_QA_CALLS = 3

#: 占位符密度（§1.1 第 5 条 / §4.2）
#: W458：24 会把正常写法（一张卡 3–4 个角色/组织 × 多字段）误杀，放宽到 32；
#: prompt 仍引导精简，真正极端（一句话铺开十几个人名）才拒。
MAX_PLACEHOLDERS_PER_CARD = 32
#: 短字段（logline/hook）本身字数少，按 han/40 算只给 2 个名额，与正常写法冲突
#: （W458 两次重试仍被拒），这里单独给固定上限 4。
FIELD_PLACEHOLDER_CAP: dict[str, int] = {"logline": 4, "hook": 4}
#: 其余字段的占位符名额：至少 3 个，长字段随字数放宽
MIN_PLACEHOLDERS_PER_FIELD = 3
#: 字段长度容差（W458：只超 2 字就拒整卡不合理，按 ±10% 放行）
LEN_TOLERANCE_RATIO = 0.1
#: 两个占位符之间至少要有几个汉字（§4.2 的检查口径取 3；prompt 里要求 6 作为写作目标）
MIN_PLACEHOLDER_GAP = 3
#: W456：两个占位符之间只隔一个**连接词/介词**也算合规（`{{P1}}在{{PLACE1}}里…`
#: 是自然中文，不是「连着点名」）。只放行功能词，名词/动词短语仍要够字数。
PLACEHOLDER_GAP_CONNECTORS: frozenset[str] = frozenset({
    "在", "从", "到", "于", "把", "拿", "用", "对", "向", "跟", "和", "与", "给",
    "替", "往", "朝", "冲", "至", "为", "被", "让", "叫", "将", "同", "去", "来",
    "进", "出", "回", "住", "靠", "守", "连", "接", "送", "带", "领", "追", "拦",
    "堵", "拽", "拖", "推", "抱", "扶", "按", "踩", "逼", "劝", "请", "等", "比",
    # 双字及以上连接/趋向补语
    "正在", "还在", "已在", "回到", "来到", "走向", "走近", "走进", "住进", "守在",
    "靠在", "坐在", "站在", "藏在", "躺在", "住在", "离开", "进了", "出了", "到了",
    "送往", "交给", "递给", "领进", "拖进", "带进", "推进", "拽进", "逼进", "堵在",
    "拦在", "守在", "等在", "堵住", "拦住", "追着", "跟着", "对着", "找上", "送进",
})
#: 同一句最多几个占位符
MAX_PLACEHOLDERS_PER_SENTENCE = 2

#: 字段长度区间（§1.2 表格；单位：按渲染后估算的字数）
TITLE_LEN = (6, 20)
THEME_LEN = (1, 40)
LOGLINE_LEN = (30, 90)
HOOK_LEN = (20, 60)
PROTAGONIST_LEN = {
    "identity": (12, 80),
    "desire": (12, 80),
    "obstacle": (12, 80),
    "golden_finger": (20, 100),
}
RHYTHM_LEN = (20, 160)
NOVEL_THEME_LEN = (300, 800)
VISUAL_REFS_LEN = (20, 400)

#: visual_refs 至少覆盖几类元素（场景/光源/服化道/色彩/镜头）
VISUAL_REF_CLASSES = ("场景", "光源", "服化道", "色彩", "镜头")
MIN_VISUAL_REF_CLASSES = 3

# ---------------------------------------------------------------------------
# 正则表（§2.1）
# ---------------------------------------------------------------------------

PLACEHOLDER_RE = re.compile(r"\{\{[A-Z]{1,6}\d+\}\}")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
#: 占位符之间的标点/空白不算正文（判断间隔时先剔掉）
_GAP_NOISE_RE = re.compile(r"[\s，。、；：！？…—·,.!?;:\"'“”‘’()（）《》【】\[\]]")


def _gap_text(between: str) -> str:
    """两个占位符之间的「正文」（剔掉标点与空白）。"""
    return _GAP_NOISE_RE.sub("", between or "").strip()


def _placeholder_gap_ok(between: str) -> bool:
    """W456 口径：占位符间隔是否合规。

    - 中间有 ≥ `MIN_PLACEHOLDER_GAP` 个汉字 → 合规；
    - 中间只有一个/两个**连接词或介词**（`在`/`从`/`到`/`给`/`正在`…）→ 合规
      （`{{P1}}在{{PLACE1}}里…` 是自然中文，不该被当成「连着点名」误杀）；
    - 直接相连，或只有一个名词/动词短语（如「老王」）→ 违规。
    """
    gap = _gap_text(between)
    if not gap:
        return False
    if han_count(gap) >= MIN_PLACEHOLDER_GAP:
        return True
    return han_count(gap) >= 1 and gap in PLACEHOLDER_GAP_CONNECTORS
_WS_RE = re.compile(r"[ \t\u3000]+")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_HTML_RESIDUAL_RE = re.compile(r"<[a-zA-Z/][^>]*>")

#: 禁用句式（字段 → [(规则名, 正则, 修正方向)]）
FORBIDDEN_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str], str], ...]] = {
    "theme": (
        ("以「被」开头", re.compile(r"^\s*被"), "用身份/物件/动作/困境起笔，不要「被…」句式"),
        ("「被…后/那日」公式", re.compile(r"^\s*被.{1,20}(后|那日|那夜|那天)"),
         "改成目标、期限或悬念起笔"),
        ("空泛口号", re.compile(r"逆袭|打脸|走上(人生)?巅峰|人生赢家|所有人刮目相看"),
         "写具体目标/代价，不写口号"),
    ),
    "logline": (
        ("「被…后」公式", re.compile(r"^\s*被.{1,20}(后|那日|那夜|那天)"),
         "改成具体主角+目标+阻碍+时限起笔"),
        ("空泛口号", re.compile(r"逆袭|打脸|走上(人生)?巅峰|人生赢家|所有人刮目相看"),
         "用具体动作与代价替换口号词"),
    ),
    "hook": (
        ("以时长前缀开头", re.compile(r"^\s*(前|开场|开头)\s*[3三]\s*秒"),
         "直接写画面/声音/对白，不要「前3秒」这类时长前缀"),
        ("「被…后/那日」公式", re.compile(r"^\s*被.{1,20}(后|那日|那夜|那天)"),
         "写一个可拍的当下画面"),
    ),
    "novel.theme": (
        ("「每N集」机械重复", re.compile(r"每\s*[0-9一二三四五六七八九十百两]+\s*(集|章)"),
         "用具体段落写事件推进，不写「每N集一次」"),
        ("空泛口号", re.compile(r"逆袭|打脸|走上(人生)?巅峰|人生赢家|所有人刮目相看"),
         "结尾停在动作/悬疑上，不写总结金句"),
        ("梗概式总结", re.compile(r"(历经|最终|从此)[^。！？]{0,20}(拿回|成功|逆袭|走上)"),
         "改成场景/动作/对白"),
    ),
    "rhythm": (
        ("「每N集」机械重复", re.compile(r"每\s*[0-9一二三四五六七八九十百两]+\s*(集|章)"),
         "按 story_arc 的阶段写「第N–M集：…」"),
    ),
    "protagonist.identity": (
        ("占位符破折号起手", re.compile(r"^\s*\{\{P\d+\}\}\s*[—–-]{1,2}"),
         "写成「在…的{{P1}}，…」：职业+年资+一个可看见的细节"),
    ),
    "title": (
        ("「被X的Y」形态", re.compile(r"^被.+的.+$"), "改成目标期限/物件悬念/身份反差"),
        ("「被X那日」形态", re.compile(r"^被.+那(日|夜|天)"), "改成目标期限/物件悬念/身份反差"),
    ),
}

#: 标题党词（`最` 只在明确夸张搭配时判，避免误伤「最后/最近」）
TITLE_CLICKBAIT_RE = re.compile(
    r"震惊|史上|全网|第一|惊天|封神|看哭|跪了|不敢信|想不到|炸了|"
    r"最强|最狠|最美|最牛|最厉害|最火|最猛|最惨|最爽"
)
TITLE_BANNED_CHARS = ("！", "!")
ELLIPSIS_RE = re.compile(r"…{2,}|\.{6,}")

#: 内部元语言/统计词（不得出现在读者可见正文）
INTERNAL_STAT_RE = re.compile(
    r"在榜样本|同形态中位|top\s*\d+|换手率|反证条件|需求格|热度分位|"
    r"上新占比|来源数|条目数|月票总和|统计口径|单源配额|月票"
)
SNAKE_CASE_RE = re.compile(r"\b[a-z]{2,}_[a-z_]{1,}\b")

#: 公共正文里出现「N集/N章」时不得超出目标规模
_COUNT_UNIT_RE = re.compile(r"([0-9]+)\s*(集|章)")

_NUM_UNIT_RE = re.compile(
    r"([0-9]+|[零一二三四五六七八九十百千两]+)\s*(年|岁|个月|天|小时|分钟|秒)"
)
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "两": 2}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
#: 数值一致性扫描字段（novel 正文里有「半年前」「三天后」这类叙事时间，故意不扫）
CONSISTENCY_FIELDS = ("protagonist.identity", "protagonist.golden_finger",
                      "protagonist.desire")
#: 只比较「人的年资/期限/时长」类单位；集/章/次属于结构数值，另由结构校验管
CONSISTENCY_UNITS = ("年", "个月", "天", "小时", "分钟", "秒")

_STORY_ARC_KEYS = ("endgame_goal", "stakes", "escalation", "why_this_length")
_STAGE_KEYS = ("goal", "opponent_move", "cost", "turn")
_DASH_RE = re.compile(r"[–—−~～－]")
_RANGE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")


# ---------------------------------------------------------------------------
# 违规项与错误类型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Violation:
    """一条确定性校验违规（写纠正段与日志用）。"""

    rule: str
    field: str
    detail: str
    fix: str = ""

    def __str__(self) -> str:  # 给 prompt/日志用的一行文本
        text = f"{self.field}：{self.detail}（{self.rule}）"
        return text + (f" → {self.fix}" if self.fix else "")


class QualityError(InspirationError):
    """内容质量未通过确定性校验（触发 distill 的纠正重试）。"""

    def __init__(self, violations: Iterable[Violation]):
        self.violations = list(violations)
        self.violation_fields = sorted({v.field for v in self.violations})
        message = "内容质量未通过：" + "；".join(str(v) for v in self.violations[:12])
        if len(self.violations) > 12:
            message += f"；…另有 {len(self.violations) - 12} 条"
        super().__init__(message)


# ---------------------------------------------------------------------------
# 字段读写 / HTML 清洗
# ---------------------------------------------------------------------------

_PLAIN_FIELDS = (
    "title", "logline", "theme", "hook", "rhythm",
    "platform_advice", "monetization_advice",
)
_PROTAGONIST_FIELDS = ("identity", "desire", "obstacle", "golden_finger")
#: 字段路径的根名 → 卡上真实字段名（§4.2 表的路径用 `protagonist.` / `novel.` /
#: `drama.` 这些短名，卡里存的是 `protagonist_json` / `novel_payload` /
#: `drama_payload`）。漏了这个映射，人物四要素与小说正文的校验会全部静默跳过。
_ROOT_ALIASES: dict[str, str] = {
    "protagonist": "protagonist_json",
    "novel": "novel_payload",
    "drama": "drama_payload",
    "story_arc": "story_arc",
}


def _as_mapping(value: Any) -> dict:
    return value if isinstance(value, Mapping) else {}


def _get_text(card: Any, path: str) -> str:
    if path in _PLAIN_FIELDS:
        return str(getattr(card, path, "") or "")
    root, _, leaf = path.partition(".")
    holder = _as_mapping(getattr(card, _ROOT_ALIASES.get(root, root), None))
    return str(holder.get(leaf) or "")


def _set_text(card: Any, path: str, value: str) -> None:
    if path in _PLAIN_FIELDS:
        setattr(card, path, value)
        return
    root, _, leaf = path.partition(".")
    holder = getattr(card, _ROOT_ALIASES.get(root, root), None)
    if isinstance(holder, dict):
        holder[leaf] = value


def _story_arc(card: Any) -> dict:
    arc = getattr(card, "story_arc", None)
    return dict(arc) if isinstance(arc, Mapping) else {}


def story_arc_texts(card: Any) -> list[tuple[str, str]]:
    """story_arc 里所有自由文本（含各阶段字段），返回 [(路径, 文本)]。"""
    arc = _story_arc(card)
    if not arc:
        return []
    out: list[tuple[str, str]] = []
    for key in _STORY_ARC_KEYS:
        out.append((f"story_arc.{key}", str(arc.get(key) or "")))
    stages = arc.get("stages")
    if isinstance(stages, list):
        for idx, stage in enumerate(stages):
            if not isinstance(stage, Mapping):
                continue
            for key in _STAGE_KEYS:
                out.append((f"story_arc.stages[{idx}].{key}", str(stage.get(key) or "")))
    return out


def public_texts(card: Any) -> list[tuple[str, str]]:
    """全部读者可见的自由文本（不含 inference_notes/scores 等内部字段）。"""
    out = [(f, _get_text(card, f)) for f in _PLAIN_FIELDS]
    for f in _PROTAGONIST_FIELDS:
        out.append((f"protagonist.{f}", _get_text(card, f"protagonist.{f}")))
    out.append(("novel.theme", _get_text(card, "novel.theme")))
    out.append(("novel.notes", _get_text(card, "novel.notes")))
    out.append(("drama.visual_refs", _get_text(card, "drama.visual_refs")))
    out.extend(story_arc_texts(card))
    return out


def strip_html(text: str) -> str:
    """剥离 HTML 标签（保留标签内文本），并压缩多余空白。"""
    if not text:
        return text
    cleaned = _HTML_TAG_RE.sub("", str(text))
    cleaned = cleaned.replace("&nbsp;", " ").replace("&amp;", "&")
    return _WS_RE.sub(" ", cleaned).strip()


def sanitize_card(card: Any) -> list[str]:
    """就地清洗 HTML 与首尾/多余空白，返回被改动的字段路径。

    只做 HTML 剥离与空白压缩：**不动占位符、不动数值、不改 name_slots**，
    保证 W398/W441 的输入不被污染（§4.2 末段口径）。
    """
    changed: list[str] = []
    for path, text in public_texts(card):
        if not text:
            continue
        cleaned = strip_html(text)
        if cleaned != text.strip():
            _set_stage_or_field(card, path, cleaned)
            changed.append(path)
    if changed:
        logger.warning("[inspiration] 正文含 HTML/异常空白，已剥离：%s", ",".join(changed))
    return changed


def _set_stage_or_field(card: Any, path: str, value: str) -> None:
    if path.startswith("story_arc.stages["):
        match = re.match(r"story_arc\.stages\[(\d+)\]\.(\w+)", path)
        if not match:
            return
        arc = getattr(card, "story_arc", None)
        if not isinstance(arc, dict):
            return
        stages = arc.get("stages")
        idx = int(match.group(1))
        if isinstance(stages, list) and 0 <= idx < len(stages) and isinstance(stages[idx], dict):
            stages[idx][match.group(2)] = value
        return
    if path.startswith("story_arc."):
        arc = getattr(card, "story_arc", None)
        if isinstance(arc, dict):
            arc[path.split(".", 1)[1]] = value
        return
    _set_text(card, path, value)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def han_count(text: str) -> int:
    return len(_HAN_RE.findall(text or ""))


def rendered_len(text: str) -> int:
    """按渲染后长度估算（占位符按约 3 字/个折算）。"""
    return estimate_rendered_length(str(text or "").strip())


def opener_of(text: str, size: int) -> str:
    """去掉占位符与标点后的前 `size` 个汉字（连续同开头检测用）。"""
    plain = PLACEHOLDER_RE.sub("", str(text or ""))
    return "".join(_HAN_RE.findall(plain))[:size]


def _normalize_plain(text: str) -> str:
    plain = PLACEHOLDER_RE.sub("", str(text or ""))
    return "".join(_HAN_RE.findall(plain))


def _bigrams(text: str) -> set[str]:
    plain = _normalize_plain(text)
    return {plain[i:i + 2] for i in range(len(plain) - 1)}


def _cn_to_number(token: str) -> int | None:
    if not token:
        return None
    if token.isdigit():
        return int(token)
    total, number = 0, 0
    for ch in token:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            total += (number or 1) * unit
            number = 0
        else:
            return None
    return total + number


#: 规模表述（「30 集」「三十集」「60章」「六十章」）；W458：接受中文数字
_SCALE_RE = re.compile(r"([0-9]+|[零一二三四五六七八九十百千两]+)\s*([集章])")


def _mentions_scale(text: str, target: int, unit: str) -> bool:
    """文本里是否用阿拉伯数字或中文数字写出了目标集数/章数。"""
    for token, found_unit in _SCALE_RE.findall(text or ""):
        if found_unit == unit and _cn_to_number(token) == target:
            return True
    return False


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if float(value).is_integer() else None
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _range_of(stage: Mapping[str, Any]) -> tuple[int, int] | None:
    raw = _DASH_RE.sub("-", str(stage.get("range") or "")).replace(" ", "").strip()
    match = _RANGE_RE.match(raw)
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if start <= 0 or end < start:
        return None
    return start, end


def split_sentences(text: str) -> list[str]:
    return [s for s in re.split(r"[。！？；\n]", text or "") if s.strip()]


# ---------------------------------------------------------------------------
# 确定性校验（§4.2）
# ---------------------------------------------------------------------------


def check_deterministic(
    card: Any, recent_items: Iterable[Any] | None = None,
) -> list[Violation]:
    """跑 §4.2 全表，返回违规清单（空 = 通过；调用方抛 QualityError）。

    调用前应已执行 `sanitize_card`（HTML 剥离）；本函数仍会检查残留标签。
    """
    violations: list[Violation] = []
    violations += _check_html(card)
    violations += _check_forbidden_patterns(card)
    violations += _check_recent_openers(card, recent_items or [])
    violations += _check_internal_language(card)
    violations += _check_placeholder_density(card)
    violations += _check_lengths(card)
    violations += _check_numeric_consistency(card)
    violations += _check_scale(card)
    violations += _check_story_arc(card)
    violations += _check_title(card)
    return violations


def _check_html(card: Any) -> list[Violation]:
    out = []
    for path, text in public_texts(card):
        if text and _HTML_RESIDUAL_RE.search(text):
            out.append(Violation(
                "HTML 标签", path, "正文含 HTML 标签", "输出纯文本，不带任何标签",
            ))
    return out


def _check_forbidden_patterns(card: Any) -> list[Violation]:
    out: list[Violation] = []
    for path, rules in FORBIDDEN_PATTERNS.items():
        text = _get_text(card, path)
        if not text:
            continue
        for rule, pattern, fix in rules:
            match = pattern.search(text)
            if match:
                out.append(Violation(rule, path, f"命中「{match.group(0)[:24]}」", fix))
    return out


def _check_recent_openers(card: Any, recent_items: Iterable[Any]) -> list[Violation]:
    """连续同开头：近 7 天已有 ≥2 条同一开头而新卡仍相同 → 违规。

    口径：theme 前 6 个汉字、hook 前 8 个汉字（去占位符/标点后）。
    阈值取「≥2 条」而非「任意 1 条」：新一天的卡只有 1 条历史相同并不构成模板化，
    而 2 条已经说明这个开头被反复用（§4.2 的括号口径）。
    """
    items = list(recent_items)
    if not items:
        return []
    out: list[Violation] = []
    for path, size, label in (
        ("theme", 6, "theme 开头"), ("hook", 8, "hook 开头"),
    ):
        opener = opener_of(_get_text(card, path), size)
        if len(opener) < size:
            continue
        same = [
            it for it in items
            if opener_of(str(_get(it, path) or ""), size) == opener
        ]
        if len(same) >= 2:
            out.append(Violation(
                "连续同开头", path,
                f"「{opener}」与近 7 天 {len(same)} 条{label}相同",
                "换起笔角度（动作/声音/对白/结果倒置），不要复用同一开头",
            ))
    return out


def _get(obj: Any, key: str, default: Any = "") -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _check_internal_language(card: Any) -> list[Violation]:
    out: list[Violation] = []
    for path, text in public_texts(card):
        if not text or path.endswith("inference_notes"):
            continue
        stat = INTERNAL_STAT_RE.search(text)
        snake = SNAKE_CASE_RE.search(PLACEHOLDER_RE.sub("", text))
        hit = stat or snake
        if hit:
            out.append(Violation(
                "内部元语言", path, f"出现内部统计词/键名「{hit.group(0)[:24]}」",
                "改成读者语言（如「共 36 集、约 180 章」），不要写 snake_case 字段名；"
                "统计依据只写进 inference_notes（内部字段）",
            ))
    return out


def _check_placeholder_density(card: Any) -> list[Violation]:
    out: list[Violation] = []
    texts = public_texts(card)
    total = 0
    for path, text in texts:
        slots = PLACEHOLDER_RE.findall(text or "")
        if not slots:
            continue
        total += len(slots)
        # W458：logline/hook 给固定 4；其余字段至少 3，长字段按字数放宽
        limit = FIELD_PLACEHOLDER_CAP.get(path)
        if limit is None:
            limit = max(
                MIN_PLACEHOLDERS_PER_FIELD,
                math.ceil(max(1, han_count(text)) / 40),
            )
        if len(slots) > limit:
            out.append(Violation(
                "占位符密度", path, f"{len(slots)} 个占位符（本字段上限 {limit}）",
                "拆句或用「他/她/宗主/掌柜」等称谓，首次出现才用占位符",
            ))
        # 两个占位符之间必须有足够的正文
        for prev, nxt in zip(slots, slots[1:]):
            between = text.split(prev, 1)[1].split(nxt, 1)[0] if prev in text else ""
            if _placeholder_gap_ok(between):
                continue
            gap = _gap_text(between)
            detail = (
                f"{prev} 与 {nxt} 直接相连（中间没有正文）" if not gap
                else f"{prev} 与 {nxt} 之间只有「{gap}」，汉字不足 {MIN_PLACEHOLDER_GAP}"
            )
            out.append(Violation(
                "占位符相邻", path, detail,
                "两个具名实体之间要写动作/细节（或至少一个连接词/介词，"
                "如「在…里」），不要连着点名",
            ))
        for sentence in split_sentences(text):
            if len(PLACEHOLDER_RE.findall(sentence)) > MAX_PLACEHOLDERS_PER_SENTENCE:
                out.append(Violation(
                    "占位符密度", path, "同一句超过 2 个占位符",
                    "拆成多句，用称谓替代",
                ))
    if total > MAX_PLACEHOLDERS_PER_CARD:
        out.append(Violation(
            "占位符密度", "全卡", f"共 {total} 个占位符（上限 {MAX_PLACEHOLDERS_PER_CARD}）",
            "减少一次性铺开的人物/组织，聚焦 2–3 个关键实体",
        ))
    return out


def _check_lengths(card: Any) -> list[Violation]:
    out: list[Violation] = []

    def _range(path: str, low: int, high: int) -> None:
        text = _get_text(card, path)
        if not text:
            out.append(Violation("字段缺失", path, "为空", "必须填写具体内容"))
            return
        length = rendered_len(text)
        # W458：±10% 容差——只超一两字（或略短）不该拒整卡
        low_tol = max(1, math.floor(low * (1 - LEN_TOLERANCE_RATIO)))
        high_tol = math.ceil(high * (1 + LEN_TOLERANCE_RATIO))
        if length < low_tol or length > high_tol:
            out.append(Violation(
                "字段长度", path,
                f"{length} 字（要求 {low}–{high} 字，容差 ±10% 后 {low_tol}–{high_tol}）",
                "压到区间内，不要堆形容词凑字数",
            ))

    _range("title", *TITLE_LEN)
    _range("theme", *THEME_LEN)
    _range("logline", *LOGLINE_LEN)
    _range("hook", *HOOK_LEN)
    for field, (low, high) in PROTAGONIST_LEN.items():
        _range(f"protagonist.{field}", low, high)
    _range("rhythm", *RHYTHM_LEN)
    _range("novel.theme", *NOVEL_THEME_LEN)

    visual = _get_text(card, "drama.visual_refs")
    if visual:
        length = rendered_len(visual)
        if length < VISUAL_REFS_LEN[0] or length > VISUAL_REFS_LEN[1]:
            out.append(Violation(
                "字段长度", "drama.visual_refs",
                f"{length} 字（要求 {VISUAL_REFS_LEN[0]}–{VISUAL_REFS_LEN[1]} 字）",
                "按场景/光源/服化道/色彩/镜头分项写具体元素",
            ))
        classes = [c for c in VISUAL_REF_CLASSES if c in visual]
        if len(classes) < MIN_VISUAL_REF_CLASSES:
            out.append(Violation(
                "画面要素不足", "drama.visual_refs",
                f"只覆盖 {len(classes)} 类元素（要求 ≥{MIN_VISUAL_REF_CLASSES} 类）",
                "至少写清场景、光源、服化道/色彩、镜头中的三类",
            ))
    else:
        out.append(Violation("字段缺失", "drama.visual_refs", "为空", "写具体画面元素"))

    if not _has_dialogue(_get_text(card, "novel.theme")):
        out.append(Violation(
            "无对白", "novel.theme",
            "开头正文里没有任何成对的对白引号",
            "写 1–2 句人物对白，用「」或“”包住，落在当下冲突里",
        ))
    return out


_DIALOGUE_RES = (
    re.compile(r"「[^」]{2,}」"),
    re.compile(r"“[^”]{2,}”"),
    re.compile(r'"[^"]{2,}"'),
)


def _has_dialogue(text: str) -> bool:
    return any(regex.search(text or "") for regex in _DIALOGUE_RES)


def _check_numeric_consistency(card: Any) -> list[Violation]:
    """同一单位在**同一个字段的相邻句**里出现不同数值才算矛盾。

    W458：原来的口径把所有人物字段按单位跨字段聚合，于是「金手指能维持三天」
    与「十五天内拿回匠籍」被判成「同为『天』出现不同数值」——这两句根本不是一个
    概念（能力时长 vs 截止期限）。现在限定到：

    - 只在同一个字段内比较（不同字段天然是不同概念：能力/目标/障碍/身份）；
    - 只比较同一句或相邻句（`|句号差| <= 1`），跨段落的不同事不再互相比；
    - 仍按单位区分年/个月/天/小时/分钟/秒。

    残留风险：跨字段写的同一概念（例如 identity 写八年、golden_finger 写十年资历）
    不再拦，靠 QA 语义审校兜底。
    """
    out: list[Violation] = []
    for path in CONSISTENCY_FIELDS:
        text = _get_text(card, path)
        if not text:
            continue
        tokens: list[tuple[int, str, int, str]] = []  # (句号, 数值, 单位index, 原文)
        for sidx, sentence in enumerate(split_sentences(text)):
            for token, unit in _NUM_UNIT_RE.findall(sentence):
                if unit not in CONSISTENCY_UNITS:
                    continue
                value = _cn_to_number(token)
                if value is None:
                    continue
                tokens.append((sidx, unit, value, f"{token}{unit}"))
        by_unit: dict[str, list[tuple[int, int, str]]] = {}
        for sidx, unit, value, raw in tokens:
            by_unit.setdefault(unit, []).append((sidx, value, raw))
        for unit, items in by_unit.items():
            clash = None
            for i, a in enumerate(items):
                for b in items[i + 1:]:
                    if abs(a[0] - b[0]) <= 1 and a[1] != b[1]:
                        clash = (a, b)
                        break
                if clash:
                    break
            if clash is None:
                continue
            out.append(Violation(
                "数值矛盾", path,
                f"同一概念同为「{unit}」出现不同数值：{clash[0][2]} vs {clash[1][2]}",
                "同一字段里同一件事的年资/期限/时长要统一，改一处同步改另一处",
            ))
    return out


def _check_scale(card: Any) -> list[Violation]:
    out: list[Violation] = []
    drama = _as_mapping(getattr(card, "drama_payload", None))
    novel = _as_mapping(getattr(card, "novel_payload", None))
    scale = _as_mapping(getattr(card, "scale_json", None))
    aspect = str(drama.get("aspect_ratio") or "").strip()
    if aspect != "9:16":
        out.append(Violation(
            "画幅不合法", "drama.aspect_ratio", f"{aspect or '（空）'}（必须 9:16）",
            "固定填 9:16，不要推断画幅",
        ))
    episodes = _as_int(drama.get("episodes_target"))
    duration = _as_int(drama.get("duration_target_sec"))
    if episodes is not None and scale.get("episodes") is not None:
        if _as_int(scale.get("episodes")) != episodes:
            out.append(Violation(
                "数值不一致", "scale.episodes",
                f"scale 写 {scale.get('episodes')}，drama_payload 写 {episodes}",
                "两处必须相同",
            ))
    if duration is not None and scale.get("duration_sec") is not None:
        if _as_int(scale.get("duration_sec")) != duration:
            out.append(Violation(
                "数值不一致", "scale.duration_sec",
                f"scale 写 {scale.get('duration_sec')}，drama_payload 写 {duration}",
                "两处必须相同",
            ))
    chapters = _as_int(novel.get("target_chapters"))
    # 正文里明写的「N集/N章」不得超过目标（「第1–8集」这类区间不在此口径）
    for path in ("novel.theme", "novel.notes", "logline", "platform_advice"):
        text = _get_text(card, path)
        if not text:
            continue
        for number, unit in _COUNT_UNIT_RE.findall(text):
            value = int(number)
            target = episodes if unit == "集" else chapters
            if target is not None and value > target:
                out.append(Violation(
                    "数值不一致", path,
                    f"正文出现「{value}{unit}」超过目标 {target}{unit}",
                    "正文里的集数/章数不得超过目标规模",
                ))
    return out


def _check_story_arc(card: Any) -> list[Violation]:
    """§1.3 长线目标结构的确定性部分（单点事件标长集数在这里落一半）。"""
    out: list[Violation] = []
    arc = _story_arc(card)
    if not arc:
        return [Violation(
            "缺 story_arc", "story_arc", "没有终局目标/阶段链", "必须输出完整 story_arc 对象",
        )]
    for key in _STORY_ARC_KEYS:
        text = str(arc.get(key) or "").strip()
        if not text:
            out.append(Violation("story_arc 不完整", f"story_arc.{key}", "为空", "必须填写"))
        elif han_count(text) < 10:
            out.append(Violation(
                "story_arc 不完整", f"story_arc.{key}",
                f"只有 {han_count(text)} 个汉字，太空泛", "写到具体的人/事/代价",
            ))
    drama = _as_mapping(getattr(card, "drama_payload", None))
    novel = _as_mapping(getattr(card, "novel_payload", None))
    episodes = _as_int(drama.get("episodes_target"))
    chapters = _as_int(novel.get("target_chapters"))
    stages = arc.get("stages")
    if not isinstance(stages, list) or not stages:
        out.append(Violation("story_arc 不完整", "story_arc.stages", "没有阶段数组", "写 3–5 段"))
        return out
    if not 3 <= len(stages) <= 5:
        out.append(Violation(
            "阶段数不合法", "story_arc.stages", f"{len(stages)} 段（要求 3–5 段）",
            "合并或拆分阶段，但每段必须是一次独立的对手升级",
        ))
    prev_end = 0
    total = 0
    stage_goals: list[str] = []
    sigs: dict[str, list[str]] = {"opponent_move": [], "cost": [], "turn": []}
    for idx, stage in enumerate(stages):
        label = f"story_arc.stages[{idx}]"
        if not isinstance(stage, Mapping):
            out.append(Violation("阶段不合法", label, "不是对象", "按 5 键对象写法输出"))
            continue
        span = _range_of(stage)
        if span is None:
            out.append(Violation(
                "阶段区间不合法", f"{label}.range", f"「{stage.get('range')}」不是 形如 1-8 的区间",
                "range 写成 \"起始-结束\"，例如 \"1-8\"",
            ))
        else:
            start, end = span
            if start != prev_end + 1:
                out.append(Violation(
                    "阶段区间不连续", f"{label}.range",
                    f"从 {start} 开始，上一段结束于 {prev_end}",
                    "区间必须从 1 开始、无缝衔接、不重叠",
                ))
            if episodes is not None and end > episodes:
                out.append(Violation(
                    "阶段区间越界", f"{label}.range",
                    f"结束于 {end}，超过 episodes_target={episodes}",
                    "末段结束必须等于集数",
                ))
            prev_end = end
            total += end - start + 1
        for key in _STAGE_KEYS:
            text = str(stage.get(key) or "").strip()
            if not text:
                out.append(Violation(
                    "阶段字段缺失", f"{label}.{key}", "为空", "每段 4 键都必须写具体内容",
                ))
                continue
            if han_count(text) < 6:
                out.append(Violation(
                    "阶段字段过短", f"{label}.{key}", f"仅 {han_count(text)} 个汉字",
                    "写到具体的动作/手段/代价",
                ))
            if key == "goal":
                stage_goals.append(_normalize_plain(text))
            elif key in sigs:
                sig = _normalize_plain(text)
                if sig in sigs[key]:
                    out.append(Violation(
                        "阶段重复", f"{label}.{key}",
                        "与前面某段的同一字段实质相同", "每段要换对手手段/代价/转折",
                    ))
                sigs[key].append(sig)
    if episodes is not None:
        if prev_end != episodes:
            out.append(Violation(
                "阶段未覆盖集数", "story_arc.stages",
                f"末段结束于 {prev_end}，episodes_target={episodes}",
                "阶段区间必须覆盖 1 到 episodes_target",
            ))
        if total != episodes:
            out.append(Violation(
                "阶段合计不符", "story_arc.stages",
                f"各段集数合计 {total}，episodes_target={episodes}",
                "Σ 各段集数必须等于 episodes_target",
            ))
        min_per_stage = 1
        if episodes >= 20:
            min_per_stage = 3
        elif episodes >= 12:
            min_per_stage = 2
        for idx, stage in enumerate(stages):
            span = _range_of(stage) if isinstance(stage, Mapping) else None
            if span is None:
                continue
            if span[1] - span[0] + 1 < min_per_stage:
                out.append(Violation(
                    "阶段过短", f"story_arc.stages[{idx}].range",
                    f"{span[1] - span[0] + 1} 集（{episodes} 集时每段至少 {min_per_stage} 集）",
                    "加长该阶段或合并阶段",
                ))
    # 终局目标必须大于第一阶段（不是同一件事换个说法）
    endgame = _normalize_plain(str(arc.get("endgame_goal") or ""))
    first_goal = stage_goals[0] if stage_goals else ""
    if endgame and first_goal and (endgame == first_goal or first_goal in endgame):
        out.append(Violation(
            "终局目标不足", "story_arc.endgame_goal",
            "与首段目标相同/被包含，等于没有长线目标",
            "终局要写首段之后还要争到的结果（大典/审计/名册/审判等更高一级的场合）",
        ))
    # why_this_length 必须解释集数与章数
    why_raw = str(arc.get("why_this_length") or "")
    # W458：接受中文数字（「三十集」「六十章」）与「N集/N章」写法，不要求精确字面
    if episodes is not None and not _mentions_scale(why_raw, episodes, "集"):
        out.append(Violation(
            "规模未推导", "story_arc.why_this_length",
            f"没有出现 episodes_target={episodes}",
            "写清每个阶段各需多少集、合计 = 集数",
        ))
    if chapters is not None and not _mentions_scale(why_raw, chapters, "章"):
        out.append(Violation(
            "规模未推导", "story_arc.why_this_length",
            f"没有出现 target_chapters={chapters}",
            "同时说明章数折算",
        ))
    if episodes is not None and episodes >= 20 and han_count(why_raw) < 50:
        out.append(Violation(
            "规模未推导", "story_arc.why_this_length",
            f"只有 {han_count(why_raw)} 个汉字，撑不起 {episodes} 集",
            "逐阶段说明「为什么需要这么多集、删掉哪段会缺什么」",
        ))
    # rhythm 必须逐段对应（至少 3 个「第N…集」段，首段起点与 stages 一致）
    rhythm = _get_text(card, "rhythm")
    ranges = [m for m in re.findall(r"第\s*(\d+)\s*[–\-~—]?\s*\d*\s*集", rhythm)]
    if len(ranges) < 3:
        out.append(Violation(
            "节奏未分段", "rhythm",
            f"只出现 {len(ranges)} 个「第N…集」区间（要求 ≥3）",
            "rhythm 是必填字段，不能留空：按 story_arc 各阶段逐段写"
            "「第1–8集：一句本段推进；第9–20集：…」，段数与 story_arc 阶段数一致",
        ))
    elif isinstance(stages[0], Mapping):
        span = _range_of(stages[0])
        if span is not None and ranges and int(ranges[0]) != span[0]:
            out.append(Violation(
                "节奏与阶段不一致", "rhythm",
                f"首段写第 {ranges[0]} 集起，story_arc 首段是 {span[0]}-{span[1]}",
                "rhythm 的区间必须与 story_arc 各阶段一一对应",
            ))
    return out


def _check_title(card: Any) -> list[Violation]:
    out: list[Violation] = []
    title = _get_text(card, "title").strip()
    if not title:
        return out
    if PLACEHOLDER_RE.search(title):
        out.append(Violation(
            "标题含占位符", "title", "工作标题必须零占位符",
            "用身份/物件/处境/目标写标题，人名留到 hook/logline",
        ))
    if "《" in title or "》" in title:
        out.append(Violation("标题含书名号", "title", "工作标题不是书名", "去掉《》"))
    clickbait = TITLE_CLICKBAIT_RE.search(title)
    if clickbait:
        out.append(Violation(
            "标题党词", "title", f"命中「{clickbait.group(0)}」",
            "用具体处境/目标/代价代替夸张词",
        ))
    if any(ch in title for ch in TITLE_BANNED_CHARS):
        out.append(Violation("标题党符号", "title", "含感叹号", "标题不用「！」"))
    if ELLIPSIS_RE.search(title):
        out.append(Violation("标题党符号", "title", "含连续省略号", "去掉省略号"))
    theme = _get_text(card, "theme")
    if theme and _normalize_plain(title) == _normalize_plain(theme):
        out.append(Violation(
            "标题等于 theme", "title", "标题与 theme 完全相同",
            "标题要写出具体处境或目标，theme 写情绪价值，两者不能同文",
        ))
    return out


def title_support_advisory(card: Any) -> list[str]:
    """标题 2-gram 与 logline/主角目标/story_arc 无交集 → 软告警（交给 QA 判）。

    只在标题没有任何词与支撑文本重合时提示；0 交集不等于错，但通常意味着
    标题承诺在卡里找不到依据（§1.4 第 3 条）。
    """
    title = _get_text(card, "title")
    if not title:
        return []
    support = " ".join(
        [_get_text(card, "logline"), _get_text(card, "hook"),
         _get_text(card, "protagonist.golden_finger")]
        + [text for _, text in story_arc_texts(card)]
    )
    if _bigrams(title) & _bigrams(support):
        return []
    return [f"title 与 logline/目标链无 2-gram 交集：{title[:20]}"]


# ---------------------------------------------------------------------------
# LLM 编辑审校（§4.3）
# ---------------------------------------------------------------------------


class QaReason(BaseModel):
    """一条必须修的问题（category/field/quote/problem/fix）。"""

    category: str = ""
    field: str = ""
    quote: str = ""
    problem: str = ""
    fix: str = ""


class QaNote(BaseModel):
    """一条建议（不拦截）。"""

    field: str = ""
    note: str = ""


class QaSupport(BaseModel):
    """标题承诺 → 卡内支撑（无 supported_by 即 must-fix）。"""

    claim: str = ""
    supported_by: str = ""
    quote: str = ""


class QaVerdict(BaseModel):
    """审校结论（字段刻意最小，防模型输出长篇评论）。"""

    must_fix: list[QaReason] = Field(default_factory=list)
    should_fix: list[QaNote] = Field(default_factory=list)
    title_attractiveness: int = Field(default=3, ge=1, le=5)
    title_support: list[QaSupport] = Field(default_factory=list)
    #: ok | single_event_too_long | too_generic | clickbait
    title_scope: str = "ok"
    voice_ok: bool = True
    novel_opening_ok: bool = True


#: 重写可改的正文类字段（冻结清单见 §4.3）
WRITABLE_CARD_FIELDS = (
    "title", "logline", "theme", "hook", "rhythm",
    "platform_advice", "monetization_advice",
)
WRITABLE_PROTAGONIST_FIELDS = ("identity", "desire", "obstacle", "golden_finger")
WRITABLE_PAYLOAD_TEXT = (("novel_payload", "theme"), ("novel_payload", "notes"))
WRITABLE_DRAMA_TEXT = (("drama_payload", "visual_refs"),)
WRITABLE_ARC_FIELDS = ("endgame_goal", "stakes", "escalation", "why_this_length")
#: 冻结字段（QA 重写不得改；只用于文档与断言）
FROZEN_FIELDS = (
    "recommended_type", "audience", "genre_major", "genre_minor", "name_slots",
    "scores", "source_ids", "scale_json", "demand_cell_id", "inference_notes",
)


def verdict_needs_fix(verdict: QaVerdict) -> bool:
    """must_fix / 标题不合格 / 口吻不符 / 开头是梗概 → 需要重写。"""
    if verdict.must_fix:
        return True
    if verdict.title_attractiveness <= 2:
        return True
    if (verdict.title_scope or "ok") != "ok":
        return True
    for support in verdict.title_support:
        if not str(support.supported_by or "").strip():
            return True
    if not verdict.voice_ok:
        return True
    if not verdict.novel_opening_ok:
        return True
    return False


def summarize_verdict(verdict: QaVerdict) -> str:
    """一行摘要（写日志/run 记录/report）。"""
    parts = [f"must_fix={len(verdict.must_fix)}",
             f"title={verdict.title_attractiveness}/5",
             f"scope={verdict.title_scope or 'ok'}"]
    if not verdict.voice_ok:
        parts.append("voice=不符")
    if not verdict.novel_opening_ok:
        parts.append("novel_opening=梗概")
    if verdict.must_fix:
        details = "；".join(
            f"[{r.category or '?'}]{r.field or '?'}：{r.problem or r.quote}"
            for r in verdict.must_fix[:3]
        )
        parts.append(details)
    return "，".join(parts)


def card_view(card: Any) -> dict:
    """审校输入的卡片视图：只含公共字段 + story_arc（不含 inference_notes/scores）。"""
    view: dict[str, Any] = {f: _get_text(card, f) for f in _PLAIN_FIELDS}
    view["protagonist"] = {f: _get_text(card, f"protagonist.{f}")
                           for f in _PROTAGONIST_FIELDS}
    view["novel_payload"] = {
        "theme": _get_text(card, "novel.theme"),
        "notes": _get_text(card, "novel.notes"),
    }
    view["drama_payload"] = {"visual_refs": _get_text(card, "drama.visual_refs")}
    view["story_arc"] = _story_arc(card)
    view["audience"] = str(getattr(card, "audience", "") or "")
    view["genre"] = f"{getattr(card, 'genre_major', '')}/{getattr(card, 'genre_minor', '')}"
    view["episodes_target"] = _as_mapping(getattr(card, "drama_payload", None)).get(
        "episodes_target"
    )
    view["target_chapters"] = _as_mapping(getattr(card, "novel_payload", None)).get(
        "target_chapters"
    )
    return view


#: W458：把「预算被打满」类错误统一识别为可升档重试（不是内容问题）。
#: reasoning 模型常见三种表现：finish_reason=length（LLMTruncatedError）、
#: 空正文（Empty LLM text response）、网关 502 但正文说明「whole output spent on
#: reasoning / raise max_tokens」。三者都是加预算就能好转，不该直接判 qa_error。
_BUDGET_ERROR_MARKERS: tuple[str, ...] = (
    "spent on reasoning",
    "raise max_tokens",
    "empty reply",
    "Empty LLM text response",
)


def _is_budget_error(exc: BaseException) -> bool:
    if isinstance(exc, LLMTruncatedError):
        return True
    message = str(exc or "")
    return any(marker in message for marker in _BUDGET_ERROR_MARKERS)


async def _chat_escalating(
    prompt: str, schema: type[BaseModel], *, system_prompt: str,
    temperature: float, base_max_tokens: int, ceiling: int,
    llm: BaseLLMProvider, model: str | None = None,
) -> BaseModel:
    """一次结构化调用；预算被打满则**升档一次**重发同一 prompt（不加「请精简」）。

    W446/W447 教训：reasoning 模型会先吃掉大量输出预算，同值重发只会再次截断；
    截断是预算问题不是内容问题，所以升档时 prompt 原样重发。W458 起，截断、
    空回复、reasoning 吃满预算（含网关 502 的这类报错）都走同一条升档路径。
    """
    budget = base_max_tokens
    extra = {"model": model} if model else {}
    for attempt in range(2):
        try:
            return await llm.chat_structured(
                prompt, schema, system_prompt=system_prompt,
                temperature=temperature, max_tokens=budget, **extra,
            )
        except Exception as e:  # noqa: BLE001 - 只处理预算类，其余原样抛出
            if not _is_budget_error(e):
                raise
            if attempt == 0 and budget < ceiling:
                logger.warning(
                    "[inspiration] QA 输出预算不够（max_tokens=%d），升档到 %d 重试：%s",
                    budget, ceiling, e,
                )
                budget = max(budget, ceiling)
                continue
            raise
    raise LLMTruncatedError("QA 调用重试后仍未返回结果")


async def audit_card(
    card: Any, *, style_block: str, llm: BaseLLMProvider,
    model: str | None = None,
) -> QaVerdict:
    """审校 1 次（必经）。异常由调用方捕获（记 qa_error → skip，不设 last_error）。"""
    prompt = prompts_mod.render_qa_prompt(
        card_block=json.dumps(card_view(card), ensure_ascii=False, indent=1),
        style_block=style_block or "（本轮未指定风格轮换。）",
    )
    verdict = await _chat_escalating(
        prompt, QaVerdict, system_prompt=prompts_mod.QA_SYSTEM, temperature=0.15,
        base_max_tokens=QA_AUDIT_MAX_TOKENS,
        ceiling=QA_AUDIT_MAX_TOKENS_CEILING, llm=llm, model=model,
    )
    logger.info("[inspiration] QA 首审：%s", summarize_verdict(verdict))
    return verdict


async def rewrite_card(
    card: DistilledInspiration, verdict: QaVerdict, *, style_block: str,
    llm: BaseLLMProvider, model: str | None = None,
) -> DistilledInspiration:
    """按 must_fix 重写 1 次（只改正文类字段与 story_arc 文字字段）。"""
    issues = [r for r in verdict.must_fix]
    if verdict.title_attractiveness <= 2 or (verdict.title_scope or "ok") != "ok":
        issues.append(QaReason(
            category="title", field="title",
            problem=f"标题吸引力 {verdict.title_attractiveness}/5，scope={verdict.title_scope}",
            fix="改成具体处境/目标 + 可验证悬念，标题承诺必须卡里有支撑",
        ))
    if not verdict.novel_opening_ok:
        issues.append(QaReason(
            category="synopsis", field="novel_payload.theme",
            problem="开头正文是梗概而不是场景/动作/对白", fix="改写成 300–800 字开头正文",
        ))
    if not verdict.voice_ok:
        issues.append(QaReason(
            category="template", field="全卡", problem="叙事口吻与本轮指定口吻不符",
            fix="按本轮口吻重写；不要只替换形容词",
        ))
    prompt = prompts_mod.render_qa_rewrite_prompt(
        card_block=json.dumps(card_view(card), ensure_ascii=False),
        issues_block="\n".join(
            f"- [{r.category or '?'}] {r.field or '?'}：{r.problem or ''}"
            f"（原文：{r.quote or '—'}；改法：{r.fix or '按规范改'}）"
            for r in issues[:8]
        ) or "（无）",
        style_block=style_block or "（本轮未指定风格轮换。）",
    )
    rewritten = await _chat_escalating(
        prompt, DistilledInspiration, system_prompt=prompts_mod.QA_SYSTEM,
        temperature=0.5, base_max_tokens=QA_REWRITE_MAX_TOKENS,
        ceiling=QA_REWRITE_MAX_TOKENS_CEILING, llm=llm, model=model,
    )
    merged = merge_rewrite(card, rewritten)
    logger.info("[inspiration] QA 重写完成：%s ← %s",
                merged.title, getattr(card, "title", ""))
    return merged


def merge_rewrite(
    original: DistilledInspiration, rewritten: DistilledInspiration,
) -> DistilledInspiration:
    """把重写结果合并回原卡：只取正文类字段，冻结字段一律沿用原值。

    冻结（§4.3）：recommended_type/audience/genre/scores/source_ids/name_slots/
    scale_json/style/episodes/duration/aspect_ratio/target_chapters/words_per_chapter，
    以及 story_arc 的阶段数与各 stage 的 range。
    """
    merged = original.model_copy(deep=True)
    for field in WRITABLE_CARD_FIELDS:
        value = str(getattr(rewritten, field, "") or "").strip()
        if value:
            setattr(merged, field, value)
    pj = dict(_as_mapping(original.protagonist_json))
    new_pj = _as_mapping(rewritten.protagonist_json)
    for field in WRITABLE_PROTAGONIST_FIELDS:
        value = str(new_pj.get(field) or "").strip()
        if value:
            pj[field] = value
    merged.protagonist_json = pj
    novel = dict(_as_mapping(original.novel_payload))
    for holder in WRITABLE_PAYLOAD_TEXT:
        root, leaf = holder
        value = str(_as_mapping(getattr(rewritten, root, None)).get(leaf) or "").strip()
        if value:
            novel[leaf] = value
    merged.novel_payload = novel
    drama = dict(_as_mapping(original.drama_payload))
    for root, leaf in WRITABLE_DRAMA_TEXT:
        value = str(_as_mapping(getattr(rewritten, root, None)).get(leaf) or "").strip()
        if value:
            drama[leaf] = value
    merged.drama_payload = drama
    merged.story_arc = _merge_story_arc(_story_arc(original), _story_arc(rewritten))
    return merged


def _merge_story_arc(original: dict, rewritten: dict) -> dict:
    """story_arc 只改文字字段；阶段数、每段 range 冻结（防止靠改数值解决矛盾）。"""
    merged = dict(original)
    for key in WRITABLE_ARC_FIELDS:
        value = str(rewritten.get(key) or "").strip()
        if value:
            merged[key] = value
    stages = list(original.get("stages") or []) if isinstance(original.get("stages"), list) else []
    new_stages = rewritten.get("stages")
    if isinstance(new_stages, list) and len(new_stages) == len(stages):
        for idx, (stage, new_stage) in enumerate(zip(stages, new_stages)):
            if not isinstance(stage, dict) or not isinstance(new_stage, Mapping):
                continue
            patched = dict(stage)
            for key in _STAGE_KEYS:
                value = str(new_stage.get(key) or "").strip()
                if value:
                    patched[key] = value
            stages[idx] = patched
    merged["stages"] = stages
    return merged


async def reaudit_card(
    card: Any, previous: QaVerdict, *, style_block: str, llm: BaseLLMProvider,
    model: str | None = None,
) -> QaVerdict:
    """复审 1 次：只复核原 must_fix 是否已改掉（预算更低）。"""
    prompt = prompts_mod.render_qa_prompt(
        card_block=json.dumps(card_view(card), ensure_ascii=False, indent=1),
        style_block=style_block or "（本轮未指定风格轮换。）",
        focus_block="\n".join(
            f"- [{r.category or '?'}] {r.field or '?'}：{r.problem or ''}"
            for r in list(previous.must_fix)[:8]
        ) or "（无历史 must_fix，仅复核标题与长线目标。）",
    )
    verdict = await _chat_escalating(
        prompt, QaVerdict, system_prompt=prompts_mod.QA_SYSTEM, temperature=0.1,
        base_max_tokens=QA_REAUDIT_MAX_TOKENS,
        ceiling=QA_REAUDIT_MAX_TOKENS_CEILING, llm=llm, model=model,
    )
    logger.info("[inspiration] QA 复审：%s", summarize_verdict(verdict))
    return verdict


def qa_record(
    *, verdict: QaVerdict | None, rewritten: bool, model: str | None,
    style_meta: Mapping[str, Any] | None, at: str = "",
) -> dict:
    """写入 drama_payload 的内部 `_qa` 对象（前端不展示，仅供回归统计）。"""
    return {
        "voice": (style_meta or {}).get("voice", ""),
        "title_form": (style_meta or {}).get("title_form", ""),
        "verdict": summarize_verdict(verdict) if verdict is not None else "",
        "must_fix": [
            f"[{r.category}]{r.field}" for r in (verdict.must_fix if verdict else [])
        ][:8],
        "rewritten": bool(rewritten),
        "model": model or "",
        "at": at,
    }


# ---------------------------------------------------------------------------
# 落库前的 payload 键白名单（§3）
# ---------------------------------------------------------------------------

#: novel_payload 只允许这些键（其它键一律丢弃，防止模型自造字段渗进创建侧）
NOVEL_PAYLOAD_KEYS: tuple[str, ...] = (
    "audience", "genre", "subgenre", "theme", "notes",
    "target_chapters", "words_per_chapter",
)
#: drama_payload 只允许这些键
DRAMA_PAYLOAD_KEYS: tuple[str, ...] = (
    "style", "episodes_target", "duration_target_sec", "aspect_ratio", "visual_refs",
)
#: 后端内部键（不属于 LLM 输出，由代码写入；详情接口会做转发，前端按需展示）
INTERNAL_PAYLOAD_KEYS: tuple[str, ...] = (
    "inference_notes", "inference_missing", "inference_missing_fields", "_qa",
)


def trim_payloads(card: Any, *, keep_internal: bool = True) -> list[str]:
    """就地剔除 payload 里的未知键，返回被剔除的「payload.键」清单。

    目的：模型有时会在 novel_payload/drama_payload 里自造字段（例如
    `platform_tip`、`episode_count`），创建侧按固定键读取，未知键既不生效又会
    被原样写进 JSON 污染下游统计。白名单之外的键一律丢弃（内部键保留）。
    """
    dropped: list[str] = []
    novel = getattr(card, "novel_payload", None)
    if isinstance(novel, dict):
        clean = {k: v for k, v in novel.items() if k in NOVEL_PAYLOAD_KEYS}
        dropped += [f"novel_payload.{k}" for k in novel if k not in NOVEL_PAYLOAD_KEYS]
        card.novel_payload = clean
    drama = getattr(card, "drama_payload", None)
    if isinstance(drama, dict):
        allowed = set(DRAMA_PAYLOAD_KEYS)
        if keep_internal:
            allowed |= set(INTERNAL_PAYLOAD_KEYS)
        clean = {k: v for k, v in drama.items() if k in allowed}
        dropped += [f"drama_payload.{k}" for k in drama if k not in allowed]
        card.drama_payload = clean
    if dropped:
        logger.warning("[inspiration] payload 含未知键，已剔除：%s", ",".join(dropped))
    return dropped

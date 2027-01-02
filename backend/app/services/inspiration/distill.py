"""提炼：LLM 输出完整灵感 JSON + Pydantic 校验 + 字段归一化。"""
from __future__ import annotations

import asyncio
import difflib
import logging
from typing import Any

from ...ai.base import BaseLLMProvider, LLMTruncatedError
from .cliche_names import ClicheNameError, check_cliche_names
from .constants import AUDIENCES, NOVEL_GENRES, RECOMMENDED_TYPES
from . import quality as quality_mod
from .profile import DemandCell, assert_no_title_leak, normalize_text
from .prompts import DISTILL_SYSTEM, render_distill_prompt, render_genre_map
from .types import DistilledInspiration, InspirationError
from ..naming import placeholders
from ..naming.placeholders import (
    PlaceholderValidationError,
    estimate_rendered_length,
    parse_name_slots,
    validate_payload,
)

logger = logging.getLogger(__name__)


class PlaceholderRuleError(PlaceholderValidationError, InspirationError):
    """W398：L0 占位符校验失败（既是占位符错误、也是可预期灵感错误）。"""

DISTILL_RETRIES = 2
DISTILL_BACKOFF = (2.0, 8.0)
#: W444：单次提炼的输出预算。原值 6000 会被模型的 reasoning 吃满 → 正文只吐出
#: 一两千字就 `finish_reason=length`（12-27 那次日志里 20 次 `TRUNCATED max_tokens=6000`
#: 全是这个原因，另有 1 次 502 也是 6000 上限被网关拒绝）。
#: 实测生产条目合法输出约 2500–4000 token，给到 16000 才能让 reasoning + 正文都装下。
#: W459：W452 加了 story_arc（3–5 阶段 × 5 字段）+ 更长的 novel_payload/visual_refs 后，
#: 10000 已不够：2027-01-02 的 run 里同一格 10000 截断、升到 14000 仍截断
#: （`max_tokens=14000 tok_c=14000 resp_chars=1725`，预算几乎全被 reasoning 吃掉）。
DISTILL_MAX_TOKENS = 16000
#: 仍被截断时的升档上限。**重试不再用同一个值**：同值重发只会同样被截断，
#: 白白多烧一次付费调用与 2/8 秒退避（12-27 那次单格 3 连截断就是这么浪费的）。
DISTILL_MAX_TOKENS_CEILING = 24000
#: 重试时追加在基准 prompt 之后的纠正段标题（基准 prompt 本身不变）
CORRECTION_HEADER = "\n\n【上一次输出未通过校验，必须修正】\n"
#: W441：母题撞车后「重写一次」追加在基准 prompt 之后的纠正段标题
REWRITE_HEADER = "\n\n【上一版与近 7 天已用过的母题撞车，必须整体换掉】\n"


def _normalize_genre(d: DistilledInspiration) -> None:
    """题材兜底修正：LLM 措辞波动不应让整次生成失败。

    - genre_major 非法（一级不在题材库）：从标题/主题/卖点/钩子文本扫描合法
      一级题材（genre_hint），扫不到取第一个题材大类；
    - genre_minor 非法或为空：从（修正后）genre_major 的合法 subs 里挑一个，
      优先 difflib 相似度匹配 LLM 原输出，匹配不到取第一个 subs；
    - 修正后的值写回 d.genre_major / d.genre_minor，并记 warning，不 raise。
    """
    major = (d.genre_major or "").strip()
    if major not in NOVEL_GENRES:
        fixed_major = next(iter(NOVEL_GENRES))
        logger.warning(
            "[inspiration] 一级题材 %r 非法，修正为 %r", d.genre_major, fixed_major,
        )
        d.genre_major = fixed_major
        major = fixed_major

    minor = (d.genre_minor or "").strip()
    subs = NOVEL_GENRES[major]
    if minor not in subs:
        close = difflib.get_close_matches(minor, subs, n=1, cutoff=0.0) if minor else []
        fixed_minor = close[0] if close else subs[0]
        logger.warning(
            "[inspiration] 细分题材 %r 非法，修正为 %r", d.genre_minor, fixed_minor,
        )
        d.genre_minor = fixed_minor


def validate_distilled(
    d: DistilledInspiration,
    *,
    cell: DemandCell,
    recent_items: list[Any] | None = None,
    style_meta: dict | None = None,
    strict: bool | None = None,
) -> None:
    """校验提炼结果，非法则抛 InspirationError（触发重试）。

    W248：题材/受众由需求格强制（保证同轮题材唯一），模型只负责创意内容；
    证据（source_ids）由代码从格子内信号回填，模型写什么都不会落库。
    W388：专名（人名/宗门/功法/地名）不得命中 AI 惯用名表，命中即抛
    `ClicheNameError`（重试会带上命中清单做针对性纠正）。

    W452：末尾追加内容质量层（`quality.sanitize_card` 剥 HTML +
    `quality.check_deterministic` 跑 §4.2 全表），失败抛 `quality.QualityError`，
    复用本函数已有的 2 次纠正重试（不增加 LLM 调用次数）。

    `strict` 默认 = **是否由 pipeline 传入 style_meta**：只有实际生成路径
    才会带上本轮风格元数据，离线复检/历史回放/在线校验接口不传 → 走旧口径，
    避免新规把已经落库的旧卡判成不合规。
    """
    if strict is None:
        strict = style_meta is not None
    audience = (d.audience or "").strip()
    if audience not in AUDIENCES:
        raise InspirationError(f"audience 非法：{audience or '（空）'}")

    rec = (d.recommended_type or "").strip()
    if rec not in RECOMMENDED_TYPES:
        raise InspirationError(f"recommended_type 非法：{rec or '（空）'}")

    if cell.genre_major in NOVEL_GENRES:
        d.genre_major = cell.genre_major
    else:
        # W456：族冷却——格子题材名不唯一对应一级题材时（如「言情」可能是现代言情/
        # 古代言情/幻想言情），选格只能保证「族内还有空着的题材」，具体落哪个由模型
        # 决定。这里在落库前把它**确定性纠正**到当前还空着的题材上，避免提炼完一整张
        # 卡才被 7 天题材配额拒收（2027-01-01 那次白跑就是这么来的）。
        # 纠正不花 LLM 调用；族内可用题材多于一个、模型选的合法且在可用集合内 → 放行。
        allowed = [
            str(g) for g in (getattr(cell, "allowed_genres", None) or []) if g
        ]
        cooled = [
            str(g) for g in (getattr(cell, "cooled_genres", None) or []) if g
        ]
        picked = (d.genre_major or "").strip()
        if allowed and picked not in allowed:
            fixed = allowed[0]
            logger.warning(
                "[inspiration] 目标格 %s：genre_major %r 不在可选题材 %s 内"
                "（近 7 天已满额/非法%s），修正为 %r",
                getattr(cell, "cell_id", ""), d.genre_major, allowed,
                f"：{'、'.join(cooled)}" if cooled else "", fixed,
            )
            d.genre_major = fixed
    _normalize_genre(d)
    if cell.audience in AUDIENCES:
        d.audience = cell.audience

    if not (d.title or "").strip():
        raise InspirationError("title 为空")
    if not (d.theme or "").strip():
        raise InspirationError("theme 为空")

    # 原创闸门（轻量）：生成的标题不得等于任何输入信号标题（输入本来就没标题，
    # 仍相等说明模型背出了训练语料里的书名/复述了采集数据）
    norm_title = normalize_text(d.title)
    for sig in cell.signals:
        if norm_title and norm_title == normalize_text(sig.title):
            raise InspirationError("title 与采集信号标题完全相同，疑似复述，非原创")

    # W388：AI 惯用专名的确定性闸门（不依赖模型自评）。放在 source_ids 回填之前，
    # 保证命中时不落库、只走重试。
    check_cliche_names(d)

    # W398：L0 占位符硬校验（语法/一一对应/枚举/title 规则）；未引用 slot 自动裁掉。
    _validate_placeholders(d)

    # 证据由代码回填：只引用格子内真实信号，上限 20 条
    valid_sids = [s.sid for s in cell.signals]
    d.source_ids = valid_sids[:20]

    # novel_payload.theme 必须 300–800 字（W452 从 200–4000 收窄；按渲染后长度估算，
    # 占位符 {{P1}} 6 字符按约 3 字名字计 → 文本长度 − 3 × 占位符次数）
    # 注意：novel_payload.theme 是「小说主题正文」（完整段落），
    # 不是顶层那个一句话的 theme —— 两者同名，失败信息必须点明，便于诊断
    np_theme = (d.novel_payload or {}).get("theme") or ""
    np_len = estimate_rendered_length(np_theme.strip())
    if np_len < 300 or np_len > 800:
        raise InspirationError(
            f"novel_payload.theme 是「小说主题正文」（300–800 字完整段落），"
            f"不是顶层一句话的 theme；当前按渲染后估算 {np_len} 字"
            f"（占位符按 3 字/个折算），需 300–800 字"
        )

    if not strict:
        return
    # W452：HTML 清洗（就地，记日志）+ 确定性质量校验
    quality_mod.sanitize_card(d)
    violations = quality_mod.check_deterministic(d, recent_items or [])
    if violations:
        raise quality_mod.QualityError(violations)


#: `placeholders.validate_payload` 的「引用未声明槽位」错误前缀（用来判定可自动补槽）
_UNDECLARED_REF_PREFIX = "文本引用了未在 name_slots 声明的占位符"


def _default_slot_spec(slot_name: str) -> dict | None:
    """为「正文引用了但没声明」的占位符造一条最小合法规格。

    取值只做**契约补齐**，不做语义猜测：kind 来自占位符前缀，role 取该 kind 的首个
    允许值（P 的第 1 个主角、第 2 个起配角；其余 kind 有 neutral 变体就用 neutral），
    gender/era 留 null（= 起名阶段不限）。起名阶段仍可人工调整或整卡重生成。
    """
    match = placeholders.SLOT_NAME_RE.match(str(slot_name or "").strip())
    if not match:
        return None
    kind, number = match.group(1), int(match.group(2))
    roles = placeholders.ROLES_BY_KIND.get(kind)
    if not roles:
        return None
    if kind == "P":
        role = "protagonist" if number == 1 else "supporting"
    else:
        role = roles[0]
        if number >= 2:
            role = next((r for r in roles if "neutral" in r), roles[0])
    return {
        "slot": slot_name, "kind": kind, "role": role,
        "gender": None, "era": None, "tone": [], "count": 1,
    }


def _autofill_slots(slots: list[dict], validation) -> list[dict]:
    """W444：把「正文引用但未声明」的占位符自动补进 name_slots。

    只在**唯一**错误就是这类引用缺失时才补（其它校验错误照常抛给纠正重试）。
    这样一条占位符笔误不再让整格 3 次提炼全部作废、进而让整轮 0 条产出。
    """
    if (
        len(validation.errors) != 1
        or not str(validation.errors[0]).startswith(_UNDECLARED_REF_PREFIX)
    ):
        raise PlaceholderRuleError(validation.errors)
    declared = {str(s.get("slot") or "").strip() for s in slots if isinstance(s, dict)}
    unknown = sorted(validation.referenced - declared)
    filled: list[dict] = []
    for slot_name in unknown:
        spec = _default_slot_spec(slot_name)
        if spec is None:
            raise PlaceholderRuleError(validation.errors)
        filled.append(spec)
    logger.warning(
        "[inspiration] 正文引用了未声明的占位符，已自动补槽：%s（role 取中性默认，"
        "起名阶段可再调整）", ",".join(s["slot"] for s in filled),
    )
    return [*slots, *filled]


def _validate_placeholders(d: DistilledInspiration) -> None:
    """W398 L0 占位符校验 + 未引用 slot 裁剪 + L2 软告警（只记 warning）。

    - `name_slots` 缺失/非法 JSON/枚举错误/引用未声明 slot/语法错/title 违规 →
      抛 `PlaceholderValidationError`（触发 distill 重试并带纠正段）；
    - 未被正文引用的 slot 自动裁掉（`apply_validation` 写回），不整条拒；
    - L2（未占位专名启发式）只写 warning 日志，不阻断。
    """
    try:
        slots = parse_name_slots(getattr(d, "name_slots", None))
    except PlaceholderValidationError as e:
        raise PlaceholderRuleError([f"name_slots 非法：{e}"]) from None
    if slots is None:
        slots = []
    validation = validate_payload(d, slots)
    if not validation.ok:
        # W444：只有「正文引用了未声明占位符」这一类**可自动修复**的错误才补槽；
        # 规格错/语法错/重复定义/title 违规仍然抛错走纠正重试（那些是模型理解错，
        # 猜出来的默认值只会掩盖问题）。12-27 那条 WORK1 就是这么整条丢掉的。
        slots = _autofill_slots(slots, validation)
        validation = validate_payload(d, slots)
    if not validation.ok:
        raise PlaceholderRuleError(validation.errors)
    if validation.dropped_slots:
        logger.warning(
            "[inspiration] name_slots 中未被正文引用的槽位已自动裁掉：%s",
            ",".join(sorted(validation.dropped_slots)),
        )
    placeholders.apply_validation(d, validation)
    warnings = placeholders.lint_payload(d, validation.kept_slots)
    if warnings:
        logger.warning("[inspiration] 未占位专名 L2 告警（不阻断）：%s",
                       "；".join(warnings[:10]))


# ---------------------------------------------------------------------------
# W79：尺度必须按内容推断（防 LLM 照抄 prompt 示例里的「推荐值」）
# ---------------------------------------------------------------------------

#: 必须推断的四项尺度（缺失/占位 = 未按内容生成）
INFERENCE_FIELDS = ("episodes_target", "duration_target_sec", "style", "aspect_ratio")
#: 旧版 prompt 示例里写死的默认值：四项中多项同时命中 ≈ 整组照抄示例
LEGACY_DEFAULTS: dict[str, object] = {
    "episodes_target": 10,
    "duration_target_sec": 90,
    "style": "2D国漫厚涂",
    "aspect_ratio": "9:16",
}
#: 命中几项旧默认才算「整组照抄」（单项 9:16 是合法取值，不单独判罚）
LEGACY_GROUP_THRESHOLD = 3
#: 新 prompt 示例里的占位符特征（出现即视为照抄格式）
PLACEHOLDER_HINTS = (
    "<", ">", "按内容推断", "按题材推断", "按叙事", "按平台", "按投放形态",
    "占位", "示例", "TODO",
)
EPISODES_RANGE = (5, 200)
DURATION_RANGE = (30, 600)
VALID_ASPECTS = ("9:16", "16:9", "1:1", "4:3", "3:4")
CHAPTERS_RANGE = (12, 400)
WORDS_RANGE = (1500, 4000)
LEGACY_CHAPTERS = 20
LEGACY_WORDS = 2500
NOTES_MIN_LEN = 20
NOTES_MIN_COVERAGE = 3  # inference_notes 至少要提到 3 项（四项齐全更佳）


def _as_int(value) -> int | None:
    """宽松取整：bool/None/非数字字符串一律 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if float(value).is_integer() else None
    text = str(value).strip()
    return int(text) if text.lstrip("-").isdigit() else None


def _as_text(value) -> str:
    return str(value).strip() if value is not None else ""


def _is_placeholder(value) -> bool:
    """占位符/空值：说明模型把示例原样抄回来了（或压根没填）。"""
    text = _as_text(value)
    if not text:
        return True
    return any(hint in text for hint in PLACEHOLDER_HINTS)


def _legacy_hit(field: str, value) -> bool:
    expected = LEGACY_DEFAULTS.get(field)
    if isinstance(expected, int):
        return _as_int(value) == expected
    return _as_text(value) == _as_text(expected)


def check_inference(d: DistilledInspiration) -> tuple[list[str], list[str]]:
    """自检「尺度是否按内容推断」。返回 (问题说明列表, 相关字段列表)，空 = 通过。

    判罚口径（有意收窄，避免误伤合法取值）：
    - 任一项是占位符/空 → 判照抄格式；
    - 四项中 ≥3 项等于旧版写死默认（10 / 90 / 2D国漫厚涂 / 9:16）→ 判整组照抄；
      （单项 9:16 是竖屏短剧的合法结论，不单独判罚）
    - 数值越界、画幅不在白名单、inference_notes 缺失/未覆盖 → 同样判未推断。
    """
    reasons: list[str] = []
    fields: list[str] = []
    payload = d.drama_payload if isinstance(d.drama_payload, dict) else {}

    missing = [
        f for f in INFERENCE_FIELDS
        if f not in payload or payload.get(f) is None or _as_text(payload.get(f)) == ""
    ]
    if missing:
        reasons.append("缺少必需字段：" + "、".join(missing))
        fields.extend(missing)
    copied = [
        f for f in INFERENCE_FIELDS
        if f not in missing and _is_placeholder(payload.get(f))
    ]
    if copied:
        reasons.append("疑似照抄示例占位：" + "、".join(copied))
        fields.extend(copied)
    for field in ("episodes_target", "duration_target_sec"):
        if (field in payload and field not in missing and field not in copied
                and _as_int(payload.get(field)) is None):
            reasons.append(f"{field} 不是整数：{payload.get(field)!r}")
            fields.append(field)

    legacy = [
        f for f in INFERENCE_FIELDS
        if not _is_placeholder(payload.get(f)) and _legacy_hit(f, payload.get(f))
    ]
    if len(legacy) >= LEGACY_GROUP_THRESHOLD:
        reasons.append(
            f"四项中 {len(legacy)} 项等于旧版写死默认（10/90/2D国漫厚涂/9:16）："
            + "、".join(legacy)
        )
        fields.extend(legacy)

    episodes = _as_int(payload.get("episodes_target"))
    if episodes is not None and not EPISODES_RANGE[0] <= episodes <= EPISODES_RANGE[1]:
        reasons.append(f"episodes_target={episodes} 超出 {EPISODES_RANGE[0]}–{EPISODES_RANGE[1]}")
        fields.append("episodes_target")
    duration = _as_int(payload.get("duration_target_sec"))
    if duration is not None and not DURATION_RANGE[0] <= duration <= DURATION_RANGE[1]:
        reasons.append(
            f"duration_target_sec={duration} 超出 {DURATION_RANGE[0]}–{DURATION_RANGE[1]} 秒"
        )
        fields.append("duration_target_sec")
    aspect = _as_text(payload.get("aspect_ratio"))
    if aspect and aspect not in VALID_ASPECTS and not _is_placeholder(aspect):
        reasons.append(f"aspect_ratio={aspect} 不在 {list(VALID_ASPECTS)}")
        fields.append("aspect_ratio")

    novel = d.novel_payload if isinstance(d.novel_payload, dict) else {}
    chapters = _as_int(novel.get("target_chapters"))
    words = _as_int(novel.get("words_per_chapter"))
    if chapters == LEGACY_CHAPTERS and words == LEGACY_WORDS:
        reasons.append("novel_payload 仍是旧版写死默认（20 章 / 2500 字）")
        fields.extend(["target_chapters", "words_per_chapter"])
    if chapters is not None and not CHAPTERS_RANGE[0] <= chapters <= CHAPTERS_RANGE[1]:
        reasons.append(f"target_chapters={chapters} 超出 {CHAPTERS_RANGE[0]}–{CHAPTERS_RANGE[1]}")
        fields.append("target_chapters")
    if words is not None and not WORDS_RANGE[0] <= words <= WORDS_RANGE[1]:
        reasons.append(f"words_per_chapter={words} 超出 {WORDS_RANGE[0]}–{WORDS_RANGE[1]}")
        fields.append("words_per_chapter")
    novel_used = {"target_chapters", "words_per_chapter"}
    novel_missing = [
        k for k in novel_used
        if k not in novel or novel.get(k) is None or _as_text(novel.get(k)) == ""
    ]
    if novel_missing:
        reasons.append("novel_payload 缺少：" + "、".join(sorted(novel_missing)))
        fields.extend(sorted(novel_missing))
    novel_copied = [
        k for k in novel_used
        if k not in novel_missing and _is_placeholder(novel.get(k))
    ]
    if novel_copied:
        reasons.append("novel_payload 章数/单章字数仍是占位符：" + "、".join(sorted(novel_copied)))
        fields.extend(sorted(novel_copied))

    notes = _as_text(d.inference_notes)
    if len(notes) < NOTES_MIN_LEN:
        reasons.append("inference_notes 缺失或过于简略")
        fields.append("inference_notes")
    else:
        covered = [f for f in INFERENCE_FIELDS if f in notes]
        if len(covered) < NOTES_MIN_COVERAGE:
            reasons.append("inference_notes 未覆盖尺度项（至少 3 项）")
            fields.append("inference_notes")

    return reasons, sorted(set(fields))


def normalize_inference(d: DistilledInspiration) -> list[str]:
    """把占位/越界值清掉或夹到合理区，并同步 scale_json。返回被改动的字段名。

    目的：即使模型到最后仍没推断出来，也不能把「<按内容推断>」这类字符串落库——
    下游「一键创建漫剧」会 `int(payload["episodes_target"])`，字符串直接 500。
    清掉字段后由创建侧自己的兜底值接手，卡片上另有 inference_missing 标记。
    """
    changed: list[str] = []
    payload = d.drama_payload if isinstance(d.drama_payload, dict) else {}
    if not isinstance(d.drama_payload, dict):
        d.drama_payload = payload = {}

    for field, low, high in (
        ("episodes_target", *EPISODES_RANGE),
        ("duration_target_sec", *DURATION_RANGE),
    ):
        if field not in payload:
            continue
        value = _as_int(payload.get(field))
        if value is None:
            payload.pop(field)
            changed.append(field)
            continue
        clamped = max(low, min(high, value))
        if payload.get(field) != clamped:
            payload[field] = clamped
            changed.append(field)

    if "style" in payload and _is_placeholder(payload.get("style")):
        payload.pop("style")
        changed.append("style")

    if "aspect_ratio" in payload:
        aspect = _as_text(payload.get("aspect_ratio"))
        if aspect not in VALID_ASPECTS:
            payload.pop("aspect_ratio")
            changed.append("aspect_ratio")

    novel = d.novel_payload if isinstance(d.novel_payload, dict) else {}
    if not isinstance(d.novel_payload, dict):
        d.novel_payload = novel = {}
    for field, low, high in (
        ("target_chapters", *CHAPTERS_RANGE),
        ("words_per_chapter", *WORDS_RANGE),
    ):
        if field not in novel:
            continue
        value = _as_int(novel.get(field))
        if value is None:
            novel.pop(field)
            changed.append(field)
            continue
        clamped = max(low, min(high, value))
        if novel.get(field) != clamped:
            novel[field] = clamped
            changed.append(field)

    scale = d.scale_json if isinstance(d.scale_json, dict) else {}
    episodes = _as_int(payload.get("episodes_target"))
    duration = _as_int(payload.get("duration_target_sec"))
    if episodes is not None:
        scale["episodes"] = episodes
    else:
        scale.pop("episodes", None)
    if duration is not None:
        scale["duration_sec"] = duration
    else:
        scale.pop("duration_sec", None)
    d.scale_json = scale
    return sorted(set(changed))


def _apply_inference_flags(
    d: DistilledInspiration, reasons: list[str], fields: list[str],
) -> None:
    """标记「尺度未按内容推断」：代码层可见的 inference_missing + 字段清单。"""
    d.inference_missing = True
    d.inference_missing_fields = sorted(set(fields))
    if not _as_text(d.inference_notes):
        d.inference_notes = "（模型未给出推断依据，已标记 inference_missing）"
    logger.warning(
        "[inspiration] 提炼结果未按内容推断：%s（字段：%s）",
        "；".join(reasons) or "-", ",".join(d.inference_missing_fields) or "-",
    )


def _empty_cell_view() -> dict:
    """空格子视图：用于扣除静态模板/题材库自带的文本，避免误报标题泄漏。"""
    return {
        "id": "", "genre_major": "", "tags": [], "audience": "",
        "audience_channel": "", "story_engine": "",
        "count": 0, "source_count": 0, "avg_heat_percentile": 0.0,
        "new_ratio": 0.0, "votes_sum": 0, "queries": [], "newness_mix": {},
    }


def build_correction(error: Exception) -> str:
    """把上一次的失败原因压成给模型的纠正说明（重试时追加在基准 prompt 之后）。

    只写原因与命中词，绝不带采集信号的标题/摘录——那些本来就不过提示词，
    反喂回模型等于把输入泄漏进输出侧。
    """
    if isinstance(error, ClicheNameError):
        return (
            f"上一次输出里出现了 AI 惯用名：{'、'.join(error.terms)}"
            f"（涉及字段：{'、'.join(error.fields)}）。"
            "这些人名/组织名/功法名/地名必须全部替换成本次题材下的原创专名，"
            "不得再用同类模板（如「X宗」「X门」「X阁」），也不得只改一个字凑数；"
            "其余已经合格的内容保持不变，替换后全文保持一致。"
        )
    if isinstance(error, PlaceholderValidationError):
        return (
            "上一次输出的占位符不符合契约：" + "；".join(error.errors[:8]) + "。"
            "请修正：所有具名实体一律写 {{KINDn}} 占位符（同类从 1 编号），"
            "每个被正文引用的占位符在 name_slots 里恰好声明一条（slot 前缀与 kind 一致，"
            "role/gender/era 从允许枚举取值），未引用的槽位删掉；"
            "title 保持主题短语：零占位符、不含人名/宗门/书名号《》；"
            "其余已经合格的内容保持不变。"
        )
    if isinstance(error, quality_mod.QualityError):
        # W452：确定性质量校验失败 → 逐条列出命中规则与字段，附具体改法，
        # 比「原样重发」更能提高第二次通过率（重试次数不变：仍是 2 次）。
        lines = []
        for v in error.violations[:10]:
            text = f"- {v.field}：{v.detail}（{v.rule}）"
            if v.fix:
                text += f" → 改法：{v.fix}"
            lines.append(text)
        return (
            "上一次输出的内容质量未通过（内容规范硬规则）：\n"
            + "\n".join(lines)
            + "\n请逐条修正后重新输出完整 JSON：已合格的字段不要动；"
            "story_arc 的阶段区间必须从 1 开始、无缝覆盖到 episodes_target、"
            "每段的 goal/opponent_move/cost/turn 互不重复，endgame_goal 要比首段目标高一级；"
            "title 写具体处境/目标或可验证悬念，不用夸张词、感叹号与「被X的Y」；"
            "theme 不以「被」起手、hook 不用「前3秒」起手；"
            "novel_payload.theme 写 300–800 字开头正文（场景/动作/至少一组对白）；"
            "不出现 HTML 标签、内部统计词与空泛口号；占位符总数不超过 32 个。"
        )
    return f"上一次输出未通过硬性校验：{error}。请针对这一条修正后重新输出完整 JSON。"


async def distill(

    cell: DemandCell,
    llm: BaseLLMProvider,
    *,
    model: str | None = None,
    genre_pref: str = "",
    target_block: str = "",
    avoid_block: str = "",
    avoid_hint: str = "",
    style_block: str = "",
    recent_items: list[Any] | None = None,
    style_meta: dict | None = None,
) -> DistilledInspiration:
    """LLM 提炼（硬校验失败重试 2 次，指数退避 2s/8s）。

    W248：输入是需求格画像（无标题/简介/链接）；渲染后先做标题零泄漏扫描。
    W327：`target_block` 是「目标需求格」段落（形态/题材/三信号/反证条件），
    基线 prompt 同样带上它，避免静态段落被当成泄漏。
    W441：`avoid_block` 是「近 7 天已用过的母题」清单（两条生成路径都注入）；
    `avoid_hint` 是母题撞车后的**重写指引**（由 pipeline 生成，只写维度名与标题，
    不含正文），追加在基准 prompt 之后，且同样计入泄漏基线。
    W79 追加一道「尺度是否按内容推断」的自检：命中占位符/整组旧默认/越界/缺少
    inference_notes 时，**前几次**照常重试；最后一次仍不合格就放行但标记
    `inference_missing`（不把占位符落库，也不因一个数字废掉整次付费运行）。

    W452：`style_block` 是「本轮风格与轮换」清单（紧跟 avoid_block 注入，基线 prompt
    同样带上，避免静态段落被当成泄漏）；`recent_items` 给确定性校验做「连续同开头」
    比对；`style_meta` 非空即表示这是真实生成路径 → `validate_distilled` 开启
    内容质量层（离线复检不传，保持旧口径）。
    """
    genre_map = render_genre_map()
    base_prompt = render_distill_prompt(
        cell.to_view(), genre_map=genre_map, genre_pref=genre_pref,
        target_block=target_block, avoid_block=avoid_block, style_block=style_block,
    )
    baseline = render_distill_prompt(
        _empty_cell_view(), genre_map=genre_map, genre_pref=genre_pref,
        target_block=target_block, avoid_block=avoid_block, style_block=style_block,
    )
    rewrite = ""
    if avoid_hint.strip():
        rewrite = REWRITE_HEADER + avoid_hint.strip()
        base_prompt += rewrite
        baseline += rewrite
    assert_no_title_leak(
        base_prompt,
        [s.title for s in cell.signals],
        baseline_prompt=baseline,
    )
    extra = {"model": model} if model else {}
    last: Exception | None = None
    # W388：每次重试都从基准 prompt 重建 + 本次失败原因，不叠加前几轮的纠正段
    prompt = base_prompt
    max_tokens = DISTILL_MAX_TOKENS
    for attempt in range(DISTILL_RETRIES + 1):
        try:
            parsed = await llm.chat_structured(
                prompt,
                DistilledInspiration,
                system_prompt=DISTILL_SYSTEM,
                temperature=0.6,
                max_tokens=max_tokens,
                **extra,
            )
            validate_distilled(
                parsed, cell=cell, recent_items=recent_items, style_meta=style_meta,
            )
            parsed.demand_cell_id = cell.cell_id
            reasons, fields = check_inference(parsed)
            if reasons and attempt < DISTILL_RETRIES:
                raise InspirationError("尺度未按内容推断：" + "；".join(reasons))
            changed = normalize_inference(parsed)
            if reasons:
                _apply_inference_flags(parsed, reasons, fields + changed)
            return parsed
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= DISTILL_RETRIES:
                break
            delay = DISTILL_BACKOFF[attempt] if attempt < len(DISTILL_BACKOFF) else DISTILL_BACKOFF[-1]
            if isinstance(e, LLMTruncatedError):
                # W444：截断是**输出预算**问题，不是内容问题——原样重发同一个
                # max_tokens 只会再被 reasoning 吃满一次（12-27 那次就是 3 连截断）。
                # 直接升档，且不追加纠正段（模型没错，是预算不够）。
                previous = max_tokens
                max_tokens = max(max_tokens, DISTILL_MAX_TOKENS_CEILING)
                logger.warning(
                    "[inspiration] 提炼输出被截断（max_tokens=%d），升档到 %d 重试"
                    "（第 %d 次重试）：%s",
                    previous, max_tokens, attempt + 1, e,
                )
            else:
                logger.warning(
                    "[inspiration] 提炼校验失败（第 %d 次重试）: %s: %s",
                    attempt + 1, type(e).__name__, e,
                )
                # 下一次带纠正：命中词清单 / 具体失败原因，比原样重发更能提高通过率
                prompt = base_prompt + CORRECTION_HEADER + build_correction(e)
            await asyncio.sleep(delay)
    assert last is not None
    # W458：**保留最后一次的真实异常类型**（QualityError / PlaceholderValidationError /
    # LLMTruncatedError …），不要统一包成 InspirationError——否则 pipeline 里
    # `except QualityError` 收不到，内容质量拒收会被当成系统故障记 failed。
    raise last

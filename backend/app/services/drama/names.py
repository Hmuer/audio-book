# -*- coding: utf-8 -*-
"""W399：漫剧「起名阶段」接入。

职责（单一入口，供 pipeline / season_text / 路由 / 导出闸门复用）：

1. `ensure_names`：在 outline 入口幂等调用——项目有 `name_slots_json` 且台账缺名时，
   用 naming 服务确定性生成推荐名并写入 `name_ledger`（owner_type='drama'），
   默认自动采用、不阻塞后续阶段；已有/锁定/手选名不覆盖。
2. 占位符渲染：从灵感带入的项目文本/字段在进入 LLM 前按台账替换为真名；
   未解析的占位符一律清掉（跳过起名时走旧行为），绝不把 `{{...}}` 交给 LLM。
3. prompt 注入「可用名清单」（硬约束：不得自造专名）。
4. 改名：bump `names_version`、更新对应资产名与 `asset_profile` 内容版本 hash，
   走 `content_invalidation` 的 asset_profile 路径，返回受影响集；**不自动替换已生成文本**。
5. 残留占位符扫描：内容提交（episode_script）/ 合成 / 导出前扫描 `{{...}}` 并给可读阻断原因；
   `NAMING_ENABLED=false` 只关闭新生成，不关闭残留拦截。

占位符解析/渲染优先复用后端·通用的 `services/naming/placeholders.py`（W398）；
该模块尚未合并时用本文件内的最小等价实现兜底，避免因并行开发产生导入冲突。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any, Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from .util import jdump, jload

logger = logging.getLogger(__name__)

try:  # W398（后端·通用）；文件存在但导入失败时回退本文件最小实现
    from ..naming import placeholders as _ph
except Exception:  # noqa: BLE001
    _ph = None

from ..naming import banks as _naming_banks
from ..naming import core as _naming_core
from ..naming import kinds as _naming_kinds
from ..naming import ledger as _naming_ledger

OWNER_TYPE = "drama"
#: 派生 seed 的 stage_version（`owner|slot|batch|naming_version|stage_version`）
#: 与 naming.core.resolve_seed 的默认值保持一致，方便外部按默认参数复算。
NAMES_STAGE_VERSION = "1"

PROJECT_NAME_FIELDS: tuple[str, ...] = (
    "title", "logline", "theme", "hook", "protagonist_json", "script_source_text",
)
#: 导出/成片前扫描的项目源字段（渲染台账名后仍残留才阻断）
PROJECT_SCAN_FIELDS: tuple[str, ...] = (
    "title", "logline", "theme", "hook", "protagonist_json", "outline_json",
)
EPISODE_SCAN_FIELDS: tuple[str, ...] = (
    "title", "synopsis", "prev_summary", "logline", "outline_json",
    "script_json", "scenes_json",
)
SHOT_SCAN_FIELDS: tuple[str, ...] = (
    "scene_desc", "lines_json", "character_action", "scene_tags",
    "lighting_and_atmosphere", "audio_effects", "image_prompt", "video_prompt",
    "shot_language_json", "staging", "eyeline",
)
ASSET_SCAN_FIELDS: tuple[str, ...] = (
    "name", "drama_function", "desc_json", "profile_json",
)
#: W410：`PATCH /api/drama/projects/{id}` 实际可写入的文本字段。
#: 请求里任一字段非 None 即视为「会改文本字段」，触发源字段整体视图的占位符 L0 校验。
PROJECT_PATCH_TEXT_FIELDS: tuple[str, ...] = (
    "title", "logline", "audience", "genre_major", "genre_minor",
    "theme", "hook", "style",
)
#: W410：校验用的「改动后整体项目文本视图」：项目模板字段（含本入口不可直接编辑的
#: protagonist_json / script_source_text，仍按整体聚合校验）+ 可编辑文本字段。
PROJECT_VALIDATION_FIELDS: tuple[str, ...] = (
    "title", "logline", "theme", "hook", "protagonist_json", "script_source_text",
    "audience", "genre_major", "genre_minor", "style",
)

_KIND_LABELS: dict[str, str] = dict(getattr(_naming_kinds, "LABELS", {}) or {})
_GENDER_LABELS = {"male": "男", "female": "女", "unknown": "中性"}
_ERA_LABELS = {"modern": "现代", "ancient": "古风", "xianxia": "古风"}
_ROLE_LABELS: dict[str, str] = {}
if _ph is not None:
    _KIND_LABELS = {**_KIND_LABELS, **dict(getattr(_ph, "KIND_LABELS", {}) or {})}
    _ROLE_LABELS = dict(getattr(_ph, "ROLE_LABELS", {}) or {})

_ANY_BRACE_RE = re.compile(r"\{\{[^{}\n]*\}\}")
_VALID_RE = re.compile(
    r"\{\{(P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK)([1-9][0-9]?)\}\}"
)
_SLOT_RE = re.compile(
    r"^(P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK)([1-9][0-9]?)$"
)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class NameSlotNotFound(Exception):
    code = "NAME_SLOT_NOT_FOUND"
    status = 404


class NameSlotUnsupported(Exception):
    code = "UNSUPPORTED_SLOT_COUNT"
    status = 422


class NameAssetConflict(Exception):
    code = "NAME_ASSET_CONFLICT"
    status = 409


class PlaceholderResidue(RuntimeError):
    """服务端合成/导出被残留占位符阻断（可读原因带 token 与字段路径）。"""

    code = "PLACEHOLDER_RESIDUE"
    status = 409

    def __init__(self, residues: list[dict], message: str | None = None) -> None:
        self.residues = list(residues or [])
        super().__init__(message or residue_message(self.residues))


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 占位符基础（优先用 W398 placeholders；不可用时最小回退）
# ---------------------------------------------------------------------------

def _valid_tokens(text: str) -> list[str]:
    raw = str(text or "")
    if not raw:
        return []
    if _ph is not None:
        try:
            return [f"{{{{{slot}}}}}" for slot in _ph.find_placeholders(raw)]
        except Exception:  # noqa: BLE001
            pass
    return [m.group(0) for m in _VALID_RE.finditer(raw)]


def _bad_tokens(text: str) -> list[str]:
    raw = str(text or "")
    if not raw:
        return []
    if _ph is not None:
        try:
            # 注意：调用方可能把 JSON 文本传进来（嵌套对象结尾就是 `}}`），
            # 不能把孤立 `}}` 当残破占位符；半截检测由 find_residue_tokens 只查 `{{`。
            return [
                str(x) for x in _ph.find_bad_placeholders(raw)
                if str(x) != "halves:{{/}}"
            ]
        except Exception:  # noqa: BLE001
            pass
    good = [(m.start(), m.end()) for m in _VALID_RE.finditer(raw)]
    out: list[str] = []
    for m in _ANY_BRACE_RE.finditer(raw):
        if any(s <= m.start() and m.end() <= e for s, e in good):
            continue
        out.append(m.group(0))
    return out


def find_residue_tokens(text: Any) -> list[str]:
    """返回文本里残留的占位符 token（合法的不渲染占位符 + 非法双花括号体/半截花括号）。"""
    raw = str(text or "")
    if not raw:
        return []
    out: list[str] = []
    for token in _valid_tokens(raw):
        if token and token not in out:
            out.append(token)
    for token in _bad_tokens(raw):
        if token and token not in out:
            out.append(token)
    # 兜底：任何 `{{...}}` 都算残留（含未识别 kind / 小写等）
    for m in _ANY_BRACE_RE.finditer(raw):
        token = m.group(0)
        if token not in out:
            out.append(token)
    stripped = _ANY_BRACE_RE.sub("", raw)
    # JSON 嵌套对象结尾天然有 `}}`，不能把 `}}` 误判为残破占位符；
    # 但残留的 `{{` 一定异常（合法 JSON/文本里不会出现未闭合的双左花括号）。
    if "{{" in stripped and "halves:{{" not in out:
        out.append("halves:{{")
    return out


def _norm_mapping(mapping: Mapping[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (mapping or {}).items():
        if value is None:
            continue
        slot = str(key or "").strip()
        if not slot:
            continue
        text = str(value)
        if slot.startswith("{{") and slot.endswith("}}"):
            inner = slot[2:-2]
            out[inner] = text
            out[slot] = text
        else:
            out[slot] = text
            out["{{" + slot + "}}"] = text
    return out


def render_placeholder_text(
    text: Any, mapping: Mapping[str, str] | None, *, missing: str = "keep",
) -> str:
    """渲染占位符（单趟；mapping 支持 slot 名或完整 token 两种 key）。"""
    raw = str(text or "")
    if not raw:
        return ""
    norm = _norm_mapping(mapping)
    if _ph is not None:
        try:
            return _ph.render_text(raw, norm, missing=missing)
        except Exception:  # noqa: BLE001
            pass

    def _sub(m: re.Match[str]) -> str:
        token = m.group(0)
        slot = f"{m.group(1)}{m.group(2)}"
        if slot in norm:
            return norm[slot]
        if token in norm:
            return norm[token]
        if missing == "empty":
            return ""
        if missing == "raise":
            raise ValueError(f"缺少槽位名称：{slot}")
        return token

    return _VALID_RE.sub(_sub, raw)


def sanitize_for_prompt(text: Any, mapping: Mapping[str, str] | None = None) -> str:
    """进 LLM 的数据文本：已解析的替换为真名；未解析/非法占位符一律清掉。"""
    if text is None:
        return ""
    raw = str(text)
    if not raw:
        return ""
    rendered = render_placeholder_text(raw, mapping or {}, missing="empty")
    rendered = _ANY_BRACE_RE.sub("", rendered)
    # 只清残留的 `{{`；不能动 `}}`——JSON 文本（protagonist_json / context_pack）
    # 的嵌套对象结尾天然是 `}}`，替换掉会破坏 JSON。
    return rendered.replace("{{", "")


def parse_slots(raw: Any) -> list[dict]:
    """解析 `name_slots_json`（None/空 → []；坏 JSON → [] 并 warning）。"""
    if raw is None:
        return []
    parsed: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            logger.warning("[drama.names] name_slots_json 不是合法 JSON（忽略）")
            return []
    if not isinstance(parsed, list):
        return []
    out: list[dict] = []
    for spec in parsed:
        if not isinstance(spec, Mapping):
            continue
        slot = str(spec.get("slot") or "").strip()
        if not slot:
            continue
        kind = str(spec.get("kind") or "").strip().upper()
        if not kind:
            m = _SLOT_RE.match(slot)
            kind = m.group(1) if m else ""
        if kind not in _naming_kinds.KINDS:
            continue
        item = dict(spec)
        item["slot"] = slot
        item["kind"] = kind
        try:
            item["count"] = max(1, int(spec.get("count") or 1))
        except (TypeError, ValueError):
            item["count"] = 1
        out.append(item)
    return out


def project_slots(project: DramaProject | None) -> list[dict]:
    if project is None:
        return []
    return parse_slots(getattr(project, "name_slots_json", None))


def _json_or_text(value: Any) -> Any:
    """JSON 字符串解析成对象（供占位符校验递归扫描）；不是合法 JSON 时原样返回。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return value


def _project_validation_view(
    project: DramaProject, updates: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """改动后的项目文本整体视图（只读，不写库）。"""
    overrides = updates or {}
    view: dict[str, Any] = {}
    for field in PROJECT_VALIDATION_FIELDS:
        if field in overrides and overrides[field] is not None:
            value = overrides[field]
        else:
            value = getattr(project, field, None)
        if field == "protagonist_json":
            # JSON 文本里的嵌套对象结尾天然是 `}}`，不解析会被误判成残破占位符
            value = _json_or_text(value)
        view[field] = value
    return view


def project_placeholder_invalid_message(errors: Iterable[str]) -> str:
    """422 PLACEHOLDER_INVALID 的可读摘要（字段 + 占位符 + 怎么改）。"""
    items = [str(e).strip() for e in (errors or []) if str(e).strip()]
    shown = "；".join(items[:8])
    if len(items) > 8:
        shown += f"；…另有 {len(items) - 8} 条"
    return (
        f"项目文本占位符校验未通过：{shown}。请修正后再保存："
        "合法占位符格式为 {{KINDn}}（大写类目 + 序号，如 {{P1}}、{{SECT1}}）"
        "且须在项目槽位中声明；title 只能写主题短语，不得含占位符或书名号《》。"
    )


def validate_project_source_patch(
    project: DramaProject, updates: Mapping[str, Any] | None = None,
) -> list[str]:
    """W410：有槽位项目的源字段编辑前 L0 校验（不写库、不裁剪槽位）。

    - 旧项目（`name_slots_json IS NULL`）由调用方跳过、旧行为；这里也再兜底放行；
    - 校验「改动后的整体项目文本视图」：非法占位符语法、引用未声明槽位、
      引用槽位前缀/kind 不一致、title 规则；
    - 槽位规格里的 role/gender/era/tone/count 等元数据不由本入口校验（项目槽位
      是创建时已 L0 校验的快照），本入口只关心文本引用到的 slot 声明与前缀/kind；
    - 未引用的槽位**不自动裁掉**（项目槽位与台账绑定，可能只被别的字段引用）；
    - 返回可读错误列表（每条含字段 + 占位符 + 修正建议）；空列表 = 通过。
    """
    if getattr(project, "name_slots_json", None) is None:
        return []
    if _ph is None:
        return ["占位符校验模块不可用，暂时无法校验项目文本"]
    try:
        raw_slots = _ph.parse_name_slots(project.name_slots_json) or []
    except Exception as e:  # noqa: BLE001 - 槽位数据损坏时不放行文本修改
        return [f"项目 name_slots_json 数据损坏：{e}"]
    if not isinstance(raw_slots, list):
        return ["项目 name_slots_json 数据损坏：槽位规格必须是数组"]
    slot_re = getattr(_ph, "SLOT_NAME_RE", None) or _SLOT_RE
    roles_by_kind = getattr(_ph, "ROLES_BY_KIND", {}) or {}
    declared_kind: dict[str, str] = {}
    declared_names: set[str] = set()
    # 给 placeholders.validate_payload 用的最小合法槽位（只保留 slot/kind/role，
    # 避免槽位其它元数据问题被误判成文本编辑错误）；前缀/kind 一致性下面单独查。
    canonical_slots: list[dict] = []
    for spec in raw_slots:
        if not isinstance(spec, Mapping):
            continue
        slot = str(spec.get("slot") or "").strip()
        if not slot:
            continue
        declared_names.add(slot)
        declared_kind[slot] = str(spec.get("kind") or "").strip().upper()
        match = slot_re.match(slot)
        if not match:
            continue  # 非法槽位名不可能被合法占位符引用
        prefix = match.group(1)
        roles = roles_by_kind.get(prefix) or ()
        if not roles:
            continue
        canonical_slots.append({"slot": slot, "kind": prefix, "role": roles[0]})
    view = _project_validation_view(project, updates)
    try:
        result = _ph.validate_payload(view, canonical_slots)
    except Exception as e:  # noqa: BLE001
        return [f"占位符校验失败：{type(e).__name__}: {e}"]
    errors: list[str] = []
    seen: set[str] = set()

    def add(msg: str) -> None:
        text = str(msg or "").strip()
        if text and text not in seen:
            seen.add(text)
            errors.append(text)

    for path, text in _ph.iter_text_values(view):
        field = path or "项目文本"
        for bad in _ph.find_bad_placeholders(text):
            shown = "孤立的 {{ 或 }}" if str(bad) == "halves:{{/}}" else str(bad)
            add(
                f"{field} 含非法占位符「{shown}」：占位符须写成 {{{{KINDn}}}}"
                "（大写类目+序号，如 {{P1}}、{{SECT1}}），请改正或删除"
            )
        refs = list(dict.fromkeys(_ph.find_placeholders(text)))
        unknown = [t for t in refs if t not in declared_names]
        if unknown:
            tokens = "、".join("{{" + t + "}}" for t in dict.fromkeys(unknown))
            add(
                f"{field} 引用了未在项目槽位中声明的占位符 {tokens}："
                "请改用 name_slots 已声明的槽位（如 {{P1}}），或删除该占位符"
            )
        for token in refs:
            if token in unknown:
                continue
            match = slot_re.match(token)
            expected = match.group(1) if match else ""
            declared = declared_kind.get(token) or ""
            if expected and declared and declared != expected:
                add(
                    f"{field} 引用的占位符 {{{{{token}}}}} 前缀 {expected} 与项目槽位声明的 "
                    f"kind={declared} 不一致：请核对槽位声明或改用类型匹配的占位符"
                )
    title_value = view.get("title")
    if title_value is not None:
        title_text = str(title_value or "")
        for raw_msg in _ph.validate_title(title_text):
            msg = str(raw_msg)
            if "不得包含占位符" in msg:
                tokens = [f"{{{{{t}}}}}" for t in _ph.find_placeholders(title_text)]
                tokens += [
                    str(b) for b in _ph.find_bad_placeholders(title_text)
                    if str(b) != "halves:{{/}}"
                ]
                if tokens:
                    msg = (
                        f"title 含占位符 {'、'.join(dict.fromkeys(tokens))}："
                        "title 是工作标题，不得包含占位符；需要书名请把 {{WORKn}} "
                        "放到正文/槽位里，标题改成主题短语"
                    )
            add(msg)
    if not errors and not result.ok:
        errors = [str(e) for e in result.errors] or ["项目文本未通过占位符校验"]
    return errors


def resolve_name_ctx(project: Any, name_ctx: Any = None) -> Any:
    """显式 name_ctx 优先；否则用最近一次 load/ensure 缓存在 project 上的上下文。

    同步 prompt builder（build_outline_prompt 等）拿不到 DB 会话时，靠这个
    让「先 ensure_names/load_name_context、再直接拼 prompt」也能渲染台账名；
    仍没有则返回 None（渲染器会清掉占位符，按旧行为兜底）。
    """
    if name_ctx is not None:
        return name_ctx
    return getattr(project, "_name_ctx", None)


def slot_token(slot: str) -> str:
    return "{{" + str(slot or "").strip() + "}}"


def _kind_label(kind: str) -> str:
    return _KIND_LABELS.get(str(kind or "").upper(), str(kind or ""))


def _role_label(role: Any) -> str:
    text = str(role or "").strip()
    if not text:
        return ""
    return _ROLE_LABELS.get(text, text)


def slot_label(spec: Mapping[str, Any]) -> str:
    """槽位人读标签（与 W398 的 chip 文案对齐；不依赖 placeholders 也可用）。"""
    try:
        if _ph is not None:
            return str(_ph.slot_label(spec))
    except Exception:  # noqa: BLE001
        pass
    role = _role_label(spec.get("role"))
    kind = _kind_label(slot_kind(spec))
    name = role or kind or str(spec.get("slot") or "")
    bits: list[str] = []
    gender = spec.get("gender")
    if gender in _GENDER_LABELS:
        bits.append(_GENDER_LABELS[str(gender)])
    era = spec.get("era")
    if era in _ERA_LABELS:
        bits.append(_ERA_LABELS[str(era)])
    suffix = f"（{'·'.join(bits)}）" if bits else ""
    return f"待命名·{name}{suffix}"


def slot_kind(spec: Mapping[str, Any]) -> str:
    kind = str(spec.get("kind") or "").strip().upper()
    if kind:
        return kind
    m = _SLOT_RE.match(str(spec.get("slot") or "").strip())
    return m.group(1) if m else ""


def _slot_count(spec: Mapping[str, Any]) -> int:
    try:
        return max(1, int(spec.get("count") or 1))
    except (TypeError, ValueError):
        return 1


def _ensure_supported_slot(spec: Mapping[str, Any]) -> None:
    """W401：`count>1` 的槽位当前无法在台账（一个 slot 一行）里表达，显式拒绝。"""
    count = _slot_count(spec)
    if count > 1:
        raise NameSlotUnsupported(
            f"槽位「{spec.get('slot')}」count={count}：一个槽位只支持 1 个名字，"
            "不支持 count>1（请拆成多个槽位或改为 count=1）"
        )


def _slot_generate_params(spec: Mapping[str, Any], *, count: int) -> tuple[str, dict]:
    """槽位规格 → naming.generate 参数（只传该 kind 支持的筛选，非法值忽略）。

    W401：优先复用并行 W398 的 `placeholders.slots_to_naming_params`（其输出形状已统一为
    `tone` 单个合法字符串），再按 naming 的 `filters_for` 二次校验；若该函数不存在/抛错
    或返回旧 shape（list），仍按本文件的兼容逻辑取该 kind 词表内第一个合法 tone。
    """
    kind = slot_kind(spec)
    if kind not in _naming_kinds.KINDS:
        raise ValueError(f"非法 kind：{kind}")
    ph_params: dict[str, Any] = {}
    if _ph is not None and hasattr(_ph, "slots_to_naming_params"):
        try:
            raw_params = _ph.slots_to_naming_params(spec)
            if isinstance(raw_params, Mapping):
                ph_params = dict(raw_params)
                ph_kind = str(ph_params.get("kind") or "").strip().upper()
                if ph_kind in _naming_kinds.KINDS:
                    kind = ph_kind
        except Exception:  # noqa: BLE001 - 并行模块实现差异时回退本文件逻辑
            ph_params = {}
    allowed = set(_naming_kinds.filters_for(kind))
    kwargs: dict[str, Any] = {}
    gender = ph_params.get("gender", spec.get("gender"))
    if gender is not None and str(gender).strip() not in ("", "无") and "gender" in allowed:
        g = _naming_kinds.normalize_gender(gender)
        if g in _naming_kinds.GENDER_OPTIONS:
            kwargs["gender"] = g
    era = ph_params.get("era", spec.get("era"))
    if era is not None and str(era).strip() not in ("", "无") and "era" in allowed:
        e = _naming_kinds.normalize_era(era)
        if e in _naming_kinds.ERA_OPTIONS:
            kwargs["era"] = e
    if "tone" in allowed:
        tone_raw = ph_params.get("tone", spec.get("tone"))
        candidates = list(tone_raw) if isinstance(tone_raw, (list, tuple)) else (
            [tone_raw] if isinstance(tone_raw, str) else []
        )
        vocab = set(_naming_kinds.tone_vocab(kind))
        for tone in candidates:
            text = str(tone or "").strip()
            if text and text in vocab:
                kwargs["tone"] = text
                break
    if "surname" in allowed:
        surname = spec.get("surname")
        if isinstance(surname, str):
            surname = surname.strip()
            if 1 <= len(surname) <= 2 and all("\u4e00" <= ch <= "\u9fff" for ch in surname):
                kwargs["surname"] = surname
    if "length" in allowed:
        length = spec.get("length")
        if isinstance(length, int) and not isinstance(length, bool):
            lo, hi = _naming_kinds.LENGTH_RANGE[kind]
            if lo <= length <= hi:
                kwargs["length"] = length
    return kind, kwargs


def _generate_with_fallback(
    project: DramaProject, spec: Mapping[str, Any], *, count: int,
    exclude: Iterable[str], used_names: Iterable[str], batch: int = 0,
) -> tuple[str, dict, str, list[str]]:
    """按确定性降级链生成候选（W401）。

    顺序：`full`（全部筛选）→ `relax_tone`（丢 tone）→ `relax_era`（丢 tone+era）
    → `pool`（推荐池：不传任何筛选）。仅在 `insufficient_candidates` 时降级；
    仍不足则抛最后一次 NamingError（由调用方决定是否跳过该槽位）。
    """
    kind, full = _slot_generate_params(spec, count=count)
    tiers: list[tuple[str, dict, list[str]]] = [("full", dict(full), [])]
    if "tone" in full:
        dropped = [k for k in ("tone",) if k in full]
        tiers.append((
            "relax_tone", {k: v for k, v in full.items() if k != "tone"}, dropped,
        ))
    if "tone" in full or "era" in full:
        dropped = [k for k in ("tone", "era") if k in full]
        kw = {k: v for k, v in full.items() if k not in ("tone", "era")}
        if not any(t[1] == kw for t in tiers):
            tiers.append(("relax_era", kw, dropped))
    if full:
        tiers.append((
            "pool", {}, [k for k in ("tone", "era", "gender", "surname", "length")
                         if k in full],
        ))
    last: Exception | None = None
    for tier_name, kw, dropped in tiers:
        try:
            res = _naming_core.generate(
                kind, count, exclude=list(exclude), used_names=list(used_names),
                **_seed_kwargs(project, spec["slot"], batch), **kw,
            )
            return kind, res, tier_name, dropped
        except Exception as e:  # noqa: BLE001
            last = e
            code = str(getattr(e, "code", "") or "")
            if code != _naming_kinds.ERROR_INSUFFICIENT:
                raise
    assert last is not None
    raise last


def _owner_uid(project: DramaProject | None, fallback: int | None = None) -> int | None:
    uid = getattr(project, "owner_user_id", None)
    return uid if uid is not None else fallback


# ---------------------------------------------------------------------------
# 名称上下文
# ---------------------------------------------------------------------------

def empty_name_context() -> dict:
    return {
        "has_slots": False,
        "naming_enabled": bool(getattr(settings, "NAMING_ENABLED", True)),
        "skipped": False,
        "naming_version": _naming_banks.naming_version(),
        "slots": [],
        "entries": [],
        "by_slot": {},
        "available_names": [],
        "mapping": {},
        "unresolved_slots": [],
        "unsupported_slots": [],
        "names_version": 0,
        "generated": [],
    }


async def load_name_context(
    session: AsyncSession, project: DramaProject, *,
    entries: list[dict] | None = None, owner_user_id: int | None = None,
) -> dict:
    """读项目槽位 + 台账 → 可用名清单 / 占位符映射 / 未解析槽位。

    - 项目无 slots（旧项目/旧灵感）：走旧行为，available_names/mapping 为空；
    - `names_skipped=true` 或（未显式跳过但）没有台账名：不注入清单，映射为空
      （prompt 渲染器会把占位符清掉；导出闸门是否阻断见 `preserve_missing`）；
    - `NAMING_ENABLED=false` 只关闭新生成：已有台账名照常使用。
    """
    slots = project_slots(project)
    uid = _owner_uid(project, owner_user_id)
    if entries is None:
        entries = []
        try:
            entries = await _naming_ledger.list_entries(
                session, owner_user_id=uid, owner_type=OWNER_TYPE,
                owner_id=str(project.id),
            )
        except Exception as e:  # noqa: BLE001 - 台账读取失败按无台账处理
            logger.warning("[drama.names] 台账读取失败 drama=%s: %s: %s",
                           str(project.id)[:8], type(e).__name__, e)
            entries = []
    by_slot: dict[str, dict] = {}
    for entry in entries:
        slot = str(entry.get("slot") or "")
        if slot:
            by_slot[slot] = entry
    skipped = bool(getattr(project, "names_skipped", False))
    slot_map = {s["slot"]: s for s in slots}
    available_names: list[dict] = []
    mapping: dict[str, str] = {}
    if slots and not skipped:
        # 按槽位定义顺序输出，保证 prompt 稳定
        ordered_slots = [s["slot"] for s in slots]
        ordered_slots += sorted(set(by_slot) - set(ordered_slots))
        for slot in ordered_slots:
            entry = by_slot.get(slot)
            if entry is None or not entry.get("name"):
                continue
            spec = slot_map.get(slot) or {"slot": slot, "kind": entry.get("kind") or ""}
            label = slot_label(spec)
            available_names.append({
                **entry,
                "role": spec.get("role"),
                "gender": spec.get("gender"),
                "era": spec.get("era"),
                "tone": spec.get("tone") if spec.get("tone") is not None
                else (entry.get("tone") or []),
                "slot_label": label,
            })
            mapping[slot] = str(entry["name"])
    unresolved = [s["slot"] for s in slots if s["slot"] not in mapping]
    unsupported = [s["slot"] for s in slots if _slot_count(s) > 1]
    ctx = {
        "has_slots": bool(slots),
        "naming_enabled": bool(getattr(settings, "NAMING_ENABLED", True)),
        "skipped": skipped,
        "naming_version": _naming_banks.naming_version(),
        "slots": slots,
        "entries": list(entries),
        "by_slot": by_slot,
        "available_names": available_names,
        "mapping": mapping,
        "unresolved_slots": unresolved,
        "unsupported_slots": unsupported,
        "names_version": int(getattr(project, "names_version", 0) or 0),
        "generated": [],
    }
    try:
        setattr(project, "_name_ctx", ctx)
    except Exception:  # noqa: BLE001 - 只读/替身对象缓存失败不影响结果
        pass
    return ctx


def normalize_name_context(value: Any) -> dict:
    """把 prompt builder 收到的 name_ctx / 可用名列表 / 映射统一成上下文形状。"""
    if not value:
        return {"mapping": {}, "available_names": [], "skipped": False}
    if isinstance(value, dict) and (
        "mapping" in value or "available_names" in value or "skipped" in value
    ):
        return value
    if isinstance(value, Mapping):
        mapping: dict[str, str] = {}
        for key, name in value.items():
            if name:
                mapping[str(key)] = str(name)
        return {"mapping": mapping, "available_names": [], "skipped": False}
    if isinstance(value, (list, tuple)):
        mapping = {}
        available: list[dict] = []
        for item in value:
            if isinstance(item, Mapping) and item.get("slot") and item.get("name"):
                available.append(dict(item))
                mapping[str(item["slot"])] = str(item["name"])
        return {"mapping": mapping, "available_names": available, "skipped": False}
    return {"mapping": {}, "available_names": [], "skipped": False}


def render_project_fields(
    project: DramaProject, name_ctx: Any = None, *, preserve_missing: bool = False,
) -> dict[str, str]:
    """渲染项目里的灵感带入字段（不写库；prompt / 导出各自决定 missing 策略）。

    - `preserve_missing=False`（进 LLM / 跳过起名的旧行为）：未解析/非法占位符清掉；
    - `preserve_missing=True`（导出闸门）：未解析占位符保留，交给残留扫描阻断；
      跳过起名时强制清掉（旧行为可正常导出）。
    """
    ctx = normalize_name_context(resolve_name_ctx(project, name_ctx))
    mapping = ctx.get("mapping") or {}
    if ctx.get("skipped"):
        preserve_missing = False
    out: dict[str, str] = {}
    for field in PROJECT_NAME_FIELDS:
        value = getattr(project, field, None)
        if value is None:
            out[field] = ""
            continue
        text = str(value)
        if preserve_missing:
            out[field] = render_placeholder_text(text, mapping, missing="keep")
        else:
            out[field] = sanitize_for_prompt(text, mapping)
    return out


def available_names_block(name_ctx: Any = None) -> str:
    """渲染 prompt 用的「可用名清单」硬约束块；无可用名/跳过时返回空串。"""
    ctx = normalize_name_context(name_ctx)
    if ctx.get("skipped"):
        return ""
    items = ctx.get("available_names") or []
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        slot = str(item.get("slot") or "").strip()
        name = str(item.get("name") or "").strip()
        if not slot or not name or (slot, name) in seen:
            continue
        seen.add((slot, name))
        kind_text = _kind_label(item.get("kind") or "")
        role_text = _role_label(item.get("role"))
        parts: list[str] = []
        if kind_text:
            parts.append(kind_text)
        if role_text:
            parts.append(role_text)
        gender = item.get("gender")
        if gender in _GENDER_LABELS:
            parts.append(_GENDER_LABELS[str(gender)])
        era = item.get("era")
        if era in _ERA_LABELS:
            parts.append(_ERA_LABELS[str(era)])
        tone = item.get("tone")
        if isinstance(tone, (list, tuple)) and tone:
            parts.append("/".join(str(t) for t in tone if str(t).strip()))
        desc = "｜".join(p for p in parts if p)
        suffix = f"（{desc}）" if desc else ""
        lines.append(f"- {slot}{suffix} = {name}")
    if not lines:
        return ""
    return (
        "\n**可用名清单（硬约束：只允许使用下列名字，不得自造专名、不得改名、"
        "不得新增清单外的专名）**：\n"
        + "\n".join(lines)
        + "\n角色/场景/道具/组织/功法/称号等专名必须逐字复用上面某个名字；"
        "同一槽位始终对应同一实体；需要清单未覆盖的对象时用通用称谓，"
        "不要编造新专名。\n"
    )


# ---------------------------------------------------------------------------
# ensure_names（outline 入口幂等自愈）
# ---------------------------------------------------------------------------

def _seed_kwargs(project: DramaProject, slot: str, batch: int) -> dict:
    return {
        "owner_id": str(project.id), "slot": str(slot), "batch": int(batch),
        "stage_version": NAMES_STAGE_VERSION,
    }


async def ensure_names(
    session: AsyncSession, project: DramaProject, *,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    """幂等生成缺失槽位的推荐名并自动采用。

    规则：
    - 项目无 slots → 直接返回（旧行为，不追溯）；
    - `NAMING_ENABLED=false` → 不生成（已有台账名仍返回供渲染/注入）；
    - `names_skipped=true` → 不生成也不注入（旧行为）；
    - 已有活跃行且有名字 / 已锁定 → 不覆盖；
    - 生成失败只 warning，不阻塞 outline。
    """
    slots = project_slots(project)
    if not slots:
        ctx = await load_name_context(session, project, entries=[],
                                      owner_user_id=owner_user_id)
        ctx["generated"] = []
        return ctx

    uid = _owner_uid(project, owner_user_id)
    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(project.id),
    )
    by_slot = {e["slot"]: e for e in entries if e.get("slot")}
    generated: list[dict] = []
    failed_slots: list[dict] = []
    unsupported_slots: list[str] = []
    enabled = bool(getattr(settings, "NAMING_ENABLED", True))
    skipped = bool(getattr(project, "names_skipped", False))
    if enabled and not skipped:
        used = [str(e.get("name")) for e in entries if e.get("name")]
        for spec in slots:
            slot = spec["slot"]
            existing = by_slot.get(slot)
            if existing is not None and existing.get("name"):
                continue
            if existing is not None and existing.get("locked"):
                continue
            if _slot_count(spec) > 1:
                unsupported_slots.append(slot)
                logger.warning(
                    "[drama.names] 槽位 count>1 暂不支持（跳过自动起名）drama=%s slot=%s count=%s",
                    str(project.id)[:8], slot, _slot_count(spec),
                )
                continue
            try:
                # W401：筛选组合候选不足时按 deterministic 降级链放宽（tone → era → 推荐池）
                kind, res, tier, dropped = _generate_with_fallback(
                    project, spec, count=1, exclude=used, used_names=used, batch=0,
                )
                candidates = res.get("candidates") or []
                if not candidates:
                    continue
                if tier != "full":
                    logger.warning(
                        "[drama.names] 槽位筛选候选不足，已降级 drama=%s slot=%s tier=%s dropped=%s",
                        str(project.id)[:8], slot, tier, ",".join(dropped) or "-",
                    )
                adopted = await _naming_ledger.adopt_entry(
                    session, owner_user_id=uid, owner_type=OWNER_TYPE,
                    owner_id=str(project.id), slot=slot, kind=kind,
                    candidate=candidates[0], seed=res.get("seed"),
                    naming_version=res.get("naming_version"),
                    stage_version=NAMES_STAGE_VERSION, locked=False, commit=False,
                )
                entry = adopted["entry"]
                by_slot[slot] = entry
                entries = [e for e in entries if e.get("slot") != slot] + [entry]
                if entry.get("name"):
                    used.append(str(entry["name"]))
                generated.append({
                    "slot": slot, "kind": kind, "name": entry.get("name"),
                    "entry_id": entry.get("id"),
                    "tier": tier, "degraded": tier != "full",
                    "dropped_filters": list(dropped),
                })
            except Exception as e:  # noqa: BLE001 - 单个槽位失败不阻断整季
                failed_slots.append({"slot": slot, "error": f"{type(e).__name__}: {e}"})
                logger.warning(
                    "[drama.names] 自动起名失败（跳过槽位）drama=%s slot=%s: %s: %s",
                    str(project.id)[:8], slot, type(e).__name__, e,
                )
    if generated:
        if commit:
            await session.commit()
            entries = await _naming_ledger.list_entries(
                session, owner_user_id=uid, owner_type=OWNER_TYPE,
                owner_id=str(project.id),
            )
        else:
            await session.flush()
    ctx = await load_name_context(session, project, entries=entries,
                                  owner_user_id=uid)
    ctx["generated"] = generated
    ctx["degraded_slots"] = [g for g in generated if g.get("degraded")]
    ctx["failed_slots"] = failed_slots
    ctx["unsupported_slots"] = sorted(
        set(ctx.get("unsupported_slots") or []) | set(unsupported_slots)
    )
    return ctx


async def ensure_names_for_project(
    drama_id: str, *, owner_user_id: int | None = None,
) -> dict:
    """独立入口（pipeline / season_text 的 outline 入口用）：永不抛，失败走旧行为。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            project = await s.get(DramaProject, drama_id)
            if project is None:
                return empty_name_context()
            return await ensure_names(s, project, owner_user_id=owner_user_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama.names] ensure_names 失败（按旧行为继续）drama=%s: %s: %s",
                       str(drama_id)[:8], type(e).__name__, e)
        ctx = empty_name_context()
        ctx["error"] = f"{type(e).__name__}: {e}"
        return ctx


async def load_name_context_for_project(drama_id: str) -> dict:
    """独立入口：只读台账上下文；失败返回空上下文（调用方渲染器会清占位符）。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            project = await s.get(DramaProject, drama_id)
            if project is None:
                return empty_name_context()
            return await load_name_context(s, project)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama.names] 名称上下文读取失败 drama=%s: %s: %s",
                       str(drama_id)[:8], type(e).__name__, e)
        return empty_name_context()


# ---------------------------------------------------------------------------
# 候选 / 选名 / 锁定 / 跳过
# ---------------------------------------------------------------------------

def _spec_for_slot(project: DramaProject, slot: str) -> dict:
    slots = project_slots(project)
    for spec in slots:
        if spec["slot"] == str(slot):
            return spec
    raise NameSlotNotFound(f"项目没有槽位「{slot}」")


def candidates_for_slot(
    project: DramaProject, slot: str, *,
    existing_names: Iterable[str] | None = None,
    batch: int = 0, count: int = 5, current: str | None = None,
) -> dict:
    """复用 naming 服务生成候选（不写库）；换一个/换一批由 batch 驱动。"""
    spec = _spec_for_slot(project, slot)
    _ensure_supported_slot(spec)
    kind, kwargs = _slot_generate_params(spec, count=count)
    n = max(1, min(int(count or 5), int(_naming_core.MAX_COUNT)))
    used = [str(x) for x in (existing_names or []) if str(x).strip()]
    if current and str(current) not in used:
        used.append(str(current))
    res = _naming_core.generate(
        kind, n, exclude=used, used_names=used,
        **_seed_kwargs(project, spec["slot"], max(0, int(batch or 0))), **kwargs,
    )
    return {
        "slot": spec["slot"],
        "kind": kind,
        "kind_label": _kind_label(kind),
        "label": slot_label(spec),
        "batch": max(0, int(batch or 0)),
        "next_batch": max(0, int(batch or 0)) + 1,
        "seed": res.get("seed"),
        "naming_version": res.get("naming_version"),
        "current": current,
        "candidates": res.get("candidates") or [],
    }


async def names_state(
    session: AsyncSession, project: DramaProject, *,
    candidate_count: int = 3, owner_user_id: int | None = None,
) -> dict:
    """给前端的项目级起名状态：槽位 + 当前名 + 候选（含换一批的 batch 语义）。"""
    ctx = await load_name_context(session, project, owner_user_id=owner_user_id)
    candidate_count = max(0, min(int(candidate_count or 0), 10))
    existing_names = [str(e.get("name")) for e in ctx["entries"] if e.get("name")]
    items: list[dict] = []
    for spec in ctx["slots"]:
        slot = spec["slot"]
        entry = ctx["by_slot"].get(slot)
        current_name = entry.get("name") if entry else None
        count = _slot_count(spec)
        supported = count <= 1
        item = {
            "slot": slot,
            "kind": spec["kind"],
            "kind_label": _kind_label(spec["kind"]),
            "role": spec.get("role"),
            "role_label": _role_label(spec.get("role")),
            "label": slot_label(spec),
            "gender": spec.get("gender"),
            "era": spec.get("era"),
            "tone": spec.get("tone") or [],
            "count": count,
            "count_supported": supported,
            "name": current_name,
            "current": entry,
            "locked": bool(entry.get("locked")) if entry else False,
            "source": entry.get("source") if entry else None,
            "missing": not bool(current_name),
            "candidates": [],
        }
        if not supported:
            item["warning"] = (
                f"count={count} 暂不支持：一个槽位只维护 1 个名字；请拆成多个槽位或改为 count=1"
            )
        if candidate_count and supported and ctx["naming_enabled"] and not ctx["skipped"]:
            try:
                cand = candidates_for_slot(
                    project, slot, existing_names=existing_names,
                    batch=0, count=candidate_count, current=current_name,
                )
                item["candidates"] = cand["candidates"]
                item["next_batch"] = cand["next_batch"]
            except Exception as e:  # noqa: BLE001 - 候选生成失败不影响状态读取
                item["candidate_error"] = f"{type(e).__name__}: {e}"
        items.append(item)
    raw_placeholders: list[dict] = []
    for field in PROJECT_NAME_FIELDS:
        value = getattr(project, field, None)
        for token in find_residue_tokens(value):
            raw_placeholders.append({"field": field, "token": token})
    return {
        "drama_id": str(project.id),
        "naming_enabled": ctx["naming_enabled"],
        "has_slots": ctx["has_slots"],
        "skipped": ctx["skipped"],
        "names_skipped": bool(getattr(project, "names_skipped", False)),
        "names_version": int(getattr(project, "names_version", 0) or 0),
        "naming_version": ctx["naming_version"],
        "slots": items,
        "entries": ctx["entries"],
        "unresolved_slots": ctx["unresolved_slots"],
        "unsupported_slots": ctx.get("unsupported_slots") or [],
        "available_names": ctx["available_names"],
        "project_placeholders": raw_placeholders,
    }


async def lock_name(
    session: AsyncSession, project: DramaProject, slot: str, locked: bool, *,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    spec = _spec_for_slot(project, slot)
    _ensure_supported_slot(spec)
    uid = _owner_uid(project, owner_user_id)
    result = await _naming_ledger.set_lock(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(project.id),
        slot=str(slot), locked=bool(locked), commit=False,
    )
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {
        "slot": str(slot),
        "locked": bool(locked),
        "entry": result.get("entry"),
        "changed": bool(result.get("changed")),
    }


async def skip_names(
    session: AsyncSession, project: DramaProject, skipped: bool = True, *,
    commit: bool = True,
) -> dict:
    """设置/取消「跳过起名」。只改 flag，不删台账、不生成新名。"""
    project.names_skipped = bool(skipped)
    project.updated_at = _utcnow()
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {"names_skipped": bool(project.names_skipped)}


async def select_name(
    session: AsyncSession, project: DramaProject, slot: str, name: str, *,
    locked: bool | None = None, actor_user_id: int | None = None,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    """选名/改名。

    - 首次起名（原来没有名字）→ 只写台账；
    - 改名（原来有名字且换了）→ bump names_version；把绑定该槽位的资产改名；
      为对应 `asset_profile` 追加内容版本并更新 hash；经 `content_invalidation`
      （asset_profile 路径）生成 pending 失效并返回受影响集。**不改已生成的分集
      剧本/分镜/台词文本**（也不跑 rename_names.py）。
    """
    spec = _spec_for_slot(project, slot)
    _ensure_supported_slot(spec)
    uid = _owner_uid(project, owner_user_id)
    slot = str(slot)
    kind = spec["kind"]
    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(project.id),
    )
    old_entry = next((e for e in entries if e.get("slot") == slot), None)
    old_name = old_entry.get("name") if old_entry else None
    result = await _naming_ledger.write_entry(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(project.id),
        slot=slot, kind=kind, name=name, source="manual", locked=locked,
        commit=False,
    )
    entry = result["entry"]
    new_name = entry.get("name")
    renamed = bool(old_name) and old_name != new_name
    project_changed = False
    if bool(getattr(project, "names_skipped", False)):
        project.names_skipped = False
        project_changed = True
    invalidations: list[dict] = []
    affected_eps: set[str] = set()
    affected_shots: set[int] = set()
    updated_assets: list[dict] = []
    if renamed:
        project.names_version = int(getattr(project, "names_version", 0) or 0) + 1
        project_changed = True
        assets = list((await session.execute(
            select(DramaAsset).where(DramaAsset.drama_id == project.id)
            .order_by(DramaAsset.id)
        )).scalars().all())
        touched: list[DramaAsset] = []
        for asset in assets:
            profile = jload(asset.profile_json, {}) or {}
            if not isinstance(profile, dict):
                profile = {}
            slot_owned = str(profile.get("name_slot") or "") == slot
            if not slot_owned and str(asset.name or "") != old_name:
                continue
            target_name = str(new_name)
            if str(asset.name or "") != target_name:
                for other in assets:
                    if (other.id != asset.id and other.kind == asset.kind
                            and str(other.name or "") == target_name):
                        raise NameAssetConflict(
                            f"资产名称冲突：{asset.kind}/「{target_name}」已存在，"
                            "请先处理同名资产再改名"
                        )
                asset.name = target_name
                touched.append(asset)
            if str(profile.get("name_slot") or "") != slot:
                profile["name_slot"] = slot
                asset.profile_json = jdump(profile)
                if asset not in touched:
                    touched.append(asset)
            asset.updated_at = _utcnow()
        if touched:
            await session.flush()
            from . import content_invalidation as invalidation_mod
            from . import content_versions as versions_mod

            for asset in touched:
                try:
                    content = await versions_mod.read_business_content(
                        session, project.id, "asset_profile", str(asset.id),
                    )
                    cur = await versions_mod.current_version_row(
                        session, project.id, "asset_profile", str(asset.id),
                    )
                    cur_version = int(cur["version"]) if cur else 0
                    cur_locked = bool(cur["locked"]) if cur else False
                    ver = await versions_mod.append_content_version(
                        session, drama_id=project.id, target_type="asset_profile",
                        target_id=str(asset.id), content=content, source="human",
                        expected_version=cur_version, base_version=cur_version,
                        edit_note=f"name_ledger rename: {old_name}→{new_name}",
                        actor_user_id=actor_user_id, locked=cur_locked,
                        write_business=False,
                    )
                    if ver is None:
                        continue
                    inv = await invalidation_mod.on_content_saved(
                        session, drama_id=project.id, target_type="asset_profile",
                        target_id=str(asset.id), version_id=int(ver["version"] or 0),
                    )
                    invalidations.append(inv)
                    affected_eps.update(str(x) for x in inv.get("affected_episode_ids") or [])
                    affected_shots.update(
                        int(x) for x in inv.get("affected_shot_ids") or []
                    )
                except Exception as e:  # noqa: BLE001 - 单资产失效失败不丢改名结果
                    logger.warning(
                        "[drama.names] 改名后写失效失败 asset=%s: %s: %s",
                        asset.id, type(e).__name__, e,
                    )
                updated_assets.append({
                    "id": int(asset.id), "kind": asset.kind, "name": asset.name,
                })
    if project_changed:
        project.updated_at = _utcnow()
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {
        "slot": slot,
        "kind": kind,
        "name": new_name,
        "old_name": old_name,
        "renamed": renamed,
        "names_version": int(getattr(project, "names_version", 0) or 0),
        "locked": bool(entry.get("locked")),
        "entry": entry,
        "invalidations": invalidations,
        "affected_episode_ids": sorted(affected_eps),
        "affected_shot_ids": sorted(affected_shots),
        "updated_assets": updated_assets,
        "requires_confirm": bool(affected_eps),
    }


# ---------------------------------------------------------------------------
# 资产 name_slot 映射
# ---------------------------------------------------------------------------

async def name_slot_by_name(session: AsyncSession, project: DramaProject) -> dict[str, str]:
    """{台账真名: slot}（未跳过时）；供 outline 落库写 profile_json.name_slot。"""
    ctx = await load_name_context(session, project)
    if ctx.get("skipped"):
        return {}
    return {
        str(item["name"]): str(item["slot"])
        for item in ctx.get("available_names") or []
        if item.get("name")
    }


# ---------------------------------------------------------------------------
# 残留占位符扫描（导出 / 合成 / 内容提交）
# ---------------------------------------------------------------------------

def _scan_text(path: str, value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            value = str(value)
    out = []
    for token in find_residue_tokens(value):
        out.append({"path": path, "token": token})
    return out


def scan_content_value(value: Any, *, path: str = "") -> list[dict]:
    """递归扫描提交内容（dict/list/str）里的残留占位符。"""
    if value is None:
        return []
    if isinstance(value, str):
        return _scan_text(path or "content", value)
    if isinstance(value, Mapping):
        out: list[dict] = []
        for key, child in value.items():
            if str(key) == "name_slots":
                continue
            child_path = f"{path}.{key}" if path else str(key)
            out.extend(scan_content_value(child, path=child_path))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for idx, child in enumerate(value):
            out.extend(scan_content_value(child, path=f"{path}[{idx}]"))
        return out
    return []


def _dedupe_residues(residues: Iterable[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for item in residues:
        key = (str(item.get("path") or ""), str(item.get("token") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": key[0], "token": key[1]})
    return out


def residue_message(residues: list[dict]) -> str:
    tokens: list[str] = []
    for item in residues or []:
        token = str(item.get("token") or "")
        if token and token not in tokens:
            tokens.append(token)
    where = ""
    if residues:
        first = residues[0]
        where = f"（首处：{first.get('path')} = {first.get('token')}）"
    return (
        "内容中仍有未渲染的占位符（{{...}}），已阻断：请先完成起名/选名，"
        "或重新生成包含占位符的文本"
        + ("：" + "、".join(tokens[:8]) if tokens else "")
        + where
    )


async def project_placeholder_residue(
    session: AsyncSession, project: DramaProject, *, ctx: dict | None = None,
) -> list[dict]:
    """项目源文本（灵感带入字段）渲染后仍残留的占位符。

    渲染策略：已选名照常替换；未选名保留 → 阻断（提示先完成起名）；
    显式跳过起名 → 清掉占位符（旧行为可导出）。
    """
    ctx = ctx if ctx is not None else await load_name_context(session, project)
    preserve = not bool(ctx.get("skipped"))
    rendered = render_project_fields(project, ctx, preserve_missing=preserve)
    residues: list[dict] = []
    for field in PROJECT_SCAN_FIELDS:
        if field in rendered:
            value = rendered[field]
        else:
            value = getattr(project, field, None)
        residues.extend(_scan_text(f"project.{field}", value))
    return _dedupe_residues(residues)


async def asset_placeholder_residue(
    session: AsyncSession, project: DramaProject,
) -> list[dict]:
    rows = list((await session.execute(
        select(DramaAsset).where(DramaAsset.drama_id == project.id)
        .order_by(DramaAsset.id)
    )).scalars().all())
    residues: list[dict] = []
    for asset in rows:
        for field in ASSET_SCAN_FIELDS:
            residues.extend(_scan_text(f"asset[{asset.id}].{field}", getattr(asset, field, None)))
    return _dedupe_residues(residues)


async def episode_placeholder_residue(
    session: AsyncSession, project: DramaProject, episode: DramaEpisode | None = None,
    shots: list[Any] | None = None, *, include_assets: bool = True,
) -> list[dict]:
    """分集相关全部可输出文本的残留占位符（项目源字段 + 集 + 镜 + 资产）。"""
    residues: list[dict] = []
    residues.extend(await project_placeholder_residue(session, project))
    if episode is not None:
        for field in EPISODE_SCAN_FIELDS:
            residues.extend(
                _scan_text(f"episode[{episode.idx}].{field}", getattr(episode, field, None))
            )
        if shots is None:
            shots = list((await session.execute(
                select(DramaShot).where(DramaShot.episode_id == episode.id)
                .order_by(DramaShot.idx)
            )).scalars().all())
    for shot in shots or []:
        for field in SHOT_SCAN_FIELDS:
            residues.extend(
                _scan_text(f"shot[{getattr(shot, 'idx', '?')}].{field}",
                           getattr(shot, field, None))
            )
    if include_assets:
        residues.extend(await asset_placeholder_residue(session, project))
    return _dedupe_residues(residues)

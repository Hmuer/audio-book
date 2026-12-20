# -*- coding: utf-8 -*-
"""W405：小说「起名阶段」接入（对齐 W392 §5.3–§5.5 与漫剧 W399 已落地模式）。

职责（单一入口，供 orchestrator / 路由 / 导出闸门 / 有声书桥复用）：

1. `ensure_names`：在 `names` 阶段（concept → names → bible）幂等调用——项目有
   `name_slots_json` 且台账缺名时，用 naming 服务确定性生成推荐名并写入
   `name_ledger`（owner_type='novel'、owner_id=job_id），默认自动采用、不阻塞后续阶段；
   已有/锁定/手选名不覆盖；候选不足按确定性降级链（tone → era → 池）放宽。
2. 占位符渲染：灵感带入的 `theme/notes` 与 concept 卡文本在进入 LLM/导出前按台账替换；
   未解析的占位符进 LLM 时清掉（跳过起名 = 旧行为），导出闸门保留以阻断。
3. prompt 注入「可用名清单」（硬约束：不得自造专名）。
4. 改名：bump `job.names_version`、重命名 `NovelCharacter.name` 并同步 `payload["characters"]`，
   扫描已生成大纲/章节 → 返回受影响集供确认；**不自动替换已生成正文**。
   小说没有 `content_invalidation` / `content_versions`，因此不伪造版本传播机制，
   只在 payload 记 `names_invalidations` / `stale_after_rename`。
5. 残留占位符扫描：导出 / 上架包 / 转有声书前扫描 `{{...}}` 并给可读阻断原因；
   `NAMING_ENABLED=false` 只关新生成，不关残留拦截。

占位符解析/渲染优先复用 `services/naming/placeholders.py`（W398）；
该模块不可用时用本文件内的最小等价实现兜底。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import CreationJob, NovelChapterDraft, NovelCharacter
from ...db.session import get_session_factory

logger = logging.getLogger(__name__)

try:  # W398（后端·通用）；文件存在但导入失败时回退本文件最小实现
    from ..naming import placeholders as _ph
except Exception:  # noqa: BLE001
    _ph = None

from ..naming import NamingError
from ..naming import banks as _naming_banks
from ..naming import core as _naming_core
from ..naming import kinds as _naming_kinds
from ..naming import ledger as _naming_ledger
from ..naming.filters import normalize_name as _normalize_name
from ..naming.filters import sanitize_user_name as _sanitize_name

OWNER_TYPE = "novel"
#: 台账错误码（W409 两段式确认需要在不写库的前提下复现同样的错误）
_ERR_SLOT_LOCKED = str(getattr(_naming_kinds, "ERROR_SLOT_LOCKED", "slot_locked"))
_ERR_NAME_CONFLICT = str(getattr(_naming_kinds, "ERROR_NAME_CONFLICT", "name_conflict"))
#: 派生 seed 的 stage_version（`owner|slot|batch|naming_version|stage_version`）
NAMES_STAGE_VERSION = "1"

#: 灵感带入、需要按台账渲染的 payload 字段
PARAM_FIELDS: tuple[str, ...] = ("theme", "notes")
CONCEPT_TEXT_FIELDS: tuple[str, ...] = ("title", "premise")
CONCEPT_LIST_FIELDS: tuple[str, ...] = ("selling_points", "title_candidates")
#: concept 卡里不参与渲染但需要扫描残留的字段（枚举，正常不该有专名）
CONCEPT_SCAN_FIELDS: tuple[str, ...] = ("title", "premise", "genre", "audience")
OUTLINE_CHAPTER_FIELDS: tuple[str, ...] = (
    "title", "summary", "goal", "conflict", "key_events", "hooks", "foreshadow",
)
OUTLINE_VOLUME_FIELDS: tuple[str, ...] = ("title", "summary")
CHAPTER_SCAN_FIELDS: tuple[str, ...] = ("title", "body")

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
    """服务端导出/合成被残留占位符阻断（可读原因带 token 与字段路径）。"""

    code = "PLACEHOLDER_RESIDUE"
    status = 409

    def __init__(self, residues: list[dict], message: str | None = None) -> None:
        self.residues = list(residues or [])
        super().__init__(message or residue_message(self.residues))


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None = None) -> str:
    return (value or _utcnow()).replace(microsecond=0).isoformat()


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
            # 调用方可能把 JSON 文本传进来（嵌套对象结尾就是 `}}`），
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
    """返回文本里残留的占位符 token（合法未渲染 + 非法双花括号体/半截）。"""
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
    # JSON 嵌套对象结尾天然有 `}}`；残留的 `{{` 一定异常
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
    # 只清残留的 `{{`；不能动 `}}`——JSON 文本的嵌套对象结尾天然是 `}}`。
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
            logger.warning("[novel.names] name_slots_json 不是合法 JSON（忽略）")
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


def job_slots(job: CreationJob | None) -> list[dict]:
    if job is None:
        return []
    return parse_slots(getattr(job, "name_slots_json", None))


def resolve_name_ctx(job: Any, name_ctx: Any = None) -> Any:
    """显式 name_ctx 优先；否则用最近一次 load/ensure 缓存在 job 上的上下文。"""
    if name_ctx is not None:
        return name_ctx
    return getattr(job, "_name_ctx", None)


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
    """槽位人读标签（与灵感页 chip 文案对齐；不依赖 placeholders 也可用）。"""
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
    """`count>1` 的槽位无法在台账（一个 slot 一行）里表达，显式拒绝。"""
    count = _slot_count(spec)
    if count > 1:
        raise NameSlotUnsupported(
            f"槽位「{spec.get('slot')}」count={count}：一个槽位只支持 1 个名字，"
            "不支持 count>1（请拆成多个槽位或改为 count=1）"
        )


def _slot_generate_params(spec: Mapping[str, Any], *, count: int) -> tuple[str, dict]:
    """槽位规格 → naming.generate 参数（只传该 kind 支持的筛选，非法值忽略）。"""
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
    job: CreationJob, spec: Mapping[str, Any], *, count: int,
    exclude: Iterable[str], used_names: Iterable[str], batch: int = 0,
    seed_text: str | None = None,
) -> tuple[str, dict, str, list[str]]:
    """按确定性降级链生成候选：`full` → `relax_tone` → `relax_era` → `pool`。

    仅在 `insufficient_candidates` 时降级；仍不足则抛最后一次 NamingError
    （由调用方决定是否跳过该槽位，不让阶段卡死）。

    `seed_text`：显式字符串 seed（W413 重抽用；core 走 sha256 派生，仍完全确定）。
    给了它就不再走 `owner|slot|batch|naming_version|stage_version` 派生，其余不变。
    """
    kind, full = _slot_generate_params(spec, count=count)
    tiers: list[tuple[str, dict, list[str]]] = [("full", dict(full), [])]
    if "tone" in full:
        tiers.append((
            "relax_tone", {k: v for k, v in full.items() if k != "tone"}, ["tone"],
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
            if seed_text:
                seed_kw: dict[str, Any] = {"seed": str(seed_text)}
            else:
                seed_kw = dict(_seed_kwargs(job, spec["slot"], batch))
            res = _naming_core.generate(
                kind, count, exclude=list(exclude), used_names=list(used_names),
                **seed_kw, **kw,
            )
            return kind, res, tier_name, dropped
        except Exception as e:  # noqa: BLE001
            last = e
            code = str(getattr(e, "code", "") or "")
            if code != _naming_kinds.ERROR_INSUFFICIENT:
                raise
    assert last is not None
    raise last


def _owner_uid(job: Any, fallback: int | None = None) -> int | None:
    uid = getattr(job, "owner_user_id", None)
    return uid if uid is not None else fallback


def _payload(job: CreationJob | None) -> dict:
    if job is None:
        return {}
    raw = getattr(job, "payload_json", None)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _params(payload: Mapping[str, Any]) -> dict:
    value = payload.get("params")
    return dict(value) if isinstance(value, Mapping) else {}


def _concept(payload: Mapping[str, Any]) -> dict:
    value = payload.get("concept")
    return dict(value) if isinstance(value, Mapping) else {}


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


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
    session: AsyncSession, job: CreationJob, *,
    entries: list[dict] | None = None, owner_user_id: int | None = None,
) -> dict:
    """读任务槽位 + 台账 → 可用名清单 / 占位符映射 / 未解析槽位。

    - 任务无 slots（旧任务/旧灵感）：走旧行为，available_names/mapping 为空；
    - `names_skipped=true` 或没有台账名：不注入清单，映射为空
      （prompt 渲染器把占位符清掉；导出闸门按 `preserve_missing` 决定是否阻断）；
    - `NAMING_ENABLED=false` 只关闭新生成：已有台账名照常使用。
    - `unresolved_slots` **只含可命名槽位**（`count<=1`）里还没有名字的；
      `count>1` 槽位（一个 slot 只维护 1 个名字，不支持起名/重抽/选名）只进
      `unsupported_slots`，不算「未命名」——否则前端会永远显示「还有 N 个未命名」
      却既没有可点动作、也走不到补齐/重抽。
    """
    slots = job_slots(job)
    uid = _owner_uid(job, owner_user_id)
    if entries is None:
        entries = []
        try:
            entries = await _naming_ledger.list_entries(
                session, owner_user_id=uid, owner_type=OWNER_TYPE,
                owner_id=str(job.job_id),
            )
        except Exception as e:  # noqa: BLE001 - 台账读取失败按无台账处理
            logger.warning("[novel.names] 台账读取失败 job=%s: %s: %s",
                           str(job.job_id)[:8], type(e).__name__, e)
            entries = []
    by_slot: dict[str, dict] = {}
    for entry in entries:
        slot = str(entry.get("slot") or "")
        if slot:
            by_slot[slot] = entry
    skipped = bool(getattr(job, "names_skipped", False))
    slot_map = {s["slot"]: s for s in slots}
    available_names: list[dict] = []
    mapping: dict[str, str] = {}
    if slots and not skipped:
        ordered_slots = [s["slot"] for s in slots]
        ordered_slots += sorted(set(by_slot) - set(ordered_slots))
        for slot in ordered_slots:
            entry = by_slot.get(slot)
            if entry is None or not entry.get("name"):
                continue
            spec = slot_map.get(slot) or {"slot": slot, "kind": entry.get("kind") or ""}
            available_names.append({
                **entry,
                "role": spec.get("role"),
                "gender": spec.get("gender"),
                "era": spec.get("era"),
                "tone": spec.get("tone") if spec.get("tone") is not None
                else (entry.get("tone") or []),
                "slot_label": slot_label(spec),
            })
            mapping[slot] = str(entry["name"])
    unsupported = [s["slot"] for s in slots if _slot_count(s) > 1]
    unsupported_set = set(unsupported)
    unresolved = [s["slot"] for s in slots
                  if s["slot"] not in mapping and s["slot"] not in unsupported_set]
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
        "names_version": int(getattr(job, "names_version", 0) or 0),
        "generated": [],
    }
    try:
        setattr(job, "_name_ctx", ctx)
    except Exception:  # noqa: BLE001 - 只读/替身对象缓存失败不影响结果
        pass
    return ctx


def normalize_name_context(value: Any) -> dict:
    """把调用方收到的 name_ctx / 可用名列表 / 映射统一成上下文形状。"""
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


def render_job_fields(
    job: CreationJob, payload: Mapping[str, Any] | None = None,
    name_ctx: Any = None, *, preserve_missing: bool = False,
) -> dict[str, Any]:
    """渲染灵感带入 + concept 卡的可命名文本（不写库）。

    - `preserve_missing=False`（进 LLM / 跳过起名的旧行为）：未解析/非法占位符清掉；
    - `preserve_missing=True`（导出闸门）：未解析占位符保留，交给残留扫描阻断；
      跳过起名时强制清掉（旧行为可正常导出）。
    返回 `{title, theme, notes, premise, selling_points(list), title_candidates(list)}`。
    """
    ctx = normalize_name_context(resolve_name_ctx(job, name_ctx))
    mapping = ctx.get("mapping") or {}
    if ctx.get("skipped"):
        preserve_missing = False
    payload = _payload(job) if payload is None else payload
    params = _params(payload)
    concept = _concept(payload)

    def _one(value: Any) -> str:
        if value is None:
            return ""
        text = str(value)
        if preserve_missing:
            return render_placeholder_text(text, mapping, missing="keep")
        return sanitize_for_prompt(text, mapping)

    def _list(value: Any) -> list[str]:
        items = value if isinstance(value, (list, tuple)) else ([value] if value else [])
        out: list[str] = []
        for item in items:
            text = _one(item).strip()
            if text:
                out.append(text)
        return out

    out: dict[str, Any] = {
        "title": _one(getattr(job, "title", None)),
        "theme": _one(params.get("theme")),
        "notes": _one(params.get("notes")),
        "premise": _one(concept.get("premise")),
        "selling_points": _list(concept.get("selling_points")),
        "title_candidates": _list(concept.get("title_candidates")),
    }
    return out


def render_concept_title(job: CreationJob, payload: Mapping[str, Any] | None = None,
                         name_ctx: Any = None) -> str:
    """渲染 concept 书名（`{{WORK1}}` → 台账名）；仍有占位符/为空时返回空串。"""
    ctx = normalize_name_context(resolve_name_ctx(job, name_ctx))
    mapping = ctx.get("mapping") or {}
    payload = _payload(job) if payload is None else payload
    raw = _concept(payload).get("title") or ""
    rendered = render_placeholder_text(raw, mapping, missing="keep").strip()
    if not rendered or find_residue_tokens(rendered):
        return ""
    return rendered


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
# ensure_names（names 阶段 / 旧任务自愈）
# ---------------------------------------------------------------------------

def _seed_kwargs(job: CreationJob, slot: str, batch: int) -> dict:
    return {
        "owner_id": str(job.job_id), "slot": str(slot), "batch": int(batch),
        "stage_version": NAMES_STAGE_VERSION,
    }


async def ensure_names(
    session: AsyncSession, job: CreationJob, *,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    """幂等生成缺失槽位的推荐名并自动采用（默认不锁定）。

    规则：
    - 任务无 slots → 直接返回（旧行为，不追溯）；
    - `NAMING_ENABLED=false` → 不生成（已有台账名仍返回供渲染/注入）；
    - `names_skipped=true` → 不生成也不注入（旧行为）；
    - 已有活跃行且有名字 / 已锁定 → 不覆盖；
    - 生成失败只 warning，不阻塞 bible/characters。
    """
    slots = job_slots(job)
    if not slots:
        ctx = await load_name_context(session, job, entries=[],
                                      owner_user_id=owner_user_id)
        ctx["generated"] = []
        return ctx

    uid = _owner_uid(job, owner_user_id)
    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
    )
    by_slot = {e["slot"]: e for e in entries if e.get("slot")}
    generated: list[dict] = []
    failed_slots: list[dict] = []
    unsupported_slots: list[str] = []
    enabled = bool(getattr(settings, "NAMING_ENABLED", True))
    skipped = bool(getattr(job, "names_skipped", False))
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
                    "[novel.names] 槽位 count>1 暂不支持（跳过自动起名）job=%s slot=%s count=%s",
                    str(job.job_id)[:8], slot, _slot_count(spec),
                )
                continue
            try:
                kind, res, tier, dropped = _generate_with_fallback(
                    job, spec, count=1, exclude=used, used_names=used, batch=0,
                )
                candidates = res.get("candidates") or []
                if not candidates:
                    continue
                if tier != "full":
                    logger.warning(
                        "[novel.names] 槽位筛选候选不足，已降级 job=%s slot=%s tier=%s dropped=%s",
                        str(job.job_id)[:8], slot, tier, ",".join(dropped) or "-",
                    )
                adopted = await _naming_ledger.adopt_entry(
                    session, owner_user_id=uid, owner_type=OWNER_TYPE,
                    owner_id=str(job.job_id), slot=slot, kind=kind,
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
            except Exception as e:  # noqa: BLE001 - 单个槽位失败不阻断后续阶段
                failed_slots.append({"slot": slot, "error": f"{type(e).__name__}: {e}"})
                logger.warning(
                    "[novel.names] 自动起名失败（跳过槽位）job=%s slot=%s: %s: %s",
                    str(job.job_id)[:8], slot, type(e).__name__, e,
                )
    if generated:
        if commit:
            await session.commit()
            entries = await _naming_ledger.list_entries(
                session, owner_user_id=uid, owner_type=OWNER_TYPE,
                owner_id=str(job.job_id),
            )
        else:
            await session.flush()
    ctx = await load_name_context(session, job, entries=entries, owner_user_id=uid)
    ctx["generated"] = generated
    ctx["degraded_slots"] = [g for g in generated if g.get("degraded")]
    ctx["failed_slots"] = failed_slots
    ctx["unsupported_slots"] = sorted(
        set(ctx.get("unsupported_slots") or []) | set(unsupported_slots)
    )
    return ctx


async def ensure_names_for_job(
    job_id: str, *, owner_user_id: int | None = None,
) -> dict:
    """独立入口（orchestrator / 路由用）：永不抛，失败按旧行为继续。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            job = await s.get(CreationJob, job_id)
            if job is None:
                return empty_name_context()
            return await ensure_names(s, job, owner_user_id=owner_user_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[novel.names] ensure_names 失败（按旧行为继续）job=%s: %s: %s",
                       str(job_id)[:8], type(e).__name__, e)
        ctx = empty_name_context()
        ctx["error"] = f"{type(e).__name__}: {e}"
        return ctx


async def load_name_context_for_job(job_id: str) -> dict:
    """独立入口：只读台账上下文；失败返回空上下文（渲染器会清占位符）。"""
    factory = get_session_factory()
    try:
        async with factory() as s:
            job = await s.get(CreationJob, job_id)
            if job is None:
                return empty_name_context()
            return await load_name_context(s, job)
    except Exception as e:  # noqa: BLE001
        logger.warning("[novel.names] 名称上下文读取失败 job=%s: %s: %s",
                       str(job_id)[:8], type(e).__name__, e)
        return empty_name_context()


async def prompt_name_context(job_id: str) -> dict:
    """给 orchestrator 的只读视图：台账上下文 + 渲染后的 job 字段 + 清单块。

    返回 `{ctx, fields, available_names, mapping, skipped, has_slots, concept_title}`；
    `concept_title` 是渲染干净的 concept 书名（`{{WORK1}}` 已换成台账名）；
    仍有残留占位符或为空时给空串，调用方据此决定是否改写 `job.title`。
    任何失败都返回空上下文（渲染器把占位符清掉，按旧行为继续）。
    """
    factory = get_session_factory()
    empty = {
        "ctx": empty_name_context(),
        "fields": {},
        "available_names": "",
        "mapping": {},
        "skipped": False,
        "has_slots": False,
        "concept_title": "",
    }
    try:
        async with factory() as s:
            job = await s.get(CreationJob, job_id)
            if job is None:
                return empty
            payload = _payload(job)
            ctx = await load_name_context(s, job)
            fields = render_job_fields(job, payload, ctx)
            return {
                "ctx": ctx,
                "fields": fields,
                "available_names": available_names_block(ctx),
                "mapping": dict(ctx.get("mapping") or {}),
                "skipped": bool(ctx.get("skipped")),
                "has_slots": bool(ctx.get("has_slots")),
                "concept_title": render_concept_title(job, payload, ctx),
            }
    except Exception as e:  # noqa: BLE001
        logger.warning("[novel.names] prompt 上下文读取失败 job=%s: %s: %s",
                       str(job_id)[:8], type(e).__name__, e)
        return empty


# ---------------------------------------------------------------------------
# 候选 / 选名 / 锁定 / 跳过
# ---------------------------------------------------------------------------

def person_ledger_names(name_ctx: Any = None) -> list[dict]:
    """台账里的人物槽位（kind=P）：角色阶段必须原样落进角色表。

    返回 `[{"slot","name","role"}]`；跳过起名/无台账时返回空列表（走旧行为）。
    """
    ctx = normalize_name_context(name_ctx)
    if ctx.get("skipped"):
        return []
    out: list[dict] = []
    for item in ctx.get("available_names") or []:
        if not isinstance(item, Mapping):
            continue
        if slot_kind({"kind": item.get("kind"), "slot": item.get("slot")}) != "P":
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        out.append({"slot": str(item.get("slot") or ""), "name": name,
                    "role": str(item.get("role") or "")})
    return out


def _spec_for_slot(job: CreationJob, slot: str) -> dict:
    slots = job_slots(job)
    for spec in slots:
        if spec["slot"] == str(slot):
            return spec
    raise NameSlotNotFound(f"项目没有槽位「{slot}」")


def candidates_for_slot(
    job: CreationJob, slot: str, *,
    existing_names: Iterable[str] | None = None,
    batch: int = 0, count: int = 5, current: str | None = None,
) -> dict:
    """复用 naming 服务生成候选（不写库）；换一个/换一批由 batch 驱动。"""
    spec = _spec_for_slot(job, slot)
    _ensure_supported_slot(spec)
    kind, kwargs = _slot_generate_params(spec, count=count)
    n = max(1, min(int(count or 5), int(_naming_core.MAX_COUNT)))
    used = [str(x) for x in (existing_names or []) if str(x).strip()]
    if current and str(current) not in used:
        used.append(str(current))
    res = _naming_core.generate(
        kind, n, exclude=used, used_names=used,
        **_seed_kwargs(job, spec["slot"], max(0, int(batch or 0))), **kwargs,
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
    session: AsyncSession, job: CreationJob, *,
    candidate_count: int = 3, owner_user_id: int | None = None,
) -> dict:
    """给前端的任务级起名状态：槽位 + 当前名 + 候选（含换一批的 batch 语义）。"""
    ctx = await load_name_context(session, job, owner_user_id=owner_user_id)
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
                    job, slot, existing_names=existing_names,
                    batch=0, count=candidate_count, current=current_name,
                )
                item["candidates"] = cand["candidates"]
                item["next_batch"] = cand["next_batch"]
            except Exception as e:  # noqa: BLE001 - 候选生成失败不影响状态读取
                item["candidate_error"] = f"{type(e).__name__}: {e}"
        items.append(item)
    payload = _payload(job)
    raw_placeholders: list[dict] = []
    for field in ("title",):
        for token in find_residue_tokens(getattr(job, field, None)):
            raw_placeholders.append({"field": f"job.{field}", "token": token})
    params = _params(payload)
    for field in PARAM_FIELDS:
        for token in find_residue_tokens(params.get(field)):
            raw_placeholders.append({"field": f"params.{field}", "token": token})
    concept = _concept(payload)
    for field in CONCEPT_SCAN_FIELDS + CONCEPT_LIST_FIELDS:
        value = concept.get(field)
        if isinstance(value, (list, tuple)):
            for idx, child in enumerate(value):
                for token in find_residue_tokens(child):
                    raw_placeholders.append(
                        {"field": f"concept.{field}[{idx}]", "token": token}
                    )
        else:
            for token in find_residue_tokens(value):
                raw_placeholders.append({"field": f"concept.{field}", "token": token})
    return {
        "novel_job_id": str(job.job_id),
        "stage": getattr(job, "stage", None),
        "status": getattr(job, "status", None),
        "naming_enabled": ctx["naming_enabled"],
        "has_slots": ctx["has_slots"],
        "skipped": ctx["skipped"],
        "names_skipped": bool(getattr(job, "names_skipped", False)),
        "names_version": int(getattr(job, "names_version", 0) or 0),
        "naming_version": ctx["naming_version"],
        "slots": items,
        "entries": ctx["entries"],
        "unresolved_slots": ctx["unresolved_slots"],
        "unsupported_slots": ctx.get("unsupported_slots") or [],
        "available_names": ctx["available_names"],
        "job_placeholders": _dedupe_residues(raw_placeholders),
    }


async def lock_name(
    session: AsyncSession, job: CreationJob, slot: str, locked: bool, *,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    spec = _spec_for_slot(job, slot)
    _ensure_supported_slot(spec)
    uid = _owner_uid(job, owner_user_id)
    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
    )
    slot = str(slot)
    if not any(e.get("slot") == slot for e in entries):
        # 台账还没记录（还没跑 names 阶段 / 该槽位生成失败）：先补一个推荐名再锁定
        await ensure_names(session, job, owner_user_id=uid, commit=False)
        entries = await _naming_ledger.list_entries(
            session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
        )
        if not any(e.get("slot") == slot for e in entries):
            raise _naming_ledger.NamingError(
                _naming_kinds.ERROR_INVALID_VALUE,
                f"槽位「{slot}」还没有记录，先写入名字再锁定",
            )
    result = await _naming_ledger.set_lock(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
        slot=slot, locked=bool(locked), commit=False,
    )
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {
        "slot": slot,
        "locked": bool(locked),
        "entry": result.get("entry"),
        "changed": bool(result.get("changed")),
    }


async def skip_names(
    session: AsyncSession, job: CreationJob, skipped: bool = True, *,
    commit: bool = True,
) -> dict:
    """设置/取消「跳过起名」。只改 flag，不删台账、不生成新名。"""
    job.names_skipped = bool(skipped)
    job.updated_at = _utcnow()
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {"names_skipped": bool(job.names_skipped)}


def _scan_contains(session_hint: Any, text: str | None, needle: str) -> bool:
    if not text or not needle:
        return False
    return needle in str(text)


async def _chapter_rows(session: AsyncSession, job_id: str) -> list[NovelChapterDraft]:
    rows = (await session.execute(
        select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        .order_by(NovelChapterDraft.chapter_idx, NovelChapterDraft.version)
    )).scalars().all()
    return list(rows)


async def _rename_impact(
    session: AsyncSession, job_id: str, payload: Mapping[str, Any], old_name: str,
) -> tuple[list[int], list[str]]:
    """扫描已生成大纲/章节里出现旧名的地方（只读，不改任何内容）。

    返回 `(affected_chapter_idxs, affected_outline_paths)`。
    W409 两段式确认要求「预览受影响集」与「确认后实际生效」用同一口径，
    因此抽成独立函数，预览与生效都调它。
    """
    affected_chapters: list[int] = []
    affected_outline: list[str] = []
    outline = payload.get("outline")
    if isinstance(outline, Mapping):
        volumes = outline.get("volumes")
        if isinstance(volumes, list):
            for vol in volumes:
                if not isinstance(vol, Mapping):
                    continue
                for field in OUTLINE_VOLUME_FIELDS:
                    if _scan_contains(None, vol.get(field), old_name):
                        affected_outline.append(f"volume[{vol.get('idx', '?')}].{field}")
                        break
        chapters = outline.get("chapters")
        if isinstance(chapters, list):
            for row in chapters:
                if not isinstance(row, Mapping):
                    continue
                hit = False
                for field in OUTLINE_CHAPTER_FIELDS:
                    value = row.get(field)
                    if isinstance(value, (list, tuple)):
                        hit = any(old_name in str(x) for x in value)
                    else:
                        hit = _scan_contains(None, value, old_name)
                    if hit:
                        affected_outline.append(f"chapter[{row.get('idx', '?')}].{field}")
                        break
        if _scan_contains(None, outline.get("main_line"), old_name):
            affected_outline.append("outline.main_line")
    for draft in await _chapter_rows(session, job_id):
        title_hit = _scan_contains(None, draft.title, old_name)
        body_hit = False
        if not title_hit and draft.body_path:
            try:
                body_hit = old_name in Path(draft.body_path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                body_hit = False
        if title_hit or body_hit:
            idx = int(draft.chapter_idx)
            if idx not in affected_chapters:
                affected_chapters.append(idx)
    return affected_chapters, affected_outline


async def select_name(
    session: AsyncSession, job: CreationJob, slot: str, name: str, *,
    locked: bool | None = None, actor_user_id: int | None = None,
    owner_user_id: int | None = None, commit: bool = True,
    confirm: bool = True,
) -> dict:
    """选名/改名（小说侧，W409 起两段式）。

    契约（HTTP 层默认 `confirm=false`，与前端 W409 对齐）：

    - **错误优先**：非法名 / 槽位锁定 / 台账重名 / 角色重名，无论是否 `confirm`
      都先抛同样的错误（路由映射不变；锁定仍是 409，不返回 `requires_confirm`）。
    - **改名前置确认**：该槽位已有不同的当前名（改名）且 `confirm != True` →
      **不写库**（不改台账、不 bump `names_version`、不改 `NovelCharacter.name`），
      返回 `applied=False, requires_confirm=True` 与受影响集。
    - **生效**：`confirm=True`，或该槽位没有当前名/同名（非改名）→ 按旧逻辑写库，
      返回里多 `applied=True`。
    - 首次起名 → 只写台账；改名 → bump `job.names_version`，把
      `NovelCharacter.name` 与 `payload["characters"][i]["name"]` 同步为新名，扫描
      已生成大纲/章节标题与正文，返回受影响集供前端确认。
    - **不自动替换已生成正文**（小说没有 content_versions/invalidation 机制，
      不伪造传播），只在 payload 记 `names_invalidations` / `stale_after_rename`。

    `confirm` 默认 `True` 只为内部调用方（orchestrator / 既有测试）保持旧语义，
    HTTP 层默认走两段式。
    """
    spec = _spec_for_slot(job, slot)
    _ensure_supported_slot(spec)
    uid = _owner_uid(job, owner_user_id)
    slot = str(slot)
    kind = spec["kind"]
    clean_name = _sanitize_name(name)  # 非法名 → NamingError(ERROR_INVALID_NAME)
    normalized = _normalize_name(clean_name)
    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
    )
    old_entry = next((e for e in entries if e.get("slot") == slot), None)
    old_name = str(old_entry["name"]) if (old_entry and old_entry.get("name")) else None
    old_norm = _normalize_name(old_name) if old_name else None
    will_rename = bool(old_name) and old_norm != normalized
    payload = _payload(job)

    # ---- 错误优先：不写库也要复现同一套错误码/文案 ----
    if will_rename and old_entry is not None and bool(old_entry.get("locked")):
        raise NamingError(
            _ERR_SLOT_LOCKED,
            f"槽位「{slot}」已锁定（当前「{old_name or '未定名'}」），先解锁再换名",
        )
    for other in entries:
        if other.get("slot") == slot or not other.get("name"):
            continue
        if _normalize_name(str(other["name"])) == normalized:
            raise NamingError(
                _ERR_NAME_CONFLICT,
                f"本项目槽位「{other.get('slot')}」已经用了「{other.get('name')}」，"
                "同一项目不许重名",
            )
    chars: list[NovelCharacter] = []
    if will_rename:
        chars = list((await session.execute(
            select(NovelCharacter).where(NovelCharacter.job_id == job.job_id)
            .order_by(NovelCharacter.id)
        )).scalars().all())
        for other in chars:
            if str(other.name or "") == clean_name and str(other.name or "") != old_name:
                raise NameAssetConflict(
                    f"角色名称冲突：本书已有「{clean_name}」，请先处理同名角色再改名"
                )

    # ---- 两段式：改名的预览（不写库、不 bump、不改角色）----
    if will_rename and not confirm:
        affected_chapters, affected_outline = await _rename_impact(
            session, str(job.job_id), payload, str(old_name),
        )
        return {
            "slot": slot,
            "kind": kind,
            "name": clean_name,
            "old_name": old_name,
            "renamed": True,
            "applied": False,
            "requires_confirm": True,
            "names_version": int(getattr(job, "names_version", 0) or 0),
            "locked": bool(old_entry.get("locked")) if old_entry else False,
            "entry": old_entry,
            "updated_characters": [],
            "affected_chapter_idxs": sorted(affected_chapters),
            "affected_outline_paths": affected_outline[:50],
            "invalidations": [],
            "stale_after_rename": bool(payload.get("stale_after_rename")),
        }

    # ---- 生效路径（首次起名 / 同名 / 已确认的改名）----
    result = await _naming_ledger.write_entry(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
        slot=slot, kind=kind, name=clean_name, source="manual", locked=locked,
        commit=False,
    )
    entry = result["entry"]
    new_name = entry.get("name")
    renamed = will_rename
    job_changed = False
    if bool(getattr(job, "names_skipped", False)):
        job.names_skipped = False
        job_changed = True
    affected_chapters: list[int] = []
    affected_outline: list[str] = []
    updated_characters: list[dict] = []
    if renamed:
        job.names_version = int(getattr(job, "names_version", 0) or 0) + 1
        job_changed = True
        # 1) NovelCharacter 改名（冲突已在上面先检查过）
        for char in chars:
            if str(char.name or "") != old_name:
                continue
            char.name = str(new_name)
            char.updated_at = _utcnow()
            updated_characters.append({"id": int(char.id), "name": char.name})
        # 2) payload 里的角色名单同步
        roster = payload.get("characters")
        if isinstance(roster, list):
            for item in roster:
                if isinstance(item, dict) and str(item.get("name") or "") == old_name:
                    item["name"] = str(new_name)
        # 3) 扫描下游已生成内容（只标记，不替换）
        affected_chapters, affected_outline = await _rename_impact(
            session, str(job.job_id), payload, str(old_name),
        )
        invalidations = payload.get("names_invalidations")
        if not isinstance(invalidations, list):
            invalidations = []
        invalidations.append({
            "slot": slot,
            "kind": kind,
            "old_name": old_name,
            "new_name": new_name,
            "names_version": int(job.names_version or 0),
            "affected_chapter_idxs": sorted(affected_chapters),
            "affected_outline_paths": affected_outline[:50],
            "updated_characters": updated_characters,
            "at": _iso(),
        })
        payload["names_invalidations"] = invalidations[-20:]
        if affected_chapters or affected_outline or updated_characters:
            payload["stale_after_rename"] = True
        job.payload_json = _dump(payload)
    if job_changed:
        job.updated_at = _utcnow()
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
        "applied": True,
        "names_version": int(getattr(job, "names_version", 0) or 0),
        "locked": bool(entry.get("locked")),
        "entry": entry,
        "affected_chapter_idxs": sorted(affected_chapters),
        "affected_outline_paths": affected_outline[:50],
        "updated_characters": updated_characters,
        "invalidations": payload.get("names_invalidations") or [],
        "requires_confirm": bool(affected_chapters),
        "stale_after_rename": bool(payload.get("stale_after_rename")),
    }


# ---------------------------------------------------------------- W413 一键重抽
def _reroll_seed(job: CreationJob, slot: str, batch: int) -> str:
    """重抽的确定性 seed 文本（显式字符串 → `naming/core.resolve_seed` 走 sha256）。

    组成 `reroll|owner_id|slot|batch|naming_version|stage_version`：

    - 带 `reroll` 标记 → 与 auto 首次起名、候选「换一批」的 seed 明显区分；
    - `batch` 用**重抽时刻的 `job.names_version`** → 预览与确认同值，所以两次调用
      必然算出同一组名字；成功后 `names_version` +1，下次重抽自然换一批；
    - 全程不掺 current time / 自增计数器 / 随机数，同 job 同版本严格可复现。
    """
    return "reroll|{}|{}|{}|{}|{}".format(
        str(job.job_id), str(slot), int(batch or 0),
        _naming_banks.naming_version(), NAMES_STAGE_VERSION,
    )


async def reroll_names(
    session: AsyncSession, job: CreationJob, *,
    confirm: bool = True, actor_user_id: int | None = None,
    owner_user_id: int | None = None, commit: bool = True,
) -> dict:
    """W413「一键重抽」：对所有**未锁定**槽位重新生成推荐名（两段式确认）。

    与 `ensure_names` 的区别：ensure 只补缺失槽位、不碰已有名；重抽会把**未锁定**
    槽位（`source` 为 auto 或 manual 都算）的当前名换成新推荐名，并留下旧名的
    supersede 台账行（`write_entry` 自带）。

    契约（HTTP 层 `confirm` 默认 `false`，与 `select` 两段式一致）：

    - **确定性**：`seed` 由 `reroll|job|slot|batch(=names_version)|naming_version|
      stage_version` 派生；预览与确认在同一 `names_version` 下生成 → 名字必然一致。
    - **预览**（`confirm != True` 且有变化）：**不写库**（不换台账、不 bump
      `names_version`、不改 `NovelCharacter.name`），返回 `applied=False,
      requires_confirm=True` + `changes` + 受影响集。
    - **生效**（`confirm=True`）：按同一 seed 复算并落库；旧行 supersede、角色名与
      `payload["characters"]` 同步、`names_invalidations` 追加（保留 `[-20:]`）、
      标 `stale_after_rename`；**有变化才** bump `names_version`、才清
      `names_skipped`。
    - **全有或全无（针对写入与冲突）**：先算完所有槽位的新名 + 在内存里做重名
      预检（变更之间、与未重抽槽位现名、与角色名），全过才写；命中冲突抛既有
      `NamingError(name_conflict)` / `NameAssetConflict`，一个槽位都不写。
    - **锁定槽位不动**（进 `locked_skipped_slots`）；`count>1` 槽位无法在台账表达 →
      进 `unsupported_slots`；某槽位候选耗尽（降级链走完仍不足）→ 只进
      `failed_slots`、该槽位保持原样，其余槽位照常重抽（沿用 ensure「单槽失败不
      阻塞」的哲学；这是对「全有或全无」的有意收窄，只保证**写入**不半写）。
    - 没有可重抽的槽位 / 算出的名字与现名相同 → 200 `applied=True, changes=[],
      no_change=True`，不写库、不 bump（无槽位任务由路由 409 `NO_NAME_SLOTS`）。
    - `NAMING_ENABLED=false` → 不生成，返回 `changes=[]` + `naming_enabled=false`。
    """
    slots = job_slots(job)
    uid = _owner_uid(job, owner_user_id)
    payload = _payload(job)
    base_version = int(getattr(job, "names_version", 0) or 0)
    enabled = bool(getattr(settings, "NAMING_ENABLED", True))
    result: dict[str, Any] = {
        "applied": True,
        "requires_confirm": False,
        "batch": base_version,
        "names_version": base_version,
        "changes": [],
        "locked_skipped_slots": [],
        "unsupported_slots": [],
        "failed_slots": [],
        "affected_chapter_idxs": [],
        "affected_outline_paths": [],
        "updated_characters": [],
        "invalidations": [],
        "no_change": True,
        "naming_enabled": enabled,
        "stale_after_rename": bool(payload.get("stale_after_rename")),
    }
    if not slots or not enabled:
        return result

    entries = await _naming_ledger.list_entries(
        session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
    )
    by_slot = {e["slot"]: e for e in entries if e.get("slot")}
    existing_names = [str(e.get("name")) for e in entries if e.get("name")]
    chars = list((await session.execute(
        select(NovelCharacter).where(NovelCharacter.job_id == job.job_id)
        .order_by(NovelCharacter.id)
    )).scalars().all())
    char_names = [str(c.name) for c in chars if str(c.name or "").strip()]

    # ---- 1) 逐个未锁定槽位按确定性 seed 算新名（不写库）----
    pending: list[dict] = []
    locked_skipped: list[str] = []
    unsupported: list[str] = []
    failed: list[dict] = []
    for spec in slots:
        slot = str(spec["slot"])
        if _slot_count(spec) > 1:
            unsupported.append(slot)
            continue
        entry = by_slot.get(slot)
        if entry is not None and bool(entry.get("locked")):
            locked_skipped.append(slot)
            continue
        old_name = str(entry["name"]) if (entry and entry.get("name")) else None
        # 排除：本项目台账里所有现有名 + 本槽位当前名 + 角色名（避免写入后角色重名）
        exclude = list(existing_names)
        if old_name:
            exclude.append(old_name)
        exclude.extend(char_names)
        try:
            kind, res, tier, dropped = _generate_with_fallback(
                job, spec, count=1, exclude=exclude, used_names=exclude,
                batch=base_version,
                seed_text=_reroll_seed(job, slot, base_version),
            )
        except Exception as e:  # noqa: BLE001 - 单槽失败不拖死整次重抽
            failed.append({
                "slot": slot, "code": str(getattr(e, "code", "") or ""),
                "error": f"{type(e).__name__}: {e}",
            })
            logger.warning(
                "[novel.names] 重抽失败（保留原name）job=%s slot=%s: %s: %s",
                str(job.job_id)[:8], slot, type(e).__name__, e,
            )
            continue
        candidates = res.get("candidates") or []
        new_name = str((candidates[0] or {}).get("name") or "").strip() if candidates else ""
        if not new_name:
            failed.append({"slot": slot, "code": "", "error": "no_candidate"})
            continue
        if old_name and _normalize_name(new_name) == _normalize_name(old_name):
            continue  # 算出来还是同一个名字 → 该槽位视为无变化
        if tier != "full":
            logger.warning(
                "[novel.names] 重抽候选不足已降级 job=%s slot=%s tier=%s dropped=%s",
                str(job.job_id)[:8], slot, tier, ",".join(dropped) or "-",
            )
        pending.append({
            "slot": slot,
            "kind": kind,
            "kind_label": _kind_label(kind),
            "label": slot_label(spec),
            "role": spec.get("role"),
            "role_label": _role_label(spec.get("role")),
            "old_name": old_name,
            "new_name": new_name,
            "seed": res.get("seed"),
            "naming_version": res.get("naming_version"),
            "tier": tier,
            "degraded": tier != "full",
            "dropped_filters": list(dropped),
        })

    result["locked_skipped_slots"] = locked_skipped
    result["unsupported_slots"] = unsupported
    result["failed_slots"] = failed
    if not pending:
        result["no_change"] = True
        return result

    # ---- 2) 写前全量预检（任何一条命中 → 一个槽位都不写）----
    pending_slots = {c["slot"] for c in pending}
    targets = [_normalize_name(str(c["new_name"])) for c in pending]
    dupes = sorted({n for n in targets if targets.count(n) > 1})
    if dupes:
        raise NamingError(
            _ERR_NAME_CONFLICT,
            "重抽后多个槽位撞名：" + "、".join(
                str(c["new_name"]) for c in pending
                if _normalize_name(str(c["new_name"])) in dupes
            ),
        )
    # 未重抽的槽位（锁定 / count>1 / 生成失败）的现名：重抽结果不许撞上去
    kept_names: dict[str, str] = {}
    for slot, entry in by_slot.items():
        if slot in pending_slots or not entry.get("name"):
            continue
        kept_names[_normalize_name(str(entry["name"]))] = str(entry["name"])
    for change, target in zip(pending, targets):
        if target in kept_names:
            owner_slot = next(
                (s for s, e in by_slot.items()
                 if s not in pending_slots and str(e.get("name") or "")
                 and _normalize_name(str(e.get("name"))) == target),
                "?",
            )
            raise NamingError(
                _ERR_NAME_CONFLICT,
                f"重抽后槽位「{change['slot']}」会与未重抽的槽位「{owner_slot}」"
                f"撞名（「{kept_names[target]}」），同一项目不许重名",
            )
    for change, target in zip(pending, targets):
        old_norm = _normalize_name(change["old_name"]) if change["old_name"] else None
        for char in chars:
            char_norm = _normalize_name(str(char.name or ""))
            if char_norm != target or char_norm == old_norm:
                continue
            raise NameAssetConflict(
                f"角色名称冲突：本书已有角色叫「{char.name}」，重抽会把槽位「"
                f"{change['slot']}」改成同一个名字，请先处理同名角色再重抽"
            )

    # ---- 3) 受影响集（预览与生效同一口径，只读扫描）----
    affected_chapters: set[int] = set()
    affected_outline: list[str] = []
    for change in pending:
        if not change["old_name"]:
            change["affected_chapter_idxs"] = []
            change["affected_outline_paths"] = []
            continue
        hit_chapters, hit_paths = await _rename_impact(
            session, str(job.job_id), payload, str(change["old_name"]),
        )
        change["affected_chapter_idxs"] = sorted(hit_chapters)
        change["affected_outline_paths"] = hit_paths[:50]
        affected_chapters.update(int(i) for i in hit_chapters)
        for path in hit_paths:
            if path not in affected_outline:
                affected_outline.append(path)
    result["affected_chapter_idxs"] = sorted(affected_chapters)
    result["affected_outline_paths"] = affected_outline[:50]

    def _changes_view() -> list[dict]:
        return [
            {
                "slot": c["slot"],
                "kind": c["kind"],
                "kind_label": c["kind_label"],
                "label": c["label"],
                "role": c["role"],
                "role_label": c["role_label"],
                "old_name": c["old_name"],
                "new_name": c["new_name"],
                "tier": c["tier"],
                "degraded": c["degraded"],
                "dropped_filters": c["dropped_filters"],
            }
            for c in pending
        ]

    # ---- 4) 两段式：预览不写库 ----
    if not confirm:
        result["changes"] = _changes_view()
        result["applied"] = False
        result["requires_confirm"] = True
        result["no_change"] = False
        return result

    # ---- 5) 生效：写台账（旧行 supersede 由 write_entry 自带）----
    applied_changes: list[dict] = []
    for change in pending:
        written = await _naming_ledger.write_entry(
            session, owner_user_id=uid, owner_type=OWNER_TYPE, owner_id=str(job.job_id),
            slot=change["slot"], kind=change["kind"], name=change["new_name"],
            source="auto", locked=False, seed=change["seed"],
            naming_version=change["naming_version"],
            stage_version=NAMES_STAGE_VERSION, commit=False,
        )
        entry = written.get("entry") or {}
        final_name = str(entry.get("name") or change["new_name"])
        row = {
            "slot": change["slot"],
            "kind": change["kind"],
            "kind_label": change["kind_label"],
            "label": change["label"],
            "role": change["role"],
            "role_label": change["role_label"],
            "old_name": change["old_name"],
            "new_name": final_name,
            "tier": change["tier"],
            "degraded": change["degraded"],
            "dropped_filters": change["dropped_filters"],
        }
        applied_changes.append(row)
        change["final_name"] = final_name

    new_version = base_version + 1
    job.names_version = new_version
    if bool(getattr(job, "names_skipped", False)):
        job.names_skipped = False

    invalidations = payload.get("names_invalidations")
    if not isinstance(invalidations, list):
        invalidations = []
    updated_characters: list[dict] = []
    roster = payload.get("characters")
    for change in pending:
        old_name = change["old_name"]
        if not old_name:
            continue
        final_name = change.get("final_name") or change["new_name"]
        slot_updated: list[dict] = []
        for char in chars:
            if str(char.name or "") != old_name:
                continue
            char.name = final_name
            char.updated_at = _utcnow()
            item = {"id": int(char.id), "name": char.name, "slot": change["slot"]}
            slot_updated.append(item)
            updated_characters.append(item)
        if isinstance(roster, list):
            for item in roster:
                if isinstance(item, dict) and str(item.get("name") or "") == old_name:
                    item["name"] = final_name
        invalidations.append({
            "slot": change["slot"],
            "kind": change["kind"],
            "old_name": old_name,
            "new_name": final_name,
            "names_version": int(new_version),
            "source": "reroll",
            "affected_chapter_idxs": sorted(change.get("affected_chapter_idxs") or []),
            "affected_outline_paths": (change.get("affected_outline_paths") or [])[:50],
            "updated_characters": slot_updated,
            "at": _iso(),
        })
    payload["names_invalidations"] = invalidations[-20:]
    if affected_chapters or affected_outline or updated_characters:
        payload["stale_after_rename"] = True
    job.payload_json = _dump(payload)
    job.updated_at = _utcnow()
    if commit:
        await session.commit()
    else:
        await session.flush()

    result.update({
        "applied": True,
        "requires_confirm": False,
        "names_version": new_version,
        "changes": applied_changes,
        "updated_characters": updated_characters,
        "invalidations": payload.get("names_invalidations") or [],
        "no_change": False,
        "stale_after_rename": bool(payload.get("stale_after_rename")),
    })
    return result


# ---------------------------------------------------------------------------
# 名字 → 槽位映射 / 残留占位符扫描
# ---------------------------------------------------------------------------

async def name_slot_by_name(session: AsyncSession, job: CreationJob) -> dict[str, str]:
    """{台账真名: slot}（未跳过时）；供 characters 落库回填用。"""
    ctx = await load_name_context(session, job)
    if ctx.get("skipped"):
        return {}
    return {
        str(item["name"]): str(item["slot"])
        for item in ctx.get("available_names") or []
        if item.get("name")
    }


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


def chapter_text_residues(chapters: Iterable[Any], title: Any = None) -> list[dict]:
    """扫描最终成章文本（`[(idx, title, body), ...]`）里的残留占位符。

    导出/上架包/有声书合成都用同一份「最终文本」判据：只要有 `{{...}}` 残留就阻断，
    并把位置（`title` / `chapter[i].title` / `chapter[i].body`）返回给调用方展示。
    """
    residues: list[dict] = _scan_text("title", title)
    for row in chapters or []:
        try:
            idx, chap_title, body = row[0], row[1], row[2]
        except (TypeError, IndexError, KeyError):
            continue
        residues.extend(_scan_text(f"chapter[{idx}].title", chap_title))
        residues.extend(_scan_text(f"chapter[{idx}].body", body))
    return _dedupe_residues(residues)


def _outline_residues(payload: Mapping[str, Any]) -> list[dict]:
    outline = payload.get("outline")
    if not isinstance(outline, Mapping):
        return []
    residues: list[dict] = []
    residues.extend(_scan_text("outline.main_line", outline.get("main_line")))
    volumes = outline.get("volumes")
    if isinstance(volumes, list):
        for idx, vol in enumerate(volumes):
            if not isinstance(vol, Mapping):
                continue
            pos = vol.get("idx", idx)
            for field in OUTLINE_VOLUME_FIELDS:
                residues.extend(_scan_text(f"outline.volume[{pos}].{field}", vol.get(field)))
    chapters = outline.get("chapters")
    if isinstance(chapters, list):
        for idx, row in enumerate(chapters):
            if not isinstance(row, Mapping):
                continue
            pos = row.get("idx", idx)
            for field in OUTLINE_CHAPTER_FIELDS:
                residues.extend(
                    _scan_text(f"outline.chapter[{pos}].{field}", row.get(field))
                )
    return _dedupe_residues(residues)


def _characters_residues(payload: Mapping[str, Any]) -> list[dict]:
    roster = payload.get("characters")
    if not isinstance(roster, list):
        return []
    residues: list[dict] = []
    for idx, item in enumerate(roster):
        if isinstance(item, Mapping):
            residues.extend(_scan_text(f"characters[{idx}].name", item.get("name")))
    return _dedupe_residues(residues)


async def job_placeholder_residue(
    session: AsyncSession, job: CreationJob, *, ctx: dict | None = None,
    include_chapters: bool = True,
) -> list[dict]:
    """项目可输出文本的残留占位符。

    渲染策略：已选名照常替换；未选名保留 → 阻断（提示先完成起名）；
    显式跳过起名 → 清掉占位符（旧行为可导出）。
    扫描范围：job.title、params.theme/notes、concept 文本字段、characters.name、
    outline 全部文本、已生成章节 title/body（`include_chapters`）。
    """
    ctx = ctx if ctx is not None else await load_name_context(session, job)
    preserve = not bool(ctx.get("skipped"))
    payload = _payload(job)
    rendered = render_job_fields(job, payload, ctx, preserve_missing=preserve)
    residues: list[dict] = []
    residues.extend(_scan_text("job.title", rendered.get("title")))
    for field in PARAM_FIELDS:
        residues.extend(_scan_text(f"params.{field}", rendered.get(field)))
    # concept 只扫文本字段；title/premise 已由 rendered 覆盖（原始值里的占位符是设计如此），
    # 只对枚举类字段（genre/audience）扫原值；列表按元素扫渲染后文本。
    for field in CONCEPT_SCAN_FIELDS:
        if field in ("title", "premise"):
            continue
        residues.extend(_scan_text(f"concept.{field}", _concept(payload).get(field)))
    residues.extend(_scan_text("concept.premise", rendered.get("premise")))
    for field in CONCEPT_LIST_FIELDS:
        items = rendered.get(field) or []
        for idx, text in enumerate(items):
            residues.extend(_scan_text(f"concept.{field}[{idx}]", text))
    residues.extend(_characters_residues(payload))
    residues.extend(_outline_residues(payload))
    if include_chapters:
        for draft in await _chapter_rows(session, str(job.job_id)):
            for field in CHAPTER_SCAN_FIELDS:
                if field == "body":
                    value = None
                    if draft.body_path:
                        try:
                            value = Path(draft.body_path).read_text(encoding="utf-8")
                        except (OSError, UnicodeDecodeError):
                            value = None
                else:
                    value = getattr(draft, field, None)
                residues.extend(
                    _scan_text(f"chapter[{draft.chapter_idx}].{field}", value)
                )
    return _dedupe_residues(residues)


def concept_slot_report(
    before: Any, after: Any, slots: Iterable[Mapping[str, Any]] | None = None,
) -> list[str]:
    """L0「slot 保留」检查：concept 生成后对比前后占位符（只诊断，不阻断）。

    只报「丢了原有引用」「占位符语法坏了」「引用了未登记的槽位」；
    concept 合法地用了 theme 里没提到的已登记槽位（如把 {{P1}} 写进 premise）
    不算错误——那正是起名阶段要渲染的引用。
    """
    if _ph is None or not hasattr(_ph, "check_slots_preserved"):
        return []
    try:
        errors = list(_ph.check_slots_preserved(before, after) or [])
    except Exception as e:  # noqa: BLE001
        logger.warning("[novel.names] slot 保留检查失败：%s: %s", type(e).__name__, e)
        return []
    known = set()
    for spec in slots or []:
        if isinstance(spec, Mapping):
            slot = str(spec.get("slot") or "").strip()
            if slot:
                known.add(slot)
    out: list[str] = []
    for err in errors:
        if "新增了未授权占位符" in err and known:
            _, _, tail = err.partition("：")
            added = [t.strip() for t in tail.split("、") if t.strip()]
            extra = [t for t in added if t not in known]
            if not extra:
                continue
            out.append("改写后引用了未登记的槽位：" + "、".join(extra))
            continue
        out.append(err)
    return out

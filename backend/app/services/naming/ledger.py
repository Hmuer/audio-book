# -*- coding: utf-8 -*-
"""名称台账（W393 P0）。

一个「项目」= `(owner_type, owner_id)`，例如 `("inspiration", "42")`。每个项目里
每个 `slot`（如 `protagonist`、`sect`）只保留一行活跃记录；换名不删旧行，只把旧行
`superseded` 置 1，形成可追溯的改名轨迹。

三条硬规则（与派单一致）：

1. **同项目归一化不重名**：同项目里两个槽位不许叫同一个名字（DB 部分唯一索引兜底）。
2. **跨项目不阻断**：本模块只按 `owner_user_id + owner_type + owner_id` 过滤，不查别的
   项目；「这个名字有没有被别人用过」也没有任何全局查询接口。
3. **写入幂等**：同一个槽位重复写同一个名字，不新增行、不改历史，只回报 `created=False`。

锁定语义：`locked=True` 的槽位不能直接换名（先解锁），避免自动生成覆盖用户手定的名字。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import NameLedger
from .errors import NamingError
from .filters import normalize_name, sanitize_user_name
from .kinds import (

    ERROR_INVALID_VALUE,
    ERROR_NAME_CONFLICT,
    ERROR_SLOT_LOCKED,
    KINDS,
    normalize_kind,
)

#: 允许的 owner 类型（灵感条目 / 小说 / 漫剧）。
OWNER_TYPES: tuple[str, ...] = ("inspiration", "novel", "drama")

#: 写入来源：自动生成 / 用户手填。
SOURCES: tuple[str, ...] = ("auto", "manual")

_MAX_SLOT = 32
_MAX_OWNER_ID = 64
_MAX_TAGS = 24


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# --------------------------------------------------------------------- 校验
def validate_owner(owner_type: str, owner_id: Any) -> tuple[str, str]:
    """owner 归一与校验。owner_id 统一存字符串（灵感条目是 int，小说/漫剧是 str）。"""
    text_type = str(owner_type or "").strip().lower()
    if text_type not in OWNER_TYPES:
        raise NamingError(ERROR_INVALID_VALUE, f"owner_type 只能是 {'/'.join(OWNER_TYPES)}")
    text_id = str(owner_id if owner_id is not None else "").strip()
    if not text_id or len(text_id) > _MAX_OWNER_ID:
        raise NamingError(ERROR_INVALID_VALUE, "owner_id 不能为空且不超过 64 字符")
    return text_type, text_id


def validate_slot(slot: Any) -> str:
    text = str(slot or "").strip()
    if not text or len(text) > _MAX_SLOT:
        raise NamingError(ERROR_INVALID_VALUE, f"slot 不能为空且不超过 {_MAX_SLOT} 字符")
    return text


def _json_list(value: Any) -> list[str]:
    """把 tags/tone 统一成字符串列表（去空、去重、限长）。"""
    if isinstance(value, str):
        items: Iterable[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        items = []
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out and len(out) < _MAX_TAGS:
            out.append(text)
    return out


# --------------------------------------------------------------------- 序列化
def serialize(row: NameLedger) -> dict:
    """对外形状（API 直接返回；字段名保持稳定，前端不用知 DB 列名细节）。"""
    import json

    def _loads(raw: str | None, default: list) -> list:
        if not raw:
            return default
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return default
        return value if isinstance(value, list) else default

    return {
        "id": row.id,
        "owner_type": row.owner_type,
        "owner_id": row.owner_id,
        "slot": row.slot,
        "kind": row.kind,
        "name": row.name,
        "pinyin": row.name_pinyin,
        "tone": _loads(row.tone_json, []),
        "tags": _loads(row.tags_json, []),
        "source": row.source,
        "locked": bool(row.locked),
        "superseded": bool(row.superseded),
        "seed": row.seed,
        "naming_version": row.naming_version,
        "stage_version": row.stage_version,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


# --------------------------------------------------------------------- 查询
async def _active(session: AsyncSession, *, owner_user_id: int | None, owner_type: str,
                  owner_id: str, slot: str) -> NameLedger | None:
    stmt = (
        select(NameLedger)
        .where(
            NameLedger.owner_user_id == owner_user_id,
            NameLedger.owner_type == owner_type,
            NameLedger.owner_id == owner_id,
            NameLedger.slot == slot,
            NameLedger.superseded.is_(False),
        )
        .order_by(NameLedger.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def _active_by_name(session: AsyncSession, *, owner_user_id: int | None, owner_type: str,
                          owner_id: str, normalized: str) -> NameLedger | None:
    stmt = (
        select(NameLedger)
        .where(
            NameLedger.owner_user_id == owner_user_id,
            NameLedger.owner_type == owner_type,
            NameLedger.owner_id == owner_id,
            NameLedger.normalized_name == normalized,
            NameLedger.superseded.is_(False),
        )
        .order_by(NameLedger.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def list_entries(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
    include_superseded: bool = False,
) -> list[dict]:
    """读项目台账。只返回**该项目 + 该用户**的行；跨用户不可见。"""
    text_type, text_id = validate_owner(owner_type, owner_id)
    stmt = select(NameLedger).where(
        NameLedger.owner_user_id == owner_user_id,
        NameLedger.owner_type == text_type,
        NameLedger.owner_id == text_id,
    )
    if not include_superseded:
        stmt = stmt.where(NameLedger.superseded.is_(False))
    stmt = stmt.order_by(NameLedger.slot, NameLedger.id)
    rows = (await session.execute(stmt)).scalars().all()
    return [serialize(row) for row in rows]


async def project_name_list(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
) -> list[str]:
    """本项目的活跃名字（喂给 `generate(used_names=...)` 做跨槽避开，不阻断）。"""
    entries = await list_entries(session, owner_user_id=owner_user_id,
                                 owner_type=owner_type, owner_id=owner_id)
    return [e["name"] for e in entries if e.get("name")]


# --------------------------------------------------------------------- 写入
def _build_row(*, owner_user_id: int | None, owner_type: str, owner_id: str, slot: str,
               kind: str, name: str | None, pinyin: str | None, tone: list[str],
               tags: list[str], source: str, locked: bool, seed: int | None,
               naming_version: str | None, stage_version: str | None) -> NameLedger:
    import json

    row = NameLedger(
        owner_user_id=owner_user_id,
        owner_type=owner_type,
        owner_id=owner_id,
        slot=slot,
        kind=kind,
        name=name,
        normalized_name=normalize_name(name) if name else None,
        name_pinyin=pinyin,
        tone_json=json.dumps(tone, ensure_ascii=False),
        tags_json=json.dumps(tags, ensure_ascii=False),
        source=source,
        locked=locked,
        superseded=False,
        seed=seed,
        naming_version=naming_version,
        stage_version=stage_version,
    )
    return row


async def write_entry(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
    slot: Any,
    kind: Any,
    name: Any = None,
    pinyin: str | None = None,
    tone: Any = None,
    tags: Any = None,
    source: str = "manual",
    locked: bool | None = None,
    seed: int | None = None,
    naming_version: str | None = None,
    stage_version: str | None = None,
    force: bool = False,
    commit: bool = True,
) -> dict:
    """写/换一个槽位。返回 `{entry, created, changed}`。

    - `name` 为空串/None → 该槽位变成「未定名」（旧行 superseded，新行 name=NULL）；
    - 同名重复写 → 幂等（不改历史行），只更新 locked/source/pinyin 等展示字段；
    - 锁定槽位要换名 → `slot_locked`（除非 `force=True`，API 层不暴露 force）；
    - 同项目另一个槽位已有同名 → `name_conflict`。
    """
    text_type, text_id = validate_owner(owner_type, owner_id)
    text_slot = validate_slot(slot)
    kind_text = normalize_kind(kind)
    if kind_text not in KINDS:
        raise NamingError(ERROR_INVALID_VALUE, f"未知 kind：{kind_text}")
    source_text = str(source or "manual").strip().lower()
    if source_text not in SOURCES:
        raise NamingError(ERROR_INVALID_VALUE, f"source 只能是 {'/'.join(SOURCES)}")

    clean_name: str | None = None
    if name is not None and str(name).strip():
        clean_name = sanitize_user_name(name)
    normalized = normalize_name(clean_name) if clean_name else None
    tag_list = _json_list(tags)
    tone_list = _json_list(tone)

    existing = await _active(session, owner_user_id=owner_user_id, owner_type=text_type,
                             owner_id=text_id, slot=text_slot)

    # 幂等：同槽位同名 → 只同步展示字段，不产生新行
    if existing is not None and existing.normalized_name == normalized and normalized is not None:
        changed = False
        if locked is not None and bool(existing.locked) != bool(locked):
            existing.locked = bool(locked)
            changed = True
        if source_text != existing.source:
            existing.source = source_text
            changed = True
        if pinyin and pinyin != existing.name_pinyin:
            existing.name_pinyin = pinyin
            changed = True
        if tone_list and tone_list != _json_list(_safe_json(existing.tone_json)):
            existing.tone_json = _json_list_json(tone_list)
            changed = True
        if tag_list and tag_list != _json_list(_safe_json(existing.tags_json)):
            existing.tags_json = _json_list_json(tag_list)
            changed = True
        if seed is not None and seed != existing.seed:
            existing.seed = seed
            changed = True
        if naming_version and naming_version != existing.naming_version:
            existing.naming_version = naming_version
            changed = True
        if changed:
            existing.updated_at = _now()
            if commit:
                await session.commit()
        return {"entry": serialize(existing), "created": False, "changed": changed}

    # 换名：锁定槽位先拦一次
    if existing is not None and existing.locked and not force:
        raise NamingError(
            ERROR_SLOT_LOCKED,
            f"槽位「{text_slot}」已锁定（当前「{existing.name or '未定名'}」），先解锁再换名",
        )

    # 同项目重名（另一个槽位已经叫这个名字）
    if normalized is not None:
        other = await _active_by_name(session, owner_user_id=owner_user_id, owner_type=text_type,
                                      owner_id=text_id, normalized=normalized)
        if other is not None and other.slot != text_slot:
            raise NamingError(
                ERROR_NAME_CONFLICT,
                f"本项目槽位「{other.slot}」已经用了「{other.name}」，同一项目不许重名",
            )

    if existing is not None:
        existing.superseded = True
        existing.updated_at = _now()
        await session.flush()

    row = _build_row(
        owner_user_id=owner_user_id, owner_type=text_type, owner_id=text_id, slot=text_slot,
        kind=kind_text, name=clean_name, pinyin=pinyin, tone=tone_list, tags=tag_list,
        source=source_text, locked=bool(locked), seed=seed, naming_version=naming_version,
        stage_version=stage_version,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:  # 并发写同一槽位/同名
        await session.rollback()
        raise NamingError(ERROR_NAME_CONFLICT, f"台账写入冲突（并发）：{exc.orig}") from exc
    if commit:
        await session.commit()
    return {"entry": serialize(row), "created": True, "changed": True}


def _safe_json(raw: str | None) -> list:
    import json

    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _json_list_json(items: list[str]) -> str:
    import json

    return json.dumps(items, ensure_ascii=False)


async def set_lock(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
    slot: Any,
    locked: bool,
    commit: bool = True,
) -> dict:
    """锁定/解除锁定。槽位不存在时建一个「未定名」的空槽并带 locked 标记。"""
    text_type, text_id = validate_owner(owner_type, owner_id)
    text_slot = validate_slot(slot)
    existing = await _active(session, owner_user_id=owner_user_id, owner_type=text_type,
                             owner_id=text_id, slot=text_slot)
    if existing is None:
        raise NamingError(ERROR_INVALID_VALUE, f"槽位「{text_slot}」还没有记录，先写入名字再锁定")
    if bool(existing.locked) == bool(locked):
        return {"entry": serialize(existing), "created": False, "changed": False}
    existing.locked = bool(locked)
    existing.updated_at = _now()
    if commit:
        await session.commit()
    return {"entry": serialize(existing), "created": False, "changed": True}


async def clear_slot(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
    slot: Any,
    commit: bool = True,
) -> dict:
    """解除该槽位的定名（旧行留痕 superseded，新行 name=NULL，锁定一并清掉）。"""
    text_type, text_id = validate_owner(owner_type, owner_id)
    text_slot = validate_slot(slot)
    existing = await _active(session, owner_user_id=owner_user_id, owner_type=text_type,
                             owner_id=text_id, slot=text_slot)
    if existing is None:
        raise NamingError(ERROR_INVALID_VALUE, f"槽位「{text_slot}」还没有记录")
    existing.superseded = True
    existing.updated_at = _now()
    await session.flush()
    row = _build_row(
        owner_user_id=owner_user_id, owner_type=text_type, owner_id=text_id, slot=text_slot,
        kind=existing.kind, name=None, pinyin=None, tone=[], tags=[],
        source=existing.source, locked=False, seed=None,
        naming_version=existing.naming_version, stage_version=existing.stage_version,
    )
    session.add(row)
    if commit:
        await session.commit()
    return {"entry": serialize(row), "created": True, "changed": True}


async def adopt_entry(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    owner_type: str,
    owner_id: Any,
    slot: Any,
    kind: str,
    candidate: dict,
    seed: int | None = None,
    naming_version: str | None = None,
    stage_version: str | None = None,
    locked: bool = True,
    commit: bool = True,
) -> dict:
    """把一个生成候选「采用」进台账（来自 auto 流程的便捷入口）。

    只落**采用的那一个**，不把整批候选写进库（台账是"已定名"记录，不是候选缓存）。
    """
    return await write_entry(
        session, owner_user_id=owner_user_id, owner_type=owner_type, owner_id=owner_id,
        slot=slot, kind=kind, name=candidate.get("name"), pinyin=candidate.get("pinyin"),
        tone=candidate.get("tone"), tags=candidate.get("tags"), source="auto",
        locked=locked, seed=seed, naming_version=naming_version,
        stage_version=stage_version, commit=commit,
    )

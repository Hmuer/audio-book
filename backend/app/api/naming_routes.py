# -*- coding: utf-8 -*-
"""起名模块 REST 路由（W393 P0）。

四个端点：

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/naming/kinds` | kind 元数据（label / valid_filters / quality_tier / available_count） |
| POST | `/api/naming/generate` | 生成候选，**不写库** |
| GET  | `/api/naming/ledger` | 读某项目台账（`owner_type` + `owner_id`） |
| PUT  | `/api/naming/ledger/{owner_type}/{owner_id}` | 写/换/锁定/解除 |

设计约定：

- 路由只做「参数透传 + 归属校验 + 错误映射」，生成与唯一性判断都在 service 层。
- 「这个名字有没有被别人用过」**没有**全局查询接口：台账只按 `owner_user_id` + 项目过滤。
- 名字里出现 `{{` / `}}` / 控制字符 → 400（防止渲染期被当模板占位符）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import InspirationItem, User
from ..db.session import get_session_factory
from ..services.naming import (
    KINDS,
    NamingError,
    clear_slot,
    generate,
    kinds_payload,
    list_entries,
    normalize_kind,
    project_name_list,
    set_lock,
    validate_owner,
    write_entry,
)
from ..services.naming.core import MAX_COUNT, MIN_COUNT
from ..services.naming.kinds import (
    ERROR_BANKS,
    ERROR_COUNT_RANGE,
    ERROR_INSUFFICIENT,
    ERROR_INVALID_FILTER,
    ERROR_INVALID_KIND,
    ERROR_INVALID_NAME,
    ERROR_INVALID_VALUE,
    ERROR_NAME_CONFLICT,
    ERROR_SLOT_LOCKED,
    ERROR_SURNAME,
    filters_for,
)
from ..services.ownership import get_project_for_user, is_admin_user
from .routes import get_current_user

router = APIRouter(prefix="/api/naming", tags=["naming"])

# 错误码 → HTTP 状态码（前端只需读 detail 文案，状态码给机器分支用）
_STATUS_BY_CODE: dict[str, int] = {
    ERROR_INVALID_KIND: 400,
    ERROR_INVALID_FILTER: 400,
    ERROR_INVALID_VALUE: 400,
    ERROR_INVALID_NAME: 400,
    ERROR_SURNAME: 400,
    ERROR_COUNT_RANGE: 400,
    ERROR_INSUFFICIENT: 409,
    ERROR_NAME_CONFLICT: 409,
    ERROR_SLOT_LOCKED: 409,
    ERROR_BANKS: 503,
}


def _fail(exc: NamingError) -> HTTPException:
    return HTTPException(status_code=_STATUS_BY_CODE.get(exc.code, 400),
                         detail={"code": exc.code, "detail": exc.detail})


# --------------------------------------------------------------------- schemas
class GenerateReq(BaseModel):
    kind: str
    count: int = 10
    gender: str | None = None
    era: str | None = None
    tone: str | None = None
    surname: str | None = None
    length: int | None = None
    exclude: list[str] = Field(default_factory=list)
    # 前端传数字；字符串也收（会走 sha256 派生），保证老调用方不炸
    seed: int | str | None = None


class LedgerWriteReq(BaseModel):
    """写/换/锁定/解除一个槽位。

    - `action` 省略或 `write`：写入或替换 `name`；
    - `action=lock` / `action=unlock`：锁定/解锁当前名字；
    - `action=clear`：解除该槽位定名（历史行留痕，槽位回到未定名）。
    """

    slot: str = Field(..., max_length=32)
    kind: str
    name: str | None = Field(default=None, max_length=64)
    tone: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    locked: bool | None = None
    source: str = "manual"
    seed: int | None = None
    naming_version: str | None = Field(default=None, max_length=64)
    stage_version: str | None = Field(default=None, max_length=16)
    action: str = "write"


# --------------------------------------------------------------------- 归属
async def _check_owner(session: AsyncSession, user: User, owner_type: str, owner_id: str) -> None:
    """校验 owner 存在且属于当前用户。

    - `inspiration`：灵感条目 id，`owner_user_id` 比对（admin 放行）；
    - `novel` / `drama`：项目 id，复用 `get_project_for_user`（缺失 404、越权 403）。
    """
    if owner_type == "inspiration":
        try:
            item_id = int(owner_id)
        except (TypeError, ValueError):
            raise HTTPException(400, "灵感条目的 owner_id 必须是整数 id")
        item = await session.get(InspirationItem, item_id)
        if item is None:
            raise HTTPException(404, f"灵感条目不存在: {owner_id}")
        if not is_admin_user(user) and item.owner_user_id not in (None, user.id):
            raise HTTPException(403, "无权访问该灵感条目")
        return
    await get_project_for_user(session, owner_id, user)


def _session_factory():
    return get_session_factory()


# --------------------------------------------------------------------- kinds
@router.get("/kinds")
async def naming_kinds(current_user: User = Depends(get_current_user)) -> dict:
    payload = kinds_payload()
    return {"items": payload["items"], "naming_version": payload["naming_version"]}


# --------------------------------------------------------------------- generate
@router.post("/generate")
async def naming_generate(body: GenerateReq,
                          current_user: User = Depends(get_current_user)) -> dict:
    """生成候选（**不写库**）；需要落台账请走 `PUT /api/naming/ledger/...`。"""
    kind = normalize_kind(body.kind)
    if kind not in KINDS:
        raise _fail(NamingError(ERROR_INVALID_KIND, f"未知 kind：{body.kind}"))
    if body.length is not None:
        allowed = filters_for(kind)
        if "length" not in allowed:
            raise _fail(NamingError(ERROR_INVALID_FILTER, f"{kind} 不支持 length"))
        if not (MIN_COUNT <= body.count <= MAX_COUNT):
            raise _fail(NamingError(ERROR_COUNT_RANGE,
                                    f"count 必须是 {MIN_COUNT}–{MAX_COUNT} 的整数"))
    factory = _session_factory()
    # 跨槽「优先避开」用：本项目已有名字软降权（不阻断，也不需要 owner 存在即可空跑）
    used_names: list[str] = []
    if body.exclude:
        used_names = [str(n) for n in body.exclude if str(n).strip()]
    try:
        result = generate(
            kind, body.count, gender=body.gender, era=body.era, tone=body.tone,
            surname=body.surname, length=body.length, exclude=body.exclude,
            seed=body.seed, used_names=used_names,
        )
    except NamingError as exc:
        raise _fail(exc) from exc
    return result


# --------------------------------------------------------------------- ledger
@router.get("/ledger")
async def naming_ledger_get(
    owner_type: str = Query(...),
    owner_id: str = Query(...),
    include_superseded: bool = Query(False),
    current_user: User = Depends(get_current_user),
) -> dict:
    try:
        text_type, text_id = validate_owner(owner_type, owner_id)
    except NamingError as exc:
        raise _fail(exc) from exc
    factory = _session_factory()
    async with factory() as session:
        await _check_owner(session, current_user, text_type, text_id)
        try:
            items = await list_entries(session, owner_user_id=current_user.id,
                                       owner_type=text_type, owner_id=text_id,
                                       include_superseded=include_superseded)
        except NamingError as exc:
            raise _fail(exc) from exc
    return {"owner_type": text_type, "owner_id": text_id, "items": items}


@router.put("/ledger/{owner_type}/{owner_id}")
async def naming_ledger_put(
    owner_type: str,
    owner_id: str,
    body: LedgerWriteReq,
    current_user: User = Depends(get_current_user),
) -> dict:
    try:
        text_type, text_id = validate_owner(owner_type, owner_id)
    except NamingError as exc:
        raise _fail(exc) from exc
    factory = _session_factory()
    async with factory() as session:
        await _check_owner(session, current_user, text_type, text_id)
        action = (body.action or "write").strip().lower()
        try:
            if action == "lock":
                result = await set_lock(session, owner_user_id=current_user.id,
                                        owner_type=text_type, owner_id=text_id,
                                        slot=body.slot, locked=True)
            elif action == "unlock":
                result = await set_lock(session, owner_user_id=current_user.id,
                                        owner_type=text_type, owner_id=text_id,
                                        slot=body.slot, locked=False)
            elif action == "clear":
                result = await clear_slot(session, owner_user_id=current_user.id,
                                          owner_type=text_type, owner_id=text_id,
                                          slot=body.slot)
            elif action == "write":
                result = await write_entry(
                    session, owner_user_id=current_user.id, owner_type=text_type,
                    owner_id=text_id, slot=body.slot, kind=body.kind, name=body.name,
                    tone=body.tone, tags=body.tags, source=body.source,
                    locked=body.locked, seed=body.seed, naming_version=body.naming_version,
                    stage_version=body.stage_version,
                )
            else:
                raise _fail(NamingError(ERROR_INVALID_VALUE,
                                        "action 只能是 write/lock/unlock/clear"))
        except NamingError as exc:
            raise _fail(exc) from exc
    return result


# --------------------------------------------------------------------- 兼容别名
@router.get("/ledger-names")
async def naming_ledger_names(
    owner_type: str = Query(...),
    owner_id: str = Query(...),
    current_user: User = Depends(get_current_user),
) -> dict:
    """本项目已定名列表（给自动生成做「优先避开」用；不含任何跨项目查询）。"""
    try:
        text_type, text_id = validate_owner(owner_type, owner_id)
    except NamingError as exc:
        raise _fail(exc) from exc
    factory = _session_factory()
    async with factory() as session:
        await _check_owner(session, current_user, text_type, text_id)
        names = await project_name_list(session, owner_user_id=current_user.id,
                                        owner_type=text_type, owner_id=text_id)
    return {"owner_type": text_type, "owner_id": text_id, "names": names}

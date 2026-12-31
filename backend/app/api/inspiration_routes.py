"""「灵感」功能 REST 路由（§7.1–7.12）。"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, time as dtime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..core.config import settings
from ..db.models import (
    DramaProject,
    InspirationItem,
    InspirationItemSource,
    InspirationRun,
    InspirationSource,
    User,
)
from ..db.session import get_session_factory
from ..services.drama import create_drama_project
from ..services.novel.create_job import create_job_row, find_by_idempotency_key
from ..services.ownership import is_admin_user
from ..services.inspiration import backoff as backoff_mod
from ..services.inspiration import collect as collect_mod
from ..services.inspiration import originality as originality_mod
from ..services.inspiration import pipeline
from ..services.inspiration import searxng as searxng_mod
from ..services.inspiration.constants import (
    NOVEL_GENRES,
    parse_daily_time,
    resolve_timezone,
    validate_genre,
)
from ..services.inspiration.types import InspirationError
from .routes import get_current_user

logger = logging.getLogger(__name__)

#: 漫剧创建的产品规则（W111）：画幅固定竖屏、单集时长默认与上限 120 秒
CREATION_ASPECT_RATIO = "9:16"
CREATION_DURATION_DEFAULT = 120
CREATION_DURATION_CAP = 120
CREATION_DURATION_MIN = 30
DRAMA_CREATION_NOTES = [
    "画幅已按产品形态锁定 9:16（灵感里推断出的画幅只作记录，不用于建项目）",
    "单集目标时长默认 120 秒（上限 120；可在项目设置里手动调大）",
]


def _clamp_int(value, *, low: int, high: int, default: int) -> int:
    try:
        want = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        want = default
    return max(low, min(high, want))


def _drama_creation_fields(payload: dict, overrides: dict) -> dict:
    """drama 分支的取值：overrides 优先，再走产品规则（W111/W118）。

    - aspect_ratio：无论 overrides 传什么，固定 9:16（产品形态，不采信）；
    - duration_target_sec：clamp(overrides 或推断值, 30, 120)，一键创建不能绕过 120 封顶；
    - episodes_target：overrides 优先，clamp(1, DRAMA_MAX_EPISODES)；
    - style：overrides 优先，缺省用灵感 payload。
    """
    payload = payload or {}
    overrides = overrides or {}
    style = str(overrides.get("style") or payload.get("style") or "").strip() or "2D国漫厚涂"
    episodes = _clamp_int(
        overrides.get("episodes_target", payload.get("episodes_target")),
        low=1, high=int(getattr(settings, "DRAMA_MAX_EPISODES", 1000) or 1000), default=10,
    )
    duration = _clamp_int(
        overrides.get("duration_target_sec", payload.get("duration_target_sec")),
        low=CREATION_DURATION_MIN, high=CREATION_DURATION_CAP,
        default=CREATION_DURATION_DEFAULT,
    )
    return {
        "style": style,
        "episodes_target": episodes,
        "duration_target_sec": duration,
        "aspect_ratio": CREATION_ASPECT_RATIO,
    }


def _creation_duration_seconds(payload: dict) -> int:
    """单集目标时长：默认 120，取 min(推断值, 120)，下限 30。

    内容模型稳定只产出 4 场约 120 秒；设更大时 G0 时长自检会连续拦截（W88 兜底只在
    10–15% 缺口放行），所以默认封顶，要更长请用户在项目设置里显式改。
    """
    raw = (payload or {}).get("duration_target_sec")
    try:
        want = int(raw) if raw not in (None, "") else CREATION_DURATION_DEFAULT
    except (TypeError, ValueError):
        want = CREATION_DURATION_DEFAULT
    return max(CREATION_DURATION_MIN, min(CREATION_DURATION_CAP, want))


router = APIRouter(
    prefix="/api/inspirations", tags=["inspiration"], dependencies=[Depends(get_current_user)]
)


def _dt(v) -> str | None:
    return v.isoformat(sep=" ", timespec="seconds") if v else None


# =====================================================================
# 请求模型
# =====================================================================

class GenerateReq(BaseModel):
    trigger: str = "manual"


class RegenerateReq(BaseModel):
    """W250 D4：adopted 条目重新生成必须显式 force + 原因（审计留痕）。"""

    force: bool = False
    reason: str = Field(default="", max_length=512)


class CreateReq(BaseModel):
    target_type: str = Field(..., pattern="^(novel|drama)$")
    overrides: dict = Field(default_factory=dict)
    # W258：review（待人工确认）分支的显式放行。没有 force 时维持默认安全（409）；
    # force 只能越过 review，不能越过 blocked / unknown。
    force: bool = False
    force_reason: str = ""


class PatchItemReq(BaseModel):
    title: str | None = Field(default=None, max_length=256)
    logline: str | None = Field(default=None, max_length=512)
    audience: str | None = Field(default=None, max_length=32)
    genre_major: str | None = Field(default=None, max_length=64)
    genre_minor: str | None = Field(default=None, max_length=64)
    theme: str | None = Field(default=None, max_length=2048)
    hook: str | None = Field(default=None, max_length=1024)
    protagonist_json: dict | str | None = None
    rhythm: str | None = Field(default=None, max_length=512)
    platform_advice: str | None = Field(default=None, max_length=512)
    monetization_advice: str | None = Field(default=None, max_length=512)
    novel_payload_json: dict | str | None = None
    drama_payload_json: dict | str | None = None


class SourceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    source_type: str = Field(..., pattern="^(rss|html|api)$")
    url: str = Field(..., min_length=1, max_length=1024)
    weight: float = Field(default=1.0, ge=0.1, le=3.0)
    enabled: bool = True
    config_json: dict | None = Field(default_factory=dict)
    headers_json: dict | None = Field(default_factory=dict)


# =====================================================================
# 序列化
# =====================================================================

def _item_summary(item: InspirationItem, check: Any = None) -> dict:
    return {
        "id": item.id,
        "item_date": item.item_date.isoformat() if item.item_date else None,
        "title": item.title,
        "logline": item.logline,
        "genre_major": item.genre_major,
        "genre_minor": item.genre_minor,
        "score_total": item.score_total,
        "status": item.status,
        "recommended_type": item.recommended_type,
        # W250：原创状态（unchecked 不等于通过）+ 重复指向（默认列表已过滤）
        "originality_status": getattr(item, "originality_status", "unchecked"),
        # W295：机器 passed 需人工确认才能建项目（列表按钮据此提示）
        "needs_human_confirm": originality_mod.needs_human_confirm(
            check, getattr(item, "originality_status", ""),
            enabled=settings.ORIGINALITY_CONFIRM_MACHINE_PASSED,
        ),
        "duplicate_of_id": getattr(item, "duplicate_of_id", None),
    }


async def _current_checks_by_item(s, item_ids: list[int]) -> dict[int, Any]:
    """列表页按需拿当前原创证据（W295：needs_human_confirm 需要 check 的 model/scope）。"""
    from ..db.models import InspirationOriginalityCheck

    ids = [int(i) for i in item_ids if i is not None]
    if not ids:
        return {}
    rows = (
        await s.execute(
            select(InspirationOriginalityCheck)
            .where(
                InspirationOriginalityCheck.item_id.in_(ids),
                InspirationOriginalityCheck.is_current.is_(True),
            )
            .order_by(InspirationOriginalityCheck.id.desc())
        )
    ).scalars().all()
    out: dict[int, Any] = {}
    for row in rows:
        out.setdefault(int(row.item_id), row)
    return out


def _json_field(value: Any, item_id: int, name: str) -> str:
    """payload 字段：接受对象或 JSON 字符串，统一落库为 JSON 字符串。"""
    if value is None or value == "":
        return "{}"
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            raise ValueError(f"{name} 不是合法的 JSON 字符串")
        if not isinstance(parsed, dict):
            raise ValueError(f"{name} 必须是 JSON 对象")
        return json.dumps(parsed, ensure_ascii=False)
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须是 JSON 对象")
    return json.dumps(value, ensure_ascii=False)


def _json_obj(raw: str | None) -> Any:
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def _placeholder_patch_view(
    item: InspirationItem, fields: set[str], req: "PatchItemReq",
) -> dict:
    """W402：PATCH 之后的正文视图（只用于占位符 L0 校验，不写库）。"""
    def _text(name: str) -> str:
        if name in fields:
            return str(getattr(req, name) or "")
        return str(getattr(item, name) or "")

    def _payload(req_name: str, attr: str) -> dict:
        if req_name in fields:
            return _json_obj(_json_field(getattr(req, req_name), item.id, req_name))
        return _json_obj(getattr(item, attr) or "{}")

    return {
        "title": _text("title"),
        "logline": _text("logline"),
        "theme": _text("theme"),
        "hook": _text("hook"),
        "rhythm": _text("rhythm"),
        "platform_advice": _text("platform_advice"),
        "monetization_advice": _text("monetization_advice"),
        "protagonist_json": _payload("protagonist_json", "protagonist_json"),
        "novel_payload": _payload("novel_payload_json", "novel_payload_json"),
        "drama_payload": _payload("drama_payload_json", "drama_payload_json"),
    }


def _placeholder_errors_text(errors: list[str]) -> str:
    return (
        "占位符校验失败：" + "；".join(errors[:8])
        + "。请修正后再保存：占位符格式为 {{KINDn}}（如 {{P1}}、{{SECT1}}），"
        "且在 name_slots 中有对应声明；不需要的占位符从文本中删除即可，"
        "未引用的槽位会自动清理。"
    )


def _json_any(raw: str | None, default: Any) -> Any:
    try:
        return json.loads(raw or "null") if raw else default
    except (TypeError, ValueError):
        return default


def _item_detail(
    item: InspirationItem, sources: list[dict], gen: dict | None = None,
    originality: dict | None = None, needs_human_confirm: bool = False,
) -> dict:
    gen = gen or {}
    # W398：name_slots 解析（旧行 name_slots_json 为 NULL → None，不显示占位符 chip）；
    # L2 软告警（未占位专名启发式）只提示，不阻断；旧行不算。
    name_slots = None
    name_warnings: list[str] = []
    raw_slots = getattr(item, "name_slots_json", None)
    if raw_slots is not None:
        from ..services.naming import placeholders as _ph

        try:
            name_slots = _ph.parse_name_slots(raw_slots)
        except Exception:  # noqa: BLE001  坏数据不拖垮详情接口
            name_slots = None
        if name_slots is not None:
            try:
                name_warnings = _ph.lint_payload({
                    "title": item.title,
                    "logline": item.logline,
                    "theme": item.theme,
                    "hook": item.hook,
                    "rhythm": item.rhythm,
                    "platform_advice": item.platform_advice,
                    "monetization_advice": item.monetization_advice,
                    "protagonist_json": _json_obj(item.protagonist_json),
                    "novel_payload": _json_obj(item.novel_payload_json),
                    "drama_payload": _json_obj(item.drama_payload_json),
                }, name_slots)
            except Exception:  # noqa: BLE001
                name_warnings = []
    return {
        "id": item.id,
        "item_date": item.item_date.isoformat() if item.item_date else None,
        "title": item.title,
        "logline": item.logline,
        "recommended_type": item.recommended_type,
        "audience": item.audience,
        "audience_detail": item.audience_detail,
        "genre_major": item.genre_major,
        "genre_minor": item.genre_minor,
        "theme": item.theme,
        "hook": item.hook,
        "protagonist_json": _json_obj(item.protagonist_json),
        "rhythm": item.rhythm,
        "platform_advice": item.platform_advice,
        "monetization_advice": item.monetization_advice,
        "scale_json": _json_obj(item.scale_json),
        "novel_payload": _json_obj(item.novel_payload_json),
        "drama_payload": _json_obj(item.drama_payload_json),
        "scores": {
            "heat": item.score_heat,
            "competition": item.score_competition,
            "gap": item.score_gap,
            "feasibility": item.score_feasibility,
            "total": item.score_total,
        },
        # 子分平铺（前端详情页直接读 score_* 顶层字段）
        "score_heat": item.score_heat,
        "score_competition": item.score_competition,
        "score_gap": item.score_gap,
        "score_feasibility": item.score_feasibility,
        "score_total": item.score_total,
        "score_reason": item.score_reason,
        # 编辑弹窗按原始 JSON 字符串回填
        "novel_payload_json": item.novel_payload_json or "{}",
        "drama_payload_json": item.drama_payload_json or "{}",
        "payload_version": item.payload_version,
        # 生成信息（§5.2）：模型名 / Prompt 版本 / 触发方式
        "prompt_version": pipeline.PROMPT_VERSION,
        "llm_model": gen.get("llm_model"),
        "model": gen.get("llm_model"),
        "trigger": gen.get("trigger"),
        "generated_at": gen.get("started_at") or _dt(item.created_at),
        "status": item.status,
        # W250：原创闸门证据（unchecked/unknown 显式可辨，前端不得显示「通过」）
        "originality_status": getattr(item, "originality_status", "unchecked"),
        # W295：机器判 passed 时必须人工确认一次才能建项目（人工 passed 不受影响）
        "needs_human_confirm": bool(needs_human_confirm),
        "originality": originality,
        "duplicate_of_id": getattr(item, "duplicate_of_id", None),
        # W398：占位符槽位规格（slot/kind/role/gender/era/tone/count 的解析后数组）
        # + L2 未占位专名软告警；旧 31 条 name_slots 为 None。
        "name_slots": name_slots,
        "name_warnings": name_warnings,
        # W452：长线目标结构（旧行 story_arc_json 为 NULL → {}，前端按空对象兜底）
        "story_arc": _json_obj(getattr(item, "story_arc_json", None) or "{}"),
        "created_project_type": item.created_project_type,
        "created_project_id": item.created_project_id,
        "regenerated_from_id": item.regenerated_from_id,
        "dedupe_key": item.dedupe_key,
        "run_id": item.run_id,
        "sources": sources,
        "created_at": _dt(item.created_at),
        "updated_at": _dt(item.updated_at),
    }


def _searxng_search_endpoint() -> str:
    """searxng 通道下 api 源实际请求的地址（`{SEARXNG_BASE_URL}/search`）。

    与 `services/inspiration/searxng.py::searx_search` 的拼法**逐字一致**
    （`strip()` + 去尾斜杠后拼 `/search`），否则列表页显示与真实请求会差一个斜杠。
    `SEARXNG_BASE_URL` 为空时返回 `""`（检索侧此时抛 `config_error`），不拿 DB 里的
    旧 magpie 地址顶替——那会让页面继续显示一个**根本不会被请求**的地址。
    """
    base = str(getattr(settings, "SEARXNG_BASE_URL", "") or "").strip().rstrip("/")
    return f"{base}/search" if base else ""


def _source_public(
    s: InspirationSource, backoff_state: dict[str, dict] | None = None,
    provider: str | None = None,
) -> dict:
    """来源公开字段；`backoff_state` 为 backoff.load_state() 的结果（可省略）。

    仅在原字段之后追加字段（退避状态 / W385 的 `effective_url` + `search_provider`），
    不修改/删除任何既有字段——`url` 仍是 DB 原值，老前端照旧能读。
    """
    entry = (backoff_state or {}).get(str(s.id)) or {}
    next_at = backoff_mod.entry_next_at(entry)
    # W143/W145：失败类型优先读来源行（手测失败不写退避，只写行）。行上为空时，
    # 仅当来源当前不是成功态才回退退避 JSON（兼容升级前老数据）；成功态不回退，
    # 否则会显示上一次自动失败留下的历史类型。
    row_kind = str(getattr(s, "last_error_kind", "") or "").strip()
    backoff_kind = str(entry.get("kind") or "").strip()
    row_ok = str(s.last_status or "") == "ok"
    kind = row_kind or ("" if row_ok else backoff_kind) or None
    # W385：`url` 是 DB 原值（api 源在 W382 后已不再使用它，仍是历史上那个 magpie 地址），
    # 页面要显示的是「当前实际会打到哪里」。`provider` 由调用方一次算好传进来，避免逐行
    # 调 `provider_name()` 重复告警；单独调用（create/patch）时这里现算。
    provider_cur = provider if provider is not None else searxng_mod.provider_name()
    is_api = str(s.source_type or "") == "api"
    if not is_api:
        effective_url, search_provider = str(s.url or ""), ""
    elif provider_cur == "magpie":
        effective_url, search_provider = str(s.url or ""), "magpie"
    else:
        effective_url, search_provider = _searxng_search_endpoint(), "searxng"
    return {
        "id": s.id,
        "name": s.name,
        "source_type": s.source_type,
        "url": s.url,
        "weight": s.weight,
        "enabled": bool(s.enabled),
        "config_json": _json_obj(s.config_json),
        "headers_json": _json_obj(s.headers_json),
        "last_fetch_at": _dt(s.last_fetch_at),
        "last_status": s.last_status,
        "last_error": s.last_error,
        # 退避状态（新增字段，旧前端可忽略）
        "consecutive_failures": int(entry.get("failures") or 0),
        "next_fetch_at": _dt(next_at),
        "in_backoff": bool(next_at is not None and next_at > pipeline._utcnow()),
        "last_error_kind": kind,
        # W385：实际检索地址 + 当前搜索通道（纯追加；`url` 保持 DB 原值不动）
        "effective_url": effective_url,
        "search_provider": search_provider,
        "created_at": _dt(s.created_at),
        "updated_at": _dt(s.updated_at),
    }


def _run_public(r: InspirationRun) -> dict:
    return {
        "run_id": r.id,
        "run_date": r.run_date.isoformat() if r.run_date else None,
        "trigger": r.trigger,
        "status": r.status,
        "stage": r.stage,
        "progress": r.progress,
        "signals_fetched": r.signals_fetched,
        "signals_after_dedupe": r.signals_after_dedupe,
        "item_id": r.item_id,
        "error": r.error,
        "started_at": _dt(r.started_at),
        "finished_at": _dt(r.finished_at),
        "created_at": _dt(r.created_at),
    }


# =====================================================================
# 归属校验
# =====================================================================

ORIGINALITY_FORCE_REASON_MAX = 200
#: W288：同一条目两次显式重查的最小间隔（秒），防连点打爆外部检索
ORIGINALITY_RECHECK_MIN_INTERVAL_SECONDS = 60.0
#: 进程内重查登记（单 worker 部署够用；多 worker 下只能挡住本进程的并发）
_recheck_inflight: set[int] = set()
_recheck_last_at: dict[int, float] = {}


def reset_recheck_state() -> None:
    """测试用：清空重查限流/并发登记。"""
    _recheck_inflight.clear()
    _recheck_last_at.clear()


def _validated_force_reason(req: CreateReq) -> str:
    """W258：force 必须带非空理由（≤200 字），否则 422，不静默放行。"""
    reason = str(req.force_reason or "").strip()
    if not reason:
        raise HTTPException(422, detail={
            "detail": "人工放行原创检查（review 或机器 passed）必须填写 reason（force_reason 不能为空）",
            "code": "ORIGINALITY_FORCE_REASON_REQUIRED",
        })
    if len(reason) > ORIGINALITY_FORCE_REASON_MAX:
        raise HTTPException(422, detail={
            "detail": f"force_reason 过长（{len(reason)} 字，上限 "
                      f"{ORIGINALITY_FORCE_REASON_MAX} 字）",
            "code": "ORIGINALITY_FORCE_REASON_TOO_LONG",
        })
    return reason


def _review_override(check, force: bool) -> tuple[bool, int | None]:
    """W258：本次是否为「review 人工放行」；返回 (是否放行, check_id 或 None)。"""
    if not force or check is None:
        return False, None
    if str(getattr(check, "status", "") or "") != "review":
        return False, None
    check_id = int(getattr(check, "id", 0) or 0) or None
    return True, check_id


async def _run_originality_gate(
    s, item: InspirationItem, *, scope: str = "project",
    allow_review: bool = False, override_reason: str = "",
):
    """W250 B5 / W258：创建项目前的后端硬拦截。

    high/unknown/重复永远 409；review 仅当显式 allow_review + 理由时放行并返回 check。
    """
    try:
        return await originality_mod.gate_item(
            s, item, gate_scope=scope, allow_review=allow_review,
            override_reason=override_reason,
        )
    except originality_mod.OriginalityGateError as e:
        raise HTTPException(409, detail={
            "detail": str(e), "code": e.code,
            "item_id": e.item_id, "originality_status": e.originality_status,
            "risk_level": e.risk_level, "check_id": e.check_id,
            "duplicate_of_id": getattr(item, "duplicate_of_id", None),
        }) from e


async def _get_item_checked(
    session, item_id: int, user: User, *, writable: bool = False,
) -> InspirationItem:
    item = await session.get(InspirationItem, item_id)
    if item is None:
        raise HTTPException(404, "灵感不存在")
    if is_admin_user(user):
        return item
    if item.owner_user_id == user.id:
        return item
    raise HTTPException(403, "无权操作该灵感" if writable else "无权访问该灵感")


async def _get_source_checked(
    session, source_id: int, user: User, *, writable: bool = False,
) -> InspirationSource:
    s = await session.get(InspirationSource, source_id)
    if s is None:
        raise HTTPException(404, "来源不存在")
    if is_admin_user(user):
        return s
    if s.owner_user_id == user.id:
        return s
    raise HTTPException(403, "无权操作该来源" if writable else "无权访问该来源")


def _run_scope(user: User):
    """返回运行记录的 owner 过滤条件（admin 看全部，普通用户看自己）。"""
    if is_admin_user(user):
        return None
    return user.id


MAX_PAGE_SIZE = 100


def _clamp_page_size(page_size: int) -> int:
    """分页上限 100：超出静默截断，保证列表/顶栏计数不因前端多传而 422。"""
    return min(page_size, MAX_PAGE_SIZE)


# =====================================================================
# 列表 / 状态
# =====================================================================

@router.get("")
async def list_inspirations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1),
    status: str | None = Query(default=None),
    genre_major: str | None = Query(default=None),
    q: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    sort: str = Query(default="date", pattern="^(date|score)$"),
    include_duplicates: bool = Query(default=False),
    user: User = Depends(get_current_user),
):
    page_size = _clamp_page_size(page_size)
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(InspirationItem)
        if not is_admin_user(user):
            stmt = stmt.where(InspirationItem.owner_user_id == user.id)
        # W250 D：重复条目默认不进列表；需要排查时显式 include_duplicates=true
        if not include_duplicates:
            stmt = stmt.where(InspirationItem.duplicate_of_id.is_(None))
        if status:
            stmt = stmt.where(InspirationItem.status == status)
        if genre_major:
            stmt = stmt.where(InspirationItem.genre_major == genre_major)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(
                InspirationItem.title.like(like) | InspirationItem.logline.like(like)
            )
        if date_from:
            stmt = stmt.where(InspirationItem.item_date >= date_from)
        if date_to:
            stmt = stmt.where(InspirationItem.item_date <= date_to)

        total = (
            await s.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

        order = (
            InspirationItem.score_total.desc()
            if sort == "score"
            else InspirationItem.item_date.desc()
        )
        rows = (
            await s.execute(
                stmt.order_by(order, InspirationItem.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()
        # W295：needs_human_confirm 要看证据 model/scope，必须在本 session 内批量取
        checks = await _current_checks_by_item(s, [int(i.id) for i in rows])

    return {
        "items": [_item_summary(i, checks.get(int(i.id))) for i in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/stats")
async def inspiration_stats(user: User = Depends(get_current_user)):
    """灵感计数（W277）：给顶栏计数胶囊用，避免前端拉全量列表来数。

    口径与 `GET /api/inspirations` 保持一致（测试锁住）：
    - total：当前用户、不含被合并重复项（duplicate_of_id IS NULL）的条数，
      等于列表接口不带参数时的 total；
    - pending：列表页筛选「待评估」的条数，即 status='new' 且 duplicate_of_id IS NULL
      （列表页只发 status=new、include_duplicates 默认 false，故重复项不计）；
    - adopted：status='adopted' 的条数，含被合并的重复项（已采纳就是已采纳）；
    - duplicate_count：duplicate_of_id IS NOT NULL 的条数（不受含不含重复项开关影响）。
    权限与列表同源：普通用户只统计 owner_user_id 为自己的行，admin 统计全部。
    只做 COUNT 聚合，不把行拉进内存。
    """
    factory = get_session_factory()
    owner_conds = () if is_admin_user(user) else (InspirationItem.owner_user_id == user.id,)
    canonical = InspirationItem.duplicate_of_id.is_(None)

    def _count(*conds):
        return select(func.count()).select_from(InspirationItem).where(*conds)

    async with factory() as s:
        total = (await s.execute(_count(*owner_conds, canonical))).scalar_one()
        pending = (
            await s.execute(
                _count(*owner_conds, canonical, InspirationItem.status == "new")
            )
        ).scalar_one()
        adopted = (
            await s.execute(
                _count(*owner_conds, InspirationItem.status == "adopted")
            )
        ).scalar_one()
        duplicate_count = (
            await s.execute(
                _count(*owner_conds, InspirationItem.duplicate_of_id.is_not(None))
            )
        ).scalar_one()

    return {
        "total": int(total),
        "pending": int(pending),
        "adopted": int(adopted),
        "duplicate_count": int(duplicate_count),
    }


def _next_run_at() -> str:
    tz = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    now = datetime.now(tz)
    hour, minute = parse_daily_time(settings.INSPIRATION_DAILY_TIME)
    today = datetime.combine(now.date(), dtime(hour, minute), tzinfo=tz)
    nxt = today if now < today else today + timedelta(days=1)
    return nxt.isoformat()


@router.get("/status")
async def status(user: User = Depends(get_current_user)):
    current_run = None
    run_id = pipeline.current_run_id()
    if run_id:
        factory = get_session_factory()
        async with factory() as s:
            r = await s.get(InspirationRun, run_id)
            if r is not None:
                current_run = {
                    "run_id": r.id,
                    "stage": r.stage,
                    "progress": r.progress,
                    "trigger": r.trigger,
                }
    return {
        "enabled": bool(settings.INSPIRATION_ENABLED),
        "running": pipeline.is_running(),
        "circuit_open": await pipeline.circuit_open(),
        "consecutive_failures": await pipeline.consecutive_failures(),
        "next_run_at": _next_run_at(),
        "current_run": current_run,
    }


# =====================================================================
# 生成 / 重试 / 熔断
# =====================================================================

async def _backoff_notice() -> dict:
    """手动触发前的退避说明：本次会强制重试这些来源（自动运行会跳过它们）。"""
    forced = await backoff_mod.in_backoff_summary()
    notice = ""
    if forced:
        names = "、".join(x["name"] or f"来源{x['id']}" for x in forced)
        notice = (
            f"以下来源处于退避中（连续抓取失败被降频），本次手动触发强制重试：{names}"
        )
    return {"backoff_bypassed": forced, "backoff_notice": notice}


@router.post("/generate", status_code=202)
async def generate(req: GenerateReq | None = None, user: User = Depends(get_current_user)):
    extra = await _backoff_notice()
    try:
        started = await pipeline.start_run("manual", owner_user_id=user.id, force=True)
    except InspirationError as e:
        raise HTTPException(409, str(e))
    return JSONResponse(status_code=202, content={**started, **extra})


@router.post("/reset-circuit")
async def reset_circuit(user: User = Depends(get_current_user)):
    if pipeline.is_running():
        raise HTTPException(409, "生成进行中，请稍候再重置")
    await pipeline.reset_circuit()
    return {"ok": True, "circuit_open": False, "consecutive_failures": 0}


@router.post("/runs/{run_id}/retry", status_code=202)
async def retry_run(run_id: str, user: User = Depends(get_current_user)):
    extra = await _backoff_notice()
    try:
        result = await pipeline.retry_run(run_id, owner_user_id=user.id)
    except InspirationError as e:
        raise HTTPException(409, str(e))
    return JSONResponse(status_code=202, content={**result, **extra})


@router.get("/runs")
async def list_runs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1),
    user: User = Depends(get_current_user),
):
    page_size = _clamp_page_size(page_size)
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(InspirationRun)
        scope = _run_scope(user)
        if scope is not None:
            stmt = stmt.where(InspirationRun.owner_user_id == scope)
        # 仅展示最近 INSPIRATION_RETENTION_DAYS 天
        cutoff = pipeline._utcnow() - timedelta(days=max(1, int(settings.INSPIRATION_RETENTION_DAYS)))
        stmt = stmt.where(InspirationRun.created_at >= cutoff)
        total = (
            await s.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()
        rows = (
            await s.execute(
                stmt.order_by(InspirationRun.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()
    return {"items": [_run_public(r) for r in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        run = await s.get(InspirationRun, run_id)
        if run is None:
            raise HTTPException(404, "运行记录不存在")
        scope = _run_scope(user)
        if scope is not None and run.owner_user_id != scope:
            raise HTTPException(403, "无权访问该运行记录")
        elapsed = None
        if run.started_at:
            end = run.finished_at or pipeline._utcnow()
            elapsed = round((end - run.started_at).total_seconds(), 1)
        return {
            **_run_public(run),
            "elapsed_seconds": elapsed,
            # 阶段耗时：{collect: {elapsed_ms}, dedupe: {...}, ...}
            "stage_timings": _json_obj(run.stage_timings_json),
            "llm_model": run.llm_model,
            "log_tail": (run.log_tail or "").splitlines()[-200:],
        }


# =====================================================================
# 来源管理
# =====================================================================

def _source_dict(s: InspirationSource) -> dict:
    return {
        "id": s.id,
        "name": s.name,
        "source_type": s.source_type,
        "url": s.url,
        "weight": s.weight,
        "config_json": s.config_json or "{}",
        "headers_json": s.headers_json or "{}",
        "enabled": bool(s.enabled),
    }


@router.get("/sources")
async def list_sources(user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        stmt = select(InspirationSource)
        if not is_admin_user(user):
            stmt = stmt.where(InspirationSource.owner_user_id == user.id)
        rows = (await s.execute(stmt.order_by(InspirationSource.id))).scalars().all()
        state = await backoff_mod.load_state()
        provider = searxng_mod.provider_name()
        return {"items": [_source_public(r, state, provider) for r in rows]}


def _validate_source_in(req: SourceIn) -> None:
    """来源校验：http/https 地址；html 类型必须配置 item_selector。"""
    url = (req.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "来源地址必须是 http/https URL")
    if req.source_type == "html":
        cfg = req.config_json or {}
        if not str(cfg.get("item_selector") or "").strip():
            raise HTTPException(422, "html 类型来源必须在配置 JSON 中提供 item_selector")


@router.post("/sources")
async def create_source(req: SourceIn, user: User = Depends(get_current_user)):
    _validate_source_in(req)
    factory = get_session_factory()
    async with factory() as s:
        source = InspirationSource(
            owner_user_id=user.id,
            name=req.name,
            source_type=req.source_type,
            url=req.url,
            weight=req.weight,
            enabled=req.enabled,
            config_json=json.dumps(req.config_json or {}, ensure_ascii=False),
            headers_json=json.dumps(req.headers_json or {}, ensure_ascii=False),
        )
        s.add(source)
        await s.commit()
        await s.refresh(source)
        return _source_public(source)


@router.patch("/sources/{source_id}")
async def patch_source(source_id: int, req: SourceIn, user: User = Depends(get_current_user)):
    _validate_source_in(req)
    factory = get_session_factory()
    async with factory() as s:
        source = await _get_source_checked(s, source_id, user, writable=True)
        source.name = req.name
        source.source_type = req.source_type
        source.url = req.url
        source.weight = req.weight
        source.enabled = req.enabled
        source.config_json = json.dumps(req.config_json or {}, ensure_ascii=False)
        source.headers_json = json.dumps(req.headers_json or {}, ensure_ascii=False)
        await s.commit()
        await s.refresh(source)
        return _source_public(source)


@router.delete("/sources/{source_id}")
async def delete_source(source_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        source = await _get_source_checked(s, source_id, user, writable=True)
        await s.delete(source)
        await s.commit()
        return {"ok": True}


async def _write_test_status(
    source_id: int, *, ok: bool, error: str, kind: str = "",
) -> None:
    """手测结果与自动运行**同一套**回写（last_fetch_at / last_status / last_error /
    last_error_kind）。

    退避状态一概不碰：反复手测既不会放大退避、也不会误清退避（是否清退避由调用方
    在真正抓到条目时执行）。失败类型要落库，页面才能显示是超时/额度/没触发搜索。
    """
    try:
        await pipeline.update_source_status(
            {source_id: {"ok": ok, "error": error, "kind": kind}},
        )
    except Exception as e:  # noqa: BLE001 - 回写失败不影响手测结果
        logger.warning("[inspiration] 手测状态回写失败 source=%s: %s: %s",
                       source_id, type(e).__name__, e)


@router.post("/sources/{source_id}/test")
async def test_source(source_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        source = await _get_source_checked(s, source_id, user)
        source_dict = _source_dict(source)

    t0 = time.monotonic()
    try:
        signals, errors = await collect_mod.collect_sources(
            [source_dict], window_hours=24 * 30, max_signals=50,
        )
    except Exception as e:  # noqa: BLE001
        elapsed_ms = _elapsed_ms(t0)
        kind = str(getattr(e, "kind", "") or "")
        error_text = f"{type(e).__name__}: {e}"
        await _write_test_status(source_id, ok=False, error=error_text, kind=kind)
        return {
            "ok": False, "count": 0, "samples": [], "elapsed_ms": elapsed_ms,
            "error": error_text, "last_error_kind": kind or None,
            "backoff_cleared": False,
        }
    elapsed_ms = _elapsed_ms(t0)
    error = (errors[0].get("error") or "") if errors else ""
    kind = (errors[0].get("kind") or "") if errors else ""
    ok = bool(signals)
    if not ok and not error:
        error = "未抓取到条目"
    # 真成功/真失败都要落到来源行（来源列表展示与手测结果一致；成功清空 kind）
    await _write_test_status(
        source_id, ok=ok, error="" if ok else error, kind="" if ok else kind,
    )

    cleared = False
    if ok:
        # 只有真抓到条目才算恢复：清掉该来源的退避，让下一轮自动运行重新纳入
        try:
            cleared = await backoff_mod.clear_source(source_id)
        except Exception as e:  # noqa: BLE001 - 清理失败不影响测试结果
            logger.warning("[inspiration] 来源 %s 测试成功后清退避失败: %s: %s",
                           source_id, type(e).__name__, e)
    return {
        "ok": ok,
        "count": len(signals),
        "samples": [s.title for s in signals[:3]],
        "elapsed_ms": elapsed_ms,
        "error": "" if ok else error,
        "last_error_kind": kind or None,
        "backoff_cleared": cleared,
    }


def _elapsed_ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


# =====================================================================
# 详情 / 编辑 / 淘汰 / 重新生成
# =====================================================================

async def _resolve_source_names(s, sources: list[InspirationItemSource]) -> dict[int, str]:
    ids = [x.source_id for x in sources if x.source_id is not None]
    if not ids:
        return {}
    rows = (
        await s.execute(select(InspirationSource.id, InspirationSource.name).where(
            InspirationSource.id.in_(ids)
        ))
    ).all()
    return {r[0]: r[1] for r in rows}


@router.get("/{item_id}")
async def get_item(item_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user)
        rows = (
            await s.execute(
                select(InspirationItemSource)
                .where(InspirationItemSource.item_id == item_id)
                .order_by(InspirationItemSource.sort_order)
            )
        ).scalars().all()
        run = await s.get(InspirationRun, item.run_id) if item.run_id else None
        gen = {
            "llm_model": run.llm_model if run is not None else None,
            "trigger": run.trigger if run is not None else None,
            "started_at": _dt(run.finished_at) if run is not None else None,
        }
        names = await _resolve_source_names(s, rows)
        check = await originality_mod.latest_check(s, item.id)
        originality = None
        needs_human_confirm = False
        if check is not None:
            # W295：证据构成与「机器 passed 需人工确认」一起透出，前端不用猜 error 文本
            originality = {
                "check_id": check.id,
                "gate_scope": check.gate_scope,
                "checked_at": _dt(check.checked_at),
                "status": check.status,
                "risk_level": check.risk_level,
                "score": check.score,
                "model": check.model,
                "prompt_version": check.prompt_version,
                "elements": _json_obj(check.elements_json),
                "queries": _json_any(check.queries_json, []),
                "hits": _json_any(check.hits_json, []),
                "error": check.error,
                "evidence_basis": originality_mod.parse_evidence_basis(check),
                # W336：同名硬信号的结构化呈现（前端按结构渲染，不解析 error）
                "title_collision": originality_mod.title_collision_info(check),
            }
            needs_human_confirm = originality_mod.needs_human_confirm(
                check, getattr(item, "originality_status", ""),
                enabled=settings.ORIGINALITY_CONFIRM_MACHINE_PASSED,
            )
        sources = [
            {
                "id": r.id,
                "source_id": r.source_id,
                "source_name": names.get(r.source_id, "") if r.source_id is not None else "",
                "title": r.title,
                "url": r.url,
                "published_at": _dt(r.published_at),
                "fetched_at": _dt(r.fetched_at),
                "excerpt": r.excerpt,
                "credibility": r.credibility,
                "sort_order": r.sort_order,
            }
            for r in rows
        ]
        return _item_detail(
            item, sources, gen, originality,
            needs_human_confirm=needs_human_confirm,
        )


@router.patch("/{item_id}")
async def patch_item(item_id: int, req: PatchItemReq, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user, writable=True)
        fields = req.model_fields_set
        if "audience" in fields and req.audience not in ("male", "female"):
            raise HTTPException(422, "受众只能是 male 或 female")
        if "genre_major" in fields or "genre_minor" in fields:
            genre_major = req.genre_major if "genre_major" in fields else item.genre_major
            genre_minor = req.genre_minor if "genre_minor" in fields else item.genre_minor
            ok, msg = validate_genre(genre_major, genre_minor)
            if not ok:
                raise HTTPException(422, msg)

        # W402：占位符保护（仅新条目 name_slots_json 非 NULL；旧行保持旧行为不校验）
        if getattr(item, "name_slots_json", None) is not None:
            from ..services.naming import placeholders as ph

            try:
                view = _placeholder_patch_view(item, fields, req)
            except ValueError as e:
                raise HTTPException(422, str(e))
            try:
                slots = ph.parse_name_slots(item.name_slots_json) or []
            except ph.PlaceholderValidationError as e:
                raise HTTPException(422, f"name_slots 数据损坏：{e}")
            result = ph.validate_payload(view, slots)
            if not result.ok:
                raise HTTPException(422, _placeholder_errors_text(result.errors))
            if result.dropped_slots:
                # 与 distill 一致：文本不再引用的 slot 自动裁掉，不整条拒
                item.name_slots_json = json.dumps(
                    result.kept_slots, ensure_ascii=False,
                )

        for field in (
            "title", "logline", "audience", "genre_major", "genre_minor",
            "theme", "hook", "rhythm", "platform_advice", "monetization_advice",
        ):
            if field in fields:
                setattr(item, field, getattr(req, field))
        try:
            if "protagonist_json" in fields:
                item.protagonist_json = _json_field(req.protagonist_json, item_id, "protagonist_json")
            if "novel_payload_json" in fields:
                item.novel_payload_json = _json_field(req.novel_payload_json, item_id, "novel_payload_json")
            if "drama_payload_json" in fields:
                item.drama_payload_json = _json_field(req.drama_payload_json, item_id, "drama_payload_json")
        except ValueError as e:
            raise HTTPException(422, str(e))
        await s.commit()
        return {"ok": True, "id": item.id, "updated_at": _dt(item.updated_at)}


@router.post("/{item_id}/reject")
async def reject_item(item_id: int, user: User = Depends(get_current_user)):
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user, writable=True)
        if item.status != "new":
            raise HTTPException(409, "仅「待评估」的灵感可以淘汰")
        item.status = "rejected"
        await s.commit()
        return {"status": "rejected"}


@router.post("/{item_id}/originality/recheck")
async def recheck_originality(item_id: int, user: User = Depends(get_current_user)):
    """W288：对 `unknown` / `unchecked` 的条目显式重查原创（含外部检索）。

    存在的理由：自动检查失败会落 `unknown`，而闸门复用结论 24 小时，导致条目在
    窗口内既建不了项目也不会自动重查。本接口是用户主动触发的合法重查，不是绕过
    闸门的手段：

    - 只允许有效结论为 unknown/unchecked 的条目；blocked/review 一律 409
      （review 走建项目 force，blocked 只能人工改判）；
    - 有人工证据的条目一律 409（人工优先，机器不许覆盖）；
    - 同一进程内同一条目并发重查 409；两次重查间隔 60 秒，过密 429。
    """
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user, writable=True)
        if item.duplicate_of_id:
            raise HTTPException(409, detail={
                "detail": f"该灵感是重复条目，请使用 canonical 条目 {item.duplicate_of_id}",
                "code": "ITEM_DUPLICATE", "item_id": item.id,
                "duplicate_of_id": item.duplicate_of_id,
            })
        manual = await originality_mod.latest_manual_check(s, item.id)
        if manual is not None:
            raise HTTPException(409, detail={
                "detail": "该灵感已有人工原创结论，机器不能覆盖；请走人工复核流程",
                "code": "ORIGINALITY_RECHECK_NOT_ALLOWED",
                "reason": "manual_evidence", "item_id": item.id,
                "check_id": int(getattr(manual, "id", 0) or 0) or None,
                "originality_status": str(getattr(manual, "status", "") or ""),
            })
        current = await originality_mod.latest_check(s, item.id)
        effective = str(
            getattr(current, "status", "")
            or getattr(item, "originality_status", "")
            or "unchecked"
        )
        if effective not in ("unknown", "unchecked"):
            raise HTTPException(409, detail={
                "detail": f"当前结论是 {effective}，只有 unknown/unchecked 可以重查",
                "code": "ORIGINALITY_RECHECK_NOT_ALLOWED",
                "reason": "status_not_recheckable", "item_id": item.id,
                "originality_status": effective,
                "check_id": int(getattr(current, "id", 0) or 0) or None,
            })

        now_mono = time.monotonic()
        last = _recheck_last_at.get(item.id)
        if last is not None and now_mono - last < ORIGINALITY_RECHECK_MIN_INTERVAL_SECONDS:
            wait = int(ORIGINALITY_RECHECK_MIN_INTERVAL_SECONDS - (now_mono - last)) + 1
            raise HTTPException(
                429, headers={"Retry-After": str(wait)},
                detail={
                    "detail": f"重查过于频繁，请 {wait} 秒后再试",
                    "code": "ORIGINALITY_RECHECK_TOO_FREQUENT",
                    "item_id": item.id, "retry_after_seconds": wait,
                },
            )
        if item.id in _recheck_inflight:
            raise HTTPException(409, detail={
                "detail": "该灵感的原创重查正在进行，请等待本次完成",
                "code": "ORIGINALITY_RECHECK_IN_PROGRESS", "item_id": item.id,
            })

        _recheck_inflight.add(item.id)
        try:
            check = await originality_mod.check_item_originality(
                s, item, gate_scope="recheck", refresh=True,
            )
            # 提交会把 ORM 属性过期，全部在 session 内取完再返回
            status = str(getattr(check, "status", "") or "")
            risk = str(getattr(check, "risk_level", "") or "")
            check_id = int(getattr(check, "id", 0) or 0)
            elapsed_ms = int(getattr(check, "latency_ms", 0) or 0)
            candidates = originality_mod.candidates_from_check(check)
            error = str(getattr(check, "error", "") or "")
        finally:
            _recheck_inflight.discard(item.id)
            _recheck_last_at[item.id] = time.monotonic()

    return {
        "item_id": item_id,
        "originality_status": status,
        "risk_level": risk,
        "check_id": check_id,
        "elapsed_ms": elapsed_ms,
        "candidates": candidates,
        "error": error,
        "gate_scope": "recheck",
        "min_interval_seconds": int(ORIGINALITY_RECHECK_MIN_INTERVAL_SECONDS),
    }


@router.post("/{item_id}/regenerate", status_code=202)
async def regenerate_item(
    item_id: int, req: RegenerateReq | None = None,
    user: User = Depends(get_current_user),
):
    req = req or RegenerateReq()
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user, writable=True)
        if item.status not in ("new", "adopted"):
            raise HTTPException(409, "仅「待评估」或「已采用」的灵感可以重新生成")
        reason = str(req.reason or "").strip()
        # W250 D4：adopted 不能被静默覆盖；必须 force=True 且写原因
        if item.status == "adopted" and (not req.force or not reason):
            raise HTTPException(409, detail={
                "detail": "重新生成已采用的灵感必须显式 force=true 并填写原因",
                "code": "REGENERATE_FORCE_REQUIRED",
            })
        genre_pref = (
            f"继承题材偏好：{item.genre_major}/{item.genre_minor}，受众 {item.audience}"
        )
    extra = await _backoff_notice()
    try:
        started = await pipeline.start_run(
            "manual", owner_user_id=user.id,
            genre_pref=genre_pref, regenerate_from_item_id=item_id, force=True,
            regenerate_reason=reason,
        )
    except InspirationError as e:
        raise HTTPException(409, str(e))
    return JSONResponse(
        status_code=202,
        content={"run_id": started["run_id"], "item_id": None, **extra},
    )


# =====================================================================
# 一键创建
# =====================================================================

def _novel_fields_and_errors(payload: dict, overrides: dict) -> tuple[dict, list[str]]:
    data = {
        "theme": payload.get("theme") or "",
        "notes": payload.get("notes") or "",
        "genre": payload.get("genre") or "",
        "subgenre": payload.get("subgenre") or "",
        "audience": payload.get("audience") or "",
        "target_chapters": payload.get("target_chapters", 20),
        "words_per_chapter": payload.get("words_per_chapter", 2500),
    }
    allowed = {"theme", "notes", "genre", "subgenre", "audience", "target_chapters", "words_per_chapter"}
    for k in allowed:
        if k in overrides:
            data[k] = overrides[k]

    missing: list[str] = []
    theme_len = len(str(data["theme"] or "").strip())
    if theme_len < 200 or theme_len > 4000:
        missing.append("theme")
    if str(data["audience"] or "").strip() not in ("male", "female"):
        missing.append("audience")
    genre = str(data["genre"] or "").strip()
    subgenre = str(data["subgenre"] or "").strip()
    if genre not in NOVEL_GENRES:
        missing.append("genre")
    elif subgenre and subgenre not in NOVEL_GENRES[genre]:
        missing.append("subgenre")
    try:
        tc = int(data["target_chapters"])
        if tc < 1 or tc > int(getattr(settings, "NOVEL_MAX_CHAPTERS", 10000) or 10000):
            missing.append("target_chapters")
    except (TypeError, ValueError):
        missing.append("target_chapters")
    try:
        wpc = int(data["words_per_chapter"])
        if wpc < 300 or wpc > int(getattr(settings, "NOVEL_MAX_WORDS_PER_CHAPTER", 100000) or 100000):
            missing.append("words_per_chapter")
    except (TypeError, ValueError):
        missing.append("words_per_chapter")
    return data, missing


async def _ensure_season_text(drama_id: str, owner_user_id: int | None) -> dict | None:
    """一键创建后自动接上全季文本编排（幂等 resume；不重复建项目/任务）。

    失败只 warning：创建本身不能因为编排提交失败而回滚。
    """
    from ..services.drama.season_text import submit_season_text

    try:
        res = await submit_season_text(drama_id, owner_user_id, mode="resume")
        logger.info(
            "[inspiration] 已提交全季文本编排 drama=%s task=%s reused=%s status=%s",
            drama_id[:8], str(res.get("task_id") or "")[:8],
            res.get("reused"), res.get("status"),
        )
        return res
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "[inspiration] 全季文本编排提交失败（不影响创建）drama=%s: %s: %s",
            drama_id[:8], type(e).__name__, e,
        )
        return None


@router.post("/{item_id}/create")
async def create_project(item_id: int, req: CreateReq, user: User = Depends(get_current_user)):
    """灵感 → 项目。

    W272：闸门在**任何创建写入之前**判定；人工 high 直接 409（force 无效）；
    闸门通过后的写入包在单事务里，中途失败回滚并返回 PROJECT_CREATE_FAILED。
    """
    factory = get_session_factory()
    async with factory() as s:
        item = await _get_item_checked(s, item_id, user, writable=True)
        if item.status not in ("new", "adopted"):
            raise HTTPException(409, "该灵感已淘汰或已被替代，不能再创建项目")
        if item.created_project_id and item.created_project_type != req.target_type:
            # 一条灵感只能创建一个项目：避免覆盖已有的 created_project_* 指针
            raise HTTPException(
                409,
                f"该灵感已创建{'小说项目' if item.created_project_type == 'novel' else '漫剧草稿'}，"
                "不能重复创建另一类型",
            )

        # W258：force 必须带理由（空/空白/超长 → 422），在跑闸门之前校验
        force_reason = _validated_force_reason(req) if req.force else ""
        # W250 B5：只对「真正新建」跑外部闸门；已有同类型项目走幂等回既有项目，
        # 不对存量 adopted 再收一次费。重复/blocked/unknown 在此硬拒；review 需显式 force。
        originality_check = None
        if not item.created_project_id and settings.ORIGINALITY_GATE_ENABLED:
            originality_check = await _run_originality_gate(
                s, item, scope="project",
                allow_review=req.force, override_reason=force_reason,
            )

        # W295：机器判 passed 不再独立放行——必须 force + 理由（人工确认一次）。
        # blocked/review/unknown 已在上面的闸门里 409，force 也越不过；这里只管 passed。
        needs_confirm = originality_mod.machine_pass_confirm_required(
            originality_check, getattr(item, "originality_status", ""),
            enabled=settings.ORIGINALITY_CONFIRM_MACHINE_PASSED,
        )
        if needs_confirm and not (req.force and force_reason):
            raise HTTPException(409, detail={
                "detail": "机器未发现重合，但按产品口径仍需人工确认一次才能建项目",
                "code": "ITEM_ORIGINALITY_CONFIRM_REQUIRED",
                "item_id": item_id,
                "originality_status": str(getattr(originality_check, "status", "passed")),
                "risk_level": str(getattr(originality_check, "risk_level", "low")),
                "check_id": int(getattr(originality_check, "id", 0) or 0) or None,
                "needs_human_confirm": True,
            })

        if req.target_type == "novel":
            payload = _json_obj(item.novel_payload_json)
            data, missing = _novel_fields_and_errors(payload, req.overrides or {})
            if missing:
                return JSONResponse(
                    status_code=422,
                    content={"detail": "字段缺失或不合法，请补全后创建", "missing_fields": missing},
                )
            # 幂等：已创建过小说
            if item.created_project_type == "novel" and item.created_project_id:
                return {
                    "project_type": "novel",
                    "project_id": item.created_project_id,
                    "redirect": f"#/novel/{item.created_project_id}",
                }
            key = f"inspiration:{item.id}:novel"
            existing = await find_by_idempotency_key(s, key)
            if existing is not None:
                item.status = "adopted"
                item.created_project_type = "novel"
                item.created_project_id = existing.job_id
                await s.commit()
                return {
                    "project_type": "novel",
                    "project_id": existing.job_id,
                    "redirect": f"#/novel/{existing.job_id}",
                }
            try:
                job = create_job_row(
                    s,
                    user_id=item.owner_user_id,
                    theme=str(data["theme"]),
                    notes=str(data["notes"]),
                    genre=str(data["genre"]),
                    subgenre=str(data["subgenre"]),
                    audience=str(data["audience"]),
                    target_chapters=int(data["target_chapters"]),
                    words_per_chapter=int(data["words_per_chapter"]),
                    mode="collab",
                    goal="audiobook",
                    title=item.title,
                    idempotency_key=key,
                    # W405：起名槽位规格随建项目复制到小说（旧灵感 NULL → 小说跳过起名）
                    name_slots_json=getattr(item, "name_slots_json", None),
                )
                item.status = "adopted"
                item.created_project_type = "novel"
                item.created_project_id = job.job_id
                await s.commit()
            except Exception as e:  # noqa: BLE001
                # W272：建项目后半段失败不得留下半截行（item 状态 / created_project_*）
                await s.rollback()
                # item 已随 rollback 过期，不要再读 item.* 属性（会触发同步 IO）
                logger.exception("[inspiration] 灵感建小说项目失败 item=%s", item_id)
                raise HTTPException(500, detail={
                    "detail": "创建项目失败，未写入任何数据（可重试）",
                    "code": "PROJECT_CREATE_FAILED",
                }) from e
            overrode, override_check_id = _review_override(originality_check, req.force)
            if overrode:
                logger.warning(
                    "[originality] originality_force_override project_id=%s check_id=%s "
                    "reason=%s target=novel",
                    job.job_id, override_check_id, force_reason,
                )
            if needs_confirm:
                # W295：机器 passed 的人工确认留痕（basis 明确，便于审计口径）
                logger.warning(
                    "[originality] originality_force_override project_id=%s check_id=%s "
                    "reason=%s target=novel basis=machine_passed",
                    job.job_id, int(getattr(originality_check, "id", 0) or 0) or None,
                    force_reason,
                )
            return {
                "project_type": "novel",
                "project_id": job.job_id,
                "redirect": f"#/novel/{job.job_id}",
            }

        # drama
        payload = _json_obj(item.drama_payload_json)
        if item.created_project_type == "drama" and item.created_project_id:
            # W118：幂等分支必须回既有项目的真实参数（历史横屏项目是 16:9 / 240），
            # 不能返回创建常量，否则前端会用响应值展示错误画幅。
            existing_project = await s.get(DramaProject, item.created_project_id)
            body = {
                "project_type": "drama",
                "project_id": item.created_project_id,
                "redirect": f"#/drama/{item.created_project_id}",
                "creation_notes": [
                    "该灵感已创建过项目，展示的是既有项目的真实参数",
                    "如需新的画幅/时长，请到项目设置里修改或另建项目",
                ],
            }
            if existing_project is not None:
                body.update({
                    "aspect_ratio": existing_project.aspect_ratio,
                    "duration_target_sec": existing_project.duration_target_sec,
                    "style": existing_project.style,
                    "episodes_target": existing_project.episodes_target,
                })
            # 幂等命中：仍然 resume 一次编排；若已完成则只返回既有任务，不重复工作
            await _ensure_season_text(
                item.created_project_id, item.owner_user_id or user.id,
            )
            return body
        # W118：overrides（「补全后创建」弹窗里填的时长/集数/风格）必须并入，
        # 并与灵感推断值一起过同一套产品规则（画幅固定 9:16、时长 clamp 到 30–120）。
        fields = _drama_creation_fields(payload, req.overrides or {})
        try:
            project, _existed = await create_drama_project(
                s,
                owner_user_id=item.owner_user_id,
                title=item.title,
                logline=item.logline,
                audience=item.audience,
                genre_major=item.genre_major,
                genre_minor=item.genre_minor,
                theme=item.theme,
                hook=item.hook,
                protagonist_json=item.protagonist_json,
                style=fields["style"],
                episodes_target=fields["episodes_target"],
                duration_target_sec=fields["duration_target_sec"],
                aspect_ratio=fields["aspect_ratio"],
                source_inspiration_id=item.id,
            )
            item.status = "adopted"
            item.created_project_type = "drama"
            item.created_project_id = project.id
            overrode, override_check_id = _review_override(originality_check, req.force)
            if overrode:
                # W258：人工放行留痕到项目（不新增列）：risk=review + 当时的 check id
                project.originality_risk = "review"
                if override_check_id is not None:
                    project.originality_check_id = override_check_id
            elif needs_confirm:
                # W295：机器 passed + 人工确认放行 → risk 记 passed（与「已人工确认」一致，
                # 不把 review 硬套到 passed 证据上；paid 入口 ensure_project_originality 只拦 high）
                project.originality_risk = "passed"
                check_id = int(getattr(originality_check, "id", 0) or 0) or None
                if check_id is not None:
                    project.originality_check_id = check_id
            await s.commit()
        except Exception as e:  # noqa: BLE001
            # W272：闸门通过后建项目中途失败 → 回滚，不留「adopted 但没项目」的中间态
            await s.rollback()
            # item 已随 rollback 过期，不要再读 item.* 属性（会触发同步 IO）
            logger.exception("[inspiration] 灵感建漫剧项目失败 item=%s", item_id)
            raise HTTPException(500, detail={
                "detail": "创建项目失败，未写入任何数据（可重试）",
                "code": "PROJECT_CREATE_FAILED",
            }) from e
        if overrode:
            logger.warning(
                "[originality] originality_force_override project_id=%s check_id=%s "
                "reason=%s target=drama",
                project.id, override_check_id, force_reason,
            )
        elif needs_confirm:
            logger.warning(
                "[originality] originality_force_override project_id=%s check_id=%s "
                "reason=%s target=drama basis=machine_passed",
                project.id, int(getattr(originality_check, "id", 0) or 0) or None,
                force_reason,
            )
        # 接上 current-state.md 指出的断点：创建成功后自动按 resume 幂等提交 season_text
        await _ensure_season_text(project.id, item.owner_user_id or user.id)
        return {
            "project_type": "drama",
            "project_id": project.id,
            "redirect": f"#/drama/{project.id}",
            "creation_notes": DRAMA_CREATION_NOTES,
            "aspect_ratio": project.aspect_ratio,
            "duration_target_sec": project.duration_target_sec,
            "style": project.style,
            "episodes_target": project.episodes_target,
        }


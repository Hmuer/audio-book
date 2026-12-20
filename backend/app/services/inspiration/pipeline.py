"""编排：采集 → 去重 → 打分 → 聚类选题 → 提炼 → 入库。

Run 状态机 + 熔断 + 模块级锁。同一时刻全局只允许一个运行（自动/手动/重试共用）。

失败处理：任何阶段抛错 → run 置 failed，写错误与日志尾，不留半成品；
连续失败达到阈值 → 熔断，禁止自动运行与手动运行，需人工重置。

运行状态全部写入 `inspiration_runs`（不依赖内存），重启可由
`recover_stale_runs()` 恢复；进程内只有「当前运行 id」这一个内存标记，
用于「同一时刻全局只允许一个运行」的互斥。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ...ai.base import BaseLLMProvider
from ...ai.factory import get_llm
from ...core.config import _parse_providers_config, get_active, settings
from ...db.models import (
    AppSetting,
    InspirationItem,
    InspirationItemSource,
    InspirationRun,
    InspirationSource,
)
from ...db.session import get_session_factory
from . import auto_originality
from . import backoff as backoff_mod
from . import cells_target
from . import collect as collect_mod
from . import dedupe as dedupe_mod
from . import distill as distill_mod
from . import matrix as matrix_mod
from . import profile as profile_mod
from . import score as score_mod
from . import tagging as tagging_mod
from .constants import target_today
from .dedupe import find_cross_day_duplicate
from .types import InspirationError

logger = logging.getLogger(__name__)

MAX_LOG_LINES = 200
STALE_MINUTES = 30
#: Prompt 版本：prompts.py 模板变更时递增，写入灵感详情「生成信息」
PROMPT_VERSION = "inspire-v2"
CIRCUIT_RESET_KEY = "inspiration_circuit_reset_at"

# 「同一时刻全局只允许一个运行」的模块级锁：调度器与手动触发共用。
_lock = asyncio.Lock()
_current_run_id: str | None = None


def is_running() -> bool:
    return _current_run_id is not None


def current_run_id() -> str | None:
    return _current_run_id


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _new_run_id() -> str:
    return f"run_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def active_llm_model() -> str:
    """本次运行使用的模型名，写入 inspiration_runs.llm_model 供详情页展示。

    - INSPIRATION_LLM_MODEL 显式配置时优先用它（可覆盖激活模型）；
    - 否则读真实激活指针 get_active("llm")（PROVIDERS_CONFIG.active），
      返回「provider label / model_id」格式（如 "Magpie / group/book"）；
    - 无激活时返回空串。

    注意：不能读 settings.ACTIVE_LLM_MODEL —— 那是历史迁移遗留的扁平字段，
    与 PROVIDERS_CONFIG 的真实激活状态不同步（会误显示 MiniMax-M3）。
    """
    explicit = (settings.INSPIRATION_LLM_MODEL or "").strip()
    if explicit:
        return explicit
    # 真实激活指针：只认 PROVIDERS_CONFIG.active.llm。get_active() 在 active 缺失时
    # 会回退到废弃的扁平字段 ACTIVE_LLM_PROVIDER/ACTIVE_LLM_MODEL，不能用于判定有无激活。
    cfg = _parse_providers_config()
    active = cfg.get("active", {}).get("llm") or {}
    pid = str(active.get("provider_id") or "").strip()
    mid = str(active.get("model_id") or "").strip()
    if not pid and not mid:
        return ""
    _pid, _mid, prov = get_active("llm")
    label = ""
    if prov is not None:
        label = str(prov.get("label") or prov.get("id") or pid or "")
    else:
        label = pid
    if label and mid:
        return f"{label} / {mid}"
    return mid or label


def _llm_kwargs() -> dict[str, Any]:
    """只有显式配置了 INSPIRATION_LLM_MODEL 才向 provider 传 model。"""
    model = (settings.INSPIRATION_LLM_MODEL or "").strip()
    return {"model": model} if model else {}


# ---------------------------------------------------------------------------
# 运行进度写入（阶段耗时在此累计）
# ---------------------------------------------------------------------------

class _Progress:
    """一次运行的进度写入器：切换阶段时结算上一阶段耗时。"""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.stage: str | None = None
        self._stage_t0: float | None = None
        self.timings: dict[str, dict[str, int]] = {}

    def _close_stage(self) -> None:
        if self.stage is not None and self._stage_t0 is not None:
            elapsed = int((time.monotonic() - self._stage_t0) * 1000)
            self.timings[self.stage] = {"elapsed_ms": elapsed}
        self._stage_t0 = None

    async def set(
        self, stage: str | None = None, *, progress: int | None = None,
        log: str | None = None, **fields: Any,
    ) -> None:
        if stage is not None and stage != self.stage:
            self._close_stage()
            self.stage = stage
            if stage not in ("done", "failed"):
                self._stage_t0 = time.monotonic()
        payload: dict[str, Any] = dict(fields)
        if stage is not None:
            payload["stage"] = stage
        if progress is not None:
            payload["progress"] = max(0, min(100, int(progress)))
        factory = get_session_factory()
        async with factory() as s:
            run = await s.get(InspirationRun, self.run_id)
            if run is None:
                return
            for k, v in payload.items():
                setattr(run, k, v)
            if log:
                lines = (run.log_tail or "").splitlines()
                lines.append(log)
                run.log_tail = "\n".join(lines[-MAX_LOG_LINES:])
            if self.timings:
                run.stage_timings_json = json.dumps(self.timings, ensure_ascii=False)
            await s.commit()

    async def finish(self, *, status: str, message: str, **fields: Any) -> None:
        self._close_stage()
        await self.set(
            stage="done" if status == "success" else "failed",
            log=message, status=status, **fields,
        )


# ---------------------------------------------------------------------------
# 熔断
# ---------------------------------------------------------------------------

async def _reset_at(session) -> datetime | None:
    row = await session.get(AppSetting, CIRCUIT_RESET_KEY)
    if row is None:
        return None
    try:
        return datetime.fromisoformat(json.loads(row.value))
    except (TypeError, ValueError):
        return None


async def consecutive_failures() -> int:
    """自最近一次成功（或人工重置）以来的连续失败次数。"""
    factory = get_session_factory()
    async with factory() as s:
        reset = await _reset_at(s)
        rows = (
            await s.execute(
                select(InspirationRun.status, InspirationRun.created_at)
                .order_by(InspirationRun.created_at.desc(), InspirationRun.id.desc())
                .limit(500)
            )
        ).all()
        n = 0
        for status, created_at in rows:
            if reset is not None and created_at is not None and created_at <= reset:
                break
            if status == "failed":
                n += 1
            elif status == "success":
                break
            # running 不计入连续失败，继续往前数
        return n


async def circuit_open() -> bool:
    threshold = max(1, int(settings.INSPIRATION_CIRCUIT_FAILURES))
    return await consecutive_failures() >= threshold


async def reset_circuit() -> None:
    """人工重置熔断：写入重置时间戳，之后只统计该时间之后的失败。"""
    now = _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        stmt = sqlite_insert(AppSetting).values(
            key=CIRCUIT_RESET_KEY, value=json.dumps(now.isoformat()), updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at},
        )
        await s.execute(stmt)
        await s.commit()
    logger.info("[inspiration] 熔断已重置")


# ---------------------------------------------------------------------------
# 告警
# ---------------------------------------------------------------------------

async def _post_alert(url: str, message: str) -> None:
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(url, json={
                "msgtype": "text",
                "text": {"content": message},
                "message": message,
            })
        logger.info("[inspiration] 告警已推送")
    except Exception as e:  # noqa: BLE001
        logger.warning("[inspiration] 告警推送失败: %s: %s", type(e).__name__, e)


def _notify_alert(message: str) -> None:
    url = (settings.INSPIRATION_ALERT_WEBHOOK or settings.DAILY_ALERT_WEBHOOK or "").strip()
    if not url:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("[inspiration] 无事件循环，跳过告警：%s", message)
        return
    loop.create_task(_post_alert(url, message))


# ---------------------------------------------------------------------------
# 启动 / 重试 / 恢复
# ---------------------------------------------------------------------------

async def start_run(
    trigger: str,
    *,
    owner_user_id: int | None,
    run_date: date | None = None,
    genre_pref: str = "",
    regenerate_from_item_id: int | None = None,
    regenerate_reason: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """启动一次运行（手动/自动/补跑）。已运行/熔断/禁用时抛 InspirationError。

    `force=True`（手动触发/重试）会绕过「来源退避」，强制重试处于退避期的来源；
    自动/补跑用默认值 False，退避期的来源直接跳过，不再打扰源站。

    幂等兜底：同一 run_date 已有 auto/auto_catchup 记录时，唯一索引
    ux_inspiration_runs_auto_date 会让插入抛 IntegrityError → 回滚并跳过，
    视为「当天已尝试」。
    """
    if not settings.INSPIRATION_ENABLED:
        raise InspirationError("灵感功能未启用（INSPIRATION_ENABLED=false）")
    global _current_run_id
    async with _lock:
        if _current_run_id is not None:
            raise InspirationError("已有生成任务在运行中，请稍候")
        if await circuit_open():
            raise InspirationError(
                f"连续 {max(1, int(settings.INSPIRATION_CIRCUIT_FAILURES))} 次生成失败，"
                "已自动熔断；请点「重置熔断」后再试"
            )
        run_id = _new_run_id()
        run_date = run_date or date.fromisoformat(target_today())
        now = _utcnow()
        factory = get_session_factory()
        async with factory() as s:
            s.add(InspirationRun(
                id=run_id,
                owner_user_id=owner_user_id,
                run_date=run_date,
                trigger=trigger,
                status="running",
                stage="collect",
                progress=5,
                started_at=now,
                created_at=now,
                log_tail="",
                regenerate_from_item_id=regenerate_from_item_id,
                regenerate_reason=(str(regenerate_reason or "").strip()[:512] or None),
                llm_model=active_llm_model() or None,
            ))
            try:
                await s.commit()
            except IntegrityError:
                # 并发插入撞唯一索引：回滚并视为当天已尝试
                await s.rollback()
                logger.info("[inspiration] %s 当天已有自动运行记录，跳过（run_date=%s）", trigger, run_date)
                raise InspirationError("当天已存在自动运行记录，跳过")
        _current_run_id = run_id
        asyncio.create_task(_run_guarded(run_id, owner_user_id, genre_pref, force=force))
        logger.info(
            "[inspiration] 运行已启动 run_id=%s trigger=%s run_date=%s force=%s",
            run_id, trigger, run_date, force,
        )
        return {"run_id": run_id, "started_at": now.isoformat()}


async def retry_run(run_id: str, *, owner_user_id: int | None) -> dict[str, Any]:
    """原地重跑（仅 failed）：复用 run_id 与 trigger，重置状态与阶段，不新增记录。"""
    if not settings.INSPIRATION_ENABLED:
        raise InspirationError("灵感功能未启用（INSPIRATION_ENABLED=false）")
    global _current_run_id
    async with _lock:
        if _current_run_id is not None:
            raise InspirationError("已有生成任务在运行中，请稍候")
        factory = get_session_factory()
        async with factory() as s:
            run = await s.get(InspirationRun, run_id)
            if run is None:
                raise InspirationError("运行记录不存在")
            if run.status != "failed":
                raise InspirationError("仅失败的运行可重试")
            run.status = "running"
            run.stage = "collect"
            run.progress = 0
            run.finished_at = None
            run.error = None
            run.started_at = _utcnow()  # 保留并更新为本次开始时间
            run.stage_timings_json = "{}"
            run.llm_model = active_llm_model() or None
            trigger = run.trigger
            owner = run.owner_user_id if run.owner_user_id is not None else owner_user_id
            genre_pref = ""
            await s.commit()
        _current_run_id = run_id
        asyncio.create_task(_run_guarded(run_id, owner, genre_pref, force=True))
        logger.info("[inspiration] 失败运行原地重跑 run_id=%s trigger=%s", run_id, trigger)
        return {"run_id": run_id, "started_at": _utcnow().isoformat()}


async def recover_stale_runs(*, startup: bool = True) -> int:
    """把残留的 status=running 运行标记为 failed，允许重试。

    - 启动时调用（`startup=True`，main.py lifespan）：新进程里不可能还有上次的
      任务在跑，所有 running 行都是孤儿，全部置 failed；
    - 运行期调用（`startup=False`）：只处理超过 STALE_MINUTES 未更新的运行。
    """
    factory = get_session_factory()
    threshold = _utcnow() - timedelta(minutes=STALE_MINUTES)
    now = _utcnow()
    changed = 0
    async with factory() as s:
        rows = (await s.execute(
            select(InspirationRun).where(InspirationRun.status == "running")
        )).scalars().all()
        for r in rows:
            if r.id == _current_run_id:
                continue  # 本进程正在跑
            if not startup and r.started_at is not None and r.started_at >= threshold:
                continue
            r.status = "failed"
            r.stage = "failed"
            r.finished_at = now
            r.error = "上次生成未完成（服务重启/进程退出），请重试"
            lines = (r.log_tail or "").splitlines()
            lines.append("[recover] 检测到未完成的运行，已置为 failed")
            r.log_tail = "\n".join(lines[-MAX_LOG_LINES:])
            changed += 1
        if changed:
            await s.commit()
    if changed:
        logger.info("[inspiration] 已将 %d 个残留 running 运行标记为 failed", changed)
    return changed


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------

async def _run_guarded(
    run_id: str, owner_user_id: int | None, genre_pref: str, *, force: bool = False,
) -> None:
    global _current_run_id
    progress = _Progress(run_id)
    try:
        await run_pipeline(
            run_id, owner_user_id, genre_pref=genre_pref, progress=progress, force=force,
        )
    except InspirationError as e:
        logger.warning("[inspiration] 生成失败 run_id=%s：%s", run_id, e)
        await _mark_failed(run_id, str(e), progress=progress)
    except Exception as e:  # noqa: BLE001
        logger.exception("[inspiration] 生成异常 run_id=%s", run_id)
        await _mark_failed(run_id, f"{type(e).__name__}: {e}", progress=progress)
    finally:
        _current_run_id = None


async def _mark_failed(run_id: str, message: str, *, progress: _Progress) -> None:
    await progress.finish(status="failed", message=f"[failed] {message}", error=message[:2000],
                          progress=0, finished_at=_utcnow())
    failures = await consecutive_failures()
    threshold = max(1, int(settings.INSPIRATION_CIRCUIT_FAILURES))
    circuit = failures >= threshold
    _notify_alert(
        f"[灵感] 生成失败（连续第 {failures} 次）\n"
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        f"错误：{message}\n"
        f"状态：{'已熔断，需人工重置' if circuit else '可重试'}"
    )


def _json_obj(raw: str | None) -> Any:
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


async def _load_sources() -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(InspirationSource).where(InspirationSource.enabled.is_(True))
            .order_by(InspirationSource.id)
        )).scalars().all()
        return [
            {
                "id": r.id, "name": r.name, "source_type": r.source_type,
                "url": r.url, "weight": r.weight,
                "config_json": r.config_json or "{}",
                "headers_json": r.headers_json or "{}",
                "enabled": bool(r.enabled),
            }
            for r in rows
        ]


async def update_source_status(statuses: dict[int, dict[str, Any]]) -> None:
    """单来源成功/失败回写 last_fetch_at / last_status / last_error。

    流水线与手动「测试抓取」共用：手测结果必须和自动运行一样落到来源行上，
    否则来源列表展示与真实抓取结果不一致（W139）。本函数只写这三个字段，
    不碰退避状态（手测不得放大退避）。
    """
    if not statuses:
        return
    now = _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        for source_id, st in statuses.items():
            row = await s.get(InspirationSource, source_id)
            if row is None:
                continue
            row.last_fetch_at = now
            row.last_status = "ok" if st.get("ok") else "error"
            row.last_error = (st.get("error") or "")[:512] or None
            # 成功清空为 ''；失败写真实类型（timeout / no_tool_call / provider_quota …），
            # 拿不到类型时落 "other"，否则页面会回退成上一次自动失败的类型（W145）。
            # 手测与自动采集共用本函数，两条路径的观测口径一致。
            row.last_error_kind = (
                "" if st.get("ok")
                else (str(st.get("kind") or "").strip()[:32] or "other")
            )
        await s.commit()


async def _topic_dedupe_keys() -> set[str]:
    """近 INSPIRATION_DEDUPE_DAYS 天已有灵感的 dedupe_key（主题去重用）。"""
    days = max(1, int(settings.INSPIRATION_DEDUPE_DAYS))
    cutoff = _utcnow() - timedelta(days=days)
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(InspirationItem.dedupe_key).where(InspirationItem.created_at >= cutoff)
        )).scalars().all()
        return set(rows)


async def _recent_context() -> tuple[list[dict[str, Any]], dict[str, int], dict[int, int]]:
    """近 7 天条目：用于跨天去重、题材配额、单源占比配额（W248 C1/C4/C5）。

    返回 (条目列表（时间升序）, 各题材条数, 各来源贡献条数)。
    """
    days = dedupe_mod.CROSS_DAY_DAYS
    cutoff = _utcnow() - timedelta(days=days)
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(
                InspirationItem.id, InspirationItem.title, InspirationItem.logline,
                InspirationItem.theme, InspirationItem.protagonist_json,
                InspirationItem.genre_major, InspirationItem.genre_minor,
            ).where(InspirationItem.created_at >= cutoff)
            .order_by(InspirationItem.created_at.asc(), InspirationItem.id.asc())
        )).all()
        items = [
            {
                "id": r[0], "title": r[1], "logline": r[2], "theme": r[3],
                "protagonist_json": r[4], "genre_major": r[5], "genre_minor": r[6],
            }
            for r in rows
        ]
        genre_counts: dict[str, int] = {}
        for it in items:
            key = str(it.get("genre_major") or "")
            genre_counts[key] = genre_counts.get(key, 0) + 1
        src_rows = (await s.execute(
            select(InspirationItemSource.source_id, func.count())
            .join(InspirationItem, InspirationItem.id == InspirationItemSource.item_id)
            .where(InspirationItem.created_at >= cutoff)
            .group_by(InspirationItemSource.source_id)
        )).all()
        source_counts = {int(sid): int(n) for sid, n in src_rows if sid is not None}
    return items, genre_counts, source_counts


async def _filter_backoff(
    sources: list[dict[str, Any]], *, force: bool,
) -> tuple[list[dict[str, Any]], str, int]:
    """按来源退避状态过滤本轮要抓的来源（失败降频，见 inspiration/backoff.py）。

    返回 (要抓的来源, 运行日志行, 被跳过/强制的来源数)。

    - `force=False`（自动/补跑）：退避期内的来源直接跳过，不发起请求；
      全部来源都在退避期时直接抛 InspirationError（不再空打源站）；
    - `force=True`（手动「立即生成」/「重新生成」/「重试」）：全抓，日志写明「强制重试」。
    """
    available, blocked = await backoff_mod.split_by_backoff(sources)
    if not blocked:
        return (sources if force else available), "", 0
    detail = "，".join(
        f"{src.get('name')}（连续失败 {st.get('failures')} 次，下次可抓 {st.get('next_at')}）"
        for src, st in blocked
    )
    if force:
        logger.info("[inspiration] 手动触发，强制重试退避中的来源：%s", detail)
        return sources, f"[collect] 手动强制重试：绕过 {len(blocked)} 个退避中的来源：{detail}", len(blocked)
    for src, st in blocked:
        logger.info(
            "[inspiration] 退避跳过来源 %s（连续失败 %s 次，%s，下次可抓 %s）",
            src.get("name"), st.get("failures"), st.get("kind"), st.get("next_at"),
        )
    if not available:
        earliest = min(str(st.get("next_at") or "") for _, st in blocked)
        raise InspirationError(
            f"所有启用来源都处于退避中（连续失败过多，最早 {earliest} 可再抓），"
            "本轮已跳过抓取；可在来源列表点「测试抓取」确认站点状态后手动重试"
        )
    return available, f"[collect] 退避跳过 {len(blocked)} 个来源：{detail}", len(blocked)


def _source_quotas(
    sources: list[dict[str, Any]], source_counts: dict[int, int], *,
    target: int, cap_ratio: float = 0.4,
) -> dict[int, int]:
    """单源单轮配额（W248 C1）：ceil(目标/启用源数)，近 7 天占比 ≥40% 的源再压低。

    等额配额本身已保证「单源 ≤1/启用源数」；40% 上限用于拉平历史集中度，
    当启用源 ≥3 时等额配额（≤33%）自动满足 40%，此处只在源数更少或历史
    极端倾斜时生效。
    """
    n = max(1, len(sources))
    base = max(1, -(-int(target) // n))
    cap = max(1, int(int(target) * cap_ratio))
    total = sum(max(0, int(v)) for v in source_counts.values())
    quotas: dict[int, int] = {}
    for src in sources:
        sid = int(src.get("id") or 0)
        quota = base
        if total >= 5:
            share = source_counts.get(sid, 0) / total
            if share >= cap_ratio:
                quota = min(base, cap)
        quotas[sid] = max(1, quota)
    return quotas


def _distill_to_row(distilled: Any) -> dict[str, Any]:
    """提炼结果 → 跨天去重可比的 dict（只做比较，不落库）。"""
    return {
        "title": distilled.title,
        "logline": distilled.logline,
        "theme": distilled.theme,
        "protagonist_json": distilled.protagonist_json,
        "genre_major": distilled.genre_major,
        "genre_minor": distilled.genre_minor,
    }


async def run_pipeline(
    run_id: str, owner_user_id: int | None, *, genre_pref: str = "",
    progress: _Progress | None = None, force: bool = False,
) -> int:
    """同步执行一次运行（后台任务与测试都直接调它）。返回第一条灵感条目 id。

    W248 流水线：采集（配额 + query 矩阵 + 榜单轮转）→ 去重 → 标签分类
    → 需求格聚合 → 逐格打分 → 选题（题材/引擎/跨天去重）→ 多条目入库。
    `force=True` 绕过来源退避（手动触发），默认 False 遵循退避。
    """
    factory = get_session_factory()
    async with factory() as s:
        run = await s.get(InspirationRun, run_id)
        if run is None:
            raise InspirationError("运行记录不存在")
        run_date = run.run_date
        regenerate_from_item_id = run.regenerate_from_item_id
        regenerate_reason = str(getattr(run, "regenerate_reason", "") or "").strip()
        if regenerate_from_item_id is not None:
            old = await s.get(InspirationItem, regenerate_from_item_id)
            if old is not None and old.status == "adopted" and not regenerate_reason:
                raise InspirationError(
                    "重新生成 adopted 条目必须显式 force=True 并填写原因"
                )

    llm: BaseLLMProvider = get_llm()
    progress = progress if progress is not None else _Progress(run_id)
    items_per_run = (
        1 if regenerate_from_item_id is not None
        else max(1, min(3, int(settings.INSPIRATION_ITEMS_PER_RUN or 1)))
    )
    target_signals = max(1, int(settings.INSPIRATION_TARGET_SIGNALS or 60))

    # 近 7 天上下文：跨天去重 / 题材配额 / 单源占比（只读，采集前取）
    recent_items, genre_counts, source_counts = await _recent_context()
    if regenerate_from_item_id is not None:
        # 重新生成要替换旧条目：旧条目不能把自己的内容判成「跨天重复」
        recent_items = [it for it in recent_items if it.get("id") != regenerate_from_item_id]

    # 1. collect（5–30）
    await progress.set("collect", progress=5, log="[collect] 开始采集")
    sources = await _load_sources()
    sources, backoff_log, backoff_count = await _filter_backoff(sources, force=force)
    if backoff_log:
        await progress.set("collect", log=backoff_log)
    quotas = _source_quotas(sources, source_counts, target=target_signals)

    # query 矩阵（W248 C3）：每轮 3 条，按日期轮转渠道/题材/时间窗，7 天不重复。
    plan = matrix_mod.plan_queries(run_date, count=3)
    api_sources = [s for s in sources if str(s.get("source_type")) == "api"]
    # 3 条 query 只发给前 3 个 api 源（每个 1 条）；其余 api 源显式置空 = 本轮跳过，
    # 避免每个源再回退 config.query 把搜索次数放大到「源数 × 默认词」。
    api_queries: dict[int, list[str]] = {}
    if api_sources:
        if len(api_sources) >= len(plan):
            for i, src in enumerate(api_sources):
                sid = int(src.get("id") or 0)
                api_queries[sid] = [plan[i].query] if i < len(plan) else []
        else:
            for i, q in enumerate(plan):
                src = api_sources[i % len(api_sources)]
                sid = int(src.get("id") or 0)
                api_queries.setdefault(sid, []).append(q.query)
    # W327：run 元信息只塞现有 `query_plan_json`（不改 schema）；`queries` 键保持原样，
    # 追加 target_source / target_cells 供「本轮是格子驱动还是退回画像路径」可观测。
    plan_meta: dict[str, Any] = {
        "date": run_date.isoformat(),
        "queries": [q.to_dict() for q in plan],
        "target_source": None,
        "target_cells": [],
    }
    await progress.set(
        "collect", query_plan_json=json.dumps(plan_meta, ensure_ascii=False),
        log="[collect] query 矩阵：" + "；".join(q.query for q in plan),
    )

    statuses: dict[int, dict[str, Any]] = {}
    signals, errors = await collect_mod.collect_sources(
        sources, statuses=statuses, max_signals=target_signals,
        api_queries=api_queries, source_quotas=quotas, run_date=run_date,
    )
    await update_source_status(statuses)
    try:
        await backoff_mod.record(statuses)
    except Exception as e:  # noqa: BLE001 - 退避状态写失败不能拖垮整轮生成
        logger.warning("[inspiration] 来源退避状态写入失败（不影响本轮）: %s: %s",
                       type(e).__name__, e)
    for err in errors:
        logger.warning("[inspiration] 来源失败 %s: %s", err.get("source"), err.get("error"))
    skipped_note = (
        f"，退避跳过 {backoff_count} 个来源" if backoff_count and not force else ""
    )
    quota_note = "，".join(f"{sid}:{q}" for sid, q in sorted(quotas.items()))
    await progress.set(
        "collect", progress=30, signals_fetched=len(signals),
        log=(
            f"[collect] {len(signals)} 条候选（配额 {quota_note}），"
            f"失败源 {len(errors)}" + skipped_note
        ),
    )

    # 2. dedupe（30–45）
    await progress.set("dedupe", progress=30, log="[dedupe] URL/标题去重")
    signals = dedupe_mod.dedupe_signals(signals)
    await progress.set(
        "dedupe", progress=45, signals_after_dedupe=len(signals),
        log=f"[dedupe] 去重后 {len(signals)} 条",
    )
    if not signals:
        # 不设来源/条数门槛：单来源、少量信号都能继续；0 条才无法提炼
        raise InspirationError("本次没有采集到任何信号，请检查来源是否可用")
    existing_keys = await _topic_dedupe_keys()

    # 2.5 选格（W327）：先看需求地图哪个格是空槽，再顺着空槽造选题。
    # 有候选 → 生成侧只接收格子信号（不调 tagging/score，完全不读榜单条目内容）；
    # 无候选 → 退回现有画像路径，并在 run 记录标 target_source="fallback"。
    target_plan = await cells_target.select_target_cells(
        days=cells_target.TARGET_DAYS,
        limit=max(cells_target.DEFAULT_LIMIT, items_per_run * 2 + 2),
    )
    targets = [
        cells_target.TargetCell.from_candidate(c) for c in target_plan["candidates"]
    ]
    plan_meta["target_source"] = "cells" if targets else "fallback"
    plan_meta["target_cells"] = [
        cells_target.TargetCell.from_candidate(c).to_json()
        for c in target_plan["candidates"]
    ]
    await progress.set(
        "tagging", progress=45, query_plan_json=json.dumps(plan_meta, ensure_ascii=False),
        log=(
            "[target] 选格命中 " + "、".join(t.cell_id for t in targets)
            + f"（共 {len(targets)} 个空槽，target_source=cells）"
            if targets else
            f"[target] 选格无候选（{target_plan.get('fallback_reason')}），"
            "退回榜单画像路径（target_source=fallback）"
        ),
    )
    if targets:
        await progress.set(
            "score", progress=75,
            log="[score] 跳过：格子驱动路径不使用榜单画像打分（目标格来自需求地图）",
        )
        accepted, entries, last_error = await _distill_targets(
            targets, llm, items_per_run=items_per_run, genre_pref=genre_pref,
            recent_items=recent_items, existing_keys=existing_keys,
        )
        if not accepted:
            raise InspirationError(
                f"本轮 {len(entries)} 个目标格全部提炼失败或与近 "
                f"{dedupe_mod.CROSS_DAY_DAYS} 天重复"
                + (f"：{last_error}" if last_error else "")
            )
        return await _finish(
            run_id, owner_user_id, run_date, entries, accepted,
            cells_count=len(targets), scored=None,
            regenerate_from_item_id=regenerate_from_item_id,
            progress=progress, run_id_label="cells",
        )

    # 3. tagging（45–55）：唯一读标题/简介的 LLM 调用，输出必须落在封闭词表
    await progress.set("tagging", progress=45, log="[tagging] 爽点标签批分类")
    tags_by_sid = await tagging_mod.classify_tags(signals, llm, **_llm_kwargs())
    for sig in signals:
        meta = dict(sig.meta_json or {})
        meta["tags"] = list(tags_by_sid.get(sig.sid, []))
        sig.meta_json = meta
    tagged = sum(1 for v in tags_by_sid.values() if v)
    await progress.set(
        "tagging", progress=55,
        log=f"[tagging] {tagged}/{len(signals)} 条信号拿到标签",
    )

    # 4. cells（55–65）：信号 → 需求格（题材×爽点×受众×渠道）
    cells = profile_mod.build_cells(signals)
    if not cells:
        raise InspirationError("本次没有可聚合的需求格，请检查采集结果")
    ranked_cells = sorted(
        cells,
        key=lambda c: (c.count >= 2, c.count, c.avg_heat_percentile, c.votes_sum),
        reverse=True,
    )
    score_input = ranked_cells[:40]
    await progress.set(
        "score", progress=55,
        log=f"[cells] {len(signals)} 条信号聚成 {len(cells)} 格，送评前 {len(score_input)} 格",
    )

    # 5. score（65–75）：逐格打分（没有标题可打）
    scored = await score_mod.score_cells(score_input, llm, **_llm_kwargs())
    await progress.set(
        "score", progress=75, log=f"[score] 完成 {len(scored)} 格打分",
    )

    # 6. distill（75–90）
    await progress.set("distill", progress=75, log="[distill] 选题 + 提炼")
    exclude_genres = {g for g, n in genre_counts.items() if n >= 2 and g}
    candidates = score_mod.select_cells(
        scored, count=max(8, items_per_run * 3), exclude_genres=exclude_genres,
    )
    if not candidates:
        raise InspirationError(
            f"所有需求格对应题材近 {dedupe_mod.CROSS_DAY_DAYS} 天已有 ≥2 条，"
            "本轮全部降为备选；请调整来源或稍后重试"
        )
    if exclude_genres:
        await progress.set(
            "distill", log=(
                f"[distill] 近 7 天 ≥2 条的题材降备选：{'、'.join(sorted(exclude_genres))}"
            ),
        )

    recent_rows = list(recent_items)
    accepted: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for candidate in candidates[:6]:
        cell = candidate.cell
        try:
            distilled = await distill_mod.distill(
                cell, llm, genre_pref=genre_pref, **_llm_kwargs(),
            )
        except InspirationError as e:
            last_error = e
            logger.warning("[inspiration] 需求格 %s 提炼失败：%s", cell.cell_id, e)
            continue

        row = _distill_to_row(distilled)
        row["_local_index"] = len(accepted)
        match = find_cross_day_duplicate(row, recent_rows + accepted)
        dkey = dedupe_mod.topic_dedupe_key(distilled.genre_major, distilled.theme)
        if match is not None or dkey in existing_keys:
            pointer: tuple[str, int] | None = None
            if match is not None:
                if "_local_index" in match:
                    pointer = ("local", int(match["_local_index"]))
                else:
                    pointer = ("db", int(match["id"]))
            entries.append({
                # W250 D：重复合并只用 duplicate_of_id，不再把 status 改成 superseded
                # （superseded 只表示「被重新生成覆盖」）。
                "distilled": distilled, "cell": cell, "status": "new",
                "duplicate_of": pointer,
            })
            logger.info(
                "[inspiration] 跨天重复，落 duplicate_of（指向 %s）：%s",
                pointer, distilled.title,
            )
            continue

        accepted.append(row)
        entries.append({
            "distilled": distilled, "cell": cell, "status": "new",
            "duplicate_of": None,
        })
        existing_keys.add(dkey)
        if len(accepted) >= items_per_run:
            break

    if not accepted:
        raise InspirationError(
            f"本轮提炼的 {len(entries)} 条全部与近 "
            f"{dedupe_mod.CROSS_DAY_DAYS} 天重复"
            + (f"：{last_error}" if last_error else "")
        )

    return await _finish(
        run_id, owner_user_id, run_date, entries, accepted,
        cells_count=len(candidates), scored=scored,
        regenerate_from_item_id=regenerate_from_item_id,
        progress=progress, run_id_label="signals",
    )


async def _distill_targets(
    targets: list[cells_target.TargetCell],
    llm: BaseLLMProvider,
    *,
    items_per_run: int,
    genre_pref: str,
    recent_items: list[dict[str, Any]],
    existing_keys: set[str],
    max_attempts: int = 6,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Exception | None]:
    """格子驱动路径：逐目标空槽提炼（跨天去重口径与画像路径一致）。"""
    accepted: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for target in targets[:max_attempts]:
        try:
            distilled = await distill_mod.distill(
                target, llm, genre_pref=genre_pref,
                target_block=cells_target.render_target_block(target),
                **_llm_kwargs(),
            )
        except InspirationError as e:
            last_error = e
            logger.warning("[inspiration] 目标格 %s 提炼失败：%s", target.cell_id, e)
            continue

        row = _distill_to_row(distilled)
        row["_local_index"] = len(accepted)
        match = find_cross_day_duplicate(row, recent_items + accepted)
        dkey = dedupe_mod.topic_dedupe_key(distilled.genre_major, distilled.theme)
        if match is not None or dkey in existing_keys:
            pointer: tuple[str, int] | None = None
            if match is not None:
                if "_local_index" in match:
                    pointer = ("local", int(match["_local_index"]))
                else:
                    pointer = ("db", int(match["id"]))
            entries.append({
                "distilled": distilled, "cell": target, "status": "new",
                "duplicate_of": pointer,
            })
            continue

        accepted.append(row)
        entries.append({
            "distilled": distilled, "cell": target, "status": "new",
            "duplicate_of": None,
        })
        existing_keys.add(dkey)
        if len(accepted) >= items_per_run:
            break
    return accepted, entries, last_error


async def _finish(
    run_id: str, owner_user_id: int | None, run_date: date,
    entries: list[dict[str, Any]], accepted: list[dict[str, Any]],
    *,
    cells_count: int,
    scored: Any,
    regenerate_from_item_id: int | None,
    progress: _Progress,
    run_id_label: str,
) -> int:
    """两条生成路径共用收尾：distill 收尾日志 → 单事务入库 → 完成 → 原创检查。"""
    await progress.set(
        "distill", progress=90,
        log=(
            f"[distill] 可见 {len(accepted)} 条（候选 {cells_count} 格，"
            f"重复 {len(entries) - len(accepted)} 条，路径 {run_id_label}）"
        ),
    )

    # 7. persist（90–100）：单事务多条目
    await progress.set("persist", progress=90, log="[persist] 单事务入库")
    item_id = await _persist_items(
        run_id, owner_user_id, run_date, entries,
        scored=scored, regenerate_from_item_id=regenerate_from_item_id,
    )
    await progress.finish(
        status="success",
        message=f"[done] 完成 item_id={item_id}（可见 {len(accepted)} 条）",
        item_id=item_id, finished_at=_utcnow(), error=None, progress=100,
    )
    # W283：finalize 之后把本轮新条目交给后台原创检查（只 create_task，不 await）。
    # 检索很贵（约 100 秒/条）且失败会写 unknown，绝不能让生成 run 等它。
    auto_originality.schedule_run(run_id)
    logger.info(
        "[inspiration] 运行成功 run_id=%s item_id=%s items=%s path=%s",
        run_id, item_id, len(entries), run_id_label,
    )
    return item_id


def _drama_payload_json(distilled: Any) -> dict:
    """漫剧 payload + W79 推断审计（附加键，创建侧只读固定键，不受影响）。

    正常条目只多 `inference_notes`（详情页能看到「为什么是这个集数/风格」）；
    尺度未推断时再多 `inference_missing` / `inference_missing_fields` 供前端提示。
    """
    payload = dict(getattr(distilled, "drama_payload", None) or {})
    notes = str(getattr(distilled, "inference_notes", "") or "").strip()
    if notes:
        payload["inference_notes"] = notes
    if getattr(distilled, "inference_missing", False):
        payload["inference_missing"] = True
        payload["inference_missing_fields"] = list(
            getattr(distilled, "inference_missing_fields", None) or []
        )
    return payload


def _build_item(
    run_id: str, owner_user_id: int | None, run_date: date,
    distilled: Any, cell: profile_mod.DemandCell,
    *,
    status: str = "new",
    duplicate_of_id: int | None = None,
    regenerate_from_item_id: int | None = None,
    score_reason: str = "",
    now: datetime,
) -> InspirationItem:
    """一条灵感条目（未 flush，id 由调用方 flush 后取）。"""
    scores = distilled.scores or {}
    heat = int(scores.get("heat") or 0)
    competition = int(scores.get("competition") or 0)
    gap = int(scores.get("gap") or 0)
    feasibility = int(scores.get("feasibility") or 0)
    total = score_mod.total_score(heat, gap, competition, feasibility)
    return InspirationItem(
        owner_user_id=owner_user_id,
        run_id=run_id,
        item_date=run_date,
        title=(distilled.title or "")[:256],
        logline=(distilled.logline or "")[:512],
        recommended_type=distilled.recommended_type,
        audience=distilled.audience,
        audience_detail=(distilled.audience_detail or "")[:256] or None,
        # W327：格子驱动路径的 TargetCell.genre_major 可能为空（题材撞不到题库），
        # 此时用模型输出兜底；画像路径的 DemandCell.genre_major 恒非空，行为不变。
        genre_major=(
            (distilled.genre_major or "") if cell is None
            else (cell.genre_major or distilled.genre_major or "")
        )[:64],
        genre_minor=(distilled.genre_minor or "")[:64],
        theme=(distilled.theme or "")[:2048],
        hook=(distilled.hook or "")[:1024],
        protagonist_json=json.dumps(distilled.protagonist_json or {}, ensure_ascii=False),
        rhythm=(distilled.rhythm or "")[:512] or None,
        platform_advice=(distilled.platform_advice or "")[:512] or None,
        monetization_advice=(distilled.monetization_advice or "")[:512] or None,
        scale_json=json.dumps(distilled.scale_json or {}, ensure_ascii=False),
        novel_payload_json=json.dumps(distilled.novel_payload or {}, ensure_ascii=False),
        drama_payload_json=json.dumps(_drama_payload_json(distilled), ensure_ascii=False),
        payload_version=1,
        score_heat=heat,
        score_competition=competition,
        score_gap=gap,
        score_feasibility=feasibility,
        score_total=total,
        score_reason=score_reason[:2000] or None,
        status=status,
        duplicate_of_id=duplicate_of_id,
        regenerated_from_id=regenerate_from_item_id,
        demand_cell_id=getattr(cell, "cell_id", "") or getattr(distilled, "demand_cell_id", "") or None,
        dedupe_key=dedupe_mod.topic_dedupe_key(distilled.genre_major, distilled.theme),
        # W398：新生成必须带 name_slots（无具名实体为 []，字段必须在；旧行为 NULL 不回填）
        name_slots_json=json.dumps(
            list(getattr(distilled, "name_slots", None) or []), ensure_ascii=False,
        ),
        created_at=now,
        updated_at=now,
    )


async def _persist_items(
    run_id: str,
    owner_user_id: int | None,
    run_date: date,
    entries: list[dict[str, Any]],
    *,
    scored: dict[str, Any] | None = None,
    regenerate_from_item_id: int | None = None,
) -> int:
    """单事务写入多条 item + sources；重复条目后写并指向最早条目。

    `entries` 每项：{distilled, cell, status, duplicate_of}。`duplicate_of` 为
    ("local", idx)（本轮可见条目下标）或 ("db", id)（近 7 天已有条目）。
    返回第一条**可见**条目 id（没有可见条目时取第一条）。
    """
    now = _utcnow()
    # run_pipeline 传 list[ScoredCell]，旧兼容入口传 dict[cell_id, ScoredCell]
    scored_map: dict[str, Any] = {}
    if isinstance(scored, dict):
        scored_map = scored
    elif scored:
        scored_map = {
            getattr(getattr(sc, "cell", None), "cell_id", ""): sc
            for sc in scored
        }
    factory = get_session_factory()
    async with factory() as s:
        visible_ids: list[int] = []
        for entry in [e for e in entries if not e.get("duplicate_of")]:
            d = entry["distilled"]
            cell = entry["cell"]
            sc = scored_map.get(getattr(cell, "cell_id", ""))
            item = _build_item(
                run_id, owner_user_id, run_date, d, cell,
                status=str(entry.get("status") or "new"),
                regenerate_from_item_id=regenerate_from_item_id,
                score_reason=(sc.reason if sc is not None else ""),
                now=now,
            )
            s.add(item)
            await s.flush()
            visible_ids.append(item.id)
            for idx, sig in enumerate(list(cell.signals)[:20]):
                s.add(InspirationItemSource(
                    item_id=item.id, owner_user_id=owner_user_id,
                    source_id=sig.source_id, title=sig.title[:512], url=sig.url[:1024],
                    published_at=(sig.published.replace(tzinfo=None) if sig.published else None),
                    fetched_at=(sig.fetched_at.replace(tzinfo=None) if sig.fetched_at else now),
                    excerpt=(sig.excerpt or "")[:300], credibility=sig.credibility,
                    sort_order=idx,
                ))
        for entry in [e for e in entries if e.get("duplicate_of")]:
            d = entry["distilled"]
            cell = entry["cell"]
            pointer = entry.get("duplicate_of")
            duplicate_of_id: int | None = None
            if isinstance(pointer, tuple) and pointer[0] == "local":
                idx = pointer[1]
                duplicate_of_id = visible_ids[idx] if idx < len(visible_ids) else None
            elif isinstance(pointer, tuple) and pointer[0] == "db":
                duplicate_of_id = pointer[1]
            elif isinstance(pointer, int):
                duplicate_of_id = pointer
            sc = scored_map.get(getattr(cell, "cell_id", ""))
            item = _build_item(
                run_id, owner_user_id, run_date, d, cell,
                status="new", duplicate_of_id=duplicate_of_id,
                score_reason=(sc.reason if sc is not None else ""),
                now=now,
            )
            s.add(item)
            await s.flush()
            for idx, sig in enumerate(list(cell.signals)[:20]):
                s.add(InspirationItemSource(
                    item_id=item.id, owner_user_id=owner_user_id,
                    source_id=sig.source_id, title=sig.title[:512], url=sig.url[:1024],
                    published_at=(sig.published.replace(tzinfo=None) if sig.published else None),
                    fetched_at=(sig.fetched_at.replace(tzinfo=None) if sig.fetched_at else now),
                    excerpt=(sig.excerpt or "")[:300], credibility=sig.credibility,
                    sort_order=idx,
                ))
        if entries and regenerate_from_item_id is not None:
            old = await s.get(InspirationItem, regenerate_from_item_id)
            run = await s.get(InspirationRun, run_id)
            reason = str(getattr(run, "regenerate_reason", "") or "").strip() if run else ""
            # W250 D4：只有显式 force + 原因才覆盖旧条；管道内再兜一道，
            # 防止绕过 API 的脚本把 adopted 静默改成 superseded。
            if old is not None and old.status in ("new", "adopted") and reason:
                old.status = "superseded"
                old.updated_at = now
        run = await s.get(InspirationRun, run_id)
        if run is not None:
            run.item_id = visible_ids[0] if visible_ids else None
        await s.commit()
    return visible_ids[0] if visible_ids else 0


async def _persist(
    run_id: str,
    owner_user_id: int | None,
    run_date: date,
    distilled: Any,
    cluster: Any,
    scored: dict[str, Any],
    *,
    regenerate_from_item_id: int | None = None,
) -> int:
    """单条入库的兼容包装（测试/旧调用）；新流程用 `_persist_items`。

    `cluster` 可以是 `TopicCluster`（旧）或 `DemandCell`（新），取 `.signals`。
    """
    cell = cluster
    score_reason = ""
    sc = scored.get(getattr(cell, "cell_id", ""))
    if sc is not None:
        score_reason = getattr(sc, "reason", "") or ""
    return await _persist_items(
        run_id, owner_user_id, run_date,
        [{"distilled": distilled, "cell": cell, "status": "new", "duplicate_of": None}],
        scored=scored,
        regenerate_from_item_id=regenerate_from_item_id,
    )

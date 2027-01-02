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
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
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
from . import diversity
from . import distill as distill_mod
from . import matrix as matrix_mod
from . import profile as profile_mod
from . import quality as quality_mod
from . import score as score_mod
from . import tagging as tagging_mod
from .constants import target_today
from .dedupe import find_cross_day_duplicate
from .types import InspirationError, InspirationNoNewTopics

logger = logging.getLogger(__name__)

MAX_LOG_LINES = 200
STALE_MINUTES = 30
#: Prompt 版本：prompts.py 模板变更时递增，写入灵感详情「生成信息」
PROMPT_VERSION = "inspire-v4"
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

#: W444：运行状态 → 收尾阶段名。`skipped`（今日无新增）单独一个阶段，
#: 页面显示「无新增」而不是「失败」，避免把「今天没有值得出的选题」当故障。
_STAGE_FOR_STATUS: dict[str, str] = {
    "success": "done",
    "failed": "failed",
    "skipped": "skipped",
}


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
            if stage not in ("done", "failed", "skipped"):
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
            stage=_STAGE_FOR_STATUS.get(status, "failed"),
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
    except InspirationNoNewTopics as e:
        logger.info("[inspiration] 今日无新增选题 run_id=%s：%s", run_id, e)
        await _mark_skipped(run_id, str(e), progress=progress)
    except InspirationError as e:
        logger.warning("[inspiration] 生成失败 run_id=%s：%s", run_id, e)
        await _mark_failed(run_id, str(e), progress=progress)
    except Exception as e:  # noqa: BLE001
        logger.exception("[inspiration] 生成异常 run_id=%s", run_id)
        await _mark_failed(run_id, f"{type(e).__name__}: {e}", progress=progress)
    finally:
        _current_run_id = None


async def _mark_skipped(run_id: str, message: str, *, progress: _Progress) -> None:
    """W444：当日无新增选题（不是故障）。

    与 `_mark_failed` 的区别全在这三件事上：**不发告警、不计连续失败、不触发熔断**。
    运行记成 `status=skipped` / `stage=skipped` / progress=100，页面显示「无新增」，
    缘由写进 `error` 与日志尾部，接口与详情都能看出「今天没有值得出的新选题」。
    """
    text = (message or "").strip() or "今日候选全部被冷却/去重/母题拒收"
    await progress.finish(
        status="skipped",
        message=f"[skipped] 今日无新增选题：{text}",
        error=text[:2000],
        progress=100,
        finished_at=_utcnow(),
    )
    logger.info("[inspiration] 本轮无新增选题（不计失败、不告警）run_id=%s", run_id)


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
                # W441：母题指纹与清冷/配额要看受众、目标格与收尾线索
                InspirationItem.audience, InspirationItem.demand_cell_id,
                InspirationItem.hook, InspirationItem.rhythm,
                InspirationItem.novel_payload_json,
            ).where(InspirationItem.created_at >= cutoff)
            .order_by(InspirationItem.created_at.asc(), InspirationItem.id.asc())
        )).all()
        items = [
            {
                "id": r[0], "title": r[1], "logline": r[2], "theme": r[3],
                "protagonist_json": r[4], "genre_major": r[5], "genre_minor": r[6],
                "audience": r[7], "demand_cell_id": r[8], "hook": r[9],
                "rhythm": r[10], "novel_payload_json": r[11],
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
        # W441：母题指纹要用到钩子/节奏/小说主题正文（收尾走向在正文末段）
        "hook": distilled.hook,
        "rhythm": distilled.rhythm,
        "novel_payload": distilled.novel_payload,
        "audience": distilled.audience,
    }


# ---------------------------------------------------------------------------
# W441：反重复闸门（既有三通道 + 同轮多样性 + 母题指纹/语义闸门）
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class _CardVerdict:
    """一条候选卡过闸结果。kind ∈ ok / duplicate / motif / genre / audience。"""

    kind: str
    note: str = ""
    pointer: tuple[str, int] | None = None


def _card_genre(distilled: Any, cell: Any) -> str:
    """本条落库后的 genre_major（与 `_build_item` 口径一致，避免两处口径漂移）。"""
    cell_genre = str(getattr(cell, "genre_major", "") or "")
    return (cell_genre or str(getattr(distilled, "genre_major", "") or "")).strip()


def _duplicate_pointer(match: Any) -> tuple[str, int] | None:
    """跨天命中的指针：本轮可见条目用 local 下标，库内条目用 db id。"""
    if not isinstance(match, dict):
        return None
    if "_local_index" in match:
        return ("local", int(match["_local_index"]))
    return ("db", int(match.get("id") or 0))


def _rewrite_hint(verdict: _CardVerdict) -> str:
    return (
        f"上一版与近 7 天已用过的灵感撞同一母题：{verdict.note}。"
        "请**整体换掉**撞车的维度：主角职业 / 能力来源 / 反派结构 / 核心冲突 / 结局走向"
        "这 5 项里至少换掉 2 项，且换完必须与上方清单每一条都不同；"
        "不要只改人名、题材词或形容词，故事骨架（谁在查什么、被谁压、怎么收场）必须换掉。"
        "仍然满足目标格/画像的题材与受众要求，其余已合格的内容保持不变。"
    )


#: W456：同一目标格第 2+ 个前提的「起手角度」池（按哈希确定性轮转，可复现）。
#: 不是放宽闸门，而是换一个完全不同的故事骨架重试，避免同一格第一版被拒后整轮空手。
PREMISE_ANGLES: tuple[str, ...] = (
    "把破局手段落在一件**可指认的实物**上（票据/钥匙/账页/残件），主角靠它翻盘",
    "把压力落在一个**具体倒计时**上（限期/开庭/关门/烧窑前），超时即永久失效",
    "把主角身份写成**反差**：当下处境里的身份与真正擅长的技能相反，靠专业破局",
    "把对手写成**规则制定者**：真正要绕开的是制度/规矩/手续本身，不是某个坏人",
    "把关键关系写成**反转**：唯一能帮主角的人是此前公开对立的一方",
    "把代价写成**可量化的失去**：每推进一次就永久失去一样具体的东西（名额/资格/人）",
    "把开场写成**结果倒置**：先给出已经发生的失败或翻车，再倒推主角怎么走到这里",
    "把证据链写成**多方互证**：两个彼此不信任的人各自握一半真相，主角必须让双方对上",
)


def _premise_variant_block(
    *, cell_id: str, attempt: int, item_date: str = "",
    rejected: list[str] | None = None,
) -> str:
    """W456：同一目标格第 2+ 次提炼的追加段落（换故事骨架，不改质量标准）。

    起手角度由 `(目标格, 第几次, 日期)` 的哈希取下标 → 同一轮重试可复现，不会每次
    随机抽到同一个角度；`rejected` 是本格本轮已被拒的标题，明写进 prompt 让模型避开。
    """
    seed = f"{cell_id}|{int(attempt)}|{item_date}"
    digest = hashlib.blake2b(seed.encode("utf-8"), digest_size=4).digest()
    angle = PREMISE_ANGLES[int.from_bytes(digest, "big") % len(PREMISE_ANGLES)]
    prior = "、".join(
        f"《{t.split('（', 1)[0].strip()}》" for t in (rejected or []) if str(t).strip()
    )
    return (
        f"## 本格第 {int(attempt)} 个前提（必须换一个故事，不是改措辞）\n"
        + (f"本轮这个目标格的上一版已被拒：{prior}。\n" if prior else "")
        + "硬性要求：\n"
        "1. 主角处境、破局方式、反派结构、结局走向这 4 项里至少换掉 3 项；"
        "不要复用上一版的人物关系、冲突结构与收场方式；\n"
        "2. 只改人名、题材词、形容词不算换前提；\n"
        f"3. 本次指定起手角度：{angle}。角度是骨架的一部分，不要只把它写进一句话；\n"
        "4. 目标格、题材族约束、占位符契约、story_arc 与全部质量规范仍然照旧满足。"
    )


def _target_cool_reason(
    cell: Any, profile: diversity.RecentProfile,
) -> str:
    """W456：目标格的冷却理由（族口径优先，族不可知时退回旧的单题材口径）。

    选格阶段已按同一口径筛过一遍；这里是第二道守卫（尤其重新生成/候选被豁免时），
    必须与 `cells_target.genre_quota()` 的判断一致，否则「选格放行、这里又判冷」会
    变成新一轮白跑。
    """
    genre_major = str(getattr(cell, "genre_major", "") or "")
    genre_name = str(getattr(cell, "genre_name", "") or "")
    allowed, cooled = profile.genre_quota(
        genre_major=genre_major, genre_name=genre_name,
    )
    if allowed:
        return profile.cell_reason(str(getattr(cell, "cell_id", "") or ""))
    reason = profile.genre_family_reason(
        genre_major=genre_major, genre_name=genre_name,
    )
    if reason or cooled:
        return reason or profile.cell_reason(str(getattr(cell, "cell_id", "") or ""))
    # 族不可知（格名撞不到任何一级题材）→ 旧口径
    return (
        profile.genre_reason(genre_major or genre_name)
        or profile.cell_reason(str(getattr(cell, "cell_id", "") or ""))
    )


async def _check_card(
    distilled: Any,
    cell: Any,
    *,
    llm: BaseLLMProvider | None,
    gate_llm: bool,
    model: str | None,
    recent_items: list[dict[str, Any]],
    accepted: list[dict[str, Any]],
    existing_keys: set[str],
    profile: diversity.RecentProfile,
    used_genres: set[str],
    used_audiences: set[str],
    items_per_run: int,
    exempt_genre_quota: bool = False,
) -> _CardVerdict:
    """W441 落库前闸门：三通道 → 同轮题材/受众 → 母题指纹 → 语义闸门。

    W442：`exempt_genre_quota=True`（只给「重新生成」用）跳过「近 7 天同题材 ≥2 条」这一条：
    用户主动重抽就是要同类变体；三通道、母题指纹、语义闸门照旧生效，避免重抽出一模一样。
    """
    row = _distill_to_row(distilled)
    genre = _card_genre(distilled, cell)

    # 1) 既有三通道（跨天文本/主题去重）——行为不变
    match = find_cross_day_duplicate(row, list(recent_items) + list(accepted))
    dkey = dedupe_mod.topic_dedupe_key(row["genre_major"], row["theme"])
    if match is not None:
        return _CardVerdict(
            "duplicate", "跨天重复（标题/主题近似）", _duplicate_pointer(match),
        )
    if dkey in existing_keys:
        return _CardVerdict("duplicate", "与近 30 天主题去重键相同", None)

    # 2) 同轮题材唯一 + 全路径 7 天题材配额（W441 第 1、4 条）
    if items_per_run > 1 and genre and genre in used_genres:
        return _CardVerdict("genre", f"同轮已有题材「{genre}」，本轮不重复")
    cooled = profile.genre_reason(genre)
    if cooled and not exempt_genre_quota:
        return _CardVerdict("genre", cooled)
    if cooled:
        logger.info(
            "[inspiration] 重新生成：豁免近 7 天题材配额（%s）：%s",
            cooled, getattr(distilled, "title", ""),
        )

    # 3) 母题指纹（确定性、零成本）
    hits = diversity.find_motif_collisions(row, list(profile.items) + list(accepted))
    if hits:
        return _CardVerdict("motif", diversity.describe_collision(hits))

    # 4) 语义闸门（一次轻量判定；失败即放行）
    if gate_llm and llm is not None:
        recent_for_judge = (list(recent_items) + list(accepted))[-diversity.LLM_JUDGE_MAX_RECENT:]
        same, note = await diversity.llm_same_motif(row, recent_for_judge, llm, model=model)
        if same:
            return _CardVerdict("motif", f"语义判定同一母题：{note or '未给出维度'}")

    # 5) 一轮内受众优先唯一（硬卡会让候选池只剩 1 条，故由调用方决定兜底）
    audience = str(getattr(distilled, "audience", "") or "").strip()
    if items_per_run > 1 and audience and audience in used_audiences:
        return _CardVerdict("audience", f"同轮已有受众「{audience}」，先降为备选")
    return _CardVerdict("ok")


class _QaReject(Exception):
    """W452：QA/内容质量判定这条不可用。

    `broken=True` 表示是调用本身出错（LLM 接口异常/截断），要计入 `qa_error`；
    `broken=False` 表示内容不合格（重写后仍不合格/复检不过），计入 `qa_skipped`。
    两种都**不设 last_error**、不算故障（见 §4.4：全部被 QA 拒 = 今日无新增）。
    """

    def __init__(self, reason: str, *, broken: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.broken = broken


def _now_iso() -> str:
    return _utcnow().replace(microsecond=0).isoformat() + "Z"


async def _apply_qa(
    distilled: Any,
    cell: Any,
    *,
    llm: BaseLLMProvider,
    qa_model: str | None,
    style: diversity.StyleChoice,
    recent_items: list[dict[str, Any]],
) -> tuple[Any, dict[str, Any]]:
    """W452：首审 →（需要时）重写 1 次 → 确定性/结构复检 → 复审 1 次。

    返回 (最终卡, `_qa` 记录)。任一环节判定不可用则抛 `_QaReject`。
    调用上限 3 次（`quality.MAX_QA_CALLS`）：audit + rewrite + reaudit。
    """
    style_block = style.block
    try:
        verdict = await quality_mod.audit_card(
            distilled, style_block=style_block, llm=llm, model=qa_model,
        )
    except Exception as e:  # noqa: BLE001 - QA 是可选增强，失败不能杀掉整轮
        raise _QaReject(
            f"审校调用失败（{type(e).__name__}: {e}）", broken=True,
        ) from e
    if not quality_mod.verdict_needs_fix(verdict):
        return distilled, quality_mod.qa_record(
            verdict=verdict, rewritten=False, model=qa_model,
            style_meta=style.meta, at=_now_iso(),
        )

    logger.info(
        "[inspiration] QA 需重写一次（%s）：%s",
        quality_mod.summarize_verdict(verdict), getattr(distilled, "title", ""),
    )
    try:
        rewritten = await quality_mod.rewrite_card(
            distilled, verdict, style_block=style_block, llm=llm, model=qa_model,
        )
    except Exception as e:  # noqa: BLE001
        raise _QaReject(
            f"重写调用失败（{type(e).__name__}: {e}）", broken=True,
        ) from e

    # 重写后必须复检：任何字段都可能是模型新写的（含数值/占位符/标题）
    try:
        distill_mod.validate_distilled(
            rewritten, cell=cell, recent_items=recent_items,
            style_meta=style.meta,
        )
    except quality_mod.QualityError as e:
        raise _QaReject(f"重写后确定性质量复检未通过：{e}") from e
    except InspirationError as e:
        raise _QaReject(f"重写后结构复检未通过：{e}") from e

    try:
        reaudit = await quality_mod.reaudit_card(
            rewritten, verdict, style_block=style_block, llm=llm, model=qa_model,
        )
    except Exception as e:  # noqa: BLE001
        raise _QaReject(
            f"复审调用失败（{type(e).__name__}: {e}）", broken=True,
        ) from e
    if quality_mod.verdict_needs_fix(reaudit):
        raise _QaReject(
            "重写后复审仍未达标：" + quality_mod.summarize_verdict(reaudit)
        )
    record = quality_mod.qa_record(
        verdict=reaudit, rewritten=True, model=qa_model,
        style_meta=style.meta, at=_now_iso(),
    )
    record["rewrite_for"] = [
        f"[{r.category}]{r.field}"
        for r in list(verdict.must_fix)[:8]
    ]
    return rewritten, record


async def _process_candidate(
    cell: Any,
    *,
    llm: BaseLLMProvider,
    genre_pref: str,
    target_block: str,
    avoid_block: str,
    gate_llm: bool,
    model: str | None,
    recent_items: list[dict[str, Any]],
    accepted: list[dict[str, Any]],
    existing_keys: set[str],
    profile: diversity.RecentProfile,
    used_genres: set[str],
    used_audiences: set[str],
    items_per_run: int,
    exempt_genre_quota: bool = False,
    item_date: date | None = None,
    qa_enabled: bool = True,
    qa_model: str | None = None,
    qa_stats: dict[str, int] | None = None,
    attempt: int = 1,
) -> dict[str, Any]:
    """单个候选格：提炼 → 过闸 →（W452）质量审校 → 复检。

    顺序按 §4.2：W441 闸门先判重复/题材/母题（省掉不必要的 QA 调用），
    闸门通过后才花 QA budget；母题撞车**重写一次**，仍撞则拒收（不落库）。
    """
    stats = qa_stats if qa_stats is not None else {}
    for key in ("qa_audited", "qa_rewritten", "qa_skipped", "qa_error"):
        stats.setdefault(key, 0)

    # W452 §3：每格按日期/格/受众/题材抽本轮口吻与标题形态（母题重写时 bump 换一套）
    audience = str(getattr(cell, "audience", "") or "")
    genre = str(
        getattr(cell, "genre_major", "") or getattr(cell, "genre_name", "") or ""
    )
    style = diversity.build_style_choice(
        recent_items,
        item_date=(item_date.isoformat() if item_date else ""),
        cell_id=str(getattr(cell, "cell_id", "") or ""),
        audience=audience, genre=genre,
        # W456：同一格第 2+ 个前提换一套口吻/标题形态/起手画面（bump 轮转）
        bump=max(0, int(attempt) - 1),
    )
    try:
        distilled = await distill_mod.distill(
            cell, llm, genre_pref=genre_pref, target_block=target_block,
            avoid_block=avoid_block, style_block=style.block,
            recent_items=recent_items, style_meta=style.meta,
            **_llm_kwargs(),
        )
    except quality_mod.QualityError as e:
        # 确定性质量层两次纠正重试后仍不合格：内容问题，不是系统故障
        logger.warning("[inspiration] 内容质量未通过（不计故障）：%s", e)
        return {
            "action": "quality", "distilled": None,
            "verdict": _CardVerdict("quality", str(e)),
            "violations": [
                {"rule": v.rule, "field": v.field, "detail": v.detail}
                for v in e.violations
            ],
        }

    verdict = _CardVerdict("ok")
    for round_no in (1, 2):
        verdict = await _check_card(
            distilled, cell, llm=llm, gate_llm=gate_llm, model=model,
            recent_items=recent_items, accepted=accepted, existing_keys=existing_keys,
            profile=profile, used_genres=used_genres,
            used_audiences=used_audiences, items_per_run=items_per_run,
            exempt_genre_quota=exempt_genre_quota,
        )
        if verdict.kind == "ok":
            break
        if verdict.kind == "duplicate":
            return {
                "action": "duplicate", "distilled": distilled, "verdict": verdict,
                "pointer": verdict.pointer,
            }
        if verdict.kind == "audience":
            return {"action": "defer", "distilled": distilled, "verdict": verdict}
        # genre：题材/配额问题重写也改不掉（目标格与题材是硬约束）→ 直接拒收
        if verdict.kind == "genre" or round_no == 2:
            return {"action": "reject", "distilled": distilled, "verdict": verdict}
        logger.info(
            "[inspiration] 母题撞车，重写一次：%s ← %s", verdict.note,
            getattr(distilled, "title", ""),
        )
        # 母题重写换一套口吻/标题形态（同一格重抽，避免又撞回原句式）
        style = diversity.build_style_choice(
            recent_items,
            item_date=(item_date.isoformat() if item_date else ""),
            cell_id=str(getattr(cell, "cell_id", "") or ""),
            audience=audience, genre=genre,
            bump=max(0, int(attempt) - 1) + round_no,
        )
        try:
            distilled = await distill_mod.distill(
                cell, llm, genre_pref=genre_pref, target_block=target_block,
                avoid_block=avoid_block, avoid_hint=_rewrite_hint(verdict),
                style_block=style.block, recent_items=recent_items,
                style_meta=style.meta, **_llm_kwargs(),
            )
        except quality_mod.QualityError as e:
            logger.warning("[inspiration] 母题重写后内容质量未通过（不计故障）：%s", e)
            return {
                "action": "quality", "distilled": None,
                "verdict": _CardVerdict("quality", str(e)),
            }
    if verdict.kind != "ok":
        return {"action": "reject", "distilled": distilled, "verdict": verdict}

    # W452：闸门通过后才做质量审校（首审必做，重写最多 1 次，复审 1 次）
    qa_record: dict[str, Any] | None = None
    if qa_enabled:
        try:
            distilled, qa_record = await _apply_qa(
                distilled, cell, llm=llm, qa_model=qa_model,
                style=style, recent_items=recent_items,
            )
        except _QaReject as e:
            stats["qa_error" if e.broken else "qa_skipped"] += 1
            logger.warning("[inspiration] QA 拒收（不计故障）：%s（%s）",
                           e.reason, getattr(distilled, "title", ""))
            return {
                "action": "reject",
                "distilled": distilled,
                "verdict": _CardVerdict("qa", e.reason),
                "qa_broken": e.broken,
            }
        stats["qa_audited"] += 1
        if qa_record and qa_record.get("rewritten"):
            stats["qa_rewritten"] += 1
        # 重写后的卡必须重过闸门（母题/重复口径不能被重写绕开）
        if qa_record and qa_record.get("rewritten"):
            again = await _check_card(
                distilled, cell, llm=llm, gate_llm=gate_llm, model=model,
                recent_items=recent_items, accepted=accepted,
                existing_keys=existing_keys, profile=profile,
                used_genres=used_genres, used_audiences=used_audiences,
                items_per_run=items_per_run, exempt_genre_quota=exempt_genre_quota,
            )
            if again.kind != "ok":
                stats["qa_skipped"] += 1
                logger.warning(
                    "[inspiration] QA 重写后复检未通过（%s，不计故障）：%s",
                    again.kind, getattr(distilled, "title", ""),
                )
                return {"action": "reject", "distilled": distilled, "verdict": again}
    return {
        "action": "accept", "distilled": distilled, "verdict": verdict,
        "qa": qa_record,
    }


def _no_new_or_failed(
    *, cells: int, rejected: list[dict[str, Any]], last_error: Exception | None,
    unit: str, attempted: int = 0,
) -> InspirationError:
    """W444：一轮 0 条通过时，把「今天没有新选题」与「机制坏了」分开定级。

    - `last_error is None`（没有任何提炼失败，全是重复/母题/冷却拒收）→
      `InspirationNoNewTopics`：记 `skipped`，不计连续失败、不熔断、不告警；
    - 有提炼失败（LLM 输出被截断/接口错等**系统级**错误）→ `InspirationError`：
      记 `failed`，照旧计数与告警（那是真的需要人看）。

    W458：内容质量拒收（QualityError）现在在 `_process_candidate` 内被归为内容问题，
    不会进 `last_error`；`cells` 是**目标格数**（不是 entries 条数——今天 6 格只
    剩 1 条 QA 拒收的记录，日志却写「1 个目标格」，误导了定位）。
    """
    days = dedupe_mod.CROSS_DAY_DAYS
    tried = f"（实际尝试 {attempted} 个候选）" if attempted and attempted != cells else ""
    detail = ""
    if rejected:
        detail = "；母题同质拒收：" + "、".join(
            f"{r['title'] or r['cell_id']}（{r['reason']}）" for r in rejected[:3]
        )
    if last_error is None:
        return InspirationNoNewTopics(
            f"今日无新增：{cells} 个{unit}{tried}全部被题材冷却、跨天重复、母题同质"
            "、内容质量或 QA 审校拒收（不是系统故障，不计连续失败）"
            + detail
        )
    return InspirationError(
        f"本轮 {cells} 个{unit}{tried}全部提炼失败、与近 {days} 天重复或同一母题"
        f"：{last_error}" + detail
    )


def _qa_summary(qa_stats: dict[str, int] | None) -> str:
    if not qa_stats:
        return "QA 未启用"
    return (
        f"QA 首审 {qa_stats.get('qa_audited', 0)} 条、重写 {qa_stats.get('qa_rewritten', 0)} 条、"
        f"跳过 {qa_stats.get('qa_skipped', 0)} 条、异常 {qa_stats.get('qa_error', 0)} 条"
    )


async def _qa_all_skipped(
    progress: _Progress, qa_stats: dict[str, int] | None, cards: int,
) -> None:
    """W452 §4.4：一轮全部被 QA 跳过 → 发**一次**告警，但 run 状态仍是 skipped。

    QA 是内容增强层，全部跳过只说明「今天的候选都不达标」，不是系统故障；
    因此这里只留一条 warning + 运行日志，不改 run 状态、不计连续失败。
    """
    if not qa_stats:
        return
    skipped = qa_stats.get("qa_skipped", 0) + qa_stats.get("qa_error", 0)
    if skipped <= 0:
        return
    line = (
        f"[qa] 本轮 {cards} 个候选全部被质量审校跳过/异常（{_qa_summary(qa_stats)}）；"
        "按「今日无新增」处理，不计连续失败、不触发熔断"
    )
    logger.warning("[inspiration] %s", line)
    if progress is not None:
        await progress.set("distill", log=line)


def reject_diagnostics_path(run_id: str) -> Path:
    """W458：被拒候选的诊断 JSON 路径（日志目录下，不进 inspiration_items）。"""
    base = Path(str(settings.LOG_FILE or "./data/logs/app.log"))
    return base.parent / "inspiration_rejects" / f"{run_id}.json"


def _write_reject_diagnostics(
    run_id: str | None, diagnostics: list[dict[str, Any]], *,
    accepted: int, cell_total: int | None, items_target: int,
) -> str | None:
    """把本轮被拒/失败候选写成临时 JSON，返回路径（失败只记 warning，不影响运行）。"""
    if not run_id or not diagnostics:
        return None
    path = reject_diagnostics_path(run_id)
    payload = {
        "run_id": run_id,
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat() + "Z",
        "cards_accepted": accepted,
        "cells_target": cell_total,
        "items_target": items_target,
        "attempts": diagnostics,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001 - 诊断写入失败绝不能杀掉运行
        logger.warning("[inspiration] 拒收诊断写入失败（忽略）：%s: %s",
                       type(e).__name__, e)
        return None
    return str(path)


async def _generate_cards(
    cells: list[Any],
    *,
    llm: BaseLLMProvider,
    genre_pref: str = "",
    target_block_for: Any = None,
    avoid_block: str,
    gate_llm: bool,
    model: str | None,
    recent_items: list[dict[str, Any]],
    profile: diversity.RecentProfile,
    existing_keys: set[str],
    items_per_run: int,
    max_attempts: int = 6,
    on_log: Any = None,
    exempt_genre_quota: bool = False,
    item_date: date | None = None,
    qa_enabled: bool = True,
    qa_model: str | None = None,
    qa_stats: dict[str, int] | None = None,
    attempts_per_cell: int = 1,
    run_id: str | None = None,
    cell_total: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], Exception | None]:
    """两条路径共用的逐格提炼循环，返回 (accepted, entries, rejected, last_error)。

    W452：`qa_stats` 由调用方持有，累计本轮 QA 调用/重写/跳过/异常计数
    （跨两次 `_generate_cards` 汇总到 run 日志，不进 last_error）。

    W456：候选池扩容不靠放宽冷却/母题（Chief 明令禁止），而是**需求地图路径的同格
    多前提尝试**：格子的第一张卡被「题材配额/母题撞车」拒收后，换一个起手角度再
    提炼一次（该路径传 `attempts_per_cell=2`，总尝试上限 `max_attempts`）。起手角度
    由 `(目标格, 第几次, 日期)` 哈希确定、可复现；第二次的 prompt 会列出本格本轮已
    被拒的标题并要求换主角处境与破局方式。成本 = 每格最多多 1 次 distill 调用。

    榜单画像路径（`attempts_per_cell=1`）是旧行为：那条路径一格一张卡、按顺序换格，
    候选本来就多（最多 6 格），不需要同格补供。
    """
    accepted: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    # W458：被拒候选的完整卡片与违规字段，写本轮临时 JSON（不落 inspiration_items），
    # 便于事后回放校准；run 的日志尾部只写 title + 违规字段清单。
    diagnostics: list[dict[str, Any]] = []
    deferred: list[tuple[Any, Any]] = []
    used_genres: set[str] = set()
    used_audiences: set[str] = set()
    last_error: Exception | None = None
    stats = qa_stats if qa_stats is not None else {}
    for key in ("qa_audited", "qa_rewritten", "qa_skipped", "qa_error"):
        stats.setdefault(key, 0)

    # W456：本格本轮已被拒的标题/原因 → 下一次尝试必须避开
    rejects_by_cell: dict[str, list[str]] = {}
    cells_tried: set[str] = set()
    attempts_total = 0
    items_target = max(1, int(items_per_run or 1))
    want_per_cell = max(1, int(attempts_per_cell or 1))
    # W456：同格多前提只为**补供**——候选格本身够多（≥ 总尝试上限）时，一格一张卡、
    # 按顺序换格就是原来的行为；只有池子比尝试上限还小（今天只剩 3 个目标格）时才
    # 让同一格换起手角度再提炼一次，避免一撞配额/母题整轮 0 条。
    per_cell = want_per_cell if len(cells) < max_attempts else 1

    async def _log(line: str) -> None:
        if on_log is not None:
            await on_log(line)

    stop_all = False
    for cell in cells[:max_attempts]:
        if stop_all:
            break
        base_block = (
            target_block_for(cell) if callable(target_block_for)
            else (target_block_for or "")
        )
        cell_id = str(getattr(cell, "cell_id", "") or "")
        for attempt in range(1, per_cell + 1):
            # W456：同一格多前提尝试——每次尝试都是一次完整提炼（成本翻倍的地方），
            # 只有「题材配额/母题/内容质量」这类**换前提能救**的拒收才会重试；
            # 跨天重复（duplicate）与受众多样性（defer）直接换下一个格。
            if stop_all or len(accepted) >= items_target or attempts_total >= max_attempts:
                stop_all = stop_all or len(accepted) >= items_target
                break
            block = base_block
            if attempt > 1:
                variant = _premise_variant_block(
                    cell_id=cell_id, attempt=attempt,
                    item_date=(item_date.isoformat() if item_date else ""),
                    rejected=rejects_by_cell.get(cell_id) or [],
                )
                if variant:
                    block = base_block + "\n\n" + variant
                await _log(
                    f"[distill] 第 {attempt} 个前提尝试（目标格 {cell_id}）：换起手角度，"
                    f"已拒 {len(rejects_by_cell.get(cell_id) or [])} 个"
                )
            attempts_total += 1
            cells_tried.add(cell_id)
            try:
                decision = await _process_candidate(
                    cell, llm=llm, genre_pref=genre_pref, target_block=block,
                    avoid_block=avoid_block, gate_llm=gate_llm, model=model,
                    recent_items=recent_items, accepted=accepted,
                    existing_keys=existing_keys, profile=profile,
                    used_genres=used_genres, used_audiences=used_audiences,
                    items_per_run=items_per_run,
                    exempt_genre_quota=exempt_genre_quota,
                    item_date=item_date, qa_enabled=qa_enabled,
                    qa_model=qa_model, qa_stats=stats, attempt=attempt,
                )
            except quality_mod.QualityError as e:
                # W458：内容质量两次纠正仍不过 = 内容拒收（不是故障）。
                # 之前 distill 用 InspirationError 包装，把类型丢了 → 这里收不到，
                # 结果被记成 failed；现在 distill 保留原异常类型。
                reason = f"内容质量未通过（重试 {distill_mod.DISTILL_RETRIES + 1} 次）：{e}"
                rejected.append({
                    "title": "", "cell_id": cell_id, "reason": reason,
                    "violations": [
                        {"rule": v.rule, "field": v.field, "detail": v.detail}
                        for v in e.violations
                    ],
                })
                diagnostics.append({
                    "cell_id": cell_id, "attempt": attempt, "action": "quality",
                    "reason": str(e),
                    "violations": [
                        {"rule": v.rule, "field": v.field, "detail": v.detail}
                        for v in e.violations
                    ],
                })
                if on_log is not None:
                    await _log(
                        f"[diag] 内容质量拒收（不计故障）：{cell_id}，违规字段 "
                        + "、".join(e.violation_fields[:8])
                    )
                rejects_by_cell.setdefault(cell_id, []).append(f"质量违规（{str(e)[:40]}）")
                break
            except Exception as e:  # noqa: BLE001 - LLM/系统级异常才是真故障
                last_error = e
                logger.warning("[inspiration] 目标格 %s 提炼失败：%s: %s",
                               cell_id, type(e).__name__, e)
                rejects_by_cell.setdefault(cell_id, []).append(
                    f"提炼失败（{str(e)[:60]}）"
                )
                diagnostics.append({
                    "cell_id": cell_id, "attempt": attempt, "action": "error",
                    "error": f"{type(e).__name__}: {str(e)[:600]}",
                })
                # 提炼/校验异常（截断、网关错误等）不是前提问题，换前提只会再烧一次
                # 调用 → 直接换下一个格（W456 口径：只有闸门拒收才值得换前提重试）
                break

            action = decision["action"]
            distilled = decision["distilled"]
            if action == "quality":
                # W452：确定性/结构质量两次纠正后仍不过 → 内容问题，不设 last_error
                reason = decision["verdict"].note or "内容质量未通过"
                rejected.append({
                    "title": getattr(distilled, "title", ""),
                    "cell_id": cell_id,
                    "reason": reason,
                    "violations": decision.get("violations") or [],
                })
                diagnostics.append({
                    "cell_id": cell_id, "attempt": attempt, "action": "quality",
                    "title": getattr(distilled, "title", ""),
                    "reason": reason,
                    "violations": decision.get("violations") or [],
                })
                rejects_by_cell.setdefault(cell_id, []).append(
                    str(getattr(distilled, "title", "") or "")
                )
                if on_log is not None:
                    fields = "、".join(
                        str(v.get("field") or "")
                        for v in (decision.get("violations") or [])[:8]
                        if v.get("field")
                    )
                    await _log(
                        f"[qa] 内容质量未通过（不计故障）：{cell_id}"
                        + (f"，违规字段 {fields}" if fields else "")
                    )
                # 内容质量已在 distill 内部做过 2 次纠正仍不过 → 换前提也救不回这一版
                # 的骨架缺陷，且 QA/质量层每次重试都要花预算 → 不重试同格
                break
            if action == "accept":
                row = _distill_to_row(distilled)
                row["_local_index"] = len(accepted)
                row["_qa"] = decision.get("qa")
                accepted.append(row)
                entries.append({
                    "distilled": distilled, "cell": cell, "status": "new",
                    "duplicate_of": None,
                    "qa": decision.get("qa"),
                })
                genre = _card_genre(distilled, cell)
                if genre:
                    used_genres.add(genre)
                audience = str(getattr(distilled, "audience", "") or "").strip()
                if audience:
                    used_audiences.add(audience)
                existing_keys.add(dedupe_mod.topic_dedupe_key(
                    distilled.genre_major, distilled.theme,
                ))
                if len(accepted) >= items_target:
                    stop_all = True
                    break
                continue

            if action == "duplicate":
                entries.append({
                    "distilled": distilled, "cell": cell, "status": "new",
                    "duplicate_of": decision.get("pointer"),
                })
                logger.info("[inspiration] 跨天重复，落 duplicate_of（指向 %s）：%s",
                            decision.get("pointer"), getattr(distilled, "title", ""))
                if on_log is not None:
                    await _log(
                        f"[distill] 跨天重复，落 duplicate_of："
                        f"{getattr(distilled, 'title', '')}"
                    )
                break

            if action == "defer":
                genre = _card_genre(distilled, cell)
                if genre:
                    used_genres.add(genre)  # 预留题材，避免兜底时同轮撞题材
                deferred.append((cell, distilled))
                logger.info("[inspiration] 受众多样性：先降备选（%s）：%s",
                            decision["verdict"].note, getattr(distilled, "title", ""))
                break

            # reject：母题同质/题材配额，**不落库**（与三通道 duplicate_of 的口径不同）
            reason = decision["verdict"].note or "重复"
            rejected.append({
                "title": getattr(distilled, "title", ""),
                "cell_id": cell_id,
                "reason": reason,
            })
            diagnostics.append({
                "cell_id": cell_id, "attempt": attempt,
                "action": "qa" if decision["verdict"].kind == "qa" else "reject",
                "title": getattr(distilled, "title", ""),
                "reason": reason,
                "qa_broken": bool(decision.get("qa_broken")),
                "card": quality_mod.card_view(distilled),
            })
            entries.append({
                "distilled": distilled, "cell": cell, "status": "new",
                "duplicate_of": None, "rejected": True,
            })
            rejects_by_cell.setdefault(cell_id, []).append(
                f"{getattr(distilled, 'title', '')}（{reason[:40]}）"
            )
            logger.info("[inspiration] 拒收（%s）：%s", reason,
                        getattr(distilled, "title", ""))
            if on_log is not None:
                await _log(
                    f"[distill] 拒收：{getattr(distilled, 'title', '')}（{reason}）"
                )
            continue

    # 受众多样性无解：候选池里没有不同受众 → 用备选补齐（日志留痕，不静默）
    for cell, distilled in deferred:
        if len(accepted) >= items_per_run:
            break
        # W452：备选被提上来时也要过质量审校（它此前只过了闸门，没花 QA 预算）
        qa_record: dict[str, Any] | None = None
        if qa_enabled:
            style = diversity.build_style_choice(
                recent_items,
                item_date=(item_date.isoformat() if item_date else ""),
                cell_id=str(getattr(cell, "cell_id", "") or ""),
                audience=str(getattr(cell, "audience", "") or ""),
                genre=str(getattr(cell, "genre_major", "")
                          or getattr(cell, "genre_name", "") or ""),
            )
            try:
                distilled, qa_record = await _apply_qa(
                    distilled, cell, llm=llm, qa_model=qa_model,
                    style=style, recent_items=recent_items,
                )
            except _QaReject as e:
                stats["qa_error" if e.broken else "qa_skipped"] += 1
                logger.warning("[inspiration] 备选 QA 拒收（不计故障）：%s（%s）",
                               e.reason, getattr(distilled, "title", ""))
                continue
            stats["qa_audited"] += 1
            if qa_record and qa_record.get("rewritten"):
                stats["qa_rewritten"] += 1
        row = _distill_to_row(distilled)
        row["_local_index"] = len(accepted)
        row["_qa"] = qa_record
        accepted.append(row)
        entries.append({
            "distilled": distilled, "cell": cell, "status": "new", "duplicate_of": None,
            "qa": qa_record,
        })
        existing_keys.add(dedupe_mod.topic_dedupe_key(
            distilled.genre_major, distilled.theme,
        ))
        await _log(
            f"[distill] 受众无法多样化，按题材优先补齐：{getattr(distilled, 'title', '')}"
        )

    # W458：已取满条数时，本轮没轮到的目标格也要留痕（评估「多个候选都可用」）
    remaining_cells = [
        str(getattr(c, "cell_id", "") or "")
        for c in cells[:max_attempts]
        if str(getattr(c, "cell_id", "") or "") not in cells_tried
    ]
    if remaining_cells:
        diagnostics.append({
            "action": "not_attempted", "cells": remaining_cells,
            "reason": f"本轮已取满 {items_target} 条，剩余目标格未尝试",
        })
        if on_log is not None:
            await _log(
                f"[distill] 已取满 {items_target} 条，剩余 {len(remaining_cells)} 个目标格"
                f"未尝试：{'、'.join(remaining_cells[:6])}"
            )

    diag_path = _write_reject_diagnostics(
        run_id, diagnostics,
        accepted=len(accepted), cell_total=cell_total, items_target=items_target,
    )
    if diag_path:
        logger.info("[inspiration] 被拒/失败候选诊断已写入：%s", diag_path)
        if on_log is not None:
            await _log(
                f"[diag] 本轮被拒/失败候选 {len(diagnostics)} 条已写入 {diag_path}"
            )

    return accepted, entries, rejected, last_error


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
    regen_old: dict[str, Any] | None = None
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
            if old is not None:
                # W442：重新生成要沿用原条目的题材与目标格（豁免冷却后仍同题材重抽）
                regen_old = {
                    "id": old.id,
                    "title": old.title or "",
                    "genre_major": old.genre_major or "",
                    "demand_cell_id": old.demand_cell_id or "",
                    # 被重抽的那条自己占着主题去重键；它要被替换，不该挡住自己的替代品
                    "dedupe_key": old.dedupe_key or "",
                }

    llm: BaseLLMProvider = get_llm()
    progress = progress if progress is not None else _Progress(run_id)
    # W442：重新生成 = 用户主动重抽同题材变体 → 豁免 7 天题材配额与目标格冷却
    regen_exempt = regenerate_from_item_id is not None
    items_per_run = (
        1 if regen_exempt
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
    if regen_old and regen_old.get("dedupe_key"):
        # W442：重抽同一条时，旧条目自己的 30 天主题键不能挡住替代品
        existing_keys.discard(regen_old["dedupe_key"])

    # W441：近 7 天画像——题材/目标格冷却、反重复清单、母题闸门口径都从这里读
    recent_profile = diversity.build_recent_profile(recent_items)
    avoid_block = diversity.render_used_block(recent_profile)
    gate_llm = bool(getattr(settings, "INSPIRATION_MOTIF_LLM_GATE", True))
    gate_model = (settings.INSPIRATION_LLM_MODEL or "").strip() or None
    # W452：质量审校（首审/重写/复审）默认开启；模型默认沿用灵动模型的激活配置
    qa_enabled = bool(getattr(settings, "INSPIRATION_QA_ENABLED", True))
    qa_model = (getattr(settings, "INSPIRATION_QA_MODEL", "") or "").strip() or None
    qa_stats: dict[str, int] = {
        "qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 0, "qa_error": 0,
    }

    async def _distill_log(line: str) -> None:
        await progress.set("distill", log=line)

    # 2.5 选格（W327）：先看需求地图哪个格是空槽，再顺着空槽造选题。
    # 有候选 → 生成侧只接收格子信号（不调 tagging/score，完全不读榜单条目内容）；
    # 无候选 → 退回现有画像路径，并在 run 记录标 target_source="fallback"。
    # W441：选格前传近 7 天条目 → 同一题材达配额 / 同一格已用过的格子直接冷却；
    # 候选不足时逐级放宽「选格条件」（跨形态、放宽新货少/红海），冷却始终有效。
    preferred_cell_id = str((regen_old or {}).get("demand_cell_id") or "") or None
    target_plan = await cells_target.select_target_cells(
        days=cells_target.TARGET_DAYS,
        # W456：候选池要“多取几个备着”——真正提炼的尝试上限是 6 次（每格最多 2 个
        # 前提），候选格至少取 6 个，冷却/放宽口径不变，只是不再要 2 个就到顶。
        limit=min(cells_target.MAX_LIMIT, max(6, items_per_run * 2)),
        recent_items=recent_items,
        exempt_cooling=regen_exempt,
        preferred_cell_id=preferred_cell_id,
        preferred_genre=str((regen_old or {}).get("genre_major") or "") or None,
    )
    targets: list[cells_target.TargetCell] = []
    cooled_targets: list[str] = []
    exempted_targets: list[str] = []
    for cand in target_plan["candidates"]:
        cell = cells_target.TargetCell.from_candidate(cand)
        cool = _target_cool_reason(cell, recent_profile)
        if cool:
            if not regen_exempt:
                cooled_targets.append(f"{cell.cell_id}：{cool}")
                continue
            # W442：重新生成豁免冷却，但仍记进 run 记录供核对
            exempted_targets.append(f"{cell.cell_id}：{cool}")
        targets.append(cell)
    plan_meta["target_source"] = "cells" if targets else "fallback"
    plan_meta["target_cells"] = [
        cells_target.TargetCell.from_candidate(c).to_json()
        for c in target_plan["candidates"]
    ]
    plan_meta["relax_level"] = target_plan.get("relax_level")
    plan_meta["cooled_cells"] = [t.split("：", 1)[0] for t in cooled_targets]
    # W456：族冷却后每个目标格的题材约束（落 run 记录便于核对「为什么只能写这个题材」）
    plan_meta["target_genre_constraints"] = {
        t.cell_id: {
            "allowed": list(t.allowed_genres),
            "cooled": list(t.cooled_genres),
        }
        for t in targets if t.allowed_genres or t.cooled_genres
    }
    if regen_exempt:
        plan_meta["regen_exempt"] = True
        plan_meta["regen_preferred_cell"] = preferred_cell_id or ""
        plan_meta["regen_exempt_cells"] = [
            t.split("：", 1)[0] for t in exempted_targets
        ]
    await progress.set(
        "tagging", progress=45, query_plan_json=json.dumps(plan_meta, ensure_ascii=False),
        log=(
            "[target] 选格命中 " + "、".join(t.cell_id for t in targets)
            + f"（共 {len(targets)} 个空槽，放宽级别 {target_plan.get('relax_level')}，"
            "target_source=cells）"
            + (
                "；题材族约束："
                + "、".join(
                    f"{t.cell_id}→{'/'.join(t.allowed_genres) or '无'}"
                    for t in targets if t.cooled_genres
                )
                if any(t.cooled_genres for t in targets) else ""
            )
            + (f"；冷却 {len(cooled_targets)} 个：{cooled_targets[0]}" if cooled_targets else "")
            + (
                f"；重新生成：豁免 {len(exempted_targets)} 个冷却格"
                f"（沿用{'原目标格 ' + preferred_cell_id if preferred_cell_id else '同题材'}）"
                if regen_exempt else ""
            )
            if targets else
            f"[target] 选格无候选（{target_plan.get('fallback_reason')}），"
            + (f"冷却候选 {len(cooled_targets)} 个：" + "；".join(cooled_targets) + "；"
               if cooled_targets else "")
            + "退回榜单画像路径（target_source=fallback）"
        ),
    )
    if targets:
        await progress.set(
            "score", progress=75,
            log="[score] 跳过：格子驱动路径不使用榜单画像打分（目标格来自需求地图）",
        )
        # W444：此前 distill 紧跟在 score 之后、中间不切阶段，导致首个目标格的
        # 提炼（含 3 次重试与重写）全被算进 score 阶段（12-27 那次 score 记了
        # 1267s / distill 只记 581s，实际是颠倒的）。这里显式切到 distill 再提炼。
        await progress.set(
            "distill", progress=75,
            log="[distill] 选题 + 提炼（格子驱动路径，用时记入 distill 阶段）",
        )
        accepted, entries, rejected, last_error = await _generate_cards(
            list(targets), llm=llm, genre_pref=genre_pref,
            target_block_for=cells_target.render_target_block,
            avoid_block=avoid_block, gate_llm=gate_llm, model=gate_model,
            recent_items=recent_items, profile=recent_profile,
            existing_keys=existing_keys, items_per_run=items_per_run,
            on_log=_distill_log, exempt_genre_quota=regen_exempt,
            item_date=run_date, qa_enabled=qa_enabled, qa_model=qa_model,
            qa_stats=qa_stats, attempts_per_cell=2,
            run_id=run_id, cell_total=len(targets),
        )
        if not accepted:
            await _qa_all_skipped(progress, qa_stats, len(entries))
            raise _no_new_or_failed(
                cells=len(targets), attempted=len(entries),
                rejected=rejected, last_error=last_error, unit="目标格",
            )
        return await _finish(
            run_id, owner_user_id, run_date, entries, accepted,
            cells_count=len(targets), scored=None,
            regenerate_from_item_id=regenerate_from_item_id,
            progress=progress, run_id_label="cells",
            qa_stats=qa_stats,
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
    if regen_exempt:
        # W442：重新生成 = 用户主动重抽同题材变体 → 不把原题材降备选
        exclude_genres = set()
    candidates = score_mod.select_cells(
        scored, count=max(8, items_per_run * 3), exclude_genres=exclude_genres,
    )
    if not candidates:
        # W444：全部题材被冷却/降备选 = 今天没有可出的新题材，不算故障。
        raise InspirationNoNewTopics(
            f"今日无新增：所有需求格对应题材近 {dedupe_mod.CROSS_DAY_DAYS} 天已有 ≥2 条，"
            "本轮候选全部被题材配额冷却（不是抓取或模型故障；如需出稿可调整来源或等到窗口外）"
        )
    if regen_exempt and regen_old is not None and regen_old.get("genre_major"):
        # 原条目的题材放前面：同题材重抽不跑偏到别的题材
        regen_genre = regen_old["genre_major"]
        candidates.sort(key=lambda c: 0 if (
            (getattr(c.cell, "genre_major", "") or getattr(c.cell, "genre_name", ""))
            == regen_genre
        ) else 1)
        plan_meta["regen_exempt"] = True
        plan_meta["regen_preferred_genre"] = regen_genre
    if exclude_genres:
        await progress.set(
            "distill", log=(
                f"[distill] 近 7 天 ≥2 条的题材降备选：{'、'.join(sorted(exclude_genres))}"
            ),
        )
    elif regen_exempt:
        await progress.set(
            "distill", query_plan_json=json.dumps(plan_meta, ensure_ascii=False),
            log="[distill] 重新生成：豁免近 7 天题材配额（沿用原条目题材）",
        )

    # W441：画像路径与格子路径共用同一套闸门（反重复清单 + 母题指纹 + 同轮多样性）
    accepted, entries, rejected, last_error = await _generate_cards(
        [c.cell for c in candidates[:6]], llm=llm, genre_pref=genre_pref,
        target_block_for="", avoid_block=avoid_block, gate_llm=gate_llm,
        model=gate_model, recent_items=recent_items, profile=recent_profile,
        existing_keys=existing_keys, items_per_run=items_per_run,
        on_log=_distill_log, exempt_genre_quota=regen_exempt,
        item_date=run_date, qa_enabled=qa_enabled, qa_model=qa_model,
        qa_stats=qa_stats,
        run_id=run_id, cell_total=len(candidates[:6]),
    )
    if not accepted:
        await _qa_all_skipped(progress, qa_stats, len(entries))
        raise _no_new_or_failed(
            cells=len(candidates[:6]), attempted=len(entries),
            rejected=rejected, last_error=last_error, unit="候选",
        )

    return await _finish(
        run_id, owner_user_id, run_date, entries, accepted,
        cells_count=len(candidates), scored=scored,
        regenerate_from_item_id=regenerate_from_item_id,
        progress=progress, run_id_label="signals",
        qa_stats=qa_stats,
    )


async def _finish(
    run_id: str, owner_user_id: int | None, run_date: date,
    entries: list[dict[str, Any]], accepted: list[dict[str, Any]],
    *,
    cells_count: int,
    scored: Any,
    regenerate_from_item_id: int | None,
    progress: _Progress,
    run_id_label: str,
    qa_stats: dict[str, int] | None = None,
) -> int:
    """两条生成路径共用收尾：distill 收尾日志 → 单事务入库 → 完成 → 原创检查。"""
    motif_rejected = len([e for e in entries if e.get("rejected")])
    await progress.set(
        "distill", progress=90,
        log=(
            f"[distill] 可见 {len(accepted)} 条（候选 {cells_count} 格，"
            f"重复 {len(entries) - len(accepted) - motif_rejected} 条，"
            f"题材/母题/质量拒收 {motif_rejected} 条，路径 {run_id_label}）；"
            f"{_qa_summary(qa_stats)}"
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
        message=(
            f"[done] 完成 item_id={item_id}"
            f"（可见 {len(accepted)} 条；{_qa_summary(qa_stats)}）"
        ),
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


def _trim_payload_keys(
    payload: Any, allowed: tuple[str, ...], *, keep: tuple[str, ...] = (),
    label: str = "payload",
) -> dict:
    """W452 §3：payload 键白名单（只留 `allowed` 与 `keep`），其余丢弃并留一条日志。

    创建侧按固定键读取 payload，模型自造的键既不生效又会污染下游统计，这里统一剔除。
    """
    data = dict(payload) if isinstance(payload, dict) else {}
    allow = set(allowed) | set(keep)
    dropped = [k for k in data if k not in allow]
    if dropped:
        logger.warning("[inspiration] %s 含未知键，已剔除：%s", label, ",".join(dropped))
    return {k: v for k, v in data.items() if k in allow}


def _drama_payload_json(distilled: Any, qa: dict[str, Any] | None = None) -> dict:
    """漫剧 payload + W79 推断审计（附加键，创建侧只读固定键，不受影响）。

    正常条目只多 `inference_notes`（详情页能看到「为什么是这个集数/风格」）；
    尺度未推断时再多 `inference_missing` / `inference_missing_fields` 供前端提示。
    W452：再带 `_qa`（本轮质量审校记录）并做 payload 键白名单裁剪。
    """
    payload = _trim_payload_keys(
        getattr(distilled, "drama_payload", None),
        quality_mod.DRAMA_PAYLOAD_KEYS,
        keep=quality_mod.INTERNAL_PAYLOAD_KEYS, label="drama_payload",
    )
    notes = str(getattr(distilled, "inference_notes", "") or "").strip()
    if notes:
        payload["inference_notes"] = notes
    if getattr(distilled, "inference_missing", False):
        payload["inference_missing"] = True
        payload["inference_missing_fields"] = list(
            getattr(distilled, "inference_missing_fields", None) or []
        )
    if qa:
        payload["_qa"] = dict(qa)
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
    qa: dict[str, Any] | None = None,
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
        novel_payload_json=json.dumps(
            _trim_payload_keys(
                getattr(distilled, "novel_payload", None),
                quality_mod.NOVEL_PAYLOAD_KEYS, label="novel_payload",
            ),
            ensure_ascii=False,
        ),
        drama_payload_json=json.dumps(
            _drama_payload_json(distilled, qa=qa), ensure_ascii=False,
        ),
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
        # W452：长线目标结构（旧行 NULL → 读侧按 {} 兜底）
        story_arc_json=json.dumps(
            dict(getattr(distilled, "story_arc", None) or {}), ensure_ascii=False,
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
        for entry in [
            e for e in entries if not e.get("duplicate_of") and not e.get("rejected")
        ]:
            d = entry["distilled"]
            cell = entry["cell"]
            sc = scored_map.get(getattr(cell, "cell_id", ""))
            item = _build_item(
                run_id, owner_user_id, run_date, d, cell,
                status=str(entry.get("status") or "new"),
                regenerate_from_item_id=regenerate_from_item_id,
                score_reason=(sc.reason if sc is not None else ""),
                now=now,
                qa=entry.get("qa"),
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
        for entry in [
            e for e in entries if e.get("duplicate_of") and not e.get("rejected")
        ]:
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

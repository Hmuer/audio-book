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

from sqlalchemy import select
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
from . import backoff as backoff_mod
from . import collect as collect_mod
from . import dedupe as dedupe_mod
from . import distill as distill_mod
from . import score as score_mod
from .constants import target_today
from .types import InspirationError, TopicCluster

logger = logging.getLogger(__name__)

MAX_LOG_LINES = 200
STALE_MINUTES = 30
#: Prompt 版本：prompts.py 模板变更时递增，写入灵感详情「生成信息」
PROMPT_VERSION = "inspire-v1"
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


async def run_pipeline(
    run_id: str, owner_user_id: int | None, *, genre_pref: str = "",
    progress: _Progress | None = None, force: bool = False,
) -> int:
    """同步执行一次运行（后台任务与测试都直接调它）。返回灵感条目 id。

    `force=True` 绕过来源退避（手动触发），默认 False 遵循退避。
    """
    factory = get_session_factory()
    async with factory() as s:
        run = await s.get(InspirationRun, run_id)
        if run is None:
            raise InspirationError("运行记录不存在")
        run_date = run.run_date
        regenerate_from_item_id = run.regenerate_from_item_id

    llm: BaseLLMProvider = get_llm()
    progress = progress if progress is not None else _Progress(run_id)

    # 1. collect（5–30）
    await progress.set("collect", progress=5, log="[collect] 开始采集")
    sources = await _load_sources()
    sources, backoff_log, backoff_count = await _filter_backoff(sources, force=force)
    if backoff_log:
        await progress.set("collect", log=backoff_log)
    statuses: dict[int, dict[str, Any]] = {}
    signals, errors = await collect_mod.collect_sources(sources, statuses=statuses)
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
    await progress.set(
        "collect", progress=30, signals_fetched=len(signals),
        log=f"[collect] {len(signals)} 条候选，失败源 {len(errors)}" + skipped_note,
    )

    # 2. dedupe（30–45）
    await progress.set("dedupe", progress=30, log="[dedupe] URL/标题去重")
    signals = dedupe_mod.dedupe_signals(signals)
    if not signals:
        # 不设来源/条数门槛：单来源、少量信号都能继续；0 条才无法提炼
        raise InspirationError("本次没有采集到任何信号，请检查来源是否可用")
    existing_keys = await _topic_dedupe_keys()
    await progress.set(
        "dedupe", progress=45, signals_after_dedupe=len(signals),
        log=f"[dedupe] 去重后 {len(signals)} 条",
    )

    # 3. score（45–65）
    await progress.set("score", progress=45, log="[score] LLM 批量打分")
    scored = await score_mod.score_signals(signals, llm, **_llm_kwargs())
    await progress.set(
        "score", progress=65, log=f"[score] 完成 {len(scored)} 条打分",
    )

    # 4. distill（65–90）
    await progress.set("distill", progress=65, log="[distill] 聚类选题 + 提炼")
    cluster = score_mod.select_topic(list(scored.values()))
    distilled = await distill_mod.distill(
        cluster, llm, genre_pref=genre_pref, **_llm_kwargs(),
    )
    # 主题去重：与近 N 天已有灵感的 dedupe_key 比对（§8.2）
    dkey = dedupe_mod.topic_dedupe_key(distilled.genre_major, distilled.theme)
    if dkey in existing_keys:
        raise InspirationError(
            f"主题与近 {max(1, int(settings.INSPIRATION_DEDUPE_DAYS))} 天已有灵感重复，"
            "请调整来源或稍后重试"
        )
    await progress.set(
        "distill", progress=90, log=f"[distill] 主题《{distilled.title}》",
    )

    # 5. persist（90–100）
    await progress.set("persist", progress=90, log="[persist] 单事务入库")
    item_id = await _persist(
        run_id, owner_user_id, run_date, distilled, cluster, scored,
        regenerate_from_item_id=regenerate_from_item_id,
    )
    await progress.finish(
        status="success", message=f"[done] 完成 item_id={item_id}",
        item_id=item_id, finished_at=_utcnow(), error=None, progress=100,
    )
    logger.info("[inspiration] 运行成功 run_id=%s item_id=%s", run_id, item_id)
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


async def _persist(
    run_id: str,
    owner_user_id: int | None,
    run_date: date,
    distilled: Any,
    cluster: TopicCluster,
    scored: dict[str, Any],
    *,
    regenerate_from_item_id: int | None = None,
) -> int:
    """单事务写入 item + sources（+ 重新生成时把旧条目置 superseded）。失败回滚。"""
    cited = {str(x) for x in (distilled.source_ids or [])}
    evidence = [s for s in cluster.signals if s.sid in cited] or list(cluster.signals)

    scores = distilled.scores or {}
    heat = int(scores.get("heat") or 0)
    competition = int(scores.get("competition") or 0)
    gap = int(scores.get("gap") or 0)
    feasibility = int(scores.get("feasibility") or 0)
    total = score_mod.total_score(heat, gap, competition, feasibility)

    # 一句话理由：取 cluster primary 信号的打分理由
    primary = cluster.primary
    score_reason = ""
    if primary is not None and scored.get(primary.sid) is not None:
        score_reason = scored[primary.sid].reason

    dkey = dedupe_mod.topic_dedupe_key(distilled.genre_major, distilled.theme)
    now = _utcnow()

    item = InspirationItem(
        owner_user_id=owner_user_id,
        run_id=run_id,
        item_date=run_date,
        title=(distilled.title or "")[:256],
        logline=(distilled.logline or "")[:512],
        recommended_type=distilled.recommended_type,
        audience=distilled.audience,
        audience_detail=(distilled.audience_detail or "")[:256] or None,
        genre_major=(distilled.genre_major or "")[:64],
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
        status="new",
        regenerated_from_id=regenerate_from_item_id,
        dedupe_key=dkey,
        created_at=now,
        updated_at=now,
    )

    factory = get_session_factory()
    async with factory() as s:
        s.add(item)
        await s.flush()
        for idx, sig in enumerate(evidence):
            s.add(InspirationItemSource(
                item_id=item.id,
                owner_user_id=owner_user_id,
                source_id=sig.source_id,
                title=sig.title[:512],
                url=sig.url[:1024],
                published_at=(sig.published.replace(tzinfo=None) if sig.published else None),
                fetched_at=(sig.fetched_at.replace(tzinfo=None) if sig.fetched_at else now),
                excerpt=(sig.excerpt or "")[:300],
                credibility=sig.credibility,
                sort_order=idx,
            ))
        if regenerate_from_item_id is not None:
            old = await s.get(InspirationItem, regenerate_from_item_id)
            if old is not None and old.status in ("new", "adopted"):
                old.status = "superseded"
                old.updated_at = now
        run = await s.get(InspirationRun, run_id)
        if run is not None:
            run.item_id = item.id
        await s.commit()
    return item.id

"""调度：每日 INSPIRATION_DAILY_TIME（目标时区）自动运行 + 启动补跑 + 恢复。

单 uvicorn worker 部署，进程内异步任务每 30 秒检查一次（与 job_tasks 看门狗一致）。
run_date 取目标时区日期，唯一索引按该 run_date 占坑；当天 auto/auto_catchup
已失败不自动补跑（占坑即视为「当天已尝试」，由用户手动重试）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time

from sqlalchemy import func, select

from ...core.config import settings
from ...db.models import InspirationRun, InspirationSource, User
from ...db.session import get_session_factory
from . import pipeline
from .constants import parse_daily_time, resolve_timezone
from .types import InspirationError

logger = logging.getLogger(__name__)

TICK_SECONDS = 30

_started = False
_task: asyncio.Task | None = None


def ensure_scheduler_started() -> None:
    """启动调度后台任务（幂等）。必须在事件循环内调用。"""
    global _started, _task
    if _started:
        return
    _started = True
    _task = asyncio.create_task(_loop())
    logger.info("[inspiration] 调度器已启动（每 %d 秒检查一次）", TICK_SECONDS)


async def stop_scheduler() -> None:
    """停止调度后台任务（lifespan 退出时调用）。"""
    global _started, _task
    _started = False
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _task = None


async def _loop() -> None:
    # 启动即做一次补跑判断（recover_stale_runs 由 main.py 在此前调用）
    try:
        await run_catchup_check()
    except Exception as e:  # noqa: BLE001
        logger.warning("[inspiration] 启动补跑判断异常: %s: %s", type(e).__name__, e)
    while True:
        try:
            await _tick()
        except Exception as e:  # noqa: BLE001
            logger.warning("[inspiration] 调度 tick 异常: %s: %s", type(e).__name__, e)
        await asyncio.sleep(TICK_SECONDS)


async def _tick() -> None:
    if not settings.INSPIRATION_ENABLED:
        return
    tz = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    now = datetime.now(tz)
    hour, minute = parse_daily_time(settings.INSPIRATION_DAILY_TIME)
    if now < datetime.combine(now.date(), time(hour, minute), tzinfo=tz):
        return
    await _try_auto("auto", now.date())


async def run_catchup_check() -> dict | None:
    """启动补跑：当天已过 DAILY_TIME 且当天无 auto/auto_catchup 记录则补跑 auto_catchup。"""
    if not settings.INSPIRATION_ENABLED:
        return None
    tz = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    now = datetime.now(tz)
    hour, minute = parse_daily_time(settings.INSPIRATION_DAILY_TIME)
    if now < datetime.combine(now.date(), time(hour, minute), tzinfo=tz):
        return None
    return await _try_auto("auto_catchup", now.date())


async def _try_auto(trigger: str, run_date) -> dict | None:
    """尝试创建当天自动运行；任何「不应跑」的情况静默跳过。"""
    if pipeline.is_running():
        return None
    if await pipeline.circuit_open():
        return None
    if await _auto_exists(run_date):
        return None
    owner = await _resolve_owner_id()
    try:
        started = await pipeline.start_run(
            trigger, owner_user_id=owner, run_date=run_date,
        )
        logger.info("[inspiration] 已触发 %s（run_id=%s）", trigger, started["run_id"])
        return started
    except InspirationError as e:
        logger.info("[inspiration] 未触发 %s：%s", trigger, e)
        return None


async def _auto_exists(run_date) -> bool:
    """当天是否已尝试过自动运行（只看占坑，不看 status）。

    W444：`status="skipped"`（今日无新增）同样占坑——它代表「今天已经跑过、
    确认没有可出的新题材」，再自动补跑只会撞上同一批被冷却/去重/母题拒收的
    候选；要重出稿走手动触发或重新生成。
    """
    factory = get_session_factory()
    async with factory() as s:
        row = (
            await s.execute(
                select(InspirationRun.id).where(
                    InspirationRun.run_date == run_date,
                    InspirationRun.trigger.in_(("auto", "auto_catchup")),
                )
            )
        ).first()
        return row is not None


async def _resolve_owner_id() -> int | None:
    """调度触发的运行归属到 seed admin（单用户系统）。"""
    factory = get_session_factory()
    async with factory() as s:
        row = (
            await s.execute(
                select(User.id).where(User.username == settings.SEED_ADMIN_USER)
            )
        ).first()
        return row[0] if row else None


DEFAULT_SOURCE_URL = "https://magpie.ls-lh.cn/v1/responses"
DEFAULT_SOURCE_NAME_MAX = 128

# 实测可稳定抓取的 HTML 榜单来源模板（PS §5.5 默认来源）。
# 选择器用「class 包含」写法，适配 CSS Module 哈希后缀会变的场景。
_QIDIAN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
HTML_RANK_SOURCES: tuple[dict, ...] = (
    {
        "name": "起点月票榜（移动端）",
        "source_type": "html",
        "url": "https://m.qidian.com/rank/yuepiao/",
        "weight": 1.0,
        "config_json": {
            "item_selector": "div.y-list__item",
            "title_selector": 'h2[class*="_title_"]',
            "link_selector": 'a[class*="_bookItem_"]',
            "summary_selector": 'p[class*="_bookDesc_"]',
            "base_url": "https://m.qidian.com",
        },
        "headers_json": {"User-Agent": _QIDIAN_MOBILE_UA},
    },
    {
        "name": "原生短剧热播榜（zongyimi）",
        "source_type": "html",
        # 默认 URL 是历史榜单列表页；config_json.entry_url/entry_selector 让采集器
        # 先解析出最新一期榜单页再抓（两步榜单来源）。
        "url": "https://www.zongyimi.com/drama/rankings/native/",
        "weight": 1.0,
        "config_json": {
            "entry_url": "https://www.zongyimi.com/drama/rankings/native/",
            "entry_selector": "a.rank-date-card",
            "item_selector": "ol.rank-list li.rank-row",
            "title_selector": "div.rank-work-title h2 a",
            "link_selector": "div.rank-work-title h2 a",
            "summary_selector": "p.rank-work-summary",
            "base_url": "https://www.zongyimi.com",
        },
        "headers_json": {},
    },
)


def _default_queries() -> list[str]:
    """解析 INSPIRATION_SEARCH_QUERIES_JSON，返回非空默认查询词列表。"""
    try:
        q = json.loads(settings.INSPIRATION_SEARCH_QUERIES_JSON or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(q, list):
        return []
    return [str(x).strip() for x in q if str(x).strip()]


async def seed_default_sources() -> int:
    """首次启动 seed：inspiration_sources 表为空时插入默认来源。

    - N 条 api 搜索来源（N=默认查询词数）——只作为稳定 source_id/配额锚点；
      W248 起运行时搜索词由 `matrix.plan_queries(run_date)` 的 3 条日期矩阵覆盖，
      不再一轮跑完 config 里的全部默认词；
    - 追加实测可抓的 HTML 榜单来源（HTML_RANK_SOURCES：起点 + zongyimi 短剧榜；
      起点 URL 由采集器按日期轮转为月票/新书/分类榜）；
    - 每条：owner 取 seed admin、enabled=True、weight=1.0；
    - 幂等：表已有任意来源（含手动预置）则不重复插入。
    返回本次插入条数（0 或 N+len(HTML_RANK_SOURCES)）。
    """
    factory = get_session_factory()
    async with factory() as s:
        count = (
            await s.execute(select(func.count()).select_from(InspirationSource))
        ).scalar_one()
        if count > 0:
            return 0
        admin = (
            await s.execute(
                select(User).where(User.username == settings.SEED_ADMIN_USER)
            )
        ).scalar_one_or_none()
        if admin is None:
            logger.warning("[inspiration] 默认来源未 seed：找不到 seed admin 用户")
            return 0
        queries = _default_queries()
        if not queries:
            logger.warning("[inspiration] 默认来源未 seed：INSPIRATION_SEARCH_QUERIES_JSON 为空")
            return 0
        inserted = 0
        for q in queries:
            s.add(InspirationSource(
                owner_user_id=admin.id,
                name=f"灵感搜索 · {q}"[:DEFAULT_SOURCE_NAME_MAX],
                source_type="api",
                url=DEFAULT_SOURCE_URL,
                enabled=True,
                weight=1.0,
                config_json=json.dumps({"query": q, "max_results": 20}, ensure_ascii=False),
                headers_json="{}",
            ))
            inserted += 1
        for tpl in HTML_RANK_SOURCES:
            s.add(InspirationSource(
                owner_user_id=admin.id,
                name=str(tpl["name"])[:DEFAULT_SOURCE_NAME_MAX],
                source_type=str(tpl["source_type"]),
                url=str(tpl["url"]),
                enabled=True,
                weight=float(tpl.get("weight") or 1.0),
                config_json=json.dumps(tpl["config_json"], ensure_ascii=False),
                headers_json=json.dumps(tpl.get("headers_json") or {}, ensure_ascii=False),
            ))
            inserted += 1
        await s.commit()
    logger.info("[inspiration] 已 seed %d 条默认来源（api=%d, html=%d）",
                inserted, len(queries), len(HTML_RANK_SOURCES))
    return inserted

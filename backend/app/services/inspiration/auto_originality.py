"""W283：灵感生成后自动原创检查（后台任务，不阻塞生成 finalize）。

语义：

- **只本轮新条目**：按 `run_id` 查 `duplicate_of_id IS NULL` 且仍是 `unchecked` 的
  可见条目；重复条目（已合并）不查、历史条目不查。
- **人工优先**：条目已有任意人工证据（`latest_manual_check`）就整条跳过，状态不动，
  不写新证据（W272 口径）。
- **不阻塞生成**：`schedule_run` 只 `create_task` 就返回，生成 run 的
  `progress.finish` 已经落库；任务逐条串行，条目之间留固定间隔。
- **失败不停在 unchecked**：`check_item_originality` 自己会把检索/判定失败降为
  `unknown` 并写 `error`；worker 外层再兜一层，异常时尽力写一条 `unknown` 证据。
- **幂等/省钱**：当日已有 current 证据且要素/模板未变时，`check_item_originality`
  内部直接复用，不重发外部检索（见 `originality.check_reusable`）。
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from ...core.config import settings
from ...db.models import InspirationItem
from ...db.session import get_session_factory
from . import originality as originality_mod

logger = logging.getLogger(__name__)

#: 自动检查的 gate_scope 标记（不占 model 参数——那是 LLM 模型覆盖）
GATE_SCOPE = "auto"
#: 条目之间的间隔（秒）：外部检索本身已限流，这里只避免瞬时打满
ITEM_INTERVAL_SECONDS = 2.0

#: 模块级任务集合，防止 create_task 的返回被 GC 回收
_tasks: set[asyncio.Task] = set()


def enabled() -> bool:
    """自动检查是否开启：独立开关 + 原创闸门总闸都开。"""
    if not bool(getattr(settings, "INSPIRATION_AUTO_ORIGINALITY_CHECK", True)):
        return False
    return bool(getattr(settings, "ORIGINALITY_GATE_ENABLED", True))


def schedule_run(run_id: str) -> asyncio.Task | None:
    """给一轮生成挂后台检查任务，立即返回；关闭/无事件循环时返回 None。"""
    if not enabled():
        logger.info("[inspiration] originality_auto_skip run=%s（开关关闭）", run_id)
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # 没有事件循环（同步脚本）时不做后台任务
        return None
    task = loop.create_task(_run_checks(run_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def drain() -> None:
    """等待所有在飞自动检查任务结束（测试/脚本用；生产不需要）。"""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


async def new_item_ids(run_id: str) -> list[int]:
    """本轮新生成、可检查的条目 id（可见 + 仍 unchecked）。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(InspirationItem.id).where(
                InspirationItem.run_id == str(run_id),
                InspirationItem.duplicate_of_id.is_(None),
                InspirationItem.originality_status == "unchecked",
            ).order_by(InspirationItem.id)
        )).scalars().all()
    return [int(r) for r in rows]


async def run_checks_for_run(run_id: str) -> int:
    """逐条检查本轮新条目，返回实际处理条数（可单独 await 做补跑）。

    串行 + 条目间隔；单条异常不影响后续条目。
    """
    item_ids = await new_item_ids(run_id)
    if not item_ids:
        logger.info("[inspiration] originality_auto_none run=%s", run_id)
        return 0
    logger.info(
        "[inspiration] originality_auto_start run=%s items=%s", run_id, item_ids,
    )
    done = 0
    for idx, item_id in enumerate(item_ids):
        try:
            if await _check_one(item_id):
                done += 1
        except Exception as e:  # noqa: BLE001 - 单条失败不能拖垮整轮
            logger.exception(
                "[inspiration] originality_auto_failed item=%s: %s", item_id, e,
            )
            await _mark_unknown(item_id, f"auto_check_failed:{type(e).__name__}: {e}")
        if idx + 1 < len(item_ids):
            await asyncio.sleep(ITEM_INTERVAL_SECONDS)
    logger.info(
        "[inspiration] originality_auto_done run=%s done=%s/%s",
        run_id, done, len(item_ids),
    )
    return done


async def _run_checks(run_id: str) -> None:
    try:
        await run_checks_for_run(run_id)
    except Exception as e:  # noqa: BLE001 - 后台任务绝不能抛到事件循环
        logger.exception("[inspiration] originality_auto_run_failed run=%s: %s", run_id, e)


async def _check_one(item_id: int) -> bool:
    """查一条；人工证据存在则跳过。返回是否真正执行了检查。"""
    factory = get_session_factory()
    async with factory() as s:
        item = await s.get(InspirationItem, int(item_id))
        if item is None or getattr(item, "duplicate_of_id", None):
            return False
        manual = await originality_mod.latest_manual_check(s, int(item_id))
        if manual is not None:
            logger.info(
                "[inspiration] originality_auto_skip_manual item=%s check_id=%s "
                "status=%s",
                int(item_id), int(getattr(manual, "id", 0) or 0),
                str(getattr(manual, "status", "") or ""),
            )
            return False
        check = await originality_mod.check_item_originality(
            s, item, gate_scope=GATE_SCOPE, force=False,
        )
        logger.info(
            "[inspiration] originality_auto item=%s check_id=%s status=%s risk=%s "
            "latency_ms=%s error=%s",
            int(item_id), int(getattr(check, "id", 0) or 0),
            str(getattr(check, "status", "") or ""),
            str(getattr(check, "risk_level", "") or ""),
            getattr(check, "latency_ms", None),
            str(getattr(check, "error", "") or "")[:120],
        )
        return True


async def _mark_unknown(item_id: int, error: str) -> None:
    """兜底：写一条 unknown 证据，别让条目留在 unchecked。

    人工证据优先：已有任意人工证据时不覆盖。
    """
    factory = get_session_factory()
    try:
        async with factory() as s:
            item = await s.get(InspirationItem, int(item_id))
            if item is None:
                return
            if await originality_mod.latest_manual_check(s, int(item_id)) is not None:
                logger.warning(
                    "[inspiration] originality_auto_unknown_skip_manual item=%s",
                    int(item_id),
                )
                return
            elements = originality_mod.local_elements(item)
            await originality_mod._persist_check(
                s, item, gate_scope=GATE_SCOPE, status="unknown", risk="unknown",
                score=0.0, elements=elements,
                hash_value=originality_mod.elements_hash(elements),
                queries=[], hits=[], model="", latency_ms=0,
                error=error[:1000],
            )
            logger.warning(
                "[inspiration] originality_auto_unknown item=%s error=%s",
                int(item_id), error[:160],
            )
    except Exception as e:  # noqa: BLE001 - 兜底写库失败只能记日志
        logger.exception(
            "[inspiration] originality_auto_unknown_write_failed item=%s: %s",
            int(item_id), e,
        )

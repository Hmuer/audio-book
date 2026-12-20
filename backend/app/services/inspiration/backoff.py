"""来源级失败退避：403/429/超时/网络错误 → 按连续失败次数推迟下一轮抓取。

背景：灵感来源（magpie 搜索、起点月票榜、短剧热播榜）都有反爬。抓取失败后若仍按
原周期（每天一次）重试，容易被持续 429 甚至封 IP。这里做「失败降频」：

- 1 个周期 = 24 小时 = 一次每日调度窗口（`INSPIRATION_DAILY_TIME`）；
- 连续失败 n 次 → 推迟 min(n, 6) 个周期（1、2、3、4、5、6 周期，最多 6 天）；
- 429 带 `Retry-After`（秒数或 HTTP-date）时优先按它，夹在 [60s, 6 天]；
- 任意一次成功 → 该来源退避状态清零；
- 退避期内**跳过不抓**（频率只会更低，绝不提高）；
- 手动触发（「立即生成」/「重新生成」/「重试」）绕过退避，但响应体与运行日志都会
  说明「该来源处于退避中，本次强制重试」。

持久化：`app_settings` 单行 JSON（key=`inspiration_source_backoff`），进程重启不丢；
不新增表/列，旧库不需要迁移。单 worker 部署 + `pipeline._lock` 全局互斥，
读改写不会并发竞争；写入前顺手清理已删除来源的残留状态。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db.models import AppSetting, InspirationSource
from ...db.session import get_session_factory

logger = logging.getLogger(__name__)

STATE_KEY = "inspiration_source_backoff"

#: 1 个退避周期（一天一次调度）
PERIOD = timedelta(hours=24)
#: 连续失败最多推迟的周期数（≤6 天）
MAX_PERIODS = 6
#: Retry-After 的取值下限/上限（秒）
RETRY_AFTER_MIN = 60
RETRY_AFTER_MAX = int(PERIOD.total_seconds()) * MAX_PERIODS
#: 网关侧失败的短重试间隔（秒）：搜索工具没执行 / 无来源 / 上游配额耗尽
PROVIDER_RETRY_SECONDS = 1800
#: 判为「网关侧」的失败类型：来源本身没坏（magpie 搜索后端没执行/配额耗尽），
#: 不累计连续失败次数，否则一次上游故障会把来源推到 6 天退避（W139）
GATEWAY_SIDE_KINDS = ("no_tool_call", "no_sources", "provider_quota")
#: W423：判为「0 结果」的失败类型。`collect._searx_rows` 在所有查询都落空时抛
#: `kind="no_results"`，旧代码把它当普通失败累计次数 → 一次引擎抖动（或当天查询词
#: 恰好都无结果）就把来源推到 24h/48h/…/6 天退避，越没结果越不抓。0 结果既不证明
#: 引擎坏、也不证明反爬，只说明「这一批查询词今天没捞到」，故不累计失败次数。
ZERO_RESULT_KINDS = ("no_results",)
#: 0 结果后的短重试间隔（秒）：与网关侧同档，次日调度自然恢复，不需要长退避。
ZERO_RESULT_RETRY_SECONDS = 1800

_STATUS_RE = re.compile(r"HTTP\s+(\d{3})", re.IGNORECASE)


def _utcnow() -> datetime:
    """与 DB 保持一致的「无时区 UTC」时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 纯函数（可离线单测）
# ---------------------------------------------------------------------------

def classify_status(status: int | None) -> str:
    """HTTP 状态码 → 失败类型标签（写入状态，供日志/前端排查）。"""
    if status is None:
        return "other"
    if status == 429:
        return "http_429"
    if status in (401, 403):
        return "http_403"
    if status >= 500:
        return "http_5xx"
    if status >= 400:
        return "http_4xx"
    return "other"


def classify_message(message: str) -> str:
    """从错误文本兜底推断失败类型（兼容手写/历史 statuses）。"""
    text = (message or "").strip()
    m = _STATUS_RE.search(text)
    if m:
        return classify_status(int(m.group(1)))
    low = text.lower()
    if "timeout" in low or "timed out" in low or "超时" in text:
        return "timeout"
    if "connect" in low or "network" in low or "dns" in low or "解析失败" in text:
        return "network"
    return "other"


def parse_retry_after(raw: str | None, *, now: datetime | None = None) -> int | None:
    """解析 Retry-After：支持秒数与 HTTP-date；无法解析返回 None。

    负数（HTTP-date 已过期）按 0 返回，由调用方夹到下限。
    """
    value = (raw or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    now = _as_naive_utc(now) if now is not None else _utcnow()
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return int((when.astimezone(UTC).replace(tzinfo=None) - now).total_seconds())


def delay_seconds(failures: int, retry_after: int | None = None) -> int:
    """本次失败应推迟多少秒：Retry-After 优先，否则按连续失败次数指数式退避。"""
    if retry_after is not None:
        return max(RETRY_AFTER_MIN, min(int(retry_after), RETRY_AFTER_MAX))
    periods = max(1, min(int(failures or 1), MAX_PERIODS))
    return int(PERIOD.total_seconds()) * periods


def _parse_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _as_naive_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


def entry_next_at(entry: dict[str, Any] | None) -> datetime | None:
    """状态条目里的「下次可抓」时间（缺字段/损坏返回 None）。"""
    return _parse_dt((entry or {}).get("next_at"))


def _clean_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    try:
        failures = int(raw.get("failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    # failures==0 是合法的「网关侧失败」（不累计次数、短间隔重试），要保留；
    # 负数/损坏才丢弃，免得把脏数据当成退避期
    if failures < 0:
        return None
    next_at = _parse_dt(raw.get("next_at"))
    if next_at is None:
        return None
    out: dict[str, Any] = {
        "failures": failures,
        "next_at": next_at.isoformat(timespec="seconds"),
        "kind": str(raw.get("kind") or "other"),
    }
    if raw.get("delay_seconds") is not None:
        try:
            out["delay_seconds"] = int(raw["delay_seconds"])
        except (TypeError, ValueError):
            pass
    if raw.get("last_error"):
        out["last_error"] = str(raw["last_error"])[:200]
    updated = _parse_dt(raw.get("updated_at"))
    if updated is not None:
        out["updated_at"] = updated.isoformat(timespec="seconds")
    return out


# ---------------------------------------------------------------------------
# 状态读写（app_settings 单行 JSON）
# ---------------------------------------------------------------------------

async def load_state() -> dict[str, dict[str, Any]]:
    """读取退避状态：{source_id 字符串: 状态}。损坏/旧格式条目直接忽略。"""
    factory = get_session_factory()
    async with factory() as s:
        row = await s.get(AppSetting, STATE_KEY)
    if row is None or not row.value:
        return {}
    try:
        raw = json.loads(row.value)
    except (TypeError, ValueError):
        logger.warning("[inspiration] 来源退避状态 JSON 损坏，已忽略")
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, entry in raw.items():
        if not str(key).isdigit():
            continue
        cleaned = _clean_entry(entry)
        if cleaned is not None:
            out[str(int(key))] = cleaned
    return out


async def _save_state(state: dict[str, dict[str, Any]]) -> None:
    """写回退避状态（顺手清理已删除来源的残留条目）。"""
    now = _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        alive = {
            str(row[0]) for row in (await s.execute(select(InspirationSource.id))).all()
        }
        pruned = {k: v for k, v in state.items() if k in alive}
        dropped = sorted(set(state) - set(pruned))
        if dropped:
            logger.info("[inspiration] 清理已删除来源的退避状态: %s", ",".join(dropped))
        payload = json.dumps(pruned, ensure_ascii=False, sort_keys=True)
        stmt = sqlite_insert(AppSetting).values(
            key=STATE_KEY, value=payload, updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at},
        )
        await s.execute(stmt)
        await s.commit()


# ---------------------------------------------------------------------------
# 对外：过滤 / 记录 / 查询
# ---------------------------------------------------------------------------

async def split_by_backoff(
    sources: Iterable[dict[str, Any]], *, now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any]]]]:
    """把来源分成「可抓」与「退避中」两组。退避中的不发起请求。"""
    state = await load_state()
    now = _as_naive_utc(now) if now is not None else _utcnow()
    available: list[dict[str, Any]] = []
    blocked: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for src in sources:
        source_id = src.get("id")
        entry = state.get(str(source_id)) if source_id is not None else None
        next_at = _parse_dt((entry or {}).get("next_at"))
        if entry is not None and next_at is not None and next_at > now:
            blocked.append((src, entry))
        else:
            available.append(src)
    return available, blocked


async def record(
    statuses: dict[int, dict[str, Any]] | None, *, now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """按一轮采集结果更新退避状态：成功清零，失败累计并计算下次可抓时间。

    `statuses` 形如 `{source_id: {"ok": bool, "error": str, "kind": str?, "retry_after": int?}}`
    （`kind` / `retry_after` 由 `collect` 在抓取失败时给出；缺失时从 error 文本兜底推断）。
    `now` 仅测试用；生产走 `_utcnow()`。
    """
    if not statuses:
        return await load_state()
    now = _as_naive_utc(now) if now is not None else _utcnow()
    state = await load_state()
    changed = False
    for source_id, st in statuses.items():
        try:
            key = str(int(source_id))
        except (TypeError, ValueError):
            continue
        if st.get("ok"):
            if state.pop(key, None) is not None:
                changed = True
                logger.info("[inspiration] 来源 %s 抓取成功，退避已重置", key)
            continue
        prev = state.get(key) or {}
        error_text = str(st.get("error") or "")
        kind = str(st.get("kind") or "") or classify_message(error_text)
        retry_after = st.get("retry_after")
        retry_after = int(retry_after) if isinstance(retry_after, int) else None
        provider_side = kind in GATEWAY_SIDE_KINDS
        zero_result = kind in ZERO_RESULT_KINDS
        if provider_side:
            # 网关/上游工具侧问题：来源地址本身没坏，不累计失败次数，
            # 只做一次短间隔重试，等上游恢复后自动回到正常节奏
            failures = int(prev.get("failures") or 0)
            delay = PROVIDER_RETRY_SECONDS
        elif zero_result:
            # 0 结果既不是引擎错误也不是反爬命中：不累计连续失败次数（否则越没
            # 结果越不抓），只按短间隔等下一轮；下一轮命中则自动恢复。
            failures = int(prev.get("failures") or 0)
            delay = ZERO_RESULT_RETRY_SECONDS
        else:
            failures = int(prev.get("failures") or 0) + 1
            delay = delay_seconds(failures, retry_after)
        next_at = now + timedelta(seconds=delay)
        state[key] = {
            "failures": failures,
            "next_at": next_at.isoformat(timespec="seconds"),
            "delay_seconds": delay,
            "kind": kind,
            "last_error": error_text[:200],
            "updated_at": now.isoformat(timespec="seconds"),
        }
        changed = True
        wait = f"{delay // 3600} 小时" if delay >= 3600 else f"{delay} 秒"
        if provider_side:
            logger.warning(
                "[inspiration] 来源 %s 网关侧失败（%s）：不累计连续失败次数"
                "（当前 %d 次），%s 后可再试",
                key, kind, failures, wait,
            )
        elif zero_result:
            logger.warning(
                "[inspiration] 来源 %s 本轮 0 结果（%s）：0 结果 ≠ 引擎/源站故障，"
                "不累计连续失败次数（仍 %d 次），%s 后可再试",
                key, kind, failures, wait,
            )
        else:
            logger.warning(
                "[inspiration] 来源 %s 进入退避：连续失败 %d 次（%s），"
                "推迟 %s重试（下次可抓 %s）",
                key, failures, "Retry-After" if retry_after is not None else kind,
                wait, next_at.isoformat(sep=" ", timespec="seconds"),
            )
    if changed:
        await _save_state(state)
    return state


async def clear_source(source_id: int) -> bool:
    """手动「测试抓取」成功时调用：该来源已恢复，清掉退避状态。"""
    state = await load_state()
    if state.pop(str(int(source_id)), None) is None:
        return False
    await _save_state(state)
    logger.info("[inspiration] 来源 %s 手动测试成功，退避已重置", source_id)
    return True


async def in_backoff_summary(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """当前处于退避期的来源摘要（手动强制重试时回给前端/写日志）。"""
    state = await load_state()
    if not state:
        return []
    now = _as_naive_utc(now) if now is not None else _utcnow()
    factory = get_session_factory()
    async with factory() as s:
        rows = (
            await s.execute(select(InspirationSource.id, InspirationSource.name))
        ).all()
    names = {str(rid): name for rid, name in rows}
    out: list[dict[str, Any]] = []
    for key, entry in state.items():
        next_at = _parse_dt(entry.get("next_at"))
        if next_at is None or next_at <= now:
            continue
        wait = int((next_at - now).total_seconds())
        out.append({
            "id": int(key),
            "name": names.get(key, ""),
            "consecutive_failures": int(entry.get("failures") or 0),
            "next_fetch_at": next_at.isoformat(sep=" ", timespec="seconds"),
            "remaining_seconds": max(0, wait),
            "last_error_kind": entry.get("kind") or "other",
            "last_error": entry.get("last_error") or "",
        })
    out.sort(key=lambda x: x["id"])
    return out

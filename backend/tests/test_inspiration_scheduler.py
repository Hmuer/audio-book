"""调度幂等单测：时区换算、每日时间解析回退、唯一索引占坑、失败不自动补跑。"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from backend.app.services.inspiration.constants import parse_daily_time, resolve_timezone
from backend.app.services.inspiration import scheduler


def test_parse_daily_time_fallback():
    assert parse_daily_time("05:00") == (5, 0)
    assert parse_daily_time("23:59") == (23, 59)
    assert parse_daily_time("bad") == (5, 0)
    assert parse_daily_time("25:00") == (5, 0)


def test_resolve_timezone_fallback():
    assert str(resolve_timezone("Asia/Shanghai")) == "Asia/Shanghai"
    assert str(resolve_timezone("Not/AZone")) == "Asia/Shanghai"


def test_resolve_timezone_target_today():
    tz = resolve_timezone("Asia/Shanghai")
    assert tz is not None


async def _seed_run(session, run_id, run_date, trigger, status, stage="done"):
    from backend.app.db.models import InspirationRun
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(InspirationRun(
        id=run_id, run_date=run_date, trigger=trigger, status=status,
        stage=stage, created_at=now, started_at=now,
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_auto_exists_and_unique_index(_isolate_data_dir, db_session):
    from backend.app.db.models import InspirationRun

    today = date(2026, 12, 6)
    await _seed_run(db_session, "r1", today, "auto", "success")

    assert await scheduler._auto_exists(today) is True
    assert await scheduler._auto_exists(date(2026, 12, 7)) is False

    # 唯一索引占坑：同一天第二条 auto_catchup 违反 ux_inspiration_runs_auto_date
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add(InspirationRun(
        id="r2", run_date=today, trigger="auto_catchup", status="running",
        stage="collect", created_at=now, started_at=now,
    ))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


@pytest.mark.asyncio
async def test_try_auto_skips_when_auto_failed(_isolate_data_dir, db_session):
    """当天 auto 已失败 → 不再自动补跑（auto / auto_catchup 都跳过）。"""
    today = date(2026, 12, 6)
    await _seed_run(db_session, "r1", today, "auto", "failed", stage="failed")

    assert await scheduler._try_auto("auto", today) is None
    assert await scheduler._try_auto("auto_catchup", today) is None


@pytest.mark.asyncio
async def test_catchup_skips_before_daily_time(_isolate_data_dir, db_session, monkeypatch):
    """当天未到 INSPIRATION_DAILY_TIME 不触发补跑。"""
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_DAILY_TIME", "23:59")
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_TIMEZONE", "Asia/Shanghai")

    today = date.today()
    # 清掉当天已有记录，确保不因「已存在」而跳过（应因「未到点」跳过）
    result = await scheduler.run_catchup_check()
    assert result is None
    assert await scheduler._auto_exists(today) is False


@pytest.mark.asyncio
async def test_catchup_disabled(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", False)
    assert await scheduler.run_catchup_check() is None
    await scheduler._tick()


@pytest.mark.asyncio
async def test_target_today_follows_configured_timezone(_isolate_data_dir, monkeypatch):
    """run_date 取目标时区日期：固定 UTC 2026-12-06 20:00 → 上海已是 12-07，檀香山仍是 12-06。"""
    from datetime import datetime

    from backend.app.core import config as cfgmod
    from backend.app.services.inspiration import constants as consts

    fixed_utc = datetime.fromisoformat("2026-12-06T20:00:00+00:00")

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc.replace(tzinfo=None)

    monkeypatch.setattr(consts, "datetime", _FrozenDatetime)

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_TIMEZONE", "Asia/Shanghai")
    assert consts.target_today() == "2026-12-07"
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_TIMEZONE", "Pacific/Honolulu")
    assert consts.target_today() == "2026-12-06"
    # 非法时区：回退 Asia/Shanghai 并告警，不中断
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_TIMEZONE", "Mars/Olympus")
    assert consts.target_today() == "2026-12-07"


@pytest.mark.asyncio
async def test_tick_triggers_auto_when_time_reached(_isolate_data_dir, db_session, monkeypatch):
    """当天已到 INSPIRATION_DAILY_TIME（>=）且无记录 → 创建 trigger=auto 的运行。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_DAILY_TIME", "00:00")  # 一定已到点
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_TIMEZONE", "Asia/Shanghai")
    calls = []

    async def _start(trigger, **kw):
        calls.append((trigger, kw.get("run_date")))
        return {"run_id": "run_auto_x", "started_at": "t"}

    monkeypatch.setattr(scheduler.pipeline, "start_run", _start)

    await scheduler._tick()
    assert len(calls) == 1
    trigger, run_date = calls[0]
    assert trigger == "auto"
    assert run_date == datetime.now(resolve_timezone("Asia/Shanghai")).date()

    # 已有当天记录 → 不再触发
    await _seed_run(db_session, "r_today", run_date, "auto", "success")
    await scheduler._tick()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_tick_skips_when_circuit_open_or_running(_isolate_data_dir, monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_DAILY_TIME", "00:00")
    calls = []

    async def _start(trigger, **kw):
        calls.append(trigger)

    async def _open():
        return True

    monkeypatch.setattr(scheduler.pipeline, "start_run", _start)
    monkeypatch.setattr(scheduler.pipeline, "circuit_open", _open)
    await scheduler._tick()
    assert calls == [], "熔断时禁止自动运行"

    async def _closed():
        return False

    monkeypatch.setattr(scheduler.pipeline, "circuit_open", _closed)
    monkeypatch.setattr(scheduler.pipeline, "is_running", lambda: True)
    await scheduler._tick()
    assert calls == [], "已有运行时不重复触发"

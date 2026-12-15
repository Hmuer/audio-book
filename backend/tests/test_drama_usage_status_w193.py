"""W193：生成记账三态 + 退款识别（出图/视频统一口径）。

规则（用户已定）：
- succeeded：成功出结果 → 按实际积分记账；
- upstream_failed：LibTV 自己失败（没出结果）→ 平台自动退积分 → credits 记 0、标记 refunded；
- quality_rejected：出图成功但本地质检不合格 → 计费，且算一次重试（attempt 递增）。
判定函数集中在 usage.classify_generation_outcome / settle_generation_cost。
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select, text

from backend.app.services.drama.usage import (
    GENERATION_QUALITY_REJECTED,
    GENERATION_SUCCEEDED,
    GENERATION_UPSTREAM_FAILED,
    classify_generation_outcome,
    estimate_generation_cost,
    record_generation_usage,
    settle_generation_cost,
)


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps(table, ensure_ascii=False),
    )


BILL_TABLE = {"image_credits_per_call_by_model": {"libtv:General Image 3": 6}}


def _bill(monkeypatch):
    _set_prices(monkeypatch, BILL_TABLE)
    return estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
    )


async def _row(drama_id: str):
    from backend.app.db.models import DramaUsage
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        return (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == drama_id)
        )).scalars().one()


async def _project(drama_id: str):
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        return await s.get(DramaProject, drama_id)


async def _seed_project(drama_id: str) -> None:
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()


async def _record(drama_id: str, bill, **kw):
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        settlement = await record_generation_usage(
            s, drama_id=drama_id, episode_id="e1", stage="shots",
            kind="image", model="libtv:General Image 3", bill=bill,
            owner_user_id=1, calls=1, chars=1, **kw,
        )
        await s.commit()
    return settlement


# ---------------------------------------------------------------------------
# 判定函数本身
# ---------------------------------------------------------------------------

def test_classify_output_missing_is_upstream_failed_even_if_status_completed():
    """「任务成功但产物为空/下载失败」也判上游失败（以产物可用为准）。"""
    assert classify_generation_outcome(
        output_ok=False, upstream_status="completed",
    ) == GENERATION_UPSTREAM_FAILED


def test_classify_terminal_failed_states():
    for st in ("failed", "error", "cancelled", "timeout"):
        assert classify_generation_outcome(
            output_ok=True, upstream_status=st,
        ) == GENERATION_UPSTREAM_FAILED


def test_classify_success_and_quality():
    assert classify_generation_outcome(output_ok=True) == GENERATION_SUCCEEDED
    assert classify_generation_outcome(
        output_ok=True, quality_ok=False,
    ) == GENERATION_QUALITY_REJECTED
    assert classify_generation_outcome(
        output_ok=True, quality_ok=None,
    ) == GENERATION_SUCCEEDED


def test_settle_upstream_failed_refunds_expected_credits():
    from backend.app.services.drama.usage import MediaCost

    settlement = settle_generation_cost(
        status=GENERATION_UPSTREAM_FAILED,
        bill=MediaCost(cost_cny=0.0, credits=6.0),
    )
    assert settlement.credits == 0.0
    assert settlement.refunded_credits == 6.0
    assert settlement.reason


# ---------------------------------------------------------------------------
# 三态落库
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_image_success_records_six_credits(_isolate_data_dir, db_session, monkeypatch):
    bill = _bill(monkeypatch)
    assert bill.credits == 6.0
    await _seed_project("d_ok")
    settlement = await _record("d_ok", bill, output_ok=True)
    assert settlement.status == GENERATION_SUCCEEDED

    row = await _row("d_ok")
    assert row.status == GENERATION_SUCCEEDED
    assert row.credits == 6.0
    assert row.refunded_credits is None
    assert row.attempt == 1 and row.estimated is False


@pytest.mark.asyncio
async def test_upstream_failure_records_zero_and_refund(_isolate_data_dir, db_session,
                                                        monkeypatch):
    bill = _bill(monkeypatch)
    await _seed_project("d_up")
    settlement = await _record(
        "d_up", bill, output_ok=False, upstream_status="failed",
    )
    assert settlement.status == GENERATION_UPSTREAM_FAILED

    row = await _row("d_up")
    assert row.status == GENERATION_UPSTREAM_FAILED
    assert row.credits == 0.0
    assert row.refunded_credits == 6.0
    assert row.reason and "退积分" in row.reason
    proj = await _project("d_up")
    assert float(proj.spent_cny) == 0.0  # 上游失败不产生 CNY 消耗


@pytest.mark.asyncio
async def test_quality_rejected_bills_and_counts_retry(_isolate_data_dir, db_session,
                                                       monkeypatch):
    bill = _bill(monkeypatch)
    await _seed_project("d_q")
    settlement = await _record(
        "d_q", bill, output_ok=True, quality_ok=False, attempt=2,
    )
    assert settlement.status == GENERATION_QUALITY_REJECTED

    row = await _row("d_q")
    assert row.status == GENERATION_QUALITY_REJECTED
    assert row.credits == 6.0
    assert row.attempt == 2
    assert row.refunded_credits is None


@pytest.mark.asyncio
async def test_upstream_failure_not_counted_in_credit_budget(_isolate_data_dir, db_session,
                                                             monkeypatch):
    """退积分行 credits=0，即使曾经有额度也不会被算成已用。"""
    from backend.app.core import config as cfgmod
    from backend.app.services.drama.usage import check_budget

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 5.0)
    bill = _bill(monkeypatch)
    await _seed_project("d_budget")
    await _record("d_budget", bill, output_ok=False, upstream_status="failed")
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        await check_budget(s, "d_budget")  # 不计消耗 → 不触发熔断


# ---------------------------------------------------------------------------
# 旧库迁移
# ---------------------------------------------------------------------------

_NEW_COLS = ("status", "attempt", "reason", "refunded_credits")


async def _cols(session) -> set[str]:
    return {row[1] for row in (await session.execute(text("PRAGMA table_info(drama_usage)"))).all()}


@pytest.mark.asyncio
async def test_legacy_rows_default_to_succeeded(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.db.session import get_session_factory, init_db
    from backend.app.services.drama.usage import record_usage

    bill = _bill(monkeypatch)
    await _seed_project("d_old")
    async with get_session_factory()() as s:
        await record_usage(
            s, drama_id="d_old", episode_id="e1", stage="shots", kind="image",
            model="libtv:General Image 3", calls=1, chars=1, bill=bill,
        )
        await s.commit()

    # 退回 W193 之前的表形态，模拟升级前的生产库
    for col in _NEW_COLS:
        try:
            await db_session.execute(text(f"ALTER TABLE drama_usage DROP COLUMN {col}"))
        except Exception:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
            pytest.skip("sqlite 不支持 DROP COLUMN，跳过旧库列迁移回归")
    await db_session.commit()

    await init_db()  # 补列
    await init_db()  # 幂等：重复启动不重复加列、不报错

    async with get_session_factory()() as s:
        cols = await _cols(s)
        assert set(_NEW_COLS) <= cols
        name_count = (await s.execute(text(
            "SELECT COUNT(*) FROM pragma_table_info('drama_usage') WHERE name='status'"
        ))).scalar_one()
        assert name_count == 1, "status 列被重复添加"
        legacy = (await s.execute(text(
            "SELECT status, attempt, reason, refunded_credits FROM drama_usage "
            "WHERE drama_id='d_old'"
        ))).one()
        assert legacy[0] == "succeeded", "旧行必须默认 succeeded"
        assert int(legacy[1]) == 1
        assert legacy[2] is None and legacy[3] is None


@pytest.mark.asyncio
async def test_migration_is_idempotent_without_dropping(_isolate_data_dir, db_session):
    """连续两次 init_db 不改变列集合（补列检查是「缺才加」）。"""
    from backend.app.db.session import get_session_factory, init_db

    await init_db()
    async with get_session_factory()() as s:
        before = await _cols(s)
    await init_db()
    async with get_session_factory()() as s:
        after = await _cols(s)
    assert before == after
    assert set(_NEW_COLS) <= after
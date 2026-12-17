"""W283：生成后自动原创检查 + 建项目复用结论（不重复检索）。

覆盖：
- 生成 3 条 → 后台逐条检查，run finalize 不被慢检索阻塞；3 条最终都不是 unchecked；
- 检索抛异常 → 条目 unknown 且证据 error 有值（绝不留在 unchecked）；
- 有人工 blocked 证据 → 自动检查跳过、状态与证据不变；
- 建项目闸门：24h 内同要素/同模板结论 → 外部检索 0 次；过期 → 重跑一次；
- 配置关闭 → 不排后台任务，条目保持 unchecked（退回建项目时才查）。
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    InspirationItem,
    InspirationOriginalityCheck,
    InspirationRun,
    InspirationSource,
)
from backend.app.db.session import get_session_factory
from backend.app.services.inspiration import originality as originality_mod
from backend.app.services.inspiration import pipeline
from backend.app.services.inspiration import auto_originality
from backend.app.services.inspiration.types import Signal

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed_run(session, run_id: str) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(InspirationRun(
        id=run_id, run_date=date(2026, 12, 17), trigger="manual", status="running",
        stage="collect", progress=0, started_at=now, created_at=now, log_tail="",
    ))
    await session.commit()


async def _seed_item(
    session, *, run_id: str, title: str, dedupe_key: str,
    status: str = "unchecked", duplicate_of_id: int | None = None,
) -> InspirationItem:
    item = InspirationItem(
        owner_user_id=None, run_id=run_id, item_date=date(2026, 12, 17),
        title=title,
        logline=f"{title}：一句话卖点",
        recommended_type="drama", audience="male",
        genre_major="玄幻", genre_minor="东方玄幻",
        theme=f"{title} 的主题：少年逆袭，代价是记忆。",
        hook="开局失忆但能听见古人低语",
        protagonist_json=json.dumps({
            "identity": f"{title}主角", "desire": "夺回身份",
            "obstacle": "被宗门除名", "golden_finger": "听古语",
        }, ensure_ascii=False),
        scale_json="{}",
        status="new", originality_status=status,
        duplicate_of_id=duplicate_of_id,
        dedupe_key=dedupe_key,
        created_at=_now_naive(), updated_at=_now_naive(),
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    return item


def _fixed_elements(item) -> originality_mod.OriginalityElements:
    return originality_mod.OriginalityElements(
        title_core=f"孤舟{getattr(item, 'id', 0)}",
        protagonist_identity=f"沉默船夫{getattr(item, 'id', 0)}",
        core_conflict=f"护送一封不该拆的信{getattr(item, 'id', 0)}",
        world_rule="水位每天上涨一寸",
        key_prop="铜铃", unique_combination="船夫与灯",
    )


def _patch_extract(monkeypatch):
    async def _extract(item, **_kw):
        return _fixed_elements(item), ""

    monkeypatch.setattr(originality_mod, "extract_elements", _extract)


def _patch_no_library(monkeypatch):
    async def _empty(*_a, **_kw):
        return []

    monkeypatch.setattr(originality_mod, "_library_elements_hits", _empty)


def _search_result(queries):
    cands = [
        originality_mod.Candidate(
            url=f"https://example.com/{i}", title=f"无关作品{i}",
            platform="起点", excerpt="完全无关的都市日常故事，没有任何共同要素。",
            fetched_at=_now_naive(),
        )
        for i in range(3)
    ]
    return originality_mod.SearchResult(
        candidates=cands,
        queries=[
            {"layer": q["layer"], "query": q["query"], "ok": True,
             "result_count": 3, "latency_ms": 1}
            for q in queries
        ],
    )


# ---------------------------------------------------------------------------
# 1. 生成后自动检查：不阻塞 finalize，3 条都离开 unchecked
# ---------------------------------------------------------------------------

_TITLE_POOL = (
    "玄幻宗门系统新书登榜",
    "都市复仇打脸短剧破亿",
    "悬疑凶案单元剧口碑走高",
    "玄幻升级流新作霸榜",
)


def _signals(n=4) -> list[Signal]:
    return [
        Signal(
            sid=f"s{i}_w283{i:02d}", title=_TITLE_POOL[i % len(_TITLE_POOL)],
            url=f"https://a.com/w283/{i}", excerpt=f"摘录{i}" * 30,
            source_id=i + 1, source_name=f"src{i + 1}", source_type="rss",
            weight=1.0, published=NOW, fetched_at=NOW,
        )
        for i in range(n)
    ]


async def _seed_sources(session, n=4) -> None:
    for i in range(n):
        session.add(InspirationSource(
            name=f"src{i + 1}", source_type="rss", url=f"https://src{i + 1}.com/rss",
            enabled=True, weight=1.0, config_json="{}", headers_json="{}",
        ))
    await session.commit()


@pytest.mark.asyncio
async def test_pipeline_schedules_checks_without_blocking_finalize(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)
    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)
    monkeypatch.setattr(
        cfgmod.settings, "INSPIRATION_AUTO_ORIGINALITY_CHECK", True,
    )
    await _seed_sources(db_session)
    await _seed_run(db_session, "run_w283_pipe")

    async def _collect(_sources, *, statuses=None, **_kw):
        return _signals(), []

    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", _collect)
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    _patch_extract(monkeypatch)
    _patch_no_library(monkeypatch)

    search_calls: list[float] = []

    async def _slow_search(queries, **_kw):
        t0 = asyncio.get_running_loop().time()
        await asyncio.sleep(0.35)  # 模拟真实外部检索的慢
        search_calls.append(asyncio.get_running_loop().time() - t0)
        return _search_result(queries)

    monkeypatch.setattr(originality_mod, "search_candidates", _slow_search)

    item_id = await pipeline.run_pipeline("run_w283_pipe", owner_user_id=None)

    # finalize 已完成，后台任务还在路上：run success、条目仍可能 unchecked
    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_w283_pipe")
        assert run.status == "success" and run.stage == "done"
        assert run.item_id == item_id
        items = (await s.execute(
            select(InspirationItem).where(InspirationItem.run_id == "run_w283_pipe")
        )).scalars().all()
        assert len(items) == 3
        # 慢检索尚未完成：至少一条还没离开 unchecked（证明 finalize 没等它）
        assert any(i.originality_status == "unchecked" for i in items)

    await auto_originality.drain()

    async with get_session_factory()() as s:
        items = (await s.execute(
            select(InspirationItem).where(InspirationItem.run_id == "run_w283_pipe")
        )).scalars().all()
        statuses = {i.id: i.originality_status for i in items}
        assert all(v in ("passed", "review", "blocked", "unknown") for v in statuses.values())
        assert all(v != "unchecked" for v in statuses.values())
        checks = (await s.execute(
            select(InspirationOriginalityCheck).order_by(
                InspirationOriginalityCheck.id
            )
        )).scalars().all()
        assert checks, "每条至少落一条证据"
        assert all(c.gate_scope == auto_originality.GATE_SCOPE for c in checks)
    assert len(search_calls) == 3, "3 条各一次外部检索，没有重复"


# ---------------------------------------------------------------------------
# 2. 检索异常 → unknown + error
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_check_search_error_becomes_unknown_with_error(db_session, monkeypatch):
    run_id = "run_w283_err"
    await _seed_run(db_session, run_id)
    item = await _seed_item(db_session, run_id=run_id, title="雨夜旧书店",
                            dedupe_key="w283-err")
    _patch_extract(monkeypatch)
    _patch_no_library(monkeypatch)

    async def _boom(_queries, **_kw):
        raise RuntimeError("search backend down")

    monkeypatch.setattr(originality_mod, "search_candidates", _boom)

    await auto_originality.run_checks_for_run(run_id)

    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        assert fresh.originality_status == "unknown"
        check = (await s.execute(
            select(InspirationOriginalityCheck).where(
                InspirationOriginalityCheck.item_id == item.id,
                InspirationOriginalityCheck.is_current.is_(True),
            )
        )).scalar_one()
        assert check.status == "unknown"
        assert check.gate_scope == auto_originality.GATE_SCOPE
        assert check.error and "search_failed" in check.error


# ---------------------------------------------------------------------------
# 3. 人工 blocked 跳过
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_check_skips_manual_blocked(db_session, monkeypatch):
    run_id = "run_w283_manual"
    await _seed_run(db_session, run_id)
    item = await _seed_item(db_session, run_id=run_id, title="铜铃夜航",
                            dedupe_key="w283-manual")
    manual = InspirationOriginalityCheck(
        item_id=item.id, gate_scope="manual", checked_at=_now_naive(),
        status="blocked", risk_level="high", score=3.0,
        elements_hash="", elements_json="{}", queries_json="[]", hits_json="[]",
        model="w250-manual", prompt_version="w250", latency_ms=0,
        error="人工结论", is_current=True,
    )
    db_session.add(manual)
    await db_session.commit()

    searched: list[int] = []

    async def _search(queries, **_kw):
        searched.append(1)
        return _search_result(queries)

    monkeypatch.setattr(originality_mod, "search_candidates", _search)

    await auto_originality.run_checks_for_run(run_id)

    assert searched == [], "人工结论的条目不得自动重检"
    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        # 状态原样不动（这里造的是「证据 blocked、条目字段仍 unchecked」的现状，不修脏数据）
        assert fresh.originality_status == "unchecked"
        rows = (await s.execute(
            select(InspirationOriginalityCheck).where(
                InspirationOriginalityCheck.item_id == item.id
            )
        )).scalars().all()
        assert len(rows) == 1 and rows[0].id == manual.id


# ---------------------------------------------------------------------------
# 4. 建项目闸门复用：24h 内 0 次检索；过期重跑
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gate_reuses_recent_check_and_reruns_when_expired(db_session, monkeypatch):
    item = await _seed_item(db_session, run_id="run_w283_reuse",
                            title="回港的灯", dedupe_key="w283-reuse")
    _patch_extract(monkeypatch)
    _patch_no_library(monkeypatch)

    elements = _fixed_elements(item)
    hash_value = originality_mod.elements_hash(elements)
    check = InspirationOriginalityCheck(
        item_id=item.id, gate_scope="item", checked_at=_now_naive() - timedelta(hours=1),
        status="passed", risk_level="low", score=0.0,
        elements_hash=hash_value, elements_json="{}", queries_json="[]",
        hits_json="[]", model="", prompt_version=originality_mod.PROMPT_VERSION,
        latency_ms=1234, is_current=True,
    )
    db_session.add(check)
    await db_session.commit()
    await db_session.refresh(check)

    calls: list[list] = []

    async def _search(queries, **_kw):
        calls.append(queries)
        return _search_result(queries)

    monkeypatch.setattr(originality_mod, "search_candidates", _search)

    reused = await originality_mod.gate_item(db_session, item, gate_scope="project")
    assert reused.id == check.id
    assert calls == [], "24 小时内同要素同模板必须直接复用，零外部检索"
    assert item.originality_status == "passed"

    # force 不再触发重查（W283 把 force 顺带的「强制重查」收掉）
    reused_force = await originality_mod.check_item_originality(
        db_session, item, gate_scope="project", force=True,
    )
    assert reused_force.id == check.id
    assert calls == []

    # 过期（>24h）→ 重跑一次外部检索
    check.checked_at = _now_naive() - timedelta(hours=25)
    await db_session.commit()
    rerun = await originality_mod.check_item_originality(
        db_session, item, gate_scope="project", force=False,
    )
    assert len(calls) == 1
    assert rerun.id != check.id
    assert rerun.is_current is True
    assert check.is_current is False


# ---------------------------------------------------------------------------
# 5. 开关关闭 → 不排后台任务、条目保持 unchecked
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_check_disabled_keeps_unchecked_and_schedule_skips(
    db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "INSPIRATION_AUTO_ORIGINALITY_CHECK", False,
    )
    item = await _seed_item(db_session, run_id="run_w283_off", title="熄灯的码头",
                            dedupe_key="w283-off")

    assert auto_originality.schedule_run("run_w283_off") is None
    await asyncio.sleep(0)
    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        assert fresh.originality_status == "unchecked"

    # 建项目路径仍然会实时检查（退回旧行为）
    _patch_extract(monkeypatch)
    _patch_no_library(monkeypatch)

    async def _search(queries, **_kw):
        return _search_result(queries)

    monkeypatch.setattr(originality_mod, "search_candidates", _search)
    await originality_mod.check_item_originality(
        db_session, item, gate_scope="project",
    )
    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        assert fresh.originality_status == "passed"


# ---------------------------------------------------------------------------
# 6. worker 异常兜底：写 unknown，不停在 unchecked
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_worker_exception_writes_unknown(db_session, monkeypatch):
    run_id = "run_w283_boom"
    await _seed_run(db_session, run_id)
    item = await _seed_item(db_session, run_id=run_id, title="雾中渡口",
                            dedupe_key="w283-boom")

    async def _explode(*_a, **_kw):
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(originality_mod, "check_item_originality", _explode)

    await auto_originality.run_checks_for_run(run_id)

    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        assert fresh.originality_status == "unknown"
        check = (await s.execute(
            select(InspirationOriginalityCheck).where(
                InspirationOriginalityCheck.item_id == item.id,
                InspirationOriginalityCheck.is_current.is_(True),
            )
        )).scalar_one()
        assert check.status == "unknown"
        assert check.error and "auto_check_failed" in check.error


# ---------------------------------------------------------------------------
# 7. 重复条目（已合并）不进自动检查
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_check_skips_duplicate_items(db_session):
    run_id = "run_w283_dup"
    await _seed_run(db_session, run_id)
    canonical = await _seed_item(db_session, run_id=run_id, title="原条目",
                                 dedupe_key="w283-dup-a")
    await _seed_item(db_session, run_id=run_id, title="重复条目",
                     dedupe_key="w283-dup-b", duplicate_of_id=canonical.id)

    ids = await auto_originality.new_item_ids(run_id)
    assert ids == [canonical.id]

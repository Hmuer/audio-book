"""流水线与运行状态机单测（复用 tests/mock_providers.py 的离线 Mock LLM）。

覆盖：端到端入库、阶段耗时、失败不留半成品、来源状态回写、主题去重、
重新生成（superseded）、retry 原地重跑、全局互斥、启动恢复、熔断。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from backend.app.db.session import get_session_factory
from backend.app.db.models import (
    InspirationItem,
    InspirationItemSource,
    InspirationRun,
    InspirationSource,
)
from backend.app.services.inspiration import pipeline
from backend.app.services.inspiration.types import InspirationError, Signal

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _enable_inspiration(monkeypatch):
    """conftest 默认关掉灵感总开关，本文件测 pipeline 状态机，需打开。"""
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)


_TITLE_POOL = (
    "玄幻宗门系统新书登榜",
    "都市复仇打脸短剧破亿",
    "悬疑凶案单元剧口碑走高",
    "玄幻升级流新作霸榜",
)


def _signals(n=4, sid_prefix="a1b2c3d4"):
    """多题材信号：保证 build_cells 至少聚出 3 个不同题材/引擎的格子。"""
    return [
        Signal(
            sid=f"s{i}_{sid_prefix}{i:02d}", title=_TITLE_POOL[i % len(_TITLE_POOL)],
            url=f"https://a.com/{sid_prefix}/{i}",
            excerpt=f"摘录{i}" * 30, source_id=i + 1, source_name=f"src{i + 1}",
            source_type="rss", weight=1.0, published=NOW, fetched_at=NOW,
        )
        for i in range(n)
    ]


async def _fake_collect(signals, statuses_out: dict | None = None, errors=None):
    """返回一个可替换 pipeline.collect_mod.collect_sources 的协程。"""

    async def _collect(sources, *, statuses=None, **kw):
        if statuses is not None and statuses_out is not None:
            statuses.update(statuses_out)
        return list(signals), list(errors or [])

    return _collect


async def _seed_sources(session, n=4):
    for i in range(n):
        session.add(InspirationSource(
            name=f"src{i + 1}", source_type="rss", url=f"https://src{i + 1}.com/rss",
            enabled=True, weight=1.0, config_json="{}", headers_json="{}",
        ))
    await session.commit()


async def _seed_run(session, run_id="run_pipe", *, trigger="manual", status="running",
                    started_at=None, regenerate_from=None, created_at=None,
                    regenerate_reason=None):
    now = started_at or datetime.now(UTC).replace(tzinfo=None)
    session.add(InspirationRun(
        id=run_id, run_date=date(2026, 12, 6), trigger=trigger, status=status,
        stage="collect" if status == "running" else "failed", progress=0,
        started_at=now, created_at=created_at or now, log_tail="",
        regenerate_from_item_id=regenerate_from,
        regenerate_reason=regenerate_reason,
    ))
    await session.commit()


def _use_mock_llm(_isolate_data_dir, monkeypatch):
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])


@pytest.mark.asyncio
async def test_run_pipeline_end_to_end(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session)
    await _seed_run(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect(_signals()))

    item_id = await pipeline.run_pipeline("run_pipe", owner_user_id=None)

    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_pipe")
        assert run.status == "success"
        assert run.stage == "done"
        assert run.progress == 100
        assert run.item_id == item_id
        assert run.signals_fetched == 4
        assert run.signals_after_dedupe == 4
        assert run.finished_at is not None

        # 阶段耗时：六个阶段都有毫秒级耗时（W248 新增 tagging）
        timings = json.loads(run.stage_timings_json)
        assert set(timings) == {"collect", "dedupe", "tagging", "score", "distill", "persist"}
        for stage, v in timings.items():
            assert isinstance(v["elapsed_ms"], int) and v["elapsed_ms"] >= 0, stage

        # 日志尾部：每个阶段至少一条
        log = run.log_tail.splitlines()
        assert any(ln.startswith("[collect]") for ln in log)
        assert any(ln.startswith("[done]") for ln in log)

        item = await s.get(InspirationItem, item_id)
        assert item.genre_major == "玄幻" and item.genre_minor == "东方玄幻"
        assert item.status == "new"
        assert item.recommended_type == "drama"
        # 综合分 = 0.35*80 + 0.30*70 + 0.20*(100-50) + 0.15*80 = 71
        assert item.score_total == 71
        novel_payload = json.loads(item.novel_payload_json)
        # W79：章数/单章字数由模型按内容推断，不再固定 20 / 2500
        assert novel_payload["target_chapters"] != 20
        assert 12 <= novel_payload["target_chapters"] <= 400
        assert 1500 <= novel_payload["words_per_chapter"] <= 4000
        assert len(json.loads(item.novel_payload_json)["theme"]) >= 200

        items = (await s.execute(select(InspirationItem).order_by(InspirationItem.id)
        )).scalars().all()
        assert len(items) == 3, "items_per_run=3 应落 3 条可见条目"
        assert len({i.genre_major for i in items}) == 3, "同轮每题材 ≤1"
        cells = json.loads(run.query_plan_json)
        assert len(cells.get("queries", [])) == 3

        rows = (await s.execute(select(InspirationItemSource).where(
            InspirationItemSource.item_id == item_id).order_by(InspirationItemSource.sort_order)
        )).scalars().all()
        assert len(rows) >= 2, "格子内信号都应落成来源证据"
        assert all(len(r.excerpt) <= 300 for r in rows)
        assert rows[0].sort_order == 0


@pytest.mark.asyncio
async def test_run_pipeline_single_source_succeeds(_isolate_data_dir, db_session, monkeypatch):
    """单来源（所有信号同一 source_id）不再被来源数门槛卡住，仍能生成。"""
    await _seed_sources(db_session, n=1)
    await _seed_run(db_session, "run_single")
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    sigs = _signals(2)
    for sig in sigs:
        sig.source_id = 1
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect(sigs))

    item_id = await pipeline.run_pipeline("run_single", owner_user_id=None)

    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_single")
        assert run.status == "success"
        assert run.stage == "done"
        assert run.item_id == item_id
        item = await s.get(InspirationItem, item_id)
        assert item is not None
        sources = (await s.execute(select(InspirationItemSource).where(
            InspirationItemSource.item_id == item_id
        ))).scalars().all()
        assert len(sources) >= 1, "单来源至少 1 条证据"


@pytest.mark.asyncio
async def test_pipeline_fails_without_half_written_data(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session)
    await _seed_run(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect([]))

    with pytest.raises(InspirationError) as ei:
        await pipeline.run_pipeline("run_pipe", owner_user_id=None)
    assert "没有采集到任何信号" in str(ei.value)

    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_pipe")
        assert run.status == "running", "直接调 run_pipeline 抛错不负责落状态（由 _run_guarded 负责）"
        items = (await s.execute(select(InspirationItem))).scalars().all()
        assert items == [], "失败不留半成品"


@pytest.mark.asyncio
async def test_run_guarded_marks_failed_and_counts_circuit(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session)
    await _seed_run(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect([]))

    await pipeline._run_guarded("run_pipe", None, "")
    assert pipeline.is_running() is False

    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_pipe")
        assert run.status == "failed"
        assert "没有采集到任何信号" in run.error
        timings = json.loads(run.stage_timings_json)
        assert "collect" in timings, "失败阶段也结算耗时"
    assert await pipeline.consecutive_failures() == 1
    assert await pipeline.circuit_open() is False

    # 第二次失败 → 达到阈值 2 → 熔断
    await _seed_run(db_session, "run_pipe2")
    await pipeline._run_guarded("run_pipe2", None, "")
    assert await pipeline.circuit_open() is True

    # 熔断后不允许手动触发
    with pytest.raises(InspirationError) as ei:
        await pipeline.start_run("manual", owner_user_id=None)
    assert "熔断" in str(ei.value)

    # 人工重置后恢复
    await pipeline.reset_circuit()
    assert await pipeline.circuit_open() is False


@pytest.mark.asyncio
async def test_source_status_written_back(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session, n=2)
    await _seed_run(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    statuses = {
        1: {"ok": True, "error": "", "count": 3},
        2: {"ok": False, "error": "HTTP 403", "count": 0, "kind": "http_403"},
    }
    monkeypatch.setattr(
        pipeline.collect_mod, "collect_sources",
        await _fake_collect(_signals(4), statuses_out=statuses),
    )
    await pipeline.run_pipeline("run_pipe", owner_user_id=None)

    async with get_session_factory()() as s:
        ok_row = await s.get(InspirationSource, 1)
        err_row = await s.get(InspirationSource, 2)
        assert ok_row.last_status == "ok" and ok_row.last_error is None and ok_row.last_fetch_at
        assert err_row.last_status == "error" and err_row.last_error == "HTTP 403"
        # W143：自动采集也把失败类型写进来源行；成功清空为 ''
        assert err_row.last_error_kind == "http_403"
        assert (ok_row.last_error_kind or "") == ""


@pytest.mark.asyncio
async def test_topic_dedupe_blocks_repeat(_isolate_data_dir, db_session, monkeypatch):
    """同题材同主题在窗口期内再次生成 → 运行失败（主题去重）。"""
    await _seed_sources(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect(_signals()))

    await _seed_run(db_session, "run_1")
    await pipeline.run_pipeline("run_1", None)
    await _seed_run(db_session, "run_2")
    with pytest.raises(InspirationError) as ei:
        await pipeline.run_pipeline("run_2", None)
    assert "重复" in str(ei.value)

    async with get_session_factory()() as s:
        assert len((await s.execute(select(InspirationItem))).scalars().all()) == 3


@pytest.mark.asyncio
async def test_regenerate_supersedes_old_item(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", await _fake_collect(_signals()))

    await _seed_run(db_session, "run_1")
    old_id = await pipeline.run_pipeline("run_1", None)
    await _seed_run(db_session, "run_2", regenerate_from=old_id,
                    regenerate_reason="人工重做")
    # 重新生成允许同主题（旧条目会被替代）：临时放宽主题去重
    monkeypatch.setattr(pipeline, "_topic_dedupe_keys", _no_keys)
    new_id = await pipeline.run_pipeline("run_2", None)

    async with get_session_factory()() as s:
        old = await s.get(InspirationItem, old_id)
        new = await s.get(InspirationItem, new_id)
        assert old.status == "superseded"
        assert new.status == "new"
        assert new.regenerated_from_id == old_id


@pytest.mark.asyncio
async def test_regenerate_exempts_genre_quota_and_cell_cooling(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W442：重新生成豁免 7 天题材配额与目标格冷却，自动日更路径不变。"""
    await _seed_sources(db_session)
    _use_mock_llm(_isolate_data_dir, monkeypatch)
    monkeypatch.setattr(
        pipeline.collect_mod, "collect_sources", await _fake_collect(_signals()),
    )

    await _seed_run(db_session, "run_1")
    old_id = await pipeline.run_pipeline("run_1", None)
    async with get_session_factory()() as s:
        old = await s.get(InspirationItem, old_id)
        old_genre = old.genre_major or ""
        old_cell = old.demand_cell_id or ""

    # 近 7 天该题材已经 3 条（≥ 配额 2）：正常路径会把这类卡全部拒收
    recent = [
        {
            "id": 900 + i, "title": f"都市旧条目{i}", "logline": "", "theme": "",
            "protagonist_json": {}, "genre_major": "都市", "genre_minor": "都市异能",
            "audience": "male", "demand_cell_id": "manju|L2 主题|都市",
            "hook": "", "rhythm": "", "novel_payload_json": "",
        }
        for i in range(3)
    ]

    async def _recent():
        return recent, {"都市": 3}, {}

    monkeypatch.setattr(pipeline, "_recent_context", _recent)
    monkeypatch.setattr(pipeline, "_topic_dedupe_keys", _no_keys)

    captured: dict = {}
    orig_select = pipeline.cells_target.select_target_cells

    async def _spy(**kw):
        captured.update(kw)
        return await orig_select(**kw)

    monkeypatch.setattr(pipeline.cells_target, "select_target_cells", _spy)

    await _seed_run(
        db_session, "run_2", regenerate_from=old_id, regenerate_reason="人工重做",
    )
    new_id = await pipeline.run_pipeline("run_2", None)

    assert captured.get("exempt_cooling") is True, "选格侧豁免冷却"
    assert captured.get("preferred_cell_id") == (old_cell or None), "沿用原条目目标格"

    async with get_session_factory()() as s:
        new = await s.get(InspirationItem, new_id)
        run = await s.get(InspirationRun, "run_2")
        plan = json.loads(run.query_plan_json or "{}")
        assert new.regenerated_from_id == old_id
        assert new.genre_major == old_genre, "同题材重抽：题材沿用原条目"
        assert plan.get("regen_exempt") is True, "运行详情写明豁免"


async def _no_keys():
    return set()


@pytest.mark.asyncio
async def test_retry_reruns_in_place(_isolate_data_dir, db_session, monkeypatch):
    await _seed_sources(db_session)
    old_started = datetime(2026, 12, 6, 1, 0)
    await _seed_run(db_session, "run_auto", trigger="auto", status="failed", started_at=old_started)

    async def _noop(run_id, owner, pref, **kw):
        return None

    monkeypatch.setattr(pipeline, "_run_guarded", _noop)

    # 非 failed 不能重试
    await _seed_run(db_session, "run_ok", status="success")
    with pytest.raises(InspirationError):
        await pipeline.retry_run("run_ok", owner_user_id=None)

    out = await pipeline.retry_run("run_auto", owner_user_id=None)
    assert out["run_id"] == "run_auto"
    assert pipeline.is_running() is True

    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_auto")
        assert run.status == "running" and run.stage == "collect" and run.progress == 0
        assert run.finished_at is None and run.error is None
        assert run.trigger == "auto", "保留原 trigger"
        assert run.started_at > old_started, "started_at 更新为本次开始时间"
        total = (await s.execute(select(InspirationRun))).scalars().all()
        assert len(total) == 2, "不新增记录"

    # 运行中再次重试 → 互斥
    with pytest.raises(InspirationError) as ei:
        await pipeline.retry_run("run_auto", owner_user_id=None)
    assert "运行中" in str(ei.value)


@pytest.mark.asyncio
async def test_start_run_conflict_and_disabled(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(pipeline, "_current_run_id", "other")
    with pytest.raises(InspirationError) as ei:
        await pipeline.start_run("manual", owner_user_id=None)
    assert "运行中" in str(ei.value)
    monkeypatch.setattr(pipeline, "_current_run_id", None)

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", False)
    with pytest.raises(InspirationError):
        await pipeline.start_run("manual", owner_user_id=None)


@pytest.mark.asyncio
async def test_recover_stale_runs(_isolate_data_dir, db_session):
    fresh = datetime.now(UTC).replace(tzinfo=None)
    await _seed_run(db_session, "run_fresh", started_at=fresh)
    await _seed_run(db_session, "run_old", started_at=datetime(2020, 1, 1))

    # 启动恢复：新进程里所有 running 都是孤儿，即使刚开始也置 failed
    assert await pipeline.recover_stale_runs(startup=True) == 2
    async with get_session_factory()() as s:
        for rid in ("run_fresh", "run_old"):
            run = await s.get(InspirationRun, rid)
            assert run.status == "failed" and "未完成" in run.error

    # 运行期恢复：只处理超过 30 分钟未更新的
    await _seed_run(db_session, "run_fresh2", started_at=fresh)
    await _seed_run(db_session, "run_old2", started_at=datetime(2020, 1, 1))
    assert await pipeline.recover_stale_runs(startup=False) == 1


@pytest.mark.asyncio
async def test_generate_api_returns_409_when_running(_isolate_data_dir, admin_token, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app

    monkeypatch.setattr(pipeline, "_current_run_id", "other")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as c:
        r = await c.post("/api/inspirations/generate", json={"trigger": "manual"})
        assert r.status_code == 409
        assert r.json()["detail"] == "已有生成任务在运行中，请稍候"



# ---------------------------------------------------------------------------
# active_llm_model：读真实激活指针，而非废弃的 ACTIVE_LLM_MODEL
# ---------------------------------------------------------------------------

def _providers_cfg(active_llm: dict | None = None):
    return json.dumps({
        "providers": [
            {"id": "magpie", "label": "Magpie", "enabled": True,
             "api_key": "k", "base_url": "https://magpie.ls-lh.cn/v1",
             "models": [{"id": "group/book", "kind": "llm"}]},
        ],
        "active": {"tts": {}, "llm": active_llm or {}, "image": {}},
    }, ensure_ascii=False)


def test_active_llm_model_prefers_explicit_override(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_LLM_MODEL", "my-custom-model")
    assert pipeline.active_llm_model() == "my-custom-model"


def test_active_llm_model_reads_active_pointer(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_LLM_MODEL", "")
    monkeypatch.setattr(
        cfgmod.settings, "PROVIDERS_CONFIG",
        _providers_cfg({"provider_id": "magpie", "model_id": "group/book"}),
    )
    # 即便废弃的扁平字段仍是 MiniMax-M3，也必须读真实指针
    monkeypatch.setattr(cfgmod.settings, "ACTIVE_LLM_MODEL", "MiniMax-M3")
    assert pipeline.active_llm_model() == "Magpie / group/book"


def test_active_llm_model_empty_without_active(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_LLM_MODEL", "")
    monkeypatch.setattr(cfgmod.settings, "PROVIDERS_CONFIG",
                        _providers_cfg({"provider_id": None, "model_id": None}))
    assert pipeline.active_llm_model() == ""

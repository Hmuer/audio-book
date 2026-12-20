"""来源退避单测：退避曲线 / Retry-After 优先 / 跳过与重置 / 强制重试 / 状态透出。

覆盖 PS 缺口「灵感来源抓取 403/429 没有自动降频」：
- 连续失败 → 指数式推迟（1、2、…、上限 6 个 24h 周期），成功一次清零；
- 429 带 Retry-After（秒数 / HTTP-date）优先按它等待；
- 自动运行跳过退避中的来源，手动触发强制重试并在响应与日志里说明；
- 来源列表多出 consecutive_failures / next_fetch_at / in_backoff / last_error_kind 字段。
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.app.db.models import InspirationRun, InspirationSource
from backend.app.db.session import get_session_factory
from backend.app.services.inspiration import backoff, pipeline
from backend.app.services.inspiration.types import InspirationError, Signal

#: 无时区 UTC（与 DB / pipeline._utcnow() 一致），用于确定性断言
NOW = datetime(2026, 12, 8, 5, 0, 30)
DAY_SECONDS = int(backoff.PERIOD.total_seconds())


@pytest.fixture(autouse=True)
def _enable_inspiration(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)


async def _seed_sources(session, n=2) -> list[int]:
    ids: list[int] = []
    for i in range(n):
        row = InspirationSource(
            name=f"src{i + 1}", source_type="rss", url=f"https://src{i + 1}.com/rss",
            enabled=True, weight=1.0, config_json="{}", headers_json="{}",
        )
        session.add(row)
        await session.flush()
        ids.append(row.id)
    await session.commit()
    return ids


async def _seed_run(session, run_id: str, *, run_date=date(2026, 12, 8)) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(InspirationRun(
        id=run_id, run_date=run_date, trigger="manual", status="running",
        stage="collect", progress=0, started_at=now, created_at=now, log_tail="",
    ))
    await session.commit()


def _signals(n=4):
    return [
        Signal(
            sid=f"s{i}_a1b2c3d4", title=f"玄幻题材信号{i}", url=f"https://a.com/x/{i}",
            excerpt=f"摘录{i}" * 30, source_id=i + 1, source_name=f"src{i + 1}",
            source_type="rss", weight=1.0, published=datetime(2026, 12, 8, 4, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 12, 8, 4, 0, tzinfo=UTC),
        )
        for i in range(n)
    ]


async def _no_recent_context():
    return [], {}, {}


async def _no_keys() -> set[str]:
    return set()


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


# ---------------------------------------------------------------------------
# 纯函数：退避曲线 / Retry-After / 分类
# ---------------------------------------------------------------------------

def test_delay_seconds_exponential_with_cap():
    assert backoff.delay_seconds(1) == DAY_SECONDS
    assert backoff.delay_seconds(2) == 2 * DAY_SECONDS
    assert backoff.delay_seconds(5) == 5 * DAY_SECONDS
    assert backoff.delay_seconds(6) == backoff.MAX_PERIODS * DAY_SECONDS
    assert backoff.delay_seconds(7) == backoff.MAX_PERIODS * DAY_SECONDS, "上限 6 个周期"
    assert backoff.delay_seconds(0) == DAY_SECONDS, "异常入参按第 1 次失败处理"


def test_retry_after_takes_priority_and_clamped():
    # 429 带 Retry-After（120s）→ 优先按它，而不是 3 天
    assert backoff.delay_seconds(3, 120) == 120
    # 过小的 Retry-After 夹到下限，避免立刻重打源站
    assert backoff.delay_seconds(3, 5) == backoff.RETRY_AFTER_MIN
    # 过大的 Retry-After 夹到上限（6 天），避免来源被永久挡死
    assert backoff.delay_seconds(1, 10 ** 9) == backoff.RETRY_AFTER_MAX


def test_parse_retry_after_seconds_and_http_date():
    assert backoff.parse_retry_after("120") == 120
    assert backoff.parse_retry_after(None) is None
    assert backoff.parse_retry_after("") is None
    assert backoff.parse_retry_after("不是时间") is None
    now = datetime(2026, 12, 8, 5, 0, 0)
    assert backoff.parse_retry_after("Tue, 08 Dec 2026 05:01:00 GMT", now=now) == 60


def test_classify_status_and_message():
    assert backoff.classify_status(429) == "http_429"
    assert backoff.classify_status(403) == "http_403"
    assert backoff.classify_status(401) == "http_403"
    assert backoff.classify_status(503) == "http_5xx"
    assert backoff.classify_status(404) == "http_4xx"
    assert backoff.classify_status(None) == "other"
    assert backoff.classify_message("SourceFetchError: HTTP 429") == "http_429"
    assert backoff.classify_message("httpx.ReadTimeout: timed out") == "timeout"
    assert backoff.classify_message("域名解析失败：x") == "network"
    assert backoff.classify_message("莫名其妙") == "other"


def test_clean_entry_rejects_garbage():
    assert backoff._clean_entry("x") is None
    assert backoff._clean_entry({"failures": 0}) is None
    assert backoff._clean_entry({"failures": 2}) is None, "缺下次可抓时间无法判断退避"
    ok = backoff._clean_entry({"failures": 2, "next_at": "2026-12-10T05:00:00", "kind": "http_429"})
    assert ok is not None and ok["failures"] == 2 and ok["kind"] == "http_429"


# ---------------------------------------------------------------------------
# 采集层：结构化失败（kind / status / retry_after）
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status_code: int, headers: dict | None = None, content: bytes = b""):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content

    def json(self):
        return {}


class _Client:
    async def get(self, *a, **kw):
        return _Resp(429)

    async def post(self, *a, **kw):
        return _Resp(429)


def _source(sid: int, source_type: str = "html") -> dict:
    return {
        "id": sid, "name": f"源{sid}", "source_type": source_type,
        "url": "https://example.com/rank", "weight": 1.0, "enabled": True,
        "config_json": '{"item_selector": "li"}', "headers_json": "{}",
    }


@pytest.mark.asyncio
async def test_collect_429_reports_kind_and_retry_after(monkeypatch):
    import backend.app.services.inspiration.collect as collect

    async def _fake_safe_get(client, url, *, headers=None, timeout=None, max_redirects=5):
        return _Resp(429, headers={"retry-after": "90"})

    monkeypatch.setattr(collect, "_safe_get", _fake_safe_get)
    statuses: dict[int, dict] = {}
    signals, errors = await collect.collect_sources([_source(7)], statuses=statuses)

    assert signals == []
    assert len(errors) == 1 and "429" in errors[0]["error"]
    assert errors[0]["kind"] == "http_429"
    assert statuses[7]["ok"] is False
    assert statuses[7]["kind"] == "http_429"
    assert statuses[7]["retry_after"] == 90, "Retry-After 必须传到退避层"


@pytest.mark.asyncio
async def test_collect_timeout_classified(monkeypatch):
    import httpx

    import backend.app.services.inspiration.collect as collect

    async def _boom(client, url, *, headers=None, timeout=None, max_redirects=5):
        raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(collect, "_safe_get", _boom)
    statuses: dict[int, dict] = {}
    signals, errors = await collect.collect_sources([_source(8, "rss")], statuses=statuses)
    assert signals == []
    assert statuses[8]["kind"] == "timeout"
    assert statuses[8]["retry_after"] is None


# ---------------------------------------------------------------------------
# 状态读写：失败累计 / 成功重置 / 持久化
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_record_failure_then_success_resets(db_session):
    ids = await _seed_sources(db_session, n=2)

    # 第 1 次失败 → 推迟 1 个周期
    state = await backoff.record(
        {ids[0]: {"ok": False, "error": "HTTP 403", "kind": "http_403"}}, now=NOW,
    )
    entry = state[str(ids[0])]
    assert entry["failures"] == 1
    assert entry["kind"] == "http_403"
    assert entry["next_at"] == (NOW + timedelta(hours=24)).isoformat(timespec="seconds")

    # 持久化：重新读取（等价进程重启后仍生效）
    reloaded = await backoff.load_state()
    assert reloaded[str(ids[0])]["failures"] == 1
    assert str(ids[1]) not in reloaded, "成功来源不写状态"

    # 第 2 次失败 → 累计；429 的 Retry-After 优先（3600s < 2 天）
    state2 = await backoff.record(
        {ids[0]: {"ok": False, "error": "HTTP 429", "kind": "http_429", "retry_after": 3600}},
        now=NOW,
    )
    entry2 = state2[str(ids[0])]
    assert entry2["failures"] == 2
    assert entry2["next_at"] == (NOW + timedelta(seconds=3600)).isoformat(timespec="seconds")

    # 成功一次 → 清零
    state3 = await backoff.record({ids[0]: {"ok": True, "error": ""}}, now=NOW)
    assert str(ids[0]) not in state3
    assert await backoff.load_state() == {}


@pytest.mark.asyncio
async def test_record_infers_kind_from_text(db_session):
    """兼容只带 error 文本的 statuses（历史/手写调用）：从 'HTTP 429' 兜底分类。"""
    ids = await _seed_sources(db_session, n=1)
    state = await backoff.record({ids[0]: {"ok": False, "error": "HTTP 429"}}, now=NOW)
    assert state[str(ids[0])]["kind"] == "http_429"


@pytest.mark.asyncio
async def test_record_prunes_deleted_source(db_session):
    ids = await _seed_sources(db_session, n=2)
    await backoff.record({ids[0]: {"ok": False, "error": "HTTP 403"}}, now=NOW)
    await backoff.record({ids[1]: {"ok": False, "error": "HTTP 403"}}, now=NOW)
    # 删掉来源 1 → 下次写入时清理它的残留状态
    from sqlalchemy import delete
    await db_session.execute(delete(InspirationSource).where(InspirationSource.id == ids[0]))
    await db_session.commit()
    await backoff.record({ids[1]: {"ok": False, "error": "HTTP 403"}}, now=NOW)
    assert str(ids[0]) not in await backoff.load_state()


@pytest.mark.asyncio
async def test_split_by_backoff_filters_and_expires(db_session):
    ids = await _seed_sources(db_session, n=2)
    await backoff.record({ids[0]: {"ok": False, "error": "HTTP 403", "kind": "http_403"}}, now=NOW)
    sources = [{"id": ids[0], "name": "站点A"}, {"id": ids[1], "name": "站点B"}]

    available, blocked = await backoff.split_by_backoff(sources, now=NOW + timedelta(hours=1))
    assert [s["id"] for s in available] == [ids[1]]
    assert [(s["id"], st["failures"]) for s, st in blocked] == [(ids[0], 1)]

    # 退避到期 → 重新可抓
    available2, blocked2 = await backoff.split_by_backoff(sources, now=NOW + timedelta(hours=25))
    assert [s["id"] for s in available2] == [ids[0], ids[1]]
    assert blocked2 == []


@pytest.mark.asyncio
async def test_clear_source_after_manual_test(db_session):
    ids = await _seed_sources(db_session, n=1)
    await backoff.record({ids[0]: {"ok": False, "error": "HTTP 403"}}, now=NOW)
    assert await backoff.clear_source(ids[0]) is True
    assert await backoff.load_state() == {}
    assert await backoff.clear_source(ids[0]) is False, "无状态时返回 False"


# ---------------------------------------------------------------------------
# 流水线：退避跳过 / 强制重试 / 全退避
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_skips_backoff_source(_isolate_data_dir, db_session, monkeypatch):
    ids = await _seed_sources(db_session, n=2)
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    monkeypatch.setattr(pipeline, "_topic_dedupe_keys", _no_keys)
    # 本用例只测退避，不受跨天去重影响（两轮返回同一批信号）
    monkeypatch.setattr(pipeline, "_recent_context", _no_recent_context)

    calls: list[list[int]] = []

    async def _collect(sources, *, statuses=None, **kw):
        calls.append([s["id"] for s in sources])
        for src in sources:
            if len(calls) == 1 and src["id"] == ids[0]:
                statuses[src["id"]] = {
                    "ok": False, "error": "SourceFetchError: HTTP 403",
                    "kind": "http_403", "retry_after": None, "count": 0,
                }
            else:
                statuses[src["id"]] = {"ok": True, "error": "", "count": 4}
        return _signals(), []

    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", _collect)

    # 第 1 轮：两个来源都抓，来源 1 失败 → 进入退避
    await _seed_run(db_session, "run_b1")
    await pipeline.run_pipeline("run_b1", None)
    assert calls == [[ids[0], ids[1]]]
    state = await backoff.load_state()
    assert str(ids[0]) in state and str(ids[1]) not in state

    # 第 2 轮（自动）：来源 1 被跳过，只抓来源 2
    await _seed_run(db_session, "run_b2")
    await pipeline.run_pipeline("run_b2", None)
    assert calls[1] == [ids[1]], "退避中的来源不得再发起请求"
    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_b2")
        assert "退避跳过" in run.log_tail, "运行日志要区分退避跳过与抓取失败"
        assert "失败源 0" in run.log_tail


@pytest.mark.asyncio
async def test_manual_force_bypasses_backoff(_isolate_data_dir, db_session, monkeypatch):
    ids = await _seed_sources(db_session, n=2)
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    monkeypatch.setattr(pipeline, "_topic_dedupe_keys", _no_keys)
    monkeypatch.setattr(pipeline, "_recent_context", _no_recent_context)

    calls: list[list[int]] = []

    async def _collect(sources, *, statuses=None, **kw):
        calls.append([s["id"] for s in sources])
        for src in sources:
            # 来源 1 第 1 轮始终失败，其余一律成功
            if src["id"] == ids[0] and len(calls) == 1:
                statuses[src["id"]] = {"ok": False, "error": "HTTP 403", "kind": "http_403"}
            else:
                statuses[src["id"]] = {"ok": True, "error": "", "count": 4}
        return _signals(), []

    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", _collect)

    await _seed_run(db_session, "run_f1")
    await pipeline.run_pipeline("run_f1", None)
    assert str(ids[0]) in await backoff.load_state()

    # 手动触发 force=True → 两个来源都强制重试
    await _seed_run(db_session, "run_f2")
    await pipeline.run_pipeline("run_f2", None, force=True)
    assert calls[1] == [ids[0], ids[1]], "手动触发必须绕过退避"
    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_f2")
        assert "强制重试" in run.log_tail
    # 强制重试成功后 → 退避清零
    assert str(ids[0]) not in await backoff.load_state()


@pytest.mark.asyncio
async def test_all_sources_in_backoff_fails_with_clear_message(
    _isolate_data_dir, db_session, monkeypatch,
):
    ids = await _seed_sources(db_session, n=2)
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    await backoff.record(
        {
            ids[0]: {"ok": False, "error": "HTTP 403", "kind": "http_403"},
            ids[1]: {"ok": False, "error": "HTTP 429", "kind": "http_429"},
        },
        now=datetime.now(UTC).replace(tzinfo=None),
    )

    async def _never_called(*a, **kw):  # 退避中不应发起任何抓取
        raise AssertionError("所有来源退避时不应调用 collect_sources")

    monkeypatch.setattr(pipeline.collect_mod, "collect_sources", _never_called)

    await _seed_run(db_session, "run_b_all")
    with pytest.raises(InspirationError) as ei:
        await pipeline.run_pipeline("run_b_all", None)
    assert "退避" in str(ei.value)


# ---------------------------------------------------------------------------
# API：状态透出 / 强制重试说明 / 测试抓取清退避
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sources_list_exposes_backoff_fields(_isolate_data_dir, admin_token, db_session):
    ids = await _seed_sources(db_session, n=1)
    await backoff.record(
        {ids[0]: {"ok": False, "error": "HTTP 429", "kind": "http_429", "retry_after": 3600}},
    )
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/sources")
        assert r.status_code == 200
        item = r.json()["items"][0]
        # 新增字段
        assert item["consecutive_failures"] == 1
        assert item["in_backoff"] is True
        assert item["last_error_kind"] == "http_429"
        assert item["next_fetch_at"], "下次可抓时间必须透出"
        # 既有字段不破坏
        for key in (
            "id", "name", "source_type", "url", "weight", "enabled",
            "config_json", "headers_json", "last_fetch_at", "last_status",
            "last_error", "created_at", "updated_at",
        ):
            assert key in item


@pytest.mark.asyncio
async def test_generate_reports_forced_sources(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.api import inspiration_routes

    ids = await _seed_sources(db_session, n=1)
    await backoff.record({ids[0]: {"ok": False, "error": "HTTP 403", "kind": "http_403"}})

    seen: dict = {}

    async def _ok(*a, **kw):
        seen.update(kw)
        return {"run_id": "run_force", "started_at": "2026-12-08T05:00:00"}

    monkeypatch.setattr(inspiration_routes.pipeline, "start_run", _ok)
    async with _client(admin_token) as c:
        r = await c.post("/api/inspirations/generate", json={})
        assert r.status_code == 202
        body = r.json()
        assert body["run_id"] == "run_force"
        assert body["backoff_bypassed"][0]["id"] == ids[0]
        assert "退避" in body["backoff_notice"]
        assert "强制重试" in body["backoff_notice"]
    assert seen.get("force") is True, "手动触发必须带 force=True"


@pytest.mark.asyncio
async def test_source_test_success_clears_backoff(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.api import inspiration_routes

    ids = await _seed_sources(db_session, n=1)
    await backoff.record({ids[0]: {"ok": False, "error": "HTTP 403", "kind": "http_403"}})

    async def _fake(*a, **kw):
        return [
            Signal(sid="s0", title="标题", url="https://a.com/1", excerpt="",
                   source_id=ids[0], source_name="x", source_type="rss",
                   fetched_at=datetime.now(UTC)),
        ], []

    monkeypatch.setattr(inspiration_routes.collect_mod, "collect_sources", _fake)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/sources/{ids[0]}/test")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["backoff_cleared"] is True
    assert await backoff.load_state() == {}, "手动测通后应清掉退避，让下轮自动运行纳入"


# ---------------------------------------------------------------------------
# W139：网关侧失败（搜索工具没执行 / 无来源 / 上游配额）不累计失败次数
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gateway_side_failure_does_not_inflate_backoff(db_session):
    ids = await _seed_sources(db_session, n=1)
    # 两次真失败（timeout）→ 2 次、48 小时
    for _ in range(2):
        await backoff.record(
            {ids[0]: {"ok": False, "error": "ReadTimeout", "kind": "timeout"}}, now=NOW,
        )
    st = (await backoff.load_state())[str(ids[0])]
    assert st["failures"] == 2
    assert st["next_at"] == (NOW + timedelta(hours=48)).isoformat(timespec="seconds")

    # 网关侧失败：不累计次数，只给短间隔重试（避免一次上游故障把来源推到 6 天）
    for kind in backoff.GATEWAY_SIDE_KINDS:
        await backoff.record(
            {ids[0]: {"ok": False, "error": "magpie 未执行 web_search", "kind": kind}},
            now=NOW,
        )
    st2 = (await backoff.load_state())[str(ids[0])]
    assert st2["failures"] == 2, "网关侧失败不得累计失败次数"
    assert st2["next_at"] == (NOW + timedelta(
        seconds=backoff.PROVIDER_RETRY_SECONDS)).isoformat(timespec="seconds")
    assert st2["kind"] in backoff.GATEWAY_SIDE_KINDS


@pytest.mark.asyncio
async def test_gateway_side_failure_from_zero_keeps_zero(db_session):
    ids = await _seed_sources(db_session, n=1)
    state = await backoff.record(
        {ids[0]: {"ok": False, "error": "配额耗尽", "kind": "provider_quota"}}, now=NOW,
    )
    assert state[str(ids[0])]["failures"] == 0, "上游配额问题不应算该来源的连续失败"
    assert state[str(ids[0])]["delay_seconds"] == backoff.PROVIDER_RETRY_SECONDS


@pytest.mark.asyncio
async def test_real_failure_after_gateway_failure_still_escalates(db_session):
    """先网关侧失败、再真失败：失败计数从 0 起算，不被网关侧失败加码。"""
    ids = await _seed_sources(db_session, n=1)
    await backoff.record({ids[0]: {"ok": False, "error": "x", "kind": "no_tool_call"}}, now=NOW)
    await backoff.record({ids[0]: {"ok": False, "error": "x", "kind": "timeout"}}, now=NOW)
    st = (await backoff.load_state())[str(ids[0])]
    assert st["failures"] == 1
    assert st["next_at"] == (NOW + timedelta(hours=24)).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# W423：0 结果不是故障（不累计连续失败次数）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_record_zero_results_does_not_accumulate(db_session):
    """`no_results` 只按短间隔重试：否则越没结果越不抓（24h → 6 天）。"""
    ids = await _seed_sources(db_session, n=1)
    statuses = {ids[0]: {
        "ok": False, "kind": "no_results", "error": "SearXNG 全部查询无结果（上游还没收录这些词）",
    }}

    state = await backoff.record(statuses, now=NOW)
    entry = state[str(ids[0])]
    assert entry["kind"] == "no_results"
    assert entry["failures"] == 0, "0 结果不累计连续失败次数"
    assert entry["delay_seconds"] == backoff.ZERO_RESULT_RETRY_SECONDS
    assert entry["next_at"] == (
        NOW + timedelta(seconds=backoff.ZERO_RESULT_RETRY_SECONDS)
    ).isoformat(timespec="seconds")

    # 连续第二轮 0 结果：仍不累计
    state2 = await backoff.record(statuses, now=NOW)
    assert state2[str(ids[0])]["failures"] == 0
    assert state2[str(ids[0])]["delay_seconds"] == backoff.ZERO_RESULT_RETRY_SECONDS

    # 之后真故障（超时）才按普通失败累计 → 1 个周期
    state3 = await backoff.record(
        {ids[0]: {"ok": False, "kind": "timeout", "error": "ConnectTimeout: "}}, now=NOW,
    )
    assert state3[str(ids[0])]["failures"] == 1
    assert state3[str(ids[0])]["delay_seconds"] == DAY_SECONDS


@pytest.mark.asyncio
async def test_record_zero_results_keeps_previous_failures(db_session):
    """已有一条失败记录时，0 结果不叠加、也不清零（保留既有计数供排查）。"""
    ids = await _seed_sources(db_session, n=1)
    await backoff.record({ids[0]: {"ok": False, "kind": "http_403", "error": "HTTP 403"}}, now=NOW)
    state = await backoff.record(
        {ids[0]: {"ok": False, "kind": "no_results", "error": "无结果"}}, now=NOW,
    )
    assert state[str(ids[0])]["failures"] == 1
    assert state[str(ids[0])]["delay_seconds"] == backoff.ZERO_RESULT_RETRY_SECONDS

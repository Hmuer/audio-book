"""W288：unknown 的显式重查入口 + unknown 证据的 error 归因。

锁住的契约（见 README「原创重查」）：
- 只有有效结论是 unknown/unchecked 的条目可以重查；blocked/review 一律 409，
  且**不发起外部检索**；
- 有人工证据的条目一律 409，人工结论不被机器覆盖；
- 同一进程内并发重查 409，60 秒内重复重查 429；
- 重查写新证据（旧行 is_current=0），返回体字段齐全；
- 候选不足的 unknown 证据 error 里必须有 `insufficient_candidates:<可用>/<总>`;
- owner 隔离：别人的条目 403，不存在 404。
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture(autouse=True)
def _clean_recheck_state():
    from backend.app.api import inspiration_routes as routes
    routes.reset_recheck_state()
    yield
    routes.reset_recheck_state()


async def _seed_item(db_session, **overrides):
    from backend.app.db.models import InspirationItem

    base = dict(
        owner_user_id=1, run_id="run_w288", item_date=date(2026, 12, 17),
        title="测试作品", logline="一句话卖点", recommended_type="drama",
        audience="male", genre_major="现实", genre_minor="都市",
        theme="主题", hook="钩子", dedupe_key=f"w288-{id(overrides)}",
        status="new", created_at=_now(), updated_at=_now(),
    )
    base.update(overrides)
    item = InspirationItem(**base)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


def _check(
    item_id: int, *, status: str = "unknown", risk: str = "unknown",
    is_current: bool = True, manual: bool = False,
    hits: list | None = None,
) -> "object":
    from backend.app.db.models import InspirationOriginalityCheck

    if hits is None:
        hits = [{"url": f"https://x/{i}", "title": "旧候选", "platform": "起点",
                 "excerpt": "无关剧情", "matched_elements": []}
                for i in range(2)]
    if manual:
        hits = [{
            "manual": True, "title": "人工命中", "platform": "起点",
            "url": "https://x/manual", "matched_elements": ["E1", "E3", "E4"],
        }]
    return InspirationOriginalityCheck(
        item_id=item_id, gate_scope="manual" if manual else "auto",
        checked_at=_now(), status=status, risk_level=risk,
        score=3.0 if status == "blocked" else 0.0,
        elements_hash="h-old", elements_json=json.dumps(
            {"title_core": "旧要素"}, ensure_ascii=False),
        queries_json=json.dumps(
            [{"layer": "L1", "query": f"q{i}", "ok": True, "result_count": 0}
             for i in range(6)], ensure_ascii=False),
        hits_json=json.dumps(hits, ensure_ascii=False),
        model="w250-manual" if manual else "test-model",
        prompt_version="w250" if manual else "orig-v1",
        latency_ms=1000, error=None if manual else "旧结论",
        is_current=is_current,
    )


class _FakeLLM:
    def __init__(self):
        self.calls = 0

    async def chat_structured(self, prompt, output_schema, **_kw):
        from backend.app.services.inspiration import originality as o
        self.calls += 1
        if output_schema is o.OriginalityElements:
            return o.OriginalityElements(
                title_core="全新核心", protagonist_identity="无关身份",
                core_conflict="无关冲突", world_rule="无关规则",
                key_prop="无关道具", unique_combination="无关组合",
            )
        raise AssertionError("无重合候选时不应调用判定 LLM")


class _Searcher:
    """默认 3 条互不相干的可用候选 -> passed/low。"""

    def __init__(self, *, usable: int = 3, delay: float = 0.0,
                 result_counts: list[int] | None = None):
        self.calls = 0
        self.usable = usable
        self.delay = delay
        self.result_counts = result_counts or ([3] * 6)

    async def __call__(self, queries):
        from backend.app.services.inspiration import originality as o
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        cands = [
            o.Candidate(url=f"https://new/{i}", title=f"无关作品{i}",
                        platform="起点", excerpt="完全无关的剧情描述。",
                        fetched_at=_now())
            for i in range(self.usable)
        ]
        return o.SearchResult(
            candidates=cands,
            queries=[
                {"layer": "L1", "query": f"q{i}", "ok": True,
                 "result_count": int(self.result_counts[i])}
                for i in range(6)
            ],
        )


def _patch_search(monkeypatch, *, usable: int = 3, delay: float = 0.0,
                  result_counts: list[int] | None = None) -> _Searcher:
    from backend.app.services.inspiration import originality as o
    searcher = _Searcher(usable=usable, delay=delay, result_counts=result_counts)
    monkeypatch.setattr(o, "search_candidates", searcher)
    monkeypatch.setattr(o, "get_llm", lambda: _FakeLLM())
    return searcher


async def _rows(item_id: int):
    from backend.app.db.models import InspirationOriginalityCheck
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        return (await s.execute(
            select(InspirationOriginalityCheck)
            .where(InspirationOriginalityCheck.item_id == item_id)
            .order_by(InspirationOriginalityCheck.id)
        )).scalars().all()


# ---------------------------------------------------------------------------
# 正常重查
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_recheck_unknown_writes_new_current(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    item = await _seed_item(db_session, originality_status="unknown",
                            dedupe_key="w288-ok")
    old = _check(item.id)
    db_session.add(old)
    await db_session.commit()
    await db_session.refresh(old)

    searcher = _patch_search(monkeypatch, usable=3)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) >= {
        "originality_status", "risk_level", "check_id", "elapsed_ms", "candidates",
    }
    assert body["originality_status"] == "passed"
    assert body["risk_level"] == "low"
    assert body["candidates"] == 3
    assert body["gate_scope"] == "recheck"
    assert searcher.calls == 1

    rows = await _rows(item.id)
    assert len(rows) == 2
    assert [x.is_current for x in rows] == [False, True]
    assert rows[1].status == "passed" and rows[1].gate_scope == "recheck"
    assert rows[1].id == body["check_id"]

    from backend.app.db.models import InspirationItem
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        fresh = await s.get(InspirationItem, item.id)
        assert fresh.originality_status == "passed"


@pytest.mark.asyncio
async def test_recheck_blocked_writes_new_current(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    """重查也可以升级风险：unknown -> blocked 必须落库并成为有效结论。"""
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, originality_status="unknown",
                            dedupe_key="w288-raise")
    db_session.add(_check(item.id))
    await db_session.commit()

    class _HighSearcher(_Searcher):
        async def __call__(self, queries):
            self.calls += 1
            excerpt = "主角身份甲，核心冲突乙，世界规则丙。"
            return o.SearchResult(
                candidates=[o.Candidate(
                    url=f"https://hit/{i}", title="命中作品", platform="起点",
                    excerpt=excerpt, fetched_at=_now()) for i in (1, 2, 3)],
                queries=[{"layer": "L1", "query": f"q{i}", "ok": True,
                          "result_count": 3} for i in range(6)],
            )

    class _HighLLM(_FakeLLM):
        async def chat_structured(self, prompt, output_schema, **_kw):
            if output_schema is o.OriginalityElements:
                return o.OriginalityElements(
                    title_core="核心", protagonist_identity="主角身份甲",
                    core_conflict="核心冲突乙", world_rule="世界规则丙",
                    key_prop="关键道具丁", unique_combination="独特组合戊",
                )
            if output_schema is o.JudgeResult:
                return o.JudgeResult(candidates=[o.HitVerdict(
                    url="https://hit/1", title="命中作品",
                    matched_elements=["E1", "E3", "E4"],
                    evidence=[
                        o.QuoteItem(element="E1", quote="主角身份甲"),
                        o.QuoteItem(element="E3", quote="核心冲突乙"),
                        o.QuoteItem(element="E4", quote="世界规则丙"),
                    ], risk="high", reason="同要素",
                )])
            raise AssertionError(output_schema)

    searcher = _HighSearcher()
    monkeypatch.setattr(o, "search_candidates", searcher)
    monkeypatch.setattr(o, "get_llm", lambda: _HighLLM())
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
    assert r.status_code == 200, r.text
    assert r.json()["originality_status"] == "blocked"
    assert r.json()["risk_level"] == "high"
    rows = await _rows(item.id)
    assert [x.is_current for x in rows] == [False, True] and rows[1].status == "blocked"


# ---------------------------------------------------------------------------
# 拒绝路径：不重查、不写证据、不打外部检索
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "review"])
async def test_recheck_rejects_blocked_and_review_without_search(
    state, _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    item = await _seed_item(db_session, originality_status=state,
                            dedupe_key=f"w288-{state}")
    db_session.add(_check(item.id, status=state,
                          risk="high" if state == "blocked" else "medium"))
    await db_session.commit()
    before = await _rows(item.id)

    searcher = _patch_search(monkeypatch)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "ORIGINALITY_RECHECK_NOT_ALLOWED"
    assert detail["reason"] == "status_not_recheckable"
    assert detail["originality_status"] == state
    assert searcher.calls == 0
    assert len(await _rows(item.id)) == len(before)


@pytest.mark.asyncio
async def test_recheck_rejects_manual_evidence_without_search(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    item = await _seed_item(db_session, originality_status="passed",
                            dedupe_key="w288-manual")
    manual = _check(item.id, status="passed", risk="low", manual=True)
    db_session.add(manual)
    await db_session.commit()
    await db_session.refresh(manual)

    searcher = _patch_search(monkeypatch)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "ORIGINALITY_RECHECK_NOT_ALLOWED"
    assert detail["reason"] == "manual_evidence"
    assert detail["check_id"] == manual.id
    assert searcher.calls == 0
    rows = await _rows(item.id)
    assert len(rows) == 1 and rows[0].is_current


@pytest.mark.asyncio
async def test_recheck_duplicate_entry_rejected(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    canonical = await _seed_item(db_session, dedupe_key="w288-canon")
    dup = await _seed_item(db_session, duplicate_of_id=canonical.id,
                           originality_status="unknown", dedupe_key="w288-dup")
    db_session.add(_check(dup.id))
    await db_session.commit()

    searcher = _patch_search(monkeypatch)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{dup.id}/originality/recheck")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "ITEM_DUPLICATE"
    assert searcher.calls == 0


# ---------------------------------------------------------------------------
# 并发 / 限频
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_recheck_concurrent_second_gets_409(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    item = await _seed_item(db_session, originality_status="unknown",
                            dedupe_key="w288-conc")
    db_session.add(_check(item.id))
    await db_session.commit()

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowSearcher(_Searcher):
        async def __call__(self, queries):
            self.calls += 1
            started.set()
            await release.wait()
            cands = [
                o.Candidate(url=f"https://new/{i}", title=f"无关作品{i}",
                            platform="起点", excerpt="完全无关的剧情描述。",
                            fetched_at=_now())
                for i in range(3)
            ]
            return o.SearchResult(
                candidates=cands,
                queries=[{"layer": "L1", "query": f"q{i}", "ok": True,
                          "result_count": 3} for i in range(6)],
            )

    searcher = _SlowSearcher()
    from backend.app.services.inspiration import originality as o
    monkeypatch.setattr(o, "search_candidates", searcher)
    monkeypatch.setattr(o, "get_llm", lambda: _FakeLLM())

    async with _client(admin_token) as c:
        first = asyncio.create_task(
            c.post(f"/api/inspirations/{item.id}/originality/recheck"))
        await asyncio.wait_for(started.wait(), timeout=5)
        second = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
        assert second.status_code == 409, second.text
        assert second.json()["detail"]["code"] == "ORIGINALITY_RECHECK_IN_PROGRESS"
        release.set()
        r1 = await asyncio.wait_for(first, timeout=5)
        assert r1.status_code == 200, r1.text
    assert searcher.calls == 1


@pytest.mark.asyncio
async def test_recheck_within_60s_returns_429(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    item = await _seed_item(db_session, originality_status="unknown",
                            dedupe_key="w288-rate")
    db_session.add(_check(item.id))
    await db_session.commit()

    # 第一次重查仍判 unknown（候选 0 条），条目保持可重查状态
    searcher = _patch_search(monkeypatch, usable=0, result_counts=[0] * 6)
    async with _client(admin_token) as c:
        r1 = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
        assert r1.status_code == 200, r1.text
        assert r1.json()["originality_status"] == "unknown"

        r2 = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
        assert r2.status_code == 429, r2.text
        detail = r2.json()["detail"]
        assert detail["code"] == "ORIGINALITY_RECHECK_TOO_FREQUENT"
        assert detail["retry_after_seconds"] >= 1
        assert r2.headers.get("Retry-After")
    assert searcher.calls == 1


# ---------------------------------------------------------------------------
# unknown 的 error 归因
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unknown_error_has_insufficient_candidates(db_session, monkeypatch):
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, dedupe_key="w288-err")
    searcher = _Searcher(usable=2, result_counts=[5, 0, 0, 0, 0, 0])
    monkeypatch.setattr(o, "search_candidates", searcher)
    # 直接调 service，避免走 API 的其它前置
    check = await o.check_item_originality(
        db_session, item, gate_scope="recheck", refresh=True,
        llm=_FakeLLM(), searcher=searcher,
    )
    assert check.status == "unknown"
    assert "insufficient_candidates:2/5" in (check.error or "")
    assert "zero_result_queries=5/6" in (check.error or "")


@pytest.mark.asyncio
async def test_recheck_unchecked_item_without_evidence(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    """从没检查过的条目（unchecked、无证据行）同样可以重查。"""
    item = await _seed_item(db_session, originality_status="unchecked",
                            dedupe_key="w288-unchecked")
    searcher = _patch_search(monkeypatch, usable=3)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/originality/recheck")
    assert r.status_code == 200, r.text
    assert r.json()["originality_status"] == "passed"
    assert searcher.calls == 1


@pytest.mark.asyncio
async def test_refresh_bypasses_reuse_window(db_session, monkeypatch):
    """refresh=True 必须跳过 24h 复用，否则重查等于原地踏步（W288 死路根因）。"""
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, originality_status="unknown",
                            dedupe_key="w288-refresh")
    elements = o.OriginalityElements(
        title_core="全新核心", protagonist_identity="无关身份",
        core_conflict="无关冲突", world_rule="无关规则",
        key_prop="无关道具", unique_combination="无关组合",
    )
    old = _check(item.id)
    old.elements_hash = o.elements_hash(elements)
    db_session.add(old)
    await db_session.commit()
    await db_session.refresh(old)

    searcher = _Searcher(usable=3)
    monkeypatch.setattr(o, "search_candidates", searcher)
    monkeypatch.setattr(o, "get_llm", lambda: _FakeLLM())

    reused = await o.check_item_originality(
        db_session, item, gate_scope="auto", llm=_FakeLLM(), searcher=searcher)
    assert reused.id == old.id and searcher.calls == 0  # 默认仍复用
    fresh = await o.check_item_originality(
        db_session, item, gate_scope="recheck", refresh=True,
        llm=_FakeLLM(), searcher=searcher)
    assert searcher.calls == 1
    assert fresh.id != old.id and fresh.status == "passed"
    assert fresh.is_current and not old.is_current


# ---------------------------------------------------------------------------
# 权限隔离
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_recheck_owner_isolation(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.db.models import User
    from backend.app.services.auth import create_access_token, hash_password

    await _seed_item(db_session, dedupe_key="w288-owner-other")  # owner=1
    other = User(username="w288_other", password_hash=hash_password("pw123456"),
                 is_active=True, must_change_password=False)
    db_session.add(other)
    await db_session.commit()
    token, _ = create_access_token("w288_other")

    searcher = _patch_search(monkeypatch)
    async with _client(token) as c:
        r = await c.post("/api/inspirations/1/originality/recheck")
        assert r.status_code == 403, r.text
        r2 = await c.post("/api/inspirations/999999/originality/recheck")
        assert r2.status_code == 404, r2.text
    assert searcher.calls == 0

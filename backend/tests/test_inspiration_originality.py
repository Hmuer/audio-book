"""W250 B/D：原创闸门（三通道、复用、判定、拦截）与存量语义单测。"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaProject,
    InspirationItem,
    InspirationOriginalityCheck,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _item_dict(item_id: int, **overrides) -> dict:
    base = {
        "id": item_id,
        "title": f"作品{item_id}",
        "logline": "一句话卖点",
        "theme": "主题",
        "genre_major": "玄幻",
        "genre_minor": "东方玄幻",
        "protagonist_json": json.dumps({
            "identity": "宗门弃徒", "desire": "翻身", "obstacle": "被逐出师门",
            "golden_finger": "会说话的猪",
        }, ensure_ascii=False),
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 纯规则：三通道 / 阈值 / 判定表
# ---------------------------------------------------------------------------

def test_library_three_channels():
    from backend.app.services.inspiration import originality as o

    base = _item_dict(1, title="天庭备用功力")
    # 标题通道 ≥0.85
    same_title = _item_dict(2, title="天庭备用功力",
                            protagonist_json="{}")
    m = o.find_library_matches(base, [same_title])
    assert m and "title" in m[0]["channels"]
    # logline/theme 文本通道 ≥0.65
    same_text = _item_dict(3, title="完全不同的标题", logline="一句话卖点",
                           theme="主题", protagonist_json="{}")
    m = o.find_library_matches(base, [same_text])
    assert m and "text" in m[0]["channels"]
    # 要素重合 ≥3（标题/文本都不同）
    same_elem = _item_dict(
        4, title="另一个名字", logline="完全不同的一句话", theme="另一个主题",
        protagonist_json=json.dumps({
            "identity": "宗门弃徒", "desire": "翻身", "obstacle": "被逐出师门",
            "golden_finger": "会说话的猪",
        }, ensure_ascii=False),
    )
    m = o.find_library_matches(base, [same_elem])
    assert m and "elements" in m[0]["channels"]
    assert len(m[0]["matched_elements"]) >= 3


def test_element_hash_stable_and_changes_with_elements():
    from backend.app.services.inspiration import originality as o

    a = o.OriginalityElements(title_core="甲", protagonist_identity="弃徒")
    b = o.OriginalityElements(title_core="乙", protagonist_identity="弃徒")
    assert o.elements_hash(a) == o.elements_hash(a)
    assert o.elements_hash(a) != o.elements_hash(b)


def test_check_reusable_conditions():
    from backend.app.services.inspiration import originality as o

    now = _now()
    check = InspirationOriginalityCheck(
        item_id=1, status="passed", elements_hash="h1", is_current=True,
        checked_at=now - timedelta(days=10), gate_scope="item",
    )
    assert o.check_reusable(check, "h1", now=now)
    assert not o.check_reusable(check, "h2", now=now)
    check.is_current = False
    assert not o.check_reusable(check, "h1", now=now)
    check.is_current = True
    check.checked_at = now - timedelta(days=40)
    assert not o.check_reusable(check, "h1", now=now)


def test_high_requires_three_verbatim_quotes():
    from backend.app.services.inspiration import originality as o

    cand = o.Candidate(
        url="https://x/1", title="候选", platform="起点",
        excerpt="主角身份甲，核心冲突乙，世界规则丙，关键道具丁。",
        fetched_at=_now(),
    )
    good = o.JudgeResult(candidates=[o.HitVerdict(
        url=cand.url, title=cand.title,
        matched_elements=["E1", "E3", "E4", "E5"],
        evidence=[
            o.QuoteItem(element="E1", quote="主角身份甲"),
            o.QuoteItem(element="E3", quote="核心冲突乙"),
            o.QuoteItem(element="E4", quote="世界规则丙"),
            o.QuoteItem(element="E5", quote="不存在的原文"),
        ],
    )])
    verified = o.verify_verdicts(good, [cand])
    # 不存在的原文被丢弃 -> 只剩 3 个有效要素
    assert verified[0]["matched_elements"] == ["E1", "E3", "E4"]
    assert len(verified[0]["evidence"]) == 3
    assert o.decide_status(
        verified, judge_ok=True, candidate_count=3, search_ok=True,
    ) == ("blocked", "high", 3.0)

    # 只剩两个有效 quote -> medium/review，不能判 high
    two = o.JudgeResult(candidates=[o.HitVerdict(
        url=cand.url, title=cand.title,
        evidence=[o.QuoteItem(element="E1", quote="主角身份甲"),
                  o.QuoteItem(element="E3", quote="核心冲突乙")],
    )])
    v2 = o.verify_verdicts(two, [cand])
    assert o.decide_status(v2, judge_ok=True, candidate_count=3,
                          search_ok=True)[0] == "review"
    # 两次判定不一致 -> review（不能 blocked，也不能 passed）
    assert o.decide_status(
        verified, judge_ok=True, candidate_count=3, search_ok=True,
        inconsistent=True,
    ) == ("review", "medium", 3.0)


def test_unknown_never_passes():
    from backend.app.services.inspiration import originality as o

    # 检索失败
    assert o.decide_status([], judge_ok=True, candidate_count=0,
                           search_ok=False)[0] == "unknown"
    # 可用候选 <3
    assert o.decide_status([], judge_ok=True, candidate_count=2,
                           search_ok=True)[0] == "unknown"
    # 判定失败
    assert o.decide_status([], judge_ok=False, candidate_count=5,
                           search_ok=True)[0] == "unknown"
    assert o.decide_status([], judge_ok=True, candidate_count=5,
                           search_ok=True)[0] == "passed"


# ---------------------------------------------------------------------------
# 真实流程（假 LLM / 假检索）
# ---------------------------------------------------------------------------

class _FakeLLM:
    def __init__(self, elements=None):
        self.calls = 0
        self._elements = elements

    async def chat_structured(self, prompt, output_schema, **_kw):
        from backend.app.services.inspiration import originality as o
        self.calls += 1
        if output_schema is o.OriginalityElements:
            return self._elements or o.OriginalityElements(
                title_core="测试核心", protagonist_identity="主角身份甲",
                core_conflict="核心冲突乙", world_rule="世界规则丙",
                key_prop="关键道具丁", unique_combination="独特组合戊",
            )
        if output_schema is o.JudgeResult:
            return o.JudgeResult(candidates=[o.HitVerdict(
                url="https://x/1", title="测试核心",
                matched_elements=["E1", "E3", "E4"],
                evidence=[
                    o.QuoteItem(element="E1", quote="主角身份甲"),
                    o.QuoteItem(element="E3", quote="核心冲突乙"),
                    o.QuoteItem(element="E4", quote="世界规则丙"),
                ],
                risk="high", reason="同要素作品",
            )])
        raise AssertionError(f"unexpected schema {output_schema}")


class _FakeSearcher:
    def __init__(self, *, errors=None):
        self.calls = 0
        self._errors = errors or []

    async def __call__(self, queries):
        from backend.app.services.inspiration import originality as o
        self.calls += 1
        if self._errors:
            return o.SearchResult(queries=[], errors=self._errors)
        excerpt = "主角身份甲，核心冲突乙，世界规则丙，关键道具丁。"
        cands = [
            o.Candidate(url=f"https://x/{i}", title="测试核心", platform="起点",
                        excerpt=excerpt, fetched_at=_now())
            for i in (1, 2, 3)
        ]
        return o.SearchResult(
            candidates=cands,
            queries=[{"layer": "L1", "query": f"q{i}", "ok": True, "result_count": 3}
                     for i in range(6)],
        )


async def _seed_item(db_session, **overrides):
    base = dict(
        owner_user_id=1, run_id="run_o", item_date=date(2026, 12, 16),
        title="测试作品", logline="一句话卖点", recommended_type="drama",
        audience="male", genre_major="玄幻", genre_minor="东方玄幻",
        theme="主题", hook="钩子", dedupe_key=f"k-{id(overrides)}",
        status="new", created_at=_now(), updated_at=_now(),
    )
    base.update(overrides)
    item = InspirationItem(**base)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


@pytest.mark.asyncio
async def test_check_and_reuse(db_session):
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session)
    fake_llm, searcher = _FakeLLM(), _FakeSearcher()
    check = await o.check_item_originality(
        db_session, item, gate_scope="item", llm=fake_llm, searcher=searcher,
        model="fake-model",
    )
    assert check.status == "blocked" and check.risk_level == "high"
    assert item.originality_status == "blocked"
    assert json.loads(check.hits_json)[0]["matched_elements"]
    assert check.elements_hash

    # 同 hash + is_current + 30 天内 -> 直接复用，不重跑检索/判定
    again = await o.check_item_originality(
        db_session, item, gate_scope="item", llm=fake_llm, searcher=searcher,
        model="fake-model",
    )
    assert again.id == check.id
    assert searcher.calls == 1


@pytest.mark.asyncio
async def test_library_elements_blocks_without_external_search(db_session):
    from backend.app.services.inspiration import originality as o

    same = json.dumps({
        "identity": "主角身份甲", "desire": "翻身",
        "obstacle": "核心冲突乙", "golden_finger": "世界规则丙",
    }, ensure_ascii=False)
    await _seed_item(db_session, title="库内旧作", dedupe_key="lib-old",
                     protagonist_json=same)
    item = await _seed_item(db_session, title="新作", dedupe_key="lib-new",
                            protagonist_json=same)
    searcher = _FakeSearcher()
    check = await o.check_item_originality(
        db_session, item, gate_scope="project", llm=_FakeLLM(), searcher=searcher,
    )
    assert check.status == "blocked" and check.risk_level == "high"
    assert searcher.calls == 0
    assert "library_elements_match" in (check.error or "")
    hits = json.loads(check.hits_json)
    assert hits and hits[0]["platform"] == "library"
    assert len(hits[0]["matched_elements"]) >= 3


@pytest.mark.asyncio
async def test_gate_blocks_high_and_unknown(db_session):
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session)
    with pytest.raises(o.OriginalityGateError) as exc:
        await o.gate_item(
            db_session, item, gate_scope="project", llm=_FakeLLM(),
            searcher=_FakeSearcher(),
        )
    assert exc.value.code == "ITEM_ORIGINALITY_HIGH"
    assert exc.value.originality_status == "blocked"
    # 拒绝前证据必须已落库（否则 session 回滚后详情页没有 check 可看）
    rows = (await db_session.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == item.id,
            InspirationOriginalityCheck.is_current.is_(True),
        )
    )).scalars().all()
    assert len(rows) == 1 and rows[0].status == "blocked"

    unknown_item = await _seed_item(db_session, title="未知作品", dedupe_key="k-u")
    distinct = o.OriginalityElements(
        title_core="未知核心", protagonist_identity="完全不同身份",
        core_conflict="另一个冲突", world_rule="另一套规则",
        key_prop="另一件道具", unique_combination="另一个组合",
    )
    with pytest.raises(o.OriginalityGateError) as exc2:
        await o.gate_item(
            db_session, unknown_item, gate_scope="project",
            llm=_FakeLLM(elements=distinct),
            searcher=_FakeSearcher(errors=["no_search_llm"]),
        )
    assert exc2.value.originality_status == "unknown"
    assert exc2.value.code == "ORIGINALITY_UNKNOWN"


@pytest.mark.asyncio
async def test_gate_blocks_duplicate_before_any_search(db_session):
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, duplicate_of_id=1)
    with pytest.raises(o.OriginalityGateError) as exc:
        await o.gate_item(db_session, item, llm=_FakeLLM(), searcher=_FakeSearcher())
    assert exc.value.originality_status == "blocked"
    assert exc.value.code == "ITEM_DUPLICATE"
    assert str(item.id) in str(exc.value)


@pytest.mark.asyncio
async def test_project_paid_guard_blocks_high(db_session):
    from backend.app.services.inspiration import originality as o

    project = DramaProject(
        id="d_high", owner_user_id=1, title="高风险项目", status="draft",
        originality_risk="high", originality_check_id=99,
    )
    db_session.add(project)
    await db_session.commit()
    with pytest.raises(o.ProjectOriginalityHigh) as exc:
        await o.ensure_project_originality(db_session, "d_high", "build")
    assert exc.value.code == "PROJECT_ORIGINALITY_HIGH"
    assert exc.value.check_id == 99


# ---------------------------------------------------------------------------
# API：列表过滤 / 详情 / regenerate / create 拦截
# ---------------------------------------------------------------------------

def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_list_filters_duplicates_by_default(_isolate_data_dir, admin_token, db_session):
    a = await _seed_item(db_session, title="保留条", dedupe_key="a")
    b = await _seed_item(db_session, title="重复条", dedupe_key="b",
                         duplicate_of_id=a.id, originality_status="unchecked")
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations")
        assert r.status_code == 200
        items = r.json()["items"]
        assert {x["id"] for x in items} == {a.id}
        assert r.json()["total"] == 1
        assert items[0]["duplicate_of_id"] is None

        r = await c.get("/api/inspirations?include_duplicates=true")
        ids = {x["id"] for x in r.json()["items"]}
        assert ids == {a.id, b.id}
        assert r.json()["total"] == 2


@pytest.mark.asyncio
async def test_detail_shows_originality_evidence(_isolate_data_dir, admin_token, db_session):
    item = await _seed_item(db_session, originality_status="review")
    check = InspirationOriginalityCheck(
        item_id=item.id, gate_scope="project", checked_at=_now(),
        status="blocked", risk_level="high", score=3.0, elements_hash="h",
        elements_json=json.dumps({"title_core": "x"}, ensure_ascii=False),
        queries_json="[]", hits_json="[]", model="fake", prompt_version="orig-v1",
        is_current=True,
    )
    db_session.add(check)
    await db_session.commit()
    async with _client(admin_token) as c:
        r = await c.get(f"/api/inspirations/{item.id}")
        assert r.status_code == 200
        body = r.json()
        assert body["originality_status"] == "review"
        assert body["duplicate_of_id"] is None
        assert body["originality"]["check_id"] == check.id
        assert body["originality"]["status"] == "blocked"
        assert body["originality"]["risk_level"] == "high"


@pytest.mark.asyncio
async def test_regenerate_adopted_requires_force_and_reason(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.api import inspiration_routes as routes

    item = await _seed_item(db_session, status="adopted", dedupe_key="regen")
    calls = []

    async def _fake_start(trigger, **kw):
        calls.append(kw)
        return {"run_id": "run_regen"}

    monkeypatch.setattr(routes.pipeline, "start_run", _fake_start)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/regenerate", json={})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "REGENERATE_FORCE_REQUIRED"

        r = await c.post(f"/api/inspirations/{item.id}/regenerate",
                         json={"force": True})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "REGENERATE_FORCE_REQUIRED"

        r = await c.post(f"/api/inspirations/{item.id}/regenerate",
                         json={"force": True, "reason": "题材过期，重做一版"})
        assert r.status_code == 202
        assert calls[0]["regenerate_reason"] == "题材过期，重做一版"


@pytest.mark.asyncio
async def test_create_project_blocked_returns_code(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.api import inspiration_routes as routes
    from backend.app.services.inspiration import originality as o
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)
    item = await _seed_item(db_session, status="new", dedupe_key="blocked")

    async def _blocked_gate(session, obj, *, gate_scope="project", **kw):
        raise o.OriginalityGateError(obj.id, "blocked", risk="high", check_id=7)

    monkeypatch.setattr(o, "gate_item", _blocked_gate)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/create",
                         json={"target_type": "drama"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["code"] == "ITEM_ORIGINALITY_HIGH"
        assert detail["originality_status"] == "blocked"
        assert detail["risk_level"] == "high"
        assert detail["check_id"] == 7


@pytest.mark.asyncio
async def test_create_project_unknown_is_not_passed(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    from backend.app.api import inspiration_routes as routes  # noqa: F401
    from backend.app.services.inspiration import originality as o
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)
    item = await _seed_item(db_session, dedupe_key="unknown")

    async def _unknown_gate(session, obj, *, gate_scope="project", **kw):
        raise o.OriginalityGateError(obj.id, "unknown")

    monkeypatch.setattr(o, "gate_item", _unknown_gate)
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item.id}/create",
                         json={"target_type": "drama"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "ORIGINALITY_UNKNOWN"
        assert r.json()["detail"]["originality_status"] == "unknown"


@pytest.mark.asyncio
async def test_default_originality_fields(db_session):
    item = await _seed_item(db_session, dedupe_key="fields")
    assert item.originality_status == "unchecked"
    assert item.duplicate_of_id is None
    project = DramaProject(id="d_fields", owner_user_id=1, title="p")
    db_session.add(project)
    await db_session.commit()
    assert project.originality_risk is None
    assert project.originality_check_id is None

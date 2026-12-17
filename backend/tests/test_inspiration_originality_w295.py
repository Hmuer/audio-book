"""W295：机器判「未发现重合」必须人工确认一次才能建项目。

产品口径（依据 W292 回放，Chief 采纳）：
- 机器 `blocked/review` 直接生效（原有门，不变）；
- 机器 `passed` **不能独立放行**：建项目要 `force=true` + 理由，否则 409
  `ITEM_ORIGINALITY_CONFIRM_REQUIRED`；
- 人工 `passed`（`model` 以 `-manual` 结尾 / `gate_scope=manual`）已确认过，直接放行；
- `blocked`/`unknown` 即使 force 仍 409（不许松动）；
- 条目 payload 透出 `needs_human_confirm` 与 `originality.evidence_basis`；
- `ORIGINALITY_CONFIRM_MACHINE_PASSED=false` 回退旧口径（机器 passed 直接建）。

闸门判定用 patched `check_item_originality` 返回固定状态，避免真实检索/LLM。
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import (
    DramaProject,
    InspirationItem,
    InspirationOriginalityCheck,
)
from backend.app.db.session import get_session_factory, init_db


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture(autouse=True)
def _gate_and_confirm_on(monkeypatch):
    """conftest 默认关闸门；本文件按线上口径：闸门开、确认开关开。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)
    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_CONFIRM_MACHINE_PASSED", True)


async def _seed_item(*, originality_status: str = "passed") -> int:
    await init_db()
    async with get_session_factory()() as s:
        item = InspirationItem(
            owner_user_id=1, run_id="run_w295", item_date=_now().date(),
            title="灰烬契约", logline="少年在废土上继承一枚会说话的旧硬币。",
            recommended_type="drama", audience="male", genre_major="玄幻",
            genre_minor="东方玄幻", theme="契约与代价", hook="硬币每晚讲一个死人的故事",
            protagonist_json='{"name": "沈砺"}', scale_json="{}",
            status="new", originality_status=originality_status,
            dedupe_key=f"w295-{_now().timestamp():.6f}",
            drama_payload_json='{"style": "2D国漫厚涂", "episodes_target": 6}',
            created_at=_now(), updated_at=_now(),
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)
        return int(item.id)


async def _seed_check(
    item_id: int, *, status: str = "passed", risk: str = "low",
    model: str = "test-model", gate_scope: str = "auto",
    error: str | None = "evidence=fulltext:2/snippet:1；fetch_blocked:0",
    is_current: bool = True,
) -> int:
    async with get_session_factory()() as s:
        row = InspirationOriginalityCheck(
            item_id=item_id, gate_scope=gate_scope, checked_at=_now(),
            status=status, risk_level=risk, score=0.0,
            elements_hash="h-w295", elements_json=json.dumps(
                {"title_core": "灰烬契约"}, ensure_ascii=False),
            queries_json="[]", hits_json="[]",
            model=model, prompt_version="orig-v1",
            latency_ms=1, error=error, is_current=is_current,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return int(row.id)


def _patch_check(
    monkeypatch, *, status: str, risk: str = "low", model: str = "test-model",
    gate_scope: str = "auto", check_id: int = 74,
    error: str | None = None,
):
    from backend.app.services.inspiration import originality as originality_mod

    fake = SimpleNamespace(
        id=check_id, status=status, risk_level=risk, model=model,
        gate_scope=gate_scope, error=error,
    )

    async def _fake_check(*a, **kw):
        return fake

    monkeypatch.setattr(originality_mod, "check_item_originality", _fake_check)
    return fake


async def _projects_for_item(item_id: int) -> list[DramaProject]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaProject).where(DramaProject.source_inspiration_id == item_id)
        )).scalars().all())


async def _adopted(item_id: int) -> bool:
    async with get_session_factory()() as s:
        item = await s.get(InspirationItem, item_id)
    return str(getattr(item, "status", "")) == "adopted"


# ---------------------------------------------------------------------------
# 建项目：四种结论 × force
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_machine_passed_without_force_409_and_no_writes(
    _isolate_data_dir, admin_token, monkeypatch,
):
    item_id = await _seed_item(originality_status="passed")
    _patch_check(monkeypatch, status="passed", risk="low")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create",
                         json={"target_type": "drama", "overrides": {}})
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "ITEM_ORIGINALITY_CONFIRM_REQUIRED"
        assert detail["originality_status"] == "passed"
        assert detail["needs_human_confirm"] is True
        assert detail["check_id"] == 74
    assert await _projects_for_item(item_id) == []
    assert await _adopted(item_id) is False


@pytest.mark.asyncio
async def test_machine_passed_force_with_reason_creates_and_traces(
    _isolate_data_dir, admin_token, monkeypatch, caplog,
):
    item_id = await _seed_item(originality_status="passed")
    _patch_check(monkeypatch, status="passed", risk="low", check_id=74)
    caplog.set_level(logging.WARNING, logger="backend.app.api.inspiration_routes")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "overrides": {},
            "force": True, "force_reason": "人工核对：同名作品为自家已发布版本，非照搬",
        })
        assert r.status_code in (200, 201), r.text
        project_id = r.json()["project_id"]

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, project_id)
    assert project is not None
    assert project.source_inspiration_id == item_id
    # 机器 passed 的人工确认：risk 记 passed（不是 review）
    assert project.originality_risk == "passed"
    assert project.originality_check_id == 74
    assert await _adopted(item_id) is True
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "originality_force_override" in logs
    assert "basis=machine_passed" in logs


@pytest.mark.asyncio
async def test_human_passed_without_force_creates_directly(
    _isolate_data_dir, admin_token, monkeypatch,
):
    item_id = await _seed_item(originality_status="passed")
    _patch_check(
        monkeypatch, status="passed", model="w250-manual", gate_scope="manual",
    )
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create",
                         json={"target_type": "drama", "overrides": {}})
        assert r.status_code in (200, 201), r.text
        project_id = r.json()["project_id"]
    assert await _adopted(item_id) is True
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, project_id)
    # 人工确认过的不再改写 originality_risk（保持创建时的空值）
    assert project.originality_risk is None


@pytest.mark.asyncio
async def test_review_still_uses_old_code_w295(
    _isolate_data_dir, admin_token, monkeypatch,
):
    item_id = await _seed_item(originality_status="review")
    _patch_check(monkeypatch, status="review", risk="medium")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create",
                         json={"target_type": "drama", "overrides": {}})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "ITEM_ORIGINALITY_REVIEW"
    assert await _projects_for_item(item_id) == []


@pytest.mark.parametrize("status,code", [
    ("blocked", "ITEM_ORIGINALITY_HIGH"),
    ("unknown", "ORIGINALITY_UNKNOWN"),
])
@pytest.mark.asyncio
async def test_force_cannot_bypass_blocked_or_unknown_w295(
    _isolate_data_dir, admin_token, monkeypatch, status, code,
):
    item_id = await _seed_item(originality_status=status)
    _patch_check(monkeypatch, status=status, risk="high" if status == "blocked" else "unknown")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create", json={
            "target_type": "drama", "overrides": {},
            "force": True, "force_reason": "就是想建",
        })
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == code
    assert await _projects_for_item(item_id) == []
    assert await _adopted(item_id) is False


@pytest.mark.asyncio
async def test_switch_off_machine_passed_creates_directly(
    _isolate_data_dir, admin_token, monkeypatch,
):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_CONFIRM_MACHINE_PASSED", False)
    item_id = await _seed_item(originality_status="passed")
    _patch_check(monkeypatch, status="passed", risk="low")
    async with _client(admin_token) as c:
        r = await c.post(f"/api/inspirations/{item_id}/create",
                         json={"target_type": "drama", "overrides": {}})
        assert r.status_code in (200, 201), r.text
    assert await _adopted(item_id) is True


# ---------------------------------------------------------------------------
# needs_human_confirm 组合（helper 层）+ confirm 开关
# ---------------------------------------------------------------------------
def _check_stub(status: str, *, model: str = "test-model",
                gate_scope: str = "auto"):
    return SimpleNamespace(
        status=status, model=model, gate_scope=gate_scope,
        error=None, hits_json="[]",
    )


@pytest.mark.parametrize("item_status,status,model,scope,expected", [
    ("passed", "passed", "test-model", "auto", True),
    ("passed", "passed", "test-model", "recheck", True),
    ("passed", "passed", "w250-manual", "manual", False),
    ("passed", "passed", "test-model", "manual", False),
    ("review", "review", "test-model", "auto", False),
    ("blocked", "blocked", "test-model", "auto", False),
    ("unchecked", "passed", "test-model", "auto", True),
])
def test_machine_pass_confirm_matrix(item_status, status, model, scope, expected):
    from backend.app.services.inspiration import originality as originality_mod

    check = _check_stub(status, model=model, gate_scope=scope)
    assert originality_mod.machine_pass_confirm_required(
        check, item_status, enabled=True,
    ) is expected


def test_machine_pass_confirm_switch_off():
    from backend.app.services.inspiration import originality as originality_mod

    assert originality_mod.machine_pass_confirm_required(
        _check_stub("passed"), "passed", enabled=False,
    ) is False


def test_machine_pass_confirm_no_check():
    from backend.app.services.inspiration import originality as originality_mod

    assert originality_mod.machine_pass_confirm_required(
        None, "passed", enabled=True,
    ) is False


# ---------------------------------------------------------------------------
# payload 的 needs_human_confirm：review 也算「需人工」（派单口径第 1 条）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("item_status,status,model,scope,enabled,expected", [
    # 机器 passed：开关开 → 需确认；关闭 → 回退不提示
    ("passed", "passed", "test-model", "auto", True, True),
    ("passed", "passed", "test-model", "auto", False, False),
    # 人工 passed：已确认过 → 不提示
    ("passed", "passed", "w250-manual", "manual", True, False),
    ("passed", "passed", "test-model", "manual", True, False),
    # review：本来就需人工放行，与开关无关
    ("review", "review", "test-model", "auto", True, True),
    ("review", "review", "test-model", "auto", False, True),
    ("review", "passed", "test-model", "auto", True, True),
    # blocked / unknown / unchecked：各自走各自的门，不提示「确认」
    ("blocked", "blocked", "test-model", "auto", True, False),
    ("unknown", "unknown", "test-model", "auto", True, False),
    ("unchecked", None, "test-model", "auto", True, False),
])
def test_payload_needs_human_confirm_matrix(
    item_status, status, model, scope, enabled, expected,
):
    from backend.app.services.inspiration import originality as originality_mod

    check = _check_stub(status, model=model, gate_scope=scope) if status else None
    assert originality_mod.needs_human_confirm(
        check, item_status, enabled=enabled,
    ) is expected


# ---------------------------------------------------------------------------
# evidence_basis 解析
# ---------------------------------------------------------------------------
def _basis_check(error: str | None, hits_json: str = "[]"):
    return SimpleNamespace(error=error, hits_json=hits_json)


def test_evidence_basis_from_error_string():
    from backend.app.services.inspiration import originality as originality_mod

    got = originality_mod.parse_evidence_basis(
        _basis_check("evidence=fulltext:3/snippet:2；fetch_blocked:1/too_short:0")
    )
    assert got == {"fulltext": 3, "snippet": 2}


def test_evidence_basis_falls_back_to_hits():
    from backend.app.services.inspiration import originality as originality_mod

    hits = json.dumps([
        {"title": "a", "evidence_source": "fulltext"},
        {"title": "b", "evidence_source": "snippet"},
        {"title": "c"},
    ], ensure_ascii=False)
    got = originality_mod.parse_evidence_basis(_basis_check("旧结论", hits))
    assert got == {"fulltext": 1, "snippet": 1}


def test_evidence_basis_returns_none_without_evidence():
    from backend.app.services.inspiration import originality as originality_mod

    assert originality_mod.parse_evidence_basis(_basis_check("候选不足")) is None
    assert originality_mod.parse_evidence_basis(_basis_check(None)) is None
    assert originality_mod.parse_evidence_basis(
        _basis_check("x", hits_json="not-json")
    ) is None
    assert originality_mod.parse_evidence_basis(None) is None


# ---------------------------------------------------------------------------
# 条目 payload：详情与列表口径一致
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_detail_payload_exposes_confirm_and_evidence_basis(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item(originality_status="passed")
    await _seed_check(item_id, status="passed", model="test-model",
                      gate_scope="auto")
    async with _client(admin_token) as c:
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["needs_human_confirm"] is True
        assert body["originality"]["evidence_basis"] == {"fulltext": 2, "snippet": 1}


@pytest.mark.asyncio
async def test_list_payload_needs_human_confirm_matches_detail(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item(originality_status="passed")
    await _seed_check(item_id, status="passed", model="test-model")
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations", params={"page": 1, "page_size": 50})
        assert r.status_code == 200, r.text
        rows = {int(x["id"]): x for x in r.json()["items"]}
        assert int(item_id) in rows
        assert rows[int(item_id)]["needs_human_confirm"] is True


@pytest.mark.asyncio
async def test_review_detail_payload_needs_human_confirm(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item(originality_status="review")
    await _seed_check(item_id, status="review", model="test-model",
                      gate_scope="auto", risk="medium")
    async with _client(admin_token) as c:
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.status_code == 200
        assert r.json()["needs_human_confirm"] is True


@pytest.mark.asyncio
async def test_human_passed_detail_not_needing_confirm(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item(originality_status="passed")
    await _seed_check(item_id, status="passed", model="w250-manual",
                      gate_scope="manual")
    async with _client(admin_token) as c:
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.status_code == 200
        assert r.json()["needs_human_confirm"] is False

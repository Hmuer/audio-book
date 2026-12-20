# -*- coding: utf-8 -*-
"""W405：小说「起名阶段」接入（names 阶段 / 台账渲染 / 改名失效 / 残留拦截 / 接口）。

全部用 stub 与确定性 naming 词库，不调真实 LLM / 付费 / 网络。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.db.models import (
    CreationJob,
    NovelChapterDraft,
    NovelCharacter,
)
from backend.app.db.session import get_session_factory
from backend.app.services.naming import NamingError
from backend.app.services.naming import ledger as naming_ledger
from backend.app.services.novel import names as names_mod
from backend.app.services.novel import orchestrator, schemas

SLOTS = [
    {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
     "era": "ancient", "tone": ["清冷"], "count": 1},
    {"slot": "P2", "kind": "P", "role": "antagonist", "gender": "male",
     "era": "ancient", "tone": [], "count": 1},
    {"slot": "WORK1", "kind": "WORK", "role": "book_title", "gender": None,
     "era": None, "tone": [], "count": 1},
]


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _slots_json(slots=None):
    return json.dumps(SLOTS if slots is None else slots, ensure_ascii=False)


async def _seed_job(db_session, *, jid="n_w405", slots=SLOTS, **overrides):
    payload = {
        "params": {
            "theme": overrides.pop("theme", "{{P1}}与{{P2}}的十年"),
            "notes": overrides.pop("notes", "参考《{{WORK1}}》的调性"),
        },
        "concept": {
            "title": "{{WORK1}}",
            "premise": "{{P1}}重生后向{{P2}}复仇",
            "selling_points": ["{{P1}}的逆袭"],
            "title_candidates": ["候选一", "候选二"],
            "genre": "玄幻",
            "audience": "male",
        },
    }
    job = CreationJob(
        job_id=jid,
        content_type="novel",
        workflow_version="novel-v1",
        stage="concept",
        status="draft",
        title=overrides.pop("title", "{{P1}}的逆袭"),
        owner_user_id=1,
        payload_json=json.dumps(payload, ensure_ascii=False),
        name_slots_json=_slots_json(slots) if slots is not None else None,
        budget_cny=50.0,
        created_at=_now(),
        updated_at=_now(),
        **overrides,
    )
    db_session.add(job)
    await db_session.commit()
    return job


def _client(token):
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _read_job(db_session, jid="n_w405"):
    await db_session.commit()
    job = await db_session.get(CreationJob, jid)
    await db_session.refresh(job)
    return job


async def _ledger_rows(db_session, jid="n_w405"):
    return await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="novel", owner_id=jid,
        include_superseded=True,
    )


# ------------------------------------------------------------ 自动采用 / 幂等
@pytest.mark.asyncio
async def test_ensure_names_idempotent_and_auto_adopt(db_session):
    await _seed_job(db_session)
    job = await _read_job(db_session)
    ctx1 = await names_mod.ensure_names(db_session, job)
    assert ctx1["has_slots"] is True
    assert [g["slot"] for g in ctx1["generated"]] == ["P1", "P2", "WORK1"]
    names1 = {e["slot"]: e["name"] for e in ctx1["available_names"]}
    assert all(names1.values())
    assert job.names_version == 0

    ctx2 = await names_mod.ensure_names(db_session, job)
    assert ctx2["generated"] == []
    names2 = {e["slot"]: e["name"] for e in ctx2["available_names"]}
    assert names2 == names1
    rows = await _ledger_rows(db_session)
    assert len(rows) == 3, "重复 ensure_names 不应重复生成台账行"
    assert all(r["owner_type"] == "novel" for r in rows)


@pytest.mark.asyncio
async def test_ensure_names_does_not_overwrite_locked_or_selected(db_session):
    await _seed_job(db_session)
    job = await _read_job(db_session)
    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="novel", owner_id="n_w405",
        slot="P1", kind="P", name="沈砚舟", source="manual", locked=True,
    )
    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="novel", owner_id="n_w405",
        slot="P2", kind="P", name="裴无咎", source="manual", locked=False,
    )
    ctx = await names_mod.ensure_names(db_session, job)
    names = {e["slot"]: e for e in ctx["available_names"]}
    assert names["P1"]["name"] == "沈砚舟"
    assert names["P1"]["locked"] is True
    assert names["P2"]["name"] == "裴无咎"
    assert [g["slot"] for g in ctx["generated"]] == ["WORK1"]


@pytest.mark.asyncio
async def test_no_slots_keeps_legacy_behavior(db_session):
    await _seed_job(db_session, jid="n_legacy", slots=None)
    job = await _read_job(db_session, "n_legacy")
    ctx = await names_mod.ensure_names(db_session, job)
    assert ctx["has_slots"] is False
    assert ctx["generated"] == []
    assert ctx["available_names"] == []
    assert ctx["mapping"] == {}
    assert ctx["unresolved_slots"] == []
    assert names_mod.available_names_block(ctx) == ""
    assert await _ledger_rows(db_session, "n_legacy") == []
    # 旧任务（无槽位）payload 里本不该有占位符；万一有，进 LLM 前一律清掉（旧行为）
    fields = names_mod.render_job_fields(job, name_ctx=ctx)
    assert "{{" not in fields["title"]
    assert fields["title"] == "的逆袭"


# ----------------------------------------------------------------- 降级链
@pytest.mark.asyncio
async def test_ensure_names_degrade_relax_tone(db_session, monkeypatch):
    slots = [
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "era": "ancient", "tone": ["邪道"], "count": 1},
        {"slot": "SECT2", "kind": "SECT", "role": "support_faction",
         "era": None, "tone": ["邪道"], "count": 1},
    ]
    await _seed_job(db_session, jid="n_degrade_tone", slots=slots)
    job = await _read_job(db_session, "n_degrade_tone")
    real = names_mod._naming_core.generate
    calls: list[dict] = []

    def fake_generate(kind, count=1, **kw):
        calls.append(dict(kw))
        if kw.get("tone"):
            raise NamingError("insufficient_candidates", "mock 按 tone 过滤后候选不足")
        return real(kind, count, **kw)

    monkeypatch.setattr(names_mod._naming_core, "generate", fake_generate)
    ctx = await names_mod.ensure_names(db_session, job)
    assert ctx["failed_slots"] == []
    by_slot = {g["slot"]: g for g in ctx["generated"]}
    assert set(by_slot) == {"SECT1", "SECT2"}
    for g in by_slot.values():
        assert g["tier"] == "relax_tone", g
        assert g["dropped_filters"] == ["tone"]
        assert g["degraded"] is True
    assert {g["slot"] for g in ctx["degraded_slots"]} == {"SECT1", "SECT2"}
    assert any("tone" not in c for c in calls), "应有一次不带 tone 的降级调用"
    names = {e["slot"]: e["name"] for e in ctx["available_names"]}
    assert all(names.values())
    assert len(await _ledger_rows(db_session, "n_degrade_tone")) == 2


@pytest.mark.asyncio
async def test_ensure_names_degrade_to_pool(db_session, monkeypatch):
    slots = [{"slot": "P9", "kind": "P", "role": "protagonist",
              "gender": "female", "era": "ancient", "tone": ["清冷"], "count": 1}]
    await _seed_job(db_session, jid="n_degrade_pool", slots=slots)
    job = await _read_job(db_session, "n_degrade_pool")
    real = names_mod._naming_core.generate
    calls: list[dict] = []

    def fake_generate(kind, count=1, **kw):
        calls.append(dict(kw))
        if any(k in kw for k in ("tone", "era", "gender")):
            raise NamingError("insufficient_candidates", "mock 任何筛选都不足")
        return real(kind, count, **kw)

    monkeypatch.setattr(names_mod._naming_core, "generate", fake_generate)
    ctx = await names_mod.ensure_names(db_session, job)
    g = ctx["generated"][0]
    assert g["tier"] == "pool"
    assert set(g["dropped_filters"]) == {"tone", "era", "gender"}
    assert ctx["available_names"] and ctx["available_names"][0]["name"]
    last = calls[-1]
    assert not any(k in last for k in ("tone", "era", "gender", "surname", "length"))
    assert last["exclude"] == [] and last["used_names"] == []


@pytest.mark.asyncio
async def test_ensure_names_insufficient_all_tiers_skips_slot_without_blocking(db_session, monkeypatch):
    await _seed_job(db_session, jid="n_degrade_fail")
    job = await _read_job(db_session, "n_degrade_fail")

    def fake_generate(kind, count=1, **kw):
        raise NamingError("insufficient_candidates", "mock 全链路候选不足")

    monkeypatch.setattr(names_mod._naming_core, "generate", fake_generate)
    ctx = await names_mod.ensure_names(db_session, job)  # 不抛异常
    assert ctx["generated"] == []
    failed = {f["slot"] for f in ctx["failed_slots"]}
    assert failed == {"P1", "P2", "WORK1"}
    assert all("insufficient" in f["error"] for f in ctx["failed_slots"])
    assert await _ledger_rows(db_session, "n_degrade_fail") == []
    assert ctx["has_slots"] is True


@pytest.mark.asyncio
async def test_slot_count_gt_one_is_explicitly_unsupported(db_session, admin_token):
    slots = [
        {"slot": "P1", "kind": "P", "role": "protagonist", "count": 2},
        {"slot": "WORK1", "kind": "WORK", "role": "book_title", "count": 1},
    ]
    await _seed_job(db_session, jid="n_count2", slots=slots)
    job = await _read_job(db_session, "n_count2")
    ctx = await names_mod.ensure_names(db_session, job)
    assert ctx["unsupported_slots"] == ["P1"]
    assert [g["slot"] for g in ctx["generated"]] == ["WORK1"]
    assert [r["slot"] for r in await _ledger_rows(db_session, "n_count2")] == ["WORK1"]

    async with _client(admin_token) as c:
        r = await c.get("/api/novel/jobs/n_count2/names", params={"candidates": 0})
        assert r.status_code == 200
        item = next(s for s in r.json()["slots"] if s["slot"] == "P1")
        assert item["count"] == 2
        assert item["count_supported"] is False
        assert "count=2" in item["warning"]

        r = await c.get("/api/novel/jobs/n_count2/names/candidates",
                        params={"slot": "P1", "count": 2})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"

        r = await c.post("/api/novel/jobs/n_count2/names/P1/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"

        r = await c.post("/api/novel/jobs/n_count2/names/P1/lock", json={"locked": True})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"


# ------------------------------------------------------- prompt 注入 / 清占位符
class _FakeLLM:
    def __init__(self, roster: list[dict]):
        self.roster = roster
        self.prompts: list[tuple[str, str]] = []

    async def chat_structured(self, prompt, schema, **kw):
        self.prompts.append((schema.__name__, prompt))
        if schema is schemas.StoryBible:
            return schemas.StoryBible(
                world="九州", power_system=[{"name": "炼气", "levels": []}]
            )
        if schema is schemas.CharacterRoster:
            return schemas.CharacterRoster(characters=self.roster)
        raise AssertionError(f"未预期的 schema：{schema}")


@pytest.mark.asyncio
async def test_prompt_injects_ledger_names_and_sanitizes_slots(db_session, monkeypatch):
    await _seed_job(db_session, jid="n_prompt")
    job = await _read_job(db_session, "n_prompt")
    ctx = await names_mod.ensure_names(db_session, job)
    names = {e["slot"]: e["name"] for e in ctx["available_names"]}
    block = names_mod.available_names_block(ctx)
    assert "可用名清单" in block and "不得自造专名" in block
    assert names["P1"] in block and names["WORK1"] in block
    assert "{{" not in block

    roster = [
        {"name": names["P1"], "role": "protagonist"},
        {"name": names["P2"], "role": "antagonist"},
    ]
    fake = _FakeLLM(roster)
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)

    await orchestrator.gen_bible("n_prompt")
    stage, prompt = fake.prompts[-1]
    assert stage == "StoryBible"
    assert "可用名清单" in prompt
    assert names["P1"] in prompt
    assert "{{" not in prompt, "进 LLM 前不能残留占位符"

    await orchestrator.gen_characters("n_prompt")
    stage, prompt = fake.prompts[-1]
    assert stage == "CharacterRoster"
    assert "可用名清单" in prompt
    assert "{{" not in prompt

    fresh = await _read_job(db_session, "n_prompt")
    payload = json.loads(fresh.payload_json or "{}")
    assert [c["name"] for c in payload["characters"]] == [names["P1"], names["P2"]]
    assert fresh.stage == "characters"


@pytest.mark.asyncio
async def test_skip_clears_placeholders_and_uses_old_behavior(db_session):
    await _seed_job(db_session, jid="n_skip")
    job = await _read_job(db_session, "n_skip")
    await names_mod.ensure_names(db_session, job)
    await names_mod.skip_names(db_session, job, True)

    ctx = await names_mod.load_name_context(db_session, job)
    assert ctx["skipped"] is True
    assert ctx["generated"] == []
    assert ctx["available_names"] == []
    assert names_mod.available_names_block(ctx) == ""
    fields = names_mod.render_job_fields(job, preserve_missing=True)
    assert "{{" not in fields["title"]
    assert "{{" not in fields["theme"]
    assert await names_mod.job_placeholder_residue(db_session, job) == []
    assert "{{" not in names_mod.sanitize_for_prompt("{{P1}}的复仇")
    # 跳过只改 flag，不删台账
    assert len(await _ledger_rows(db_session, "n_skip")) == 3


@pytest.mark.asyncio
async def test_naming_disabled_only_stops_new_generation(db_session, monkeypatch):
    await _seed_job(db_session, jid="n_disabled")
    job = await _read_job(db_session, "n_disabled")
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    ctx = await names_mod.ensure_names(db_session, job)
    assert ctx["naming_enabled"] is False
    assert ctx["generated"] == []
    assert ctx["available_names"] == []
    assert await _ledger_rows(db_session, "n_disabled") == []

    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="novel", owner_id="n_disabled",
        slot="P1", kind="P", name="沈砚舟", source="manual", locked=False,
    )
    ctx2 = await names_mod.load_name_context(db_session, job)
    assert ctx2["mapping"] == {"P1": "沈砚舟"}
    assert "可用名清单" in names_mod.available_names_block(ctx2)
    assert names_mod.sanitize_for_prompt("{{P1}}的故事", ctx2["mapping"]) == "沈砚舟的故事"


@pytest.mark.asyncio
async def test_naming_disabled_still_blocks_residual_placeholder(db_session, monkeypatch):
    await _seed_job(db_session, jid="n_disabled_block")
    job = await _read_job(db_session, "n_disabled_block")
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    residues = await names_mod.job_placeholder_residue(db_session, job)
    tokens = {r["token"] for r in residues}
    assert "{{P1}}" in tokens and "{{WORK1}}" in tokens
    assert all("{{" in t for t in tokens)


# --------------------------------------------------------------- 选名 / 改名
@pytest.mark.asyncio
async def test_first_select_name_no_invalidation(db_session):
    await _seed_job(db_session, jid="n_select")
    job = await _read_job(db_session, "n_select")
    res = await names_mod.select_name(db_session, job, "P1", "沈砚舟")
    assert res["renamed"] is False
    assert res["name"] == "沈砚舟"
    assert res["names_version"] == 0
    assert res["invalidations"] == []
    assert res["affected_chapter_idxs"] == []
    assert res["affected_outline_paths"] == []
    assert res["requires_confirm"] is False
    assert res["stale_after_rename"] is False
    assert [r["slot"] for r in await _ledger_rows(db_session, "n_select")] == ["P1"]


@pytest.mark.asyncio
async def test_rename_bumps_names_version_and_reports_affected(db_session, tmp_path):
    await _seed_job(db_session, jid="n_rename")
    job = await _read_job(db_session, "n_rename")
    ctx = await names_mod.ensure_names(db_session, job)
    old = {e["slot"]: e["name"] for e in ctx["available_names"]}["P1"]
    new = "林葭"
    assert old != new

    body = tmp_path / "data" / "ch1.md"
    body.write_text(f"{old}站在城头，风很冷。", encoding="utf-8")
    db_session.add(NovelCharacter(
        job_id="n_rename", name=old, role="protagonist",
        first_appear_idx=1, updated_at=_now(),
    ))
    db_session.add(NovelChapterDraft(
        job_id="n_rename", chapter_idx=1, version=1,
        title=f"{old}初战", body_path=str(body), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    payload = json.loads(job.payload_json or "{}")
    payload["characters"] = [{"name": old, "role": "protagonist"}]
    payload["outline"] = {
        "main_line": f"{old}的成长线",
        "volumes": [{"idx": 1, "title": "第一卷", "summary": f"{old}入门"}],
        "chapters": [{"idx": 1, "title": f"{old}初战", "goal": "确立目标"}],
    }
    job.payload_json = json.dumps(payload, ensure_ascii=False)
    await db_session.commit()

    res = await names_mod.select_name(db_session, job, "P1", new)
    assert res["renamed"] is True
    assert res["old_name"] == old
    assert res["names_version"] == 1
    assert res["requires_confirm"] is True
    assert res["affected_chapter_idxs"] == [1]
    assert "outline.main_line" in res["affected_outline_paths"]
    assert res["updated_characters"] == [{"id": res["updated_characters"][0]["id"],
                                          "name": new}]
    assert res["invalidations"], "payload 应记录 names_invalidations"

    fresh = await _read_job(db_session, "n_rename")
    p2 = json.loads(fresh.payload_json or "{}")
    assert p2["stale_after_rename"] is True
    assert p2["names_invalidations"][-1]["new_name"] == new
    assert p2["names_invalidations"][-1]["affected_chapter_idxs"] == [1]
    char = (await db_session.get(NovelCharacter, res["updated_characters"][0]["id"]))
    await db_session.refresh(char)
    assert char.name == new
    assert old in body.read_text(encoding="utf-8"), "不自动替换已生成正文"


@pytest.mark.asyncio
async def test_locked_slot_blocks_rename(db_session):
    await _seed_job(db_session, jid="n_lock")
    job = await _read_job(db_session, "n_lock")
    await names_mod.ensure_names(db_session, job)
    locked = await names_mod.lock_name(db_session, job, "P1", True)
    assert locked["locked"] is True

    with pytest.raises(NamingError) as exc:
        await names_mod.select_name(db_session, job, "P1", "林葭")
    assert exc.value.code == "slot_locked"

    unlocked = await names_mod.lock_name(db_session, job, "P1", False)
    assert unlocked["locked"] is False
    res = await names_mod.select_name(db_session, job, "P1", "林葭")
    assert res["name"] == "林葭"


# ------------------------------------------------------------- 导出 / 上架闸门
@pytest.mark.asyncio
async def test_export_gate_blocks_residual_placeholder(db_session, admin_token, tmp_path):
    dirty = tmp_path / "data" / "dirty.md"
    dirty.write_text("{{P1}}重生归来。", encoding="utf-8")
    clean = tmp_path / "data" / "clean.md"
    clean.write_text("陆子虞重生归来。", encoding="utf-8")

    await _seed_job(db_session, jid="n_dirty", title="干净书名")
    db_session.add(NovelChapterDraft(
        job_id="n_dirty", chapter_idx=1, version=1, title="第一章",
        body_path=str(dirty), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    await _seed_job(db_session, jid="n_clean", title="干净书名")
    db_session.add(NovelChapterDraft(
        job_id="n_clean", chapter_idx=1, version=1, title="第一章",
        body_path=str(clean), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.get("/api/novel/jobs/n_dirty/export", params={"format": "md"})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_RESIDUE"
        assert detail["placeholders"]
        assert any(p["token"] == "{{P1}}" for p in detail["placeholders"])

        r = await c.get("/api/novel/jobs/n_clean/export", params={"format": "md"})
        assert r.status_code == 200

        # 上架包额外覆盖 metadata（params.theme 有占位符 → 拦住；导出只看正文）
        r = await c.get("/api/novel/jobs/n_clean/publish-package")
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"

        r = await c.get("/api/novel/jobs/n_missing/export", params={"format": "md"})
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_export_gate_ignores_naming_enabled_flag(db_session, admin_token, monkeypatch, tmp_path):
    body = tmp_path / "data" / "dirty2.md"
    body.write_text("{{WORK1}}的开端。", encoding="utf-8")
    await _seed_job(db_session, jid="n_dirty2", title="干净书名")
    db_session.add(NovelChapterDraft(
        job_id="n_dirty2", chapter_idx=1, version=1, title="第一章",
        body_path=str(body), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    async with _client(admin_token) as c:
        r = await c.get("/api/novel/jobs/n_dirty2/export", params={"format": "md"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"


# --------------------------------------------------------------------- 接口
@pytest.mark.asyncio
async def test_names_api_endpoints(db_session, admin_token):
    await _seed_job(db_session, jid="n_api")
    async with _client(admin_token) as c:
        r = await c.get("/api/novel/jobs/n_api/names", params={"candidates": 2})
        assert r.status_code == 200
        data = r.json()
        assert data["has_slots"] is True
        assert data["skipped"] is False
        assert data["names_skipped"] is False
        assert data["names_version"] == 0
        assert [s["slot"] for s in data["slots"]] == ["P1", "P2", "WORK1"]
        assert all(s["name"] is None and s["missing"] is True for s in data["slots"])
        assert all(len(s["candidates"]) == 2 for s in data["slots"])
        assert all(s["next_batch"] == 1 for s in data["slots"])
        tokens = {p["token"] for p in data["job_placeholders"]}
        assert "{{P1}}" in tokens

        r = await c.get("/api/novel/jobs/n_api/names/candidates",
                        params={"slot": "P1", "batch": 0, "count": 3})
        assert r.status_code == 200
        cand = r.json()
        assert cand["slot"] == "P1" and cand["kind"] == "P"
        assert cand["batch"] == 0 and cand["next_batch"] == 1
        assert len(cand["candidates"]) == 3
        assert isinstance(cand["seed"], int)

        r = await c.get("/api/novel/jobs/n_api/names/candidates",
                        params={"slot": "P1", "batch": 1, "count": 3})
        nxt = r.json()
        assert nxt["next_batch"] == 2
        assert nxt["seed"] != cand["seed"], "换批应换 seed"

        r = await c.post("/api/novel/jobs/n_api/names/P1/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 200
        sel = r.json()
        assert sel["name"] == "沈砚舟" and sel["renamed"] is False
        assert sel["applied"] is True, "首次起名无需确认"
        assert sel["names_version"] == 0

        # 同任务内另一个槽位用同名 → 台账冲突
        r = await c.post("/api/novel/jobs/n_api/names/P2/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "name_conflict"

        r = await c.post("/api/novel/jobs/n_api/names/P1/lock", json={"locked": True})
        assert r.status_code == 200
        assert r.json()["locked"] is True

        r = await c.post("/api/novel/jobs/n_api/names/P1/select",
                         json={"name": "林葭"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "slot_locked"

        r = await c.post("/api/novel/jobs/n_api/names/P1/lock", json={"locked": False})
        assert r.status_code == 200
        assert r.json()["locked"] is False

        # W409：改名两段式——不传 confirm 只预览，不写库
        r = await c.post("/api/novel/jobs/n_api/names/P1/select",
                         json={"name": "林葭"})
        assert r.status_code == 200
        preview = r.json()
        assert preview["applied"] is False
        assert preview["requires_confirm"] is True
        assert preview["old_name"] == "沈砚舟" and preview["name"] == "林葭"
        assert preview["names_version"] == 0
        fresh = await _read_job(db_session, "n_api")
        assert fresh.names_version == 0, "未确认不得 bump names_version"

        r = await c.post("/api/novel/jobs/n_api/names/P1/select",
                         json={"name": "林葭", "confirm": True})
        assert r.status_code == 200
        renamed = r.json()
        assert renamed["renamed"] is True and renamed["applied"] is True
        assert renamed["names_version"] == 1
        assert renamed["old_name"] == "沈砚舟"
        assert renamed["affected_chapter_idxs"] == []
        fresh = await _read_job(db_session, "n_api")
        assert fresh.names_version == 1

        r = await c.post("/api/novel/jobs/n_api/names/skip", json={"skipped": True})
        assert r.status_code == 200
        skip = r.json()
        assert skip["names_skipped"] is True and skip["skipped"] is True
        r = await c.get("/api/novel/jobs/n_api/names", params={"candidates": 0})
        assert r.json()["skipped"] is True

        r = await c.post("/api/novel/jobs/n_api/names/skip", json={"skipped": False})
        assert r.status_code == 200
        back = r.json()
        assert back["names_skipped"] is False and back["skipped"] is False
        assert back["unresolved_slots"] == [], "取消跳过应补齐缺失槽位"
        fresh = await _read_job(db_session, "n_api")
        assert fresh.names_skipped is False


@pytest.mark.asyncio
async def test_names_api_errors(db_session, admin_token):
    await _seed_job(db_session, jid="n_err")
    await _seed_job(db_session, jid="n_err_legacy", slots=None)
    async with _client(admin_token) as c:
        r = await c.get("/api/novel/jobs/n_missing/names")
        assert r.status_code == 404
        r = await c.get("/api/novel/jobs/n_missing/names/candidates", params={"slot": "P1"})
        assert r.status_code == 404

        r = await c.get("/api/novel/jobs/n_err/names/candidates", params={"slot": "ZZ"})
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "NAME_SLOT_NOT_FOUND"

        r = await c.get("/api/novel/jobs/n_err/names", params={"candidates": 11})
        assert r.status_code == 422
        r = await c.get("/api/novel/jobs/n_err/names/candidates",
                        params={"slot": "P1", "count": 0})
        assert r.status_code == 422
        r = await c.get("/api/novel/jobs/n_err/names/candidates", params={})
        assert r.status_code == 422

        # 旧任务（无槽位）：读接口 has_slots=false，写接口统一 409
        r = await c.get("/api/novel/jobs/n_err_legacy/names")
        assert r.status_code == 200
        assert r.json()["has_slots"] is False
        r = await c.get("/api/novel/jobs/n_err_legacy/names/candidates",
                        params={"slot": "P1"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "NO_NAME_SLOTS"
        for path, body in (
            ("/api/novel/jobs/n_err_legacy/names/P1/select", {"name": "沈砚舟"}),
            ("/api/novel/jobs/n_err_legacy/names/P1/lock", {"locked": True}),
            ("/api/novel/jobs/n_err_legacy/names/skip", {"skipped": True}),
        ):
            r = await c.post(path, json=body)
            assert r.status_code == 409, path
            assert r.json()["detail"]["code"] == "NO_NAME_SLOTS", path


# ------------------------------------------------------- W409 改名两段式确认
@pytest.mark.asyncio
async def test_rename_preview_does_not_write(db_session, tmp_path):
    """`confirm=False` 的改名只预览：台账 / names_version / NovelCharacter / payload 全不变。"""
    await _seed_job(db_session, jid="n_preview")
    job = await _read_job(db_session, "n_preview")
    ctx = await names_mod.ensure_names(db_session, job)
    old = {e["slot"]: e["name"] for e in ctx["available_names"]}["P1"]
    new = "林葭"
    assert old != new

    body = tmp_path / "data" / "ch1.md"
    body.write_text(f"{old}站在城头，风很冷。", encoding="utf-8")
    db_session.add(NovelCharacter(
        job_id="n_preview", name=old, role="protagonist",
        first_appear_idx=1, updated_at=_now(),
    ))
    db_session.add(NovelChapterDraft(
        job_id="n_preview", chapter_idx=1, version=1,
        title=f"{old}初战", body_path=str(body), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    payload = json.loads(job.payload_json or "{}")
    payload["characters"] = [{"name": old, "role": "protagonist"}]
    payload["outline"] = {
        "main_line": f"{old}的成长线",
        "volumes": [{"idx": 1, "title": "第一卷", "summary": f"{old}入门"}],
        "chapters": [{"idx": 1, "title": f"{old}初战", "goal": "确立目标"}],
    }
    job.payload_json = json.dumps(payload, ensure_ascii=False)
    await db_session.commit()

    ledger_before = [r["name"] for r in await _ledger_rows(db_session, "n_preview")]
    preview = await names_mod.select_name(db_session, job, "P1", new, confirm=False)
    assert preview["applied"] is False
    assert preview["requires_confirm"] is True
    assert preview["renamed"] is True
    assert preview["name"] == new and preview["old_name"] == old
    assert preview["names_version"] == 0
    assert preview["affected_chapter_idxs"] == [1]
    assert "outline.main_line" in preview["affected_outline_paths"]
    assert preview["updated_characters"] == []
    assert preview["invalidations"] == []

    # 不落库
    assert [r["name"] for r in await _ledger_rows(db_session, "n_preview")] == ledger_before
    fresh = await _read_job(db_session, "n_preview")
    assert fresh.names_version == 0
    p2 = json.loads(fresh.payload_json or "{}")
    assert "names_invalidations" not in p2
    assert p2["characters"] == [{"name": old, "role": "protagonist"}]
    rows = (await db_session.execute(
        select(NovelCharacter).where(NovelCharacter.job_id == "n_preview")
    )).scalars().all()
    assert [c.name for c in rows] == [old]

    # 确认后才生效，且受影响集与预览一致
    applied = await names_mod.select_name(db_session, job, "P1", new, confirm=True)
    assert applied["applied"] is True and applied["renamed"] is True
    assert applied["affected_chapter_idxs"] == preview["affected_chapter_idxs"]
    assert applied["affected_outline_paths"] == preview["affected_outline_paths"]
    assert applied["names_version"] == 1
    assert applied["updated_characters"][0]["name"] == new
    assert old in body.read_text(encoding="utf-8"), "不自动替换已生成正文"


@pytest.mark.asyncio
async def test_select_api_rename_needs_confirm(db_session, admin_token, tmp_path):
    """接口层：改名不带 confirm → 200 但 applied=false 且不落库；带 confirm 才生效。"""
    await _seed_job(db_session, jid="n_api2")
    job = await _read_job(db_session, "n_api2")
    ctx = await names_mod.ensure_names(db_session, job)
    old = {e["slot"]: e["name"] for e in ctx["available_names"]}["P1"]
    new = "林葭"

    body = tmp_path / "data" / "ch1.md"
    body.write_text(f"{old}站在城头。", encoding="utf-8")
    db_session.add(NovelCharacter(
        job_id="n_api2", name=old, role="protagonist",
        first_appear_idx=1, updated_at=_now(),
    ))
    db_session.add(NovelChapterDraft(
        job_id="n_api2", chapter_idx=1, version=1,
        title=f"{old}初战", body_path=str(body), status="draft",
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.post("/api/novel/jobs/n_api2/names/P1/select", json={"name": new})
        assert r.status_code == 200
        preview = r.json()
        assert preview["applied"] is False and preview["requires_confirm"] is True
        assert preview["old_name"] == old and preview["name"] == new
        assert preview["affected_chapter_idxs"] == [1]
        assert preview["names_version"] == 0

        # 不落库：names_version / 台账 / 角色名
        fresh = await _read_job(db_session, "n_api2")
        assert fresh.names_version == 0
        assert {r["slot"]: r["name"] for r in await _ledger_rows(db_session, "n_api2")}["P1"] == old
        char = (await db_session.execute(
            select(NovelCharacter).where(NovelCharacter.job_id == "n_api2")
        )).scalar_one()
        assert char.name == old

        r = await c.post("/api/novel/jobs/n_api2/names/P1/select",
                         json={"name": new, "confirm": True})
        assert r.status_code == 200
        applied = r.json()
        assert applied["applied"] is True and applied["renamed"] is True
        assert applied["names_version"] == 1
        assert applied["affected_chapter_idxs"] == preview["affected_chapter_idxs"]
        assert applied["affected_outline_paths"] == preview["affected_outline_paths"]
        fresh = await _read_job(db_session, "n_api2")
        char = (await db_session.execute(
            select(NovelCharacter).where(NovelCharacter.job_id == "n_api2")
        )).scalar_one()
        await db_session.refresh(char)
        assert char.name == new


@pytest.mark.asyncio
async def test_select_api_first_name_and_same_name_no_confirm(db_session, admin_token):
    """首次起名 / 同名重选：非改名，不传 confirm 也直接生效。"""
    await _seed_job(db_session, jid="n_api3")
    async with _client(admin_token) as c:
        r = await c.post("/api/novel/jobs/n_api3/names/P1/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 200
        first = r.json()
        assert first["applied"] is True
        assert first["renamed"] is False
        assert first["requires_confirm"] is False
        assert first["names_version"] == 0

        r = await c.post("/api/novel/jobs/n_api3/names/P1/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 200
        same = r.json()
        assert same["applied"] is True
        assert same["renamed"] is False
        assert same["requires_confirm"] is False
        fresh = await _read_job(db_session, "n_api3")
        assert fresh.names_version == 0


@pytest.mark.asyncio
async def test_select_api_errors_precede_confirm(db_session, admin_token):
    """锁定 / 台账重名先抛错误（409），不退化成 requires_confirm。"""
    await _seed_job(db_session, jid="n_api4")
    job = await _read_job(db_session, "n_api4")
    ctx = await names_mod.ensure_names(db_session, job)
    p1_name = {e["slot"]: e["name"] for e in ctx["available_names"]}["P1"]
    async with _client(admin_token) as c:
        r = await c.post("/api/novel/jobs/n_api4/names/P1/lock", json={"locked": True})
        assert r.status_code == 200
        for payload_body in ({"name": "林葭"}, {"name": "林葭", "confirm": True}):
            r = await c.post("/api/novel/jobs/n_api4/names/P1/select", json=payload_body)
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "slot_locked"
            assert "requires_confirm" not in r.json()

        # 重名：P2 想叫 P1 已有的名字，未确认也直接 409
        r = await c.post("/api/novel/jobs/n_api4/names/P2/select",
                         json={"name": p1_name})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "name_conflict"

        fresh = await _read_job(db_session, "n_api4")
        assert fresh.names_version == 0

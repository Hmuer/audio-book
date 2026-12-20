# -*- coding: utf-8 -*-
"""W399：漫剧起名阶段接入（ensure_names / 占位符渲染 / 改名失效 / 残留拦截）。

全部用 stub/确定性 naming 词库，不调真实 LLM / 付费 / 网络。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.core.config import settings
from backend.app.db.models import (
    DramaAuthorization,
    DramaAsset,
    DramaEpisode,
    DramaProject,
    DramaShot,
    InspirationItem,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import (
    create_drama_project,
    names as names_mod,
    outline as outline_mod,
    volumes as volumes_mod,
    script as script_mod,
)
from backend.app.services.drama import content_versions as cv
from backend.app.services.drama.schemas import (
    CharacterSpec,
    OutlineLayer,
    OutlineResult,
    SceneSpec,
)
from backend.app.services.drama.util import jload
from backend.app.services.naming import NamingError
from backend.app.services.naming import ledger as naming_ledger

SLOTS = [
    {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
     "era": "ancient", "tone": ["清冷"], "count": 1},
    {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction", "gender": None,
     "era": "ancient", "tone": ["邪道"], "count": 1},
    {"slot": "PLACE1", "kind": "PLACE", "role": "core_scene", "gender": None,
     "era": "ancient", "tone": ["幽"], "count": 1},
]


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _slots_json(slots=None):
    return json.dumps(SLOTS if slots is None else slots, ensure_ascii=False)


def _client(token):
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _seed_project(db_session, *, pid="d_w399", slots=SLOTS, **overrides):
    project = DramaProject(
        id=pid, owner_user_id=1,
        title=overrides.pop("title", "{{P1}}被{{SECT1}}逐出后"),
        logline=overrides.pop("logline", "{{P1}}在{{PLACE1}}重新开始"),
        theme=overrides.pop("theme", "{{P1}}的隐忍反杀"),
        hook=overrides.pop("hook", "{{SECT1}}除名{{P1}}"),
        protagonist_json=overrides.pop(
            "protagonist_json",
            json.dumps({"identity": "{{P1}}——{{SECT1}}外门弟子"}, ensure_ascii=False),
        ),
        name_slots_json=_slots_json(slots) if slots is not None else None,
        created_at=_now(), updated_at=_now(),
        **overrides,
    )
    db_session.add(project)
    await db_session.commit()
    return project


# ------------------------------------------------------------------ ensure_names
@pytest.mark.asyncio
async def test_ensure_names_idempotent_and_auto_adopt(db_session):
    project = await _seed_project(db_session)
    ctx1 = await names_mod.ensure_names(db_session, project)
    assert ctx1["has_slots"] is True
    assert [g["slot"] for g in ctx1["generated"]] == ["P1", "SECT1", "PLACE1"]
    names1 = {e["slot"]: e["name"] for e in ctx1["available_names"]}
    assert all(names1.values())
    assert project.names_version == 0

    ctx2 = await names_mod.ensure_names(db_session, project)
    assert ctx2["generated"] == []
    names2 = {e["slot"]: e["name"] for e in ctx2["available_names"]}
    assert names2 == names1
    rows = await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
        include_superseded=True,
    )
    assert len(rows) == 3, "重复 ensure_names 不应重复生成台账行"


@pytest.mark.asyncio
async def test_ensure_names_does_not_overwrite_locked_or_selected(db_session):
    project = await _seed_project(db_session)
    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
        slot="P1", kind="P", name="沈砚舟", source="manual", locked=True,
    )
    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
        slot="SECT1", kind="SECT", name="落霞宗", source="manual", locked=False,
    )
    ctx = await names_mod.ensure_names(db_session, project)
    generated = [g["slot"] for g in ctx["generated"]]
    assert generated == ["PLACE1"], "已有名字的槽位（锁定/手选）都不能被覆盖"
    names = {e["slot"]: e["name"] for e in ctx["available_names"]}
    assert names["P1"] == "沈砚舟" and names["SECT1"] == "落霞宗"
    entries = await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
    )
    p1 = next(e for e in entries if e["slot"] == "P1")
    assert p1["locked"] is True


@pytest.mark.asyncio
async def test_no_slots_keeps_legacy_behavior(db_session):
    project = await _seed_project(db_session, pid="d_legacy", slots=None,
                                  title="没有槽位的旧项目", theme="旧主题")
    ctx = await names_mod.ensure_names(db_session, project)
    assert ctx["has_slots"] is False and ctx["generated"] == []
    assert ctx["available_names"] == [] and ctx["mapping"] == {}
    rows = await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
    )
    assert rows == []
    prompt = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx)
    assert "可用名清单" not in prompt and "没有槽位的旧项目" in prompt


@pytest.mark.asyncio
async def test_slot_tone_filter_uses_single_valid_value(db_session):
    """W401/W400：槽位 tone 是数组，但 naming.generate 只收单个且必须在 kind 词表内。"""
    slots = [
        {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
         "era": "ancient", "tone": ["不存在的气质", "清冷"], "count": 1},
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["清冷", "邪道"], "count": 1},
        {"slot": "PLACE1", "kind": "PLACE", "role": "core_scene",
         "gender": None, "era": "ancient", "tone": ["孤绝"], "count": 1},
    ]
    project = await _seed_project(db_session, pid="d_tone", slots=slots)
    # 非法 tone 全部丢弃，不触发 400；合法 tone 只传单个
    kind, kwargs = names_mod._slot_generate_params(slots[0], count=1)
    assert kind == "P" and kwargs.get("tone") == "清冷"
    _, kwargs = names_mod._slot_generate_params(slots[1], count=1)
    assert kwargs.get("tone") == "邪道"
    _, kwargs = names_mod._slot_generate_params(slots[2], count=1)
    assert "tone" not in kwargs
    ctx = await names_mod.ensure_names(db_session, project)
    assert {g["slot"] for g in ctx["generated"]} == {"P1", "SECT1", "PLACE1"}
    assert all(g["tier"] == "full" for g in ctx["generated"])
    # 并行 W398 的 slots_to_naming_params 输出形状若是单字符串，保持可用
    try:
        from backend.app.services.naming import placeholders as ph

        params = ph.slots_to_naming_params(slots[0])
        assert not isinstance(params.get("tone"), list)
        assert params.get("tone") == "清冷"
    except ImportError:  # placeholders 尚未落地时本单内置实现兜底
        pass


@pytest.mark.asyncio
async def test_ensure_names_falls_back_on_insufficient_candidates(db_session, monkeypatch):
    """筛选组合候选不足：放宽 tone → 放宽 era → 推荐池；记录降级；不阻塞。"""
    real_generate = names_mod._naming_core.generate
    calls: list[dict] = []

    def _fake(kind, count=1, **kwargs):
        calls.append({
            k: kwargs.get(k) for k in ("tone", "era", "gender", "surname", "length")
            if k in kwargs
        })
        # 只要还有 tone/era 筛选就模拟 insufficient_candidates
        if kwargs.get("tone") or kwargs.get("era"):
            raise NamingError("insufficient_candidates", "mock 可用候选不足")
        return real_generate(kind, count, **kwargs)

    monkeypatch.setattr(names_mod._naming_core, "generate", _fake)
    slots = [
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["邪道"], "count": 1},
        {"slot": "SECT2", "kind": "SECT", "role": "neutral_faction",
         "gender": None, "era": None, "tone": ["邪道"], "count": 1},
    ]
    project = await _seed_project(db_session, pid="d_fallback", slots=slots)
    ctx = await names_mod.ensure_names(db_session, project)
    by_slot = {g["slot"]: g for g in ctx["generated"]}
    assert by_slot["SECT1"]["tier"] == "relax_era"
    assert by_slot["SECT1"]["degraded"] is True
    assert set(by_slot["SECT1"]["dropped_filters"]) == {"tone", "era"}
    assert by_slot["SECT2"]["tier"] == "relax_tone"
    assert by_slot["SECT2"]["dropped_filters"] == ["tone"]
    assert all(g["name"] for g in by_slot.values())
    assert ctx["degraded_slots"]
    # 调用顺序：full 失败 → 放宽 tone → 放宽 era
    assert any("tone" in c for c in calls)
    assert any(not c for c in calls), "最后必须落到不传筛选的推荐池/放宽后的池"
    entries = await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
    )
    assert {e["slot"] for e in entries} == {"SECT1", "SECT2"}


@pytest.mark.asyncio
async def test_ensure_names_insufficient_all_tiers_skips_slot_without_blocking(
    db_session, monkeypatch,
):
    def _always_insufficient(kind, count=1, **kwargs):
        raise NamingError("insufficient_candidates", "mock 永远不足")

    monkeypatch.setattr(names_mod._naming_core, "generate", _always_insufficient)
    slots = [
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["邪道"], "count": 1},
        {"slot": "PLACE1", "kind": "PLACE", "role": "core_scene",
         "gender": None, "era": "ancient", "tone": ["幽"], "count": 1},
    ]
    project = await _seed_project(db_session, pid="d_fail", slots=slots)
    ctx = await names_mod.ensure_names(db_session, project)
    assert ctx["generated"] == []
    assert {f["slot"] for f in ctx["failed_slots"]} == {"SECT1", "PLACE1"}
    assert "insufficient" in ctx["failed_slots"][0]["error"]
    # 不抛错、不写台账、不阻塞 outline；占位符在 prompt 里被清掉
    assert await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
    ) == []
    prompt = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx)
    assert "{{P1}}" not in prompt and "{{SECT1}}" not in prompt


@pytest.mark.asyncio
async def test_slot_count_gt_one_is_explicitly_unsupported(
    _isolate_data_dir, db_session, admin_token,
):
    slots = [
        {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
         "era": "ancient", "tone": ["清冷"], "count": 2},
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["邪道"], "count": 1},
    ]
    project = await _seed_project(db_session, pid="d_count", slots=slots)
    ctx = await names_mod.ensure_names(db_session, project)
    assert [g["slot"] for g in ctx["generated"]] == ["SECT1"]
    assert ctx["unsupported_slots"] == ["P1"]
    entries = await naming_ledger.list_entries(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
    )
    assert [e["slot"] for e in entries] == ["SECT1"]
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_count/names?candidates=0")
        assert r.status_code == 200
        p1 = next(x for x in r.json()["slots"] if x["slot"] == "P1")
        assert p1["count"] == 2 and p1["count_supported"] is False
        assert "count=2" in p1["warning"]
        r = await c.get("/api/drama/projects/d_count/names/candidates?slot=P1")
        assert r.status_code == 422 and r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"
        r = await c.post("/api/drama/projects/d_count/names/P1/select",
                         json={"name": "林葭"})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"
        r = await c.post("/api/drama/projects/d_count/names/P1/lock", json={"locked": True})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "UNSUPPORTED_SLOT_COUNT"


# ------------------------------------------------------------------ 占位符渲染 / prompt 注入
@pytest.mark.asyncio
async def test_prompt_injects_names_and_renders_placeholders(db_session):
    project = await _seed_project(db_session)
    ctx = await names_mod.ensure_names(db_session, project)
    names = {e["slot"]: e["name"] for e in ctx["available_names"]}
    prompt = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx)
    assert "可用名清单" in prompt and "不得自造专名" in prompt
    for name in names.values():
        assert name in prompt
    for token in ("{{P1}}", "{{SECT1}}", "{{PLACE1}}"):
        assert token not in prompt
    assert names["P1"] in prompt and names["SECT1"] in prompt
    # 卷纲 / 集纲 / 分集剧本 prompt 同样注入清单且不把占位符交给 LLM
    vol_block = volumes_mod._outline_block(project, ctx)
    assert names["P1"] in vol_block and "{{P1}}" not in vol_block
    script_prompt = script_mod.build_script_prompt(
        project, 1, "", outline={}, characters=[], scenes=[], props=[],
        name_ctx=ctx,
    )
    assert "可用名清单" in script_prompt and "不得自造专名" in script_prompt
    for token in ("{{P1}}", "{{SECT1}}", "{{PLACE1}}"):
        assert token not in script_prompt
    assert names["P1"] in script_prompt


@pytest.mark.asyncio
async def test_skip_clears_placeholders_and_uses_old_behavior(db_session):
    project = await _seed_project(db_session, pid="d_skip", names_skipped=True)
    ctx = await names_mod.ensure_names(db_session, project)
    assert ctx["skipped"] is True and ctx["generated"] == []
    assert ctx["available_names"] == [] and ctx["mapping"] == {}
    prompt = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx)
    assert "可用名清单" not in prompt
    for token in ("{{P1}}", "{{SECT1}}", "{{PLACE1}}"):
        assert token not in prompt
    assert "{{" not in prompt
    # 跳过后导出闸门也不因项目模板占位符阻断（旧行为：清掉占位符）
    residues = await names_mod.project_placeholder_residue(db_session, project)
    assert residues == []


@pytest.mark.asyncio
async def test_naming_disabled_only_stops_new_generation(db_session, monkeypatch):
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    project = await _seed_project(db_session, pid="d_off")
    ctx = await names_mod.ensure_names(db_session, project)
    assert ctx["generated"] == [] and ctx["available_names"] == []
    prompt = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx)
    assert "可用名清单" not in prompt and "{{P1}}" not in prompt
    # 已有台账名仍可使用
    await naming_ledger.write_entry(
        db_session, owner_user_id=1, owner_type="drama", owner_id=project.id,
        slot="P1", kind="P", name="沈砚舟", source="manual", locked=False,
    )
    ctx2 = await names_mod.load_name_context(db_session, project)
    assert "沈砚舟" in ctx2["mapping"].values()
    prompt2 = outline_mod.build_outline_prompt(project, used_names=[], name_ctx=ctx2)
    assert "沈砚舟" in prompt2 and "可用名清单" in prompt2
    # 未解析的 SECT1 仍被清掉，不交给 LLM
    assert "{{SECT1}}" not in prompt2


@pytest.mark.asyncio
async def test_naming_disabled_still_blocks_residual_placeholder(db_session, monkeypatch):
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    project = await _seed_project(db_session, pid="d_off_block")
    residues = await names_mod.project_placeholder_residue(db_session, project)
    tokens = {r["token"] for r in residues}
    assert "{{P1}}" in tokens and "{{SECT1}}" in tokens


# ------------------------------------------------------------------ persist_outline name_slot
@pytest.mark.asyncio
async def test_persist_outline_records_asset_name_slot(db_session):
    project = await _seed_project(db_session, pid="d_slot")
    ctx = await names_mod.ensure_names(db_session, project)
    p1_name = ctx["mapping"]["P1"]
    result = OutlineResult(
        outline=OutlineLayer(
            synopsis="主角被逐出宗门后在凡间重新开始。",
            selling_points=["逆袭", "反转"],
            protagonist=f"{p1_name}，外门弟子",
            antagonist_force="宗门长老",
            genre_taste="古风逆袭",
            creation_mode="original",
            source_note="",
        ),
        characters=[CharacterSpec(
            name=p1_name, role_type="protagonist", gender="female",
            profile="外门弟子，性子清冷",
        )],
        scenes=[SceneSpec(
            name="山门外", scene_type="exterior", drama_function="主角被逐出宗门",
            action_constraints="山门石阶仅容一人通过",
            reusable_positions="山门石阶前",
            locked_prompt="空旷的古代山门外石阶，薄雾笼罩山门牌坊，青石台阶湿润延伸至远处密林",
        )],
        props=[],
    )
    await outline_mod.persist_outline(project.id, 1, project, result)
    async with get_session_factory()() as s:
        from sqlalchemy import select

        asset = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == project.id,
                DramaAsset.kind == "character",
            )
        )).scalars().first()
        assert asset is not None
        profile = jload(asset.profile_json, {})
        assert profile.get("name_slot") == "P1"


@pytest.mark.asyncio
async def test_generate_outline_stub_llm_sees_names_not_placeholders(db_session):
    """直接调 generate_outline（不传 name_ctx）也应自动读台账并注入清单；绝不调真实 LLM。"""
    project = await _seed_project(db_session, pid="d_stub")
    ctx = await names_mod.ensure_names(db_session, project)
    p1_name = ctx["mapping"]["P1"]

    class _StubLLM:
        def __init__(self):
            self.prompts: list[str] = []

        async def chat_structured(self, prompt, schema, **kwargs):
            self.prompts.append(prompt)
            return OutlineResult(
                outline=OutlineLayer(
                    synopsis="主角被逐出宗门后在凡间重新开始并逐步反击。",
                    selling_points=["逆袭", "反转"],
                    protagonist=f"{p1_name}，外门弟子",
                    antagonist_force="宗门长老",
                    genre_taste="古风逆袭",
                    creation_mode="original",
                    source_note="",
                ),
                characters=[CharacterSpec(
                    name=p1_name, role_type="protagonist", gender="female",
                    profile="外门弟子，性子清冷，被逐出后隐忍谋算。",
                )],
                scenes=[SceneSpec(
                    name="山门外", scene_type="exterior", drama_function="主角被逐出宗门",
                    action_constraints="山门石阶仅容一人通过",
                    reusable_positions="山门石阶前",
                    locked_prompt="空旷的古代山门外石阶，薄雾笼罩山门牌坊，青石台阶湿润延伸至远处密林",
                )],
                props=[],
            )

    llm = _StubLLM()
    result = await outline_mod.generate_outline(llm, project)
    assert result is not None and llm.prompts
    prompt = llm.prompts[0]
    assert "可用名清单" in prompt and p1_name in prompt
    assert "{{P1}}" not in prompt and "{{SECT1}}" not in prompt


# ------------------------------------------------------------------ 改名失效
@pytest.mark.asyncio
async def test_select_name_first_naming_has_no_invalidation(db_session):
    project = await _seed_project(db_session, pid="d_first")
    res = await names_mod.select_name(db_session, project, "P1", "沈砚舟", actor_user_id=1)
    assert res["renamed"] is False and res["names_version"] == 0
    assert res["invalidations"] == [] and res["affected_episode_ids"] == []
    assert res["name"] == "沈砚舟"


@pytest.mark.asyncio
async def test_rename_bumps_version_and_invalidates_asset_profile(db_session):
    await cv.ensure_content_schema()
    project = await _seed_project(db_session, pid="d_rename")
    ctx = await names_mod.ensure_names(db_session, project)
    old_name = ctx["mapping"]["P1"]
    asset = DramaAsset(
        owner_user_id=1, drama_id=project.id, kind="character", name=old_name,
        profile_json=json.dumps({"name_slot": "P1", "profile": "旧设定"}, ensure_ascii=False),
        desc_json=json.dumps({"desc": "旧描述"}), status="draft",
    )
    episode = DramaEpisode(
        id="ep_rename", owner_user_id=1, drama_id=project.id, idx=1,
        title="第1集", status="scripted", text_status="scripted",
        script_json=json.dumps({"synopsis": f"{old_name}被逐出宗门"}, ensure_ascii=False),
        scenes_json=json.dumps([{"scene_no": "1-1", "content": f"{old_name}在山门外"}],
                               ensure_ascii=False),
        created_at=_now(), updated_at=_now(),
    )
    db_session.add_all([asset, episode])
    await db_session.commit()
    await db_session.refresh(asset)
    shot = DramaShot(
        owner_user_id=1, drama_id=project.id, episode_id=episode.id, idx=1,
        scene_desc=f"{old_name}站在山门外", asset_ids_json=json.dumps([asset.id]),
        lines_json=json.dumps([{"speaker_asset_id": 0, "text": f"{old_name}必须回去"}],
                              ensure_ascii=False),
        duration_sec=10, image_prompt="", video_prompt="",
        created_at=_now(), updated_at=_now(),
    )
    db_session.add(shot)
    await db_session.commit()

    res = await names_mod.select_name(db_session, project, "P1", "林葭", actor_user_id=1)
    assert res["renamed"] is True and res["names_version"] == 1
    assert res["requires_confirm"] is True
    assert res["affected_episode_ids"] == [episode.id]
    assert res["invalidations"]
    from backend.app.services.drama import content_invalidation as inv_mod

    for inv in res["invalidations"]:
        full = await inv_mod.get_invalidation(db_session, int(inv["id"]))
        assert full["source_target_type"] == "asset_profile"
        assert full["affected_episode_ids"] == [episode.id]
    assert res["updated_assets"] == [{"id": int(asset.id), "kind": "character", "name": "林葭"}]

    await db_session.refresh(asset)
    await db_session.refresh(episode)
    assert asset.name == "林葭"
    # 不自动替换已生成文本
    assert old_name in (episode.script_json or "")
    assert old_name in (episode.scenes_json or "")
    # 资产名也按槽位更新（profile name_slot 保留），内容版本 hash 与实际内容一致
    profile = jload(asset.profile_json, {})
    assert profile.get("name_slot") == "P1"
    content = await cv.read_business_content(db_session, project.id, "asset_profile", str(asset.id))
    cur = await cv.current_version_row(db_session, project.id, "asset_profile", str(asset.id))
    assert cur is not None and int(cur["version"]) == 1
    assert cur["content_hash"] == cv.content_hash(content)
    assert content.get("name") == "林葭"
    # pending 失效记录可被三选一确认
    pending = await inv_mod.list_pending(db_session, project.id)
    assert any(inv["id"] == res["invalidations"][0]["id"] for inv in pending)


@pytest.mark.asyncio
async def test_locked_slot_blocks_rename(db_session):
    project = await _seed_project(db_session, pid="d_lock")
    await names_mod.ensure_names(db_session, project)
    await names_mod.lock_name(db_session, project, "P1", True, owner_user_id=1)
    with pytest.raises(NamingError) as exc:
        await names_mod.select_name(db_session, project, "P1", "林葭", actor_user_id=1)
    assert exc.value.code == "slot_locked"
    locked = await names_mod.lock_name(db_session, project, "P1", False, owner_user_id=1)
    assert locked["locked"] is False


# ------------------------------------------------------------------ API 契约
@pytest.mark.asyncio
async def test_names_api_list_candidates_lock_select_skip(
    _isolate_data_dir, db_session, admin_token,
):
    project = await _seed_project(db_session, pid="d_api", slots=None, title="接口测试")
    project.name_slots_json = _slots_json()
    project.names_skipped = False
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_api/names?candidates=2")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["has_slots"] is True and len(body["slots"]) == 3
        for slot in body["slots"]:
            assert len(slot["candidates"]) == 2 and slot["name"] is None

        r = await c.get("/api/drama/projects/d_api/names/candidates?slot=P1&batch=0&count=3")
        assert r.status_code == 200, r.text
        cand = r.json()
        assert cand["slot"] == "P1" and cand["next_batch"] == 1
        assert len(cand["candidates"]) == 3 and isinstance(cand["seed"], int)
        r = await c.get("/api/drama/projects/d_api/names/candidates?slot=P1&batch=1&count=3")
        assert r.status_code == 200 and r.json()["next_batch"] == 2
        assert r.json()["seed"] != cand["seed"]

        r = await c.post("/api/drama/projects/d_api/names/P1/select",
                         json={"name": "沈砚舟"})
        assert r.status_code == 200, r.text
        first = r.json()
        assert first["renamed"] is False and first["names_version"] == 0

        r = await c.post("/api/drama/projects/d_api/names/P1/lock", json={"locked": True})
        assert r.status_code == 200 and r.json()["locked"] is True
        r = await c.post("/api/drama/projects/d_api/names/P1/select",
                         json={"name": "林葭"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "slot_locked"

        r = await c.post("/api/drama/projects/d_api/names/P1/lock", json={"locked": False})
        assert r.status_code == 200
        r = await c.post("/api/drama/projects/d_api/names/P1/select",
                         json={"name": "林葭"})
        assert r.status_code == 200, r.text
        renamed = r.json()
        assert renamed["renamed"] is True and renamed["names_version"] == 1
        assert renamed["affected_episode_ids"] == []

        r = await c.post("/api/drama/projects/d_api/names/skip", json={"skipped": True})
        assert r.status_code == 200 and r.json()["names_skipped"] is True
        r = await c.get("/api/drama/projects/d_api/names?candidates=0")
        assert r.status_code == 200 and r.json()["skipped"] is True

        r = await c.post("/api/drama/projects/d_api/names/skip", json={"skipped": False})
        assert r.status_code == 200, r.text
        after = r.json()
        assert after["names_skipped"] is False
        assert after["unresolved_slots"] == []


@pytest.mark.asyncio
async def test_names_api_no_slots_legacy_project(_isolate_data_dir, db_session, admin_token):
    await _seed_project(db_session, pid="d_api_old", slots=None, title="旧项目")
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/projects/d_api_old/names")
        assert r.status_code == 200
        body = r.json()
        assert body["has_slots"] is False and body["slots"] == []
        r = await c.get("/api/drama/projects/d_api_old/names/candidates?slot=P1")
        assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_NAME_SLOTS"


@pytest.mark.asyncio
async def test_create_project_copies_name_slots_from_inspiration(db_session):
    item = InspirationItem(
        owner_user_id=1, run_id="run_w399", item_date=date.today(),
        title="{{P1}}被逐出后", logline="{{P1}}在{{PLACE1}}重新开始",
        recommended_type="drama", audience="female", genre_major="古风",
        genre_minor="逆袭", theme="{{P1}}的隐忍反杀", hook="{{SECT1}}除名",
        dedupe_key="w399-item", name_slots_json=_slots_json(),
    )
    db_session.add(item)
    old_item = InspirationItem(
        owner_user_id=1, run_id="run_w399", item_date=date.today(),
        title="旧灵感", logline="", recommended_type="drama", audience="male",
        genre_major="都市", genre_minor="逆袭", theme="t", hook="h",
        dedupe_key="w399-old", name_slots_json=None,
    )
    db_session.add(old_item)
    await db_session.commit()
    project, existed = await create_drama_project(
        db_session, owner_user_id=1, title=item.title, logline=item.logline,
        source_inspiration_id=item.id,
    )
    assert existed is False
    assert project.name_slots_json == _slots_json()
    old_project, _ = await create_drama_project(
        db_session, owner_user_id=1, title=old_item.title,
        source_inspiration_id=old_item.id,
    )
    assert old_project.name_slots_json is None


# ------------------------------------------------------------------ 提交 / 合成 / 导出拦截
@pytest.mark.asyncio
async def test_episode_script_patch_blocks_placeholder(
    _isolate_data_dir, db_session, admin_token,
):
    await _seed_project(db_session, pid="d_patch", slots=None, title="内容提交")
    db_session.add(DramaEpisode(
        id="ep_patch", owner_user_id=1, drama_id="d_patch", idx=1,
        title="第1集", status="scripted", created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()

    async with _client(admin_token) as c:
        good = {"script": {"synopsis": "正常"}, "scenes": [
            {"scene_no": "1-1", "content": "正常剧情"}]}
        r = await c.patch("/api/drama/content/episode_script/ep_patch",
                          json={"expected_version": 0, "content": good})
        assert r.status_code == 200, r.text
        bad = {"script": {"synopsis": "{{P1}}登场"}, "scenes": [
            {"scene_no": "1-1", "content": "{{P1}}登场"}]}
        r = await c.patch("/api/drama/content/episode_script/ep_patch",
                          json={"expected_version": 1, "content": bad})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_RESIDUE"
        assert any(p["token"] == "{{P1}}" for p in detail["placeholders"])
    cur = await cv.current_version_row(db_session, "d_patch", "episode_script", "ep_patch")
    assert cur is not None and int(cur["version"]) == 1, "被拦的提交不得写入新版本"


@pytest.mark.asyncio
async def test_rollback_to_placeholder_version_blocked(
    _isolate_data_dir, db_session, admin_token,
):
    await cv.ensure_content_schema()
    await _seed_project(db_session, pid="d_rb", slots=None, title="回滚")
    db_session.add(DramaEpisode(
        id="ep_rb", owner_user_id=1, drama_id="d_rb", idx=1,
        title="第1集", status="scripted", created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()
    # 直接写一个带占位符的历史版本（绕过提交入口，模拟历史/异常数据）
    dirty = {"script": {"synopsis": "{{P1}}"}, "scenes": [{"scene_no": "1-1", "content": "{{P1}}"}]}
    ver = await cv.append_content_version(
        db_session, drama_id="d_rb", target_type="episode_script",
        target_id="ep_rb", content=dirty, source="ai", write_business=False,
    )
    await db_session.commit()
    assert ver is not None
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/content/episode_script/ep_rb/rollback",
                         json={"to_version": int(ver["version"]), "expected_version": 1})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"


@pytest.mark.asyncio
async def test_download_ticket_blocks_placeholder_and_naming_off(
    _isolate_data_dir, db_session, admin_token, monkeypatch,
):
    await _seed_project(db_session, pid="d_dl", slots=None, title="导出测试")
    db_session.add(DramaEpisode(
        id="ep_dl", owner_user_id=1, drama_id="d_dl", idx=1,
        title="第1集", status="video_ready", video_status="ready",
        script_json=json.dumps({"synopsis": "{{P1}}登场"}, ensure_ascii=False),
        scenes_json=json.dumps([{"scene_no": "1-1", "content": "{{P1}}登场"}],
                               ensure_ascii=False),
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/episodes/ep_dl/download-ticket?variant=storyboard")
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"
    # NAMING_ENABLED=false 不关闭残留拦截
    monkeypatch.setattr(settings, "NAMING_ENABLED", False)
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/episodes/ep_dl/download-ticket?variant=storyboard")
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"


@pytest.mark.asyncio
async def test_project_placeholder_rendered_or_blocks(_isolate_data_dir, db_session):
    project = await _seed_project(db_session, pid="d_proj_res", title="{{P1}}的逆袭")
    residues = await names_mod.project_placeholder_residue(db_session, project)
    assert any(r["token"] == "{{P1}}" for r in residues)
    await names_mod.ensure_names(db_session, project)
    residues2 = await names_mod.project_placeholder_residue(db_session, project)
    assert residues2 == [], "台账已有名字时项目源字段按名字渲染，不阻断导出"


@pytest.mark.asyncio
async def test_compose_submit_blocks_placeholder(_isolate_data_dir, db_session, admin_token):
    await _seed_project(
        db_session, pid="d_comp", slots=None, title="合成测试",
        outline_json=json.dumps({"synopsis": "x", "selling_points": ["y"]}, ensure_ascii=False),
    )
    db_session.add(DramaEpisode(
        id="ep_comp", owner_user_id=1, drama_id="d_comp", idx=1,
        title="第1集", status="video_ready", video_status="ready",
        script_json=json.dumps({"synopsis": "{{P1}}登场"}, ensure_ascii=False),
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_comp/stage/compose",
                         json={"episode_id": "ep_comp"})
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "PLACEHOLDER_RESIDUE"
    from sqlalchemy import select
    from backend.app.db.models import DramaGenerationTask

    async with get_session_factory()() as s:
        rows = list((await s.execute(
            select(DramaGenerationTask).where(DramaGenerationTask.drama_id == "d_comp")
        )).scalars().all())
        assert rows == [], "被占位符闸门拦下时不得提交合成任务"


@pytest.mark.asyncio
async def test_compose_service_blocks_placeholder(_isolate_data_dir, db_session):
    from backend.app.services.drama import compose as compose_mod

    await _seed_project(db_session, pid="d_comp_svc", slots=None, title="合成服务")
    db_session.add(DramaEpisode(
        id="ep_comp_svc", owner_user_id=1, drama_id="d_comp_svc", idx=1,
        title="第1集", status="video_ready",
        script_json=json.dumps({"synopsis": "{{P1}}登场"}, ensure_ascii=False),
        created_at=_now(), updated_at=_now(),
    ))
    await db_session.commit()
    with pytest.raises(names_mod.PlaceholderResidue) as exc:
        await compose_mod.compose_storyboard_mp4("d_comp_svc", "ep_comp_svc", "9:16", "storyboard")
    assert "{{P1}}" in str(exc.value) or "占位符" in str(exc.value)


# ---------------------------------------------- W410：项目源字段编辑占位符校验
@pytest.mark.asyncio
async def test_patch_project_accepts_valid_placeholder_and_keeps_slots(
    _isolate_data_dir, db_session, admin_token,
):
    """有槽位项目：合法占位符 logline + 常规 title 保存通过；未引用 slot 不裁剪。"""
    project = await _seed_project(
        db_session, pid="d_w410_ok", title="逆袭归来",
        logline="{{P1}}从零开始", theme="主题",
        hook="钩子", protagonist_json="{}",
    )
    slots_before = project.name_slots_json
    assert slots_before is not None
    async with _client(admin_token) as c:
        # SECT1 / PLACE1 在当前整体文本视图里都未被引用，校验仍应通过且槽位保留
        r = await c.patch(
            "/api/drama/projects/d_w410_ok",
            json={"title": "我的逆袭人生", "logline": "{{P1}}在古地重新开始"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["title"] == "我的逆袭人生"
        assert body["logline"] == "{{P1}}在古地重新开始"
        assert body["name_slots"] == json.loads(slots_before)
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_ok")
        assert row.title == "我的逆袭人生"
        assert row.logline == "{{P1}}在古地重新开始"
        assert row.name_slots_json == slots_before, "未引用的槽位不得自动裁掉"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_logline, fragment", [
    ("{{p1}}登场", "{{p1}}"),
    ("{{P0}}登场", "{{P0}}"),
    ("{{ P1 }}登场", "{{ P1 }}"),
    ("{{P1登场", "孤立"),
    ("简介结尾}}", "孤立"),
])
async def test_patch_project_rejects_bad_placeholder_syntax_without_commit(
    _isolate_data_dir, db_session, admin_token, bad_logline, fragment,
):
    await _seed_project(
        db_session, pid="d_w410_bad", title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        # 同时改 title + 坏 logline：整体拒绝，title 也不能被部分写入
        r = await c.patch(
            "/api/drama/projects/d_w410_bad",
            json={"title": "新标题", "logline": bad_logline},
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_INVALID"
        assert "请修正后再保存" in detail["detail"]
        assert isinstance(detail["errors"], list) and detail["errors"]
        assert any("logline" in e and fragment in e for e in detail["errors"])
        assert any(token in detail["detail"] for token in (fragment, "logline"))
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_bad")
        assert row.title == "逆袭归来"
        assert row.logline == "{{P1}}旧简介"


@pytest.mark.asyncio
async def test_patch_project_rejects_undeclared_slot(_isolate_data_dir, db_session, admin_token):
    await _seed_project(
        db_session, pid="d_w410_unknown", title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_unknown",
            json={"logline": "{{P9}}登场"},
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_INVALID"
        assert any(
            "logline" in e and "{{P9}}" in e and "未在项目槽位中声明" in e
            for e in detail["errors"]
        )
        assert "未在项目槽位中声明" in detail["detail"]
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_unknown")
        assert row.logline == "{{P1}}旧简介"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_title, fragment", [
    ("{{P1}}的逆袭", "{{P1}}"),
    ("《逆袭归来》", "《"),
])
async def test_patch_project_rejects_invalid_title(
    _isolate_data_dir, db_session, admin_token, bad_title, fragment,
):
    await _seed_project(
        db_session, pid="d_w410_title", title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_title",
            json={"title": bad_title},
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_INVALID"
        assert any("title" in e and fragment in e for e in detail["errors"])
        assert "title" in detail["detail"]
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_title")
        assert row.title == "逆袭归来"


@pytest.mark.asyncio
async def test_patch_project_rejects_slot_kind_prefix_mismatch(
    _isolate_data_dir, db_session, admin_token,
):
    bad_slots = [{"slot": "P1", "kind": "SECT", "role": "antagonist_faction"}]
    await _seed_project(
        db_session, pid="d_w410_mismatch", slots=bad_slots, title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_mismatch",
            json={"logline": "{{P1}}新简介"},
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_INVALID"
        assert any("不一致" in e for e in detail["errors"])
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_mismatch")
        assert row.logline == "{{P1}}旧简介"


@pytest.mark.asyncio
async def test_patch_project_minimal_slot_spec_only_checks_text_rules(
    _isolate_data_dir, db_session, admin_token,
):
    """槽位元数据（role/tone 等）不由本入口校验：最小规格只声明 slot 也能保存合法文本。"""
    slots = [{"slot": "P1"}]
    await _seed_project(
        db_session, pid="d_w410_min", slots=slots, title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_min",
            json={"logline": "{{P1}}新简介"},
        )
        assert r.status_code == 200, r.text
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_min")
        assert row.logline == "{{P1}}新简介"
        assert row.name_slots_json == _slots_json(slots)


@pytest.mark.asyncio
async def test_patch_project_validates_whole_text_view_on_unchanged_fields(
    _isolate_data_dir, db_session, admin_token,
):
    """整体视图：即使本次只改 theme，未改动的 logline 里有未声明槽位也会被拦。"""
    await _seed_project(
        db_session, pid="d_w410_view", title="逆袭归来",
        logline="{{P9}}旧简介", theme="旧主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_view",
            json={"theme": "新主题"},
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PLACEHOLDER_INVALID"
        assert any("logline" in e and "{{P9}}" in e for e in detail["errors"])
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_view")
        assert row.theme == "旧主题"


@pytest.mark.asyncio
async def test_patch_project_legacy_without_slots_keeps_old_behavior(
    _isolate_data_dir, db_session, admin_token,
):
    await _seed_project(
        db_session, pid="d_w410_legacy", slots=None,
        title="旧标题", logline="旧简介",
    )
    new_title = "《任意标题》{{p1}}"
    new_logline = "{{P9}}/{{ P1 }} 随便写"
    async with _client(admin_token) as c:
        r = await c.patch(
            "/api/drama/projects/d_w410_legacy",
            json={"title": new_title, "logline": new_logline},
        )
        assert r.status_code == 200, r.text
        assert r.json()["title"] == new_title
        assert r.json()["logline"] == new_logline
    async with get_session_factory()() as s:
        row = await s.get(DramaProject, "d_w410_legacy")
        assert row.title == new_title and row.logline == new_logline


@pytest.mark.asyncio
async def test_patch_project_slots_budget_and_episodes_unaffected(
    _isolate_data_dir, db_session, admin_token,
):
    from sqlalchemy import select

    await _seed_project(
        db_session, pid="d_w410_ops", title="逆袭归来",
        logline="{{P1}}旧简介", theme="主题", hook="钩子", protagonist_json="{}",
    )
    async with _client(admin_token) as c:
        # 只改非文本字段：不触发占位符校验，集数逻辑照旧
        r = await c.patch(
            "/api/drama/projects/d_w410_ops", json={"episodes_target": 12},
        )
        assert r.status_code == 200, r.text
        # 合法文本 + 预算调高带理由：200 且写入 budget_raise 授权留痕
        r = await c.patch(
            "/api/drama/projects/d_w410_ops",
            json={
                "logline": "{{P1}}在古地重新开始",
                "budget_cny": 20.0,
                "reason_code": "cost_budget_adjusted",
                "reason": "本集还需再出一版，预算不足",
            },
        )
        assert r.status_code == 200, r.text
        assert isinstance(r.json().get("authorization_id"), int)
        # 坏文本 + 预算调高：422 且不得留下授权行/改预算
        r = await c.patch(
            "/api/drama/projects/d_w410_ops",
            json={
                "logline": "{{p1}}坏简介",
                "budget_cny": 30.0,
                "reason_code": "cost_budget_adjusted",
                "reason": "本集还需再出一版，预算不足",
            },
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "PLACEHOLDER_INVALID"
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_w410_ops")
        assert int(project.episodes_target) == 12
        assert float(project.budget_cny) == 20.0
        assert project.logline == "{{P1}}在古地重新开始"
        rows = list((await s.execute(
            select(DramaAuthorization).where(DramaAuthorization.action == "budget_raise")
        )).scalars().all())
        assert len(rows) == 1, "被占位符校验拦下的请求不得写入预算授权留痕"

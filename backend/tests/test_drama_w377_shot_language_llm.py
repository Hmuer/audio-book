"""W377：镜头语言默认走项目 LLM（llm 通道）；libtv 显式 opt-in；记账；缓存指纹。

验收点：
- 默认 provider=llm、设置项可编辑白名单；
- libtv 只有显式配置才走 CLI/mock；
- llm 畸形 → 同一个 LLM 只修格式一次 → 仍失败降级 legacy（可读原因）；
- llm 走 llm_budget 并按 CNY 记 drama_usage；预算用尽不调用 LLM；
- libtv 真被调用时 credits 入 drama_usage（taskInfo 优先；缺失按单价表估算并标 estimated）；
- 缓存指纹带 provider + 实际模型名；
- mock 下不触网、不调 CLI；staging/eyeline 仍按真实资产 id 校验。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.core.config import Settings, settings
from backend.app.db.models import DramaProject, DramaUsage
from backend.app.db.session import get_session_factory
from backend.app.services.drama import script as script_mod
from backend.app.services.drama import shot_language as lang


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _row(scene="1-1", size="全景", dur=4.5, action="站立", **extra):
    row = {
        "plotDescription": f"场号{scene}｜画面",
        "shotSize": size,
        "durationSeconds": dur,
        "characterAction": action,
        "emotion": "calm",
        "lightingAndAtmosphere": "暖金侧光，光向不变",
        "audioEffects": "低频环境底",
        "dialogue": "",
    }
    row.update(extra)
    return row


def _rows():
    return [
        _row("1-1", "全景", 4.5, "沈砚独立殿中"),
        _row("1-1", "中景", 4.5, "朝臣静立"),
        _row("1-2", "近景", 5, "皇帝抬眼"),
        _row("1-2", "特写", 4, "指尖敲案"),
    ]


def _scenes_shots():
    scenes = [
        SimpleNamespace(scene_no="1-1", content="金銮殿全景，沈砚独立殿中"),
        SimpleNamespace(scene_no="1-2", content="皇帝单人近景端坐"),
    ]
    lines = [SimpleNamespace(text="朕要亲眼看看", speaker_asset_id=1)]
    shots = [
        SimpleNamespace(idx=1, scene_no="1-1", duration_sec=18, camera_move="push_in",
                        emotion="calm", scene_desc="金銮殿全景", asset_ids=[1, 2],
                        scene_asset_id=10, lines=lines,
                        staging={}, eyeline={}),
        SimpleNamespace(idx=2, scene_no="1-2", duration_sec=14, camera_move="static",
                        emotion="calm", scene_desc="皇帝端坐", asset_ids=[2],
                        scene_asset_id=11, lines=[], staging={}, eyeline={}),
    ]
    return scenes, shots


class _FakeLLM:
    """最小 LLM fake：按顺序返回预置结果（dict/异常/可调用），记录每次调用。"""

    model_pro = "fake-llm-pro"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.prompts = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.calls.append((prompt, schema, kwargs))
        self.prompts.append(prompt)
        if not self.responses:
            raise AssertionError("FakeLLM: unexpected extra call")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(prompt, schema)
        if isinstance(item, dict):
            return schema.model_validate(item)
        return item


async def _seed_project(db_session, pid="w377", *, budget_cny=0.0, spent_cny=0.0):
    project = DramaProject(
        id=pid, title="镜头语言", owner_user_id=1,
        budget_cny=budget_cny, spent_cny=spent_cny,
    )
    db_session.add(project)
    await db_session.commit()
    return project


async def _usage_rows(drama_id):
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaUsage).where(
                DramaUsage.drama_id == drama_id,
                DramaUsage.stage == "shot_language",
            ).order_by(DramaUsage.id)
        )).scalars().all())


# ---------------------------------------------------------------------------
# 默认值与设置项
# ---------------------------------------------------------------------------

def test_default_provider_is_llm_and_editable():
    from backend.app.api.routes import _EDITABLE_SETTINGS

    assert Settings.model_fields["DRAMA_SHOT_LANGUAGE_PROVIDER"].default == "llm"
    typ, group, desc = _EDITABLE_SETTINGS["DRAMA_SHOT_LANGUAGE_PROVIDER"]
    assert typ == "str" and group == "AI漫剧"
    assert "llm" in desc and "libtv" in desc
    # 设置页 MODEL/REPAIR 的说明要表明只对 libtv 生效
    assert "libtv" in _EDITABLE_SETTINGS["DRAMA_SHOT_LANGUAGE_MODEL"][2]


def test_provider_helper_normalizes(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "LLM")
    assert lang.shot_language_provider() == "llm"
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    assert lang.shot_language_provider() == "libtv"
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "")
    assert lang.shot_language_provider() == "llm"  # 默认 llm


def test_skip_reason_distinguishes_llm_and_libtv():
    disabled = script_mod.shot_language_skip_reason("llm", False, False)
    assert "DRAMA_SHOT_LANGUAGE_ENABLED=false" in disabled
    libtv_off = script_mod.shot_language_skip_reason("libtv", True, False)
    assert "DRAMA_SHOT_LANGUAGE_PROVIDER=libtv" in libtv_off
    assert "LibTV 通道未启用" in libtv_off
    llm_reason = script_mod.shot_language_skip_reason("llm", True, False)
    assert "DRAMA_SHOT_LANGUAGE_PROVIDER=llm" in llm_reason
    assert "LibTV 通道未启用" not in llm_reason


# ---------------------------------------------------------------------------
# llm 通道：默认路径 / 同 prompt / 不触网不调 CLI / CNY 记账
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_provider_is_default_path_and_never_calls_libtv(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_llm")
    scenes, shots = _scenes_shots()
    fake = _FakeLLM([lambda prompt, schema: {"rows": _rows()}])
    called = {"cli": 0, "http": 0}

    def _deny_cli(*_a, **_k):
        called["cli"] += 1
        raise AssertionError("llm 通道不得调用 LibTV CLI")

    import httpx

    class _DenyHTTP:
        def __init__(self, *a, **k):
            called["http"] += 1
            raise AssertionError("mock 下不得触网")

    monkeypatch.setattr(lang, "_call_script_node", _deny_cli)
    monkeypatch.setattr(httpx, "AsyncClient", _DenyHTTP)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="镜头语言", owner_user_id=1),
        None, 1, "第1集", scenes, shots,
        character_ids={1, 2}, character_names={1: "沈砚", 2: "皇帝"},
        llm=fake,
    )

    assert set(result) == {"1-1", "1-2"}
    assert called == {"cli": 0, "http": 0}
    # 与 LibTV 通道同一份 prompt（build_director_prompt 输出原样为 user prompt）
    expected_prompt = lang.build_director_prompt(
        SimpleNamespace(id=project.id, title="镜头语言"), 1, "第1集",
        scenes, shots, character_names={1: "沈砚", 2: "皇帝"})
    assert fake.prompts[0] == expected_prompt
    for entry in result.values():
        src = entry["source"]
        assert src["provider"] == "llm"
        assert src["model"] == "fake-llm-pro"      # 实际模型名进 source
        assert src["status"] in ("success", "partial")
        assert src["firstPassValid"] is True
        assert src["repaired"] is False
        assert src["credits"] is None
    assert result["1-1"]["normalized"]["cameraPlan"]["cameraMove"] == "push_in"
    assert result["1-2"]["normalized"]["fixedShotSize"] is True

    rows = await _usage_rows(project.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == "llm" and row.model == "llm"
    assert row.credits is None and row.estimated is True
    assert row.cost_cny > 0 and row.chars > 0
    assert row.calls == 1
    # 项目 CNY 账本同步累加
    async with get_session_factory()() as s:
        p2 = await s.get(DramaProject, project.id)
        assert p2.spent_cny > 0


@pytest.mark.asyncio
async def test_llm_budget_exhausted_skips_call_and_degrades(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_budget", budget_cny=1.0, spent_cny=2.0)
    scenes, shots = _scenes_shots()
    fake = _FakeLLM([])
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    fallback = {}

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
        llm=fake, fallback=fallback,
    )
    assert result == {}
    assert fake.calls == []
    assert "预算" in fallback.get("reason", "")
    assert await _usage_rows(project.id) == []


# ---------------------------------------------------------------------------
# JSON 畸形：同一个 LLM 只修格式一次；仍失败降级 legacy + 可读原因
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_malformed_rows_repaired_by_same_llm(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_repair")
    scenes, shots = _scenes_shots()
    bad = {"rows": [{"plotDescription": "没有场号前缀", "shotSize": "??"}]}
    fake = _FakeLLM([lambda p, s: bad, lambda p, s: {"rows": _rows()}])
    called = {"cli": 0}

    def _deny_cli(*_a, **_k):
        called["cli"] += 1
        raise AssertionError("修复只能用同一个 LLM，不得调 LibTV CVLM")

    monkeypatch.setattr(lang, "_call_script_node", _deny_cli)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2}, llm=fake,
    )
    assert set(result) == {"1-1", "1-2"}
    assert len(fake.calls) == 2
    assert called["cli"] == 0
    assert "只修复格式" in fake.prompts[1]
    assert "没有场号前缀" in fake.prompts[1]  # 把首轮原始行交给同模型修格式
    src = result["1-1"]["source"]
    assert src["repaired"] is True and src["firstPassValid"] is False
    assert src["repairModel"] == "fake-llm-pro"
    assert src["attempts"] == 2
    # 两次模型调用都按 CNY 记账
    rows = await _usage_rows(project.id)
    assert len(rows) == 2 and all(r.cost_cny > 0 for r in rows)


@pytest.mark.asyncio
async def test_llm_schema_error_repaired_by_same_llm_with_format_hint(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_schema_repair")
    scenes, shots = _scenes_shots()
    fake = _FakeLLM([ValueError("not json"), lambda p, s: {"rows": _rows()}])
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2}, llm=fake,
    )
    assert set(result) == {"1-1", "1-2"}
    assert len(fake.calls) == 2
    assert "格式修复" in fake.prompts[1]
    src = result["1-1"]["source"]
    assert src["repaired"] is True and src["firstPassValid"] is False
    # 修复成功后的 source 模型仍是实际模型名
    assert src["model"] == "fake-llm-pro"


@pytest.mark.asyncio
async def test_llm_repair_still_bad_falls_back_with_readable_reason(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_fail")
    scenes, shots = _scenes_shots()
    bad = {"rows": [{"plotDescription": "no scene", "shotSize": "??"}]}
    fake = _FakeLLM([lambda p, s: bad, lambda p, s: bad])
    called = {"cli": 0}

    def _deny_cli(*_a, **_k):
        called["cli"] += 1
        raise AssertionError("不得调 LibTV")

    monkeypatch.setattr(lang, "_call_script_node", _deny_cli)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    fallback = {}

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
        llm=fake, fallback=fallback,
    )
    assert result == {}
    assert called["cli"] == 0
    reason = fallback.get("reason") or ""
    assert "镜头语言" in reason and "llm" in reason
    assert "可用场行" in reason
    assert fallback.get("provider") == "llm"
    # 两次调用虽然不可用，也真实消耗了 token → 都记账
    assert len(await _usage_rows(project.id)) == 2


@pytest.mark.asyncio
async def test_llm_repair_error_reports_both_failures(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_bothfail")
    scenes, shots = _scenes_shots()
    fake = _FakeLLM([ValueError("first bad"), ValueError("second bad")])
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    fallback = {}

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
        llm=fake, fallback=fallback,
    )
    assert result == {}
    reason = fallback.get("reason") or ""
    assert "首次：ValueError: first bad" in reason
    assert "格式修复重试也失败" in reason and "second bad" in reason


# ---------------------------------------------------------------------------
# libtv 显式 opt-in：credits 入账
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_libtv_provider_records_taskinfo_credits(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_libtv")
    scenes, shots = _scenes_shots()
    calls = []

    async def _fake_call(model, prompt, drama_id):
        calls.append(model)
        return {"rows": _rows(), "task_id": "t1", "credits": 30, "node_name": "n"}

    monkeypatch.setattr(lang, "_call_script_node", _fake_call)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", "GVLM 3.1")

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
    )
    assert set(result) == {"1-1", "1-2"}
    assert calls == ["GVLM 3.1"]
    src = result["1-1"]["source"]
    assert src["provider"] == "libtv" and src["model"] == "GVLM 3.1"
    assert src["credits"] == 30.0
    rows = await _usage_rows(project.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.model == "libtv:GVLM 3.1" and row.kind == "llm"
    assert row.credits == 30.0 and row.estimated is False
    assert row.cny_unknown is True   # 默认未配置汇率：CNY 未知，不当免费


@pytest.mark.asyncio
async def test_libtv_provider_missing_credits_uses_price_table_estimated(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_libtv_est")
    scenes, shots = _scenes_shots()

    async def _fake_call(model, prompt, drama_id):
        return {"rows": _rows(), "task_id": "t2", "credits": None, "node_name": "n"}

    monkeypatch.setattr(lang, "_call_script_node", _fake_call)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", "GVLM 3.1")

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
    )
    assert result
    rows = await _usage_rows(project.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.model == "libtv:GVLM 3.1"
    # 内置估算价来自 2026-12-19 账单反推（30/次），缺失时标 estimated
    assert row.credits == 30.0 and row.estimated is True
    assert row.cny_unknown is True


@pytest.mark.asyncio
async def test_libtv_provider_repair_records_both_calls_credits(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_libtv_repair")
    scenes, shots = _scenes_shots()
    calls = []

    async def _fake_call(model, prompt, drama_id):
        calls.append(model)
        if len(calls) == 1:
            return {"rows": [{"plotDescription": "no scene", "shotSize": "??"}],
                    "task_id": "a", "credits": 30, "node_name": "n1"}
        return {"rows": _rows(), "task_id": "b", "credits": 146.67, "node_name": "n2"}

    monkeypatch.setattr(lang, "_call_script_node", _fake_call)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", "GVLM 3.1")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_REPAIR_MODEL", "CVLM 5.5")

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
    )
    assert set(result) == {"1-1", "1-2"}
    assert calls == ["GVLM 3.1", "CVLM 5.5"]
    rows = await _usage_rows(project.id)
    assert [(r.model, r.credits) for r in rows] == [
        ("libtv:GVLM 3.1", 30.0), ("libtv:CVLM 5.5", 146.67)]
    src = result["1-1"]["source"]
    assert src["credits"] == 176.67 and src["repairModel"] == "CVLM 5.5"


# ---------------------------------------------------------------------------
# 缓存指纹带 provider + 实际模型；staging/eyeline id 校验复用
# ---------------------------------------------------------------------------

def test_request_hash_includes_provider_and_model():
    base = lang._request_hash("prompt", "model-a", "conservative_v1", provider="llm")
    assert base != lang._request_hash("prompt", "model-a", "conservative_v1",
                                      provider="libtv")
    assert base != lang._request_hash("prompt", "model-b", "conservative_v1",
                                      provider="llm")
    assert base != lang._request_hash("prompt", "model-a", "happywan_v1",
                                      provider="llm")
    # 同 provider + 同模型 + 同 profile → 稳定
    assert base == lang._request_hash("prompt", "model-a", "conservative_v1",
                                      provider="llm")


@pytest.mark.asyncio
async def test_llm_row_staging_eyeline_validated_against_real_asset_ids(
    _isolate_data_dir, db_session, monkeypatch,
):
    project = await _seed_project(db_session, "w377_ids")
    scenes, shots = _scenes_shots()
    bad_staging = {
        "mode": "over_shoulder", "focusAssetId": 999,
        "participants": [
            {"assetId": 999, "screenPosition": "left_middle",
             "bodyFacing": "right", "visibility": "single_clear_face"},
            {"assetId": 1, "screenPosition": "right_middle",
             "bodyFacing": "left", "visibility": "shoulder_back_blurred"},
        ],
        "continuity": "keep_relative_positions",
    }
    bad_eyeline = {"mode": "partner", "fromAssetId": 1, "toAssetId": 999,
                   "direction": "screen_right", "faceTurnDegrees": 30}
    rows = [
        _row("1-1", "全景", 9, "站", staging=bad_staging, eyeline=bad_eyeline),
        _row("1-1", "中景", 9, "看"),
    ]
    fake = _FakeLLM([lambda p, s: {"rows": rows}])
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "llm")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)

    result = await lang.enhance_episode(
        SimpleNamespace(id=project.id, title="t", owner_user_id=1),
        None, 1, "第1集", scenes, shots, character_ids={1, 2},
        character_names={1: "甲", 2: "乙"}, llm=fake,
    )
    normalized = result["1-1"]["normalized"]
    blob = json.dumps({"staging": normalized.get("staging"),
                       "eyeline": normalized.get("eyeline")}, ensure_ascii=False)
    assert "999" not in blob, "非法资产 id 必须被 compile_blocking 丢弃/重算"
    assert normalized.get("staging") and normalized.get("eyeline")

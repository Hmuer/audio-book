"""W201：20 集试跑暴露的四个缺陷修复回归。

P0 集纲 schema 硬失败（类型抢救 + 纠偏）
P1 同场拆段描述重复（拆段后兜底去重）
P1 台词量不足（dialogue_sparse + 生成侧纠偏）
P2 跨集承接断裂/复读（双向阈值 + carry_over 重写）
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from backend.app.services.drama import script as script_mod
from backend.app.services.drama import text_lint as tl
from backend.app.services.drama import volumes as vol_mod
from backend.app.services.drama.schemas import ScriptResult


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


# ------------------------------------------------------------------ P0 ----

def test_salvage_maps_numeric_characters_to_names():
    raw = vol_mod.EpisodeOutlineRaw.model_validate({
        "volume_seq": 1,
        "episodes": [{
            "idx": 1, "logline": "x", "conflict": "y",
            "key_events": ["凌晨3:17来电", "三号床出事"],
            "closing_hook": "z", "characters": [0, 1],
        }],
    })
    batch, trace = vol_mod.salvage_episode_outlines(
        raw, character_names=["沈默", "林晓"], prev_characters=[],
    )
    assert batch is not None
    assert [c for c in batch.episodes[0].characters] == ["沈默", "林晓"]
    assert trace["fixed_characters"] == 2 and trace["schema_salvaged"] is True


def test_salvage_maps_index_when_bag_is_one_based():
    raw = vol_mod.EpisodeOutlineRaw.model_validate({
        "volume_seq": 1,
        "episodes": [{"idx": 1, "key_events": ["a"], "characters": [1, 2]}],
    })
    batch, trace = vol_mod.salvage_episode_outlines(
        raw, character_names=["沈默", "林晓"],
    )
    assert batch is not None and batch.episodes[0].characters == ["沈默", "林晓"]


def test_salvage_unfixable_numeric_key_events_returns_trace():
    raw = vol_mod.EpisodeOutlineRaw.model_validate({
        "volume_seq": 1,
        "episodes": [{"idx": 1, "key_events": [0, 1, 2], "characters": ["沈默"]}],
    })
    batch, trace = vol_mod.salvage_episode_outlines(raw, character_names=["沈默"])
    assert batch is None
    assert trace["unfixable"] and "key_events" in trace["unfixable"][0]


def test_salvage_object_events_to_text():
    raw = vol_mod.EpisodeOutlineRaw.model_validate({
        "volume_seq": 1,
        "episodes": [{"idx": 1,
                      "key_events": [{"text": "来电响起"}, {"event": "三号床出事"}],
                      "characters": ["沈默"]}],
    })
    batch, trace = vol_mod.salvage_episode_outlines(raw, character_names=["沈默"])
    assert batch is not None
    assert batch.episodes[0].key_events == ["来电响起", "三号床出事"]
    assert trace["fixed_key_events"] == 2


@pytest.mark.asyncio
async def test_generate_episode_outlines_survives_numeric_output(
    _isolate_data_dir, db_session, monkeypatch,
):
    """模型把 characters 输出成数字时不再硬失败（真实事故形态）。"""
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaVolume
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w201", owner_user_id=1, title="t", style="写实",
                           episodes_target=5, duration_target_sec=90, budget_cny=8.0,
                           spent_cny=0.0, outline_json="{}",
                           created_at=_now(), updated_at=_now()))
        for aid, name in ((1, "沈默"), (2, "林晓")):
            s.add(DramaAsset(id=aid, owner_user_id=1, drama_id="d_w201",
                             kind="character", name=name, image_path="", desc_json="{}",
                             profile_json="{}", status="imaged",
                             created_at=_now(), updated_at=_now()))
        s.add(DramaVolume(id=9, drama_id="d_w201", seq=1, title="卷一",
                          summary="卷纲", status="ready",
                          created_at=_now(), updated_at=_now()))
        for i in (1, 2):
            s.add(DramaEpisode(id=f"ep_w201_{i}", owner_user_id=1, drama_id="d_w201",
                               idx=i, title=f"第{i}集", status="draft",
                               created_at=_now(), updated_at=_now()))
        await s.commit()
        project = await s.get(DramaProject, "d_w201")
        volume = await s.get(DramaVolume, 9)
        episodes = [await s.get(DramaEpisode, f"ep_w201_{i}") for i in (1, 2)]

    class _LLM:
        async def chat_structured(self, prompt, schema, **kw):
            # 数字数组（真实事故形态），salvage 后应能继续
            return schema.model_validate({
                "volume_seq": 1,
                "episodes": [
                    {"idx": 1, "logline": "a", "conflict": "b",
                     "key_events": ["事件一"], "closing_hook": "c", "characters": [0, 1]},
                    {"idx": 2, "logline": "d", "conflict": "e",
                     "key_events": ["事件二"], "closing_hook": "f", "characters": [1]},
                ],
            })

    monkeypatch.setattr(vol_mod, "chat_structured_for_stage",
                        lambda **kw: _LLM().chat_structured(**kw))
    out = await vol_mod.generate_episode_outlines(_LLM(), project, volume, episodes)
    assert [e.characters for e in out.episodes] == [["沈默", "林晓"], ["林晓"]]


# ----------------------------------------------------------------- P1a ----

def test_part_scene_desc_long_scene_below_threshold():
    base = "阴天薄雾，急诊科护士站灯管忽明忽暗，走廊尽头双开门半掩。" * 6
    norm = {"shotSizeRoute": [{"shotSize": "中景", "purpose": "对话"}],
            "cameraPlan": {"cameraMove": "push_in"},
            "characterAction": [{"text": "沈默抬头看钟"}]}
    a = script_mod._part_scene_desc(base, norm, 1, 2, 0, 20)
    b = script_mod._part_scene_desc(base, norm, 2, 2, 20, 20)
    assert a != b
    # 锚点之外由「拆段后兜底去重」保证必然可区分（见下一个用例）
    class _S:
        def __init__(self, desc):
            self.scene_no, self.scene_desc = "1-1", desc
            self.camera_move, self.duration_sec = "push_in", 20

    shots = [_S(a), _S(b)]
    assert script_mod._enforce_distinct_descs(shots) == 1
    assert tl.similarity(shots[0].scene_desc, shots[1].scene_desc) < 0.9


def test_enforce_distinct_descs_after_split():
    class _S:
        def __init__(self, scene_no, desc, camera="push_in", dur=20):
            self.scene_no, self.scene_desc = scene_no, desc
            self.camera_move, self.duration_sec = camera, dur

    shots = [_S("1-1", "同一段描述" * 20), _S("1-1", "同一段描述" * 20)]
    fixed = script_mod._enforce_distinct_descs(shots)
    assert fixed == 1
    assert tl.similarity(shots[0].scene_desc, shots[1].scene_desc) < 0.9


# ----------------------------------------------------------------- P1b ----

def test_dialogue_sparse_is_episode_density_not_zero_line_shot():
    """W368：整集密度 <0.72 字/秒才报「太稀」；零台词镜本身不再触发稀疏告警。"""
    shots = [
        {"idx": 1, "scene_no": "1-1", "scene_desc": "A", "duration_sec": 45,
         "asset_ids": [1], "lines": []},
        {"idx": 2, "scene_no": "1-2", "scene_desc": "B", "duration_sec": 45,
         "asset_ids": [1], "lines": [{"speaker_asset_id": 1, "text": "短。"}]},
    ]
    issues = tl.lint_shots(shots, [{"id": 1, "kind": "character", "name": "沈默"}],
                           target_duration_sec=90)
    sparse = [i for i in issues if i["code"] == "dialogue_sparse"]
    # 只有一条：整集口径（零台词镜不再逐镜报）
    assert len(sparse) == 1 and (sparse[0].get("detail") or {}).get("scope") == "episode"
    assert "太稀" in sparse[0]["message"]


def test_dialogue_sparse_quiet_when_dense_enough():
    # 每镜 ~2.2 字/秒（落在 1.2–2.3 预算区间）
    text = "我数了三遍，护士站的钟一直停在三点十七，可走廊的灯每一秒都在闪。" * 2
    shots = [{"idx": 1, "scene_no": "1-1", "scene_desc": "A", "duration_sec": 30,
              "asset_ids": [1],
              "lines": [{"speaker_asset_id": 1, "text": text}]},
             {"idx": 2, "scene_no": "2-1", "scene_desc": "B", "duration_sec": 30,
              "asset_ids": [1],
              "lines": [{"speaker_asset_id": 1, "text": text}]},
             {"idx": 3, "scene_no": "3-1", "scene_desc": "C", "duration_sec": 30,
              "asset_ids": [1],
              "lines": [{"speaker_asset_id": 1, "text": text}]}]
    issues = tl.lint_shots(shots, [{"id": 1, "kind": "character", "name": "沈默"}],
                           target_duration_sec=90)
    assert [i for i in issues if i["code"] == "dialogue_sparse"] == []


# ------------------------------------------------------------------ P2 ----

def test_beat_correction_break_and_repeat():
    hook = "沈默挂断电话，说去找第七夜，楼下停着一辆黑色轿车。"
    assert tl.beat_correction(hook, "林晓在食堂吃饭，讨论周末去哪") != ""  # 断裂
    assert tl.beat_correction(hook, hook) != ""  # 复读
    ok = ("上集沈默说要去找「第七夜」，她顺着楼下黑色轿车的车牌查到旧药库，"
          "与林澈夜里潜回核对批次。")
    assert tl.beat_correction(hook, ok) == ""


def test_beat_overlap_lint_bidirectional():
    issues = tl.lint_episodes([
        {"idx": 1, "hook": "沈默挂断电话说去找第七夜，楼下停着黑色轿车", "carry_over": ""},
        {"idx": 2, "hook": "", "carry_over": "林晓在食堂吃饭，讨论周末去哪"},
    ])
    assert any(i["code"] == "beat_overlap" and "断裂" in i["message"] for i in issues)
    issues = tl.lint_episodes([
        {"idx": 1, "hook": "沈默挂断电话说去找第七夜，楼下停着黑色轿车", "carry_over": ""},
        {"idx": 2, "hook": "", "carry_over": "沈默挂断电话说去找第七夜，楼下停着黑色轿车"},
    ])
    assert any(i["code"] == "beat_overlap" and "复读" in i["message"] for i in issues)


@pytest.mark.asyncio
async def test_rewrite_carry_over_replaces_bad_text():
    class _R:
        carry_over = "林晓在食堂吃饭，讨论周末去哪"
        synopsis = "沈默接到第七夜线索"

    class _LLM:
        async def chat_structured(self, prompt, schema, **kw):
            assert schema.__name__ == "_CarryOverRewrite"
            return schema(carry_over="上集沈默挂断电话说要找第七夜，楼下黑色轿车没走；"
                                    "本集她顺着车牌查到旧药库，趁夜潜回核对批次。")

    hook = "沈默挂断电话，说去找第七夜，楼下停着一辆黑色轿车。"
    r = _R()
    n = await script_mod._rewrite_carry_over(
        _LLM(), r, hook, project=type("P", (), {"id": "d"})(), idx=11,
    )
    assert n == 1 and "黑色轿车" in r.carry_over
    assert tl.beat_correction(hook, r.carry_over) == ""


# ------------------------------------------------------- 生成侧台词量纠偏 --

@pytest.mark.asyncio
async def test_dialogue_sparse_does_not_waste_extra_generation_round(monkeypatch):
    sparse = ScriptResult.model_validate({
        "idx": 1, "title": "第1集", "target_duration_sec": 90,
        "genre_taste": "x", "beats": ["a", "b", "c"], "atmosphere": "y",
        "carry_over": "", "hook": "钩子",
        "asset_refs": {"character_ids": [1], "scene_ids": [], "prop_ids": []},
        "shots": [{"idx": 1, "scene_no": "1-1", "scene_desc": "A",
                   "asset_ids": [1], "duration_sec": 15,
                   "lines": [{"speaker_asset_id": 1, "text": "太短。"}]}],
        "prev_summary": "x",
    })
    dense_text = "我数了三遍，护士站的钟一直停在三点十七，走廊的灯每一秒都在闪。" * 8
    dense = ScriptResult.model_validate({
        "idx": 1, "title": "第1集", "target_duration_sec": 90,
        "genre_taste": "x", "beats": ["a", "b", "c"], "atmosphere": "y",
        "carry_over": "", "hook": "钩子",
        "asset_refs": {"character_ids": [1], "scene_ids": [], "prop_ids": []},
        "shots": [{"idx": i, "scene_no": "1-1", "scene_desc": f"A{i}",
                   "asset_ids": [1], "duration_sec": 15,
                   "lines": [{"speaker_asset_id": 1, "text": dense_text}]}
                  for i in range(1, 7)],
        "prev_summary": "x",
    })
    calls: list[str] = []

    async def _once(llm, project, idx, prev_summary, **kw):
        calls.append(kw.get("quality_correction") or "")
        return sparse if len(calls) == 1 else dense

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(script_mod, "_generate_script_once", _once)
    monkeypatch.setattr(script_mod, "_record_script_retry_usage", _noop)
    project = type("P", (), {"id": "d", "duration_target_sec": 90})()
    chars = [type("A", (), {"id": 1, "name": "沈默", "kind": "character"})()]
    out = await script_mod.generate_script(None, project, 1, "", characters=chars)
    # 台词密度只在 prompt 预算 + lint 观测里管，不为它额外重跑整集
    assert out is sparse and len(calls) == 1

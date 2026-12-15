"""W195：三处生成缺陷的修复回归（拆镜描述差异化 / 旁白归属 / 碎片台词合并）。"""
from __future__ import annotations

import pytest

from backend.app.services.drama import script as script_mod
from backend.app.services.drama import text_lint as tl
from backend.app.services.drama.schemas import ScriptResult, ShotLine, ShotSpec


class _Char:
    def __init__(self, id, name, kind="character"):
        self.id, self.name, self.kind = id, name, kind


def _result(shots):
    return ScriptResult.model_validate({
        "idx": 1, "title": "第1集", "synopsis": "x" * 40,
        "genre_taste": "仙侠", "beats": ["a", "b", "c"],
        "atmosphere": "阴天", "carry_over": "", "hook": "钩子",
        "asset_refs": {"character_ids": [1, 2], "scene_ids": [3], "prop_ids": []},
        "shots": shots,
    })


def _shot(idx, scene_no, desc, lines=(), dur=15, asset_ids=(1, 2)):
    return {"idx": idx, "scene_no": scene_no, "scene_desc": desc,
            "asset_ids": list(asset_ids), "duration_sec": dur,
            "lines": lines}


# ---------------------------------------------------------------- 缺陷 2/3 --

def test_bind_named_narrator_line_to_character():
    r = _result([_shot(1, "1-1", "场景A", [
        {"speaker_asset_id": 0, "text": "赵擎：哟，这不是咱们外门的废物吗？"},
    ])])
    stats = script_mod.repair_line_attribution(r, [_Char(1, "张羽"), _Char(2, "赵擎")])
    line = r.shots[0].lines[0]
    assert stats["bound"] == 1
    assert line.speaker_asset_id == 2
    assert line.text.startswith("哟")
    assert "赵擎：" not in line.text


def test_merge_same_speaker_fragments():
    r = _result([_shot(1, "1-1", "场景A", [
        {"speaker_asset_id": 1, "text": "我修了十年才到炼气"},
        {"speaker_asset_id": 1, "text": "一层。"},
    ])])
    stats = script_mod.repair_line_attribution(r, [_Char(1, "张羽")])
    lines = r.shots[0].lines
    assert stats["merged"] == 1 and len(lines) == 1
    assert lines[0].text == "我修了十年才到炼气一层。"


def test_merge_keeps_distinct_speakers():
    r = _result([_shot(1, "1-1", "场景A", [
        {"speaker_asset_id": 1, "text": "我修了十年才到炼气一层。"},
        {"speaker_asset_id": 2, "text": "一层而已，也敢报名？"},
    ])])
    script_mod.repair_line_attribution(r, [_Char(1, "张羽"), _Char(2, "赵擎")])
    assert len(r.shots[0].lines) == 2


# ------------------------------------------------------------------ 缺陷 1 --

def test_part_scene_desc_differs_between_split_parts():
    base = "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场，阴天薄雾。"
    normalized = {"shotSizeRoute": [{"shotSize": "中景", "purpose": "对话"}],
                  "cameraPlan": {"cameraMove": "缓慢推进"},
                  "characterAction": [{"text": "张羽抬头"}]}
    first = script_mod._part_scene_desc(base, normalized, 1, 2, 0, 15)
    second = script_mod._part_scene_desc(base, normalized, 2, 2, 15, 15)
    assert first != second
    assert tl.similarity(first, second) < tl.DUP_DESC_RATIO
    assert first.startswith("【本场开场镜") and "0–15秒" in first
    assert "同场续镜2/2" in second and "15–30秒" in second
    assert "本段" in first and "本段" in second


def test_part_scene_desc_keeps_single_part_unchanged():
    base = "整场只有一镜的场景描述。" * 3
    assert script_mod._part_scene_desc(base, {}, 1, 1, 0, 30) == base[:1024]


@pytest.mark.asyncio
async def test_dedupe_shot_descs_rewrites_duplicate(monkeypatch):
    r = _result([
        _shot(1, "1-1", "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场。"),
        _shot(2, "1-1", "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场。"),
    ])

    class _LLM:
        async def chat_structured(self, prompt, schema, **kw):
            assert schema.__name__ == "_SceneDescRewrite"
            assert "上一镜描述" in prompt
            return schema(scene_desc="特写：张羽攥紧拳头的手，指节发白，过肩机位对准赵擎靴底。")

    class _Project:
        id = "d_w195"

    n = await script_mod._dedupe_shot_descs(_LLM(), r, _Project(), idx=1,
                                            characters=[_Char(1, "张羽")])
    assert n == 1
    assert "特写" in r.shots[1].scene_desc
    assert tl.similarity(r.shots[0].scene_desc, r.shots[1].scene_desc) < 0.9


@pytest.mark.asyncio
async def test_dedupe_shot_descs_noop_when_distinct():
    r = _result([
        _shot(1, "1-1", "全景：宗门演武场，张羽跪在石阶下。"),
        _shot(2, "1-1", "特写：张羽攥紧拳头，指节发白。"),
    ])

    class _LLM:
        async def chat_structured(self, *a, **kw):  # pragma: no cover
            raise AssertionError("描述不同就不该调用 LLM")

    n = await script_mod._dedupe_shot_descs(_LLM(), r, type("P", (), {"id": "d"})(), idx=1)
    assert n == 0


# ---------------------------------------------- 生成阶段体检纠偏（外层循环） --

@pytest.mark.asyncio
async def test_generate_script_retries_on_narrator_dialogue(monkeypatch):
    calls: list[str] = []
    bad = _result([_shot(1, "1-1", "场景A", [
        {"speaker_asset_id": 0, "text": "哟，这不是咱们外门的废物吗？"},
    ])])
    good = _result([_shot(1, "1-1", "场景A", [
        {"speaker_asset_id": 2, "text": "哟，这不是咱们外门的废物吗？"},
    ])])

    async def _once(llm, project, idx, prev_summary, **kw):
        calls.append(kw.get("quality_correction") or "")
        return bad if len(calls) == 1 else good

    monkeypatch.setattr(script_mod, "_generate_script_once", _once)
    monkeypatch.setattr(script_mod, "_record_script_retry_usage",
                        lambda *a, **kw: _noop())
    out = await script_mod.generate_script(
        None, type("P", (), {"id": "d_w195"})(), 1, "",
        characters=[_Char(1, "张羽"), _Char(2, "赵擎")],
        scenes=[_Char(3, "演武场", kind="scene")],
    )
    assert out is good and len(calls) == 2
    assert "旁白" in calls[1], "第二次必须带纠偏提示"


async def _noop(*a, **kw):
    return None

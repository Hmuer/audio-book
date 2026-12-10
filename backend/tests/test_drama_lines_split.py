"""W89：动作/台词分离 + 拆段动作切片。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.services.drama import shot_language as lang
from backend.app.services.drama import script as script_mod


# ---------------------------------------------------------------------------
# 动作 vs 台词
# ---------------------------------------------------------------------------

def test_filter_action_lines_keeps_dialogue_and_exposition():
    lines = [
        {"speaker_asset_id": 0, "text": "守门弟子沈砺翻开名册，冷笑一声。"},
        {"speaker_asset_id": 0, "text": "沈砺把名册往桌上一拍。"},
        {"speaker_asset_id": 0, "text": "守符老人从墙边阴影里走出来。"},
        {"speaker_asset_id": 0, "text": "守符老人压低声音。"},
        {"speaker_asset_id": 0, "text": "万年前，孤峰石台，云海翻涌。"},
        {"speaker_asset_id": 27, "text": "第七次了，这回总该轮到我了吧。"},
        {"speaker_asset_id": 27, "text": "「根骨低劣，除名。下一个。」"},
    ]
    kept, dropped = script_mod.filter_action_lines(lines, ["沈砺", "守符老人"])
    texts = [x["text"] for x in kept]
    assert "万年前，孤峰石台，云海翻涌。" in texts       # 场景旁白保留
    assert "第七次了，这回总该轮到我了吧。" in texts       # 真台词保留
    assert len(dropped) == 4
    assert all(x["matched_character"] in ("沈砺", "守符老人") for x in dropped)


def test_filter_action_lines_ambiguous_kept():
    # 无角色名、也不是明确动作：宁可保留（不能错删真台词）
    kept, dropped = script_mod.filter_action_lines(
        [{"speaker_asset_id": 0, "text": "人群骚动。"}], ["沈砺"],
    )
    assert len(kept) == 1 and dropped == []


@pytest.mark.asyncio
async def test_persist_script_filters_actions(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core.config import settings
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    pid, ep_id = "dfilter", "dfilter_ep1"
    db_session.add(DramaProject(id=pid, title="过滤", duration_target_sec=10))
    db_session.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=pid, idx=1,
                                title="第1集", status="draft"))
    db_session.add(DramaAsset(drama_id=pid, kind="character", name="沈砺",
                              status="draft"))
    await db_session.commit()

    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=10, beats=["起", "承", "转"],
        scenes=[SceneBlock(scene_no="1-1", characters=[1], time="日", content="山门")],
        shots=[ShotSpec(idx=1, scene_no="1-1", duration_sec=10, scene_desc="山门",
                        lines=[
                            ShotLine(text="守门弟子沈砺翻开名册，冷笑一声。"),
                            ShotLine(text="万年前，孤峰石台，云海翻涌。"),
                            ShotLine(text="第七次了，这回总该轮到我了吧。"),
                        ])],
    )
    await script_mod.persist_script(pid, 1, ep_id, result)
    db_session.expire_all()
    row = (await db_session.execute(
        select(DramaShot).where(DramaShot.episode_id == ep_id)
    )).scalars().first()
    texts = [x["text"] for x in json.loads(row.lines_json)]
    assert texts == ["万年前，孤峰石台，云海翻涌。", "第七次了，这回总该轮到我了吧。"]
    warns = json.loads(row.preflight_warn_json)
    assert any(w["rule"] == "script_action_in_lines" for w in warns)


# ---------------------------------------------------------------------------
# 拆段切片
# ---------------------------------------------------------------------------

def _full_language():
    return {
        "shotSizeRoute": [
            {"startSec": 0, "endSec": 20, "shotSize": "全景", "purpose": "建立空间"},
            {"startSec": 20, "endSec": 35, "shotSize": "中景", "purpose": "动作"},
        ],
        "characterAction": [
            {"startSec": 0, "endSec": 10, "text": "沈砺翻名册"},
            {"startSec": 30, "endSec": 35, "text": "沈砺抬眼"},
        ],
        "lightingAndAtmosphere": {"base": "暖光", "events": [
            {"startSec": 32, "endSec": 35, "text": "略暗"},
        ]},
        "audioEffects": [
            {"startSec": 0, "endSec": 35, "text": "环境底"},
            {"startSec": 30, "endSec": 35, "text": "鼓点"},
        ],
        "dialogueDelivery": [{"lineIndex": 0, "note": "平静"},
                             {"lineIndex": 3, "note": "压低"}],
        "cameraPlan": {"cameraMove": "push_in", "phrases": ["一次推近"]},
        "sceneTags": ["山门"], "fixedShotSize": False, "warnings": [],
    }


def test_slice_language_rebases_action_window():
    tail = lang.slice_language(_full_language(), 30, 35, line_offset=3,
                               part_line_count=1, is_first_part=False)
    assert tail["shotSizeRoute"] == [
        {"startSec": 0, "endSec": 5, "shotSize": "中景", "purpose": "动作"},
    ]
    assert tail["characterAction"] == [
        {"startSec": 0, "endSec": 5, "text": "沈砺抬眼"},
    ]  # 没有复制 0–10 秒的整场动作
    assert tail["audioEffects"][-1]["startSec"] == 0
    assert tail["lightingAndAtmosphere"]["events"][0]["startSec"] <= 5
    assert [x["lineIndex"] for x in tail["dialogueDelivery"]] == [0]  # 3 - 3


def test_slice_language_uses_continuation_when_no_action():
    tail = lang.slice_language(_full_language(), 20, 30, is_first_part=False)
    assert tail["characterAction"] == [
        {"startSec": 0, "endSec": 10, "text": "延续前段动作"},
    ]


def test_merge_split_cuts_action_anchor_to_segment(monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene")
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30)
    shots = [ShotSpec(idx=i, scene_no="1-1", duration_sec=5, scene_desc=f"镜{i}",
                      lines=[]) for i in range(1, 8)]  # 35 秒
    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=35, beats=["起", "承", "转"],
        scenes=[SceneBlock(scene_no="1-1", characters=[1], time="日", content="殿")],
        shots=shots,
    )
    result._director = {"1-1": {
        "rows": [], "normalized": _full_language(),
        "source": {"provider": "libtv", "status": "success"},
        "requestHash": "sha256:x", "raw": [], "warnings": [],
    }}
    merged = script_mod.merge_shots_to_scenes(result)
    assert [m.duration_sec for m in merged] == [30, 5]
    assert merged[0].character_action != merged[1].character_action
    assert "0–10秒" not in merged[1].character_action
    assert "沈砺抬眼" in merged[1].character_action
    tail = merged[1].shot_language["normalized"]
    assert all(int(b["endSec"]) <= 5 for b in tail["characterAction"])


def test_wrapped_narration_split_into_narration_and_dialogue():
    """W110：叙事包装句「冷柜里传来一句含糊的：‘…’」拆成旁白 + 台词。"""
    from backend.app.services.drama.script import split_wrapped_lines

    lines = [{"text": "冷柜里传来一句含糊的：‘有没有人……帮帮忙……’", "speaker_asset_id": 51},
             {"text": "这冷柜结霜结得跟考场答题卡似的。", "speaker_asset_id": 51}]
    out, notes = split_wrapped_lines(lines)
    assert [x["text"] for x in out] == [
        "冷柜里传来一句含糊的", "有没有人……帮帮忙……",
        "这冷柜结霜结得跟考场答题卡似的。",
    ]
    assert out[0]["speaker_asset_id"] == 0          # 包装句 → 旁白
    assert out[1]["speaker_asset_id"] == 51         # 引号内 → 原说话人
    assert notes and notes[0]["quotes"] == 1


def test_wrapped_split_keeps_plain_and_quote_only_lines():
    from backend.app.services.drama.script import split_wrapped_lines

    plain = {"text": "没有引号的一句台词。", "speaker_asset_id": 7}
    quote_only = {"text": "‘只有一句台词’", "speaker_asset_id": 7}
    out, notes = split_wrapped_lines([plain, quote_only])
    assert [x["text"] for x in out] == ["没有引号的一句台词。", "‘只有一句台词’"]
    assert notes == []


def test_wrapped_split_multiple_quotes():
    from backend.app.services.drama.script import split_wrapped_lines

    out, _ = split_wrapped_lines([{"text": "老人低声道：‘甲。’又说：‘乙。’",
                                   "speaker_asset_id": 9}])
    assert [x["text"] for x in out] == ["老人低声道", "甲。", "乙。"]

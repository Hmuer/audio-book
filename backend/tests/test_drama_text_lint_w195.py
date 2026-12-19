"""W195：文本级体检（text_lint）——7 条规则各一正一反 + 生成阶段修复的回归。

规则码：duplicate_scene_desc / narrator_dialogue / fragmented_line /
unknown_speaker / asset_not_referenced / dialogue_dense / beat_overlap。
W368：`dialogue_dense` 与 `dialogue_sparse` 改为**整集台词密度**（1.2–2.3 字/秒 ±40%）。
"""
from __future__ import annotations

import pytest

from backend.app.services.drama import text_lint as tl


ASSETS = [
    {"id": 1, "kind": "character", "name": "张羽"},
    {"id": 2, "kind": "character", "name": "赵擎"},
    {"id": 3, "kind": "scene", "name": "演武场"},
]


def _shot(idx=1, scene_no="1-1", desc="张羽跪在石阶下，赵擎俯视他，背景是宗门演武场",
          dur=15, asset_ids=(1, 2), lines=()):
    return {"idx": idx, "scene_no": scene_no, "scene_desc": desc,
            "duration_sec": dur, "asset_ids": list(asset_ids), "lines": list(lines)}


def _line(speaker, text):
    return {"speaker_asset_id": speaker, "text": text}


def _codes(issues):
    return [i["code"] for i in issues]


# ------------------------------------------------------ duplicate_scene_desc --

def test_duplicate_scene_desc_hit():
    issues = tl.lint_shots([
        _shot(1, "1-1", "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场"),
        _shot(2, "1-1", "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场"),
    ], ASSETS)
    assert "duplicate_scene_desc" in _codes(issues)


def test_duplicate_scene_desc_no_false_positive():
    issues = tl.lint_shots([
        _shot(1, "1-1", "张羽跪在石阶下，赵擎俯视他，背景是宗门演武场，俯拍全景"),
        _shot(2, "1-1", "特写：张羽攥紧拳头，指节发白，眼中含泪，过肩机位"),
    ], ASSETS)
    assert "duplicate_scene_desc" not in _codes(issues)


# -------------------------------------------------------- narrator_dialogue --

def test_narrator_dialogue_hit():
    issues = tl.lint_shots([_shot(lines=[
        _line(0, "哟，这不是咱们外门的废物吗？"),
    ])], ASSETS)
    assert "narrator_dialogue" in _codes(issues)


def test_narrator_dialogue_no_false_positive():
    issues = tl.lint_shots([_shot(lines=[
        _line(0, "围观弟子哄笑成片，没人替他说一句话。"),
    ])], ASSETS)
    assert "narrator_dialogue" not in _codes(issues)


# ---------------------------------------------------------- fragmented_line --

def test_fragmented_line_same_speaker_hit():
    issues = tl.lint_shots([_shot(lines=[
        _line(1, "十年"),
        _line(1, "一层"),
    ])], ASSETS)
    assert "fragmented_line" in _codes(issues)


def test_fragmented_line_cross_speaker_hit():
    issues = tl.lint_shots([_shot(lines=[
        _line(1, "我修了十年才到炼气"),
        _line(2, "一层而已，也敢报名"),
    ])], ASSETS)
    assert "fragmented_line" in _codes(issues)


def test_fragmented_line_no_false_positive():
    issues = tl.lint_shots([_shot(lines=[
        _line(1, "我修了十年才到炼气一层。"),
        _line(2, "一层而已，也敢报名？"),
    ])], ASSETS)
    assert "fragmented_line" not in _codes(issues)


# ------------------------------------------------------------- unknown_speaker --

def test_unknown_speaker_hit():
    issues = tl.lint_shots([_shot(lines=[_line(99, "你是谁？")])], ASSETS)
    assert "unknown_speaker" in _codes(issues)


def test_unknown_speaker_no_false_positive():
    issues = tl.lint_shots([_shot(lines=[_line(2, "你是谁？")])], ASSETS)
    assert "unknown_speaker" not in _codes(issues)


# -------------------------------------------------------- asset_not_referenced --

def test_asset_not_referenced_hit():
    issues = tl.lint_shots([_shot(asset_ids=(1, 2, 404))], ASSETS)
    assert "asset_not_referenced" in _codes(issues)


def test_asset_not_referenced_no_false_positive():
    issues = tl.lint_shots([_shot(asset_ids=(1, 2))], ASSETS)
    assert "asset_not_referenced" not in _codes(issues)


# ------------------------------------------------------------ dialogue_dense --

def test_dialogue_dense_flags_too_dense_episode():
    """W368：`dialogue_dense` 改为整集密度上限（>3.22 字/秒 = 太密，配音会挤）。"""
    # 15 秒塞 ~150 字 → 10 字/秒，远超上限 3.22
    text = "我修了十年才到炼气一层，你们凭什么说我是废物，今天我就要证明给你们看！" * 4
    issues = tl.lint_shots([_shot(dur=15, lines=[_line(1, text)])], ASSETS)
    hit = [i for i in issues if i["code"] == "dialogue_dense"]
    assert hit and hit[0]["detail"]["scope"] == "episode"
    assert "太密" in hit[0]["message"]


def test_dialogue_dense_no_false_positive_in_budget_band():
    # 15 秒 ~30 字 = 2.0 字/秒，落在 1.2–2.3 的预算区间内
    text = "我数了三遍，护士站的钟一直停在三点十七分。"
    issues = tl.lint_shots([_shot(dur=15, lines=[_line(1, text)])], ASSETS)
    assert "dialogue_dense" not in _codes(issues)
    assert "dialogue_sparse" not in _codes(issues)


# ---------------------------------------------------------------- beat_overlap --

def test_beat_overlap_missing_carry_hit():
    issues = tl.lint_episodes([
        {"idx": 1, "hook": "拇指悬在签约键上，借还是不借？", "carry_over": ""},
        {"idx": 2, "hook": "", "carry_over": ""},
    ])
    assert "beat_overlap" in _codes(issues)


def test_beat_overlap_related_no_issue():
    issues = tl.lint_episodes([
        {"idx": 1, "hook": "拇指悬在立即签约上，借还是不借", "carry_over": ""},
        {"idx": 2, "hook": "", "carry_over": "拇指悬在立即签约上方，咬牙按下"},
    ])
    assert "beat_overlap" not in _codes(issues)


# ------------------------------------------------------------- 汇总与纠偏提示 --

def test_summary_and_hint_only_blocking():
    issues = [
        {"code": "narrator_dialogue", "level": "block", "where": "第1集·镜1",
         "message": "旁白当台词"},
        {"code": "dialogue_dense", "level": "warn", "where": "第1集·镜2",
         "message": "时长偏差"},
    ]
    summary = tl.summarize(issues)
    assert summary["total"] == 2 and summary["block"] == 1 and summary["warn"] == 1
    hint = tl.correction_hint(issues)
    assert "旁白" in hint and "镜1" in hint and "时长偏差" not in hint


def test_similarity_bounds():
    assert tl.similarity("", "x") == 0.0
    assert tl.similarity("一模一样", "一模一样") == 1.0


# --------------------------------------------------- 落库接线（progress + risk） --

@pytest.mark.asyncio
async def test_lint_after_persist_writes_risk_and_progress(
    _isolate_data_dir, db_session, monkeypatch,
):
    import json as _json
    from datetime import UTC, datetime

    from sqlalchemy import select

    from backend.app.db.models import (
        DramaAsset, DramaEpisode, DramaGenerationTask, DramaProject, DramaShot,
    )
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import script as script_mod

    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_lint", owner_user_id=1, title="t", style="2D国漫厚涂",
                           episodes_target=1, duration_target_sec=90, budget_cny=8.0,
                           spent_cny=0.0, created_at=now, updated_at=now))
        s.add(DramaAsset(id=1, owner_user_id=1, drama_id="d_lint", kind="character",
                         name="赵擎", image_path="/tmp/x.png", desc_json="{}",
                         profile_json="{}", status="imaged",
                         created_at=now, updated_at=now))
        s.add(DramaEpisode(id="ep_lint", owner_user_id=1, drama_id="d_lint", idx=1,
                           title="第1集", status="scripted", created_at=now,
                           updated_at=now))
        s.add(DramaShot(id=9001, owner_user_id=1, drama_id="d_lint",
                        episode_id="ep_lint", idx=1, scene_no="1-1",
                        scene_desc="场景", duration_sec=15, asset_ids_json="[1]",
                        lines_json=_json.dumps([
                            {"speaker_asset_id": 0, "text": "哟，这不是咱们外门的废物吗？"},
                        ], ensure_ascii=False)))
        s.add(DramaGenerationTask(id="task_lint", owner_user_id=1, drama_id="d_lint",
                                  stage="script", status="running",
                                  progress_json="{}", created_at=now,
                                  updated_at=now))
        await s.commit()

    summary = await script_mod.lint_after_persist("d_lint", "ep_lint")
    assert summary["block"] >= 1 and summary["by_code"].get("narrator_dialogue")

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "ep_lint")
        risk = _json.loads(ep.risk_warn_json or "{}")
        assert risk["text_lint"]["summary"]["total"] == summary["total"]
        task = await s.get(DramaGenerationTask, "task_lint")
        progress = _json.loads(task.progress_json or "{}")
        assert progress["text_lint"]["ep_lint"]["block"] == summary["block"]

"""AI 漫剧核心单测：剧本校验、字幕/合成计算、预算账本、队列幂等。"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaProject,
    DramaShot,
    DramaUsage,
)
from backend.app.services.drama import queue as drama_queue
from backend.app.services.drama.compose import compute_cues, render_srt
from backend.app.services.drama.schemas import ScriptResult, ShotSpec
from backend.app.services.drama.usage import (
    DramaBudgetExceeded,
    check_budget,
    estimate_cost,
    record_usage,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 剧本 schema 校验
# ---------------------------------------------------------------------------

def test_shot_spec_validates_emotion_and_camera():
    with pytest.raises(Exception):
        ShotSpec(emotion="bogus")
    with pytest.raises(Exception):
        ShotSpec(camera_move="fly")
    ok = ShotSpec(emotion="tense", camera_move="push_in", scene_desc="x")
    assert ok.emotion == "tense"


def test_script_result_requires_shots():
    r = ScriptResult(title="t", shots=[ShotSpec(scene_desc="a", lines=[]),
                                        ShotSpec(scene_desc="b")])
    assert len(r.shots) == 2
    r2 = ScriptResult(title="t")
    assert r2.shots == []


def test_build_script_prompt_mentions_shot_rules():
    from backend.app.services.drama.script import build_script_prompt

    p = DramaProject(id="d1", title="测试漫剧", style="2D国漫厚涂",
                     audience="male", genre_major="玄幻", genre_minor="东方玄幻",
                     theme="主题", hook="钩子", duration_target_sec=90)
    prompt = build_script_prompt(p, 1, "")
    assert "第 1 集" in prompt
    assert "2D国漫厚涂" in prompt
    assert "calm" in prompt


# ---------------------------------------------------------------------------
# 合成：SRT / 时间轴（纯函数）
# ---------------------------------------------------------------------------

def test_render_srt_format():
    srt = render_srt([(0, 2500, "你好"), (2500, 5000, "世界")])
    assert "00:00:00,000 --> 00:00:02,500" in srt
    assert "你好" in srt and "世界" in srt


def test_compute_cues_uses_shot_lines():
    def _shot(idx, lines, dur=5):
        s = DramaShot(id=idx, drama_id="d", episode_id="e", idx=idx,
                      scene_desc="x", duration_sec=dur,
                      lines_json=json.dumps(lines, ensure_ascii=False))
        s.audio_path = None
        return s

    shots = [
        _shot(1, [{"speaker_asset_id": 0, "text": "第一句", "emotion": "calm"},
                  {"speaker_asset_id": 0, "text": "第二句", "emotion": "calm"}]),
        _shot(2, []),
    ]
    cues = compute_cues(shots)
    assert len(cues) == 2
    assert cues[0][2] == "第一句"
    assert cues[1][2] == "第二句"
    assert cues[0][1] == 2500  # 5s 两句 → 每句 2.5s


# ---------------------------------------------------------------------------
# 预算账本
# ---------------------------------------------------------------------------

def test_estimate_cost_uses_price_table(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES",
                        json.dumps({"image_per_call": 0.2, "tts_per_1k_chars": 2.0}))
    assert estimate_cost("image", chars=0, calls=1) == 0.2
    assert estimate_cost("tts", chars=1000, calls=1) == 2.0
    assert estimate_cost("llm", chars=2000) == 0.0  # 未配 llm 单价按 0 估


@pytest.mark.asyncio
async def test_record_usage_accumulates_spent(_isolate_data_dir, db_session):
    from backend.app.db.session import get_session_factory

    p = DramaProject(id="drama_budget", title="t", budget_cny=8.0, spent_cny=0.0)
    db_session.add(p)
    await db_session.commit()

    async with get_session_factory()() as s:
        await record_usage(s, drama_id="drama_budget", episode_id=None, stage="script",
                           model="llm", kind="llm", calls=1, chars=1000, cost_cny=0.5)
        await s.commit()
    async with get_session_factory()() as s:
        proj = await s.get(DramaProject, "drama_budget")
        assert round(proj.spent_cny, 2) == 0.5
        rows = (await s.execute(select(DramaUsage))).scalars().all()
        assert len(rows) == 1 and rows[0].kind == "llm"


@pytest.mark.asyncio
async def test_check_budget_raises_when_exceeded(_isolate_data_dir, db_session):
    p = DramaProject(id="drama_budget2", title="t", budget_cny=1.0, spent_cny=1.0)
    db_session.add(p)
    await db_session.commit()
    from backend.app.db.session import get_session_factory
    async with get_session_factory()() as s:
        with pytest.raises(DramaBudgetExceeded):
            await check_budget(s, "drama_budget2")


# ---------------------------------------------------------------------------
# 队列幂等
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_queue_submit_idempotent(_isolate_data_dir, db_session):
    first = await drama_queue.submit("d1", "e1", "script", None)
    second = await drama_queue.submit("d1", "e1", "script", None)
    assert first["task_id"] == second["task_id"]
    assert second["status"] in ("queued", "running")

    # 不同阶段 → 新任务
    other = await drama_queue.submit("d1", "e1", "assets", None)
    assert other["task_id"] != first["task_id"]

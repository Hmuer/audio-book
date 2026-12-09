"""配音质量校验单测：对白容量标注 + 说话人绑定标注（只标注不阻断）。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend.app.services.drama import script as script_mod
from backend.app.services.drama import tts as tts_mod
from backend.app.services.drama.schemas import (
    SceneBlock,
    ScriptResult,
    ShotLine,
    ShotSpec,
)


def test_audio_fit_note_boundaries():
    assert tts_mod._audio_fit_note(4500, 5000) is None            # 90% 整
    assert "配音超长" in tts_mod._audio_fit_note(4501, 5000)
    assert "配音过短" in tts_mod._audio_fit_note(1499, 5000)      # <30%
    assert tts_mod._audio_fit_note(1500, 5000) is None
    assert tts_mod._audio_fit_note(0, 5000) is None


async def _seed_tts(db_session):
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot

    db_session.add(DramaProject(id="dq1", title="t", budget_cny=8.0, spent_cny=0.0))
    db_session.add(DramaEpisode(id="dq1e1", drama_id="dq1", idx=1, status="scripted"))
    char = DramaAsset(drama_id="dq1", kind="character", name="甲", gender="male",
                      voice_id="doubao:zh_male_m191_uranus_bigtts", status="draft")
    db_session.add(char)
    await db_session.commit()
    return char.id


@pytest.mark.asyncio
async def test_tts_overlong_and_short_are_annotated(_isolate_data_dir, db_session, caplog):
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory

    char_id = await _seed_tts(db_session)
    # 超长：镜长 1s，6 个字 → mock TTS 约 1.2s
    long_shot = DramaShot(drama_id="dq1", episode_id="dq1e1", idx=1, scene_desc="x",
                          duration_sec=1, audio_status="pending",
                          lines_json=json.dumps([{"speaker_asset_id": char_id,
                                                  "text": "六个中文字啊", "emotion": "calm"}],
                                                ensure_ascii=False))
    # 过短：镜长 10s，1 个字 → mock TTS 约 0.2s
    short_shot = DramaShot(drama_id="dq1", episode_id="dq1e1", idx=2, scene_desc="x",
                           duration_sec=10, audio_status="pending",
                           lines_json=json.dumps([{"speaker_asset_id": char_id,
                                                   "text": "嗯", "emotion": "calm"}],
                                                 ensure_ascii=False))
    db_session.add_all([long_shot, short_shot])
    await db_session.commit()
    long_id, short_id = long_shot.id, short_shot.id

    with caplog.at_level("WARNING", logger="backend.app.services.drama.tts"):
        await tts_mod.synthesize_shot("dq1", None, long_id, None)
        await tts_mod.synthesize_shot("dq1", None, short_id, None)

    async with get_session_factory()() as s:
        a = await s.get(DramaShot, long_id)
        b = await s.get(DramaShot, short_id)
        # W89：一句都放不下时不再 ready（否则合成会静默 atrim 砍台词）
        assert a.audio_status == "failed"
        assert "配音超长" in (a.audio_warn or "")
        assert "无法按句裁切" in (a.audio_warn or "")
        assert b.audio_status == "ready"
        assert "配音过短" in (b.audio_warn or "")
        assert "可能台词缺失" in (b.audio_warn or "")
        # 文件仍保留完整合成结果供人工试听，只是不标 ready
        from backend.app.core.mp3_util import mp3_duration_ms
        from pathlib import Path
        dur = mp3_duration_ms(Path(a.audio_path).read_bytes())
        assert dur > 1000
    assert any("配音容量告警" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_speaker_binding_warns_only_absent_and_skips_narrator(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
    from backend.app.db.session import get_session_factory

    db_session.add(DramaProject(id="dq2", title="t", budget_cny=8.0, spent_cny=0.0))
    db_session.add(DramaEpisode(id="dq2e1", drama_id="dq2", idx=1, status="draft"))
    a = DramaAsset(drama_id="dq2", kind="character", name="在场", gender="male", status="draft")
    b = DramaAsset(drama_id="dq2", kind="character", name="缺席", gender="female", status="draft")
    scene = DramaAsset(drama_id="dq2", kind="scene", name="客厅", status="draft")
    db_session.add_all([a, b, scene])
    await db_session.commit()
    a_id, b_id, scene_id = a.id, b.id, scene.id

    # 场景 characters 里只有 a；本镜 asset_ids 也只有 a
    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=90, carry_over="",
        scenes=[SceneBlock(scene_no="1-1", scene_asset_id=scene_id, time="日",
                           characters=[a_id], content="两人对峙")],
        shots=[
            ShotSpec(idx=1, scene_no="1-1", scene_desc="对峙", asset_ids=[a_id],
                     scene_asset_id=scene_id, duration_sec=5,
                     lines=[
                         ShotLine(speaker_asset_id=a_id, text="在场台词", emotion="calm"),
                         ShotLine(speaker_asset_id=0, text="旁白", emotion="calm"),
                         ShotLine(speaker_asset_id=b_id, text="缺席者台词", emotion="calm"),
                     ]),
        ],
    )
    await script_mod.persist_script("dq2", None, "dq2e1", result)

    async with get_session_factory()() as s:
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "dq2e1")
        )).scalars().one()
        warns = json.loads(shot.speaker_warn_json or "[]")
    assert len(warns) == 1, warns
    assert warns[0]["line_index"] == 2
    assert warns[0]["speaker_asset_id"] == b_id
    assert "不在" in warns[0]["note"]
    # 旁白 0 与在场角色都不产生告警
    assert all(w["speaker_asset_id"] != 0 for w in warns)


def test_speaker_binding_allows_scene_characters():
    """说话人不在 asset_ids、但在所属场景 characters 中 → 不算缺席。"""
    from backend.app.services.drama.schemas import ShotLine, ShotSpec

    spec = ShotSpec(scene_no="1-1", asset_ids=[1],
                    lines=[ShotLine(speaker_asset_id=2, text="x")])
    warns = script_mod.speaker_binding_warnings(
        spec, {"1-1": {2}}, {},
    )
    assert warns == []


def test_trim_chunks_keeps_whole_sentences_only():
    chunks = [b"a", b"b", b"c"]
    durs = [2000, 2000, 2000]
    kept, kept_durs, dropped = tts_mod._trim_chunks_to_shot(
        chunks, durs, shot_ms=5500, gap_ms=400,
    )
    assert kept == [b"a", b"b"] and kept_durs == [2000, 2000] and dropped == 1
    # 第一句就放不下 → 一句都不保留
    kept2, _, dropped2 = tts_mod._trim_chunks_to_shot(
        [b"x"], [6000], shot_ms=5500, gap_ms=400,
    )
    assert kept2 == [] and dropped2 == 1


@pytest.mark.asyncio
async def test_tts_overlong_trims_at_sentence_boundary(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory

    char_id = await _seed_tts(db_session)
    # 5 秒镜，4 句 ×8 字 ≈ 6.4s：按句边界裁到 2 句后应 ready
    shot = DramaShot(drama_id="dq1", episode_id="dq1e1", idx=3, scene_desc="x",
                     duration_sec=5, audio_status="pending",
                     lines_json=json.dumps([
                         {"speaker_asset_id": char_id, "text": "一二三四五六七八",
                          "emotion": "calm"} for _ in range(4)
                     ], ensure_ascii=False))
    db_session.add(shot)
    await db_session.commit()
    sid = shot.id
    await tts_mod.synthesize_shot("dq1", None, sid, None)
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, sid)
        assert row.audio_status == "ready"
        assert "已按句边界裁掉后 2 句" in (row.audio_warn or "")

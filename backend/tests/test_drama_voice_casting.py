"""漫剧音色选角单测（W59）：画像兜底、硬约束、打分稳定、pitch/speed 落地、旁白不重复。"""
from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from backend.app.services.drama import voice_casting as vc


def _meta_by_id(voices, vid):
    for v in voices:
        if str(v.get("id")) == vid:
            return vc.describe_voice(v)
    raise AssertionError(f"voice not found: {vid}")


def _doubao_voices():
    from backend.app.ai.providers.doubao.tts import DoubaoTTSProvider
    return DoubaoTTSProvider()._builtin_voices_sync()


# ---------------------------------------------------------------------------
# 硬约束
# ---------------------------------------------------------------------------

def test_elder_male_never_gets_youth_or_child_voice():
    voices = _doubao_voices()
    port = vc.VoicePortrait(age_band="老年", speed=0.9, pitch=-2.0)
    res = vc.cast_voice(port, "male", voices, set())
    assert res.voice_id and res.strict is True
    meta = _meta_by_id(voices, res.voice_id)
    assert meta.age_band in ("中年", "老年"), f"老者拿到 {meta.age_band}: {meta.name}"
    assert meta.child is False


def test_teen_male_never_gets_elder_uncle_voice():
    voices = _doubao_voices()
    port = vc.VoicePortrait(age_band="少年", speed=1.05, pitch=1.0)
    res = vc.cast_voice(port, "male", voices, set())
    assert res.voice_id
    meta = _meta_by_id(voices, res.voice_id)
    assert meta.age_band == "少年", f"少年拿到 {meta.age_band}: {meta.name}"
    for bad in ("婆婆", "青叔", "渊博小叔"):
        assert bad not in meta.name


def test_elder_female_matches_popo_not_young():
    voices = _doubao_voices()
    port = vc.VoicePortrait(age_band="老年", speed=0.9, pitch=-2.0)
    res = vc.cast_voice(port, "female", voices, set())
    meta = _meta_by_id(voices, res.voice_id)
    assert meta.age_band in ("中年", "老年")


# ---------------------------------------------------------------------------
# 打分稳定 / 回退
# ---------------------------------------------------------------------------

def test_tie_breaks_stably_by_id():
    voices = [
        {"id": "doubao:b_middle", "name": "乙中年", "gender": "male", "age": "middle"},
        {"id": "doubao:a_middle", "name": "甲中年", "gender": "male", "age": "middle"},
    ]
    res = vc.cast_voice(vc.VoicePortrait(age_band="中年"), "male", voices, set())
    assert res.voice_id == "doubao:a_middle"  # 同分按 id 升序

    # 已用排除
    res2 = vc.cast_voice(vc.VoicePortrait(age_band="中年"), "male", voices, {"doubao:a_middle"})
    assert res2.voice_id == "doubao:b_middle"


def test_hard_constraint_no_candidate_falls_back_first_unused():
    # 只有青年男声，老年角色严格通道为空 → 回退按性别第一个未使用，strict=False
    voices = [
        {"id": "doubao:y1", "name": "青年甲", "gender": "male", "age": "youth"},
        {"id": "doubao:y2", "name": "青年乙", "gender": "male", "age": "youth"},
    ]
    res = vc.cast_voice(vc.VoicePortrait(age_band="老年"), "male", voices, set())
    assert res.strict is False
    assert res.voice_id == "doubao:y1"


# ---------------------------------------------------------------------------
# LLM 失败走关键词兜底
# ---------------------------------------------------------------------------

class _BoomLLM:
    async def chat_structured(self, *a, **k):
        raise RuntimeError("llm down")


def test_llm_failure_uses_rule_fallback():
    items = [{"index": 1, "name": "老宗主", "gender": "male", "role_type": "supporting",
              "text": "七十岁老者，苍老威严，宗门宗主"}]
    out = asyncio.run(vc.build_portraits(items, llm=_BoomLLM()))
    p = out[1]
    assert p.source == "rule"
    assert p.age_band == "老年"
    assert p.pitch <= -2.0
    assert p.speed <= 0.92


def test_llm_partial_result_falls_back_per_item():
    class _PartialLLM:
        async def chat_structured(self, prompt, schema, **k):
            # 只返回 index=1，缺失 index=2
            return schema.model_validate({"portraits": [
                {"index": 1, "age_band": "青年", "timbre": "清亮", "vibe": "活泼",
                 "speed": 1.02, "pitch": 0.5},
            ]})
    items = [
        {"index": 1, "name": "青年甲", "gender": "male", "text": "二十岁青年，沉稳"},
        {"index": 2, "name": "老翁", "gender": "male", "text": "八十岁老翁，苍老"},
    ]
    out = asyncio.run(vc.build_portraits(items, llm=_PartialLLM()))
    assert out[1].source == "llm" and out[1].age_band == "青年"
    assert out[2].source == "rule" and out[2].age_band == "老年"


def test_llm_misjudging_elder_as_youth_is_corrected():
    """LLM 把白发老者判成青年时必须被档案关键词纠正（原 bug 的核心防线）。"""
    class _BadLLM:
        async def chat_structured(self, prompt, schema, **k):
            return schema.model_validate({"portraits": [
                {"index": 1, "age_band": "青年", "timbre": "清亮", "vibe": "活泼",
                 "speed": 1.05, "pitch": 1.0},
            ]})
    items = [{"index": 1, "name": "玄尘", "gender": "male",
              "text": "五十岁上下男子，白发白须，深青道袍"}]
    out = asyncio.run(vc.build_portraits(items, llm=_BadLLM()))
    p = out[1]
    assert p.age_band == "老年"
    assert p.pitch <= -2.0


def test_master_title_is_not_elder_by_itself():
    # 「师尊」是身份不是年龄：五十岁上下应为中年，不能判老年
    p = vc.portrait_from_rules(
        {"name": "玄尘师尊", "text": "张羽的师尊，宗门内地位稳固。五十岁上下清瘦男子，灰白长须"}
    )
    assert p.age_band == "中年"


# ---------------------------------------------------------------------------
# pitch / speed 进入请求体
# ---------------------------------------------------------------------------

def test_doubao_v1_payload_has_pitch_ratio_and_speed():
    from backend.app.ai.providers.doubao.tts import DoubaoTTSProvider
    p = DoubaoTTSProvider()
    body = p._build_payload("x", "doubao:zh_male_m191_uranus_bigtts",
                            speed=0.9, pitch=-2)
    assert abs(body["audio"]["pitch_ratio"] - (2 ** (-2 / 12))) < 1e-6
    assert body["audio"]["speed_ratio"] == 0.9
    # 默认 0 半音 = 1.0 倍率
    assert p._build_payload("x", "doubao:zh_male_m191_uranus_bigtts")["audio"]["pitch_ratio"] == 1.0


def test_doubao_v3_payload_has_post_process_pitch():
    from backend.app.ai.providers.doubao.tts import DoubaoTTSProviderV3
    p = DoubaoTTSProviderV3()
    body = p._build_v3_payload("x", "doubao:zh_male_m191_uranus_bigtts", speed=0.9, pitch=-3)
    rp = body["req_params"]
    assert rp["post_process"]["pitch"] == -3
    assert rp["audio_params"]["speech_rate"] == -10  # speed 0.9 → -10
    # 0 半音不塞 post_process
    assert "post_process" not in p._build_v3_payload("x", "doubao:zh_male_m191_uranus_bigtts")["req_params"]


def test_minimax_voice_setting_has_pitch_and_speed():
    from backend.app.ai.providers.minimax.tts import MiniMaxTTSProvider
    vs = MiniMaxTTSProvider._build_voice_setting("male-qn-qingse", 0.9, -2, "calm")
    assert vs["pitch"] == -2
    assert vs["speed"] == 0.9
    # 越界夹取
    assert MiniMaxTTSProvider._build_voice_setting("x", 1.0, -99)["pitch"] == -12


# ---------------------------------------------------------------------------
# 旁白：不重复、偏好沉稳/书卷气
# ---------------------------------------------------------------------------

def test_narrator_prefers_steady_and_excludes_used():
    voices = _doubao_voices()
    used = {v["id"] for v in voices if "高冷沉稳" in v["name"] or "磁性解说" in v["name"]}
    pick = vc.pick_narrator(voices, used)
    assert pick
    assert pick not in used
    meta = _meta_by_id(voices, pick)
    assert meta.child is False


# ---------------------------------------------------------------------------
# MiniMax 音色（英文 id / 中文描述）也要能分年龄
# ---------------------------------------------------------------------------

_MINIMAX = [
    {"id": "minimax:male-qn-qingse", "name": "青涩青年音色", "gender": "male"},
    {"id": "minimax:male-qn-daxuesheng", "name": "青年大学生音色", "gender": "male"},
    {"id": "minimax:Chinese (Mandarin)_Reliable_Executive", "name": "沉稳高管", "gender": "male",
     "description": "一位沉稳可靠的中年男性高管声音，标准普通话。"},
    {"id": "minimax:Chinese (Mandarin)_Humorous_Elder", "name": "搞笑大爷", "gender": "male",
     "description": "一位爽朗幽默的老年男性大爷声音，带有北方口音的中文。"},
    {"id": "minimax:Chinese (Mandarin)_Pure-hearted_Boy", "name": "清澈邻家弟弟", "gender": "male",
     "description": "一位认真清澈的邻家少年弟弟声音。"},
    {"id": "minimax:Chinese (Mandarin)_Kind-hearted_Elder", "name": "花甲奶奶", "gender": "female",
     "description": "一位慈祥和蔼的老年女性奶奶声音。"},
]


def test_minimax_voice_age_inference():
    by_id = {v["id"]: vc.describe_voice(v) for v in _MINIMAX}
    assert by_id["minimax:male-qn-daxuesheng"].age_band == "青年"  # 不是「学生→少年」
    assert by_id["minimax:Chinese (Mandarin)_Reliable_Executive"].age_band == "中年"
    assert by_id["minimax:Chinese (Mandarin)_Humorous_Elder"].age_band == "老年"
    assert by_id["minimax:Chinese (Mandarin)_Pure-hearted_Boy"].age_band == "少年"


def test_elder_male_picks_minimax_elder_not_boy():
    port = vc.VoicePortrait(age_band="老年", speed=0.9, pitch=-2.0)
    res = vc.cast_voice(port, "male", _MINIMAX, set())
    meta = vc.describe_voice(next(v for v in _MINIMAX if v["id"] == res.voice_id))
    assert meta.age_band == "老年"
    assert "Boy" not in res.voice_id


# ---------------------------------------------------------------------------
# 落库：assets 阶段选角 + 旁白自动分配（真实 DB，mock TTS/LLM）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_assets_stage_casts_voice_and_pitch_and_narrator(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import assets as assets_mod

    db_session.add(DramaProject(id="dvc1", title="t", aspect_ratio="9:16"))
    db_session.add(DramaEpisode(id="dvc1e1", drama_id="dvc1", idx=1, status="scripted"))
    db_session.add(DramaAsset(
        drama_id="dvc1", kind="character", name="老宗主", gender="male", role_type="supporting",
        profile_json=json.dumps({"profile": "七十岁老者，苍老威严，宗门宗主", "tags": ["威严"]},
                                ensure_ascii=False),
        desc_json="{}", status="draft",
    ))
    db_session.add(DramaAsset(
        drama_id="dvc1", kind="character", name="小师弟", gender="male", role_type="supporting",
        profile_json=json.dumps({"profile": "十六七岁少年，活泼开朗", "tags": ["活泼"]},
                                ensure_ascii=False),
        desc_json="{}", status="draft",
    ))
    await db_session.commit()

    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, "dvc1")
        res = await assets_mod.generate_episode_assets("dvc1", None, "dvc1e1", project)

    voices = _doubao_voices()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == "dvc1")
        )).scalars().all()
        by = {a.name: a for a in rows}
        elder, teen = by["老宗主"], by["小师弟"]
        assert elder.voice_id and teen.voice_id
        elder_meta = _meta_by_id(voices, elder.voice_id)
        assert elder_meta.age_band in ("中年", "老年")
        assert elder.voice_pitch is not None and elder.voice_pitch <= -2
        assert teen.voice_pitch is not None and teen.voice_pitch >= 1
        # 旁白自动分配且不与角色重复
        proj = await s.get(DramaProject, "dvc1")
        assert proj.narrator_voice_id
        assert proj.narrator_voice_id not in {elder.voice_id, teen.voice_id}
    assert res.get("voice_assigned", 0) >= 2
    assert res.get("narrator_assigned")

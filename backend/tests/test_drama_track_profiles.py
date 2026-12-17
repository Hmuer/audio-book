"""W317：文武三轨·影子档（record_only）单测。

锁定三件事：
1. 数据文件启动校验 R1–R11（每条坏样本都拒绝加载，报错指名规则）；
2. 确定性分类器 golden 用例（A/B/C × high/low、C 需双证据、空串、异常回退）；
3. 版本串与结构零变化（开关打开只多两个快照字段，镜数/时长/顺序逐项相等）。
"""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.services.drama import scenes as scenes_mod
from backend.app.services.drama import script
from backend.app.services.drama import track_profiles as track_mod
from backend.app.services.drama.schemas import SceneBlock, ShotLine, ShotSpec

#: 现网数据文件的“权威数值”锁定：改数据必须改测试（强制走评审）
LOCKED_PROFILE_ID = "track-shadow-1"
LOCKED_CONTENT_HASH = (
    "sha256:74267c913c9dc2564e0f24fbbb36e0fe1750168fd4556afa9957d21c95195adf"
)
LOCKED_SHOT_PROFILE_VERSION = "track-shadow-1#74267c913c9d"
LOCKED_COMPACT = "w229-sixline-1#rC74267c91"


def _good() -> dict:
    return json.loads(track_mod._DATA_PATH.read_text(encoding="utf-8"))


def _rehash(raw: dict) -> dict:
    """改完内容后重算 content_hash，让 R3 通过、命中想测的那条规则。"""
    raw["content_hash"] = track_mod.compute_content_hash(raw)
    return raw


def _bad(*, mutate, rule: str) -> None:
    raw = copy.deepcopy(_good())
    mutate(raw)
    _rehash(raw)
    with pytest.raises(track_mod.TrackProfileError, match=rule):
        track_mod.validate(raw)


# --------------------------------------------------------------------------- #
# 1. 数据文件校验 R1–R11
# --------------------------------------------------------------------------- #
def test_current_file_passes_all_checks():
    profiles = track_mod.load_file()
    assert profiles.profile_id == LOCKED_PROFILE_ID
    assert profiles.content_hash == LOCKED_CONTENT_HASH
    assert profiles.classifier["version"] == "track-rules-1"
    assert profiles.active_tier == "record_only"
    assert profiles.version == LOCKED_SHOT_PROFILE_VERSION
    # 总开关默认关
    assert settings.DRAMA_TRACK_SHADOW_ENABLED is False


def test_r1_missing_file(tmp_path):
    with pytest.raises(track_mod.TrackProfileError, match="R1"):
        track_mod.load_file(tmp_path / "no-such.json")


def test_r1_not_json(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(track_mod.TrackProfileError, match="R1"):
        track_mod.load_file(path)


def test_r1_top_level_not_object(tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(track_mod.TrackProfileError, match="R1"):
        track_mod.load_file(path)


def test_r2_schema_version():
    _bad(mutate=lambda raw: raw.update(schema_version=2), rule="R2")


def test_r3_content_hash_mismatch():
    raw = copy.deepcopy(_good())
    raw["classifier"]["min_desc_chars"] = 9  # 手改内容但忘了重算 hash
    with pytest.raises(track_mod.TrackProfileError, match="R3"):
        track_mod.validate(raw)


def test_r4_profile_id_pattern():
    _bad(mutate=lambda raw: raw.update(profile_id="track_bad"), rule="R4")


def test_r4_active_tier_enum():
    _bad(mutate=lambda raw: raw.update(active_tier="enforced"), rule="R4")


def test_r5_missing_track():
    def mutate(raw: dict) -> None:
        raw["tiers"]["record_only"]["models"]["conservative_v1"].pop("C")

    _bad(mutate=mutate, rule="R5")


def test_r5_empty_label():
    def mutate(raw: dict) -> None:
        raw["tiers"]["record_only"]["models"]["happywan_v1"]["A"]["label"] = "  "

    _bad(mutate=mutate, rule="R5")


def test_r6_shadow_models_must_cover_registry():
    def mutate(raw: dict) -> None:
        raw["tiers"]["shadow"]["models"].pop("happywan_v1")

    _bad(mutate=mutate, rule="R6")


def test_r7_duplicate_rule_id():
    def mutate(raw: dict) -> None:
        raw["classifier"]["rules"][1]["id"] = raw["classifier"]["rules"][0]["id"]

    _bad(mutate=mutate, rule="R7")


def test_r7_rule_order_gap():
    def mutate(raw: dict) -> None:
        raw["classifier"]["rules"][2]["order"] = 9

    _bad(mutate=mutate, rule="R7")


def test_r7_unknown_when_signal():
    def mutate(raw: dict) -> None:
        raw["classifier"]["rules"][0]["when"] = {"magic_min": 1}

    _bad(mutate=mutate, rule="R7")


def test_r7_lexicon_token_with_space():
    def mutate(raw: dict) -> None:
        raw["classifier"]["lexicon"]["combat"].append("出 拳")

    _bad(mutate=mutate, rule="R7")


def test_r8_record_only_hint_must_be_empty():
    def mutate(raw: dict) -> None:
        raw["tiers"]["record_only"]["models"]["conservative_v1"]["C"]["hint"] = "本场为动作冲突。"

    _bad(mutate=mutate, rule="R8")


def test_r9_hint_schedule_word_rejected():
    def mutate(raw: dict) -> None:
        raw["tiers"]["shadow"]["models"]["conservative_v1"]["C"]["hint"] = "本场用近景交代动作。"

    _bad(mutate=mutate, rule="R9")


def test_r10_enforced_must_be_null():
    _bad(
        mutate=lambda raw: raw["reserved"].update(enforced={"A": 1}),
        rule="R10",
    )


def test_r10_params_must_be_null():
    _bad(
        mutate=lambda raw: raw["reserved"].update(params={"shot_seconds": 5}),
        rule="R10",
    )


def test_r11_tier_code_single_char():
    def mutate(raw: dict) -> None:
        raw["tiers"]["record_only"]["tier_code"] = "rr"

    _bad(mutate=mutate, rule="R11")


def test_r11_active_tier_inject_flag_conflict():
    def mutate(raw: dict) -> None:
        raw["active_tier"] = "shadow"
        raw["tiers"]["shadow"]["inject_prompt"] = False

    _bad(mutate=mutate, rule="R11")


def test_validate_accepts_rehashed_good_file():
    track_mod.validate(_rehash(copy.deepcopy(_good())))


# --------------------------------------------------------------------------- #
# 2. 分类器 golden 用例（确定性，无 LLM）
# --------------------------------------------------------------------------- #
def _verdict(desc: str, scene_no: str = "1-1") -> track_mod.TrackVerdict:
    return track_mod.classify_track(scene_no, desc)


@pytest.mark.parametrize(
    "desc,track,confidence,rule_id",
    [
        # A：对话/信息交换，无动作
        ("他说：这件事我不能答应。", "A", "high", "A.dialogue"),
        ("她问了一句，他沉默着没有开口。", "A", "high", "A.dialogue"),
        # A：无任何信号 → fallback（低置信，默认轨）
        ("天色渐暗，院子里落了一层薄灰。", "A", "low", "A.fallback"),
        # B：转折 + 单个动作
        ("突然拔刀，一刀劈下。", "B", "high", "B.transition_combat"),
        ("话音未落，他一脚踹开房门。", "B", "high", "B.transition_combat"),
        # B：单动作（C 证据不足，按保守规则落 B）
        ("他抬脚踹向那把椅子。", "B", "low", "B.single_combat"),
        # C：两条独立动作证据（combat≥2）
        ("两人扑向对方，出拳相撞，震退数步。", "C", "high", "C.combat2"),
        # C：兵器 + 命中两条独立证据
        ("他一剑刺出，剑尖撞墙，石屑碎裂。", "C", "high", "C.weapon_impact"),
        # 只有兵器、没有命中/动作 → 不许判 C（宁可漏判）
        ("他一剑挥出，收势站定。", "A", "low", "A.fallback"),
    ],
)
def test_classifier_golden(desc, track, confidence, rule_id):
    verdict = _verdict(desc)
    assert verdict.track == track
    assert verdict.confidence == confidence
    assert verdict.rule_ids == [rule_id]
    assert verdict.classifier_version == "track-rules-1"


def test_classifier_empty_desc_falls_back():
    verdict = _verdict("")
    assert (verdict.track, verdict.confidence, verdict.rule_ids[0]) == (
        "A", "low", "fallback.empty",
    )
    assert _verdict("短").rule_ids == ["fallback.empty"]


def test_classifier_single_token_counts_once():
    # 「刀」在词表里只算一次；单兵器证据不足以判 C
    verdict = _verdict("他握着刀，刀身映着火光，刀锋微颤。")
    assert verdict.track != "C"


class _Boom:
    def __str__(self) -> str:  # noqa: D105 - 构造分类器内部异常
        raise RuntimeError("boom")


def test_classifier_exception_falls_back_without_raising():
    verdict = track_mod._classify(_good()["classifier"], "1-1", _Boom())
    assert verdict.track == "A"
    assert verdict.confidence == "low"
    assert verdict.rule_ids == ["fallback.error"]


def test_classifier_scene_no_does_not_affect_verdict():
    text = "两人扑向对方，出拳相撞，震退数步。"
    assert _verdict(text, "1-1") == _verdict(text, "9-9")


# --------------------------------------------------------------------------- #
# 3. 版本串（紧凑格式 ≤32）
# --------------------------------------------------------------------------- #
def test_compact_version_format_and_length():
    profiles = track_mod.load()
    value = profiles.compact_version("C", "w229-sixline-1")
    assert value == LOCKED_COMPACT
    assert len(value) <= 32
    assert value.startswith("w229-sixline-1#rC")
    assert value.endswith(profiles.content_hash[7:15])
    # tier_code + track + 8 位 hash，与 shot_profile_version 同源
    assert profiles.version == LOCKED_SHOT_PROFILE_VERSION


def test_compact_version_shadow_form_also_fits():
    # shadow 档的紧凑形式（工单示例形如 #sA……），同样 ≤32
    profiles = track_mod.load()
    value = track_mod.compact_version("w229-sixline-1", "s", "A", profiles.content_hash)
    assert value == "w229-sixline-1#sA74267c91"
    assert len(value) <= 32


def test_snapshot_version_uses_profile_id_and_hash12():
    profiles = track_mod.load()
    assert profiles.version.split("#")[0] == profiles.profile_id
    assert profiles.version.split("#")[1] == profiles.content_hash[7:19]
    assert len(profiles.version) == len(profiles.profile_id) + 1 + 12


# --------------------------------------------------------------------------- #
# 4. 开关关闭 / 打开：结构零变化
# --------------------------------------------------------------------------- #
def _scene(no: str, content: str) -> SceneBlock:
    return SceneBlock(scene_no=no, content=content, characters=[10])


def _spec(scene_no: str, dur: int) -> ShotSpec:
    return ShotSpec(
        scene_no=scene_no, scene_desc="测试镜", duration_sec=dur,
        asset_ids=[10], scene_asset_id=None, camera_move="static",
        lines=[ShotLine(speaker_asset_id=10, text="他说了一句话。", emotion="calm")],
    )


def _result():
    scenes = [
        _scene("1-1", "他说：这件事我不能答应。"),
        _scene("1-2", "两人扑向对方，出拳相撞，震退数步。"),
    ]
    shots = [_spec("1-1", 8), _spec("1-2", 7)]
    return SimpleNamespace(scenes=scenes, shots=shots)


def test_switch_off_keeps_placeholder_and_no_tracks(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", False, raising=False)
    assert script._track_snapshot_extra(_result()) == {}
    snapshot = scenes_mod.build_snapshot(declared_by_scene={"1-1": 1, "1-2": 1})
    assert snapshot["shot_profile_version"] == "p0-none"
    assert "tracks_by_scene" not in snapshot


def test_switch_on_writes_version_and_tracks(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", True, raising=False)
    extra = script._track_snapshot_extra(_result())
    profiles = track_mod.load()
    assert extra["shot_profile_version"] == profiles.version
    assert set(extra["tracks_by_scene"]) == {"1-1", "1-2"}
    assert extra["tracks_by_scene"]["1-1"]["track"] == "A"
    assert extra["tracks_by_scene"]["1-2"]["track"] == "C"


def test_switch_on_snapshot_roundtrips_through_scenes_json(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", True, raising=False)
    extra = script._track_snapshot_extra(_result())
    snapshot = scenes_mod.build_snapshot(declared_by_scene={"1-1": 1, "1-2": 1}, **extra)
    raw = scenes_mod.dump_scenes([{"scene_no": "1-1"}, {"scene_no": "1-2"}], snapshot)
    loaded = scenes_mod.load_snapshot(raw)
    assert loaded["shot_profile_version"] == track_mod.load().version
    assert loaded["tracks_by_scene"]["1-2"]["rule_ids"] == ["C.combat2"]


def test_structural_zero_change(monkeypatch):
    """本单最重要的一条：开关只多两个快照字段，镜数/时长/顺序/对账数值逐项相等。"""
    declared = {"1-1": 1, "1-2": 1}
    off = scenes_mod.build_snapshot(expected_shots=8, declared_by_scene=declared)
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", True, raising=False)
    extra = script._track_snapshot_extra(_result())
    on = scenes_mod.build_snapshot(
        expected_shots=8, declared_by_scene=declared, **extra,
    )
    for key in ("expected_shots", "declared_shots", "declared_by_scene", "scripts_version"):
        assert on[key] == off[key]
    assert on["shot_profile_version"] == track_mod.load().version
    assert off["shot_profile_version"] == "p0-none"
    # 唯一新增的键是 tracks_by_scene；shot_profile_version 是既有键改真值
    assert set(on) - set(off) == {"tracks_by_scene"}


def test_classification_does_not_touch_shot_rows(monkeypatch):
    result = _result()
    scenes_before = [(b.scene_no, b.content, list(b.characters)) for b in result.scenes]
    rows_before = script.shots_for_persist(result)
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", True, raising=False)
    script._track_snapshot_extra(result)          # 分类不应改动任何落库输入
    rows_after = script.shots_for_persist(result)
    assert len(rows_before) == len(rows_after)
    for a, b in zip(rows_before, rows_after):
        assert (a.scene_no, a.duration_sec, a.asset_ids, a.lines) == (
            b.scene_no, b.duration_sec, b.asset_ids, b.lines,
        )
    # 分类只读：输入分场对象逐字段未变
    assert scenes_before == [(b.scene_no, b.content, list(b.characters)) for b in result.scenes]


def test_switch_on_but_load_fails_keeps_placeholder(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_TRACK_SHADOW_ENABLED", True, raising=False)

    def boom(_force=False):
        raise track_mod.TrackProfileError("R3 人为破坏")

    monkeypatch.setattr(track_mod, "load", boom)
    assert script._track_snapshot_extra(_result()) == {}

# --------------------------------------------------------------------------- #
# 5. 设置项：唯一轨相关项是布尔总开关，轨参数不进设置页
# --------------------------------------------------------------------------- #
def test_only_track_setting_is_bool_switch():
    from backend.app.api.routes import _EDITABLE_SETTINGS

    track_keys = [k for k in _EDITABLE_SETTINGS if "TRACK" in k]
    assert track_keys == ["DRAMA_TRACK_SHADOW_ENABLED"]
    assert _EDITABLE_SETTINGS["DRAMA_TRACK_SHADOW_ENABLED"][0] == "bool"
    assert _EDITABLE_SETTINGS["DRAMA_TRACK_SHADOW_ENABLED"][1] == "AI漫剧"

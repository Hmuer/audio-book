"""W128 角色朝向松绑 + ModelCapabilityProfile 离线契约测试。

设计文档：`docs/drama-facing-decouple-profile-design.md` §7（14 项）。
全部离线：不调 provider、不生成媒体、不读生产库。
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.services.drama import model_capabilities as cap_mod
from backend.app.services.drama import risk, script, shot_language as lang
from backend.app.services.drama import shots, video
from backend.app.services.drama.schemas import SceneBlock, ShotLine, ShotSpec


APP = Path(__file__).resolve().parents[1] / "app"


def _asset(aid: int, name: str, kind: str = "character", **kw) -> SimpleNamespace:
    base = dict(id=aid, kind=kind, name=name, desc_json="{}", role_type="",
                profile_json="{}", image_path=None, image_key=None,
                status="ready", locked_prompt=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _shot(idx: int = 1, **kw) -> SimpleNamespace:
    base = dict(
        id=idx, idx=idx, scene_no="1-1", scene_desc="金銮殿对峙",
        lines_json=json.dumps([{"speaker_asset_id": 10, "text": "臣遵旨。",
                                "emotion": "calm"}], ensure_ascii=False),
        duration_sec=12, emotion="calm", camera_move="static",
        asset_ids_json="[10, 11]", scene_asset_id=100, shot_size="中景",
        character_action="", lighting_and_atmosphere="暖金侧光", audio_effects="",
        shot_language_json="{}", staging="{}", eyeline="{}",
        image_path=None, image_status="pending", video_path=None,
        video_status="pending", video_task_id=None, audio_path=None,
        drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _png(tmp_path: Path, name: str) -> str:
    path = tmp_path / f"{name}.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
    return str(path)


def _dialogue(**kw):
    return dict(scene_type="dialogue", focus_id=10, character_ids=[10, 11],
                speaker_ids=[10])


# ---------------------------------------------------------------- 1. 默认双人
def test_default_dialogue_is_forbidden_20_45_and_single_face():
    b = lang.compile_blocking(**_dialogue())
    ey = b["eyeline"]
    assert ey["cameraContact"] == "forbidden"
    assert ey["cameraPerspective"] == "observer"
    assert ey["contactSource"] == "generated"
    assert ey["allowedRangeDegrees"] == [20, 45]
    assert 20 <= ey["faceTurnDegrees"] <= 45
    assert ey["mode"] == "partner" and ey["toAssetId"] == 11
    clear = [p for p in b["staging"]["participants"]
             if p["visibility"] == "single_clear_face"]
    assert len(clear) == 1 and clear[0]["assetId"] == 10
    assert lang.validate_blocking(b["staging"], ey, [10, 11], [10]) == []


# ---------------------------------------------------------------- 2. POV
def test_intent_pov_keeps_0_15_and_target_is_camera_character():
    b = lang.compile_blocking(
        **_dialogue(),
        eyeline={"cameraContact": "intent_pov",
                 "cameraPerspective": "character_pov", "toAssetId": 11,
                 "contactSource": "generated"})
    ey = b["eyeline"]
    assert ey["cameraContact"] == "intent_pov"
    assert ey["cameraPerspective"] == "character_pov"
    assert ey["toAssetId"] == 11
    assert ey["allowedRangeDegrees"] == [0, 15]
    assert 0 <= ey["faceTurnDegrees"] <= 15
    assert ey["direction"] == "camera"
    assert b["staging"]["mode"] == "single"
    # 镜头代表的角色（11）在镜头背后，不能作为背景人物入画
    assert 11 not in [p["assetId"] for p in b["staging"]["participants"]]
    assert lang.validate_blocking(b["staging"], ey, [10, 11], [10]) == []
    text = lang.render_blocking_parts(b["staging"], ey, {10: "沈砚", 11: "皇帝"})
    assert "镜头即「皇帝」的视角" in text["eyeline"]
    assert "0–15" in text["eyeline"]


# ---------------------------------------------------------------- 3. 第四墙
def test_intent_fourth_wall_survives_and_renders_audience():
    b = lang.compile_blocking(
        scene_type="monologue", focus_id=10, character_ids=[10], speaker_ids=[10],
        eyeline={"cameraContact": "intent_fourth_wall",
                 "cameraPerspective": "audience",
                 "contactSource": "generated"})
    ey = b["eyeline"]
    assert ey["cameraContact"] == "intent_fourth_wall"
    assert ey["cameraPerspective"] == "audience"
    assert ey["toAssetId"] is None
    assert ey["direction"] == "camera"
    assert lang.validate_blocking(b["staging"], ey, [10], [10]) == []
    text = lang.render_blocking_parts(b["staging"], ey, {10: "沈砚"})
    assert "打破第四墙" in text["eyeline"]
    assert "观众" in text["eyeline"]


# ---------------------------------------------------------------- 4. HITL 保留
def test_hitl_contact_survives_resolve_legacy_and_slice():
    hitl_eyeline = {
        "mode": "object", "fromAssetId": 10, "toAssetId": None,
        "direction": "camera", "cameraPerspective": "audience",
        "cameraContact": "hitl_override", "contactSource": "hitl",
        "faceTurnDegrees": 8, "allowedRangeDegrees": [0, 15],
        "mouthVisibility": "unobstructed",
    }
    staging = {
        "mode": "single", "focusAssetId": 10,
        "participants": [{"assetId": 10, "screenPosition": "center_middle",
                          "bodyFacing": "camera",
                          "visibility": "single_clear_face"}],
        "continuity": "keep_relative_positions",
    }
    shot = _shot(staging=json.dumps(staging, ensure_ascii=False),
                 eyeline=json.dumps(hitl_eyeline, ensure_ascii=False))
    got = lang.resolve_shot_blocking(shot, {10: _asset(10, "沈砚")})
    assert got["eyeline"]["cameraContact"] == "hitl_override"
    assert got["eyeline"]["contactSource"] == "hitl"
    assert got["eyeline"]["faceTurnDegrees"] == 8

    legacy = lang.build_legacy_language({
        "scene_desc": "对峙", "duration_sec": 12,
        "lines": [{"text": "臣遵旨。", "speaker_asset_id": 10}],
        "staging": staging, "eyeline": hitl_eyeline,
    }, character_ids=[10], capability=cap_mod.HAPPYWAN_V1)
    assert legacy["eyeline"]["cameraContact"] == "hitl_override"
    assert legacy["eyeline"]["contactSource"] == "hitl"

    sliced = lang.slice_language(legacy, 0, 6, is_first_part=True)
    assert sliced["eyeline"]["cameraContact"] == "hitl_override"
    assert sliced["eyeline"]["contactSource"] == "hitl"


def test_hitl_composition_never_rotates():
    staging = {
        "mode": "over_shoulder", "focusAssetId": 10,
        "participants": [
            {"assetId": 10, "screenPosition": "right_middle",
             "bodyFacing": "left", "visibility": "single_clear_face"},
            {"assetId": 11, "screenPosition": "left_foreground",
             "bodyFacing": "right", "visibility": "shoulder_back_blurred"},
        ],
        "continuity": "keep_relative_positions",
    }
    key = lang.composition_key(staging, {})
    history = [
        {"scene_asset_id": 100, "character_ids": [10, 11],
         "compositionKey": key, "templateKey": "right_ots_left"}
        for _ in range(3)
    ]
    b = lang.compile_blocking(
        **_dialogue(), staging=staging, preserve_composition=True,
        history=history, scene_asset_id=100)
    assert b["staging"]["participants"][0]["screenPosition"] == "right_middle"
    assert b["axisPreserved"] is False


# ---------------------------------------------------------------- 5. 伪造 hitl
def test_llm_fake_hitl_override_gets_no_privilege():
    w: list = []
    b = lang.compile_blocking(
        **_dialogue(),
        eyeline={"cameraContact": "hitl_override", "contactSource": "generated"},
        warnings=w)
    assert b["eyeline"]["cameraContact"] == "forbidden"
    assert "hitl_override_without_source_ignored" in w

    # ShotSpec 层同样剥掉来源与人工枚举
    spec = ShotSpec(idx=1, eyeline={
        "cameraContact": "hitl_override", "contactSource": "hitl",
        "direction": "camera"})
    assert spec.eyeline["contactSource"] == "generated"
    assert "hitl_override" not in spec.eyeline


# ---------------------------------------------------------------- 6. HITL 目标失效
def test_hitl_invalid_pov_target_keeps_contact_with_warning():
    w: list = []
    b = lang.compile_blocking(
        **_dialogue(),
        eyeline={"cameraContact": "hitl_override",
                 "cameraPerspective": "character_pov", "toAssetId": 999,
                 "contactSource": "hitl"}, warnings=w)
    ey = b["eyeline"]
    assert ey["cameraContact"] == "hitl_override"
    assert ey["contactSource"] == "hitl"
    assert ey["toAssetId"] is None
    assert ey["cameraPerspective"] == "audience"
    assert "hitl_pov_target_invalid_kept_contact" in w
    assert lang.validate_blocking(b["staging"], ey, [10, 11], [10]) == []


def test_hitl_override_without_degrees_defaults_to_0_15_at_10():
    b = lang.compile_blocking(
        **_dialogue(),
        eyeline={"cameraContact": "hitl_override", "contactSource": "hitl"})
    assert b["eyeline"]["allowedRangeDegrees"] == [0, 15]
    assert b["eyeline"]["faceTurnDegrees"] == 10


# ---------------------------------------------------------------- 7. 三种产物一致
@pytest.mark.parametrize("contact", ["intent_pov", "intent_fourth_wall", "hitl_override"])
def test_contact_branch_prompt_consistency(monkeypatch, contact):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    eyeline = {"cameraContact": contact, "contactSource": "generated",
               "direction": "camera", "allowedRangeDegrees": [0, 15],
               "faceTurnDegrees": 12,
               "cameraPerspective": "audience" if contact != "intent_pov"
               else "character_pov",
               "toAssetId": 11 if contact == "intent_pov" else None}
    if contact == "hitl_override":
        eyeline["contactSource"] = "hitl"
    staging = {
        "mode": "single", "focusAssetId": 10,
        "participants": [{"assetId": 10, "screenPosition": "center_middle",
                          "bodyFacing": "camera",
                          "visibility": "single_clear_face"}],
        "continuity": "keep_relative_positions",
    }
    shot = _shot(staging=json.dumps(staging), eyeline=json.dumps(eyeline))
    assets = {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝")}
    image_prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets)
    video_prompt = video.build_video_prompt(shot, assets=assets)
    hint = video.dialogue_retry_hint(shot)
    for prompt in (image_prompt, video_prompt, hint):
        assert "0–15" in prompt
        assert "20–45" not in prompt
        assert "严禁直视镜头" not in prompt
        assert "不得改成正面口播" not in prompt
    assert "严禁同一人物复制出现" in image_prompt


def test_forbidden_branch_still_forbids_camera_contact(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _shot()
    assets = {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝")}
    image_prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets)
    video_prompt = video.build_video_prompt(shot, assets=assets)
    for prompt in (image_prompt, video_prompt, video.dialogue_retry_hint(shot)):
        assert "20–45" in prompt
        assert "0–15" not in prompt
    assert "严禁直视镜头" in image_prompt


# ---------------------------------------------------------------- 8. HappyWan
def test_happywan_profile_action_limit_matches_baseline():
    p = cap_mod.HAPPYWAN_V1
    assert p.action_limit(30, dialogue_chars=4, line_count=1) == 3
    assert p.action_limit(30, dialogue_chars=4, line_count=2) == 2
    assert p.action_limit(30, dialogue_chars=60, line_count=1) == 2
    assert p.action_limit(8, dialogue_chars=0, line_count=0) == 1
    assert p.action_limit(16, dialogue_chars=0, line_count=0) == 2
    assert p.max_clear_faces == 1 and p.ref_image_limit == 4
    hits = {h["rule"]: h["value"] for h in p.rule_hits(action_limit=2)}
    assert hits["max_clear_faces"] == 1
    assert hits["exclude_nonfocus_front_refs"] is True
    assert hits["single_scene_single_camera"] is True
    assert hits["action_limit"] == 2


def test_happywan_refs_exclude_nonfocus_front_portrait(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {
        10: _asset(10, "沈砚", image_path=_png(tmp_path, "focus")),
        11: _asset(11, "皇帝", image_path=_png(tmp_path, "partner")),
        100: _asset(100, "金銮殿", kind="scene", image_path=_png(tmp_path, "scene")),
        20: _asset(20, "玉符", kind="prop", image_path=_png(tmp_path, "prop")),
    }
    shot = _shot(asset_ids_json="[10, 11, 20]", scene_asset_id=100)
    refs, manifest = shots.ref_images_and_manifest(
        shot, assets, drama_id="d1", capability=cap_mod.HAPPYWAN_V1)
    ids = [m["asset_id"] for m in manifest]
    assert manifest[0]["source"] == "character" and ids[0] == 10
    assert 11 not in ids          # 非焦点正面定妆图剔除
    assert "scene" in [m["source"] for m in manifest]
    # 小上限 Profile 只改这一条规则
    small = replace(cap_mod.HAPPYWAN_V1, ref_image_limit=2)
    refs2 = shots.ref_images_for_shot(
        shot, assets, drama_id="d1", capability=small)
    assert len(refs2) == 2


def test_capability_block_written_into_shot_language():
    out = lang.compile_scene_language(
        scene_no="1-1",
        rows=[{"shot_size": "中景", "duration_sec": 12.0, "plot": "",
               "action": "对视", "emotion": "calm", "lighting": "暖光",
               "audio": "", "scene_tags": [], "dialogue": "", "staging": {},
               "eyeline": {}}],
        db_lines=[{"text": "臣遵旨。", "speaker_asset_id": 10}],
        duration_sec=12, character_ids=[10, 11],
        capability=cap_mod.HAPPYWAN_V1,
        capability_meta={"provider": "libtv", "model": "HappyWan"},
    )
    block = out["capability"]
    assert block["profileId"] == "happywan_v1"
    assert block["provider"] == "libtv" and block["model"] == "HappyWan"
    assert any(h["rule"] == "action_limit" for h in block["ruleHits"])
    cols = script._language_columns(out, {})
    assert cols["capability"]["profileId"] == "happywan_v1"
    assert cols["shot_language"]["capability"]["profileId"] == "happywan_v1"


# ---------------------------------------------------------------- 9. 未知模型/切档
def test_unknown_model_falls_back_to_conservative_and_hash_changes():
    assert cap_mod.resolve_profile("magpie", "unknown-model").profile_id \
        == "conservative_v1"
    assert cap_mod.resolve_profile("libtv", "HappyWan").profile_id == "happywan_v1"
    assert cap_mod.resolve_profile("libtv", "OtherVideo").profile_id \
        == "conservative_v1"

    h1 = lang._request_hash("p", "m", "happywan_v1")
    h2 = lang._request_hash("p", "m", "conservative_v1")
    assert h1 != h2

    lines = [{"text": "臣遵旨。", "speaker_asset_id": 10}]
    out1 = lang.compile_scene_language(
        scene_no="1-1", rows=[], db_lines=lines, duration_sec=10,
        character_ids=[10, 11], capability=cap_mod.HAPPYWAN_V1)
    out2 = lang.compile_scene_language(
        scene_no="1-1", rows=[], db_lines=lines, duration_sec=10,
        character_ids=[10, 11], capability=cap_mod.CONSERVATIVE_V1)
    assert out1["capability"]["profileId"] != out2["capability"]["profileId"]
    # 两个 Profile 都保留单清晰脸（conservative 不能因为模型名缺失而放开）
    for out in (out1, out2):
        clear = [p for p in out["staging"]["participants"]
                 if p["visibility"] == "single_clear_face"]
        assert len(clear) == 1


# ---------------------------------------------------------------- 10/11. 构图池
def test_missing_staging_inherits_axis_from_same_space():
    history = [{"scene_asset_id": 100, "character_ids": [10, 11],
                "compositionKey": "k1", "templateKey": "left_ots_right"}]
    b = lang.compile_blocking(
        **_dialogue(), history=history, scene_asset_id=100)
    focus = next(p for p in b["staging"]["participants"]
                 if p["assetId"] == 10)
    assert focus["screenPosition"] == "left_middle"     # 沿用左轴线
    assert b["axisPreserved"] is False


def test_third_consecutive_same_composition_rotates_to_other_side():
    base = lang.compile_blocking(**_dialogue())
    key = base["compositionKey"]
    history = [
        {"scene_asset_id": 100, "character_ids": [10, 11],
         "compositionKey": key, "templateKey": "right_ots_left"}
        for _ in range(2)
    ]
    b = lang.compile_blocking(
        **_dialogue(), staging=base["staging"], eyeline=base["eyeline"],
        history=history, scene_asset_id=100)
    focus = next(p for p in b["staging"]["participants"]
                 if p["assetId"] == 10)
    assert focus["screenPosition"] == "left_middle"     # 换到另一侧
    assert b["staging"]["mode"] == "over_shoulder"

    # 只连续 1 次（run+1=2）不轮换
    b2 = lang.compile_blocking(
        **_dialogue(), staging=base["staging"], eyeline=base["eyeline"],
        history=history[:1], scene_asset_id=100)
    focus2 = next(p for p in b2["staging"]["participants"]
                  if p["assetId"] == 10)
    assert focus2["screenPosition"] == "right_middle"


def test_split_segments_keep_same_side():
    rows = [{"shot_size": "中景", "duration_sec": 20.0, "plot": "",
             "action": "拱手", "emotion": "calm", "lighting": "暖光",
             "audio": "", "scene_tags": [], "dialogue": "", "staging": {},
             "eyeline": {}}]
    base = lang.compile_scene_language(
        scene_no="1-1", rows=rows,
        db_lines=[{"text": "臣遵旨。", "speaker_asset_id": 10}],
        duration_sec=20, character_ids=[10, 11])
    first = lang.slice_language(base, 0, 10, is_first_part=True)
    second = lang.slice_language(base, 10, 20, is_first_part=False)
    assert first["staging"] == second["staging"] == base["staging"]
    assert first["eyeline"] == second["eyeline"] == base["eyeline"]


# ---------------------------------------------------------------- 12. 禁词收敛
def test_aesthetic_banned_word_not_killed_but_physical_bans_remain(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _shot(scene_desc="擂台对峙，使用希区柯克变焦强调眩晕感")
    prompt = video.build_video_prompt(shot, assets={10: _asset(10, "张羽")})
    assert "希区柯克变焦" in prompt          # 美学选择不再被通用禁词过滤
    assert "严禁同一人物复制出现" in prompt    # 物理防崩坏仍在
    assert "不新增站位之外的人物" in prompt or "新增人物" in prompt

    source = (APP / "services" / "drama" / "shot_language.py").read_text(
        encoding="utf-8")
    assert "希区柯克" not in source           # 通用禁词表里没有它


# ---------------------------------------------------------------- 13. risk
def _risk_shot(idx, scene_no, staging, eyeline, warnings=None, episode="e1"):
    payload = {"normalized": {"staging": staging, "eyeline": eyeline},
               "warnings": warnings or []}
    return SimpleNamespace(
        idx=idx, scene_no=scene_no, episode_id=episode,
        staging=json.dumps(staging, ensure_ascii=False),
        eyeline=json.dumps(eyeline, ensure_ascii=False),
        shot_language_json=json.dumps(payload, ensure_ascii=False),
    )


def test_risk_composition_metrics_collapse_split_and_count_missing():
    st = lang.default_staging("dialogue", 10, [10, 11], [10])
    ey = lang.default_eyeline("dialogue", st)
    shots_list = [
        _risk_shot(1, "1-1", st, ey),
        _risk_shot(2, "1-1", st, ey),          # 同场拆段：只算一次
        _risk_shot(3, "1-2", st, ey, warnings=["axis_preserved"]),
        _risk_shot(4, "1-3", {}, {}),          # 缺 staging
    ]
    m = risk.compute_metrics(shots_list)
    assert m["composition_missing"] == 1
    # 唯一 key 数 / 有 staging 的镜数：3 个镜同一个 key → 1/3
    assert m["composition_unique_ratio"] == 0.3333
    # 拆段只算一次；1-1 与 1-2 连续同 key → 最长连续 2 场
    assert m["composition_max_run"] == 2
    assert m["camera_contact_counts"] == {"forbidden": 3}
    assert m["camera_contact_ratio"] == 0.0
    assert m["over_shoulder_ratio"] == 1.0
    assert m["axis_override_count"] == 1
    assert m["n"] == 4


def test_risk_composition_metrics_distinguish_contacts():
    st = lang.default_staging("dialogue", 10, [10, 11], [10])
    ey = lang.default_eyeline("dialogue", st)
    pov = dict(ey, cameraContact="intent_pov", cameraPerspective="character_pov",
               direction="camera", allowedRangeDegrees=[0, 15],
               faceTurnDegrees=10)
    shots_list = [_risk_shot(1, "1-1", st, ey), _risk_shot(2, "2-1", st, pov)]
    m = risk.compute_metrics(shots_list)
    assert m["camera_contact_counts"] == {"forbidden": 1, "intent_pov": 1}
    assert m["camera_contact_ratio"] == 0.5
    assert m["composition_unique_ratio"] == 1.0


# ---------------------------------------------------------------- 14. 资产调用=0
def test_no_asset_generation_when_profile_branch_not_triggered(monkeypatch):
    calls: list = []
    from backend.app.services.drama import assets as assets_mod

    def _boom(*a, **kw):
        calls.append(1)
        raise AssertionError("基线未触发 §5.2 时不得生成派生定妆图")

    monkeypatch.setattr(assets_mod, "generate_asset_image", _boom, raising=False)
    lang.compile_blocking(**_dialogue())
    shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(),
        {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝"), 100: _asset(100, "殿", "scene")})
    assert calls == []
    source = (APP / "services" / "drama" / "assets.py").read_text(encoding="utf-8")
    assert "profile_35" not in source
    assert "ModelCapabilityProfile" not in source

# ---------------------------------------------------------------- 编译优先级
def test_explicit_forbidden_beats_derived_pov():
    b = lang.compile_blocking(
        **_dialogue(),
        eyeline={"cameraContact": "forbidden",
                 "cameraPerspective": "character_pov", "toAssetId": 11})
    assert b["eyeline"]["cameraContact"] == "forbidden"
    assert b["eyeline"]["direction"] != "camera"


def test_hitl_contact_survives_cached_director_path():
    """导演缓存（normalized）已含 HITL 接触时，_scene_language_base 不得覆盖。"""
    ev = {"mode": "object", "fromAssetId": 10, "toAssetId": None,
          "direction": "camera", "cameraPerspective": "audience",
          "cameraContact": "hitl_override", "contactSource": "hitl",
          "faceTurnDegrees": 10, "allowedRangeDegrees": [0, 15],
          "mouthVisibility": "unobstructed"}
    st = {"mode": "single", "focusAssetId": 10,
          "participants": [{"assetId": 10, "screenPosition": "center_middle",
                            "bodyFacing": "camera",
                            "visibility": "single_clear_face"}],
          "continuity": "keep_relative_positions"}
    cached = {"shotSizeRoute": [{"startSec": 0, "endSec": 12,
                                 "shotSize": "中景", "purpose": ""}],
              "staging": st, "eyeline": ev}
    member = SimpleNamespace(scene_no="1-1", asset_ids=[10])
    base = script._scene_language_base(
        {"normalized": cached, "rows": []}, [member], 12,
        [ShotLine(speaker_asset_id=10, text="臣遵旨。")], "static", "对峙",
        character_ids=[10], capability=cap_mod.CONSERVATIVE_V1)
    assert base["eyeline"]["cameraContact"] == "hitl_override"
    assert base["eyeline"]["contactSource"] == "hitl"


def test_resolve_derives_camera_staging_when_only_contact_is_stored():
    hitl = {"cameraContact": "hitl_override", "contactSource": "hitl"}
    shot = _shot(staging="{}", eyeline=json.dumps(hitl),
                 asset_ids_json="[10, 11]")
    got = lang.resolve_shot_blocking(
        shot, {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝")})
    assert got["eyeline"]["cameraContact"] == "hitl_override"
    assert got["staging"]["mode"] == "single"
    focus = next(p for p in got["staging"]["participants"]
                 if p["assetId"] == 10)
    assert focus["bodyFacing"] == "camera"


def test_capability_meta_action_limit_reflects_profile_rule():
    a = cap_mod.capability_meta(cap_mod.HAPPYWAN_V1, provider="libtv",
                                model="HappyWan", action_limit=2)
    b = cap_mod.capability_meta(cap_mod.CONSERVATIVE_V1, provider="magpie",
                                model="unknown", action_limit=2)
    assert a["profileId"] == "happywan_v1" and a["version"]
    assert {h["rule"] for h in a["ruleHits"]} >= {
        "max_clear_faces", "exclude_nonfocus_front_refs",
        "single_scene_single_camera", "action_limit"}
    assert b["profileId"] == "conservative_v1"

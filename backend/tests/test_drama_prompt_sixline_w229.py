"""W229：分镜图六句模板 / 参考图分工 / 图号 / 离线断言。

全部离线：不调 provider、不生成媒体、不花钱。覆盖：
- 六句顺序、删除的旧段（空间限制/可复用位置/情绪：/镜头：）、景别锚点；
- 可见瞬间只留画内内容（画外句丢弃）；
- 参考图顺序（角色→场景→道具→上一镜）与 manifest.prompt_index 一一对应；
- 离线契约断言（长度 / 图号数 == manifest 张数 / 景别锚点 / 旧段禁用）能抛错；
- 情绪改为可见体征；PROMPT_VERSION 与 image_prompt_version 列。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.db.models import DramaShot
from backend.app.services.drama import shots
from backend.app.services.drama import shot_language as lang
from backend.app.services.drama.prompts import (
    EMOTION_VISIBLE_MAP,
    SCRIPT_PROMPT,
    SHOT_SIZE_ANCHORS,
)


def _asset(aid: int, name: str, kind: str = "character", locked: str = "", **kw):
    base = dict(id=aid, kind=kind, name=name,
                desc_json=json.dumps({"locked_prompt": locked}, ensure_ascii=False),
                role_type="", profile_json="{}", image_path=None, image_key=None,
                status="ready", locked_prompt=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _shot(idx: int = 1, **kw):
    base = dict(
        id=idx, idx=idx, scene_no="1-1",
        scene_desc="外门遴选报名台前，黄土夯墙下排着长队；另一端慕真人在孤峰石台上听见回音。",
        lines_json="[]", duration_sec=20, emotion="angry", camera_move="static",
        asset_ids_json="[10,20]", scene_asset_id=100, shot_size="中景",
        character_action="", lighting_and_atmosphere="黄昏低角度暖黄侧光，右侧冷蓝阴影",
        audio_effects="", shot_language_json="{}", staging="{}", eyeline="{}",
        image_path=None, image_status="pending", drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _assets() -> dict:
    return {
        10: _asset(10, "齐衍"),
        20: _asset(20, "跨万年通讯玉符", kind="prop", locked="掌心青玉符"),
        100: _asset(100, "外门遴选报名台", kind="scene",
                    locked="黄土夯墙前的木质报名台，台上摊开名册"),
    }


def _manifest() -> list[dict]:
    return [
        {"source": "character", "asset_id": 10, "status": "ready", "prompt_index": 1},
        {"source": "scene", "asset_id": 100, "status": "ready", "prompt_index": 2},
        {"source": "prop", "asset_id": 20, "status": "ready", "prompt_index": 3},
    ]


def _render(shot=None, assets=None, manifest=None) -> str:
    settings.DRAMA_SHOT_MODE = "scene"
    return shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot or _shot(),
        assets if assets is not None else _assets(),
        manifest=_manifest() if manifest is None else manifest,
    )


# ------------------------------------------------------------ 六句结构 --

def test_six_blocks_in_fixed_order_and_legacy_segments_gone():
    prompt = _render()
    order = [
        "动漫风格", "本镜画面", "场景「外门遴选报名台」", "图1=齐衍",
        "景别：中景", "单清晰脸防复制",
    ]
    positions = [prompt.index(token) for token in order]
    assert positions == sorted(positions), "六句顺序必须固定：风格→瞬间→场景→角色→景别→防崩坏"
    for gone in ("空间限制", "可复用位置", "情绪：", "镜头："):
        assert gone not in prompt, f"旧段 {gone} 不得再进图片 prompt"
    assert "光线氛围：" in prompt, "光线前缀是既有契约（视频/图片共用）"


def test_scene_lock_sentence_binds_background_to_scene_figure():
    prompt = _render()
    assert "背景以图2为准，不得用其它参考图的背景替换" in prompt


def test_shot_size_anchor_present_and_empty_size_keeps_plain_word():
    prompt = _render()
    assert SHOT_SIZE_ANCHORS["中景"].split("；")[0] in prompt

    normalized = {"shotSizeRoute": [{"shotSize": "中景"}]}
    shot = _shot(shot_size="", shot_language_json=json.dumps({"normalized": normalized}))
    plain = _render(shot=shot)
    assert "景别：中景" in plain
    assert SHOT_SIZE_ANCHORS["中景"].split("；")[0] not in plain, "字段为空时退回纯景别词"


def test_offscreen_clauses_dropped_from_visible_moment():
    prompt = _render()
    assert "报名台前" in prompt
    assert "孤峰石台" not in prompt and "另一端" not in prompt
    assert "本镜画面" in prompt


def test_moment_is_clipped_to_budget():
    long_desc = "齐衍站在报名台前高举玉符" * 20  # 240 字，全部画内
    prompt = _render(shot=_shot(scene_desc=long_desc))
    moment = prompt.split("本镜画面：", 1)[1].split("。", 1)[0]
    assert len(moment) <= len("本镜画面：") + shots._MOMENT_MAX_CHARS


# ------------------------------------------------------------ 参考图分工 --

def test_ref_division_uses_prompt_index_from_manifest():
    prompt = _render()
    assert "图1=齐衍" in prompt
    assert "图2" in prompt and "背景以图2为准" in prompt
    assert "图3=跨万年通讯玉符" in prompt
    # 既有 W131 契约不得丢
    assert "只取长相、发型、服装与材质" in prompt
    assert "不复制参考图的站姿、手势、机位、景别与背景" in prompt
    assert "只取造型、材质与细节" in prompt
    assert "不复制参考图的摆放位置、机位、景别与背景" in prompt


def test_prev_shot_gets_tail_figure_number():
    manifest = _manifest() + [
        {"source": "prev_shot", "asset_id": None, "shot_id": 7, "status": "ready",
         "prompt_index": 4},
    ]
    prompt = _render(manifest=manifest)
    assert "图4" in prompt
    assert "图1=齐衍" in prompt and "图2" in prompt


def test_ref_order_is_character_scene_prop_then_prev(tmp_path):
    def png(name: str) -> str:
        path = tmp_path / name
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
        return str(path)

    assets = {
        10: _asset(10, "齐衍", image_path=png("c.png")),
        20: _asset(20, "玉符", kind="prop", image_path=png("p.png")),
        100: _asset(100, "破屋小院", kind="scene", image_path=png("s.png")),
    }
    prev = _shot(idx=0, id=7, image_path=png("prev.png"), image_status="ready")
    order = shots._ref_order(_shot(idx=1, asset_ids_json="[10,20]", scene_asset_id=100),
                             assets, prev)
    assert [x[0] for x in order] == ["character", "scene", "prop", "prev_shot"]


def test_manifest_prompt_index_follows_actual_list_and_limit(
    _isolate_data_dir, tmp_path,
):
    def png(name: str) -> str:
        path = tmp_path / name
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
        return str(path)

    assets = {
        10: _asset(10, "甲", image_path=png("a.png")),
        11: _asset(11, "乙", image_path=png("b.png")),
        12: _asset(12, "丙", image_path=png("c2.png")),
        100: _asset(100, "院", kind="scene", image_path=png("s.png")),
        20: _asset(20, "符", kind="prop", image_path=png("p.png")),
    }
    shot = _shot(asset_ids_json="[10, 11, 12, 20]", scene_asset_id=100)
    refs, manifest = shots.ref_images_and_manifest(shot, assets, drama_id="d1")
    assert len(manifest) == shots._MAX_REF_IMAGES
    assert [m["prompt_index"] for m in manifest] == [1, 2, 3, 4]
    assert [m["source"] for m in manifest] == ["character", "character",
                                              "character", "scene"]
    assert len(refs) == len(manifest)


# ------------------------------------------------------------ 离线断言 --

def test_contract_assertion_accepts_compact_prompt():
    settings.DRAMA_SHOT_MODE = "scene"
    shot = _shot(asset_ids_json="[10]", scene_asset_id=None, shot_size="全景",
                 emotion="sad", scene_desc="周砚站在灶台前，低头看手里的账本",
                 staging="{}", eyeline="{}", lighting_and_atmosphere="阴雨天冷调自然光")
    manifest = [{"source": "character", "asset_id": 10, "status": "ready",
                 "prompt_index": 1}]
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, {10: _asset(10, "周砚")},
        manifest=manifest)
    shots.assert_image_prompt_contract(prompt, manifest=manifest, shot_size="全景")
    assert len(prompt) <= shots.IMAGE_PROMPT_MAX_CHARS


def test_contract_assertion_rejects_too_short_banned_and_overlong():
    with pytest.raises(ValueError, match="过短"):
        shots.assert_image_prompt_contract("很短")
    with pytest.raises(ValueError, match="空间限制"):
        shots.assert_image_prompt_contract("空间限制：" + "长" * 300)
    with pytest.raises(ValueError, match="过长"):
        shots.assert_image_prompt_contract("画" * (shots.IMAGE_PROMPT_MAX_CHARS + 1))


def test_contract_assertion_rejects_figure_manifest_mismatch():
    prompt = "图1=甲；" + "画" * 300
    with pytest.raises(ValueError, match="图号与参考图清单不一致"):
        shots.assert_image_prompt_contract(prompt, manifest=[{"prompt_index": 1},
                                                             {"prompt_index": 2}])


def test_contract_assertion_rejects_missing_size_anchor():
    prompt = "景别：中景；" + "画" * 300
    with pytest.raises(ValueError, match="缺少景别锚点"):
        shots.assert_image_prompt_contract(prompt, shot_size="中景")


# ------------------------------------------------------- 情绪 / 版本 / 剧本 --

def test_emotion_becomes_visible_signs_and_no_emotion_prefix():
    prompt = _render()
    assert "可见体征：" + EMOTION_VISIBLE_MAP["angry"] in prompt
    assert "情绪：" not in prompt


def test_prompt_version_bumped_and_column_present():
    assert lang.PROMPT_VERSION == "w229-sixline-1"
    assert shots._prompt_version() == lang.PROMPT_VERSION
    assert "image_prompt_version" in DramaShot.__table__.columns


def test_script_prompt_has_single_space_and_offscreen_rules():
    assert "一镜只写一个空间" in SCRIPT_PROMPT
    assert "跨空间" in SCRIPT_PROMPT and "拆成两镜" in SCRIPT_PROMPT
    assert "画外角色/地点不得写进 `asset_ids`" in SCRIPT_PROMPT
    assert "画外表述出现" in SCRIPT_PROMPT
    assert "必须就是 `scene_asset_id` 那个场景" in SCRIPT_PROMPT
"""一场一镜（scene 模式）：合场 / 拆段 / 长镜 prompt / 参考图全纳 / 幂等键 单测。"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.services.drama import compose, script, shots, video
from backend.app.services.drama.schemas import SceneBlock, ShotLine, ShotSpec


def _scene(no: str, content: str = "", chars: list[int] | None = None) -> SceneBlock:
    return SceneBlock(scene_no=no, content=content, characters=chars or [10])


def _spec(no: str | None, desc: str, dur: int, lines: list[str], assets: list[int] | None = None,
          scene_asset_id: int | None = None, camera: str = "static") -> ShotSpec:
    return ShotSpec(
        scene_no=no, scene_desc=desc, duration_sec=dur,
        asset_ids=assets or [], scene_asset_id=scene_asset_id, camera_move=camera,
        lines=[ShotLine(speaker_asset_id=1, text=t, emotion="calm") for t in lines],
    )


def _result(specs: list[ShotSpec], scenes: list[SceneBlock]):
    return SimpleNamespace(shots=specs, scenes=scenes)


def _shot(idx: int, **kw) -> SimpleNamespace:
    base = dict(
        idx=idx, id=idx, scene_no=None, scene_desc="", lines_json="[]",
        duration_sec=5, emotion="calm", camera_move="static",
        asset_ids_json="[]", scene_asset_id=None,
        image_path=None, image_status="pending", audio_path=None,
        video_status="pending",
        video_path=None, video_task_id=None, drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- 粒度开关
def test_shot_mode_defaults_to_scene(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assert script.shot_mode() == "scene"


def test_shot_mode_can_fall_back_to_shot(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "SHOT", raising=False)
    assert script.shot_mode() == "shot"


def test_shot_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "??", raising=False)
    assert script.shot_mode() == "scene"


# ---------------------------------------------------------------- 拆段
@pytest.mark.parametrize(
    ("total", "max_sec", "expected"),
    [(25, 30, [25]), (30, 30, [30]), (45, 30, [30, 15]), (60, 30, [30, 30]),
     (31, 30, [15, 16]), (75, 30, [30, 30, 15]), (1, 30, [1])],
)
def test_split_duration(total, max_sec, expected):
    assert script.split_duration(total, max_sec) == expected


def test_split_duration_sum_is_preserved():
    for total in (5, 25, 31, 45, 61, 90):
        assert sum(script.split_duration(total, 30)) == total


def test_split_lines_keeps_order_and_every_line():
    lines = [ShotLine(speaker_asset_id=1, text=t, emotion="calm")
             for t in ("一", "二三", "四五六七八", "九")]
    buckets = script.split_lines_across(lines, [10, 10])
    flat = [ln.text for bucket in buckets for ln in bucket]
    assert flat == ["一", "二三", "四五六七八", "九"]
    assert buckets[0] and buckets[1]  # 两段都分到了台词


def test_split_lines_empty_parts_still_return_buckets():
    assert script.split_lines_across([], [10, 10]) == [[], []]


# ---------------------------------------------------------------- 合场
def test_merge_one_scene_into_single_shot(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30, raising=False)
    specs = [
        _spec("1-1", "镜1", 5, ["甲", "乙"], assets=[10], scene_asset_id=100, camera="pan"),
        _spec("1-1", "镜2", 5, ["丙"], assets=[11, 10]),
        _spec("1-1", "镜3", 5, [], assets=[12]),
    ]
    rows = script.merge_shots_to_scenes(
        _result(specs, [_scene("1-1", content="擂台上，张羽跪地，师尊立于高台")])
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.scene_no == "1-1"
    assert row.duration_sec == 15
    assert [ln.text for ln in row.lines] == ["甲", "乙", "丙"]
    assert row.asset_ids == [10, 11, 12]
    assert row.scene_asset_id == 100
    # W86：旧数据/无 GVLM 时只允许 static / push_in / pull_out，pan 降级为 static
    assert row.camera_move == "static"
    # 场景正文优先作为 scene_desc 主锚，而不是拼逐镜描述
    assert row.scene_desc.startswith("擂台上")
    assert row.scene_desc != "镜1；镜2；镜3"


def test_merge_multiple_scenes_keeps_scene_order(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30, raising=False)
    specs = [_spec("1-1", "a", 5, ["x"]), _spec("1-2", "b", 5, ["y"]),
             _spec("1-3", "c", 5, ["z"])]
    rows = script.merge_shots_to_scenes(_result(specs, []))
    assert [r.scene_no for r in rows] == ["1-1", "1-2", "1-3"]
    assert [r.duration_sec for r in rows] == [5, 5, 5]


def test_merge_overflow_scene_splits_into_segments(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30, raising=False)
    specs = [_spec("1-1", f"镜{i}", 9, [f"台词{i}"]) for i in range(1, 6)]  # 45 秒
    rows = script.merge_shots_to_scenes(_result(specs, []))
    assert len(rows) == 2
    assert sum(r.duration_sec for r in rows) == 45
    assert all(r.duration_sec <= 30 for r in rows)
    assert all(r.scene_no == "1-1" for r in rows)
    # 拆段后台词不丢、顺序不变
    assert [ln.text for r in rows for ln in r.lines] == [f"台词{i}" for i in range(1, 6)]


def test_merge_shot_without_scene_no_is_its_own_row(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    specs = [_spec("1-1", "a", 5, []), _spec(None, "b", 5, []), _spec(None, "c", 5, [])]
    rows = script.merge_shots_to_scenes(_result(specs, []))
    assert len(rows) == 3
    assert rows[1].scene_no is None


def test_shots_for_persist_shot_mode_is_one_to_one(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    specs = [_spec("1-1", "a", 5, ["x"]), _spec("1-1", "b", 5, ["y"])]
    rows = script.shots_for_persist(_result(specs, []))
    assert len(rows) == 2
    assert [r.duration_sec for r in rows] == [5, 5]


def test_scene_max_seconds_is_clamped(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 999, raising=False)
    assert script.scene_max_seconds() == 60
    monkeypatch.setattr(settings, "DRAMA_SCENE_MAX_SECONDS", 0, raising=False)
    assert script.scene_max_seconds() == 5


# ---------------------------------------------------------------- 长镜 prompt
def _prompt_shot(**kw) -> SimpleNamespace:
    import json
    lines = kw.pop("lines", [])
    return _shot(1, lines_json=json.dumps(lines, ensure_ascii=False), **kw)


def test_video_prompt_scene_mode_enumerates_action_beats(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _prompt_shot(
        scene_desc="张羽跪在擂台上，师尊自高台走下", duration_sec=20,
        lines=[{"text": "站起来"}, {"text": "我不服"}],
    )
    prompt = video.build_video_prompt(shot)
    assert "一镜到底" in prompt
    assert "不切镜" in prompt
    assert "动作与台词顺序" in prompt
    assert "第5秒「站起来」" in prompt
    assert "第15秒「我不服」" in prompt


def test_video_prompt_shot_mode_keeps_old_shape(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    prompt = video.build_video_prompt(_prompt_shot(scene_desc="擂台", duration_sec=5))
    assert "一镜到底" not in prompt
    assert "以给定首帧图为起点做图生视频" in prompt


def test_image_prompt_scene_mode_defers_appearance_to_reference(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    asset = SimpleNamespace(
        id=10, kind="character", name="张羽", desc_json='{"locked_prompt": "深色粗布衣"}',
        role_type="", profile_json="{}",
    )
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(1, asset_ids_json="[10]"), {10: asset},
    )
    assert "以参考图为准" in prompt
    assert "深色粗布衣" not in prompt  # 不再复述外观


def test_image_prompt_shot_mode_keeps_locked_appearance(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    asset = SimpleNamespace(
        id=10, kind="character", name="张羽", desc_json='{"locked_prompt": "深色粗布衣"}',
        role_type="", profile_json="{}",
    )
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(1, asset_ids_json="[10]"), {10: asset},
    )
    assert "深色粗布衣" in prompt


# ---------------------------------------------------------------- 参考图全纳
def _png(path: Path) -> Path:
    """最小合法 PNG（1x1），用于参考图读取路径。"""
    import base64
    data = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    path.write_bytes(data)
    return path


def test_ref_images_include_character_scene_and_prop(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    files = {}
    for name in ("char", "scene", "prop"):
        files[name] = str(_png(tmp_path / f"{name}.png"))
    assets = {
        10: SimpleNamespace(id=10, kind="character", image_path=files["char"], status="ready"),
        100: SimpleNamespace(id=100, kind="scene", image_path=files["scene"], status="ready"),
        20: SimpleNamespace(id=20, kind="prop", image_path=files["prop"], status="ready"),
    }
    shot = _shot(2, asset_ids_json="[10, 20]", scene_asset_id=100)
    refs = shots.ref_images_for_shot(shot, assets, drama_id="d1", aspect="9:16")
    assert len(refs) == 3
    assert all(isinstance(r, bytes) and r for r in refs)


def test_ref_images_exclude_draft_assets(tmp_path):
    path = str(_png(tmp_path / "draft.png"))
    assets = {10: SimpleNamespace(id=10, kind="character", image_path=path, status="draft")}
    refs = shots.ref_images_for_shot(
        _shot(1, asset_ids_json="[10]"), assets, drama_id="d1", aspect="9:16",
    )
    assert refs == []


def test_ref_images_capped_and_chain_prev_shot(tmp_path):
    paths = {}
    for i in range(5):
        paths[i] = str(_png(tmp_path / f"c{i}.png"))
    assets = {
        10: SimpleNamespace(id=10, kind="character", image_path=paths[0], status="ready"),
        11: SimpleNamespace(id=11, kind="character", image_path=paths[1], status="ready"),
        12: SimpleNamespace(id=12, kind="character", image_path=paths[2], status="ready"),
        100: SimpleNamespace(id=100, kind="scene", image_path=paths[3], status="ready"),
        20: SimpleNamespace(id=20, kind="prop", image_path=paths[4], status="ready"),
    }
    shot = _shot(2, asset_ids_json="[10, 11, 12, 20]", scene_asset_id=100)
    prev = _shot(1, image_path=paths[3], image_status="ready")
    refs = shots.ref_images_for_shot(
        shot, assets, drama_id="d1", aspect="9:16", prev_shot=prev,
    )
    assert len(refs) == shots._MAX_REF_IMAGES


# ---------------------------------------------------------------- 幂等键
def test_video_idempotency_key_changes_when_first_frame_changes(tmp_path):
    frame = _png(tmp_path / "f.png")
    shot = _shot(1, image_path=str(frame), duration_sec=10)
    k1 = video._shot_idempotency_key("d1", "e1", shot)
    assert k1 == video._shot_idempotency_key("d1", "e1", shot)  # 同内容稳定
    frame.write_bytes(frame.read_bytes() + b"\x00")  # 内容变化（hash 变）
    k2 = video._shot_idempotency_key("d1", "e1", shot)
    assert k2 != k1


def test_video_idempotency_key_honours_frame_override(tmp_path):
    a = _png(tmp_path / "a.png")
    b = _png(tmp_path / "b.png")
    b.write_bytes(b.read_bytes() + b"\x01")
    shot = _shot(1, image_path=str(a))
    k_primary = video._shot_idempotency_key("d1", "e1", shot)
    k_tail = video._shot_idempotency_key("d1", "e1", shot, frame_path_override=str(b))
    assert k_primary != k_tail


# ---------------------------------------------------------------- 字幕配比
def test_compute_cues_weighted_by_text_length():
    import json
    shot = _shot(
        1, duration_sec=20,
        lines_json=json.dumps([
            {"text": "短句"},
            {"text": "这一句台词明显长很多很多很多字"},
        ], ensure_ascii=False),
    )
    cues = compose.compute_cues([shot])
    assert len(cues) == 2
    (s1, e1, _), (s2, e2, _) = cues
    assert s1 == 0
    assert e1 - s1 < e2 - s2  # 长台词占更长时段
    assert abs(e2 - 20000) <= 2  # 整数取整误差内铺满整镜


def test_compute_cues_skips_blank_lines():
    import json
    shot = _shot(1, duration_sec=10, lines_json=json.dumps([{"text": "  "}, {"text": "真台词"}]))
    cues = compose.compute_cues([shot])
    assert len(cues) == 1
    assert cues[0][2] == "真台词"

# ---------------------------------------------------------------- 单焦点约束
def test_image_prompt_has_single_focus_clause(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    asset = SimpleNamespace(id=10, kind="character", name="张羽", desc_json="{}",
                            role_type="", profile_json="{}")
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(1, asset_ids_json="[10]"), {10: asset},
    )
    assert "单清晰脸防复制" in prompt
    assert "「张羽」" in prompt
    assert "严禁同一人物复制出现" in prompt
    # W123 负向契约：旧的「其他在场人物一律虚化」不得再出现
    assert "一律虚化" not in prompt


def test_video_prompt_has_single_focus_clause(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    asset = SimpleNamespace(id=10, kind="character", name="张羽")
    shot = _prompt_shot(scene_desc="擂台", duration_sec=20)
    shot.asset_ids_json = "[10]"
    prompt = video.build_video_prompt(shot, assets={10: asset})
    assert "单清晰脸防复制" in prompt and "「张羽」" in prompt
    assert "严禁同一人物复制出现" in prompt
    assert "角色面向镜头" not in prompt


def test_single_focus_clause_without_character_is_generic():
    assert "唯一主角" in shots.single_focus_clause("")


# ---------------------------------------------------------------- 参考图清单
def test_ref_manifest_records_sources_and_status(tmp_path):
    files = {k: str(_png(tmp_path / f"{k}.png")) for k in ("c", "s", "p")}
    assets = {
        10: SimpleNamespace(id=10, kind="character", image_path=files["c"], status="imaged"),
        100: SimpleNamespace(id=100, kind="scene", image_path=files["s"], status="ready"),
        20: SimpleNamespace(id=20, kind="prop", image_path=files["p"], status="draft"),
    }
    shot = _shot(3, asset_ids_json="[10, 20]", scene_asset_id=100)
    refs, manifest = shots.ref_images_and_manifest(
        shot, assets, drama_id="d1", aspect="9:16",
    )
    assert len(refs) == len(manifest) == 2  # draft 道具被排除
    assert [m["source"] for m in manifest] == ["character", "scene"]
    assert all(m["hash"] for m in manifest)
    assert "prop" not in [m["source"] for m in manifest]


def test_ref_manifest_marks_prev_shot_chain(tmp_path):
    prev_png = str(_png(tmp_path / "prev.png"))
    char_png = str(_png(tmp_path / "c.png"))
    assets = {10: SimpleNamespace(id=10, kind="character", image_path=char_png, status="imaged")}
    prev = _shot(1, image_path=prev_png, image_status="ready")
    refs, manifest = shots.ref_images_and_manifest(
        _shot(2, asset_ids_json="[10]"), assets, drama_id="d1", aspect="9:16", prev_shot=prev,
    )
    assert [m["source"] for m in manifest] == ["character", "prev_shot"]
    assert manifest[1]["shot_id"] == 1


def test_imaged_status_is_acceptable_but_draft_is_not():
    assert "imaged" in shots._REF_OK_STATUS
    assert "ready" in shots._REF_OK_STATUS
    assert "draft" not in shots._REF_OK_STATUS


# ---------------------------------------------------------------- 资产定妆图
def test_sanitize_locked_prompt_strips_name_metrics_and_palette():
    from backend.app.services.drama import assets as drama_assets

    out = drama_assets.sanitize_locked_prompt(
        "张羽，十七岁，173cm，深色粗布衣，色板：深褐", "张羽",
    )
    assert out == "深色粗布衣"


def test_sanitize_locked_prompt_drops_stale_names():
    from backend.app.services.drama import assets as drama_assets

    out = drama_assets.sanitize_locked_prompt("林晓，长发，蓝白校服", "沈砚")
    assert "林晓" not in out and "长发" in out


def test_asset_prompt_is_three_layer_and_zero_text():
    from backend.app.services.drama import assets as drama_assets

    asset = SimpleNamespace(
        kind="character", name="张羽",
        desc_json='{"locked_prompt": "张羽，深色粗布衣"}',
    )
    prompt, negative = drama_assets.build_asset_prompt(asset, SimpleNamespace(style="2D国漫厚涂"))
    assert "2D Chinese animation still frame" in prompt  # 英文风格锁
    assert "深色粗布衣" in prompt                       # 中文内容
    assert "禁止任何文字" in prompt                      # 中文负向
    assert "张羽" not in prompt                          # 图上不能出现名字
    assert "no text" in negative


def test_asset_prompt_scene_forbids_people():
    from backend.app.services.drama import assets as drama_assets

    asset = SimpleNamespace(kind="scene", name="擂台", desc_json='{"locked_prompt": "高台、石阶"}')
    prompt, _ = drama_assets.build_asset_prompt(asset, SimpleNamespace(style="2D国漫"))
    assert "空镜" in prompt and "禁止人物" in prompt


def test_prop_is_now_part_of_image_kinds():
    from backend.app.services.drama import assets as drama_assets

    assert "prop" in drama_assets._IMAGE_KINDS
    assert drama_assets._ASSET_IMAGE_SIZE == (832, 1472)


# ---------------------------------------------------------------- 成片场映射
def test_scene_map_marks_split_segment_and_chain():
    shots_list = [
        _shot(1, scene_no="1-1", duration_sec=25),
        _shot(2, scene_no="1-2", duration_sec=30),
        _shot(3, scene_no="1-2", duration_sec=15, chain_from_shot_id=2),
        _shot(4, scene_no="1-3", duration_sec=20),
    ]
    for sh, sid in zip(shots_list, (1, 2, 3, 4)):
        sh.id = sid
    m = compose.scene_map(shots_list)
    assert [x["scene_no"] for x in m] == ["1-1", "1-2", "1-3"]
    assert m[0]["start_s"] == 0.0 and m[0]["end_s"] == 25.0
    assert m[1]["start_s"] == 25.0 and m[1]["end_s"] == 70.0
    assert m[1]["parts"] == 2
    assert m[1]["shot_ids"] == [2, 3]
    assert m[1]["chain_from_shot_ids"] == [2]
    assert m[2]["end_s"] == 90.0

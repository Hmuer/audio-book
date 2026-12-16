"""W123 站位与视线（角色朝向）离线契约测试。

契约文档：`docs/drama-character-facing-design.md` §7.1。这里只做**离线**验证：
不调图片/视频 provider、不生成媒体，杜绝任何付费调用。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from backend.app.core.config import settings
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import shot_language as lang
from backend.app.services.drama import script, shots, video
from backend.app.services.drama.schemas import SceneBlock, ShotLine, ShotSpec


APP_DIR = Path(__file__).resolve().parents[1] / "app"


# ---------------------------------------------------------------- helpers
def _asset(aid: int, name: str, kind: str = "character", **kw) -> SimpleNamespace:
    base = dict(
        id=aid, kind=kind, name=name, desc_json="{}", role_type="", profile_json="{}",
        image_path=None, image_key=None, status="ready", locked_prompt=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _shot(idx: int = 1, **kw) -> SimpleNamespace:
    base = dict(
        id=idx, idx=idx, scene_no="1-1", scene_desc="金銮殿上，皇帝端坐，沈砚拱手",
        lines_json="[]", duration_sec=20, emotion="calm", camera_move="static",
        asset_ids_json="[]", scene_asset_id=None, shot_size="中景",
        character_action="", lighting_and_atmosphere="暖金侧光",
        audio_effects="", shot_language_json="{}", staging="{}", eyeline="{}",
        image_path=None, image_status="pending", video_path=None,
        video_status="pending", video_task_id=None, audio_path=None,
        drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _lines(*entries: tuple[int, str]) -> str:
    return json.dumps(
        [{"speaker_asset_id": sp, "text": text, "emotion": "calm"} for sp, text in entries],
        ensure_ascii=False,
    )


def _dialogue_assets() -> dict:
    # 沈砚=焦点（asset_ids 第一个），皇帝=对话对象
    return {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝")}


def _dialogue_shot(**kw) -> SimpleNamespace:
    base = dict(
        asset_ids_json="[10, 11]",
        lines_json=_lines((10, "臣请陛下收回成命。"), (11, "朕要亲眼看看。")),
    )
    base.update(kw)
    return _shot(**base)


def _png(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
    return str(path)


# ---------------------------------------------------------------- 1. 双人对话
def test_dialogue_first_frame_has_staging_and_eyeline(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _dialogue_shot(), _dialogue_assets(),
    )
    assert "过肩构图" in prompt
    assert "20–45" in prompt
    assert "口部无遮挡" in prompt
    assert "严禁直视镜头" in prompt
    assert "皇帝" in prompt                      # 明确的对话对象
    assert "单清晰脸防复制" in prompt
    assert "严禁同一人物复制出现" in prompt
    # 定妆图只锁身份，不继承正面朝向
    assert "定妆图仅提供五官" in prompt
    assert "不继承其正面站姿" in prompt


def test_dialogue_video_has_staging_eyeline_and_positive_continuity(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _dialogue_shot()
    prompt = video.build_video_prompt(shot, assets=_dialogue_assets())
    assert "过肩构图" in prompt
    assert "20–45" in prompt
    assert "口部无遮挡" in prompt
    assert "严禁直视镜头" in prompt
    assert "皇帝" in prompt
    # 「禁止反打」改写成可执行正句
    assert "禁止反打" not in prompt
    assert "不反打" in prompt and "不交换站位" in prompt
    assert "单清晰脸防复制" in prompt
    # 站位必须排在景别之前（避免「推近」被理解成转向观众）
    assert prompt.index("过肩构图") < prompt.index("景别")


# ---------------------------------------------------------------- 2. 多人对话
def test_multi_party_dialogue_keeps_one_clear_face():
    chars = [10, 11, 12]
    speakers = [10]
    scene_type = lang.classify_scene(chars, speakers)
    assert scene_type == "dialogue"
    staging = lang.compile_staging(scene_type, 10, chars, speakers)
    clear = [p for p in staging["participants"] if p["visibility"] == "single_clear_face"]
    assert [p["assetId"] for p in clear] == [10]
    third = next(p for p in staging["participants"] if p["assetId"] == 12)
    assert third["visibility"] == "background_silhouette"
    eyeline = lang.compile_eyeline(scene_type, staging, character_ids=chars,
                                   speaker_ids=speakers)
    assert eyeline["mode"] == "partner"
    assert eyeline["toAssetId"] in (11, 12)
    assert lang.validate_blocking(staging, eyeline, chars, speakers) == []


def test_multi_party_prompt_does_not_rotate_clear_faces(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {i: _asset(i, n) for i, n in ((10, "沈砚"), (11, "皇帝"), (12, "守符老人"))}
    shot = _shot(asset_ids_json="[10, 11, 12]",
                 lines_json=_lines((10, "臣遵旨。"), (12, "符阵已启。")))
    prompt = video.build_video_prompt(shot, assets=assets)
    assert "守符老人" in prompt and "远景剪影" in prompt
    assert "单清晰脸防复制" in prompt
    assert prompt.count("一张人脸清晰可辨") == 1


# ---------------------------------------------------------------- 3. 单人独白
def test_monologue_looks_at_object_not_camera(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {10: _asset(10, "沈砚")}
    shot = _shot(asset_ids_json="[10]", lines_json=_lines((10, "这一局，我认了。")))
    blocking = shots.shot_blocking(shot, assets)
    assert blocking["sceneType"] == "monologue"
    assert blocking["staging"]["mode"] == "single"
    assert blocking["eyeline"]["mode"] == "object"
    assert blocking["eyeline"]["direction"] == "action_target"
    assert blocking["eyeline"]["cameraContact"] == "forbidden"
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets)
    assert "单人构图" in prompt
    assert "不强行加入第二个对话角色" in prompt
    assert "20–45" in prompt and "严禁直视镜头" in prompt
    # 不虚构第二个对话对象（场景正文提到别人是剧情，不是站位）
    assert "仅以虚化的肩部" not in prompt
    assert "对话对象" not in prompt


# ---------------------------------------------------------------- 4. 纯旁白
def test_narration_has_no_lip_sync_requirement(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {10: _asset(10, "沈砚")}
    shot = _shot(asset_ids_json="[10]", lines_json=_lines((0, "万年前，天倾西北。")))
    blocking = shots.shot_blocking(shot, assets)
    assert blocking["sceneType"] == "narration"
    assert blocking["eyeline"]["mouthVisibility"] == "not_required"
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets)
    assert "旁白" in prompt
    assert "口部无遮挡" not in prompt
    assert "逐句完整说出" not in prompt
    assert "面对观众" not in prompt
    # 旁白仍受单清晰脸/防复制约束
    assert "严禁同一人物复制出现" in prompt


# ---------------------------------------------------------------- 5. 台词重试
def test_retry_hint_only_fixes_pronunciation(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _dialogue_shot()
    hint = video.dialogue_retry_hint(shot)
    assert hint.startswith("。台词完整性修正")
    assert "20–45°" in hint
    assert "不得改成正面口播或重新构图" in hint
    assert "口部无遮挡" in hint
    for banned in ("角色面向镜头", "正对观众", "摄像头", "转向镜头"):
        assert banned not in hint
    # 基础 prompt 内容原样保留：重试只是在末尾追加修正句
    base = video.build_video_prompt(shot, assets=_dialogue_assets())
    assert base in (base + hint)
    assert "过肩构图" in base + hint
    # DB 台词原样不动
    assert shot.lines_json == _lines((10, "臣请陛下收回成命。"), (11, "朕要亲眼看看。"))
    assert "臣请陛下收回成命" in hint and "朕要亲眼看看" in hint


def test_retry_hint_for_narration_does_not_demand_mouth():
    shot = _shot(lines_json=_lines((0, "万年前，天倾西北。")))
    hint = video.dialogue_retry_hint(shot)
    assert hint.startswith("。旁白完整性修正")
    assert "口部无遮挡" not in hint
    assert "20–45°" not in hint
    assert "万年前，天倾西北" in hint


def test_retry_hint_empty_without_lines():
    assert video.dialogue_retry_hint(_shot(lines_json="[]")) == ""


# ---------------------------------------------------------------- 6. 老数据 {}
def test_legacy_empty_blocking_compiles_legal_defaults(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = _dialogue_assets()
    shot = _dialogue_shot(staging="{}", eyeline="{}", shot_language_json="{}")
    blocking = shots.shot_blocking(shot, assets)
    assert blocking["staging"] and blocking["eyeline"]
    assert lang.validate_blocking(
        blocking["staging"], blocking["eyeline"], [10, 11], [10, 11]) == []
    # 首帧与视频都能产出，不抛异常
    assert "过肩构图" in shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets)
    assert "过肩构图" in video.build_video_prompt(shot, assets=assets)
    # 无 asset 表信息时也不能抛（只按 speaker 分类）
    no_assets = _shot(asset_ids_json="[10]", lines_json=_lines((10, "走。")))
    assert video.build_video_prompt(no_assets, assets=None)


def test_legacy_language_gets_blocking_without_gvlm():
    normalized = lang.build_legacy_language(
        {"scene_desc": "沈砚与皇帝对视", "camera_move": "static",
         "duration_sec": 20, "lines": [{"text": "臣遵旨。", "speaker_asset_id": 10}]},
        character_ids=[10, 11],
    )
    assert normalized["staging"]["mode"] == "over_shoulder"
    assert normalized["eyeline"]["mode"] == "partner"
    assert lang.validate_blocking(
        normalized["staging"], normalized["eyeline"], [10, 11], [10]) == []


# ---------------------------------------------------------------- 7. 非法值
def test_illegal_staging_and_eyeline_are_downgraded():
    chars = [10, 11]
    speakers = [10]
    bad_staging = {
        "mode": "over_shoulder", "focusAssetId": 10, "continuity": "keep_relative_positions",
        "participants": [
            {"assetId": 10, "screenPosition": "right_middle", "bodyFacing": "camera",
             "visibility": "single_clear_face"},
            {"assetId": 11, "screenPosition": "left_foreground", "bodyFacing": "right",
             "visibility": "single_clear_face"},
            {"assetId": 99, "screenPosition": "left_middle", "bodyFacing": "left",
             "visibility": "single_clear_face"},
        ],
    }
    staging = lang.compile_staging("dialogue", 10, chars, speakers, existing=bad_staging)
    ids = [p["assetId"] for p in staging["participants"]]
    assert 99 not in ids                       # 未知资产被剔除
    assert staging["participants"][0]["bodyFacing"] != "camera"
    clear = [p for p in staging["participants"] if p["visibility"] == "single_clear_face"]
    assert len(clear) == 1 and clear[0]["assetId"] == 10

    bad_eyeline = {
        "mode": "partner", "fromAssetId": 10, "toAssetId": 10,
        "direction": "screen_right", "faceTurnDegrees": 70,
        "cameraContact": "allowed", "mouthVisibility": "unobstructed",
    }
    eyeline = lang.compile_eyeline("dialogue", staging, existing=bad_eyeline,
                                   character_ids=chars, speaker_ids=speakers)
    assert eyeline["toAssetId"] == 11          # 不能指向自己
    assert eyeline["direction"] == "screen_left"
    assert eyeline["cameraContact"] == "forbidden"
    assert 20 <= eyeline["faceTurnDegrees"] <= 45
    assert lang.validate_blocking(staging, eyeline, chars, speakers) == []


def test_validate_blocking_rejects_each_contract_violation():
    st = lang.default_staging("dialogue", 10, [10, 11], [10])
    ey = lang.default_eyeline("dialogue", st)
    assert lang.validate_blocking(st, ey, [10, 11], [10]) == []
    # partner 指向自己
    bad = dict(ey, toAssetId=10)
    assert any("对话对象不能是焦点自己" in e
               for e in lang.validate_blocking(st, bad, [10, 11], [10]))
    # 左右矛盾
    bad = dict(ey, direction="screen_right")
    assert any("左右位置矛盾" in e for e in lang.validate_blocking(st, bad, [10, 11], [10]))
    # 角度 >60
    bad = dict(ey, faceTurnDegrees=70)
    assert any("20–45" in e or "60" in e for e in lang.validate_blocking(st, bad, [10, 11], [10]))
    # 未知资产
    bad_st = json.loads(json.dumps(st))
    bad_st["participants"].append({"assetId": 99, "screenPosition": "background",
                                   "bodyFacing": "away",
                                   "visibility": "background_silhouette"})
    assert any("未知资产 99" in e
               for e in lang.validate_blocking(bad_st, ey, [10, 11], [10]))
    # 两张清晰脸
    bad_st = json.loads(json.dumps(st))
    bad_st["participants"][1]["visibility"] = "single_clear_face"
    assert any("多张清晰人脸" in e for e in lang.validate_blocking(bad_st, ey, [10, 11], [10]))


def test_illegal_values_never_reach_prompt(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {10: _asset(10, "沈砚"), 11: _asset(11, "皇帝")}
    shot = _dialogue_shot(
        staging=json.dumps({
            "mode": "over_shoulder", "focusAssetId": 10,
            "continuity": "keep_relative_positions",
            "participants": [
                {"assetId": 10, "screenPosition": "right_middle",
                 "bodyFacing": "camera", "visibility": "single_clear_face"},
                {"assetId": 77, "screenPosition": "left_foreground",
                 "bodyFacing": "right", "visibility": "shoulder_back_blurred"},
            ],
        }),
        eyeline=json.dumps({
            "mode": "partner", "fromAssetId": 10, "toAssetId": 10,
            "direction": "screen_right", "faceTurnDegrees": 88,
            "cameraContact": "allowed", "mouthVisibility": "unobstructed",
        }),
    )
    prompt = video.build_video_prompt(shot, assets=assets)
    assert "88°" not in prompt and "70°" not in prompt
    assert "身体正面朝镜头" not in prompt
    assert "单清晰脸防复制" in prompt
    assert "20–45" in prompt


# ---------------------------------------------------------------- 8. 参考图顺序
def test_dialogue_ref_order_focus_scene_then_prop(tmp_path):
    assets = {
        10: _asset(10, "沈砚", image_path=_png(tmp_path, "focus.png")),
        11: _asset(11, "皇帝", image_path=_png(tmp_path, "partner.png")),
        100: _asset(100, "金銮殿", kind="scene", image_path=_png(tmp_path, "scene.png")),
        20: _asset(20, "玉符", kind="prop", image_path=_png(tmp_path, "prop.png")),
    }
    shot = _dialogue_shot(scene_asset_id=100, asset_ids_json="[10, 11, 20]")
    refs, manifest = shots.ref_images_and_manifest(
        shot, assets, drama_id="d1", aspect="9:16")
    sources = [m["source"] for m in manifest]
    ids = [m["asset_id"] for m in manifest]
    assert sources[0] == "character" and ids[0] == 10     # 焦点第一
    assert "scene" in sources                              # 主场景必须在
    assert 11 not in ids                                   # 非焦点正面图不进参考
    assert len(refs) == len(manifest)


def test_dialogue_ref_order_skips_incompatible_prev_shot(tmp_path):
    assets = {
        10: _asset(10, "沈砚", image_path=_png(tmp_path, "focus.png")),
        11: _asset(11, "皇帝", image_path=_png(tmp_path, "partner.png")),
    }
    # 上一镜把左右位置反过来（焦点在左侧）：不兼容，跳过
    prev = _dialogue_shot(
        idx=0, image_path=_png(tmp_path, "prev.png"), image_status="ready",
        staging=json.dumps({
            "mode": "over_shoulder", "focusAssetId": 10,
            "continuity": "keep_relative_positions",
            "participants": [
                {"assetId": 10, "screenPosition": "left_middle",
                 "bodyFacing": "right", "visibility": "single_clear_face"},
                {"assetId": 11, "screenPosition": "right_foreground",
                 "bodyFacing": "left", "visibility": "shoulder_back_blurred"},
            ],
        }),
    )
    shot = _dialogue_shot()
    order = shots._ref_order(shot, assets, prev)
    assert "prev_shot" not in [x[0] for x in order]


def test_dialogue_ref_order_keeps_compatible_prev_shot(tmp_path):
    assets = {
        10: _asset(10, "沈砚", image_path=_png(tmp_path, "focus.png")),
        11: _asset(11, "皇帝", image_path=_png(tmp_path, "partner.png")),
    }
    prev = _dialogue_shot(idx=0, image_path=_png(tmp_path, "prev.png"),
                          image_status="ready")
    order = shots._ref_order(_dialogue_shot(idx=1), assets, prev)
    assert [x[0] for x in order] == ["character", "prev_shot"]


# ---------------------------------------------------------------- 9. 拆段
def test_slice_language_keeps_blocking_unchanged():
    rows = [
        {"shot_size": "中景", "duration_sec": 10.0, "plot": "", "action": "拱手",
         "emotion": "calm", "lighting": "暖金侧光", "audio": "", "scene_tags": [],
         "dialogue": "", "staging": {}, "eyeline": {}},
        {"shot_size": "中景", "duration_sec": 10.0, "plot": "", "action": "抬眼",
         "emotion": "calm", "lighting": "暖金侧光", "audio": "", "scene_tags": [],
         "dialogue": "", "staging": {}, "eyeline": {}},
    ]
    base = lang.compile_scene_language(
        scene_no="1-1", rows=rows,
        db_lines=[{"text": "臣遵旨。", "speaker_asset_id": 10}],
        duration_sec=20, character_ids=[10, 11],
    )
    first = lang.slice_language(base, 0, 10, is_first_part=True)
    second = lang.slice_language(base, 10, 20, is_first_part=False)
    assert first["staging"] == second["staging"] == base["staging"]
    assert first["eyeline"] == second["eyeline"] == base["eyeline"]
    assert first["staging"] is not base["staging"]   # 深拷贝，避免互相污染


# ---------------------------------------------------------------- 10. 负向契约
def test_no_legacy_negative_phrases_in_source():
    banned = ("其他在场人物一律虚化", "只留背影或剪影", "角色面向镜头")
    for name in ("shots.py", "video.py", "prompts.py", "shot_language.py", "schemas.py"):
        text = (APP_DIR / "services" / "drama" / name).read_text(encoding="utf-8")
        for phrase in banned:
            assert phrase not in text, f"{name} 仍含旧负向措辞：{phrase}"


def test_prompt_version_bumped_for_director_cache():
    assert lang.PROMPT_VERSION == "w229-sixline-1"


def test_normalize_keeps_blocking_and_director_prompt_exposes_ids():
    rows = lang.normalize_libtv_rows([{
        "plotDescription": "场号1-1｜皇帝端坐",
        "shotSize": "中景", "durationSeconds": 12, "characterAction": "端坐",
        "emotion": "calm", "lightingAndAtmosphere": "暖金侧光", "audioEffects": "",
        "dialogue": "", "videoMotionPrompt": "固定机位",
        "staging": {"mode": "over_shoulder", "focusAssetId": 10,
                    "participants": [], "continuity": "keep_relative_positions"},
        "eyeline": {"mode": "partner", "fromAssetId": 10, "toAssetId": 11,
                    "direction": "screen_left", "faceTurnDegrees": 35,
                    "allowedRangeDegrees": [20, 45], "cameraContact": "forbidden",
                    "mouthVisibility": "unobstructed"},
    }])["scenes"]["1-1"]
    assert rows[0]["staging"]["mode"] == "over_shoulder"
    assert rows[0]["eyeline"]["toAssetId"] == 11

    project = SimpleNamespace(title="千秋契")
    scenes = [SceneBlock(scene_no="1-1", content="金銮殿", characters=[10, 11])]
    specs = [ShotSpec(idx=1, scene_no="1-1", asset_ids=[10, 11], duration_sec=12,
                      scene_desc="皇帝端坐",
                      lines=[ShotLine(speaker_asset_id=11, text="朕要亲眼看看。")])]
    prompt = lang.build_director_prompt(project, 1, "第一集", scenes, specs)
    assert "staging" in prompt and "eyeline" in prompt
    assert "画面资产id=[10, 11]" in prompt
    assert "非零speaker=[11]" in prompt
    assert "20–45" in prompt


# ---------------------------------------------------------------- 场景分档
@pytest.mark.parametrize(("chars", "speakers", "expected"), [
    ([10, 11], [10], "dialogue"),
    ([10, 11], [10, 11], "dialogue"),
    ([10], [10, 11], "dialogue"),      # 画外第二说话人 → 仍是对白场
    ([10], [10], "monologue"),
    ([10], [], "action"),
    ([10], [0], "narration"),
    ([], [0], "narration"),
])
def test_classify_scene_matrix(chars, speakers, expected):
    assert lang.classify_scene(chars, speakers) == expected


# ---------------------------------------------------------------- 落库/迁移
def test_language_columns_project_blocking():
    normalized = lang.compile_scene_language(
        scene_no="1-1",
        rows=[{"shot_size": "中景", "duration_sec": 20.0, "plot": "", "action": "拱手",
               "emotion": "calm", "lighting": "暖光", "audio": "", "scene_tags": [],
               "dialogue": "", "staging": {}, "eyeline": {}}],
        db_lines=[{"text": "臣遵旨。", "speaker_asset_id": 10}],
        duration_sec=20, character_ids=[10, 11],
    )
    cols = script._language_columns(normalized, {})
    assert cols["staging"]["mode"] == "over_shoulder"
    assert cols["eyeline"]["toAssetId"] == 11
    assert cols["shot_language"]["normalized"]["staging"] == cols["staging"]


def test_shots_for_persist_carries_blocking(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    specs = [ShotSpec(idx=1, scene_no="1-1", scene_desc="金銮殿", duration_sec=12,
                      asset_ids=[10, 11], scene_asset_id=100,
                      lines=[ShotLine(speaker_asset_id=10, text="臣遵旨。")])]
    result = SimpleNamespace(shots=specs, scenes=[SceneBlock(
        scene_no="1-1", content="金銮殿", characters=[10, 11])])
    rows = script.shots_for_persist(result, character_ids={10, 11})
    assert len(rows) == 1
    assert rows[0].staging["mode"] == "over_shoulder"
    assert rows[0].eyeline["mode"] == "partner"
    assert rows[0].shot_language["normalized"]["staging"] == rows[0].staging


async def test_old_db_adds_staging_eyeline_columns_idempotently(
    _isolate_data_dir, db_session,
):
    """把两列退回旧形态后连续跑迁移：自动补列、老行读回 {}、重复执行不报错。"""
    for col in ("staging", "eyeline"):
        try:
            await db_session.execute(text(f"ALTER TABLE drama_shots DROP COLUMN {col}"))
        except Exception:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
            pytest.skip("sqlite 不支持 DROP COLUMN，跳过旧库列迁移回归")
    await db_session.commit()

    await init_db()
    await init_db()   # 幂等

    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    factory = get_session_factory()
    async with factory() as s:
        cols = {
            row[1] for row in
            (await s.execute(text("PRAGMA table_info(drama_shots)"))).all()
        }
        assert {"staging", "eyeline"} <= cols
    # 新列默认值能让老行读回 '{}'（不迁移旧数据，不重跑旧产物）
    from backend.app.db.models import DramaShot
    async with factory() as s:
        s.add(DramaProject(id="dold", title="旧项目"))
        await s.flush()
        from backend.app.db.models import DramaEpisode
        s.add(DramaEpisode(id="eold", drama_id="dold", idx=1, title="旧集"))
        await s.flush()
        s.add(DramaShot(drama_id="dold", episode_id="eold", idx=1, scene_desc="旧镜"))
        await s.flush()
        shot = (await s.execute(
            text("SELECT staging, eyeline FROM drama_shots WHERE drama_id='dold'")
        )).one()
    assert shot[0] == "{}" and shot[1] == "{}"

def test_llm_staging_survives_merge_without_director_rows(monkeypatch):
    """SCRIPT_PROMPT 直接给出的 staging/eyeline 在无 GVLM 时也要生效（并校验降级）。"""
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    spec = ShotSpec(
        idx=1, scene_no="1-1", scene_desc="金銮殿", duration_sec=12,
        asset_ids=[10, 11], scene_asset_id=100,
        lines=[ShotLine(speaker_asset_id=10, text="臣遵旨。")],
        staging={"mode": "side_profile", "focusAssetId": 11,
                 "participants": [
                     {"assetId": 11, "screenPosition": "left_middle",
                      "bodyFacing": "right", "visibility": "single_clear_face"},
                     {"assetId": 10, "screenPosition": "right_foreground",
                      "bodyFacing": "left", "visibility": "shoulder_back_blurred"},
                 ],
                 "continuity": "keep_relative_positions"},
        eyeline={"mode": "partner", "fromAssetId": 11, "toAssetId": 10,
                 "direction": "screen_right", "faceTurnDegrees": 30,
                 "allowedRangeDegrees": [20, 45], "cameraContact": "forbidden",
                 "mouthVisibility": "unobstructed"},
    )
    result = SimpleNamespace(shots=[spec], scenes=[SceneBlock(
        scene_no="1-1", content="金銮殿", characters=[10, 11])])
    rows = script.shots_for_persist(result, character_ids={10, 11})
    assert len(rows) == 1
    # HITL/LLM 指定的焦点被保留（不是默认的 asset_ids 第一个）
    assert rows[0].staging["focusAssetId"] == 11
    assert rows[0].staging["mode"] == "side_profile"
    assert rows[0].eyeline["toAssetId"] == 10
    assert lang.validate_blocking(rows[0].staging, rows[0].eyeline, [10, 11], [10]) == []


def test_shot_mode_persist_carries_llm_blocking(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    spec = ShotSpec(
        idx=1, scene_no="1-1", scene_desc="擂台", duration_sec=8,
        asset_ids=[10, 11], lines=[ShotLine(speaker_asset_id=10, text="站起来")],
        staging={"mode": "over_shoulder", "focusAssetId": 10,
                 "participants": [
                     {"assetId": 10, "screenPosition": "right_middle",
                      "bodyFacing": "left", "visibility": "single_clear_face"},
                     {"assetId": 11, "screenPosition": "left_foreground",
                      "bodyFacing": "right", "visibility": "shoulder_back_blurred"},
                 ],
                 "continuity": "keep_relative_positions"},
        eyeline={"mode": "partner", "fromAssetId": 10, "toAssetId": 11,
                 "direction": "screen_left", "faceTurnDegrees": 35,
                 "allowedRangeDegrees": [20, 45], "cameraContact": "forbidden",
                 "mouthVisibility": "unobstructed"},
    )
    result = SimpleNamespace(shots=[spec], scenes=[SceneBlock(
        scene_no="1-1", content="擂台", characters=[10, 11])])
    rows = script.shots_for_persist(result, character_ids={10, 11})
    assert rows[0].staging["mode"] == "over_shoulder"
    assert rows[0].eyeline["toAssetId"] == 11
    assert rows[0].shot_language["normalized"]["staging"] == rows[0].staging


def test_director_prompt_includes_character_names():
    project = SimpleNamespace(title="千秋契")
    scenes = [SceneBlock(scene_no="1-1", content="金銮殿", characters=[10, 11])]
    specs = [ShotSpec(idx=1, scene_no="1-1", asset_ids=[10, 11], duration_sec=12,
                      scene_desc="对视",
                      lines=[ShotLine(speaker_asset_id=10, text="臣遵旨。")])]
    prompt = lang.build_director_prompt(
        project, 1, "第一集", scenes, specs,
        character_names={10: "沈砚", 11: "皇帝"})
    assert "沈砚" in prompt and "皇帝" in prompt
    assert "画面资产id=[10, 11]" in prompt


def test_compile_scene_language_accepts_explicit_blocking():
    out = lang.compile_scene_language(
        scene_no="1-1",
        rows=[{"shot_size": "中景", "duration_sec": 12.0, "plot": "", "action": "对视",
               "emotion": "calm", "lighting": "暖光", "audio": "", "scene_tags": [],
               "dialogue": "", "staging": {}, "eyeline": {}}],
        db_lines=[{"text": "臣遵旨。", "speaker_asset_id": 10}],
        duration_sec=12, character_ids=[10, 11],
        existing_staging={
            "mode": "side_profile", "focusAssetId": 11,
            "participants": [
                {"assetId": 11, "screenPosition": "right_middle",
                 "bodyFacing": "left", "visibility": "single_clear_face"},
                {"assetId": 10, "screenPosition": "offscreen_left",
                 "bodyFacing": "right", "visibility": "offscreen"},
            ],
            "continuity": "keep_relative_positions",
        },
        existing_eyeline={"mode": "partner", "fromAssetId": 11, "toAssetId": 10},
    )
    assert out["staging"]["mode"] == "side_profile"
    assert out["staging"]["focusAssetId"] == 11
    assert out["eyeline"]["toAssetId"] == 10
    assert lang.validate_blocking(out["staging"], out["eyeline"], [10, 11], [10]) == []


def test_cross_space_dialogue_can_be_single_with_offscreen_voice():
    """隔空传音/两地交叉：LLM 给 mode=single + offscreen 对象时不得被强行改成同框过肩。"""
    chars = [27, 28]
    speakers = [27, 28]
    existing = {
        "mode": "single", "focusAssetId": 27,
        "participants": [
            {"assetId": 27, "screenPosition": "center_middle",
             "bodyFacing": "action_target", "visibility": "single_clear_face"},
            {"assetId": 28, "screenPosition": "offscreen_left",
             "bodyFacing": "right", "visibility": "offscreen"},
        ],
        "continuity": "keep_relative_positions",
    }
    staging = lang.compile_staging("dialogue", 27, chars, speakers, existing=existing)
    assert staging["mode"] == "single"
    assert not any(p["visibility"] == "shoulder_back_blurred"
                   for p in staging["participants"])
    eyeline = lang.compile_eyeline("dialogue", staging, character_ids=chars,
                                   speaker_ids=speakers)
    assert eyeline["mode"] == "partner" or eyeline["mode"] == "offscreen"
    assert eyeline.get("toAssetId") in (None, 28)
    prompt = lang.render_blocking_parts(staging, eyeline, {27: "齐衍", 28: "慕真人"})
    assert "单人构图" in prompt["staging"]
    assert "过肩" not in prompt["staging"]

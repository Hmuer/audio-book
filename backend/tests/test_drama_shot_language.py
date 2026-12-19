"""W86 镜头语言：编译规则 + LibTV GVLM/CVLM 降级 + 落库。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.app.services.drama import shot_language as lang


def _row(scene, size, dur, action, *, lighting="暖金侧光，光向不变", audio="低频环境底",
         dialogue="", camera="推镜头", plot="画面"):
    return {
        "plotDescription": f"场号{scene}｜{plot}",
        "shotSize": size, "durationSeconds": dur, "characterAction": action,
        "lightingAndAtmosphere": lighting, "audioEffects": audio,
        "dialogue": dialogue, "videoMotionPrompt": camera,
    }


def _lines(*texts):
    return [{"text": t, "speaker_asset_id": 1, "emotion": "calm"} for t in texts]


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------

def test_normalize_requires_scene_prefix_and_aliases():
    rows = [
        _row("1-1", "大全景", 4, "站立"),
        {"plotDescription": "无场号", "shotSize": "中景", "durationSeconds": 3},
        _row("1-1", "中近景", 4, "抬眼"),
    ]
    out = lang.normalize_libtv_rows(rows)
    assert len(out["scenes"]["1-1"]) == 2
    assert out["scenes"]["1-1"][0]["shot_size"] == "全景"   # 大全景归一
    assert out["scenes"]["1-1"][1]["shot_size"] == "中景"   # 中近景归一
    assert any("缺场号" in w for w in out["warnings"])


# ---------------------------------------------------------------------------
# 场1：连续推近，最多两个动作
# ---------------------------------------------------------------------------

def test_scene1_compiles_continuous_push_and_two_actions():
    rows = lang.normalize_libtv_rows([
        _row("1-1", "全景", 4.5, "沈砚独立殿中"),
        _row("1-1", "中景", 4.5, "朝臣纹丝不动"),
        _row("1-1", "近景", 4.5, "沈砚抬眼"),
        _row("1-1", "近景", 4.5, "皇帝前倾"),
    ])["scenes"]["1-1"]
    out = lang.compile_scene_language(
        scene_no="1-1", rows=rows, db_lines=_lines("朕要亲眼看看。"), duration_sec=18,
        camera_hint="push_in", scene_desc="金銮殿大全景",
    )
    route = out["shotSizeRoute"]
    assert route[0]["shotSize"] == "全景"
    assert route[-1]["shotSize"] in ("近景", "中景")
    assert len(route) <= 3
    orders = [lang.SHOT_SIZE_ORDER[r["shotSize"]] for r in route]
    assert orders == sorted(orders, reverse=True), orders  # 单调推近
    assert out["cameraPlan"]["cameraMove"] == "push_in"
    assert len(out["characterAction"]) <= 2
    assert out["fixedShotSize"] is False

    rendered = lang.render_video_parts(out, _lines("朕要亲眼看看。"), 18)
    assert "推近" in rendered["camera_phrases"]
    for banned in ("跳切到", "反打", "新机位"):
        assert banned not in rendered["shot_size_route"] + rendered["camera_phrases"]


# ---------------------------------------------------------------------------
# 场4：固定中景，删除推镜
# ---------------------------------------------------------------------------

def test_scene4_static_microexpression_stays_fixed():
    rows = lang.normalize_libtv_rows([
        _row("1-4", "全景", 5, "皇帝端坐", camera="缓慢推近"),
        _row("1-4", "中景", 5, "食指轻敲扶手", camera="推近"),
        _row("1-4", "近景", 4, "嘴角微扬", camera="推近"),
    ])["scenes"]["1-4"]
    out = lang.compile_scene_language(
        scene_no="1-4", rows=rows, db_lines=_lines("画格子？"),
        duration_sec=14, camera_hint="static", scene_desc="中近景：皇帝单人端坐",
    )
    assert out["fixedShotSize"] is True
    assert out["shotSizeRoute"] == [{
        "startSec": 0, "endSec": 14, "shotSize": "中景",
        "purpose": "固定景别 · 同一连续表演",
    }]
    assert out["cameraPlan"]["cameraMove"] == "static"
    assert len(out["characterAction"]) == 1
    rendered = lang.render_video_parts(out, _lines("画格子？"), 14)
    text = rendered["shot_size_route"] + rendered["camera_phrases"]
    assert "推近" not in text and "全景" not in text and "推镜" not in text


def test_oscillation_and_too_many_changes_fall_back_fixed():
    rows = lang.normalize_libtv_rows([
        _row("1-1", "全景", 3, "A"), _row("1-1", "近景", 3, "B"),
        _row("1-1", "全景", 3, "C"), _row("1-1", "近景", 3, "D"),
        _row("1-1", "中景", 3, "E"), _row("1-1", "特写", 3, "F"),
    ])["scenes"]["1-1"]
    out = lang.compile_scene_language(
        scene_no="1-1", rows=rows, db_lines=[], duration_sec=18,
        camera_hint="push_in", scene_desc="",
    )
    assert out["fixedShotSize"] is True
    assert len(out["shotSizeRoute"]) == 1


# ---------------------------------------------------------------------------
# 台词权威 / 首帧不含未来动作 / 降级
# ---------------------------------------------------------------------------

def test_gvlm_dialogue_never_overrides_db_and_unmatched_not_used():
    rows = lang.normalize_libtv_rows([
        _row("1-1", "全景", 18, "站立", dialogue="皇帝：改过的台词"),
    ])["scenes"]["1-1"]
    db_lines = _lines("原始台词")
    out = lang.compile_scene_language(
        scene_no="1-1", rows=rows, db_lines=db_lines, duration_sec=18,
        camera_hint="static", scene_desc="大全景",
    )
    assert out["dialogueDelivery"] == []          # 模糊/改写一律不对齐
    rendered = lang.render_video_parts(out, db_lines, 18)
    assert "原始台词" in rendered["dialogue_timeline"]
    assert "改过的台词" not in rendered["dialogue_timeline"]


def test_first_frame_excludes_future_actions():
    rows = lang.normalize_libtv_rows([
        _row("1-1", "全景", 8, "沈砚独立殿中"),
        _row("1-1", "近景", 10, "结尾抬眼"),
    ])["scenes"]["1-1"]
    out = lang.compile_scene_language(
        scene_no="1-1", rows=rows, db_lines=[], duration_sec=18,
        camera_hint="push_in", scene_desc="",
    )
    first = lang.render_first_frame_parts(out)
    assert "抬眼" not in first["action"]
    assert first["shot_size"] == "全景"


def test_legacy_builder_always_returns_promptable_structure():
    out = lang.build_legacy_language(SimpleNamespace(
        scene_desc="金銮殿大全景：沈砚独立殿中", camera_move="push_in",
        duration_sec=18, lines=[],
    ))
    assert out["shotSizeRoute"]
    assert out["cameraPlan"]["cameraMove"] in ("push_in", "static")
    rendered = lang.render_video_parts(out, [], 18)
    assert rendered["shot_size_route"] and rendered["camera_phrases"]


# ---------------------------------------------------------------------------
# fake CLI：GVLM 正常 / 畸形 CVLM 修复 / 全失败降级
# ---------------------------------------------------------------------------

_FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
state_dir = pathlib.Path(os.environ["FAKE_LIBTV_STATE"])
calls = state_dir / "calls.txt"
n = int(calls.read_text()) if calls.exists() else 0
if args[:2] == ["project", "create"]:
    print(json.dumps({"status": "success", "uuid": "a" * 32})); sys.exit(0)
if args[:2] == ["project", "list"]:
    print(json.dumps({"projectMetaList": [{"uuid": "a" * 32}]})); sys.exit(0)
if args[:2] == ["account", "info"]:
    print(json.dumps({"user": {}, "activeAccount": {}})); sys.exit(0)
if args[:2] == ["node", "create"]:
    calls.write_text(str(n + 1))
    mode = os.environ.get("FAKE_GVLM_MODE", "good")
    if os.environ.get("FAKE_GVLM_SLEEP"):
        import time; time.sleep(float(os.environ["FAKE_GVLM_SLEEP"]))
    if mode == "bad_then_good" and n == 0:
        rows = [{"plotDescription": "no scene", "shotSize": "??"}]
    elif mode == "always_bad":
        rows = [{"plotDescription": "no scene", "shotSize": "??"}]
    else:
        rows = json.loads((state_dir / "rows.json").read_text(encoding="utf-8"))
    (state_dir / (args[2] + ".json")).write_text(json.dumps({"data": {"rows": rows}}), encoding="utf-8")
    print(json.dumps({"status": "success"})); sys.exit(0)
if args and args[0] == "node":
    path = state_dir / (args[1] + ".json")
    print(path.read_text(encoding="utf-8")); sys.exit(0)
sys.exit(0)
'''


@pytest.fixture()
def fake_cli(tmp_path, monkeypatch):
    path = tmp_path / "libtv"
    path.write_text(_FAKE, encoding="utf-8")
    path.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("FAKE_LIBTV_STATE", str(state))
    rows = [
        _row("1-1", "全景", 4.5, "沈砚独立殿中"),
        _row("1-1", "中景", 4.5, "朝臣静立"),
        _row("1-1", "近景", 4.5, "沈砚抬眼"),
        _row("1-4", "全景", 5, "皇帝端坐"),
        _row("1-4", "中景", 5, "敲扶手"),
    ]
    (state / "rows.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    from backend.app.core.config import settings
    monkeypatch.setattr(settings, "LIBTV_CLI_PATH", str(path))
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)
    # W377：默认通道改为 llm；这些用例验证的是 LibTV GVLM/CVLM CLI 路径 → 显式 opt-in
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS", 30)
    return state


async def _seed_project(db_session, pid="dlang"):
    from backend.app.db.models import DramaProject
    db_session.add(DramaProject(id=pid, title="镜头语言"))
    await db_session.commit()
    return pid


def _script_obj():
    scenes = [
        SimpleNamespace(scene_no="1-1", content="金銮殿大全景，沈砚独立殿中"),
        SimpleNamespace(scene_no="1-4", content="中近景：皇帝单人端坐"),
    ]
    shots = [
        SimpleNamespace(idx=1, scene_no="1-1", duration_sec=18, camera_move="push_in",
                        scene_desc="金銮殿大全景", lines=[SimpleNamespace(text="朕要亲眼看看")]),
        SimpleNamespace(idx=2, scene_no="1-4", duration_sec=14, camera_move="static",
                        scene_desc="中近景：皇帝端坐", lines=[SimpleNamespace(text="画格子？")]),
    ]
    return scenes, shots


@pytest.mark.asyncio
async def test_enhance_episode_uses_gvlm_rows(_isolate_data_dir, db_session, fake_cli):
    pid = await _seed_project(db_session)
    scenes, shots = _script_obj()
    result = await lang.enhance_episode(SimpleNamespace(id=pid, title="t"), None, 1, "第1集",
                                        scenes, shots)
    assert set(result) == {"1-1", "1-4"}
    assert result["1-1"]["source"]["status"] in ("success", "partial")
    assert result["1-1"]["normalized"]["cameraPlan"]["cameraMove"] == "push_in"
    assert result["1-4"]["normalized"]["fixedShotSize"] is True


@pytest.mark.asyncio
async def test_enhance_episode_repairs_malformed_once(
    _isolate_data_dir, db_session, fake_cli, monkeypatch,
):
    monkeypatch.setenv("FAKE_GVLM_MODE", "bad_then_good")
    pid = await _seed_project(db_session, "dlang_bad")
    scenes, shots = _script_obj()
    result = await lang.enhance_episode(SimpleNamespace(id=pid, title="t"), None, 1, "第1集",
                                        scenes, shots)
    assert result["1-1"]["normalized"]["shotSizeRoute"]
    calls = int((fake_cli / "calls.txt").read_text())
    assert calls == 2  # GVLM 一次 + CVLM 修复一次


@pytest.mark.asyncio
async def test_enhance_episode_falls_back_without_raising(
    _isolate_data_dir, db_session, fake_cli, monkeypatch,
):
    monkeypatch.setenv("FAKE_GVLM_MODE", "always_bad")
    pid = await _seed_project(db_session, "dlang_fail")
    scenes, shots = _script_obj()
    result = await lang.enhance_episode(SimpleNamespace(id=pid, title="t"), None, 1, "第1集",
                                        scenes, shots)
    # 畸形且修复也畸形 → 没有可用场，返回空，调用方走 legacy
    assert result == {} or all(not v["normalized"].get("shotSizeRoute") for v in result.values())


@pytest.mark.asyncio
async def test_enhance_episode_timeout_returns_empty(
    _isolate_data_dir, db_session, fake_cli, monkeypatch,
):
    from backend.app.core.config import settings
    monkeypatch.setenv("FAKE_GVLM_SLEEP", "5")
    monkeypatch.setattr(settings, "DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS", 1)
    pid = await _seed_project(db_session, "dlang_timeout")
    scenes, shots = _script_obj()
    result = await lang.enhance_episode(SimpleNamespace(id=pid, title="t"), None, 1, "第1集",
                                        scenes, shots)
    assert result == {}


# ---------------------------------------------------------------------------
# 合并/落库
# ---------------------------------------------------------------------------

def test_merge_uses_director_and_keeps_one_shot_per_scene():
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )
    from backend.app.services.drama.script import merge_shots_to_scenes

    shots = [
        ShotSpec(idx=i, scene_no="1-1", duration_sec=4, camera_move="push_in",
                 scene_desc=f"镜{i}", lines=[ShotLine(text="台词")] if i == 1 else [])
        for i in range(1, 5)
    ]
    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=16, beats=["起", "承", "转"],
        scenes=[SceneBlock(scene_no="1-1", characters=[1], time="日", content="金銮殿")],
        shots=shots,
    )
    result._director = {
        "1-1": {
            "rows": lang.normalize_libtv_rows([
                _row("1-1", "全景", 4, "站"), _row("1-1", "中景", 4, "看"),
                _row("1-1", "近景", 4, "抬眼"), _row("1-1", "近景", 4, "定"),
            ])["scenes"]["1-1"],
            "source": {"provider": "libtv", "status": "success"},
            "requestHash": "sha256:x",
            "raw": [],
            "warnings": [],
        }
    }
    merged = merge_shots_to_scenes(result)
    assert len(merged) == 1
    assert merged[0].shot_size == "全景"
    assert merged[0].shot_language["normalized"]["shotSizeRoute"]
    assert merged[0].shot_language["source"]["status"] == "success"
    assert merged[0].camera_move == "push_in"


@pytest.mark.asyncio
async def test_persist_script_writes_shot_language_columns(_isolate_data_dir, db_session, monkeypatch):
    from sqlalchemy import select

    from backend.app.core.config import settings
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.services import drama as drama_service
    from backend.app.services.drama import script as script_mod
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    project, _ = await drama_service.create_drama_project(
        db_session, owner_user_id=1, title="落库", episodes_target=1,
    )
    pid = project.id
    await db_session.commit()
    ep = (await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == pid)
    )).scalars().first()
    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=5, beats=["起", "承", "转"],
        scenes=[SceneBlock(scene_no="1-1", characters=[1], time="日", content="金銮殿")],
        shots=[ShotSpec(idx=1, scene_no="1-1", duration_sec=5,
                        shotSize="全景", characterAction="站立",
                        sceneTags=["金銮殿"], lightingAndAtmosphere="暖金侧光",
                        audioEffects="环境底", lines=[ShotLine(text="台词")])],
    )
    ep_id = ep.id
    await script_mod.persist_script(pid, 1, ep_id, result)
    db_session.expire_all()
    row = (await db_session.execute(
        select(DramaShot).where(DramaShot.episode_id == ep_id)
    )).scalars().first()
    assert row.shot_size == "全景"
    assert row.character_action == "站立"
    assert json.loads(row.scene_tags) == ["金銮殿"]
    assert row.lighting_and_atmosphere == "暖金侧光"
    assert json.loads(row.shot_language_json).get("schemaVersion") == 1


def test_migration_adds_shot_language_columns(tmp_path):
    from sqlalchemy import create_engine, text

    from backend.app.db import session as sessmod

    eng = create_engine(f"sqlite:///{tmp_path / 'legacy4.db'}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drama_shots (id INTEGER PRIMARY KEY, drama_id VARCHAR(64), "
            "episode_id VARCHAR(64), idx INTEGER)"
        ))
        sessmod._migrate_existing_sync(conn)
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(drama_shots)")).fetchall()}
        for col in ("shotSize", "characterAction", "sceneTags",
                    "lightingAndAtmosphere", "audioEffects", "shot_language_json"):
            assert col in cols
    eng.dispose()

# ---------------------------------------------------------------------------
# video/image prompt 与 HITL stale
# ---------------------------------------------------------------------------

def _drama_shot(**kw):
    from backend.app.db.models import DramaShot
    base = dict(drama_id="d1", episode_id="e1", idx=1, scene_no="1-1",
                scene_desc="金銮殿", asset_ids_json="[]", lines_json="[]",
                duration_sec=18, emotion="tense", camera_move="push_in")
    base.update(kw)
    return DramaShot(**base)


def _normalized_for_shot(size="全景", fixed=False, push=True):
    rows = lang.normalize_libtv_rows([
        _row("1-1", "全景", 6, "沈砚站立"),
        _row("1-1", "中景", 6, "朝臣静立"),
        _row("1-1", "近景", 6, "沈砚抬眼"),
    ])["scenes"]["1-1"]
    return lang.compile_scene_language(
        scene_no="1-1", rows=rows, db_lines=[],
        duration_sec=18, camera_hint="push_in" if push else "static",
        scene_desc=("中近景：皇帝端坐" if fixed else "金銮殿大全景"),
    )


def test_video_prompt_uses_compiled_language():
    from backend.app.services.drama.video import build_video_prompt

    normalized = _normalized_for_shot()
    shot = _drama_shot(
        shot_size="全景",
        shot_language_json=json.dumps({"normalized": normalized}),
        lines_json=json.dumps([{"text": "朕要亲眼看看", "speaker_asset_id": 1}]),
    )
    prompt = build_video_prompt(shot, scene_mode=True, assets={})
    assert "景别路线" in prompt and "全景" in prompt
    assert "全程一次连续缓慢推近" in prompt
    assert "全景建立空间 → 中景交代动作 → 近景落到情绪" not in prompt


def test_video_prompt_fixed_scene_has_no_push():
    from backend.app.services.drama.video import build_video_prompt

    normalized = _normalized_for_shot(size="中景", fixed=True, push=False)
    shot = _drama_shot(
        shot_size="中景", camera_move="static",
        shot_language_json=json.dumps({"normalized": normalized}),
    )
    prompt = build_video_prompt(shot, scene_mode=True, assets={})
    assert "固定机位" in prompt
    assert "推近" not in prompt and "全景" not in prompt


def test_video_prompt_legacy_fallback_sentence_kept():
    from backend.app.services.drama.video import build_video_prompt

    shot = _drama_shot(camera_move="static", shot_language_json="{}", shot_size="")
    prompt = build_video_prompt(shot, scene_mode=True, assets={})
    assert "全景建立空间 → 中景交代动作 → 近景落到情绪" in prompt


def test_image_prompt_carries_shot_size_and_lighting():
    from backend.app.services.drama.shots import build_image_prompt

    normalized = _normalized_for_shot()
    shot = _drama_shot(
        shot_size="全景", lighting_and_atmosphere="暖金侧光，光向不变",
        shot_language_json=json.dumps({"normalized": normalized}),
    )
    project = SimpleNamespace(style="2D国漫厚涂")
    prompt = build_image_prompt(project, shot, {})
    assert "景别：全景" in prompt
    assert "光线氛围：暖金侧光" in prompt


def test_hitl_visual_change_stales_video_not_audio():
    from backend.app.api.drama_routes import (
        ShotPatch, _audio_changed, _visual_changed,
    )

    old = _drama_shot(shot_size="全景", shot_language_json='{"a":1}',
                      audio_effects="环境底")
    visual = ShotPatch(idx=1, scene_desc="金銮殿", shot_size="中景",
                       duration_sec=18)
    assert _audio_changed(old, visual) is False
    assert _visual_changed(old, visual) is True

    audio = ShotPatch(idx=1, scene_desc="金銮殿", duration_sec=18,
                      emotion="tense", camera_move="push_in",
                      lines=[{"text": "新台词", "speaker_asset_id": 1}])
    assert _audio_changed(old, audio) is True
    assert _visual_changed(old, audio) is False

    # 旧前端不传新字段：沿用旧值，不算视觉变化
    untouched = ShotPatch(idx=1, scene_desc="金銮殿", duration_sec=18,
                          emotion="tense", camera_move="push_in")
    assert _visual_changed(old, untouched) is False

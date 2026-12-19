"""W76 生成前自检：每条规则正例 + 反例。"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest

from backend.app.services.drama import precheck

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _shot(**kw):
    base = dict(idx=1, scene_no="1-1", scene_desc="", duration_sec=5,
                emotion="calm", camera_move="static", lines=[])
    base.update(kw)
    return SimpleNamespace(**base)


def _line(text: str):
    return SimpleNamespace(text=text, speaker_asset_id=0, emotion="calm")


def _rules(issues, kind=None):
    return [i["rule"] for i in issues if kind is None or i["kind"] == kind]


# ---------------------------------------------------------------------------
# 枚举与 prompts 防漂移
# ---------------------------------------------------------------------------

def test_enums_match_prompts():
    from backend.app.services.drama.prompts import CAMERA_MAP, EMOTION_MAP

    assert set(precheck.EMOTIONS) == set(EMOTION_MAP)
    assert set(precheck.CAMERA_MOVES) == set(CAMERA_MAP)


# ---------------------------------------------------------------------------
# G0
# ---------------------------------------------------------------------------

def test_g0_duration_sum_deviation_l0():
    shots = [_shot(idx=i, duration_sec=5) for i in range(1, 4)]  # 15s vs 90s
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=shots), idx=1, target_duration_sec=90,
    )
    assert "g0_duration_sum" in _rules(issues, "L0")
    assert "镜合计" in " ".join(i["where"] for i in issues if i["rule"] == "g0_duration_sum")


def test_g0_duration_sum_within_tolerance():
    shots = [_shot(idx=1, duration_sec=15), _shot(idx=2, duration_sec=15),
             _shot(idx=3, duration_sec=15), _shot(idx=4, duration_sec=15),
             _shot(idx=5, duration_sec=15), _shot(idx=6, duration_sec=15)]  # 90
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=shots), idx=1, target_duration_sec=90,
    )
    assert "g0_duration_sum" not in _rules(issues)


def test_g0_quoted_dialogue_is_only_l1():
    shot = _shot(scene_desc="他抬眼：「你终于来了。」", lines=[])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[shot]), idx=1, target_duration_sec=5,
    )
    assert "g0_missing_lines" in _rules(issues, "L1")
    assert "g0_duration_sum" not in _rules(issues, "L0")
    # 只告警不拦截：g0_missing_lines 本身是 L1（W366 的整集台词下限是另一条独立闸门，
    # 这句「有引号却没写台词」的 5 秒样本同样会触发它，不影响本用例结论）
    assert {i["rule"] for i in issues if i["kind"] == "L0"} <= {"g0_dialogue_floor"}


def test_g0_quoted_dialogue_not_flagged_when_lines_present():
    shot = _shot(scene_desc="他抬眼：「你终于来了。」", lines=[_line("你终于来了")])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[shot]), idx=1, target_duration_sec=5,
    )
    assert "g0_missing_lines" not in _rules(issues)


def test_g0_enum_invalid_l0():
    shot = _shot(emotion="ecstatic", camera_move="zoom")
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[shot]), idx=2, target_duration_sec=5,
    )
    assert "g0_emotion_enum" in _rules(issues, "L0")
    assert "g0_camera_enum" in _rules(issues, "L0")
    with pytest.raises(ValueError) as ei:
        precheck.raise_for_l0(issues, header="第2集剧本自检未通过")
    assert "第2集·镜1" in str(ei.value)


def test_g0_speech_rate_18s_90chars_pass_120chars_warn():
    ok = _shot(duration_sec=18, lines=[_line("字" * 90)])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[ok]), idx=1, target_duration_sec=18,
    )
    assert "g0_speech_rate" not in _rules(issues)

    bad = _shot(duration_sec=18, lines=[_line("字" * 120)])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[bad]), idx=1, target_duration_sec=18,
    )
    assert "g0_speech_rate" in _rules(issues, "L1")


# ---------------------------------------------------------------------------
# G1
# ---------------------------------------------------------------------------

def test_g1_scene_zero_refs_l0():
    issues = precheck.check_before_image(scene_mode=True, ref_images=[])
    assert "g1_scene_no_ref" in _rules(issues, "L0")


def test_g1_scene_with_ref_ok_and_non_scene_zero_ok():
    assert precheck.check_before_image(scene_mode=True, ref_images=[_PNG]) == []
    assert precheck.check_before_image(scene_mode=False, ref_images=[]) == []


def test_g1_bad_ref_bytes_l0():
    issues = precheck.check_before_image(scene_mode=True, ref_images=[b"not an image"])
    assert "g1_ref_not_image" in _rules(issues, "L0")


def test_g1_truncated_is_l1():
    issues = precheck.check_before_image(
        scene_mode=True, ref_images=[_PNG], truncated=True,
    )
    assert "g1_ref_truncated" in _rules(issues, "L1")
    assert not [i for i in issues if i["kind"] == "L0"]


# ---------------------------------------------------------------------------
# G2：时长超模型上限必须 L0（堵死静默 clamp）
# ---------------------------------------------------------------------------

def test_g2_duration_over_model_caps_is_l0():
    from backend.app.ai.providers.magpie_video import model_caps

    caps = model_caps("MAGI-2")  # max=5
    issues = precheck.check_before_video(
        model="MAGI-2", duration_max=int(caps["duration_max"]),
        duration_sec=30, first_frame_path=None, video_prompt="动作",
        chain_from_shot_id=None, episode_shot_ids=set(),
    )
    rule = [i for i in issues if i["rule"] == "g2_duration_over_model"]
    assert rule and rule[0]["kind"] == "L0"
    assert "上限 5 秒" in rule[0]["msg"] and "换模型或拆段" in rule[0]["msg"]
    with pytest.raises(ValueError):
        precheck.raise_for_l0(issues)


def test_g2_duration_within_model_ok():
    issues = precheck.check_before_video(
        model="MAGI-2", duration_max=5, duration_sec=5,
        first_frame_path=None, video_prompt="动作",
        chain_from_shot_id=None, episode_shot_ids=set(),
    )
    assert "g2_duration_over_model" not in _rules(issues)


def test_g2_first_frame_missing_and_not_image(tmp_path):
    missing = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=str(tmp_path / "nope.png"), video_prompt="x",
        chain_from_shot_id=None, episode_shot_ids=set(),
    )
    assert "g2_first_frame_missing" in _rules(missing, "L0")

    bad = tmp_path / "bad.png"
    bad.write_bytes(b"hello")
    not_image = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=str(bad), video_prompt="x",
        chain_from_shot_id=None, episode_shot_ids=set(),
    )
    assert "g2_first_frame_not_image" in _rules(not_image, "L0")


def test_g2_valid_first_frame_ok(tmp_path):
    good = tmp_path / "ok.png"
    good.write_bytes(_PNG)
    issues = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=str(good), video_prompt="动作",
        chain_from_shot_id=None, episode_shot_ids={1},
    )
    assert issues == []


def test_g2_empty_prompt_l0():
    issues = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=None, video_prompt="   ",
        chain_from_shot_id=None, episode_shot_ids=set(),
    )
    assert "g2_empty_prompt" in _rules(issues, "L0")


def test_g2_chain_not_in_episode_l0():
    issues = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=None, video_prompt="动作",
        chain_from_shot_id=99, episode_shot_ids={1, 2},
    )
    assert "g2_chain_not_same_episode" in _rules(issues, "L0")
    ok = precheck.check_before_video(
        model="m", duration_max=30, duration_sec=5,
        first_frame_path=None, video_prompt="动作",
        chain_from_shot_id=2, episode_shot_ids={1, 2},
    )
    assert "g2_chain_not_same_episode" not in _rules(ok)


# ---------------------------------------------------------------------------
# G3：整集（只告警）
# ---------------------------------------------------------------------------

def _batch(shots, focus=None, target=90):
    return precheck.check_before_batch(
        shots=shots, target_duration_sec=target, focus_names=focus or [],
    )


def test_g3_duration_sum_deviation_l1():
    shots = [{"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 10,
              "chain_from_shot_id": None}]
    issues = _batch(shots, target=90)
    assert "g3_duration_sum" in _rules(issues, "L1")
    assert not [i for i in issues if i["kind"] == "L0"]


def test_g3_multi_focus_l1():
    shots = [{"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 90,
              "chain_from_shot_id": None}]
    assert "g3_multi_focus" in _rules(_batch(shots, focus=["沈砚", "皇帝"]), "L1")
    assert "g3_multi_focus" not in _rules(_batch(shots, focus=["沈砚", "沈砚"]))


def test_g3_scene_dup_and_gap_l1():
    # W110：同场拆段连续出现同一 scene_no 属正常，不算重复
    split_parts = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
    ]
    assert "g3_scene_dup" not in _rules(_batch(split_parts), "L1")

    # 真正的跨场重复（被别的场隔开后再次出现）仍要报
    interleaved = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-2", "duration_sec": 45, "chain_from_shot_id": None},
        {"id": 3, "idx": 3, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
    ]
    assert "g3_scene_dup" in _rules(_batch(interleaved), "L1")

    gap = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-3", "duration_sec": 45, "chain_from_shot_id": None},
    ]
    assert "g3_scene_gap" in _rules(_batch(gap), "L1")

    fine = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-2", "duration_sec": 45, "chain_from_shot_id": None},
    ]
    assert "g3_scene_gap" not in _rules(_batch(fine))


def test_g3_chain_cycle_l1():
    shots = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": 2},
        {"id": 2, "idx": 2, "scene_no": "1-1", "duration_sec": 45, "chain_from_shot_id": 1},
    ]
    assert "g3_chain_cycle" in _rules(_batch(shots), "L1")


# ---------------------------------------------------------------------------
# 告警合并 / 迁移
# ---------------------------------------------------------------------------

def test_merge_warnings_is_idempotent():
    issue = precheck._issue("镜1", "g0_speech_rate", "L1", "太快")
    once = precheck.merge_warnings("[]", [issue])
    twice = precheck.merge_warnings(once, [issue])
    assert json.loads(once) == json.loads(twice)
    assert len(json.loads(twice)) == 1


def test_migration_adds_preflight_column(tmp_path):
    from sqlalchemy import create_engine, text

    from backend.app.db import session as sessmod

    eng = create_engine(f"sqlite:///{tmp_path / 'legacy3.db'}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drama_shots (id INTEGER PRIMARY KEY, drama_id VARCHAR(64), "
            "episode_id VARCHAR(64), idx INTEGER)"
        ))
        sessmod._migrate_existing_sync(conn)
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(drama_shots)")).fetchall()}
        assert "preflight_warn_json" in cols
    eng.dispose()

@pytest.mark.asyncio
async def test_persist_script_writes_g0_warnings(_isolate_data_dir, db_session, monkeypatch):
    """G0 的 L1 告警必须真的落到 drama_shots.preflight_warn_json。"""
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
        db_session, owner_user_id=1, title="自检落库", episodes_target=1,
    )
    pid = project.id
    await db_session.commit()
    ep = (await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == pid)
    )).scalars().first()
    ep_id = ep.id

    shots = []
    for i in range(1, 7):
        lines = [ShotLine(text="字" * 120)] if i == 2 else []
        shots.append(ShotSpec(
            idx=i, scene_no="1-1",
            scene_desc=("他说：「你来了。」" if i == 1 else f"镜{i}"),
            duration_sec=15, lines=lines,
        ))
    result = ScriptResult(
        idx=1, title="第1集", target_duration_sec=90,
        beats=["起", "承", "转"],
        scenes=[SceneBlock(scene_no="1-1", characters=[1], time="夜", content="本场")],
        shots=shots,
    )
    await script_mod.persist_script(pid, 1, ep_id, result)
    db_session.expire_all()
    rows = list((await db_session.execute(
        select(DramaShot).where(DramaShot.episode_id == ep_id).order_by(DramaShot.idx)
    )).scalars().all())
    by_idx = {r.idx: json.loads(r.preflight_warn_json or "[]") for r in rows}
    assert any(x["rule"] == "g0_missing_lines" for x in by_idx[1])
    assert any(x["rule"] == "g0_speech_rate" for x in by_idx[2])


# ---------------------------------------------------------------------------
# W88：precheck L0 → 带纠正提示重试 / 时长容忍兜底
# ---------------------------------------------------------------------------

def _script_result(total_sec: int, *, lines_per_shot: int = 1):
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    # W373：台词区间（180 秒 = 12–16 句 / 216–416 字）与场次配额（每场 ≤3 句、
    # 相邻不各 ≥3 句）都要满足，所以固定 6 场 × 2 镜、每场 2 句 = 12 句（216 字）。
    # 这样「120 秒结果 vs 180 秒目标」的样本只违反时长一条，纠偏文案仍走时长分支。
    plan = (2, 2, 2, 2, 2, 2) if lines_per_shot else (0, 0, 0, 0, 0, 0)
    n_scenes = len(plan)
    shots_total = n_scenes * 2
    base = int(total_sec) // shots_total
    remainder = int(total_sec) - base * shots_total
    shots = []
    scenes = []
    k = 0
    sizes = ("全景", "近景", "特写")
    cams = ("static", "pull_out", "static")
    for i in range(1, n_scenes + 1):
        size, cam = sizes[i % 3], cams[i % 3]
        # W348：场正文写景别、机位按场给，保证合场后的落库值满足多样性闸门
        scenes.append(SceneBlock(scene_no=f"1-{i}", characters=[1], time="日",
                                 content=f"{size}：第{i}场"))
        per_scene = plan[i - 1]
        for j in range(2):
            dur = base + (1 if k < remainder else 0)
            k += 1
            n_lines = per_scene // 2 + (1 if j < per_scene % 2 else 0)
            shots.append(ShotSpec(idx=k, scene_no=f"1-{i}", duration_sec=dur,
                                  scene_desc=f"镜{k}",
                                  lines=[ShotLine(text="台" * 17 + "。")] * n_lines,
                                  camera_move=cam, shot_size=size))
    return ScriptResult(
        idx=1, title="第1集", target_duration_sec=180,
        beats=["起", "承", "转"], scenes=scenes, shots=shots,
    )


class _SeqLLM:
    def __init__(self, results):
        self.results = results
        self.prompts: list[str] = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.prompts.append(prompt)
        idx = min(len(self.prompts) - 1, len(self.results) - 1)
        return self.results[idx]


def _project():
    return SimpleNamespace(
        id="d_retry", title="重试测试", logline="", audience="male",
        genre_major="玄幻", genre_minor="", theme="主题", style="2D国漫厚涂",
        duration_target_sec=180, script_source_text="", libtv_project_uuid=None,
    )


@pytest.mark.asyncio
async def test_precheck_l0_retries_with_correction_prompt(_isolate_data_dir, monkeypatch):
    from backend.app.services.drama import script as script_mod

    monkeypatch.setattr(script_mod, "_RETRY_DELAYS", (0.0, 0.0))
    # W377：默认 llm 通道的导演增强会额外调一次 LLM；本用例只锁剧本重试的 prompt，
    # 关闭导演增强，避免假 LLM 的 prompt 计数被干扰。
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_LANGUAGE_ENABLED", False)
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_SECONDS", 30)
    recorded: list[tuple] = []

    async def _fake_record(drama_id, episode_id, owner, **kw):
        recorded.append((drama_id, episode_id, kw.get("reason")))

    monkeypatch.setattr(script_mod, "_record_script_retry_usage", _fake_record)
    # W373：短时长结果会被确定性归一到目标（W361），所以这里用「台词太稀」触发 L0：
    # 前两次 0 句 → `g0_dialogue_floor`，第三次合规 → 通过。
    llm = _SeqLLM([
        _script_result(120, lines_per_shot=0),
        _script_result(120, lines_per_shot=0),
        _script_result(180),
    ])
    result = await script_mod.generate_script(
        llm, _project(), 1, "", episode_id="ep_retry",
    )
    assert sum(s.duration_sec for s in result.shots) == 180
    assert len(llm.prompts) == 3
    assert "台词下限" in llm.prompts[1] and "12–16 句" in llm.prompts[1]
    assert "台词下限" in llm.prompts[2]
    # 两次失败调用都记了用量
    assert [r[2] for r in recorded] == ["precheck_l0", "precheck_l0"]


@pytest.mark.asyncio
async def test_precheck_l0_fails_after_two_corrections(_isolate_data_dir, monkeypatch):
    from backend.app.services.drama import script as script_mod

    monkeypatch.setattr(script_mod, "_RETRY_DELAYS", (0.0, 0.0))
    # W377：默认 llm 通道的导演增强会额外调一次 LLM；本用例只锁剧本重试的 prompt，
    # 关闭导演增强，避免假 LLM 的 prompt 计数被干扰。
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_LANGUAGE_ENABLED", False)
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script_mod, "_record_script_retry_usage",
                        lambda *a, **k: asyncio.sleep(0))
    llm = _SeqLLM([_script_result(120, lines_per_shot=0)])
    with pytest.raises(RuntimeError) as ei:
        await script_mod.generate_script(llm, _project(), 1, "", episode_id="ep_retry")
    assert len(llm.prompts) == 3
    assert "台词下限" in str(ei.value) and "剧本生成失败" in str(ei.value)


@pytest.mark.asyncio
async def test_duration_shortfall_is_normalized_by_postfix(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W350 取消「按实际落库」兜底；W361 改为确定性时长归一到目标（仍不写真实缺口）。"""
    from backend.app.db.models import DramaEpisode, DramaProject
    from backend.app.services.drama import script as script_mod

    monkeypatch.setattr(script_mod, "_RETRY_DELAYS", (0.0, 0.0))
    # W377：默认 llm 通道的导演增强会额外调一次 LLM；本用例只锁剧本重试的 prompt，
    # 关闭导演增强，避免假 LLM 的 prompt 计数被干扰。
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_LANGUAGE_ENABLED", False)
    monkeypatch.setattr(script_mod.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script_mod, "_record_script_retry_usage",
                        lambda *a, **k: asyncio.sleep(0))
    project = _project()
    pid = project.id
    ep_id = "ep_short"
    db_session.add(DramaProject(id=pid, title=project.title,
                                duration_target_sec=180))
    db_session.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=pid, idx=1,
                                title="第1集", status="draft"))
    await db_session.commit()

    short = _script_result(160)  # 16 个镜 × 10 秒 ≈ 11.1% 缺口
    llm = _SeqLLM([short])
    result = await script_mod.generate_script(
        llm, project, 1, "", episode_id=ep_id, owner_user_id=1,
    )
    # W361：生成返回的仍是 LLM 原始结果（160 秒），归一发生在落库行；
    # 落库后应恰好等于目标，且无需纠偏重试。
    assert len(llm.prompts) == 1

    await script_mod.persist_script(pid, 1, ep_id, result)
    db_session.expire_all()
    ep = await db_session.get(DramaEpisode, ep_id)
    payload = json.loads(ep.script_json or "{}")
    assert payload["target_duration_sec"] == 180
    assert "_duration_adjusted" not in payload  # 没有「按实际落库」的兜底留痕
    from backend.app.db.models import DramaShot
    from sqlalchemy import select as _select
    shot_rows = (await db_session.execute(
        _select(DramaShot).where(DramaShot.episode_id == ep_id)
    )).scalars().all()
    assert sum(int(x.duration_sec) for x in shot_rows) == 180


def test_scene_dup_ignores_split_parts_of_same_scene():
    """W110：拆段会让同一 scene_no 连续出现多次，不是重复。"""
    from backend.app.services.drama import precheck

    shots = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 30, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-1", "duration_sec": 5, "chain_from_shot_id": 1},
        {"id": 3, "idx": 3, "scene_no": "1-2", "duration_sec": 30, "chain_from_shot_id": None},
        {"id": 4, "idx": 4, "scene_no": "1-2", "duration_sec": 30, "chain_from_shot_id": 2},
    ]
    issues = precheck.check_before_batch(
        shots=shots, target_duration_sec=95, focus_names=[],
    )
    assert not any(i["rule"] == "g3_scene_dup" for i in issues), issues


def test_scene_dup_still_detects_true_cross_scene_repeat():
    from backend.app.services.drama import precheck

    shots = [
        {"id": 1, "idx": 1, "scene_no": "1-1", "duration_sec": 10, "chain_from_shot_id": None},
        {"id": 2, "idx": 2, "scene_no": "1-2", "duration_sec": 10, "chain_from_shot_id": None},
        {"id": 3, "idx": 3, "scene_no": "1-1", "duration_sec": 10, "chain_from_shot_id": None},
    ]
    issues = precheck.check_before_batch(
        shots=shots, target_duration_sec=30, focus_names=[],
    )
    assert any(i["rule"] == "g3_scene_dup" for i in issues), issues

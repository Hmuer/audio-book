"""W346：文本层质量修复 + 降级可见 + 导演增强接线（纯本地，零媒体/零付费）。

覆盖：
- P0-1 纠偏提示按「超长 / 不足」分叉；
- P0-2 卷纲失效窗口按 volume_id（第 2 卷不再波及第 1 卷）；
- P0-3 对白轮次 L0 + 每镜字数 L0，且纠正文案带数字；
- P1-4 动机硬约束（提示词常量 + L1 观测函数）；
- P1-5 可读剧本投影（两场三镜）；
- P2-6 降级标记（集风险字段 + 项目 qa_flags + episode_brief）；
- P2-7 批量路径 `allow_director=True`。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaEpisode, DramaProject, DramaShot, DramaVolume
from backend.app.db.session import get_session_factory
from backend.app.services.drama import completeness, content_invalidation
from backend.app.services.drama import precheck, prompts, script, text_lint
from backend.app.services.drama.schemas import SceneBlock, ShotLine
from backend.app.services.drama.script_view import render_script_text
from backend.tests.season_text_testkit import seed_project


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _shot(*, idx=1, scene_no="1-1", duration=30, lines=(), desc="镜"):
    return SimpleNamespace(
        idx=idx, scene_no=scene_no, duration_sec=duration, scene_desc=desc,
        lines=[SimpleNamespace(speaker_asset_id=s, text=t) for s, t in lines],
        emotion="calm", camera_move="static",
    )


# --------------------------------------------------------------------------- #
# P0-1 纠偏提示分叉
# --------------------------------------------------------------------------- #
def _blocked(*, actual, target, issues=()):
    return precheck.PrecheckBlocked(
        "时长不符", issues=list(issues), actual_seconds=actual, target_seconds=target,
    )


def test_correction_over_duration_asks_to_reduce():
    blocked = _blocked(actual=100, target=90)
    text = script._precheck_correction(
        blocked, shot_seconds=5, target_sec=90, max_shots=24, idx=27,
    )
    assert "减少" in text and "降到" in text
    assert "补满" not in text and "不得少于" not in text
    assert "100" in text and "85.5" in text and "94.5" in text


def test_correction_under_duration_keeps_fill_up():
    blocked = _blocked(actual=70, target=90)
    text = script._precheck_correction(
        blocked, shot_seconds=5, target_sec=90, max_shots=24, idx=3,
    )
    assert "补满" in text and "不得少于" in text
    assert "减少" not in text


# --------------------------------------------------------------------------- #
# P0-3 对白轮次 + 字数
# --------------------------------------------------------------------------- #
def _issues(result, target=30):
    return precheck.check_after_llm(result, idx=1, target_duration_sec=target)


def test_dialogue_rounds_three_pass_four_blocked():
    ok = _shot(lines=[(1, "一"), (2, "二"), (1, "三")])
    issues = _issues(SimpleNamespace(shots=[ok]))
    assert "g0_dialogue_rounds" not in {i["rule"] for i in issues if i["kind"] == "L0"}

    bad = _shot(lines=[(1, "一"), (2, "二"), (1, "三"), (2, "四")])
    issues = _issues(SimpleNamespace(shots=[bad]))
    rounds = [i for i in issues if i["rule"] == "g0_dialogue_rounds"]
    assert rounds and rounds[0]["kind"] == "L0"
    assert "4 轮" in rounds[0]["msg"] and "超出 1 轮" in rounds[0]["msg"]
    assert "拆场不拆镜" in rounds[0]["msg"]


def test_line_chars_cap_blocks():
    ok = _shot(duration=30, lines=[(1, "字" * 135)])
    assert "g0_line_chars" not in {i["rule"] for i in _issues(SimpleNamespace(shots=[ok]))}
    bad = _shot(duration=30, lines=[(1, "字" * 140)])
    hits = [i for i in _issues(SimpleNamespace(shots=[bad])) if i["rule"] == "g0_line_chars"]
    assert hits and hits[0]["kind"] == "L0"
    assert "超出 5 字" in hits[0]["msg"]


def test_correction_includes_rounds_numbers():
    bad = _shot(lines=[(1, "一"), (2, "二"), (1, "三"), (2, "四")])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=[bad]), idx=1, target_duration_sec=30,
    )
    blocked = [i for i in issues if i["kind"] == "L0"]
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        precheck.raise_for_l0(issues, header="第1集剧本自检未通过")
    text = script._precheck_correction(
        ei.value, shot_seconds=5, target_sec=30, max_shots=24, idx=1,
    )
    assert "对白 4 轮" in text and "超出 1 轮" in text
    assert blocked


# --------------------------------------------------------------------------- #
# P0-2 卷纲窗口（volume_id）
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_volume_outline_only_affects_own_volume(_isolate_data_dir, db_session):
    project = await seed_project(db_session, episodes_target=40, duration_target_sec=30)
    async with get_session_factory()() as s:
        vols = list((await s.execute(
            select(DramaVolume).where(DramaVolume.drama_id == project.id)
            .order_by(DramaVolume.seq)
        )).scalars().all())
        assert len(vols) >= 2
        eps = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
            .order_by(DramaEpisode.idx)
        )).scalars().all())
        ids = {int(e.idx): e.id for e in eps}
        plan = await content_invalidation.compute_affected(
            s, project.id, "volume_outline", str(vols[1].id),
        )
    affected = set(plan["episode_ids"])
    # 第 2 卷（seq=2, size=20）只覆盖 21–40；第 1 卷 1–20 不得被波及
    assert affected == {ids[i] for i in range(21, 41)}
    assert all(ids[i] not in affected for i in range(1, 21))


# --------------------------------------------------------------------------- #
# P1-4 动机硬约束 + L1 观测
# --------------------------------------------------------------------------- #
def test_prompt_has_motivation_rule():
    assert "动机与因果" in prompts.SCRIPT_PROMPT
    assert "买下整条街" in prompts.SCRIPT_PROMPT
    assert "禁止无铺垫的奇观设定" in prompts.SCRIPT_PROMPT
    assert "动机与因果" in prompts.EPISODE_OUTLINE_PROMPT


def test_motivation_lint_hit_and_miss():
    hit = text_lint.lint_motivation(
        scenes=[{"scene_no": "1-1", "content": "沈砚舟递出黑卡，说想买下整条街区。"}],
    )
    assert len(hit) == 1
    assert hit[0]["code"] == "unmotivated_spectacle" and hit[0]["level"] == "warn"

    miss = text_lint.lint_motivation(
        scenes=[{"scene_no": "1-1",
                 "content": "他递出黑卡，因为他要查清父亲的旧账，买下这条街只是试探。"}],
    )
    assert miss == []


# --------------------------------------------------------------------------- #
# P1-5 可读剧本投影
# --------------------------------------------------------------------------- #
def test_render_script_text_two_scenes_three_shots():
    scenes = [
        {"scene_no": "1-1", "time": "夜", "content": "雨夜，林晚在收银台值夜班。"},
        {"scene_no": "1-2", "time": "夜", "content": "沈砚舟推门进店，递出黑卡。"},
    ]
    shots = [
        {"idx": 3, "scene_no": "1-2", "duration_sec": 20,
         "lines": [{"speaker_asset_id": 2, "text": "店我买下了。"}]},
        {"idx": 1, "scene_no": "1-1", "duration_sec": 30,
         "lines": [{"speaker_asset_id": 3, "text": "我先走了。"},
                   {"speaker_asset_id": 0, "text": "雨声压住了门铃。"}]},
        {"idx": 2, "scene_no": "1-1", "duration_sec": 30,
         "lines": [{"speaker_asset_id": 1, "text": "路上小心。"}]},
    ]
    text = render_script_text(
        title="雨夜折卡", idx=1, scenes=scenes, shots=shots,
        names={1: "林晚", 2: "沈砚舟", 3: "陈姐"},
    )
    assert text.startswith("第1集 雨夜折卡")
    assert "【场 1-1｜夜】" in text and "【场 1-2｜夜】" in text
    assert "雨夜，林晚在收银台值夜班。" in text
    assert "陈姐：我先走了。" in text and "林晚：路上小心。" in text
    assert "旁白：雨声压住了门铃。" in text
    assert "沈砚舟：店我买下了。" in text
    # 镜头按 idx 排序（1-1 场里镜1在镜2之前；即便输入乱序）
    assert text.index("镜1（30 秒）") < text.index("镜2（30 秒）")
    assert text.index("镜1（30 秒）") < text.index("镜3（20 秒）")


@pytest.mark.asyncio
async def test_render_episode_script_from_db(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaAsset
    from backend.app.services.drama import scenes as scenes_mod
    from backend.app.services.drama.script_view import render_episode_script

    project = await seed_project(db_session, episodes_target=1, duration_target_sec=30)
    async with get_session_factory()() as s:
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
        char = DramaAsset(owner_user_id=1, drama_id=project.id, kind="character",
                          name="林晚", desc_json="{}", profile_json="{}")
        s.add(char)
        await s.flush()
        s.add(DramaShot(owner_user_id=1, drama_id=project.id, episode_id=ep.id,
                        idx=1, scene_no="1-1", duration_sec=30,
                        scene_desc="雨夜", asset_ids_json="[]",
                        lines_json=json.dumps([{"speaker_asset_id": int(char.id),
                                                "text": "店我买下了。"}],
                                              ensure_ascii=False)))
        ep.title = "雨夜折卡"
        ep.scenes_json = scenes_mod.dump_scenes(
            [{"scene_no": "1-1", "time": "夜", "content": "雨夜，林晚在收银台值夜班。"}],
            None,
        )
        await s.commit()
        text = await render_episode_script(s, project.id, str(ep.id))
    assert "第1集 雨夜折卡" in text
    assert "【场 1-1｜夜】" in text
    assert "林晚：店我买下了。" in text


# --------------------------------------------------------------------------- #
# P2-6 降级可见
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_degraded_flag_visible_in_episode_and_project(_isolate_data_dir, db_session):
    project = await seed_project(db_session, episodes_target=1, duration_target_sec=30)
    async with get_session_factory()() as s:
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
        ep_id = str(ep.id)
    await script.mark_shot_language_degraded(project.id, ep_id, "导演增强异常（RuntimeError: x）")

    async with get_session_factory()() as s:
        row = await s.get(DramaEpisode, ep_id)
        data = json.loads(row.risk_warn_json or "{}")
        assert data["degraded"]["shot_language"]["status"] == "degraded"
        assert "固定景别兜底" in data["degraded"]["shot_language"]["message"]
        flags = (await completeness.project_qa_flags(s, [project.id]))[project.id]
        assert flags["degraded"] == 1 and flags["degraded_episodes"] == [ep_id]
        from backend.app.services.drama import episode_brief

        brief = episode_brief(row)
        assert brief["degraded"]["shot_language"]["status"] == "degraded"

    # 成功重跑会清掉标记
    await script.clear_shot_language_degraded(project.id, ep_id)
    async with get_session_factory()() as s:
        row = await s.get(DramaEpisode, ep_id)
        assert "degraded" not in json.loads(row.risk_warn_json or "{}")


# --------------------------------------------------------------------------- #
# P2-7 批量路径接线
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_season_unit_passes_allow_director_true(_isolate_data_dir, db_session, monkeypatch):
    project = await seed_project(db_session, episodes_target=1, duration_target_sec=30)
    async with get_session_factory()() as s:
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
    from backend.app.services.drama import season_text

    seen: dict = {}

    async def _fake_generate(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(idx=1, scenes=[], shots=[])

    async def _project_ctx(*a, **k):
        return {"outline": {}, "characters": [], "scenes": [], "props": []}

    async def _episode_ctx(*a, **k):
        return {}

    async def _hook(*a, **k):
        return ""

    monkeypatch.setattr(season_text.script_mod, "generate_script", _fake_generate)
    monkeypatch.setattr(season_text.script_mod, "load_project_context", _project_ctx)
    monkeypatch.setattr(season_text.script_mod, "load_episode_context", _episode_ctx)
    monkeypatch.setattr(season_text.script_mod, "previous_hook", _hook)

    async def _noop(*a, **k):
        return None

    async def _facts(*a, **k):
        return {"error": None}

    monkeypatch.setattr(season_text.script_mod, "persist_script", _noop)
    monkeypatch.setattr(season_text.facts_mod, "update_episode_facts", _facts)
    state = SimpleNamespace(project=project, episodes=[ep], shots={}, volumes={})
    unit = season_text.Unit("script", episode_id=str(ep.id), episode_idx=1)
    await season_text._run_unit(unit, state, object(), 1)
    assert seen.get("allow_director") is True
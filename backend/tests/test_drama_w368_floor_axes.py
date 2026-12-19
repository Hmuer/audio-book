"""W368：四件根因修复的回归。

P0-1 纠偏分轴计数（句数 / 字数两条轴，只补一条不算过）
P0-2 场次句数配额（每场 1–2 句、相邻场不得各 2 句）+ L1 观测 `g0_scene_quota`
P0-3 lint 改整集密度（`dialogue_dense` 太密 / `dialogue_sparse` 太稀）
P1-4 单集剧本失败必须标 `failed` + 可读 `error`（且 W352 的失败重跑仍可用）
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
    DramaShot,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import pipeline, precheck, script
from backend.app.services.drama import text_lint as tl


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _shot(idx=1, scene_no="1-1", dur=22, lines=(), size="中景", cam="static",
          desc=None):
    return SimpleNamespace(
        idx=idx, scene_no=scene_no, duration_sec=dur,
        scene_desc=desc or f"第{idx}处", shot_size=size, camera_move=cam,
        emotion="calm", asset_ids=[1], scene_asset_id=1,
        lines=[{"speaker_asset_id": s, "text": t} for s, t in lines],
    )


def _text18():
    return "台" * 17 + "。"


# =========================================================================== #
# P0-1：纠偏分轴计数
# =========================================================================== #
def _floor_blocked(line_count: int, char_count: int, idx=8, target=90):
    issue = precheck.dialogue_floor_issue(
        idx=idx, line_count=line_count, char_count=char_count, target_sec=target)
    blocked = precheck.PrecheckBlocked(
        "台词太稀", issues=[issue], actual_seconds=target, target_seconds=target)
    text = script._precheck_correction(
        blocked, shot_seconds=30, target_sec=target, max_shots=24, idx=idx)
    return issue, text


def test_floor_issue_carries_two_axis_detail():
    issue, _ = _floor_blocked(5, 141)
    detail = issue["detail"]
    assert (detail["line_count"], detail["char_count"]) == (5, 141)
    assert detail["missing_lines"] == 1 and detail["missing_chars"] == 0
    assert detail["min_lines"] == 6 and detail["min_chars"] == 108


def test_correction_lines_short_chars_ok_says_add_one_line_only():
    """第 8 集的真实形态：5 句 / 141 字（字数踩线以上，只差 1 句）。"""
    _issue, text = _floor_blocked(5, 141)
    assert "本集 5 句 / 缺 1 句" in text
    assert "总字数 141 已达标" in text
    assert "优先把已有的长句按标点拆成两句" in text  # W371：拆句优先
    assert "不要新增句、也不要把已有句子加长" in text
    # 两轴小表 + 不许堆轮次
    assert "| 句数 | 字数 | 要做什么 |" in text
    assert "| 不足 | 达标 |" in text and "| 达标 | 不足 |" in text
    assert "不许靠堆轮次补" in text
    # 场次配额（P0-2）也要出现在纠偏里
    assert "场次配额" in text and "相邻两场不得各 ≥3 句" in text


def test_correction_lines_ok_chars_short_says_extend_lines():
    _issue, text = _floor_blocked(6, 90)
    assert "本集句数 6 已达标" in text
    assert "缺 18 字" in text
    assert "把现有短句补到 18–26 字" in text


def test_correction_both_axes_short_asks_both():
    _issue, text = _floor_blocked(4, 72)
    assert "缺 2 句" in text and "36 字" in text
    assert "既要**新增句**" in text


# =========================================================================== #
# P0-2：场次句数配额 + L1 观测
# =========================================================================== #
def _five_scene_rows(counts):
    """90 秒 = 5 场（W369）：按给定的各场句数造 5 个场镜。"""
    rows = []
    for i, n in enumerate(counts, 1):
        rows.append(_shot(i, f"1-{i}", 18, [(1, _text18())] * n))
    return rows


def test_scene_distribution_flags_silent_and_adjacent_three():
    """W371：无声场允许 0–2 个；相邻两场各 ≥3 句才算挤。"""
    rows = _five_scene_rows([0, 0, 3, 3, 0])
    dist, problems = precheck.scene_line_distribution(rows, 90)
    assert dist == [("1-1", 0), ("1-2", 0), ("1-3", 3), ("1-4", 3), ("1-5", 0)]
    joined = "；".join(problems)
    assert "无声场太多：3 个" in joined and "上限 2 个" in joined
    assert "场1-3/场1-4 相邻各 ≥3 句" in joined and "4 轮" in joined


def test_scene_distribution_compliant_with_silent_scenes():
    rows = _five_scene_rows([2, 1, 0, 3, 1])
    dist, problems = precheck.scene_line_distribution(rows, 90)
    assert dist == [("1-1", 2), ("1-2", 1), ("1-3", 0), ("1-4", 3), ("1-5", 1)]
    assert problems == []
    assert sum(n for _no, n in dist) == 7


def test_scene_quota_is_l0_and_scene_count_stays_l1():
    """W373：句数分布违规（无声场太多 / 某场 >3 / 相邻各 ≥3）升 **L0**；
    场数不足仍是 **L1** 观测（每场 1–3 句后 3 场也装得下 8 句，场数不再是容量必要条件）。"""
    rows = _five_scene_rows([0, 0, 3, 3, 0])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=1, target_duration_sec=90, view="raw")
    quota = [i for i in issues if i["rule"] == "g0_scene_quota"]
    assert quota and quota[0]["kind"] == "L0"
    assert (quota[0].get("detail") or {}).get("scope") == "episode"
    assert "各场句数" in quota[0]["msg"]
    # 建议的合规分布要写进文案（纠偏必须给具体重分布方案）
    assert "建议各场句数改成" in quota[0]["msg"]
    with pytest.raises(precheck.PrecheckBlocked):
        precheck.raise_for_l0(issues, header="x", where_idx=1,
                              actual_seconds=90, target_seconds=90)

    # 场数不足只作 L1
    four = [_shot(i, f"1-{i}", 22, [(1, _text18())] * 2) for i in range(1, 5)]
    issues4 = precheck.check_after_llm(
        SimpleNamespace(shots=four), idx=1, target_duration_sec=90, view="raw")
    count = [i for i in issues4 if i["rule"] == "g0_scene_count"]
    assert count and count[0]["kind"] == "L1"
    assert "只分了 4 场" in count[0]["msg"]
    assert not [i for i in issues4 if i["rule"] == "g0_scene_quota"]


@pytest.mark.asyncio
async def test_persist_writes_episode_level_preflight(
    _isolate_data_dir, db_session,
):
    """集级 L1（场数观测 g0_scene_count）落进 risk_warn_json["text_preflight"]，
    且不被 text_lint 覆盖（不做成「新名+旧名并存」，旧名 W369 已删）。"""
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    db_session.add(DramaProject(id="dw368q", title="t", budget_cny=8.0,
                                spent_cny=0.0, duration_target_sec=90))
    db_session.add(DramaEpisode(id="dw368qe1", drama_id="dw368q", idx=1,
                                status="draft", title="第1集"))
    await db_session.commit()

    t = _text18()
    scenes = [SceneBlock(scene_no=f"1-{i}", scene_asset_id=0, characters=[1],
                         time="夜", content=f"第{i}场对峙")
              for i in range(1, 5)]
    lines = {
        1: [ShotLine(speaker_asset_id=1, text=t)],
        2: [ShotLine(speaker_asset_id=1, text=t)],
        3: [ShotLine(speaker_asset_id=1, text=t)],
        4: [ShotLine(speaker_asset_id=1, text=t)],
    }
    # W373：90 秒预算要 5 场，这里只分 4 场 → `g0_scene_count`（L1 观测，不拦），
    # 句数分布 1,1,1,1 合规（不触发 L0 配额）
    per_scene = [((11, 11), 1), ((11, 11), 1), ((11, 11), 1), ((12, 11), 1)]
    sizes = ("全景", "中景", "近景", "特写")
    cams = ("static", "push_in", "static", "pull_out")
    shots, k = [], 0
    for i, (durs, _n) in enumerate(per_scene, 1):
        for j, dur in enumerate(durs):
            k += 1
            line_group = list(lines[i]) if j == 0 else []
            shots.append(ShotSpec(
                idx=k, scene_no=f"1-{i}", duration_sec=dur,
                scene_desc=f"第{i}场第{j + 1}处对峙", shot_size=sizes[i - 1],
                camera_move=cams[i - 1], lines=line_group))
    result = ScriptResult(idx=1, title="第1集", target_duration_sec=90,
                          scenes=scenes, shots=shots)
    await script.persist_script("dw368q", None, "dw368qe1", result)

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "dw368qe1")
        risk = json.loads(ep.risk_warn_json or "{}")
    pre = risk.get("text_preflight") or []
    assert any(i["rule"] == "g0_scene_count" for i in pre), risk
    assert "text_lint" in risk  # lint_after_persist 也写了，且没把 text_preflight 抹掉


# =========================================================================== #
# P0-3：lint 改整集密度
# =========================================================================== #
def test_budget_band_cannot_coexist_with_old_per_shot_rule():
    """算式证明：旧口径每镜要 4.5×(1-40%) = 2.7 字/秒，90 秒需 243 字 > 预算上限 208。"""
    required_by_old_rule = tl.SPEECH_CHARS_PER_SEC * (1 - tl.DENSITY_TOLERANCE) * 90
    budget_max = 8 * 26
    assert required_by_old_rule == pytest.approx(243.0)
    assert required_by_old_rule > budget_max


def _lint_episode(lines, durs, target=90):
    shots = [{"idx": i + 1, "scene_no": f"1-{i + 1}", "scene_desc": f"第{i + 1}处",
              "duration_sec": durs[i], "asset_ids": [1],
              "lines": [{"speaker_asset_id": 1, "text": t} for t in texts]}
             for i, texts in enumerate(lines)]
    return tl.lint_shots(shots, [{"id": 1, "kind": "character", "name": "沈默"}],
                         target_duration_sec=target)


def test_probe_episode_with_6_lines_140_chars_passes_lint():
    """W367 唯一过闸门的那版（第 3 集 6 句 / 140 字）在新口径下不再报假警。"""
    texts = [["台" * 23 + "。"]] * 6
    issues = _lint_episode([[t] for t in texts], [15, 15, 15, 15, 15, 15])
    codes = [i["code"] for i in issues]
    assert "dialogue_dense" not in codes
    assert "dialogue_sparse" not in codes


def test_lint_flags_too_dense_episode():
    issues = _lint_episode([["台" * 99 + "。"] * 2], [30], target=30)
    hit = [i for i in issues if i["code"] == "dialogue_dense"]
    assert hit and "太密" in hit[0]["message"]


def test_lint_flags_too_sparse_episode():
    issues = _lint_episode([[ "短。" ]], [90])
    hit = [i for i in issues if i["code"] == "dialogue_sparse"]
    assert hit and "太稀" in hit[0]["message"]


def test_zero_line_shot_no_longer_warns_individually():
    # 整集密度 4×24/90 ≈ 1.07 字/秒（在区间内）→ 不报稀疏；零台词镜也不单独报
    issues = _lint_episode([[], ["台" * 23 + "。"] * 4], [45, 45])
    assert [i for i in issues if i["code"] == "dialogue_sparse"] == []
    assert [i for i in issues if (i.get("detail") or {}).get("scope") == "shot"] == []


# =========================================================================== #
# P1-4：单集剧本失败标 failed（W352 的重跑仍可用）
# =========================================================================== #
def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def fake_queue(monkeypatch):
    from backend.app.api import drama_routes

    calls: list[dict] = []

    async def _fake_submit(drama_id, episode_id, stage, owner, **kw):
        calls.append({"drama_id": drama_id, "episode_id": episode_id,
                      "stage": stage, "kw": kw})
        return {"task_id": "task_w368", "status": "queued"}

    monkeypatch.setattr(drama_routes.drama_queue, "submit", _fake_submit)
    return calls


async def _seed_script_case(*, status="draft"):
    async with get_session_factory()() as s:
        from backend.app.services.drama import create_drama_project
        project, _ = await create_drama_project(
            s, owner_user_id=1, title="W368测试", episodes_target=1,
            duration_target_sec=90,
        )
        await s.commit()
        project.outline_json = '{"synopsis": "测试大纲"}'
        await s.commit()
        ep = (await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
        )).scalars().first()
        ep.status = status
        await s.commit()
        return project.id, ep.id


async def _get_ep(ep_id):
    async with get_session_factory()() as s:
        return await s.get(DramaEpisode, ep_id)


async def _add_task(drama_id, ep_id, stage="script", status="queued"):
    async with get_session_factory()() as s:
        tid = f"t_w368_{stage}_{int(_now().timestamp() * 1000) % 10**9}"
        s.add(DramaGenerationTask(
            id=tid, owner_user_id=1, drama_id=drama_id, episode_id=ep_id,
            stage=stage, status=status, created_at=_now(), updated_at=_now()))
        await s.commit()
        return tid


@pytest.mark.asyncio
async def test_single_episode_script_failure_marks_failed_then_rerun(
    _isolate_data_dir, admin_token, fake_queue, monkeypatch,
):
    pid, ep_id = await _seed_script_case()

    async def _boom(*a, **k):
        raise RuntimeError(
            "剧本生成失败：PrecheckBlocked: 第1集剧本自检未通过：第1集·台词下限："
            "本集 4 句 / 71 字")

    calls = {"n": 0}
    real_generate = pipeline.script_mod.generate_script

    async def _boom_once(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:  # 第一次失败，重跑时恢复真实生成
            raise RuntimeError(
                "剧本生成失败：PrecheckBlocked: 第1集剧本自检未通过：第1集·台词下限："
                "本集 4 句 / 71 字")
        return await real_generate(*a, **k)

    monkeypatch.setattr(pipeline.script_mod, "generate_script", _boom_once)
    tid = await _add_task(pid, ep_id, status="failed")  # 模拟队列已置 failed 的任务行
    with pytest.raises(RuntimeError):
        await pipeline.run_stage(tid, pid, ep_id, "script", 1)

    ep = await _get_ep(ep_id)
    assert ep.status == "failed"
    assert ep.error and "台词下限" in ep.error
    # 可读：不保留 "RuntimeError: 剧本生成失败：" 这种重复前缀
    assert not ep.error.startswith("RuntimeError")

    # W352：失败集可重跑该阶段 → 回落 draft、清 error
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{pid}/stage/script", json={
            "episode_id": ep_id, "reason_code": "regenerate", "reason": "剧本失败重跑",
        })
        assert r.status_code == 202, r.text
    ep = await _get_ep(ep_id)
    assert ep.status == "draft" and not (ep.error or "").strip()

    # 重跑成功 → scripted（离线 MockLLM，零媒体）
    await _add_task(pid, ep_id)
    async with get_session_factory()() as s:
        task = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.episode_id == ep_id,
                DramaGenerationTask.status == "queued",
            ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
        )).scalar_one()
        tid2 = task.id
    await pipeline.run_stage(tid2, pid, ep_id, "script", 1)
    ep = await _get_ep(ep_id)
    assert ep.status == "scripted"
    assert not (ep.error or "").strip()
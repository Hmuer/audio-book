"""W373：后处理不动点 / 场次配额升 L0 + 重排填无声场 / 台词上限闸门。

覆盖：
1. **P0-1 后处理跑到不动点**（W372 第 3/13/27 集「判过的 ≠ 写进去的」）：
   - 根因回归：同一场景资产被多场复用时，「场→角色」映射必须是**并集**
     （生成端 `scene_character_maps` 如此，落库端手写循环曾是覆盖 → 生成端挪得动、
     落库端挪不动）；
   - 对落库行 apply **一次**即达闸门，再 apply **零变更**（幂等）；
   - 拆句 + 重排叠加（钻石句）能收敛；趟数上限生效且不无限。
2. **P0-2 场次配额升 L0**：句数分布违规即拦、纠偏给具体重分布方案；
   **轮次重排优先填无声场**（目标镜仍须含说话人）。
3. **P1-3 `g0_dialogue_ceiling`**：句数 >8 或字数 >208（按集时长等比）→ L0。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.services.drama import postprocess, precheck, prompts
from backend.app.services.drama import script as script_mod


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _L18() -> str:
    """18 字台词（W366 每句下限）。"""
    return "台" * 17 + "。"


def _row(idx: int, dur: int, scene_no: str, lines, *, assets=(1, 2),
         scene_asset_id: int | None = None, size: str = "中景",
         camera: str = "static", desc: str | None = None):
    return SimpleNamespace(
        idx=idx, duration_sec=dur, scene_no=scene_no, scene_asset_id=scene_asset_id,
        scene_desc=desc or f"第{idx}镜：主角贴着墙移动，对方步步逼近。",
        shotSize=size, camera_move=camera, emotion="tense",
        lines=[{"speaker_asset_id": s, "text": t, "emotion": "tense"} for s, t in lines],
        asset_ids=list(assets), staging=None,
    )


def _shotted_row(idx: int, dur: int, scene_no: str, scene_asset_id: int,
                 lines, *, assets=(1, 2), size="中景", camera="static"):
    return _row(idx, dur, scene_no, lines, assets=assets,
                scene_asset_id=scene_asset_id, size=size, camera=camera)


def _gate(rows, *, idx: int = 1, target: int = 90):
    return precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=idx,
        target_duration_sec=target, view="persisted",
    )


def _l0(rows, *, idx: int = 1, target: int = 90):
    return {i["rule"] for i in _gate(rows, idx=idx, target=target) if i["kind"] == "L0"}


def _rounds(rows) -> int:
    over = precheck._dialogue_windows(rows)
    return over[0][0] if over else 0


def _texts(rows):
    return [[l["text"] for l in r.lines] for r in rows]


def _ep13_like_rows():
    """W372 第 13 集的落库形状（5 场 × 18 秒、每场 1 镜）：

    - 场 13-4 与 13-5 **共用场景资产 20**，但声明角色不同（{1,2} vs {1,6}）；
    - 句数分布 1,1,2,2,0（这一版在库里判 4 轮、复判不过）。
    """
    t = _L18()
    return [
        _shotted_row(1, 18, "13-1", 18, [(1, t)], size="全景"),
        _shotted_row(2, 18, "13-2", 18, [(1, t)], size="中景"),
        _shotted_row(3, 18, "13-3", 18, [(2, t), (1, t)], size="近景"),
        _shotted_row(4, 18, "13-4", 20, [(1, t), (2, t)], size="特写",
                     camera="pull_out"),
        _shotted_row(5, 18, "13-5", 20, [], assets=(6, 1), size="中景"),
    ]


def _ep13_scenes():
    """与上面同形的场块（场 13-4/13-5 共用场景资产 20）。"""
    return [
        SimpleNamespace(scene_no="13-1", characters=[1, 6], scene_asset_id=18),
        SimpleNamespace(scene_no="13-2", characters=[1, 2], scene_asset_id=18),
        SimpleNamespace(scene_no="13-3", characters=[1, 2], scene_asset_id=18),
        SimpleNamespace(scene_no="13-4", characters=[1, 2], scene_asset_id=20),
        SimpleNamespace(scene_no="13-5", characters=[1, 6], scene_asset_id=20),
    ]


def _maps(scenes):
    return postprocess.scene_character_maps(scenes)


# =========================================================================== #
# P0-1：并集映射（根因）+ 不动点 + 幂等
# =========================================================================== #
def test_scene_character_maps_union_shared_scene_asset():
    """同一场景资产被多场复用时取**并集**——覆盖式会丢角色，生成端挪得动、落库端挪不动。"""
    by_no, by_asset = _maps(_ep13_scenes())
    assert by_no["13-4"] == {1, 2} and by_no["13-5"] == {1, 6}
    assert by_asset[20] == {1, 2, 6}
    assert by_asset[18] == {1, 2, 6}


def test_ep13_shape_reaches_gate_in_one_apply():
    """W372 第 13 集形状：一次 apply 就该过闸门（轮次 ≤3、配额合规）。"""
    rows = _ep13_like_rows()
    assert _rounds(rows) == 4  # 现状确实 4 轮（复判不过）
    by_no, by_asset = _maps(_ep13_scenes())
    out = postprocess.apply(rows, target_sec=90, scene_chars=by_no,
                            scene_char_by_asset=by_asset)
    assert out.unfixable is None
    assert _rounds(out.rows) == 0
    assert _l0(out.rows) == set()
    # 台词逐字不变（只挪位置），且无声场被填上（配额里 0 句场不再空）
    assert [t for r in _texts(out.rows) for t in r] == [t for r in _texts(rows) for t in r]
    assert sum(len(r.lines) for r in out.rows if r.scene_no == "13-5") == 1


def test_apply_is_idempotent_after_fix():
    """修好之后再 apply 一次必须零变更（「判过的 = 写进去的」依赖这一点）。"""
    rows = _ep13_like_rows()
    by_no, by_asset = _maps(_ep13_scenes())
    first = postprocess.apply(rows, target_sec=90, scene_chars=by_no,
                              scene_char_by_asset=by_asset)
    second = postprocess.apply(first.rows, target_sec=90, scene_chars=by_no,
                               scene_char_by_asset=by_asset)
    assert second.notes == [] and second.unfixable is None
    assert _texts(second.rows) == _texts(first.rows)


def test_seven_round_ep27_shape_reaches_gate():
    """W372 第 27 集形状（2,2,2,0,2、首窗 5 轮）：一次 apply 收敛。"""
    t = _L18()
    rows = [
        _shotted_row(1, 18, "27-1", 18, [(1, t), (6, t)], assets=(1, 6),
                     size="全景"),
        _shotted_row(2, 18, "27-2", 18, [(17, t), (1, t)], assets=(17, 1),
                     size="中景"),
        _shotted_row(3, 18, "27-3", 18, [(17, t), (1, t)], assets=(1, 17),
                     size="近景"),
        _shotted_row(4, 18, "27-4", 18, [], assets=(13, 1, 2), size="特写",
                     camera="pull_out"),
        _shotted_row(5, 18, "27-5", 18, [(2, t), (2, t)], size="中景"),
    ]
    scenes = [
        SimpleNamespace(scene_no="27-1", characters=[1, 6], scene_asset_id=18),
        SimpleNamespace(scene_no="27-2", characters=[1, 17], scene_asset_id=18),
        SimpleNamespace(scene_no="27-3", characters=[1, 17], scene_asset_id=18),
        SimpleNamespace(scene_no="27-4", characters=[1, 2], scene_asset_id=18),
        SimpleNamespace(scene_no="27-5", characters=[1, 2], scene_asset_id=18),
    ]
    by_no, by_asset = postprocess.scene_character_maps(scenes)
    assert _rounds(rows) == 5
    out = postprocess.apply(rows, target_sec=90, scene_chars=by_no,
                            scene_char_by_asset=by_asset)
    assert out.unfixable is None and _rounds(out.rows) == 0
    assert _l0(out.rows) == set()


def test_diamond_split_plus_reflow_converges():
    """钻句：既要拆句补下限、又要把超限轮次挪走 —— 一趟跑到不动点，二次零变更。"""
    long_line = "这件事我从头到尾都记得清清楚楚，你别想糊弄过去。"  # 24 字，可拆
    rows = [
        _row(1, 30, "1-1", [(1, long_line), (2, _L18()), (1, _L18()), (2, _L18())]),
        _row(2, 30, "1-2", [(1, _L18())], assets=(1, 2)),
        _row(3, 30, "1-3", [], assets=(1, 2)),
    ]
    assert _rounds(rows) >= 4
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None
    assert _rounds(out.rows) == 0
    # 拆句让首场 4 句变 5 句 → 超过「每场 ≤3 句」时不能靠拆句解决；
    # 这里只断言「终态不再有轮次超限，且二次 apply 零变更」。
    second = postprocess.apply(out.rows, target_sec=90)
    assert second.notes == [] and second.unfixable is None


def test_apply_stops_at_pass_limit(monkeypatch):
    """趟数上限生效：即使每趟都「有变化」也不会无限跑。"""
    calls: list[int] = []
    real = postprocess._apply_once

    def _always_change(rows, **kwargs):
        calls.append(1)
        out, notes, unfix = real(rows, **kwargs)
        # 每趟都改一个字，保证指纹永远在变（模拟未收敛）
        out = list(out)
        out[0] = postprocess._replace_lines(
            out[0], list(postprocess._lines(out[0]))
            + [{"speaker_asset_id": 9, "text": f"追加{len(calls)}", "emotion": "tense"}],
        )
        return out, notes, unfix

    monkeypatch.setattr(postprocess, "_apply_once", _always_change)
    rows = [_row(1, 30, "1-1", [(1, _L18())]), _row(2, 60, "1-2", [(1, _L18())])]
    out = postprocess.apply(rows, target_sec=90)
    assert len(calls) == postprocess._MAX_FIX_PASSES
    assert out.rows


def test_compliant_rows_are_untouched():
    """已合规输入 0 变更（W371 的「不要把已达标的内容改坏」）。"""
    t = _L18()
    rows = [
        _shotted_row(1, 18, "1-1", 1, [(1, t), (2, t)], size="全景"),
        _shotted_row(2, 18, "1-2", 1, [(1, t)], assets=(1, 2), size="中景"),
        _shotted_row(3, 18, "1-3", 1, [], assets=(1, 2), size="近景",
                     camera="pull_out"),
        _shotted_row(4, 18, "1-4", 1, [(2, t), (1, t)], assets=(1, 2), size="中景"),
        _shotted_row(5, 18, "1-5", 1, [(1, t)], assets=(1, 2), size="特写"),
    ]
    out = postprocess.apply(rows, target_sec=90)
    assert out.notes == [] and out.unfixable is None
    assert _texts(out.rows) == _texts(rows)


# =========================================================================== #
# P0-1：落库前复判（判过的 = 写进去的）
# =========================================================================== #
async def _seed_episode(db_session, project_id="pw373", episode_id="pw373e1",
                        duration=90):
    from backend.app.db.models import DramaEpisode, DramaProject

    db_session.add(DramaProject(id=project_id, title="w373", budget_cny=8.0,
                                spent_cny=0.0, duration_target_sec=duration))
    db_session.add(DramaEpisode(id=episode_id, drama_id=project_id, idx=1,
                                status="draft", title="第1集"))
    await db_session.commit()


def _bad_rounds_result():
    """落库视图 4 轮、且无法确定性重排（后处理被 mock 成 identity）。"""
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    t = _L18()
    # 5 场 × 2 短镜（合场后每场 18 秒、各 1 镜）；句数 2,2,1,1,0 →
    # 落库视图首 30 秒 4 轮（后处理被 mock 成 identity，修不了）
    plan = ([1, 2], [1, 2], [1], [1], [])
    sizes = ("全景", "中景", "近景", "特写", "中景")
    scenes = [SceneBlock(scene_no=f"1-{i}", scene_asset_id=0, characters=[1, 2],
                         time="夜", content=f"{sizes[i - 1]}：第{i}场对峙")
              for i in range(1, 6)]
    shots, k = [], 0
    for i, speakers in enumerate(plan, 1):
        for part in range(2):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=f"1-{i}", duration_sec=9,
                scene_desc=f"第{i}-{part + 1}处对峙", shot_size=sizes[i - 1],
                camera_move="static",
                lines=([ShotLine(speaker_asset_id=sp, text=t) for sp in speakers]
                       if part == 0 else []),
            ))
    return ScriptResult(idx=1, title="第1集", target_duration_sec=90,
                        beats=["起", "承", "转"], scenes=scenes, shots=shots)


@pytest.mark.asyncio
async def test_persist_rechecks_final_rows_and_refuses_divergence(
    _isolate_data_dir, db_session, monkeypatch,
):
    """生成端判过、落库行却不过 → 落库前复判必须抛，且一行都不写。"""
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory

    await _seed_episode(db_session)
    # 模拟「生成端判过（L0 空）但落库端算出来不一样」：apply 被 mock 成 identity
    monkeypatch.setattr(
        script_mod.postprocess, "apply",
        lambda rows, **kw: postprocess.PostfixOutcome(rows=list(rows)),
    )
    result = _bad_rounds_result()
    result._persisted_l0_rules = []  # 生成端：PASS
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        await script_mod.persist_script("pw373", 1, "pw373e1", result)
    assert "落库前复判与生成端判定不一致" in str(ei.value)
    assert "g0_dialogue_rounds" in str(ei.value)
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "pw373e1")
        )).scalars().all()
    assert rows == [], "复判不过时不得写任何分镜"


@pytest.mark.asyncio
async def test_persist_skips_recheck_when_generation_did_not_judge(
    _isolate_data_dir, db_session, monkeypatch,
):
    """直调 persist（测试/导入）没有生成端判定 → 跳过复判，仍然落库。"""
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory

    await _seed_episode(db_session)
    monkeypatch.setattr(
        script_mod.postprocess, "apply",
        lambda rows, **kw: postprocess.PostfixOutcome(rows=list(rows)),
    )
    result = _bad_rounds_result()
    assert not hasattr(result, "_persisted_l0_rules")
    await script_mod.persist_script("pw373", 1, "pw373e1", result)
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "pw373e1")
        )).scalars().all()
    assert len(rows) == 5


@pytest.mark.asyncio
async def test_persist_fixes_13_shape_with_union_maps(
    _isolate_data_dir, db_session,
):
    """落库端必须用 `scene_character_maps`（并集）——覆盖式会让重排「挪不动」，
    于是生成端过了闸门、写进去的却仍是 4 轮（W372 第 3/13/27 集的真实根因）。"""
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    await _seed_episode(db_session, project_id="pw373u", episode_id="pw373u1")
    t = _L18()
    # 13 集形状：5 场 × 1 镜 18 秒，1,1,2,2,0；场13-4/13-5 共用场景资产 id=20
    scene_specs = [
        ("13-1", [1, 6], 18, [(1, t)], "全景"),
        ("13-2", [1, 2], 18, [(1, t)], "中景"),
        ("13-3", [1, 2], 18, [(2, t), (1, t)], "近景"),
        ("13-4", [1, 2], 20, [(1, t), (2, t)], "特写"),
        ("13-5", [1, 6], 20, [], "中景"),
    ]
    scenes = [SceneBlock(scene_no=no, scene_asset_id=aid, characters=chars,
                         time="夜", content=f"{size}：第{no}场对峙")
              for no, chars, aid, _lines, size in scene_specs]
    shots, k = [], 0
    for no, _chars, _aid, lines, size in scene_specs:
        for part in range(2):  # 每场 2 个 9 秒短镜 → 合场后 1 个 18 秒长镜
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=no, scene_asset_id=_aid, duration_sec=9,
                scene_desc=f"{no} 第{part + 1}处对峙", shot_size=size,
                camera_move="static",
                lines=([ShotLine(speaker_asset_id=sp, text=t) for sp, t in lines]
                       if part == 0 else []),
            ))
    result = ScriptResult(idx=13, title="第13集", target_duration_sec=90,
                          beats=["起", "承", "转"], scenes=scenes, shots=shots)
    await script_mod.persist_script("pw373u", 1, "pw373u1", result)

    async with get_session_factory()() as s:
        rows = list((await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "pw373u1")
            .order_by(DramaShot.idx)
        )).scalars().all())
    assert len(rows) == 5
    persisted = [
        SimpleNamespace(idx=r.idx, duration_sec=r.duration_sec, scene_no=r.scene_no,
                        scene_asset_id=r.scene_asset_id, scene_desc=r.scene_desc,
                        shot_size=r.shot_size, camera_move=r.camera_move,
                        lines=json.loads(r.lines_json or "[]"),
                        asset_ids=json.loads(r.asset_ids_json or "[]"))
        for r in rows
    ]
    assert _rounds(persisted) == 0, "落库行必须已修好（并集映射才能把台词挪到含说话人的镜）"
    assert "g0_dialogue_rounds" not in _l0(persisted)


# =========================================================================== #
# P0-2：场次配额 L0 + 重排优先填无声场
# =========================================================================== #
def test_reflow_fills_silent_scene_and_passes_quota():
    """相邻两场各 2 句（13 集形状）：重排把一句挪进无声场，分布与轮次同时合规。"""
    t = _L18()
    rows = [
        _row(1, 25, "1-1", [(1, t), (2, t)]),
        _row(2, 20, "1-2", [(1, t), (2, t)]),
        _row(3, 20, "1-3", [], assets=(1, 2)),
        _row(4, 25, "1-4", [(1, t), (2, t)], assets=(1, 2)),
    ]
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    assert move["moves"][0]["silent_scene_fills"] , "重排必须优先填无声场"
    dist, problems, _count = precheck.scene_distribution(out.rows, 90)
    assert problems == [], (dist, problems)


def test_reflow_still_checks_speaker_in_silent_scene():
    """无声场不含说话人时不能用（W362 的「不许看到别人的脸、听到这个人的声音」）。"""
    t = _L18()
    rows = [
        _row(1, 20, "1-1", [(1, t), (2, t), (1, t), (2, t)]),
        _row(2, 20, "1-2", [(1, t)], assets=(1, 2)),
        _row(3, 20, "1-3", [], assets=(9,)),        # 无声场，但里面没有说话人 2
        _row(4, 30, "1-4", [], assets=(1, 2)),
    ]
    out = postprocess.apply(rows, target_sec=90)
    before = [t for r in _texts(rows) for t in r]
    after = [t for r in _texts(out.rows) for t in r]
    assert sorted(after) == sorted(before), "台词必须逐字保留（只挪位置）"
    scene_13 = next(r for r in out.rows if r.scene_no == "1-3")
    assert scene_13.lines == [], "说话人不在场的无声场不许被填"


def test_quota_distribution_violation_is_l0_with_plan():
    t = _L18()
    rows = [
        _row(1, 18, "1-1", [(1, t), (2, t), (1, t)]),
        _row(2, 18, "1-2", [(2, t), (1, t), (2, t)]),
        _row(3, 18, "1-3", [(1, t)]),
        _row(4, 18, "1-4", [], assets=(1, 2)),
        _row(5, 18, "1-5", [(2, t)]),
    ]
    issues = _gate(rows)
    quota = [i for i in issues if i["rule"] == "g0_scene_quota"]
    assert quota and quota[0]["kind"] == "L0"
    msg = quota[0]["msg"]
    assert "相邻各 ≥3 句" in msg
    assert "建议各场句数改成" in msg and "挪到无声场" in msg
    with pytest.raises(precheck.PrecheckBlocked):
        precheck.raise_for_l0(issues, header="x", where_idx=1,
                              actual_seconds=90, target_seconds=90)


def test_quota_correction_names_redistribution():
    t = _L18()
    rows = [
        _row(1, 18, "1-1", [(1, t), (2, t), (1, t)]),
        _row(2, 18, "1-2", [(2, t), (1, t), (2, t)]),
        _row(3, 18, "1-3", [(1, t)]),
        _row(4, 18, "1-4", [], assets=(1, 2)),
        _row(5, 18, "1-5", [(2, t)]),
    ]
    issues = _gate(rows)
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        precheck.raise_for_l0(issues, header="x", where_idx=1,
                              actual_seconds=90, target_seconds=90)
    text = script_mod._precheck_correction(
        ei.value, shot_seconds=30, target_sec=90, max_shots=24, idx=1,
    )
    assert "场次配额" in text
    assert "挪到无声场" in text


def test_scene_count_is_still_l1_observation():
    t = _L18()
    rows = [_row(i, 22, f"1-{i}", [(1, t), (2, t)]) for i in range(1, 5)]  # 4 场
    issues = _gate(rows)
    count = [i for i in issues if i["rule"] == "g0_scene_count"]
    assert count and count[0]["kind"] == "L1"
    assert not [i for i in issues if i["rule"] == "g0_scene_quota"]


# =========================================================================== #
# P1-3：台词上限闸门
# =========================================================================== #
def _ceiling_rows(lines: int, chars: int):
    """把 lines 句均分到 5 场（每场 ≤3 句），**总字数精确等于 chars**。"""
    base, extra = divmod(chars, max(1, lines))
    texts = [("台" * (base + (1 if i < extra else 0) - 1) + "。")
             for i in range(lines)]
    buckets = [0] * 5
    for i in range(lines):
        buckets[i % 5] += 1
    rows, k, pos = [], 0, 0
    for i, n in enumerate(buckets, 1):
        k += 1
        rows.append(_row(k, 18, f"1-{i}", [(1, texts[pos + j]) for j in range(n)]))
        pos += n
    return rows


def test_ceiling_blocks_218_chars():
    """第 16 集形态：8 句 / 218 字 → 超上限 208 → L0。"""
    rows = _ceiling_rows(8, 218)
    issues = _gate(rows)
    hit = [i for i in issues if i["rule"] == "g0_dialogue_ceiling"]
    assert hit and hit[0]["kind"] == "L0"
    assert "218 字" in hit[0]["msg"] and "208 字" in hit[0]["msg"]
    assert "并" in hit[0]["msg"] and "删" in hit[0]["msg"]
    with pytest.raises(precheck.PrecheckBlocked):
        precheck.raise_for_l0(issues, header="x", where_idx=16,
                              actual_seconds=90, target_seconds=90)


def test_ceiling_allows_208_chars_exactly():
    rows = _ceiling_rows(8, 208)
    issues = _gate(rows)
    assert not [i for i in issues if i["rule"] == "g0_dialogue_ceiling"]


def test_ceiling_blocks_nine_lines():
    rows = _ceiling_rows(9, 180)
    assert "g0_dialogue_ceiling" in _l0(rows)


def test_ceiling_scales_with_duration():
    """120 秒上限 = 11 句 / 277 字（等比）；10 句 / 230 字应过。"""
    text = "台" * 22 + "。"  # 23 字 × 10 = 230
    buckets = [2, 2, 2, 2, 2]
    rows, k = [], 0
    for i, n in enumerate(buckets, 1):
        k += 1
        rows.append(_row(k, 20, f"1-{i}", [(1, text)] * n))
    issues = _gate(rows, target=120)
    assert not [i for i in issues if i["rule"] == "g0_dialogue_ceiling"]


def test_ceiling_correction_tells_to_merge_lines():
    rows = _ceiling_rows(8, 218)
    issues = _gate(rows)
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        precheck.raise_for_l0(issues, header="x", where_idx=16,
                              actual_seconds=90, target_seconds=90)
    text = script_mod._precheck_correction(
        ei.value, shot_seconds=30, target_sec=90, max_shots=24, idx=16,
    )
    assert "台词超上限" in text
    assert "并句" in text


def test_prompt_states_hard_ceiling():
    assert "超过 {dialogue_max_lines} 句或 {dialogue_max_chars} 字同样" in prompts.SCRIPT_PROMPT
    assert "场次配额违规即不合格" in prompts.SCRIPT_PROMPT

@pytest.mark.asyncio
async def test_persist_rejects_judged_fail_but_rows_pass(
    _isolate_data_dir, db_session,
):
    """反向不一致（生成端记了不合格、落库行却合格）同样判失败，不静默放过。"""
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    await _seed_episode(db_session, project_id="pw373j", episode_id="pw373j1")
    t = _L18()
    scenes = [SceneBlock(scene_no="1-1", scene_asset_id=0, characters=[1],
                         time="夜", content="中景：门口对峙")]
    shots, k = [], 0
    for part in range(2):
        for _ in range(3):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no="1-1", duration_sec=15,
                scene_desc=f"第{k}处对峙", shot_size="中景", camera_move="static",
                lines=[ShotLine(speaker_asset_id=1, text=t)] if k % 2 else [],
            ))
    result = ScriptResult(idx=1, title="第1集", target_duration_sec=90,
                          beats=["起", "承", "转"], scenes=scenes, shots=shots)
    result._persisted_l0_rules = ["g0_dialogue_floor"]  # 生成端说不过
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        await script_mod.persist_script("pw373j", 1, "pw373j1", result)
    assert "落库前复判与生成端判定不一致" in str(ei.value)
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "pw373j1")
        )).scalars().all()
    assert rows == []

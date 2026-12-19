"""W362：轮次重排的硬约束——**目标镜必须含该台词的说话人**。

背景：W361 的重排只校验目标镜字数容量，可能把 A 的台词挪进只有 B 出镜的镜头，
观众看到 B 的脸、听到 A 的声音（口播错位）。本文件锁定：

1) 目标镜含说话人（`asset_ids` / 场次声明角色 / staging 参与者）才允许挪；
2) 同场优先、跨场（含说话人）允许；
3) 没有任何含说话人的目标 → `unfixable` 且原因 `no_target_shot_for_speaker`，
   台词逐字零改动，绝不硬挪、绝不临时给目标镜加角色；
4) 既有「4 轮可修」样本仍能修好（约束没有把能修的都拦死）；
5) 幂等。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from backend.app.services.drama import postprocess, precheck


def _row(i, dur, scene, lines, assets=(1, 2), size="中景", cam="static", staging=None):
    return SimpleNamespace(
        idx=i, scene_no=scene, scene_asset_id=None, duration_sec=dur,
        asset_ids=list(assets), staging=(staging or {}),
        shot_size=size, camera_move=cam, scene_desc=f"第{i}处", emotion="calm",
        lines=[{"speaker_asset_id": s, "text": t} for s, t in lines],
    )


def _texts(rows):
    return [line["text"] for r in rows for line in r.lines]


def _windows(rows):
    return precheck._dialogue_windows(rows)


def _reflow(rows, **kw):
    return next((n for n in postprocess.apply(rows, target_sec=90, **kw).notes
                 if n["kind"] == "rounds_reflowed"), None)


# 4 轮样本：镜1 的 4 句在首窗里交替说话；尾巴（第 4 句，说话人 2）必须挪到窗口后。
def _four_round_rows(*, later_assets=(1, 2), later_scene="1-1"):
    return [
        _row(1, 20, "1-1", [(1, "一"), (2, "二"), (1, "三"), (2, "四")]),
        _row(2, 20, "1-1", []),
        _row(3, 25, later_scene, [], assets=later_assets),
        _row(4, 25, "1-2", [], assets=(1,)),
    ]


# --------------------------------------------------------------------------- #
# 1) 目标镜含说话人 → 挪过去、窗口下降
# --------------------------------------------------------------------------- #
def test_target_with_speaker_moves_and_window_drops():
    rows = _four_round_rows()
    assert _windows(rows)[0][0] == 4
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None
    assert _windows(out.rows) == []
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    # 目标镜是镜3（窗口起点 30 之后、含说话人 2、同场）
    assert move["moves"][0]["shots"] == [3]
    assert move["moves"][0]["cross_scene_moves"] == []
    # 镜数、单镜时长、台词文本与顺序零改动
    assert [r.duration_sec for r in out.rows] == [20, 20, 25, 25]
    assert _texts(out.rows) == ["一", "二", "三", "四"]


# --------------------------------------------------------------------------- #
# 2) 目标镜不含说话人 → 不挪、unfixable、台词逐字不变
# --------------------------------------------------------------------------- #
def test_target_without_speaker_is_unfixable_and_lines_untouched():
    rows = _four_round_rows(later_assets=(1,))  # 后面两镜都只有角色 1，说话人 2 不在
    before = _texts(rows)
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is not None
    assert out.unfixable["kind"] == "unfixable_dialogue_budget"
    assert out.unfixable["reason"] == "no_target_shot_for_speaker"
    # 一句都不许挪：台词逐字、顺序、镜数、时长全部保持原样
    assert _texts(out.rows) == before
    assert [r.duration_sec for r in out.rows] == [20, 20, 25, 25]
    assert len(out.rows) == 4
    assert not any(n["kind"] == "rounds_reflowed" for n in out.notes)


def test_unfixable_reason_reaches_correction_text():
    issue = precheck.dialogue_budget_issue(
        idx=7, line_count=18, target_sec=90, max_lines=8, max_rounds=4,
        reason="no_target_shot_for_speaker",
    )
    assert "没有出场" in issue["msg"]
    assert "看到别人的脸" in issue["msg"]
    # 没有该原因时，不出现这段话（保持 W361 原文案）
    plain = precheck.dialogue_budget_issue(
        idx=7, line_count=18, target_sec=90, max_lines=8, max_rounds=4)
    assert "没有出场" not in plain["msg"]


# --------------------------------------------------------------------------- #
# 3) 跨场但含说话人 → 允许，并记 cross_scene_move 日志
# --------------------------------------------------------------------------- #
def test_cross_scene_target_allowed_and_logged(caplog):
    rows = _four_round_rows(later_assets=(2,), later_scene="1-2")
    with caplog.at_level(logging.INFO, logger="backend.app.services.drama.postprocess"):
        out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None and _windows(out.rows) == []
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    cross = move["moves"][0]["cross_scene_moves"]
    assert cross and cross[0]["to_scene"] == "1-2" and cross[0]["speaker_asset_id"] == 2
    assert any("cross_scene_move" in rec.getMessage() for rec in caplog.records)


def test_silent_scene_target_preferred_over_same_scene():
    """W373：无声场（0 句场）优先于同场——同场挪动不改变场次分布，填无声场才能把
    「相邻两场各 2 句」这类分布拉回合规（配额 L0）。目标镜仍须含说话人（W362 不变）。"""
    rows = [
        _row(1, 20, "1-1", [(1, "一"), (2, "二"), (1, "三"), (2, "四")]),
        _row(2, 15, "1-2", [], assets=(1, 2)),           # 起点 20 < 30，不可用
        _row(3, 10, "1-2", [], assets=(1, 2)),           # 起点 35，无声场，可用 → 选它
        _row(4, 45, "1-1", [], assets=(1, 2)),           # 起点 45，同场，可用
    ]
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    assert move["moves"][0]["shots"] == [3]
    assert move["moves"][0]["silent_scene_fills"] == [{"scene": "1-2", "shot": 3}]


def test_same_scene_still_preferred_when_no_silent_scene():
    """没有无声场可用时仍按 W362 口径：同场优先于跨场。"""
    rows = [
        _row(1, 20, "1-1", [(1, "一"), (2, "二"), (1, "三"), (2, "四")]),
        _row(2, 15, "1-2", [], assets=(1, 2)),           # 起点 20 < 30，不可用
        _row(3, 10, "1-2", [(1, "五")], assets=(1, 2)),  # 起点 35，跨场，非无声场
        _row(4, 45, "1-1", [], assets=(1, 2)),           # 起点 45，同场
    ]
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    assert move["moves"][0]["shots"] == [4]
    assert move["moves"][0]["cross_scene_moves"] == []


# --------------------------------------------------------------------------- #
# 4) staging 参与者也算「在画面里」（与角色绑定的口径一致）
# --------------------------------------------------------------------------- #
def test_staging_participant_counts_as_present():
    rows = _four_round_rows(later_assets=(), later_scene="1-1")
    # 镜3 没有 asset_ids，但 staging 里明确有说话人 2 出镜
    rows[2].staging = {"participants": [{"assetId": 2, "position": "left_middle"}]}
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None and _windows(out.rows) == []
    assert _texts(out.rows) == ["一", "二", "三", "四"]


def test_scene_declared_characters_count_as_present():
    """场景块声明的角色（script.speaker_binding_warnings 同口径）也算出场。"""
    rows = _four_round_rows(later_assets=(), later_scene="1-1")
    out = postprocess.apply(rows, target_sec=90,
                            scene_chars={"1-1": {1, 2}})
    assert out.unfixable is None and _windows(out.rows) == []


# --------------------------------------------------------------------------- #
# 5) 既有「4 轮可修」样本仍能修好（W361 的样本形状）
# --------------------------------------------------------------------------- #
def test_existing_four_round_sample_still_fixed():
    rows = [
        _row(1, 22, "1-1", [(1, "一"), (2, "二"), (1, "三"), (2, "四")]),
        _row(2, 23, "1-2", [], assets=(1, 2)),
        _row(3, 22, "1-3", [(1, "五")], assets=(1, 2)),
        _row(4, 23, "1-4", [(2, "六")], assets=(1, 2)),
    ]
    assert _windows(rows)[0][0] == 4
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable is None, out.unfixable
    assert _windows(out.rows) == []
    assert _texts(out.rows) == ["一", "二", "三", "四", "五", "六"]
    assert [r.duration_sec for r in out.rows] == [22, 23, 22, 23]


# --------------------------------------------------------------------------- #
# 6) 幂等
# --------------------------------------------------------------------------- #
def test_idempotent_after_speaker_constrained_move():
    rows = _four_round_rows()
    once = postprocess.apply(rows, target_sec=90)
    assert once.unfixable is None
    again = postprocess.apply(once.rows, target_sec=90)
    assert again.notes == [] and again.unfixable is None
    assert _texts(again.rows) == _texts(once.rows)
    assert [r.duration_sec for r in again.rows] == [r.duration_sec for r in once.rows]
    # 原始输入没有被就地改写
    assert _texts(rows) == ["一", "二", "三", "四"]
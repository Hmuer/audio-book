"""W366：台词**下限预算**（6–8 句 / 108–208 字每 90 秒）+ L0 `g0_dialogue_floor`。

背景：为了掐死口播拼接，提示词只给了上限（≤8 句、每 30 秒 ≤3 轮），模型一路收敛到
每集 4.0 句 / 66 字 / 0.74 字/秒——成片几乎没人说话。过度收敛也是质量问题。

本文件锁定：
1) 句数不足或整集字数不足 → L0，文案带「现有 / 下限 / 目标区间 / 轮次上限」数字；
2) 合规下限（6 句 × 18 字 = 108 字）必须能过（下限与「每句 18 字」自洽）；
3) 8 句过；句数够但字数太少仍拦；
4) 下限与既有上限并存：每 30 秒 3 轮仍过、4 轮仍拦；
5) 时长等比（60 秒 → 4–5 句 / 72 字）；
6) 提示词给的是**区间**，不是只给上限，且写明「不许靠堆轮次补」。
"""
from __future__ import annotations

from types import SimpleNamespace

from backend.app.services.drama import precheck, prompts, script

TEXT18 = "冷柜里那口气还没散开，准考证夹烫手啊"  # 18 字
TEXT26 = "冷柜里那口气还没散开，我手里的准考证夹被雨水泡得发烫"  # 26 字（含标点）
assert len(TEXT18) == 18


def _shot(i, dur, lines, *, size="中景", cam="static"):
    return SimpleNamespace(
        idx=i, duration_sec=dur, shot_size=size, camera_move=cam, emotion="tense",
        scene_desc=f"第{i}处：冷柜前的对峙", asset_ids=[1], scene_asset_id=1,
        lines=[{"speaker_asset_id": s, "text": t} for s, t in lines],
    )


def _issue_rules(shots, idx=3, target=90, view="raw"):
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=shots), idx=idx, target_duration_sec=target, view=view)
    return issues


def _floor(shots, **kw):
    return next((i for i in _issue_rules(shots, **kw)
                 if i["rule"] == "g0_dialogue_floor"), None)


def _rounds(shots, **kw):
    return next((i for i in _issue_rules(shots, **kw)
                 if i["rule"] == "g0_dialogue_rounds"), None)


#: 4 句 / 72 字（少于下限）
def _sparse_rows():
    return [
        _shot(1, 22, [(1, TEXT18)]),
        _shot(2, 23, [(2, TEXT18)], size="全景"),
        _shot(3, 22, [(1, TEXT18)], size="近景"),
        _shot(4, 23, [(3, TEXT18)], size="特写"),
    ]


#: 6 句 / 108 字（正好下限，每 30 秒 2 轮）
def _floor_compliant_rows(text=TEXT18):
    return [
        _shot(1, 22, [(1, text)]),
        _shot(2, 23, [(2, text), (2, text)], size="全景"),
        _shot(3, 22, [(1, text)], size="近景"),
        _shot(4, 23, [(2, text), (2, text)], size="特写"),
    ]


#: 8 句 / 208 字（上限，每 30 秒仍 ≤3 轮）
def _ceiling_rows():
    rows = _floor_compliant_rows(text=TEXT26)
    rows[1].lines.append({"speaker_asset_id": 2, "text": TEXT26})
    rows[3].lines.append({"speaker_asset_id": 2, "text": TEXT26})
    return rows


# --------------------------------------------------------------------------- #
# 1) 4 句 → L0，文案带数字；纠偏说「补台词」不是「加镜/堆轮次」
# --------------------------------------------------------------------------- #
def test_four_lines_blocked_with_numbers():
    issue = _floor(_sparse_rows())
    assert issue is not None and issue["kind"] == "L0"
    assert "4 句 / 72 字" in issue["msg"]
    assert "下限 6 句 / 108 字" in issue["msg"]
    assert "6–8 句" in issue["msg"] and "18–26 字" in issue["msg"]
    assert "每 30 秒不超过 3 轮" in issue["msg"]
    assert "不许靠堆轮次" in issue["msg"]


def test_floor_correction_text_is_actionable():
    issues = _issue_rules(_sparse_rows())
    blocked = precheck.PrecheckBlocked(
        "台词过稀", issues=issues, actual_seconds=90, target_seconds=90)
    text = script._precheck_correction(
        blocked, shot_seconds=30, target_sec=90, max_shots=24, idx=3)
    # W368：改写为「分轴计数 + 只补一轴不算过」的说法（不再只说「补台词」）
    assert "本集 4 句" in text and "缺 2 句" in text
    assert "6–8 句" in text and "18–26 字" in text
    assert "108" in text and "208" in text
    assert "≤3 轮" in text
    assert "两条轴" in text and "只补其中一条不算过" in text
    assert "优先「拆句」而不是「新增句」" in text   # W371：拆句优先于新增句
    assert "场次配额" in text and "相邻两场不得各 ≥3 句" in text
    # 不得把「补台词」说成「补镜数」
    assert "补满镜数" not in text


# --------------------------------------------------------------------------- #
# 2) 合规下限 / 上限通过
# --------------------------------------------------------------------------- #
def test_six_lines_meeting_floor_pass():
    rows = _floor_compliant_rows()
    assert precheck.dialogue_totals(rows) == (6, 108)
    assert _floor(rows) is None
    assert _rounds(rows) is None


def test_eight_lines_pass():
    rows = _ceiling_rows()
    assert precheck.dialogue_totals(rows) == (8, 208)
    assert _floor(rows) is None


# --------------------------------------------------------------------------- #
# 3) 句数够但字数太少 → 仍拦
# --------------------------------------------------------------------------- #
def test_seven_short_lines_blocked():
    short = "走" * 7
    rows = _floor_compliant_rows(text=short)
    rows[1].lines.append({"speaker_asset_id": 2, "text": short})
    assert precheck.dialogue_totals(rows) == (7, 49)
    issue = _floor(rows)
    assert issue is not None
    assert "7 句 / 49 字" in issue["msg"] and "下限 6 句 / 108 字" in issue["msg"]


# --------------------------------------------------------------------------- #
# 4) 与既有上限并存：3 轮边界过、4 轮仍拦
# --------------------------------------------------------------------------- #
def test_three_rounds_boundary_still_passes():
    rows = [
        _shot(1, 22, [(1, TEXT18), (2, TEXT18), (1, TEXT18)]),
        _shot(2, 23, [(1, TEXT18)], size="全景"),
        _shot(3, 22, [(1, TEXT18)], size="近景"),
        _shot(4, 23, [(1, TEXT18)], size="特写"),
    ]
    assert precheck.dialogue_totals(rows) == (6, 108)
    assert _floor(rows) is None
    assert _rounds(rows) is None


def test_four_rounds_still_blocked_while_floor_passes():
    rows = [
        _shot(1, 22, [(1, TEXT18), (2, TEXT18), (1, TEXT18), (2, TEXT18)]),
        _shot(2, 23, [(1, TEXT18)], size="全景"),
        _shot(3, 22, [(2, TEXT18)], size="近景"),
    ]
    assert precheck.dialogue_totals(rows) == (6, 108)
    assert _floor(rows) is None
    rounds = _rounds(rows)
    assert rounds is not None and rounds["kind"] == "L0"


# --------------------------------------------------------------------------- #
# 5) 按集时长等比：60 秒 → 4–5 句 / 72 字
# --------------------------------------------------------------------------- #
def test_budget_scales_with_duration():
    budget = precheck.dialogue_floor_budget(60)
    assert (budget["min_lines"], budget["max_lines"]) == (4, 5)
    assert (budget["min_chars"], budget["max_chars"]) == (72, 139)
    assert precheck.dialogue_floor_budget(90)["min_chars"] == 108

    three = [
        _shot(1, 20, [(1, TEXT18)]),
        _shot(2, 20, [(2, TEXT18)], size="全景"),
        _shot(3, 20, [(1, TEXT18)], size="近景"),
    ]
    issue = _floor(three, target=60)
    assert issue is not None and "下限 4 句 / 72 字" in issue["msg"]

    four = [
        _shot(1, 15, [(1, TEXT18)]),
        _shot(2, 15, [(2, TEXT18)], size="全景"),
        _shot(3, 15, [(1, TEXT18)], size="近景"),
        _shot(4, 15, [(1, TEXT18)], size="特写"),
    ]
    assert precheck.dialogue_totals(four) == (4, 72)
    assert _floor(four, target=60) is None


def test_no_floor_without_target_duration():
    """没有目标时长（老调用/单测）时不猜下限，避免误拦。"""
    assert _floor(_sparse_rows(), target=0) is None


# --------------------------------------------------------------------------- #
# 6) 落库视图同样判（生成端与写库端一份口径）
# --------------------------------------------------------------------------- #
def test_persisted_view_also_flags_floor():
    issue = _floor(_sparse_rows(), view="persisted")
    assert issue is not None and "4 句 / 72 字" in issue["msg"]


# --------------------------------------------------------------------------- #
# 7) 提示词给区间（不是只给上限），并写明不许堆轮次
# --------------------------------------------------------------------------- #
def test_prompt_states_interval_and_no_round_stuffing():
    assert "少于 {dialogue_min_lines} 句或 {dialogue_min_chars} 字" in prompts.SCRIPT_PROMPT
    assert "{dialogue_min_lines}–{dialogue_max_lines} 句" in prompts.SCRIPT_PROMPT
    assert "{line_chars_floor}–{line_chars_ceil} 字" in prompts.SCRIPT_PROMPT
    assert "不许靠堆轮次补" in prompts.SCRIPT_PROMPT
    assert "无声镜 ≠ 少信息" in prompts.SCRIPT_PROMPT
    # 旧文案「宁可少写，不要多写」是过度收敛的诱因，必须消失
    assert "宁可少写" not in prompts.SCRIPT_PROMPT
    # 文案不变量：下限与「6 句 × 18 字」自洽
    budget = precheck.dialogue_floor_budget(90)
    assert budget["min_lines"] * budget["line_chars_floor"] == budget["min_chars"]
    assert budget["max_lines"] * budget["line_chars_ceil"] == budget["max_chars"]
"""W361：确定性后处理（时长归一 / 轮次重排 / 机位兜底）。

规则边界：不改台词文本、不删句、不改镜数；修不动时返回 `unfixable_dialogue_budget`。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.app.services.drama import postprocess, precheck, script

#: W366：整集台词下限是 6 句 / 108 字，后处理夹具必须给出合规的句长（不影响轮次/时长断言）
_L18 = "台" * 17 + "。"  # 18 字


def _row(i, dur, size, cam, desc, lines, assets=(1, 2)):
    """落库行夹具：`assets` 是本镜出场资产（W362 起重排据此判「说话人在不在画面里」）。"""
    return SimpleNamespace(
        idx=i, scene_no=f"1-{i}", scene_asset_id=1, duration_sec=dur,
        asset_ids=list(assets),
        shot_size=size, camera_move=cam, scene_desc=desc, emotion="calm",
        lines=[{"speaker_asset_id": s, "text": t} for s, t in lines],
    )


def _fixable_rows():
    """90 秒 4 镜：首窗 4 轮，尾巴可挪到第 3 镜（容量足够）。

    W366：6 句 × 18 字 = 108 字，正好落在整集台词下限，避免夹具被「太稀」闸门拦下。
    """
    return [
        _row(1, 22, "全景", "static", "开场门口", [(1, _L18), (2, _L18), (1, _L18), (2, _L18)]),
        _row(2, 23, "中景", "push_in", "柜台前", []),
        _row(3, 22, "近景", "static", "账本", [(1, _L18)]),
        _row(4, 23, "特写", "pull_out", "雨夜", [(2, _L18)]),
    ]


def _texts(rows):
    return [line["text"] for r in rows for line in r.lines]


def _l0(rows, idx=1, target=90):
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=idx, target_duration_sec=target, view="persisted")
    return [i["rule"] for i in issues if i["kind"] == "L0"]


# --------------------------------------------------------------------------- #
# 1) 时长归一
# --------------------------------------------------------------------------- #
def test_duration_normalized_from_122_to_90():
    rows = [
        _row(1, 40, "全景", "static", "门口", [(1, "一")]),
        _row(2, 42, "中景", "push_in", "柜台", [(2, "二")]),
        _row(3, 40, "近景", "static", "账本", [(1, "三")]),
    ]
    out = postprocess.apply(rows, target_sec=90)
    assert sum(r.duration_sec for r in out.rows) == 90
    assert all(1 <= r.duration_sec <= postprocess._max_shot_seconds() for r in out.rows)
    assert out.notes[0]["kind"] == "duration_normalized"
    # 镜头数不变、台词不变
    assert len(out.rows) == 3 and _texts(out.rows) == ["一", "二", "三"]
    # 归一后在容差内
    total = sum(r.duration_sec for r in out.rows)
    assert abs(total - 90) / 90.0 <= precheck.DURATION_SUM_TOLERANCE


def test_duration_within_band_is_untouched():
    rows = [_row(1, 24, "全景", "static", "门口", [(1, "一")]),
            _row(2, 23, "中景", "push_in", "柜台", [(2, "二")]),
            _row(3, 22, "近景", "static", "账本", [(1, "三")]),
            _row(4, 23, "特写", "pull_out", "雨夜", [(2, "四")])]
    out = postprocess.apply(rows, target_sec=90)
    assert out.notes == [] and out.unfixable is None
    assert [r.duration_sec for r in out.rows] == [24, 23, 22, 23]


# --------------------------------------------------------------------------- #
# 2) 轮次重排（只挪时间轴位置）
# --------------------------------------------------------------------------- #
def test_rounds_reflow_passes_and_only_moves_lines():
    rows = _fixable_rows()
    before_max = precheck._dialogue_windows(rows)[0][0]
    assert before_max == 4
    out = postprocess.apply(rows, target_sec=90)
    assert precheck._dialogue_windows(out.rows) == []
    # 镜数、单镜时长、台词文本与顺序都不变
    assert [r.duration_sec for r in out.rows] == [22, 23, 22, 23]
    assert _texts(out.rows) == _texts(rows)
    move = next(n for n in out.notes if n["kind"] == "rounds_reflowed")
    assert move["moves"][0]["turns"] >= 1
    assert out.unfixable is None


# --------------------------------------------------------------------------- #
# 3) 修不动：诚实报错 + 台词零改动
# --------------------------------------------------------------------------- #
def _unfixable_rows():
    turns = [1, 2] * 9  # 18 句交替 → 18 轮
    rows = []
    for i, dur in enumerate([30, 30, 30], 1):
        rows.append(_row(i, dur, ("全景", "中景", "近景")[i - 1],
                         ("static", "push_in", "static")[i - 1],
                         f"第{i}处", [(turns[(i - 1) * 6 + j], f"句{i}-{j}")
                                      for j in range(6)]))
    return rows


def test_unfixable_returns_marker_and_keeps_all_lines():
    rows = _unfixable_rows()
    before = _texts(rows)
    out = postprocess.apply(rows, target_sec=90)
    assert out.unfixable and out.unfixable["kind"] == "unfixable_dialogue_budget"
    assert out.unfixable["line_count"] == 18
    assert out.unfixable["max_lines"] == 8
    assert out.unfixable["max_rounds"] > precheck.DIALOGUE_ROUNDS_PER_30S
    # 台词一句不少、顺序不变、镜数不变
    assert _texts(out.rows) == before
    assert len(out.rows) == 3


def test_budget_correction_has_numbers_and_deletion_priority():
    issues = [precheck.dialogue_budget_issue(
        idx=7, line_count=18, target_sec=90, max_lines=8, max_rounds=8)]
    issue = issues[0]
    assert issue["rule"] == "g0_dialogue_budget_unfixable" and issue["kind"] == "L0"
    assert "18 句台词" in issue["msg"] and "上限是 8 句" in issue["msg"]
    assert "必须删句" in issue["msg"]
    blocked = precheck.PrecheckBlocked(
        "预算不可修", issues=issues, actual_seconds=90, target_seconds=90)
    text = script._precheck_correction(blocked, shot_seconds=30, target_sec=90,
                                      max_shots=24, idx=7)
    assert "18 句台词" in text and "8 句" in text
    assert "删句" in text and "语气填充" in text
    assert "重复信息" in text and "旁枝" in text


# --------------------------------------------------------------------------- #
# 4) 幂等
# --------------------------------------------------------------------------- #
def test_idempotent_zero_changes_for_compliant_and_fixed_rows():
    rows = _fixable_rows()
    out = postprocess.apply(rows, target_sec=90)
    assert postprocess.apply(out.rows, target_sec=90).notes == []
    again = postprocess.apply(out.rows, target_sec=90)
    assert _texts(again.rows) == _texts(out.rows)
    assert [r.duration_sec for r in again.rows] == [r.duration_sec for r in out.rows]
    # 原输入没被就地改写
    assert [r.duration_sec for r in rows] == [22, 23, 22, 23]
    assert _texts(rows) == [_L18] * 6


# --------------------------------------------------------------------------- #
# 5) 机位兜底（收窄：全 static + 存在 ≥8 秒镜，只改中间一镜）
# --------------------------------------------------------------------------- #
def test_camera_fallback_only_middle_shot():
    rows = [_row(i, dur, ("全景", "中景", "近景", "特写")[(i - 1) % 4], "static",
                 f"第{i}处", [])
            for i, dur in enumerate([22, 23, 22, 23], 1)]
    out = postprocess.apply(rows, target_sec=90)
    cams = [r.camera_move for r in out.rows]
    assert cams == ["static", "static", "pull_out", "static"]  # 中间一镜（4//2=2）
    assert out.notes[0]["kind"] == "deterministic_camera_variety"
    assert out.notes[0]["shot"] == 3
    # 幂等
    assert postprocess.apply(out.rows, target_sec=90).notes == []


def test_camera_fallback_skipped_without_long_shot():
    rows = [_row(i, 5, ("全景", "中景", "近景")[(i - 1) % 3], "static",
                 f"第{i}处", []) for i in range(1, 4)]
    out = postprocess.apply(rows, target_sec=15)
    assert [r.camera_move for r in out.rows] == ["static", "static", "static"]


# --------------------------------------------------------------------------- #
# 6) 修好之后三条风格闸门仍全过（修一个不能坏另一个）
# --------------------------------------------------------------------------- #
def test_style_gates_all_pass_after_fix():
    out = postprocess.apply(_fixable_rows(), target_sec=90)
    assert _l0(out.rows) == []
    sizes = {r.shot_size for r in out.rows}
    cams = {r.camera_move for r in out.rows}
    descs = [r.scene_desc for r in out.rows]
    assert len(sizes) >= 3 and len(cams) >= 2 and len(descs) == len(set(descs))


# --------------------------------------------------------------------------- #
# 7) 生成端接线：后处理在闸门之前，修好后不再抛 PrecheckBlocked
# --------------------------------------------------------------------------- #
class _OneShotLLM:
    def __init__(self, result):
        self.result = result

    async def chat_structured(self, prompt, schema, **kw):
        return self.result


def _script_result_for_fixable():
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    specs = [
        # push_in 会把 legacy 景别压成「全景」，所以只放在本身就是全景的场
        # W373：单场最多 3 句（场次配额 L0）——4 轮拆成 3 句 + 1 句（相邻场）
        ("1-1", "全景", "push_in", [11, 11], [[ShotLine(speaker_asset_id=1, text=_L18),
                                                ShotLine(speaker_asset_id=2, text=_L18),
                                                ShotLine(speaker_asset_id=1, text=_L18)], []]),
        ("1-2", "中景", None, [12, 11], [[ShotLine(speaker_asset_id=2, text=_L18)], []]),
        ("1-3", "近景", None, [11, 11], [[ShotLine(speaker_asset_id=1, text=_L18)], []]),
        ("1-4", "特写", None, [12, 11], [[ShotLine(speaker_asset_id=2, text=_L18)], []]),
    ]
    scenes, shots, k = [], [], 0
    for scene_no, size, cam, durs, line_groups in specs:
        scenes.append(SceneBlock(scene_no=scene_no, scene_asset_id=1, characters=[1, 2],
                                 time="夜", content=f"{size}：第{scene_no}场。"))
        for part, dur in enumerate(durs):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=scene_no, duration_sec=dur,
                scene_desc=f"{scene_no} 第{part + 1}处",
                shot_size=size, camera_move=(cam or "static"),
                lines=list(line_groups[part]),
            ))
    return ScriptResult(idx=1, title="测试集", target_duration_sec=90,
                        beats=["起", "承", "转"], scenes=scenes, shots=shots)


@pytest.mark.asyncio
async def test_generate_once_passes_after_deterministic_fix(monkeypatch):
    from backend.app.db.models import DramaProject

    monkeypatch.setattr(script.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(script, "_record_script_retry_usage",
                        lambda *a, **k: __import__("asyncio").sleep(0))
    project = DramaProject(id="p_w361", owner_user_id=1, title="测试集",
                           duration_target_sec=90)
    result = await script._generate_script_once(
        _OneShotLLM(_script_result_for_fixable()), project, 1, "",
        characters=[], allow_director=False,
    )
    assert result is not None

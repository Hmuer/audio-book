"""W348：把「差一项」变成硬闸门（纯本地、零媒体、零 LLM）。

覆盖：
- 对白轮次改为**滑动 30 秒窗口**（W346 的按场摊派会让 90 秒场容 9 轮，
  第 3/5/6/18 集 4 轮因此漏过）；
- 新增 `g0_shot_size_variety`（≥3 种景别）/ `g0_camera_variety`（≥2 种且至少
  1 种非 static）/ `g0_desc_duplicate`（归一化前 40 字不得重复）；
- 三条规则的纠正文案必须带具体数量与镜号；
- 时长已达标、只有风格项不合格时，纠偏**不得**要求「补满」镜数；
- 镜头语言未生效（shotSize 全空）只 L1，不判死（degraded 已可见）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.app.services.drama import precheck, script


def _line(speaker=1, text="台词"):
    return SimpleNamespace(speaker_asset_id=speaker, text=text)


def _shot(*, idx=1, duration=30, scene_no="1-1", size="中景", camera="static",
          desc=None, lines=()):
    return SimpleNamespace(
        idx=idx, scene_no=scene_no, duration_sec=duration, scene_desc=desc,
        shot_size=size, camera_move=camera, emotion="calm",
        lines=[_line(s, t) for s, t in lines],
    )


def _rules(issues, kind="L0"):
    return {i["rule"] for i in issues if i["kind"] == kind}


def _issues(shots, *, idx=1, target=90, view="persisted"):
    """默认按落库视图判（合并场镜 + 导演增强后的景别/机位）。"""
    return precheck.check_after_llm(
        SimpleNamespace(shots=list(shots)), idx=idx, target_duration_sec=target, view=view,
    )


def _blocked(shots, *, idx=1, target=90):
    """跑闸门并抛 PrecheckBlocked（拿到真实 issues，供纠偏文案测试）。"""
    with pytest.raises(precheck.PrecheckBlocked) as ei:
        precheck.raise_for_l0(
            _issues(shots, idx=idx, target=target),
            header=f"第{idx}集剧本自检未通过", where_idx=idx,
            actual_seconds=sum(int(s.duration_sec) for s in shots),
            target_seconds=target,
        )
    return ei.value


def _correction(blocked, *, target=90, shot_seconds=30, idx=1):
    return script._precheck_correction(
        blocked, shot_seconds=shot_seconds, target_sec=target, max_shots=24, idx=idx,
    )


# --------------------------------------------------------------------------- #
# 1) 对白轮次：滑动 30 秒窗口（回归 W346 的按场摊派漏洞）
# --------------------------------------------------------------------------- #
def test_rounds_window_blocks_four_packed_in_first_30s():
    """90 秒里 4 轮挤在首 30 秒：旧实现 allowed=3*ceil(90/30)=9 → 会放过。

    W373：场次配额升 L0 后，夹具必须同时满足「每场 ≤3 句、相邻不各 ≥3 句」，
    所以把 4 轮拆到两个相邻的短场里（3 句 + 1 句），不靠单场 4 句。
    """
    t = "台" * 26 + "。"  # 27 字：6 句 = 162 字，满足 W366 的整集区间
    shots = [
        _shot(idx=1, duration=20, scene_no="1-1", size="中景", camera="static",
              desc="门口对峙", lines=[(1, t), (2, t), (1, t)]),
        _shot(idx=2, duration=20, scene_no="1-2", size="全景", camera="push_in",
              desc="退到柜台后", lines=[(2, t)]),
        _shot(idx=3, duration=25, scene_no="1-3", size="近景", camera="static",
              desc="低头看账单", lines=[(1, t)]),
        _shot(idx=4, duration=25, scene_no="1-4", size="特写", camera="pull_out",
              desc="指尖发抖", lines=[(2, t)]),
    ]
    issues = _issues(shots)
    assert _rules(issues) == {"g0_dialogue_rounds"}
    hit = [i for i in issues if i["rule"] == "g0_dialogue_rounds"][0]
    assert "对白 4 轮" in hit["msg"] and "超出 1 轮" in hit["msg"]
    assert hit["where"] == "第1集·0–30 秒窗口"
    assert "镜1" in hit["msg"]  # 指出涉及哪几镜


def test_rounds_window_passes_three_changes_per_window():
    """90 秒 6 句交替（共 5 次 speaker 变更）均匀铺开：每个 30 秒窗口 ≤3 轮。"""
    shot = _shot(duration=90, desc="长镜跟随",
                 lines=[(s, f"第{i}句") for i, s in enumerate([1, 2, 1, 2, 1, 2], 1)])
    issues = _issues([shot])
    assert "g0_dialogue_rounds" not in _rules(issues)


def test_rounds_correction_carries_window_rounds_and_shots():
    t = "台" * 17 + "。"  # 18 字 × 6 句 = 108（W366 下限）
    shots = [
        _shot(idx=1, duration=20, scene_no="1-1", size="中景", camera="static",
              desc="门口对峙", lines=[(1, t), (2, t), (1, t)]),
        _shot(idx=2, duration=20, scene_no="1-2", size="全景", camera="push_in",
              desc="退到柜台后", lines=[(2, t)]),
        _shot(idx=3, duration=25, scene_no="1-3", size="近景", camera="static",
              desc="低头看账单", lines=[(1, t)]),
        _shot(idx=4, duration=25, scene_no="1-4", size="特写", camera="pull_out",
              desc="指尖发抖", lines=[(2, t)]),
    ]
    blocked = _blocked(shots)
    text = _correction(blocked)
    assert "对白 4 轮" in text and "超出 1 轮" in text
    assert "拆场不拆镜" in text


# --------------------------------------------------------------------------- #
# 2) 景别多样性
# --------------------------------------------------------------------------- #
def test_shot_size_variety_blocks_two_kinds_and_names_shots():
    t = "台" * 17 + "。"  # 18 字
    # W373：每场 2 句（140 秒 4 场 × 30 秒），场次配额 L0 也过
    shots = [
        _shot(idx=1, scene_no="1-1", size="中景", camera="static", desc="门口",
              lines=[(1, t), (1, t)]),
        _shot(idx=2, scene_no="1-2", size="中景", camera="push_in", desc="柜台",
              lines=[(1, t), (1, t)]),
        _shot(idx=3, scene_no="1-3", size="近景", camera="static", desc="账单",
              lines=[(1, t), (1, t)]),
        _shot(idx=4, scene_no="1-4", size="近景", camera="pull_out", desc="走廊",
              lines=[(1, t), (1, t)]),
    ]
    issues = _issues(shots, target=120)
    assert "g0_shot_size_variety" in _rules(issues)
    hit = [i for i in issues if i["rule"] == "g0_shot_size_variety"][0]
    assert "只有 2 种景别（中景/近景）" in hit["msg"]
    assert "镜1=中景" in hit["msg"] and "镜4=近景" in hit["msg"]
    assert "至少需要 3 种" in hit["msg"]


def test_shot_size_variety_passes_three_kinds():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="门口"),
        _shot(idx=2, size="全景", camera="push_in", desc="柜台"),
        _shot(idx=3, size="近景", camera="static", desc="账单"),
    ]
    assert "g0_shot_size_variety" not in _rules(_issues(shots))


def test_shot_size_alias_and_empty_degrades_to_l1():
    """shotSize（JSON 别名）可读；全空视为镜头语言未生效，只 L1 不判死。"""
    assert precheck._shot_size({"shotSize": "全景"}) == "全景"
    shots = [_shot(idx=i, size="", desc=f"第{i}处") for i in range(1, 5)]
    issues = _issues(shots, target=120)
    assert "g0_shot_size_variety" not in _rules(issues)
    assert "g0_shot_size_missing" in _rules(issues, "L1")


# --------------------------------------------------------------------------- #
# 3) 机位多样性
# --------------------------------------------------------------------------- #
def test_camera_all_static_blocks():
    shots = [_shot(idx=i, size=("中景", "全景", "近景")[i % 3], desc=f"第{i}处")
             for i in range(1, 4)]
    issues = _issues(shots)
    assert "g0_camera_variety" in _rules(issues)
    hit = [i for i in issues if i["rule"] == "g0_camera_variety"][0]
    assert "全部为 static" in hit["msg"]
    assert "push_in/pull_out/pan/tilt" in hit["msg"]
    assert "镜1=static" in hit["msg"]


def test_camera_static_plus_push_in_passes():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="门口"),
        _shot(idx=2, size="全景", camera="push_in", desc="柜台"),
        _shot(idx=3, size="近景", camera="static", desc="账单"),
    ]
    assert "g0_camera_variety" not in _rules(_issues(shots))


def test_camera_single_kind_non_static_blocks():
    shots = [_shot(idx=i, size=("中景", "全景", "近景")[i % 3],
                   camera="push_in", desc=f"第{i}处") for i in range(1, 4)]
    issues = _issues(shots)
    hit = [i for i in issues if i["rule"] == "g0_camera_variety"][0]
    assert "只有 1 种机位（push_in）" in hit["msg"]
    assert "至少需要 2 种" in hit["msg"]


# --------------------------------------------------------------------------- #
# 4) 描述重复
# --------------------------------------------------------------------------- #
def test_desc_duplicate_blocks_across_punctuation_and_space():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="他 抬眼，看向门口。"),
        _shot(idx=2, size="全景", camera="push_in", desc="他抬眼看 向门口"),
        _shot(idx=3, size="近景", camera="static", desc="他低头翻账单"),
    ]
    issues = _issues(shots)
    assert "g0_desc_duplicate" in _rules(issues)
    hit = [i for i in issues if i["rule"] == "g0_desc_duplicate"][0]
    assert "镜1、镜2" in hit["msg"]
    assert hit["where"].endswith("镜1、镜2")


def test_desc_distinct_passes():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="他抬眼看门口"),
        _shot(idx=2, size="全景", camera="push_in", desc="他后退半步握紧账单"),
    ]
    assert "g0_desc_duplicate" not in _rules(_issues(shots))


def test_desc_duplicate_ignores_empty_and_short_prefix_collision():
    """空描述不参与重复判定；前 40 字不同即不算重复。"""
    empty = [_shot(idx=1, desc=""), _shot(idx=2, desc="   "), _shot(idx=3, desc="门口")]
    assert "g0_desc_duplicate" not in _rules(_issues(empty))
    long_a = "甲" * 40 + "后面的内容完全不同一"
    long_b = "甲" * 40 + "后面的内容完全不同二"
    pair = [_shot(idx=1, desc=long_a, size="中景", camera="static"),
            _shot(idx=2, desc=long_b, size="全景", camera="push_in")]
    # 前 40 字相同 → 按口径仍算重复（这是刻意选的严格口径）
    assert "g0_desc_duplicate" in _rules(_issues(pair))


# --------------------------------------------------------------------------- #
# 5) 纠正文案：风格项不合格时不得要求「补满」镜数
# --------------------------------------------------------------------------- #
def test_style_only_correction_keeps_duration_and_lists_shots():
    t = "台" * 17 + "。"  # 18 字
    # W373：每场 2 句（140 秒 4 场 × 30 秒），场次配额 L0 也过
    shots = [
        _shot(idx=1, scene_no="1-1", size="中景", camera="static", desc="门口",
              lines=[(1, t), (1, t)]),
        _shot(idx=2, scene_no="1-2", size="中景", camera="push_in", desc="柜台",
              lines=[(1, t), (1, t)]),
        _shot(idx=3, scene_no="1-3", size="近景", camera="static", desc="账单",
              lines=[(1, t), (1, t)]),
        _shot(idx=4, scene_no="1-4", size="近景", camera="pull_out", desc="走廊",
              lines=[(1, t), (1, t)]),
    ]
    blocked = _blocked(shots, target=120)
    assert "g0_shot_size_variety" in {i["rule"] for i in blocked.issues}
    text = _correction(blocked, target=120)
    assert "不要改镜数与总时长" in text
    assert "只有 2 种景别（中景/近景）" in text
    assert "镜1=中景" in text
    assert "补满" not in text and "不得少于" not in text
    assert "降到" not in text


def test_duration_over_correction_still_asks_reduce():
    """风格分支不能吃掉原有的超长分支（W346 语义保持）。"""
    blocked = precheck.PrecheckBlocked(
        "时长不符",
        issues=[{"where": "第27集·镜合计", "rule": "g0_duration_sum", "kind": "L0",
                 "msg": "各镜时长合计 100 秒，与目标 90 秒偏差超过 10%"}],
        actual_seconds=100, target_seconds=90,
    )
    text = _correction(blocked, target=90)
    assert "减少" in text and "降到" in text
    assert "补满" not in text and "不得少于" not in text


def test_issue_lines_pass_through_all_new_rules():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="他抬眼看门口。"),
        _shot(idx=2, size="中景", camera="static", desc="他抬眼看门口"),
        _shot(idx=3, size="近景", camera="static", desc="他低头翻账单"),
    ]
    blocked = _blocked(shots)
    detail = script._precheck_issue_lines(blocked)
    assert "g0_shot_size_variety" not in detail  # 只列 where/msg，不列 rule
    assert "第1集·景别" in detail
    assert "第1集·机位" in detail
    assert "镜1、镜2" in detail


# --------------------------------------------------------------------------- #
# 6) 视图分工与落库契约：风格三项只对「合并 + 导演增强后」的镜判
# --------------------------------------------------------------------------- #
def test_raw_view_does_not_apply_style_gates():
    shots = [
        _shot(idx=1, size="中景", camera="static", desc="门口"),
        _shot(idx=2, size="近景", camera="static", desc="柜台"),
        _shot(idx=3, size="中景", camera="static", desc="账单"),
    ]
    raw = _issues(shots, view="raw")
    assert "g0_shot_size_variety" not in {i["rule"] for i in raw}
    assert "g0_camera_variety" not in {i["rule"] for i in raw}
    persisted = _issues(shots, view="persisted")
    assert "g0_shot_size_variety" in {i["rule"] for i in persisted}
    assert "g0_camera_variety" in {i["rule"] for i in persisted}


def _script_result_with_sizes(sizes, cameras=None):
    """scene 模式下每场合并为一镜；景别由场正文决定（旧数据回退）。"""
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )
    cameras = cameras or ["static"] * len(sizes)
    k = 0
    scenes, shots = [], []
    for i, size in enumerate(sizes, 1):
        scenes.append(SceneBlock(
            scene_no=f"1-{i}", characters=[1], time="夜",
            content=f"{size}：第{i}场上演对峙。",
        ))
        for _ in range(2):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=f"1-{i}", duration_sec=11,
                scene_desc=f"{size}：镜{k}的动作", lines=[ShotLine(text="台词")],
                camera_move=cameras[i - 1],
                shot_size=size,
            ))
    return ScriptResult(
        idx=1, title="测试集", target_duration_sec=11 * 2 * len(sizes),
        beats=["起", "承", "转"], scenes=scenes, shots=shots,
    )


def test_persisted_gate_reads_what_merge_will_write():
    """scene 模式合场后落库值 = 被校验值；三种景别 → 通过，两种 → 拦。"""
    ok = script.shots_for_persist(
        _script_result_with_sizes(["全景", "近景", "特写"],
                                  ["static", "pull_out", "static"]),
        character_ids={1})
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=ok), idx=1, target_duration_sec=66, view="persisted")
    assert "g0_shot_size_variety" not in {i["rule"] for i in issues}
    assert "g0_camera_variety" not in {i["rule"] for i in issues}

    bad = script.shots_for_persist(_script_result_with_sizes(["中景", "中景", "中景"]),
                                   character_ids={1})
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=bad), idx=1, target_duration_sec=66, view="persisted")
    hit = [i for i in issues if i["rule"] == "g0_shot_size_variety"]
    assert hit and "只有 1 种景别（中景）" in hit[0]["msg"]
    assert "g0_camera_variety" in {i["rule"] for i in issues}

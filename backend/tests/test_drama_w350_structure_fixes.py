"""W350：修 W349 暴露的三个结构问题（纯本地、零媒体、零 LLM 计费）。

覆盖：
- P0-1 `beats` 单项上限 60 → 120 字；超限纠偏要求**拆成两条拍**并保留动机；
- P0-2 台词确定性修复（叙事包装句拆分）必须在落库视图闸门**之前**完成，
        否则拆分新增的一行会让 30 秒窗口从 3 轮变 4 轮（W349 ep29 实证）；
- P1-3 时长口径统一到 ±5%，取消 10%–15% 的“按实际落库”兜底。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.app.services.drama import precheck, script
from backend.app.services.drama.schemas import (
    SceneBlock, ScriptResult, ShotLine, ShotSpec,
)


# --------------------------------------------------------------------------- #
# P0-1 beats 120 字
# --------------------------------------------------------------------------- #
def _beats(*items: str) -> ScriptResult:
    return ScriptResult(idx=1, title="测试集", target_duration_sec=90, beats=list(items))


def test_beats_120_chars_pass_121_blocked_with_index_and_count():
    ok = "甲" * 120
    assert _beats("起", "承", ok).beats[-1] == ok  # 120 字放行

    prefix = "沈砚舟因要查清便利店旧账而来试探，"  # 17 字
    bad = prefix + "乙" * (121 - len(prefix))
    assert len(bad) == 121
    with pytest.raises(ValidationError) as ei:
        _beats("起", "承", bad)
    msg = str(ei.value)
    assert "第 3 条 121 字" in msg and "上限 120 字" in msg
    assert "拆成两条拍" in msg


def test_beats_correction_keeps_motivation_and_says_split():
    prefix = "沈砚舟因要查清便利店旧账而来试探，"
    bad = prefix + "乙" * (121 - len(prefix))
    with pytest.raises(ValidationError) as ei:
        _beats("起", "承", bad)
    text = script._schema_correction(ei.value)
    assert "120" in text
    assert "拆成两条拍" in text
    # 动机不能被“压字数”删掉：纠偏必须明确禁删
    assert "动机" in text and "不得删掉" in text
    assert "第 3 条" in text and "121 字" in text


def test_beat_max_chars_constant_is_120():
    from backend.app.services.drama.schemas import BEAT_MAX_CHARS
    assert BEAT_MAX_CHARS == 120


def test_prompt_states_beats_120_and_split_rule():
    from backend.app.services.drama.prompts import SCRIPT_PROMPT
    assert "120 字" in SCRIPT_PROMPT
    assert "拆成相邻两拍" in SCRIPT_PROMPT
    assert "不得为了压字数删掉动机" in SCRIPT_PROMPT


# --------------------------------------------------------------------------- #
# P1-3 时长 ±5%、无兜底
# --------------------------------------------------------------------------- #
def _dur_shots(total: int, n: int = 6) -> list:
    base, rem = divmod(total, n)
    return [
        SimpleNamespace(
            idx=i + 1, scene_no=f"1-{i // 2 + 1}", duration_sec=base + (1 if i < rem else 0),
            scene_desc=f"第{i + 1}处动作", shot_size=("中景", "全景", "近景")[i % 3],
            camera_move=("static" if i % 2 else "pull_out"), emotion="calm", lines=[],
        )
        for i in range(n)
    ]


def _duration_issue(total: int, target: int = 100):
    return [
        i for i in precheck.check_after_llm(
            SimpleNamespace(shots=_dur_shots(total)), idx=1,
            target_duration_sec=target, view="raw",
        ) if i["rule"] == "g0_duration_sum"
    ]


def test_duration_within_5pct_passes_boundary_inclusive():
    assert _duration_issue(104, 100) == []   # +4%
    assert _duration_issue(105, 100) == []   # 恰好 +5%（含边界）
    assert _duration_issue(95, 100) == []    # -5%


def test_duration_beyond_5pct_blocked():
    hits = _duration_issue(106, 100)
    assert hits and hits[0]["kind"] == "L0"
    assert "±5%" in hits[0]["msg"] and "95.0–105.0" in hits[0]["msg"]
    assert _duration_issue(94, 100)  # -6%


def test_duration_correction_says_855_945():
    blocked = precheck.PrecheckBlocked(
        "时长不符",
        issues=[{"where": "第1集·镜合计", "rule": "g0_duration_sum", "kind": "L0",
                 "msg": "各镜时长合计 100 秒，与目标 90 秒偏差超过 ±5%"}],
        actual_seconds=100, target_seconds=90,
    )
    text = script._precheck_correction(
        blocked, shot_seconds=30, target_sec=90, max_shots=24, idx=1,
    )
    assert "85.5" in text and "94.5" in text
    assert "减少" in text

    short = precheck.PrecheckBlocked(
        "时长不足",
        issues=[{"where": "第1集·镜合计", "rule": "g0_duration_sum", "kind": "L0",
                 "msg": "各镜时长合计 80 秒，与目标 90 秒偏差超过 ±5%"}],
        actual_seconds=80, target_seconds=90,
    )
    text = script._precheck_correction(
        short, shot_seconds=30, target_sec=90, max_shots=24, idx=1,
    )
    assert "85.5–94.5 秒" in text and "补满" in text


def test_no_duration_fallback_path_exists():
    assert not hasattr(precheck.PrecheckBlocked, "allows_duration_fallback")
    assert not hasattr(script, "_DURATION_FALLBACK_TOLERANCE")


# --------------------------------------------------------------------------- #
# P0-2 叙事包装句拆分必须在闸门之前（ep29 场景）
# --------------------------------------------------------------------------- #
def _ep29_like() -> ScriptResult:
    """拆分前不超轮次、拆分后超轮次的同型样本（W349 ep29）。

    3 场 × 3 短镜（每镜 10 秒，合场后每场 30 秒）：
    - 第 1 场 1/2 两句；第 2 场首句是「叙事包装 + 引号」，拆开后插入 speaker=0 旁白；
    - 落库后窗口 11–41 秒 = sp2 + 旁白0 + sp2 + sp1 = **4 轮**（拆分前是 2 轮）。
    """
    # W366：整集台词下限 = 6 句 / 108 字（90 秒等比）。把句子写满（每句 ≥18 字），
    # 第 3 场补 2 句**同一说话人**的台词：既凑够 6 句，又让确定性重排把第 4 轮的尾巴
    # 挪进第 3 场后不会制造新的轮次冲突。
    t = "台" * 25 + "。"
    specs = [
        ("1-1", "中景", "static", [[ShotLine(speaker_asset_id=1, text=t),
                                    ShotLine(speaker_asset_id=2, text=t)], None, None]),
        ("1-2", "全景", "static", [[ShotLine(
                                        speaker_asset_id=2,
                                        text="他冷笑：「你也配站在这里跟我谈旧账？先看看自己。」"),
                                    ShotLine(speaker_asset_id=1,
                                             text="你说什么？把刚才那句话再说一遍。")],
                                   None, None]),
        ("1-3", "近景", "pull_out", [[ShotLine(speaker_asset_id=2, text=t),
                                      ShotLine(speaker_asset_id=2, text=t)], None, None]),
    ]
    scenes, shots = [], []
    k = 0
    for no, size, cam, line_groups in specs:
        scenes.append(SceneBlock(scene_no=no, scene_asset_id=1, characters=[1, 2],
                                 time="夜", content=f"{size}：第{no}场对峙。"))
        for j in range(3):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=no, duration_sec=10,
                scene_desc=f"{no} 第{j + 1}处动作", shot_size=size,
                camera_move=cam, lines=list(line_groups[j] or []),
            ))
    return ScriptResult(
        idx=1, title="测试集", target_duration_sec=90, beats=["起", "承", "转"],
        scenes=scenes, shots=shots,
    )


def test_split_wrapped_dialogue_raises_rounds_after_repair():
    result = _ep29_like()
    raw_rows = script.shots_for_persist(result, character_ids={1, 2})
    before = precheck.check_after_llm(
        SimpleNamespace(shots=raw_rows), idx=1, target_duration_sec=90, view="persisted")
    assert "g0_dialogue_rounds" not in {i["rule"] for i in before}

    rows, notes = script.rows_for_persist(
        result, character_ids={1, 2}, character_names=["林晚", "沈砚舟"])
    assert any(n["wrapped"] for n in notes)  # 确实发生了拆分
    after = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=1, target_duration_sec=90, view="persisted")
    hit = [i for i in after if i["rule"] == "g0_dialogue_rounds"]
    assert hit and "对白 4 轮" in hit[0]["msg"]


class _OneShotLLM:
    """只返回一次固定结果的假 LLM（不联网、不记账）。"""

    def __init__(self, result):
        self.result = result
        self.prompts: list[str] = []

    async def chat_structured(self, prompt, schema, **kw):
        self.prompts.append(prompt)
        return self.result


@pytest.mark.asyncio
async def test_generate_once_blocks_ep29_like_after_repair(monkeypatch):
    """生成端：修复后超轮次 → PrecheckBlocked（而不是存库）。"""
    monkeypatch.setattr(script.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(script, "_record_script_retry_usage",
                        lambda *a, **k: __import__("asyncio").sleep(0))
    from backend.app.db.models import DramaProject

    project = DramaProject(
        id="p_test_ep29", owner_user_id=1, title="测试集",
        logline="", audience="", duration_target_sec=90,
    )
    llm = _OneShotLLM(_ep29_like())
    # W361：拆分后的 4 轮窗口现在由确定性后处理「把尾巴挪到后面镜头」修好，
    # 不再回到纠偏（证明「先修，修不好才问模型」）。
    result = await script._generate_script_once(
        llm, project, 1, "", characters=[], allow_director=False,
    )
    assert result is not None
    assert len(llm.prompts) == 1
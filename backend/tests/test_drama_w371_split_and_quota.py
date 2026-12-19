"""W371：拆句补下限 + 场次配额新口径（P0-1 / P1-2）。

P0-1：句数低于下限时，**确定性拆句**——把同一说话人的长句（≥18 字、含标点）按标点
拆成两句：句数 +1、总字数不变、说话人与轮次不变（同人连续说仍算 1 轮）。
拆到下限为止（上限 12 句），拆不动才回纠偏；纠偏也改成「优先拆句、不要新增句」。

P1-2：场次配额允许 **0–2 个无声场（0 句）**，其余场 1–3 句，**相邻两场不得各 ≥3 句**
（W368 的「每场 1–2 句」会把 0 句场判违规，与「允许多数镜头无声」冲突）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.app.services.drama import postprocess, precheck, prompts, script

T22 = "台" * 21 + "。"            # 22 字，无标点可切
LONG = "我数了三遍，护士站的钟一直停在三点十七分。"  # 21 字，含「，」可切


def _row(i, scene_no, dur, lines, *, size="中景", cam="static"):
    return SimpleNamespace(
        idx=i, scene_no=scene_no, duration_sec=dur, scene_desc=f"第{i}处",
        shot_size=size, camera_move=cam, emotion="calm",
        asset_ids=[1], scene_asset_id=1, staging={},
        lines=[{"speaker_asset_id": 1, "text": t} for t in lines],
    )


_SIZES = ("全景", "中景", "近景", "特写", "全景")
_CAMS = ("push_in", "static", "static", "pull_out", "static")


def _five_scene_rows(texts_per_scene):
    """90 秒 = 5 场 × 18 秒，每场按给定文本造行（样式满足景别/机位闸门）。"""
    return [_row(i, f"1-{i}", 18, list(texts), size=_SIZES[i - 1], cam=_CAMS[i - 1])
            for i, texts in enumerate(texts_per_scene, 1)]


def _rows_5_lines(one_splittable=True):
    texts = [[T22], [T22], [LONG if one_splittable else T22], [T22], [T22]]
    return _five_scene_rows(texts)


def _l0(rows, idx=1, target=90):
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=idx, target_duration_sec=target,
        view="persisted")
    return [i["rule"] for i in issues if i["kind"] == "L0"]


def _texts(rows):
    return [l["text"] for r in rows for l in r.lines]


def _chars(rows):
    return sum(len(t) for t in _texts(rows))


# =========================================================================== #
# P0-1 拆句
# =========================================================================== #
def test_split_long_line_fixes_floor_without_touching_chars_or_rounds():
    rows = _rows_5_lines()
    before_rounds = precheck._dialogue_windows(rows)
    before_chars = _chars(rows)
    out = postprocess.apply(rows, target_sec=90)

    assert [l for l in _l0(rows) if l == "g0_dialogue_floor"]  # 拆前确实不够
    assert out.unfixable is None
    assert len(_texts(out.rows)) == 6
    assert _chars(out.rows) == before_chars                    # 总字数不变
    assert precheck._dialogue_windows(out.rows) == before_rounds  # 轮次不变
    assert _l0(out.rows) == []                                 # 最终 PASS

    note = next(n for n in out.notes if n["kind"] == "lines_split_for_floor")
    assert note["from_lines"] == 5 and note["to_lines"] == 6
    assert len(note["splits"]) == 1
    split = note["splits"][0]
    assert "".join(split["parts"]) == LONG                      # 两段拼回原句，逐字不变
    assert split["speaker_asset_id"] == 1
    # 拆出的两段是同一说话人（轮次占位不变）
    assert not any(l for l in precheck._dialogue_windows(out.rows))


def test_no_splittable_line_keeps_rows_and_gate_blocks():
    rows = _five_scene_rows([[T22], [T22], [T22], [T22], [T22]])  # 全是无标点整句
    assert postprocess.splittable_line_count(rows) == 0
    assert postprocess.can_reach_floor_by_split(rows, 90) is False
    out = postprocess.apply(rows, target_sec=90)
    assert _texts(out.rows) == _texts(rows)
    assert not [n for n in out.notes if n["kind"] == "lines_split_for_floor"]
    assert "g0_dialogue_floor" in _l0(out.rows)


def test_partial_split_still_short_reports_floor():
    # 4 句、只有 1 句可拆 → 拆完 5 句仍低于下限 6
    rows = _five_scene_rows([[T22], [T22], [LONG], [T22], []])
    assert len(_texts(rows)) == 4
    out = postprocess.apply(rows, target_sec=90)
    assert len(_texts(out.rows)) == 5
    assert "g0_dialogue_floor" in _l0(out.rows)
    # 拆句只补到「可拆的极限」，总字数不变
    assert _chars(out.rows) == _chars(rows)


def test_split_is_idempotent_and_preserves_text():
    out = postprocess.apply(_rows_5_lines(), target_sec=90)
    again = postprocess.apply(out.rows, target_sec=90)
    assert again.notes == [] and again.unfixable is None
    assert _texts(again.rows) == _texts(out.rows)
    # 已合规输入（W370 ep1/ep6 那种）零变更
    compliant = _five_scene_rows([[T22], [T22, T22], [T22], [T22], [T22]])
    assert len(_texts(compliant)) == 6
    untouched = postprocess.apply(compliant, target_sec=90)
    assert _texts(untouched.rows) == _texts(compliant)
    assert not [n for n in untouched.notes if n["kind"] == "lines_split_for_floor"]


def test_split_limit_is_capped():
    """一整集全是长句也只拆到下限为止（不会无限拆）。"""
    rows = _five_scene_rows([[LONG, LONG], [LONG, LONG], [LONG], [], []])
    out = postprocess.apply(rows, target_sec=90)
    assert len(_texts(out.rows)) == 6  # 只补到下限
    assert postprocess.MAX_LINE_SPLITS_PER_EPISODE >= 1


def test_correction_prefers_splitting_over_adding_a_line():
    issue = precheck.dialogue_floor_issue(idx=8, line_count=5, char_count=141,
                                          target_sec=90)
    blocked = precheck.PrecheckBlocked("x", issues=[issue], actual_seconds=90,
                                       target_seconds=90)
    text = script._precheck_correction(blocked, shot_seconds=30, target_sec=90,
                                       max_shots=24, idx=8)
    assert "优先把已有的长句按标点拆成两句" in text
    assert "不要新增句" in text
    assert "新增一句只有在确认本窗口还有轮次空间时才允许" in text


def test_prompt_prefers_splitting():
    assert "优先「拆句」而不是「新增句」" in prompts.SCRIPT_PROMPT
    assert "同一个人连续说，仍算 1 轮" in prompts.SCRIPT_PROMPT


# =========================================================================== #
# P0-1 生成端接线：可拆时不早拦，不可拆时仍早拦
# =========================================================================== #
class _OneShotLLM:
    def __init__(self, result):
        self.result = result
        self.prompts: list[str] = []

    async def chat_structured(self, prompt, schema, **kw):
        self.prompts.append(prompt)
        return self.result


def _build_result(texts):
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    scenes, shots, k = [], [], 0
    for i, lines in enumerate(texts, 1):
        scenes.append(SceneBlock(scene_no=f"1-{i}", scene_asset_id=1, characters=[1],
                                 time="夜", content=f"{_SIZES[i - 1]}：第{i}场对峙。"))
        for part in range(2):
            k += 1
            shots.append(ShotSpec(
                idx=k, scene_no=f"1-{i}", duration_sec=9,
                scene_desc=f"第{i}场第{part + 1}处", shot_size=_SIZES[i - 1],
                camera_move=_CAMS[i - 1],
                lines=list([ShotLine(speaker_asset_id=1, text=t) for t in lines])
                if part == 0 else []))
    return ScriptResult(idx=1, title="第1集", target_duration_sec=90,
                        scenes=scenes, shots=shots)


def _script_result_for_split():

    return _build_result([[T22], [T22], [LONG], [T22], [T22]])


def _script_result_unsplittable():
    from backend.app.services.drama.schemas import (
        SceneBlock, ScriptResult, ShotLine, ShotSpec,
    )

    return _build_result([[T22], [T22], [T22], [T22], [T22]])


@pytest.mark.asyncio
async def test_generate_once_defers_floor_when_splittable(monkeypatch):
    from backend.app.db.models import DramaProject

    monkeypatch.setattr(script.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(script, "_record_script_retry_usage",
                        lambda *a, **k: __import__("asyncio").sleep(0))
    project = DramaProject(id="p_w371", owner_user_id=1, title="测试",
                           duration_target_sec=90)
    llm = _OneShotLLM(_script_result_for_split())
    result = await script._generate_script_once(
        llm, project, 1, "", characters=[], allow_director=False,
    )
    assert result is not None
    assert len(llm.prompts) == 1  # 没有因为句数不足而回纠偏
    rows, _ = script.rows_for_persist(result, character_ids={1},
                                      character_names=["林晚"])
    fixed = postprocess.apply(rows, target_sec=90)
    assert len([l for r in fixed.rows for l in r.lines]) == 6


@pytest.mark.asyncio
async def test_generate_once_still_blocks_when_not_splittable(monkeypatch):
    from backend.app.db.models import DramaProject

    monkeypatch.setattr(script.settings, "DRAMA_SHOT_SECONDS", 30)
    monkeypatch.setattr(script, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(script, "_record_script_retry_usage",
                        lambda *a, **k: __import__("asyncio").sleep(0))
    project = DramaProject(id="p_w371b", owner_user_id=1, title="测试",
                           duration_target_sec=90)
    llm = _OneShotLLM(_script_result_unsplittable())
    with pytest.raises(Exception) as ei:
        await script._generate_script_once(
            llm, project, 1, "", characters=[], allow_director=False,
        )
    assert "台词下限" in str(ei.value)


# =========================================================================== #
# P1-2 场次配额新口径
# =========================================================================== #
def _counts_rows(counts):
    return [_row(i, f"1-{i}", 18, [T22] * n) for i, n in enumerate(counts, 1)]


def test_quota_allows_silent_scenes():
    for counts in ([1, 2, 0, 3, 1], [1, 2, 1, 2, 0], [2, 1, 0, 2, 1]):
        dist, problems = precheck.scene_line_distribution(_counts_rows(counts), 90)
        assert problems == [], (counts, problems)


def test_quota_flags_too_many_silent_scenes():
    dist, problems = precheck.scene_line_distribution(_counts_rows([0, 0, 3, 3, 0]), 90)
    joined = "；".join(problems)
    assert "无声场太多：3 个" in joined and "上限 2 个" in joined
    assert "相邻各 ≥3 句" in joined


def test_quota_flags_adjacent_three_lines():
    _dist, problems = precheck.scene_line_distribution(_counts_rows([1, 3, 3, 1, 0]), 90)
    joined = "；".join(problems)
    assert "场1-2/场1-3 相邻各 ≥3 句" in joined
    assert "无声场太多" not in joined  # 只有 1 个无声场，不报


def test_quota_message_distinguishes_two_failure_modes():
    _dist, problems = precheck.scene_line_distribution(_counts_rows([0, 0, 0, 3, 3]), 90)
    joined = "；".join(problems)
    assert "无声场太多" in joined and "相邻各 ≥3 句" in joined
    # 两种问题各自独立成句（不是糊成一句）
    assert len([p for p in problems if "无声场太多" in p]) == 1
    assert len([p for p in problems if "相邻各 ≥3 句" in p]) == 1


def test_quota_is_l0_now_and_prompt_updated():
    """W373：句数分布违规从 L1 升 L0（`g0_scene_quota` 违规即拦）。"""
    rows = _counts_rows([0, 0, 3, 3, 0])
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=1, target_duration_sec=90, view="raw")
    quota = [i for i in issues if i["rule"] == "g0_scene_quota"]
    assert quota and quota[0]["kind"] == "L0"
    assert "建议各场句数改成" in quota[0]["msg"]
    with pytest.raises(precheck.PrecheckBlocked):
        precheck.raise_for_l0(issues, header="x", where_idx=1, actual_seconds=90,
                              target_seconds=90)
    assert "最多 2 个无声场（0 句）" in prompts.SCRIPT_PROMPT
    assert "相邻两场不得各 ≥3 句" in prompts.SCRIPT_PROMPT
    assert "2,1,0,3,1" in prompts.SCRIPT_PROMPT
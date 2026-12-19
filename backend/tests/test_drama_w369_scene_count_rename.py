"""W369：三个待拍板项落地。

① 场数按集时长参数化（60 秒 4 场 / 90 秒 5 场 / 120 秒 6–7 场），进提示词与纠偏；
② 场次配额保持 L1（不升 L0），但校验「场数」是否符合预算；
③ 原「时长不符」lint 码改名 `dialogue_dense`，全仓无旧名残留（不留双码）。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.db.models import DramaProject
from backend.app.services.drama import precheck, script
from backend.app.services.drama import text_lint as tl

_REPO = Path(__file__).resolve().parents[2]
#: 拼出来，避免本文件自身命中旧名
_OLD_CODE = "duration" + "_" + "mismatch"
_TEXT18 = "台" * 17 + "。"


def _shot(i, scene_no, dur, lines, size="中景", cam="static"):
    return SimpleNamespace(
        idx=i, scene_no=scene_no, duration_sec=dur, scene_desc=f"第{i}处",
        shot_size=size, camera_move=cam, emotion="calm", asset_ids=[1],
        scene_asset_id=1,
        lines=[{"speaker_asset_id": 1, "text": t} for t in lines],
    )


# =========================================================================== #
# ① 场数参数化
# =========================================================================== #
def test_scene_budget_table():
    assert precheck.scene_budget(60) == (4, 4, 4)
    assert precheck.scene_budget(90) == (5, 5, 5)
    assert precheck.scene_budget(120) == (7, 6, 7)  # 6–7 场
    assert precheck.scene_budget(180) == (11, 10, 11)  # 10 场容量 15 < 预算 16 → 抬到 11
    b60, b90 = precheck.dialogue_floor_budget(60), precheck.dialogue_floor_budget(90)
    b120 = precheck.dialogue_floor_budget(120)
    assert (b60["scenes"], b60["scene_seconds"]) == (4, 15)
    assert (b90["scenes"], b90["scene_seconds"]) == (5, 18)
    assert (b120["scenes"], b120["scene_seconds"]) == (7, 17.1)
    b180 = precheck.dialogue_floor_budget(180)
    assert b180["max_lines"] <= 2 * b180["scenes"] - b180["scenes"] // 2
    # 配额容量自洽：5 场最多 8 句 = 90 秒预算上限；7 场最多 11 句 = 120 秒预算上限
    assert 2 * 5 - (5 // 2) == b90["max_lines"]      # 2,1,2,1,2 = 8
    assert 2 * 7 - (7 // 2) == b120["max_lines"]     # 2,1,2,1,2,1,2 = 11


def test_prompt_states_scene_count_and_seconds_per_duration():
    for dur, scenes, secs, split in (
        (60, "4", "15", "15 + 15 + 15 + 15"),
        (90, "5", "18", "18 + 18 + 18 + 18 + 18"),
        (120, "7", "17.1", "18 + 17 + 17 + 17 + 17 + 17 + 17"),
    ):
        project = DramaProject(id="p", owner_user_id=1, title="t",
                               duration_target_sec=dur)
        text = script.build_script_prompt(
            project, 1, "", outline={}, characters=[], scenes=[], props=[])
        assert f"场数 **{scenes} 个**，每场约 **{secs} 秒**" in text
        assert f"本集 **{scenes} 场**" in text          # 纠偏/配额口径
        assert f"分 **{scenes} 个场**" in text          # 约束 1
        assert f"{scenes} 场：" in text                 # 景别配额
        assert f"可以拆成 {split}；" in text
        # 旧硬编码必须消失
        assert "场数 4 个" not in text
        assert "4–5 个场" not in text


def test_scene_split_text_sums_to_target():
    assert script._scene_split_text(5, 90) == "18 + 18 + 18 + 18 + 18"
    assert sum(int(x) for x in script._scene_split_text(7, 120).split(" + ")) == 120


def test_correction_mentions_scene_count_and_seconds():
    issue = precheck.dialogue_floor_issue(idx=1, line_count=5, char_count=141,
                                          target_sec=90)
    blocked = precheck.PrecheckBlocked("x", issues=[issue], actual_seconds=90,
                                       target_seconds=90)
    text = script._precheck_correction(blocked, shot_seconds=30, target_sec=90,
                                       max_shots=24, idx=1)
    assert "本集 **5 场**（每场约 18 秒）" in text
    assert "相邻两场不得各 ≥3 句" in text
    assert "最多 **2 个无声场（0 句）**" in text


# =========================================================================== #
# ② 配额按 5 场校验（L1）
# =========================================================================== #
def _five_scene_rows(counts):
    return [_shot(i, f"1-{i}", 18, [_TEXT18] * n) for i, n in enumerate(counts, 1)]


def test_five_scene_eight_lines_passes_quota():
    rows = _five_scene_rows([2, 1, 2, 1, 2])
    dist, problems = precheck.scene_line_distribution(rows, 90)
    assert dist == [("1-1", 2), ("1-2", 1), ("1-3", 2), ("1-4", 1), ("1-5", 2)]
    assert problems == []
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=1, target_duration_sec=90, view="raw")
    assert not [i for i in issues if i["rule"] == "g0_scene_quota"]


def test_quota_flags_wrong_scene_count():
    rows = [_shot(i, f"1-{i}", 22, [_TEXT18] * 2) for i in range(1, 5)]  # 只剩 4 场
    _dist, problems = precheck.scene_line_distribution(rows, 90)
    assert any("只分了 4 场" in p and "5 场" in p for p in problems)


def test_quota_flags_adjacent_threes_in_five_scenes():
    rows = _five_scene_rows([0, 3, 3, 1, 2])
    _dist, problems = precheck.scene_line_distribution(rows, 90)
    assert any("场1-2/场1-3 相邻各 ≥3 句" in p for p in problems)
    # W373：句数分布违规升 L0（违规即拦）
    issues = precheck.check_after_llm(
        SimpleNamespace(shots=rows), idx=1, target_duration_sec=90, view="raw")
    quota = [i for i in issues if i["rule"] == "g0_scene_quota"]
    assert quota and quota[0]["kind"] == "L0"
    with pytest.raises(precheck.PrecheckBlocked):
        precheck.raise_for_l0(issues, header="x", where_idx=1, actual_seconds=90,
                              target_seconds=90)


def test_120s_budget_needs_six_or_seven_scenes():
    b = precheck.dialogue_floor_budget(120)
    assert (b["scenes_min"], b["scenes_max"]) == (6, 7)
    # 6 场配额最多 9 句 < 120 秒预算上限 11 句 → 提示词写 7 场
    assert 2 * 6 - (6 // 2) == 9 < b["max_lines"] == 11
    assert b["scenes"] == 7


# =========================================================================== #
# ③ 改名 dialogue_dense（不留双码）
# =========================================================================== #
def _dense_episode_issues():
    shots = [{"idx": 1, "scene_no": "1-1", "scene_desc": "A", "duration_sec": 30,
              "asset_ids": [1],
              "lines": [{"speaker_asset_id": 1, "text": "台" * 99 + "。"}] * 2}]
    return tl.lint_shots(shots, [{"id": 1, "kind": "character", "name": "沈默"}],
                         target_duration_sec=30)


def test_dense_episode_uses_new_code():
    issues = _dense_episode_issues()
    codes = [i["code"] for i in issues]
    assert "dialogue_dense" in codes
    assert _OLD_CODE not in codes


def test_no_old_lint_code_left_in_repo():
    """全仓（backend/ + frontend/ + README）不得再有旧名——不做「新名+旧名并存」。"""
    hits: list[str] = []
    for path in _REPO.rglob("*"):
        if not path.is_file():
            continue
        if any(part in {".git", "node_modules", "__pycache__", "out", ".next"}
               for part in path.parts):
            continue
        if path.suffix not in {".py", ".md", ".ts", ".tsx", ".mjs", ".json"}:
            continue
        if path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _OLD_CODE in text:
            hits.append(str(path.relative_to(_REPO)))
    assert hits == [], f"旧 lint 码残留：{hits}"
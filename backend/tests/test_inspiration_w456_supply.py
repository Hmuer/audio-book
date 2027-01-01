"""W456：题材族冷却、候选池补供与质量校验校准的回归测试。

现场（2027-01-01 05:00 自动运行 run_20270101050008_5e18ef，0 条产出）：

1. 目标格 `manju|言情` 命中后模型写的 `genre_major` 是「现代言情」，而现代言情近
   7 天已有 2 条 → 整张卡提炼完才被题材配额拒收；选格时却因为格名是「言情」
   （近 7 天 0 条）没冷却它。→ **族口径**冷却 + 生成侧只能从 allowed 里选。
2. relax_level=1 只拿到 2 个目标格，一个撞配额、一个撞母题 = 整轮 0 条。
   → 候选格池扩大到 6 个，且池子比总尝试上限小时同格换起手角度再提炼一次。
3. 质量层把自然句「{{P1}}在{{PLACE1}}里…」按「占位符相邻」误杀；
   `why_this_length` 写「episodes_target」被当成内部元语言；`rhythm` 为空没有明确
   的「必填」纠错文案。→ 连接词白名单 + prompt/纠错文案。
"""
import json
from datetime import date

import pytest

from backend.app.services.inspiration import cells_target, constants, diversity, quality
from backend.app.services.inspiration import pipeline as pipeline_mod
from backend.app.services.inspiration import distill as distill_mod
from tests.test_inspiration_quality_w452 import _card


class _FakeCell:
    """最小目标格：只为 `_generate_cards` / 族冷却判定服务。"""

    def __init__(self, cell_id: str, genre_name: str = "", genre_major: str = "",
                 allowed: list[str] | None = None,
                 cooled: list[str] | None = None,
                 audience: str = "female"):
        self.cell_id = cell_id
        self.genre_name = genre_name
        self.genre_major = genre_major
        self.allowed_genres = list(allowed or [])
        self.cooled_genres = list(cooled or [])
        self.audience = audience
        self.signals: list = []


# ---------------------------------------------------------------------------
# 1. 题材族口径：言情 = 现代言情 / 古代言情 / 幻想言情
# ---------------------------------------------------------------------------

def test_genre_family_majors_covers_ambiguous_names():
    assert constants.genre_family_majors("言情") == (
        "现代言情", "古代言情", "幻想言情",
    )
    assert constants.genre_family_majors("古言") == ("古代言情",)
    assert constants.genre_family_majors("豪门总裁") == ("现代言情",)
    # 格名里直接包含一级题材 → 并入（不靠歧义表也能认出来）
    assert constants.genre_family_majors("悬疑灵异") == ("悬疑",)
    # 已知 major 优先并入，且不重复
    assert constants.genre_family_majors("言情", major="古代言情") == (
        "古代言情", "现代言情", "幻想言情",
    )
    # 认不出来 → 空元组（调用方退回旧口径，不乱猜）
    assert constants.genre_family_majors("民间怪谈") == ()


def test_genre_quota_cools_whole_family_only_when_every_major_is_full():
    partial = cells_target.genre_quota(
        "言情", "", genre_counts={"现代言情": 2, "古代言情": 2}, max_same_genre=2,
    )
    assert partial["family"] == ("现代言情", "古代言情", "幻想言情")
    assert partial["allowed_genres"] == ["幻想言情"]
    assert set(partial["cooled_genres"]) == {"现代言情", "古代言情"}
    assert partial["reason"] == "", "还有空着的题材 → 不冷却整格"

    full = cells_target.genre_quota(
        "言情", "",
        genre_counts={"现代言情": 2, "古代言情": 2, "幻想言情": 3}, max_same_genre=2,
    )
    assert full["allowed_genres"] == []
    assert "题材族" in full["reason"] and "上限 2 条" in full["reason"]

    # 族不可知（都市日常）→ 旧口径：单题材计数
    legacy = cells_target.genre_quota(
        "民间怪谈", "", genre_counts={"民间怪谈": 2}, max_same_genre=2,
    )
    assert legacy["family"] == ()
    assert legacy["cooled_genres"] == ["民间怪谈"]
    assert "上限 2 条" in legacy["reason"]


def test_cooling_reasons_family_vs_legacy():
    family = cells_target.cooling_reasons(
        "manju|言情", "言情", genre_name="言情",
        genre_counts={"现代言情": 2, "古代言情": 2, "幻想言情": 2},
    )
    assert len(family) == 1 and "题材族" in family[0]
    # 不传 genre_name = 旧口径（格名当题材名，这里 0 条 → 不冷却）
    legacy = cells_target.cooling_reasons(
        "manju|言情", "言情", genre_counts={"现代言情": 2},
    )
    assert legacy == []


def test_target_cool_reason_uses_genre_family():
    """闸门里的第二次冷却守卫必须与选格同口径（否则又是一轮白跑）。"""
    recent = [
        {"id": 1, "title": "旧卡一", "genre_major": "现代言情", "genre_minor": "豪门总裁"},
        {"id": 2, "title": "旧卡二", "genre_major": "现代言情", "genre_minor": "青春甜宠"},
        {"id": 3, "title": "旧卡三", "genre_major": "古代言情", "genre_minor": "宫斗宅斗"},
        {"id": 4, "title": "旧卡四", "genre_major": "古代言情", "genre_minor": "古风世情"},
    ]
    profile = diversity.build_recent_profile(recent)
    cell = _FakeCell("manju|言情", genre_name="言情")
    # 族内只剩幻想言情 → 不判冷（生成侧会被纠到幻想言情）
    assert pipeline_mod._target_cool_reason(cell, profile) == ""
    # 族内全满 → 判冷，理由写「题材族」
    recent.append({"id": 5, "title": "旧卡五", "genre_major": "幻想言情",
                   "genre_minor": "玄幻言情"})
    recent.append({"id": 6, "title": "旧卡六", "genre_major": "幻想言情",
                   "genre_minor": "玄幻言情"})
    profile_full = diversity.build_recent_profile(recent)
    reason = pipeline_mod._target_cool_reason(cell, profile_full)
    assert "题材族" in reason


def test_render_target_block_states_allowed_genres():
    cand = {
        "cell_id": "manju|言情", "form": "manju", "form_label": "漫剧",
        "genre_name": "言情", "genre_l1": "", "genre_l2": "",
        "signals": {"samples": 6, "new_faces": 0, "turnover_top_n": 0.025,
                    "heat_median": 1100, "days": 7},
        "form_median": {"samples": 5, "new_faces": 1, "turnover_top_n": 0.05},
        "reason": "有人在看、新货少、不是红海", "refutation": ["top20 换手率回升"],
        "genre_major": "", "allowed_genres": ["幻想言情"],
        "cooled_genres": ["现代言情", "古代言情"],
    }
    block = cells_target.render_target_block(cells_target.TargetCell.from_candidate(cand))
    assert "题材大类必须是「幻想言情」" in block
    assert "现代言情、古代言情 不得选" in block
    assert "genre_major 必须取上一条指定的题材大类" in block


# ---------------------------------------------------------------------------
# 2. 提炼侧的确定性题材纠正（不花 LLM 调用）
# ---------------------------------------------------------------------------

def test_distill_corrects_genre_major_into_allowed_family():
    cell = _FakeCell(
        "manju|言情", genre_name="言情", genre_major="",
        allowed=["幻想言情"], cooled=["现代言情", "古代言情"],
    )
    card = _card(genre_major="现代言情", genre_minor="豪门总裁")
    distill_mod.validate_distilled(card, cell=cell, strict=False)
    assert card.genre_major == "幻想言情"
    assert card.genre_minor in constants.subs_of("幻想言情")


def test_distill_keeps_model_choice_when_several_allowed():
    cell = _FakeCell(
        "m", genre_name="言情", allowed=["现代言情", "古代言情"],
        cooled=["幻想言情"],
    )
    card = _card(genre_major="古代言情", genre_minor="宫斗宅斗")
    distill_mod.validate_distilled(card, cell=cell, strict=False)
    assert card.genre_major == "古代言情", "族内可用题材多于一个时尊重模型选择"


def test_distill_without_family_keeps_legacy_behaviour():
    """族不可知（没有 allowed/cooled）→ 旧口径：格子的 genre_major 强制覆盖。"""
    cell = _FakeCell("m", genre_major="悬疑")
    card = _card(genre_major="现代言情", genre_minor="豪门总裁")
    distill_mod.validate_distilled(card, cell=cell, strict=False)
    assert card.genre_major == "悬疑"
    assert card.genre_minor in constants.subs_of("悬疑")


# ---------------------------------------------------------------------------
# 3. 质量校验校准：不误杀自然句、死守真问题
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("gap", ["在", "从", "到", "把", "回", "进"])
def test_placeholder_gap_allows_connectors(gap):
    assert quality._placeholder_gap_ok(gap) is True


@pytest.mark.parametrize("gap", ["", "他", "老王", "第一", "  "])
def test_placeholder_gap_rejects_bare_adjacency(gap):
    assert quality._placeholder_gap_ok(gap) is False


def test_natural_connected_placeholder_sentence_is_not_a_violation():
    """「{{P1}}在{{PLACE1}}里…」是自然写法，不许按「占位符相邻」拒收。"""
    card = _card(hook="{{P1}}在{{PLACE1}}里摸到那道新刻的划痕")
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "占位符相邻" not in rules


def test_adjacent_placeholders_still_rejected():
    card = _card(hook="{{P1}}{{PLACE1}}的账本被人动过")
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "占位符相邻" in rules


def test_why_this_length_key_names_still_banned():
    """用户能看到「篇幅依据」，所以蛇形字段名仍算内部元语言（但数字照旧必须写）。"""
    arc = dict(_card().story_arc)
    arc["why_this_length"] = (
        "共 24 集、约 60 章：episodes_target 决定了三段对手升级各占 8 集。"
    )
    card = _card(story_arc=arc)
    violations = quality.check_deterministic(card)
    internal = [v for v in violations if v.rule == "内部元语言"]
    assert internal and "episodes_target" in internal[0].detail
    assert "不要写" in internal[0].fix or "共" in internal[0].fix


def test_rhythm_empty_hint_says_required():
    arc = dict(_card().story_arc)
    card = _card(rhythm="", story_arc=arc)
    violations = quality.check_deterministic(card)
    missing = [v for v in violations if v.field == "rhythm"]
    assert missing
    assert any("必填" in v.fix for v in missing), "纠错文案要写明 rhythm 必填"
    assert any("第1–8集" in v.fix for v in missing), "纠错文案要给出分段写法示例"


# ---------------------------------------------------------------------------
# 4. 同格多前提：可复现的起手角度 + 只对闸门拒收重试
# ---------------------------------------------------------------------------

def test_premise_variant_block_is_reproducible_and_lists_rejects():
    # 变体块只在第 2+ 个前提使用（调用方负责判 attempt）；同一 seed 必须可复现
    bare = pipeline_mod._premise_variant_block(
        cell_id="manju|言情", attempt=2, item_date="2027-01-01",
    )
    assert pipeline_mod._premise_variant_block(
        cell_id="manju|言情", attempt=2, item_date="2027-01-01",
    ) == bare
    block = pipeline_mod._premise_variant_block(
        cell_id="manju|言情", attempt=2, item_date="2027-01-01",
        rejected=["《配了八年钥匙》（题材「现代言情」近 7 天已有 2 条）"],
    )
    again = pipeline_mod._premise_variant_block(
        cell_id="manju|言情", attempt=2, item_date="2027-01-01",
        rejected=["《配了八年钥匙》（题材「现代言情」近 7 天已有 2 条）"],
    )
    assert block == again, "同一格同一日期同一尝试 → 角度必须可复现"
    assert "《配了八年钥匙》" in block
    assert "至少换掉 3 项" in block
    assert "起手角度" in block
    # 换格/换日期 → 角度应变化（哈希输入不同）
    other = pipeline_mod._premise_variant_block(
        cell_id="short_drama|悬疑灵异", attempt=2, item_date="2027-01-01",
    )
    assert other != block


def _stub_process(script: list[dict]):
    calls: list[dict] = []

    async def _fake(cell, **kwargs):
        calls.append({"cell_id": getattr(cell, "cell_id", ""),
                      "attempt": kwargs.get("attempt"),
                      "block": kwargs.get("target_block", "")})
        idx = min(len(calls) - 1, len(script) - 1)
        item = dict(script[idx])
        item["cell"] = cell
        return item

    return _fake, calls


@pytest.mark.asyncio
async def test_gate_reject_retries_same_cell_with_new_premise(monkeypatch):
    """被「题材配额/母题」拒收 → 同格换起手角度再来一次（今天白跑的直接修法）。"""
    script = [
        {"action": "reject", "distilled": _card(title="配了八年钥匙"),
         "verdict": pipeline_mod._CardVerdict(
             "genre", "题材「现代言情」近 7 天已有 2 条（上限 2 条）→ 冷却")},
        {"action": "accept", "distilled": _card(), "qa": None},
    ]
    stub, calls = _stub_process(script)
    monkeypatch.setattr(pipeline_mod, "_process_candidate", stub)
    accepted, entries, rejected, last_error = await pipeline_mod._generate_cards(
        [_FakeCell("manju|言情", genre_name="言情")],
        llm=None, avoid_block="", gate_llm=False, model=None, recent_items=[],
        profile=diversity.build_recent_profile([]), existing_keys=set(),
        items_per_run=2, item_date=date(2027, 1, 1),
        attempts_per_cell=2, target_block_for="（目标格块）",
    )
    assert [c["attempt"] for c in calls] == [1, 2]
    assert calls[1]["block"].startswith("（目标格块）")
    assert "本格第 2 个前提" in calls[1]["block"]
    assert len(accepted) == 1 and rejected and last_error is None


@pytest.mark.asyncio
async def test_duplicate_does_not_retry_same_cell(monkeypatch):
    script = [{"action": "duplicate", "distilled": _card(),
               "pointer": ("db", 1), "verdict": pipeline_mod._CardVerdict("duplicate")}]
    stub, calls = _stub_process(script)
    monkeypatch.setattr(pipeline_mod, "_process_candidate", stub)
    accepted, entries, rejected, last_error = await pipeline_mod._generate_cards(
        [_FakeCell("c1"), _FakeCell("c2")],
        llm=None, avoid_block="", gate_llm=False, model=None, recent_items=[],
        profile=diversity.build_recent_profile([]), existing_keys=set(),
        items_per_run=3, item_date=date(2027, 1, 1),
        attempts_per_cell=2, target_block_for="",
    )
    assert [c["attempt"] for c in calls] == [1, 1], "重复/受众问题直接换格，不烧第二次"
    assert accepted == [] and len(entries) == 2


@pytest.mark.asyncio
async def test_signals_path_stays_one_card_per_cell(monkeypatch):
    """榜单画像路径（默认 attempts_per_cell=1）保持旧行为，不动既有回归测试口径。"""
    stub, calls = _stub_process([{"action": "reject", "distilled": _card(),
                                  "verdict": pipeline_mod._CardVerdict("motif", "母题同类")}])
    monkeypatch.setattr(pipeline_mod, "_process_candidate", stub)
    await pipeline_mod._generate_cards(
        [_FakeCell("c1"), _FakeCell("c2"), _FakeCell("c3")],
        llm=None, avoid_block="", gate_llm=False, model=None, recent_items=[],
        profile=diversity.build_recent_profile([]), existing_keys=set(),
        items_per_run=3, item_date=date(2027, 1, 1),
    )
    assert [c["attempt"] for c in calls] == [1, 1, 1]


def test_cell_candidate_serialises_family_fields():
    cand = {
        "cell_id": "manju|言情", "form": "manju", "form_label": "漫剧",
        "genre_name": "言情", "genre_l1": "", "genre_l2": "",
        "signals": {"samples": 6, "new_faces": 0, "turnover_top_n": 0.025,
                    "heat_median": 1100, "days": 7},
        "form_median": {"samples": 5, "new_faces": 1, "turnover_top_n": 0.05},
        "reason": "有人在看、新货少、不是红海", "refutation": ["换手率回升"],
        "genre_major": "", "allowed_genres": ["幻想言情"],
        "cooled_genres": ["现代言情", "古代言情"],
    }
    cell = cells_target.TargetCell.from_candidate(cand)
    dumped = json.loads(json.dumps(cell.to_json(), ensure_ascii=False))
    assert dumped["allowed_genres"] == ["幻想言情"]
    assert dumped["cooled_genres"] == ["现代言情", "古代言情"]
    view = cell.to_view()
    for key in ("allowed_genres", "cooled_genres"):
        assert key in view

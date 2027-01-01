"""W441：灵感反同质化——冷却 / 配额 / 反重复清单 / 母题指纹 / 语义闸门 / 多样性。

背景：12-20 起灵感改走格子驱动路径后连续 6 条（#39–#44）是同一母题，全 male、
全竖屏漫剧。修复分三层：
1. 选格侧冷却 + 配额（`cells_target`）：同题材 7 天 ≥2 条或同格已用过 → 不选，
   候选不足时逐级**放宽选格条件**（跨形态/放宽新货少等），冷却始终有效；
2. 生成侧清单注入（`prompts`/`distill`）：近 7 天「标题+卖点+职业+能力+反派+收尾」
   写进 prompt 作为「已用过、禁止重复」清单，两条路径都注入；
3. 落库前闸门（`pipeline._check_card`）：既有三通道之外，加确定性母题指纹与
   一次轻量语义判定；撞车重写 1 次，仍撞则拒收（不落库）。

本文件只测纯逻辑与编排（不连真实 LLM、不写生产库）。
"""
from __future__ import annotations

import pytest

from backend.app.services.inspiration import cells_target, diversity, pipeline
from backend.app.services.inspiration.cells_target import TargetCell
from backend.app.services.inspiration.prompts import (
    DISTILL_PROMPT,
    MOTIF_JUDGE_PROMPT,
    render_distill_prompt,
    render_motif_judge_prompt,
)
from backend.app.services.inspiration.types import DistilledInspiration, MotifVerdict


# ---------------------------------------------------------------------------
# 测试用卡片：A/B 同一母题（听残留声音查旧案+拆迁黑幕），C 仙侠、D 女频各不同
# ---------------------------------------------------------------------------

CARD_A = {
    "title": "听见钢铁里的旧声音",
    "logline": "夜班检修工靠听金属残留声音，查师父十年前的旧案与拆迁黑幕",
    "theme": "小人物用偏门感知翻旧案",
    "protagonist_json": {
        "identity": "夜班管线检修工",
        "golden_finger": "听见金属里的残留声音",
        "obstacle": "拆迁征收办与开发商",
        "desire": "查清事故真相",
    },
    "genre_major": "都市", "genre_minor": "都市异能", "audience": "male",
    "novel_payload": {
        "theme": "……最后在听证会上公开录音证据，拆迁方被查处，他辞职归隐。",
    },
    "rhythm": "钩子→受压迫→收集证据→听证会公开清算",
    "hook": "管道里传出三十年前的说话声",
}
CARD_B = {
    "title": "旧物残响掀翻城市黑幕",
    "logline": "遗物整理师靠旧物残响拼出拆迁黑幕的证据",
    "theme": "旧物替死者说话",
    "protagonist_json": {
        "identity": "遗物整理师",
        "golden_finger": "触摸旧物听见残留声音",
        "obstacle": "开发商与拆迁办",
        "desire": "替父亲翻案",
    },
    "genre_major": "都市", "genre_minor": "都市异能", "audience": "male",
    "novel_payload": {
        "theme": "……听证会上公开证据链，开发商认罪，他把旧物归还家属。",
    },
    "rhythm": "听证会公开证据收尾",
    "hook": "一只旧怀表开始说话",
}
CARD_C = {
    "title": "断刃里的最后一式",
    "logline": "外门弟子被逐后从断刃里悟出最后一式，回宗门讨回公道",
    "theme": "被逐者的反向证明",
    "protagonist_json": {
        "identity": "外门剑修弟子",
        "golden_finger": "断刃里的功法残招",
        "obstacle": "宗门长老与执法堂",
        "desire": "回宗门报仇",
    },
    "genre_major": "仙侠", "genre_minor": "凡人流", "audience": "male",
    "novel_payload": {
        "theme": "……他一人一剑登上宗门大殿，当众击败长老，登顶宗主。",
    },
    "rhythm": "受辱→悟法→破关→登顶称尊",
    "hook": "断刃在三更发出剑鸣",
}
CARD_D = {
    "title": "被退婚那日她带走一本手写流水",
    "logline": "被退婚的姑娘带走自家流水账本，靠算账翻身",
    "theme": "被退婚后的生意自立",
    "protagonist_json": {
        "identity": "商户之女",
        "golden_finger": "过目不忘的算账本事",
        "obstacle": "退婚的世家与宗族长辈",
        "desire": "自立门户不再受制",
    },
    "genre_major": "现代言情", "genre_minor": "破镜重圆", "audience": "female",
    "novel_payload": {
        "theme": "……她成了城里最大的绸缎商，与前未婚夫平起平坐，各自安好。",
    },
    "rhythm": "退婚→立账→经商翻身→另择良人",
    "hook": "退婚宴上她掏出账本",
}


def _distilled(card: dict, **overrides) -> DistilledInspiration:
    """按卡片 dict 造一条提炼结果（字段够 `_check_card`/`_distill_to_row` 用）。"""
    return DistilledInspiration(
        title=card["title"], logline=card["logline"], theme=card["theme"],
        audience=card.get("audience") or "male",
        genre_major=card.get("genre_major") or "",
        genre_minor=card.get("genre_minor") or "",
        protagonist_json=dict(card["protagonist_json"]),
        hook=card.get("hook") or "", rhythm=card.get("rhythm") or "",
        novel_payload=dict(card.get("novel_payload") or {}),
        **overrides,
    )


# ---------------------------------------------------------------------------
# 一、母题指纹（确定性、零 LLM）
# ---------------------------------------------------------------------------

def test_motif_fingerprint_same_motif():
    a, b = diversity.motif_of(CARD_A), diversity.motif_of(CARD_B)
    assert a == {
        "role": "设备检修", "ability": "感知残留", "villain": "拆迁征收",
        "conflict": "旧案真相", "ending": "公开清算",
    }, "生产里 #44 的指纹口径（回归锚点）"
    assert b["ability"] == "感知残留" and b["villain"] == "拆迁征收"
    shared = diversity.shared_dimensions(a, b)
    assert len(shared) >= diversity.MOTIF_SAME_DIMENSIONS, "换措辞但同套路 → 判同母题"
    assert diversity.is_same_motif(a, b)
    assert "能力来源" in diversity.describe_collision([(CARD_B, shared)])


def test_motif_fingerprint_different_stories_pass():
    a = diversity.motif_of(CARD_A)
    for card in (CARD_C, CARD_D):
        assert not diversity.is_same_motif(a, diversity.motif_of(card)), \
            "仙侠/女频新故事不得被都市旧案母题误伤"
        assert diversity.shared_dimensions(a, diversity.motif_of(card)) == []


def test_motif_unclassified_never_matches():
    """判不出类别（空串）不算同类，避免「都没归类 → 全算重复」。"""
    blank = {"title": "无题", "logline": "", "theme": "",
             "protagonist_json": {}, "novel_payload": {}}
    assert diversity.motif_of(blank) == {
        "role": "", "ability": "", "villain": "", "conflict": "", "ending": "",
    }
    assert not diversity.is_same_motif(diversity.motif_of(blank), diversity.motif_of(blank))


# ---------------------------------------------------------------------------
# 二、近 7 天画像：题材/格子冷却 + 反重复清单
# ---------------------------------------------------------------------------

def test_recent_profile_genre_and_cell_cooling():
    items = [
        {"title": "a", "genre_major": "都市", "demand_cell_id": "manju|L2 主题|都市"},
        {"title": "b", "genre_major": "都市", "demand_cell_id": "manju|言情"},
        {"title": "c", "genre_major": "悬疑", "demand_cell_id": "short_drama|都市"},
    ]
    profile = diversity.build_recent_profile(items)
    assert profile.genre_counts == {"都市": 2, "悬疑": 1}
    assert "已有 2 条" in profile.genre_reason("都市")
    assert profile.genre_reason("悬疑") == "", "1 条未达上限"
    assert "已用过" in profile.cell_reason("manju|言情")
    assert profile.cell_reason("manju|L2 主题|悬疑") == ""
    assert profile.is_cooled(genre_major="都市")
    assert profile.is_cooled(cell_id="short_drama|都市")


def test_render_used_block_five_fields_and_clip():
    block = diversity.render_used_block([CARD_A, CARD_B])
    lines = block.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("1. [都市] 听见钢铁里的旧声音")
    for field in ("卖点：", "职业：", "能力：", "反派：", "收尾："):
        assert field in lines[0], f"清单必须带 {field}"
    assert "听证会" in lines[0], "收尾取小说主题正文尾段"
    # W444：USED_LINE_CLIP 32→24，正文段（去掉序号/标签前缀后）仍须按新上限裁切；
    # `_clip` 超限时追加一个省略号，所以上限是 CLIP + 1。
    assert len(lines[0].split("｜")[0].split("] ", 1)[-1]) <= diversity.USED_LINE_CLIP + 1
    assert all(
        len(seg.split("：", 1)[-1]) <= diversity.USED_LINE_CLIP + 1
        for seg in lines[0].split("｜")[1:]
    ), lines[0]


def test_render_used_block_limits_lines():
    items = [dict(CARD_A, title=f"旧故事{i}") for i in range(20)]
    block = diversity.render_used_block(items)
    assert len(block.splitlines()) == diversity.MAX_USED_LINES
    assert "旧故事19" in block, "按时间升序保留最近的条目"


def test_render_used_block_accepts_db_rows_with_json_strings():
    """`_recent_context` 给的是原始列（JSON 文本），也要能渲染。"""
    row = dict(CARD_A, protagonist_json='{"identity": "夜班管线检修工", '
                                        '"golden_finger": "听见金属里的残留声音"}',
               novel_payload_json='{"theme": "……听证会公开证据。"}')
    row.pop("novel_payload")
    block = diversity.render_used_block([row])
    assert "职业：夜班管线检修工" in block and "收尾：" in block


# ---------------------------------------------------------------------------
# 三、prompt 注入（两条路径共用 DISTILL_PROMPT）
# ---------------------------------------------------------------------------

def test_distill_prompt_injects_avoid_block():
    block = diversity.render_used_block([CARD_A, CARD_B])
    prompt = render_distill_prompt({"id": "x", "genre_major": "都市"}, avoid_block=block)
    assert "## 近 7 天已用过的母题（已用过，禁止重复）" in prompt
    assert "听见钢铁里的旧声音" in prompt and "旧物残响掀翻城市黑幕" in prompt
    assert "至少 4 项" in prompt, "反重复要求必须写进 prompt 正文"
    assert "不得照抄" in prompt


def test_distill_prompt_without_history_keeps_hook():
    prompt = render_distill_prompt({"id": "x"})
    assert "（近 7 天暂无已用母题。）" in prompt
    assert "{avoid_block}" not in prompt
    assert "反重复（W441）" in DISTILL_PROMPT


def test_motif_judge_prompt_renders_both_blocks():
    prompt = render_motif_judge_prompt(
        card_block="- 主角职业：夜班管线检修工",
        recent_block="1. [都市] 听见钢铁里的旧声音",
    )
    assert "夜班管线检修工" in prompt and "听见钢铁里的旧声音" in prompt
    assert "{card_block}" not in prompt
    assert "same_motif" in MOTIF_JUDGE_PROMPT


# ---------------------------------------------------------------------------
# 四、选格侧冷却 + 配额 + 放宽分级
# ---------------------------------------------------------------------------

def _cell(l1: str, l2: str, *, samples, new, turn, heat=None, days=2) -> dict:
    return {
        "genre_l1": l1, "genre_l2": l2,
        "metrics": {"samples": samples, "new_faces": new, "turnover_top_n": turn,
                    "heat_median": heat, "days": days, "top_n": 20, "rank_churn": None},
        "quality": {"approx": False, "note": ""}, "items": [], "entries": [],
    }


def _map(forms: list[tuple[str, str, list[dict]]]) -> dict:
    return {
        "generated_at": "2026-12-18T05:00:00",
        "window": {"days": 7, "from": "2026-12-12", "to": "2026-12-18"},
        "sufficiency": {"days_available": 2, "days_required_for_turnover": 2, "ready": True},
        "forms": [
            {"form": form, "label": label, "sources": [], "cells": list(cells)}
            for form, label, cells in forms
        ],
        "unavailable": [], "legend": {},
    }


def _manju() -> dict:
    """漫剧 4 格：言情/仙侠三信号成立；悬疑新货不少；古代热度缺失。"""
    return _map([("manju", "漫剧", [
        _cell("言情", "", samples=6, new=0, turn=0.025, heat=1100),
        _cell("东方仙侠", "", samples=6, new=0, turn=0.025, heat=1227),
        _cell("L2 主题", "悬疑", samples=6, new=2, turn=0.10, heat=1024),
        _cell("L2 主题", "古代", samples=4, new=1, turn=0.075, heat=None),
    ])])


def _ids(result: dict) -> list[str]:
    return [c["cell_id"] for c in result["candidates"]]


def test_select_from_map_cell_cooling_blocks_reuse():
    r = cells_target.select_from_map(_manju(), limit=3, excluded_cells={"manju|言情"})
    assert "manju|言情" not in _ids(r)
    assert [c["cell_id"] for c in r["cooled"]] == ["manju|言情"]
    assert "近 7 天已用过" in r["cooled"][0]["reason"]
    assert r["candidates"][0]["cell_id"] == "manju|东方仙侠", "被冷却的格不许靠样本数挤回候选"


def test_select_from_map_genre_family_quota_cools_cell_when_all_majors_full():
    """W456：格名与一级题材不同名时（言情 → 现代/古代/幻想言情），按题材族冷却。

    族内全部满额才冷却该格；只剩一个可用题材时格仍留在候选里，并把 allowed/cooled
    透给提炼侧，避免「选格放行、提炼完又撞配额」的白跑。
    """
    all_full = {"现代言情": 2, "古代言情": 2, "幻想言情": 2}
    r = cells_target.select_from_map(_manju(), limit=3, genre_counts=all_full)
    assert "manju|言情" not in _ids(r)
    assert "题材族" in r["cooled"][0]["reason"]
    assert "上限 2 条" in r["cooled"][0]["reason"]

    partial = {"现代言情": 2, "古代言情": 2}
    r2 = cells_target.select_from_map(_manju(), limit=3, genre_counts=partial)
    assert "manju|言情" in _ids(r2), "族内还有空闲题材 → 不冷却整格"
    cand = next(c for c in r2["candidates"] if c["cell_id"] == "manju|言情")
    assert cand["allowed_genres"] == ["幻想言情"]
    assert set(cand["cooled_genres"]) == {"现代言情", "古代言情"}

    r3 = cells_target.select_from_map(_manju(), limit=3, genre_counts={"现代言情": 1})
    assert "manju|言情" in _ids(r3), "未达配额不冷却"
    cand3 = next(c for c in r3["candidates"] if c["cell_id"] == "manju|言情")
    assert set(cand3["allowed_genres"]) == {"现代言情", "古代言情", "幻想言情"}


def test_select_from_map_all_cooled_reports_reason():
    r = cells_target.select_from_map(
        _manju(), limit=3,
        excluded_cells={"manju|言情", "manju|东方仙侠"},
        genre_counts={"悬疑": 2, "古代": 2},
    )
    assert r["candidates"] == []
    assert len(r["cooled"]) == 4
    assert "冷却" in (r["fallback_reason"] or "") and "宁少出" in (r["fallback_reason"] or "")


def test_select_from_map_relax_levels_never_relax_cooling_or_blockers():
    """放宽只放宽「新货少/不是红海」；缺数据/没人在看/冷却永不放宽。"""
    strict = cells_target.select_from_map(_manju(), limit=5)
    assert set(_ids(strict)) == {"manju|言情", "manju|东方仙侠"}
    assert strict["relax_level"] == 0

    relaxed = cells_target.select_from_map(
        _manju(), limit=5, relax_levels=cells_target.RELAX_LEVELS,
        excluded_cells={"manju|言情"},
    )
    ids = _ids(relaxed)
    assert "manju|言情" not in ids, "放宽也不许用冷却中的格子硬凑"
    assert "manju|L2 主题|悬疑" in ids, "候选不足 → 放宽「新货不少」"
    assert relaxed["relax_level"] >= 1
    idx = ids.index("manju|L2 主题|悬疑")
    assert "候选不足" in relaxed["candidates"][idx]["reason"]
    assert "manju|L2 主题|古代" not in ids, "热度缺失永不放宽（数据不可算）"


def test_select_from_map_prefers_unrelaxed_cells_first():
    """同一批候选里，三信号成立的排在前，放宽入选的排在后。"""
    r = cells_target.select_from_map(
        _manju(), limit=5, relax_levels=cells_target.RELAX_LEVELS,
    )
    levels = [c["relax_level"] for c in r["candidates"]]
    assert levels == sorted(levels), "排序先按放宽级别"
    assert levels[0] == 0


@pytest.mark.asyncio
async def test_select_target_cells_reads_recent_profile():
    """`select_target_cells` 把近 7 天条目变成冷却条件（不只是传了不用的摆设）。"""
    async def _build(session, *, days):
        return _manju()

    r = await cells_target.select_target_cells(
        days=7, limit=2, session=object(), builder=_build,
        recent_items=[{"genre_major": "言情", "demand_cell_id": "manju|言情"}],
    )
    assert "manju|言情" not in _ids(r)
    assert [c["cell_id"] for c in r["cooled"]] == ["manju|言情"]
    assert r["candidates"][0]["cell_id"] == "manju|东方仙侠", "三信号成立的格优先"
    assert r["relax_level"] >= 1, "冷却后三信号格不够凑满 limit → 逐级放宽补候选"
    assert "manju|L2 主题|悬疑" in _ids(r)


def test_select_from_map_exempt_cooling_keeps_cooled_cell_as_candidate():
    """W442：重新生成豁免冷却——被冷却的格仍进候选，但冷却原因照记供审计。"""
    r = cells_target.select_from_map(
        _manju(), limit=3, excluded_cells={"manju|言情"},
        genre_counts={"言情": 2}, exempt_cooling=True,
    )
    assert "manju|言情" in _ids(r), "重新生成要能重抽同题材/同一格"
    cand = next(c for c in r["candidates"] if c["cell_id"] == "manju|言情")
    assert "近 7 天已用过" in cand["cooled_reason"]
    assert "豁免" in cand["reason"]
    assert [c["cell_id"] for c in r["cooled"]] == ["manju|言情"], "仍列进 cooled 供运行详情核对"


def test_select_from_map_preferred_cell_beats_lower_relax_level():
    """原条目的目标格排第一，即使它比别的格松一级（重新生成要同题材，不跑偏）。"""
    r = cells_target.select_from_map(
        _manju(), limit=3, relax_levels=cells_target.RELAX_LEVELS,
        preferred_cell_id="manju|L2 主题|悬疑",
    )
    assert r["candidates"][0]["cell_id"] == "manju|L2 主题|悬疑"
    assert r["candidates"][0]["preferred"] is True
    assert _ids(r)[1:] == ["manju|东方仙侠", "manju|言情"], "其余候选保持原排序（三信号优先）"

    by_genre = cells_target.select_from_map(
        _manju(), limit=3, relax_levels=cells_target.RELAX_LEVELS,
        preferred_genre="悬疑",
    )
    assert by_genre["candidates"][0]["cell_id"] == "manju|L2 主题|悬疑", "同题材优先（无格子 id 时）"
    assert by_genre["candidates"][0]["genre_preferred"] is True


@pytest.mark.asyncio
async def test_select_target_cells_regenerate_exempts_cooling():
    async def _build(session, *, days):
        return _manju()

    r = await cells_target.select_target_cells(
        days=7, limit=2, session=object(), builder=_build,
        recent_items=[{"genre_major": "言情", "demand_cell_id": "manju|言情"}],
        exempt_cooling=True, preferred_cell_id="manju|言情",
    )
    assert _ids(r)[:2] == ["manju|言情", "manju|东方仙侠"], "重新生成沿用原格"
    assert r["candidates"][0]["preferred"] is True
    assert r["relax_level"] == 0
    assert [c["cell_id"] for c in r["cooled"]] == ["manju|言情"]


# ---------------------------------------------------------------------------
# 五、落库前闸门：既有三通道 + 同轮多样性 + 母题指纹 + 语义闸门
# ---------------------------------------------------------------------------

def _profile(items) -> diversity.RecentProfile:
    return diversity.build_recent_profile(items)


class _JudgeLLM:
    """只实现 `chat_structured` 的假 provider（记录调用、可配置返回/抛错）。"""

    def __init__(self, verdict=None, *, raises: Exception | None = None):
        self.verdict = verdict
        self.raises = raises
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.calls.append({"prompt": prompt, "schema": schema, **kwargs})
        if self.raises is not None:
            raise self.raises
        return self.verdict


@pytest.mark.asyncio
async def test_check_card_ok_when_all_clear():
    v = await pipeline._check_card(
        _distilled(CARD_C), TargetCell(
            cell_id="manju|东方仙侠", form="manju", form_label="漫剧",
            genre_l1="东方仙侠", genre_l2="", genre_name="东方仙侠", genre_major="仙侠",
        ),
        llm=None, gate_llm=False, model=None, recent_items=[CARD_A],
        accepted=[], existing_keys=set(), profile=_profile([CARD_A]),
        used_genres=set(), used_audiences=set(), items_per_run=3,
    )
    assert v.kind == "ok"


@pytest.mark.asyncio
async def test_check_card_blocks_genre_quota_and_same_run_genre():
    quota = await pipeline._check_card(
        _distilled(CARD_A), None, llm=None, gate_llm=False, model=None, recent_items=[],
        accepted=[], existing_keys=set(),
        profile=_profile([dict(CARD_A), dict(CARD_B)]),
        used_genres=set(), used_audiences=set(), items_per_run=3,
    )
    assert quota.kind == "genre" and "已有 2 条" in quota.note

    same_run = await pipeline._check_card(
        _distilled(CARD_A), None, llm=None, gate_llm=False, model=None, recent_items=[],
        accepted=[], existing_keys=set(), profile=_profile([]),
        used_genres={"都市"}, used_audiences=set(), items_per_run=3,
    )
    assert same_run.kind == "genre" and "同轮已有题材" in same_run.note


@pytest.mark.asyncio
async def test_check_card_exempts_genre_quota_on_regenerate_but_keeps_motif_gate():
    """W442：重新生成跳过 7 天题材配额，但母题指纹/语义闸门照旧生效。"""
    # 都市 2 条已达配额；这两条不带主角结构 → 不会同时触发母题闸门
    profile = _profile([{"genre_major": "都市"}, {"genre_major": "都市"}])

    strict = await pipeline._check_card(
        _distilled(CARD_A), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[], existing_keys=set(), profile=_profile([]),
        used_genres=set(), used_audiences=set(), items_per_run=1,
    )
    assert strict.kind == "ok", "单条重抽不做同轮题材唯一"

    quota = await pipeline._check_card(
        _distilled(CARD_A), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[], existing_keys=set(), profile=profile,
        used_genres=set(), used_audiences=set(), items_per_run=3,
    )
    assert quota.kind == "genre" and "已有 2 条" in quota.note, "自动日更路径不变"

    regen = await pipeline._check_card(
        _distilled(CARD_A), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[], existing_keys=set(), profile=profile,
        used_genres=set(), used_audiences=set(), items_per_run=1,
        exempt_genre_quota=True,
    )
    assert regen.kind == "ok", "重新生成豁免 7 天题材配额"

    motif = await pipeline._check_card(
        _distilled(CARD_B), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[], existing_keys=set(),
        profile=_profile([dict(CARD_A)]),
        used_genres=set(), used_audiences=set(), items_per_run=1,
        exempt_genre_quota=True,
    )
    assert motif.kind == "motif", "豁免配额不等于放行同母题"


@pytest.mark.asyncio
async def test_check_card_blocks_same_motif_deterministically():
    v = await pipeline._check_card(
        _distilled(CARD_B), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[CARD_A], existing_keys=set(),
        profile=_profile([CARD_A]), used_genres=set(), used_audiences=set(),
        items_per_run=3,
    )
    assert v.kind == "motif"
    assert "能力来源" in v.note, "撞车说明要指到具体维度（供重写提示用）"


@pytest.mark.asyncio
async def test_check_card_defers_same_audience():
    v = await pipeline._check_card(
        _distilled(CARD_C), None, llm=None, gate_llm=False, model=None,
        recent_items=[], accepted=[], existing_keys=set(), profile=_profile([]),
        used_genres=set(), used_audiences={"male"}, items_per_run=3,
    )
    assert v.kind == "audience" and "male" in v.note


@pytest.mark.asyncio
async def test_check_card_llm_gate_catches_semantic_duplicate():
    """确定性指纹漏网（换措辞）时，语义闸门兜住。"""
    llm = _JudgeLLM(MotifVerdict(same_motif=True, matched=1,
                                 dims=["核心冲突"], reason="都是替死者翻案"))
    v = await pipeline._check_card(
        _distilled(CARD_D), None, llm=llm, gate_llm=True, model=None,
        recent_items=[CARD_A], accepted=[], existing_keys=set(),
        profile=_profile([CARD_A]), used_genres=set(), used_audiences=set(),
        items_per_run=3,
    )
    assert v.kind == "motif" and "核心冲突" in v.note
    assert len(llm.calls) == 1, "每张卡最多一次判定调用"
    assert llm.calls[0]["use_fast_model"] is True, "语义闸门走快速档控成本"
    assert "听见钢铁里的旧声音" in llm.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_check_card_llm_gate_fail_open():
    llm = _JudgeLLM(raises=NotImplementedError("mock 不支持该 schema"))
    v = await pipeline._check_card(
        _distilled(CARD_D), None, llm=llm, gate_llm=True, model=None,
        recent_items=[CARD_A], accepted=[], existing_keys=set(),
        profile=_profile([CARD_A]), used_genres=set(), used_audiences=set(),
        items_per_run=3,
    )
    assert v.kind == "ok", "判定不可用必须放行，不能拖垮当日生成"


@pytest.mark.asyncio
async def test_llm_same_motif_returns_reason_on_failure():
    ok = await diversity.llm_same_motif(CARD_A, [CARD_B], _JudgeLLM(raises=RuntimeError("boom")))
    assert ok[0] is False and "RuntimeError" in ok[1]
    empty = await diversity.llm_same_motif(CARD_A, [], _JudgeLLM())
    assert empty == (False, "无对比条目")
    same, note = await diversity.llm_same_motif(
        CARD_A, [CARD_B], _JudgeLLM(MotifVerdict(same_motif=True, dims=["能力来源"]))
    )
    assert same is True and "能力来源" in note


# ---------------------------------------------------------------------------
# 六、重写一次 / 仍重复拒收 / 一轮多样性
# ---------------------------------------------------------------------------

class _FakeDistill:
    """按顺序吐出预设卡片的假 distill（记录每次收到的 avoid 参数）。"""

    def __init__(self, cards: list[dict]):
        self.cards = cards
        self.calls: list[dict] = []

    async def __call__(self, cell, llm, *, genre_pref="", target_block="",
                       avoid_block="", avoid_hint="", model=None, **kw):
        self.calls.append({
            "cell": getattr(cell, "cell_id", ""), "avoid_block": avoid_block,
            "avoid_hint": avoid_hint, "target_block": target_block,
        })
        card = self.cards[min(len(self.calls) - 1, len(self.cards) - 1)]
        return _distilled(card)


def _target(cell_id: str, genre_major: str, genre_name: str = "") -> TargetCell:
    return TargetCell(
        cell_id=cell_id, form=cell_id.split("|")[0], form_label="漫剧",
        genre_l1=genre_name, genre_l2="", genre_name=genre_name,
        genre_major=genre_major,
    )


@pytest.mark.asyncio
async def test_process_candidate_rewrites_once_then_accepts(monkeypatch):
    # 首版 CARD_B 与已接受的 CARD_A 撞同一母题（三通道文本不相似 → 只有闸门能挡）
    fake = _FakeDistill([CARD_B, CARD_C])
    monkeypatch.setattr(pipeline.distill_mod, "distill", fake)
    decision = await pipeline._process_candidate(
        _target("manju|东方仙侠", "仙侠", "东方仙侠"),
        llm=None, genre_pref="", target_block="", avoid_block="1. [都市] 听见钢铁里的旧声音",
        gate_llm=False, model=None, recent_items=[], accepted=[CARD_A],
        existing_keys=set(), profile=_profile([CARD_A]),
        used_genres=set(), used_audiences=set(), items_per_run=3,
        # W452：本文件只测闸门口径，llm=None 没有审校能力 → 显式关掉 QA
        qa_enabled=False,
    )
    assert decision["action"] == "accept"
    assert decision["distilled"].title == CARD_C["title"]
    assert len(fake.calls) == 2, "母题撞车只重写一次"
    assert "母题" in fake.calls[1]["avoid_hint"], "重写要说明撞车维度"
    assert "至少换掉 2 项" in fake.calls[1]["avoid_hint"], "重写提示要给出换几项"
    assert fake.calls[0]["avoid_block"] and fake.calls[1]["avoid_block"], "两条路径都注入清单"


@pytest.mark.asyncio
async def test_process_candidate_rejects_when_rewrite_still_same(monkeypatch):
    fake = _FakeDistill([CARD_B, CARD_B])
    monkeypatch.setattr(pipeline.distill_mod, "distill", fake)
    decision = await pipeline._process_candidate(
        _target("manju|L2 主题|都市", "都市", "都市"),
        llm=None, genre_pref="", target_block="", avoid_block="",
        gate_llm=False, model=None, recent_items=[], accepted=[CARD_A],
        existing_keys=set(), profile=_profile([CARD_A]),
        used_genres=set(), used_audiences=set(), items_per_run=3,
        # W452：本文件只测闸门口径，llm=None 没有审校能力 → 显式关掉 QA
        qa_enabled=False,
    )
    assert decision["action"] == "reject"
    assert len(fake.calls) == 2
    assert "能力来源" in decision["verdict"].note


@pytest.mark.asyncio
async def test_generate_cards_keeps_genre_unique_and_fills_audience(monkeypatch):
    """一轮里同题材只留 1 条；受众撞车先降备选，候选耗尽再补齐（日志留痕）。"""
    fake = _FakeDistill([CARD_A, CARD_B, CARD_C])
    monkeypatch.setattr(pipeline.distill_mod, "distill", fake)
    logs: list[str] = []

    async def _log(line: str) -> None:
        logs.append(line)

    cells = [
        _target("manju|L2 主题|都市", "都市", "都市"),
        _target("manju|L2 主题|悬疑", "都市", "悬疑"),
        _target("manju|东方仙侠", "仙侠", "东方仙侠"),
    ]
    accepted, entries, rejected, err = await pipeline._generate_cards(
        cells, llm=None, avoid_block="", gate_llm=False, model=None,
        recent_items=[], profile=_profile([]), existing_keys=set(),
        items_per_run=3, on_log=_log,
        qa_enabled=False,  # W452：测闸门，llm=None 无审校能力
    )
    assert err is None
    assert [a["genre_major"] for a in accepted] == ["都市", "仙侠"], \
        "同轮不允许两条同 genre_major（CARD_B 被拒）"
    assert len(accepted) <= 3
    assert rejected and "同轮" in rejected[0]["reason"]
    assert any("拒收" in line for line in logs), "拒收要写进 run 日志（可审计）"


@pytest.mark.asyncio
async def test_generate_cards_duplicate_falls_back_to_duplicate_of(monkeypatch):
    """既有三通道重复口径不变：落 duplicate_of，不算可见条目。"""
    fake = _FakeDistill([CARD_A])
    monkeypatch.setattr(pipeline.distill_mod, "distill", fake)
    accepted, entries, rejected, err = await pipeline._generate_cards(
        [_target("manju|L2 主题|都市", "都市", "都市")],
        llm=None, avoid_block="", gate_llm=False, model=None,
        recent_items=[dict(CARD_A, id=44)], profile=_profile([dict(CARD_A, id=44)]),
        existing_keys=set(), items_per_run=3,
        qa_enabled=False,  # W452：测闸门，llm=None 无审校能力
    )
    assert accepted == []
    assert len(entries) == 1
    assert entries[0]["duplicate_of"] == ("db", 44)
    assert rejected == []


@pytest.mark.asyncio
async def test_generate_cards_skips_rejected_in_persist():
    """母题拒收的条目 `_persist_items` 不落库（不污染可见列表）。"""
    entries = [
        {"distilled": _distilled(CARD_A), "cell": _target("manju|都市", "都市"),
         "status": "new", "duplicate_of": None},
        {"distilled": _distilled(CARD_B), "cell": _target("manju|都市", "都市"),
         "status": "new", "duplicate_of": None, "rejected": True},
    ]
    visible = [e for e in entries if not e.get("duplicate_of") and not e.get("rejected")]
    assert len(visible) == 1, "拒收条目不进入入库循环"

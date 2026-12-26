"""W327：格子驱动选格 `services/inspiration/cells_target.py` 单测 + 两条路径集成。

覆盖订单要求：三信号逐条边界（中位数上下）、null 排除、同 form 内比较（不跨
form 混比）、排序确定、反证条件按实际数值生成、`未归类` 不入选、有候选时
prompt 含目标格、无候选走 fallback 且标 `target_source`、`demand_cell_id` 落库、
标题零泄漏在新路径同样成立、返回结构不含任何榜单条目。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    InspirationItem,
    InspirationItemSource,
    InspirationRun,
    InspirationSource,
)
from backend.app.services.inspiration import cells_target, pipeline
from backend.app.services.inspiration.profile import LLM_CELL_KEYS
from backend.app.services.inspiration.prompts import render_distill_prompt
from backend.app.services.inspiration.types import DistilledInspiration, Signal

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 构造需求地图（纯数据，字段与 demand_map.build_demand_map 输出一致）
# ---------------------------------------------------------------------------

def _cell(l1: str, l2: str, *, samples, new, turn, heat=None, days=2,
          items=None) -> dict:
    return {
        "genre_l1": l1, "genre_l2": l2,
        "metrics": {
            "samples": samples, "new_faces": new, "turnover_top_n": turn,
            "heat_median": heat, "days": days, "top_n": 20, "rank_churn": None,
        },
        "quality": {"approx": False, "note": ""},
        "items": list(items or []), "entries": list(items or []),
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


def _manju(**overrides) -> dict:
    """漫剧 4 格：3 个参与中位数（样本 ≥3）→ new 中位 1、换手中位 0.075。"""
    cells = [
        _cell("L2 主题", "悬疑", samples=6, new=2, turn=0.10, heat=1024),
        _cell("言情", "", samples=6, new=0, turn=0.025, heat=1100),
        _cell("L2 主题", "古代", samples=4, new=1, turn=0.075, heat=None),
        _cell("东方仙侠", "", samples=2, new=0, turn=0.025, heat=1227),
    ]
    for key, value in overrides.items():
        for c in cells:
            if c["genre_l2"] == key or c["genre_l1"] == key:
                c["metrics"].update(value)
    return _map([("manju", "漫剧", cells)])


def _ids(result: dict) -> list[str]:
    return [c["cell_id"] for c in result["candidates"]]


def _excluded_of(result: dict, l2: str) -> dict:
    for e in result["excluded"]:
        if e["genre_l2"] == l2 or e["genre_l1"] == l2:
            return e
    raise AssertionError(f"{l2} 既不在候选也不在排除列表")


# ---------------------------------------------------------------------------
# 一、三信号边界
# ---------------------------------------------------------------------------

def test_select_basic_and_reasons():
    r = cells_target.select_from_map(_manju(), limit=3)
    assert _ids(r) == ["manju|言情", "manju|东方仙侠"], "命中顺序按样本数降序"
    first = r["candidates"][0]
    assert first["signals"]["samples"] == 6
    assert first["form_median"] == {
        "samples": 6.0, "new_faces": 1.0, "turnover_top_n": 0.075, "participants": 3,
    }
    assert "新面孔 0" in first["reason"] and "同形态中位 1" in first["reason"]
    # 古代格：样本 4 且热度中位缺失 → 「有人在看」不成立
    assert "热度中位数缺失" in _excluded_of(r, "古代")["reason"]
    # 悬疑格：新面孔 2 不低于中位 1 → 新货不少
    assert "新货不少" in _excluded_of(r, "悬疑")["reason"]


def test_watching_by_heat_median_only():
    """samples < 5 但 heat_median 有值 → 「有人在看」成立。"""
    r = cells_target.select_from_map(_manju(), limit=3)
    cand = [c for c in r["candidates"] if c["cell_id"] == "manju|东方仙侠"][0]
    assert cand["signals"]["samples"] == 2
    assert "热度中位 1227 非空" in cand["reason"]

    # 同一格子把热度抹掉 → 直接排除（不许用 0 顶替）
    no_heat = _manju(东方仙侠={"heat_median": None, "new_faces": 0, "turnover_top_n": 0.025})
    r2 = cells_target.select_from_map(no_heat, limit=3)
    assert "manju|东方仙侠" not in _ids(r2)
    assert "热度中位数缺失" in _excluded_of(r2, "东方仙侠")["reason"]


def test_new_faces_equal_to_median_is_not_low():
    """信号 2 用严格小于：等于中位数不算「新货少」。"""
    r = cells_target.select_from_map(_manju(言情={"new_faces": 1}), limit=3)
    assert "manju|言情" not in _ids(r)
    assert "新货不少" in _excluded_of(r, "言情")["reason"]


def test_turnover_equal_to_median_still_ok():
    """信号 3 用不高于（<=）：等于中位数仍算「不是红海」。"""
    r = cells_target.select_from_map(_manju(言情={"turnover_top_n": 0.075}), limit=3)
    assert "manju|言情" in _ids(r)


def test_high_turnover_with_low_new_is_accepted():
    """字面口径：换手率高于中位但新货也少 → 老货轮换，仍算缺口（不单独否决）。"""
    r = cells_target.select_from_map(_manju(言情={"turnover_top_n": 0.2}), limit=3)
    assert "manju|言情" in _ids(r)
    cand = [c for c in r["candidates"] if c["cell_id"] == "manju|言情"][0]
    assert "老货轮换" in cand["reason"]


def test_null_metrics_are_excluded_not_zero():
    """new_faces / turnover 为 null → 样本不足排除，绝不按 0 处理。"""
    for field in ("new_faces", "turnover_top_n"):
        r = cells_target.select_from_map(_manju(言情={field: None}), limit=3)
        assert "manju|言情" not in _ids(r)
        e = _excluded_of(r, "言情")
        assert "样本不足" in e["reason"]
        assert e["signals"][field] is None


def test_samples_null_is_excluded():
    r = cells_target.select_from_map(_manju(言情={"samples": None}), limit=3)
    assert "manju|言情" not in _ids(r)
    assert "样本不足" in _excluded_of(r, "言情")["reason"]


# ---------------------------------------------------------------------------
# 二、同 form 内比较，不跨 form 混比
# ---------------------------------------------------------------------------

def test_median_is_per_form_not_global():
    """同样的数值在不同 form 里结论不同（因为各自的中位数不同）。"""
    forms = [
        ("manju", "漫剧", [
            _cell("甲", "", samples=6, new=0, turn=0.01),
            _cell("乙", "", samples=6, new=0, turn=0.01),
            _cell("丙", "", samples=6, new=0, turn=0.01),
            _cell("目标", "", samples=9, new=2, turn=0.02, heat=900),
        ]),
        ("short_drama", "短剧", [
            # 该 form 的中位数被拉到 3 → 同样的 new=2 就是「新货少」
            _cell("甲", "", samples=8, new=3, turn=0.05),
            _cell("乙", "", samples=8, new=3, turn=0.05),
            _cell("丙", "", samples=8, new=5, turn=0.05),
            _cell("目标", "", samples=9, new=2, turn=0.02, heat=900),
        ]),
    ]
    r = cells_target.select_from_map(_map(forms), limit=5)
    assert _ids(r) == ["short_drama|目标"], "manju 的同一格子应因新货不低于中位被排除"
    assert r["forms_summary"][0]["new_faces_median"] == 0.0
    assert r["forms_summary"][1]["new_faces_median"] == 3.0
    assert "新货不少" in _excluded_of(r, "目标")["reason"] if len(r["excluded"]) else True


def test_form_without_enough_comparable_cells_is_excluded():
    """同 form 内可比格子 <3 → 中位数不可得，整个 form 排除并写明理由。"""
    forms = [("novel", "小说", [
        _cell("甲", "", samples=6, new=0, turn=0.01, heat=100),
        _cell("乙", "", samples=6, new=0, turn=0.01, heat=100),
    ])]
    r = cells_target.select_from_map(_map(forms), limit=3)
    assert r["candidates"] == []
    assert r["fallback_reason"]
    assert all("中位数不可得" in e["reason"] for e in r["excluded"])


# ---------------------------------------------------------------------------
# 三、未归类
# ---------------------------------------------------------------------------

def test_unclassified_never_candidate_and_not_in_median():
    cells = [
        _cell("L2 主题", "悬疑", samples=6, new=2, turn=0.10, heat=1024),
        _cell("言情", "", samples=6, new=0, turn=0.025, heat=1100),
        _cell("L2 主题", "古代", samples=4, new=1, turn=0.075, heat=1500),
        _cell("未归类", "", samples=103, new=22, turn=1.425, heat=967.5),
    ]
    r = cells_target.select_from_map(_map([("manju", "漫剧", cells)]), limit=5)
    assert all(c["genre_l1"] != "未归类" for c in r["candidates"])
    assert "manju|未归类" not in _ids(r)
    unclassified = [e for e in r["excluded"] if e["genre_l1"] == "未归类"][0]
    assert "未归类格子不入选" in unclassified["reason"]
    # 中位数参照数 = 3（未归类不参与），否则阈值会被离群的 new=22 抬高到 9.5
    assert r["forms_summary"][0]["median_participants"] == 3
    assert r["forms_summary"][0]["new_faces_median"] == 1.0


# ---------------------------------------------------------------------------
# 四、反证条件按实际数值生成
# ---------------------------------------------------------------------------

def test_refutation_uses_actual_numbers():
    r = cells_target.select_from_map(_manju(), limit=3)
    qingyan = [c for c in r["candidates"] if c["cell_id"] == "manju|言情"][0]
    xianxia = [c for c in r["candidates"] if c["cell_id"] == "manju|东方仙侠"][0]
    assert len(qingyan["refutation"]) == 3
    # 样本数不同 → 第三句数字不同
    assert "当前 6" in qingyan["refutation"][2]
    assert "当前 2" in xianxia["refutation"][2]
    # 新面孔门槛随数值变化：0 → ≥1；再把中位数拉高（新增一格 new=6）
    cells = [
        _cell("L2 主题", "悬疑", samples=6, new=2, turn=0.10, heat=1024),
        _cell("言情", "", samples=6, new=0, turn=0.025, heat=1100),
        _cell("L2 主题", "古代", samples=4, new=1, turn=0.075, heat=None),
        _cell("L2 主题", "玄幻", samples=6, new=8, turn=0.10, heat=900),
    ]
    r2 = cells_target.select_from_map(_map([("manju", "漫剧", cells)]), limit=3)
    q2 = [c for c in r2["candidates"] if c["cell_id"] == "manju|言情"][0]
    # 中位 = median(2,0,1,8) = 1.5 → 门槛 = max(0+1, ceil(1.5)) = 2（随数值变化）
    assert q2["form_median"]["new_faces"] == 1.5
    assert "≥2" in q2["refutation"][0] and "中位 1.5" in q2["refutation"][0]


# ---------------------------------------------------------------------------
# 五、排序确定 + 结构不含榜单条目
# ---------------------------------------------------------------------------

def test_ordering_is_deterministic():
    r = cells_target.select_from_map(_manju(), limit=3)
    again = cells_target.select_from_map(_manju(), limit=3)
    assert _ids(r) == _ids(again)
    # 形态顺序 manju 先于 short_drama；同 form 内样本多者先
    forms = [
        ("short_drama", "短剧", [
            _cell("甲", "", samples=6, new=2, turn=0.01),
            _cell("乙", "", samples=6, new=2, turn=0.01),
            _cell("丙", "", samples=6, new=2, turn=0.01),
            _cell("目标", "", samples=9, new=0, turn=0.01, heat=900),
        ]),
        ("manju", "漫剧", [
            _cell("甲", "", samples=6, new=2, turn=0.01),
            _cell("乙", "", samples=6, new=2, turn=0.01),
            _cell("丙", "", samples=6, new=2, turn=0.01),
            _cell("目标", "", samples=3, new=0, turn=0.01, heat=900),
        ]),
    ]
    r = cells_target.select_from_map(_map(forms), limit=5)
    assert _ids(r)[0].startswith("manju")


def test_zero_median_new_faces_blocks_whole_form():
    """同形态中位 new_faces = 0 时，没有格子能「低于中位」→ 该 form 无候选（须 fallback）。"""
    forms = [("manju", "漫剧", [
        _cell("甲", "", samples=6, new=0, turn=0.01),
        _cell("乙", "", samples=6, new=0, turn=0.01),
        _cell("丙", "", samples=6, new=0, turn=0.01),
    ])]
    r = cells_target.select_from_map(_map(forms), limit=3)
    assert r["candidates"] == []
    assert r["forms_summary"][0]["new_faces_median"] == 0.0
    assert r["fallback_reason"]


def test_result_contains_no_item_content():
    """把榜单条目标题/链接塞进格子 → 选格结果与 prompt 里都不许出现。"""
    titles = ["重生之嫡女归来", "都市战神归来"]
    cells = [
        _cell("言情", "", samples=6, new=0, turn=0.025, heat=1100,
              items=[{"title": titles[0], "url": "https://x.example/a"}, {"title": titles[1], "url": "https://x.example/b"}]),
        _cell("L2 主题", "悬疑", samples=6, new=2, turn=0.10, heat=1024),
        _cell("L2 主题", "古代", samples=4, new=1, turn=0.075, heat=1500),
    ]
    r = cells_target.select_from_map(_map([("manju", "漫剧", cells)]), limit=3)
    blob = json.dumps(r, ensure_ascii=False)
    assert "重生之嫡女" not in blob and "x.example" not in blob
    assert all("items" not in c and "title" not in c for c in r["candidates"])

    tc = cells_target.TargetCell.from_candidate(r["candidates"][0])
    block = cells_target.render_target_block(tc)
    prompt = render_distill_prompt(tc.to_view(), target_block=block)
    assert "言情" in block and "换手率" in block
    assert titles[0] not in prompt and "x.example" not in prompt


def test_target_view_within_llm_whitelist():
    tc = cells_target.TargetCell.from_candidate(
        cells_target.select_from_map(_manju(), limit=1)["candidates"][0]
    )
    assert set(tc.to_view()) <= LLM_CELL_KEYS
    assert cells_target.TARGET_VIEW_EXTRA_KEYS <= LLM_CELL_KEYS


def test_render_target_block_mentions_signals_and_refutation():
    r = cells_target.select_from_map(_manju(), limit=1)
    tc = cells_target.TargetCell.from_candidate(r["candidates"][0])
    block = cells_target.render_target_block(tc)
    for token in ("漫剧", "言情", "在榜样本", "新面孔", "换手率", "反证条件",
                  "不得提及、复述、影射任何已有作品", "recommended_type"):
        assert token in block, token
    assert all(line in block for line in tc.refutation)


# ---------------------------------------------------------------------------
# 六、pipeline 集成：两条路径
# ---------------------------------------------------------------------------

_TITLE_POOL = (
    "玄幻宗门系统新书登榜",
    "都市复仇打脸短剧破亿",
    "悬疑凶案单元剧口碑走高",
    "玄幻升级流新作霸榜",
)


def _signals(n=4):
    return [
        Signal(
            sid=f"s{i}_w327{i:02d}", title=_TITLE_POOL[i % len(_TITLE_POOL)],
            url=f"https://a.com/w327/{i}", excerpt=f"摘录{i}" * 30,
            source_id=i + 1, source_name=f"src{i + 1}", source_type="rss",
            weight=1.0, published=NOW, fetched_at=NOW,
        )
        for i in range(n)
    ]


async def _fake_collect(signals):
    async def _collect(sources, *, statuses=None, **kw):
        return list(signals), []
    return _collect


async def _seed_sources(session, n=4):
    for i in range(n):
        session.add(InspirationSource(
            name=f"src{i + 1}", source_type="rss", url=f"https://src{i + 1}.com/rss",
            enabled=True, weight=1.0, config_json="{}", headers_json="{}",
        ))
    await session.commit()


async def _seed_run(session, run_id="run_w327"):
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(InspirationRun(
        id=run_id, run_date=date(2026, 12, 6), trigger="manual", status="running",
        stage="collect", progress=0, started_at=now, created_at=now,
        log_tail="",
    ))
    await session.commit()


_CANDIDATE_1 = {
    "cell_id": "manju|言情", "form": "manju", "form_label": "漫剧",
    "genre_l1": "言情", "genre_l2": "", "genre_name": "言情",
    "genre_major": "", "signals": {"samples": 6, "new_faces": 0,
                                    "turnover_top_n": 0.025, "heat_median": 1100, "days": 2},
    "form_median": {"samples": 6.0, "new_faces": 1.0, "turnover_top_n": 0.075,
                    "participants": 3},
    "reason": "在榜样本 6 ≥ 5；新面孔 0 < 同形态中位 1；换手率 0.025 ≤ 0.075",
    "refutation": ["若新面孔数升到 ≥1 → 退出候选",
                   "若换手率连续 3 天高于 0.075 → 退出候选",
                   "若在榜样本数降到 <5 → 退回观察"],
    "quality": {"approx": False, "note": ""},
}
_CANDIDATE_2 = {
    **_CANDIDATE_1, "cell_id": "manju|东方仙侠", "genre_l1": "东方仙侠",
    "genre_l2": "", "genre_name": "东方仙侠",
    "signals": {"samples": 2, "new_faces": 0, "turnover_top_n": 0.025,
                "heat_median": 1227, "days": 2},
}


def _selection(candidates):
    async def _select(*, days=7, limit=3, session=None, builder=None, **kw):
        return {
            "generated_at": "2026-12-18T05:00:00", "days": days, "limit": limit,
            "window": {"days": days}, "ready": True, "days_available": 2,
            "candidates": list(candidates), "excluded": [], "forms_summary": [],
            "cooled": [], "relax_level": 0, "relax_levels": [0],
            "fallback_reason": None if candidates else "三信号没有同时成立的格子",
        }
    return _select


@pytest.mark.asyncio
async def test_pipeline_cells_path(_isolate_data_dir, db_session, monkeypatch):
    """有候选 → 格子驱动：不读榜单条目、demand_cell_id 落 form|l1|l2、无来源证据行。"""
    await _seed_sources(db_session)
    await _seed_run(db_session)
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    monkeypatch.setattr(
        pipeline.collect_mod, "collect_sources", await _fake_collect(_signals())
    )
    monkeypatch.setattr(
        pipeline.cells_target, "select_target_cells",
        _selection([_CANDIDATE_1, _CANDIDATE_2]),
    )

    prompts: list[str] = []
    counter = {"i": 0}

    async def _fake_distill(cell, llm, *, genre_pref="", target_block="", model=None, **kw):
        prompts.append(target_block)
        assert target_block and f"题材：{cell.genre_name}" in target_block
        counter["i"] += 1
        return DistilledInspiration(
            title=f"空槽原创选题{counter['i']}", logline="原创一句话卖点",
            recommended_type="drama", audience="female", genre_major="现代言情",
            genre_minor="都市总裁", theme=f"原创情绪价值{counter['i']}",
            novel_payload={"theme": "主题正文" * 120},
            drama_payload={"episodes_target": 30, "duration_target_sec": 90,
                           "style": "写实生活", "aspect_ratio": "9:16"},
            inference_notes="episodes_target：…；duration_target_sec：…；style：…",
            scores={"heat": 80, "competition": 40, "gap": 75, "feasibility": 85},
        )

    monkeypatch.setattr(pipeline.distill_mod, "distill", _fake_distill)

    async def _no_tagging(*a, **kw):
        raise AssertionError("格子驱动路径不得调用 tagging（它会读榜单标题/简介）")

    monkeypatch.setattr(pipeline.tagging_mod, "classify_tags", _no_tagging)

    item_id = await pipeline.run_pipeline("run_w327", owner_user_id=None)

    async with pipeline.get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_w327")
        assert run.status == "success" and run.stage == "done"
        plan = json.loads(run.query_plan_json)
        assert plan["target_source"] == "cells"
        assert [c["cell_id"] for c in plan["target_cells"]] == [
            "manju|言情", "manju|东方仙侠",
        ]
        assert len(plan["queries"]) == 3, "diversity 脚本依赖 queries 键"
        assert set(json.loads(run.stage_timings_json)) == {
            "collect", "dedupe", "tagging", "score", "distill", "persist",
        }
        assert any("[target] 选格命中" in ln for ln in run.log_tail.splitlines())

        item = await s.get(InspirationItem, item_id)
        assert item.demand_cell_id in ("manju|言情", "manju|东方仙侠")
        assert len(item.demand_cell_id) <= 32
        assert item.genre_major == "现代言情", "目标格撞不到题库时用模型输出兜底"
        sources = (await s.execute(select(InspirationItemSource).where(
            InspirationItemSource.item_id == item_id))).scalars().all()
        assert sources == [], "格子路径不引用榜单条目证据"

    assert prompts and "不得提及、复述、影射任何已有作品" in prompts[0]


@pytest.mark.asyncio
async def test_pipeline_fallback_path_marks_target_source(
    _isolate_data_dir, db_session, monkeypatch,
):
    """无候选 → 退回现有画像路径，run 记录标 target_source="fallback"。"""
    await _seed_sources(db_session)
    await _seed_run(db_session, "run_w327_fb")
    monkeypatch.setattr(pipeline, "get_llm", lambda: _isolate_data_dir["llm"])
    monkeypatch.setattr(
        pipeline.collect_mod, "collect_sources", await _fake_collect(_signals())
    )
    monkeypatch.setattr(
        pipeline.cells_target, "select_target_cells", _selection([])
    )

    item_id = await pipeline.run_pipeline("run_w327_fb", owner_user_id=None)

    async with pipeline.get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_w327_fb")
        assert run.status == "success"
        plan = json.loads(run.query_plan_json)
        assert plan["target_source"] == "fallback"
        assert plan["target_cells"] == []
        assert any("[target] 选格无候选" in ln for ln in run.log_tail.splitlines())
        item = await s.get(InspirationItem, item_id)
        assert item.demand_cell_id and item.demand_cell_id.startswith("c_"), \
            "画像路径的 demand_cell_id 仍是既有 hash id"
        sources = (await s.execute(select(InspirationItemSource).where(
            InspirationItemSource.item_id == item_id))).scalars().all()
        assert len(sources) >= 1

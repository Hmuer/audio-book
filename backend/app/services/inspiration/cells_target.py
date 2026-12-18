"""W327：灵感「选格」——从需求地图的**空槽格子**出发造选题。

背景：W248 起灵感生成只看需求格画像（已不含书名/简介），但格子来自当天榜单
信号聚合，"看榜单什么火 → 提炼一个类似的"这条路径仍然是照搬的根源。本模块
改成**先选需求空槽、再顺着空槽造原创前提**，并且生成侧只接收格子信号
（`to_view()` 白名单），不再接收任何榜单条目内容。

口径（与 `docs/research/demand-map-20261217/mvp.md` 对齐）：

- **有人在看**：`metrics.samples >= 5`（在榜样本够）或 `heat_median` 非空且 > 0；
- **新货少**：`new_faces` 严格低于**同 form** 的中位数；
- **不是红海**：`turnover_top_n` 不高于同 form 中位数；或虽高于中位数但
  `new_faces` 也低于中位数（老货轮换、新货进不来，仍属供给缺口）。

统计复用 `demand_map.build_demand_map()`，不另写一套。缺数据一律 `null`：
`new_faces` / `turnover_top_n` / `samples` 任一为 `null` → 判「样本不足」并排除，
绝不用 0 或估算替代。

中位数只在「同 form 内、`samples >= MIN_SAMPLES_IN_MEDIAN` 且该指标非 null」的
格子间计算；可比格子少于 `MIN_CELLS_FOR_MEDIAN` 个 → 该 form 的中位数不可得，
整个 form 排除（理由写明），不跨 form 混比。

`未归类` 格子永不入选：格子没对齐题材 taxonomy，围绕它造选题没有方向性
（这条是本模块的判断，订单未硬性要求，已在交付报告单列）。
"""
from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Iterable

from ..demand_map import (
    DEFAULT_DAYS,
    L2_GROUP_LABEL,
    MAX_DAYS,
    UNCLASSIFIED_LABEL,
    build_demand_map,
)
from .constants import NOVEL_GENRES

logger = logging.getLogger(__name__)

TARGET_DAYS = DEFAULT_DAYS
DEFAULT_LIMIT = 3
MAX_LIMIT = 10
#: 「有人在看」的样本下限（产品口径）
MIN_SAMPLES_FOR_OBSERVATION = 5
#: 同 form 内参与中位数计算的格子最低样本数（样本更少的格子口径不稳，只观察不参照）
MIN_SAMPLES_IN_MEDIAN = 3
#: 同 form 内至少几个可比格子才算「中位数可得」
MIN_CELLS_FOR_MEDIAN = 3
#: 形态顺序（与 demand_map.FORMS 一致）：漫剧 → 短剧 → 小说
FORM_ORDER = ("manju", "short_drama", "novel")

#: `demand_cell_id` 是 String(32)，稳定 id 截断到这里
CELL_ID_MAX = 32

#: 生成侧可见的白名单键（与 profile.LLM_CELL_KEYS 并集，新增键必须同步登记）
TARGET_VIEW_EXTRA_KEYS: frozenset[str] = frozenset({
    "form", "form_label", "genre_l1", "genre_l2", "genre_name",
    "demand_signals", "form_median", "quality_note", "refutation",
})


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def cell_id_of(form: str, genre_l1: str, genre_l2: str) -> str:
    """稳定格子 id：`form|l1|l2`（语义），按 `demand_cell_id` 列宽截断。"""
    parts = [p for p in (form, genre_l1, genre_l2) if p]
    return "|".join(parts)[:CELL_ID_MAX]


def genre_name_of(genre_l1: str, genre_l2: str) -> str:
    """真正要写进提示词的题材名：L1 是分组标签（`L2 主题`/空）时用 L2。"""
    l1 = (genre_l1 or "").strip()
    l2 = (genre_l2 or "").strip()
    if l1 in ("", L2_GROUP_LABEL):
        return l2 or l1
    return l2 or l1


def genre_major_of(genre_l1: str, genre_l2: str) -> str:
    """把格子题材撞到题材库一级题材；撞不到返回空串（交给模型自选，不硬塞）。"""
    name = genre_name_of(genre_l1, genre_l2)
    for major in NOVEL_GENRES:
        if major in name:
            return major
    return ""


def _num(value: Any) -> float | None:
    """宽松取数：bool/None/非数字一律 None（缺数据必须是 null，不许补 0）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _median(values: Iterable[float]) -> float | None:
    vals = [v for v in values if v is not None]
    if len(vals) < MIN_CELLS_FOR_MEDIAN:
        return None
    return float(statistics.median(vals))


def _fmt(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "null"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def form_medians(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """同 form 内三条信号的中位数 + 参与格子数（不跨 form 混比）。"""
    participants: list[dict[str, Any]] = []
    for cell in cells:
        # `未归类` 是 taxonomy 没对齐的残余桶（常把整形态的散条目堆成一格，
        # new_faces/turnover 是离群值），参与中位数会把阈值抬到失真——不参照。
        if str(cell.get("genre_l1") or "") == UNCLASSIFIED_LABEL:
            continue
        metrics = cell.get("metrics") or {}
        samples = _num(metrics.get("samples"))
        if samples is None or samples < MIN_SAMPLES_IN_MEDIAN:
            continue
        participants.append(metrics)
    return {
        "participants": len(participants),
        "samples": _median(_num(m.get("samples")) for m in participants),
        "new_faces": _median(_num(m.get("new_faces")) for m in participants),
        "turnover_top_n": _median(_num(m.get("turnover_top_n")) for m in participants),
    }


def evaluate_cell(
    cell: dict[str, Any], medians: dict[str, Any],
) -> dict[str, Any]:
    """单格三信号校验。返回 {ok, reason, checks, signals}。"""
    metrics = cell.get("metrics") or {}
    signals = {
        "samples": metrics.get("samples"),
        "new_faces": metrics.get("new_faces"),
        "turnover_top_n": metrics.get("turnover_top_n"),
        "heat_median": metrics.get("heat_median"),
        "days": metrics.get("days"),
    }
    checks: dict[str, Any] = {
        "watching": None, "new_supply_low": None, "not_red_ocean": None,
    }
    l1 = str(cell.get("genre_l1") or "")
    l2 = str(cell.get("genre_l2") or "")

    # 0. 未归类：没对齐题材 taxonomy，围绕它造选题没有方向性
    if l1 == UNCLASSIFIED_LABEL or l2 == UNCLASSIFIED_LABEL:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": "未归类格子不入选（题材未对齐题库，无法判断该造什么）",
        }

    # 1. 缺数据 → 样本不足，直接排除（不许用 0 或估算替代）
    missing = [
        label for key, label in (
            ("samples", "在榜样本数"), ("new_faces", "新面孔数"),
            ("turnover_top_n", "top20 换手率"),
        ) if _num(signals[key]) is None
    ]
    if missing:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": "样本不足：" + "、".join(missing) + " 不可算（数据天数不够或榜单样本为空）",
        }

    # 2. 同 form 中位数不可得 → 无法判断「新货少 / 红海」，整个 form 排除
    median_new = medians.get("new_faces")
    median_turn = medians.get("turnover_top_n")
    if median_new is None or median_turn is None:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": (
                f"同形态可比格子只有 {medians.get('participants') or 0} 个"
                f"（需 ≥{MIN_CELLS_FOR_MEDIAN} 且样本 ≥{MIN_SAMPLES_IN_MEDIAN}），"
                "中位数不可得，无法比较"
            ),
        }

    samples = float(_num(signals["samples"]))  # type: ignore[arg-type]
    new_faces = float(_num(signals["new_faces"]))  # type: ignore[arg-type]
    turnover = float(_num(signals["turnover_top_n"]))  # type: ignore[arg-type]
    heat = _num(signals["heat_median"])

    # 3. 有人在看
    watching = samples >= MIN_SAMPLES_FOR_OBSERVATION or (heat is not None and heat > 0)
    checks["watching"] = watching
    if not watching:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": (
                f"样本不足：在榜仅 {_fmt(samples)} 条（<{MIN_SAMPLES_FOR_OBSERVATION}）"
                "且热度中位数缺失，判断不了「有人在看」"
            ),
        }

    # 4. 新货少
    new_low = new_faces < median_new
    checks["new_supply_low"] = new_low
    if not new_low:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": (
                f"新货不少：新面孔 {_fmt(new_faces)} 不低于同形态中位数 {_fmt(median_new)}"
            ),
        }

    # 5. 不是红海（字面口径：高换手 + 新货少 = 老货轮换，仍算缺口，不单独否决）
    not_red = turnover <= median_turn or (turnover > median_turn and new_low)
    checks["not_red_ocean"] = not_red
    if not not_red:
        return {
            "ok": False, "signals": signals, "checks": checks,
            "reason": (
                f"红海：top20 换手率 {_fmt(turnover)} 高于同形态中位数 {_fmt(median_turn)}"
            ),
        }

    if samples >= MIN_SAMPLES_FOR_OBSERVATION:
        watch_txt = f"在榜样本 {_fmt(samples)} ≥ {MIN_SAMPLES_FOR_OBSERVATION}"
    else:
        watch_txt = (
            f"在榜样本仅 {_fmt(samples)}（<{MIN_SAMPLES_FOR_OBSERVATION}），"
            f"但热度中位 {_fmt(heat)} 非空 → 有人在看"
        )
    if turnover <= median_turn:
        red_txt = f"top20 换手率 {_fmt(turnover)} ≤ 同形态中位 {_fmt(median_turn)}，不是红海"
    else:
        red_txt = (
            f"换手率 {_fmt(turnover)} 虽高于中位 {_fmt(median_turn)}，"
            "但新货也少，判老货轮换仍算缺口"
        )
    reason = (
        f"{watch_txt}；新面孔 {_fmt(new_faces)} < 同形态中位 {_fmt(median_new)}（新货少）；"
        f"{red_txt}"
    )
    return {"ok": True, "signals": signals, "checks": checks, "reason": reason}


def refutation_lines(signals: dict[str, Any], medians: dict[str, Any]) -> list[str]:
    """按该格**实际数值**生成反证条件（不同数值 → 不同句子）。"""
    samples = _num(signals.get("samples")) or 0.0
    new_faces = _num(signals.get("new_faces")) or 0.0
    turnover = _num(signals.get("turnover_top_n")) or 0.0
    median_new = medians.get("new_faces")
    median_turn = medians.get("turnover_top_n")

    if median_new is not None:
        new_gate = max(int(new_faces) + 1, int(math.ceil(median_new)))
    else:
        new_gate = int(new_faces) + 1
    turn_ref = _fmt(median_turn) if median_turn is not None else "同形态中位数"
    return [
        f"若该格新面孔数升到 ≥{new_gate}（当前 {_fmt(new_faces)}，同形态中位 {_fmt(median_new)}），"
        "说明新货已跟进补齐，不再选它",
        f"若 top20 换手率连续 3 天高于同形态中位数 {turn_ref}"
        f"（当前 {_fmt(turnover)}），说明该格转为存量争夺的红海，退出候选",
        f"若该格在榜样本数降到 <{MIN_SAMPLES_FOR_OBSERVATION}（当前 {_fmt(samples)}），"
        "需求信号不足，退回观察不再生成",
    ]


def select_from_map(
    data: dict[str, Any], *, limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """纯选择：输入 `build_demand_map()` 结果，输出候选空槽（可单测，无 IO）。"""
    limit = max(1, min(MAX_LIMIT, int(limit or DEFAULT_LIMIT)))
    window = data.get("window") or {}
    sufficiency = data.get("sufficiency") or {}
    forms = list(data.get("forms") or [])

    candidates: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    forms_summary: list[dict[str, Any]] = []

    for spec in forms:
        form = str(spec.get("form") or "")
        cells = list(spec.get("cells") or [])
        medians = form_medians(cells)
        forms_summary.append({
            "form": form,
            "form_label": spec.get("label") or "",
            "cells": len(cells),
            "median_participants": medians["participants"],
            "samples_median": medians["samples"],
            "new_faces_median": medians["new_faces"],
            "turnover_median": medians["turnover_top_n"],
        })
        for cell in cells:
            verdict = evaluate_cell(cell, medians)
            base = {
                "form": form,
                "genre_l1": cell.get("genre_l1") or "",
                "genre_l2": cell.get("genre_l2") or "",
                "genre_name": genre_name_of(
                    str(cell.get("genre_l1") or ""), str(cell.get("genre_l2") or ""),
                ),
                "signals": verdict["signals"],
            }
            if not verdict["ok"]:
                excluded.append({**base, "reason": verdict["reason"]})
                continue
            candidates.append({
                **base,
                "cell_id": cell_id_of(form, base["genre_l1"], base["genre_l2"]),
                "form_label": spec.get("label") or "",
                "genre_major": genre_major_of(base["genre_l1"], base["genre_l2"]),
                "form_median": {
                    "samples": medians["samples"],
                    "new_faces": medians["new_faces"],
                    "turnover_top_n": medians["turnover_top_n"],
                    "participants": medians["participants"],
                },
                "reason": verdict["reason"],
                "refutation": refutation_lines(verdict["signals"], medians),
                "quality": cell.get("quality") or {},
            })

    form_rank = {form: i for i, form in enumerate(FORM_ORDER)}
    candidates.sort(key=lambda c: (
        form_rank.get(c["form"], len(FORM_ORDER)),
        -(_num(c["signals"].get("samples")) or 0.0),
        float(_num(c["signals"].get("new_faces")) or 0.0),
        float(_num(c["signals"].get("turnover_top_n")) or 0.0),
        c["genre_l1"], c["genre_l2"],
    ))
    picked = candidates[:limit]

    fallback_reason: str | None = None
    if not picked:
        if not forms:
            fallback_reason = "需求地图没有可用形态数据（采集窗口内没有榜单快照）"
        elif all(
            (s.get("cells") or 0) == 0 or (s.get("median_participants") or 0) < MIN_CELLS_FOR_MEDIAN
            for s in forms_summary
        ):
            fallback_reason = (
                f"所有形态的格子都不可算（需同形态 ≥{MIN_CELLS_FOR_MEDIAN} 个样本 ≥"
                f"{MIN_SAMPLES_IN_MEDIAN} 的格子算中位数），本次无候选空槽"
            )
        else:
            fallback_reason = "三信号没有同时成立的格子（有人在看 / 新货少 / 不是红海）"

    return {
        "generated_at": data.get("generated_at") or _now().isoformat(),
        "days": window.get("days") or TARGET_DAYS,
        "window": window,
        "ready": bool(sufficiency.get("ready")),
        "days_available": sufficiency.get("days_available"),
        "limit": limit,
        "candidates": picked,
        "excluded": excluded,
        "forms_summary": forms_summary,
        "fallback_reason": fallback_reason,
    }


async def select_target_cells(
    *, days: int = TARGET_DAYS, limit: int = DEFAULT_LIMIT,
    session: Any = None, builder: Any = None,
) -> dict[str, Any]:
    """读需求地图 → 选候选空槽。返回结构**不含任何榜单条目**（无 title/url/items）。"""
    days = max(1, min(MAX_DAYS, int(days or TARGET_DAYS)))
    build = builder or build_demand_map
    if session is not None:
        data = await build(session, days=days)
    else:
        from ...db.session import get_session_factory

        async with get_session_factory()() as s:
            data = await build(s, days=days)
    result = select_from_map(data, limit=limit)
    logger.info(
        "[inspiration] 选格 days=%s 候选 %d / 排除 %d（fallback=%s）",
        days, len(result["candidates"]), len(result["excluded"]),
        result["fallback_reason"] or "-",
    )
    return result


# ---------------------------------------------------------------------------
# 目标格 → 生成侧（鸭子类型兼容 distill / _persist_items）
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class TargetCell:
    """候选空槽的生成侧视图：字段与 `DemandCell` 同名，另外带格子信号。"""

    cell_id: str
    form: str
    form_label: str
    genre_l1: str
    genre_l2: str
    genre_name: str
    genre_major: str = ""
    audience: str = ""
    #: 生成路径不引用任何榜单条目 → 证据列表恒为空（_persist_items 因此不写来源行）
    signals: tuple[Any, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)
    form_median: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    refutation: list[str] = field(default_factory=list)
    quality: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_candidate(cls, cand: dict[str, Any]) -> "TargetCell":
        return cls(
            cell_id=cand["cell_id"],
            form=cand["form"],
            form_label=cand.get("form_label") or "",
            genre_l1=cand.get("genre_l1") or "",
            genre_l2=cand.get("genre_l2") or "",
            genre_name=cand.get("genre_name") or "",
            genre_major=cand.get("genre_major") or "",
            metrics=dict(cand.get("signals") or {}),
            form_median=dict(cand.get("form_median") or {}),
            reason=cand.get("reason") or "",
            refutation=list(cand.get("refutation") or []),
            quality=dict(cand.get("quality") or {}),
        )

    def to_view(self) -> dict[str, Any]:
        """生成侧白名单视图（无标题/摘录/链接；count 等画像字段恒 0，属正常）。"""
        return {
            "id": self.cell_id,
            # DemandCell 同构键：本路径不读榜单条目，聚合量置 0/空（不是缺数据）
            "genre_major": self.genre_major,
            "tags": [],
            "audience": self.audience,
            "audience_channel": "",
            "story_engine": "",
            "count": 0,
            "source_count": 0,
            "avg_heat_percentile": 0,
            "new_ratio": 0,
            "votes_sum": 0,
            "queries": [],
            "newness_mix": {},
            # 目标格新增键
            "form": self.form,
            "form_label": self.form_label,
            "genre_l1": self.genre_l1,
            "genre_l2": self.genre_l2,
            "genre_name": self.genre_name,
            "demand_signals": self.metrics,
            "form_median": self.form_median,
            "quality_note": (self.quality or {}).get("note") or "",
            "refutation": self.refutation,
        }

    def to_json(self) -> dict[str, Any]:
        """落 run 记录用（同样不含榜单条目）。"""
        return {
            "cell_id": self.cell_id,
            "form": self.form,
            "form_label": self.form_label,
            "genre_l1": self.genre_l1,
            "genre_l2": self.genre_l2,
            "genre_name": self.genre_name,
            "signals": self.metrics,
            "form_median": self.form_median,
            "reason": self.reason,
            "refutation": self.refutation,
        }


FORM_TYPE_HINT = {
    "manju": "drama",
    "short_drama": "drama",
    "novel": "novel",
}


def render_target_block(cell: TargetCell) -> str:
    """目标格段落（写进提炼 prompt；只含格子信号，不含任何作品信息）。"""
    metrics = cell.metrics
    median = cell.form_median
    quality_note = (cell.quality or {}).get("note") or ""
    refute = "\n".join(f"   - {line}" for line in cell.refutation)
    rec = FORM_TYPE_HINT.get(cell.form) or ""
    return (
        "## 本轮目标需求格（唯一选题依据）\n"
        f"- 形态：{cell.form_label}（{cell.form}）\n"
        f"- 题材：{cell.genre_name}"
        + (f"（一级分组：{cell.genre_l1}；二级主题：{cell.genre_l2}）"
           if cell.genre_l2 and cell.genre_l1 else "")
        + "\n"
        f"- 三信号（近 7 天，同形态对比）：\n"
        f"  - 有人在看：在榜样本 {_fmt(_num(metrics.get('samples')))} 条"
        f"（同形态中位 {_fmt(_num(median.get('samples')))}），"
        f"热度中位 {_fmt(_num(metrics.get('heat_median')))}；\n"
        f"  - 新货少：新面孔 {_fmt(_num(metrics.get('new_faces')))} 个"
        f" < 同形态中位 {_fmt(_num(median.get('new_faces')))}；\n"
        f"  - 不是红海：top20 换手率 {_fmt(_num(metrics.get('turnover_top_n')))}"
        f" ≤ 同形态中位 {_fmt(_num(median.get('turnover_top_n')))}；\n"
        f"  - 该格数据覆盖 {_fmt(_num(metrics.get('days')))} 天"
        + (f"；数据口径：{quality_note}" if quality_note else "")
        + "\n"
        f"- 为什么选它：{cell.reason}\n"
        f"- 反证条件（产品口径，后续据此退出候选）：\n{refute}\n"
        "硬性要求（覆盖上文通用要求中与之冲突的部分）：\n"
        f"1. 必须围绕「{cell.form_label} × {cell.genre_name}」这个需求空槽创造**原创**前提；\n"
        "2. **不得提及、复述、影射任何已有作品**（书名、剧名、角色名、作者名、平台榜单条目都不许出现），"
        "也不得写「类似某作品」这类比较；\n"
        "3. 该路径**不读取任何榜单条目**，上文画像里 count/source_count/avg_heat_percentile/"
        "votes_sum 显示 0 属正常，不代表格子没有需求——需求只看本节三信号；\n"
        "4. 三信号只是市场背景，不是内容素材：换手率/新面孔数/中位数这些词**不得**写进作品设定、"
        "剧情或台词；\n"
        + (f"5. recommended_type 必须与形态一致：{cell.form_label} → \"{rec}\"；\n" if rec else "")
        + "6. genre_major / genre_minor 仍必须落在题材库内，选最贴近该格子语义的合法项，"
        "并在 inference_notes 里说明与该格子的对应关系；\n"
        "7. inference_notes 必须引用本节的形态、题材与三信号数值作为推断线索。"
    )

"""W302：需求地图统计（只读聚合，不新增表、不改 schema）。

口径写死在这里，页面（前端按同一契约开发）只负责展示：

1. 缺数据一律 ``null``，绝不填 0 或估算。``quality.note`` 说明原因。
2. ``turnover_top_n`` = 相邻两日「榜单前 N 名」集合的对称差 / 2N。
   这里「前 N 名」按**源**分别取（同一格子里多个源时先各算一条，再取算术平均），
   不允许把不同源的条目混在一起重新排名次（``mvp.md`` §3.2 的约束）。
3. ``new_faces`` = 今日 topN 中，在该源该格子的历史（最多近 7 个有数据日）里从未出现的条目数。
   历史不足 2 天 → ``null``；历史 2–6 天时按实际天数缩窗，并在 note 里写明。
4. ``rank_churn`` = 两日都在 topN 的条目，平均绝对名次变动（按源算再平均）；无共同条目 → null。
5. ``heat_median`` = 该格子最新有数据日、去重后条目热度的中位数。热度口径按源不同
   （爱奇艺实时热度 / 红果 heat / 起点 votes），同一格子混合多源时仅作参考，note 会标注。

题材归类只认 ``app/resources/taxonomy-map.csv``（字典 v0.1：番茄 / 红果 / 爱奇艺 三源）。
CSV 里 L1（番茄主分类 + 8 个 bridge）与 L2（番茄主题）是两个正交维度，源词只映射到其中
一个层级；因此：
  - 命中 L1 → 格子 ``genre_l1`` = 规范节点名，``genre_l2`` = ""；
  - 命中 L2 → 格子 ``genre_l1`` = "L2 主题"（分组标签，不是题材），``genre_l2`` = 规范节点名；
  - 映射不上 → ``genre_l1`` = "未归类"，``genre_l2`` = ""。
不硬造 L2 的父级 L1（字典没有父子关系）。

起点（qidian_*）分类不在 v0.1 字典的三源范围（``taxonomy.md`` §3.5 明确「新增源只加行」），
所以小说形态今天全部落「未归类」；这是字典覆盖缺口，不是数据缺失，报告里单独说明。

数据来源只读 ``inspiration_snapshots``，一次查询取回窗口内全部行后在内存聚合，无 N+1。
"""
from __future__ import annotations

import csv
import json
import logging
import math
import statistics
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..core.config import settings
from ..db.models import InspirationSnapshot
from .inspiration.constants import resolve_timezone

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 契约常量（前端按这份契约开发，改这里之前先改契约）
# ---------------------------------------------------------------------------
TOP_N = 20
DAYS_REQUIRED_FOR_TURNOVER = 2
NEW_FACES_LOOKBACK_DAYS = 7
DEFAULT_DAYS = 7
MAX_DAYS = 30

L2_GROUP_LABEL = "L2 主题"
UNCLASSIFIED_LABEL = "未归类"

UNAVAILABLE_ITEMS: tuple[dict[str, str], ...] = (
    {
        "key": "supply_total",
        "label": "在架总量",
        "reason": "平台 800 条硬封顶，全站在架量不可得",
    },
    {"key": "gap", "label": "供给缺口", "reason": "缺分母"},
    {"key": "vacancy_days", "label": "空置时长", "reason": "缺分母"},
    {"key": "revenue_share", "label": "平台分账", "reason": "无公开数据"},
)

LEGEND = {
    "turnover_top_n": "榜单前 N 名每日换手比例（近似）",
    "new_faces": "当日新进入榜单前 N 名且此前未出现的条目数（近似）",
}


@dataclass(frozen=True)
class FormSpec:
    form: str
    label: str
    sources: tuple[str, ...]


# 形态 → 榜单源。baidu_hot 不是内容榜单、hongguo_sitemap_new 没有名次与题材，均不参与。
FORMS: tuple[FormSpec, ...] = (
    FormSpec("manju", "漫剧", ("iqiyi_anime",)),
    FormSpec("short_drama", "短剧", ("iqiyi_short", "hongguo_hot_ai")),
    FormSpec("novel", "小说", ("qidian_yuepiao", "qidian_newbook", "qidian_category:catid21")),
)

USED_SOURCES: tuple[str, ...] = tuple(s for f in FORMS for s in f.sources)


# ---------------------------------------------------------------------------
# 题材字典（CSV，按 mtime 失效的内存缓存）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MapNode:
    name: str
    level: str  # "L1" | "L2"
    mapping_type: str  # exact | coarse
    source_name: str
    note: str


@dataclass(frozen=True)
class Taxonomy:
    iqiyi: dict[str, MapNode]
    hongguo: dict[str, MapNode]


_TAXONOMY_PATH = Path(__file__).resolve().parent.parent / "resources" / "taxonomy-map.csv"
_taxonomy_lock = threading.Lock()
_taxonomy_cache: tuple[int, int, Taxonomy] | None = None
_taxonomy_warned_mtime: int | None = None


def _parse_taxonomy(path: Path) -> Taxonomy:
    iqiyi: dict[str, MapNode] = {}
    hongguo: dict[str, MapNode] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        required = {"canonical_id", "canonical_name", "level", "source", "source_key"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(f"taxonomy-map.csv 列不完整: {reader.fieldnames}")
        for row in reader:
            canonical_id = (row.get("canonical_id") or "").strip()
            if not canonical_id or canonical_id == "UNMAPPED":
                continue
            level = (row.get("level") or "").strip()
            if level not in ("L1", "L2"):
                continue
            node = MapNode(
                name=(row.get("canonical_name") or "").strip(),
                level=level,
                mapping_type=(row.get("mapping_type") or "").strip() or "coarse",
                source_name=(row.get("source_name") or "").strip(),
                note=(row.get("note") or "").strip(),
            )
            if not node.name:
                continue
            source = (row.get("source") or "").strip()
            source_key = (row.get("source_key") or "").strip()
            if source == "iqiyi" and source_key:
                iqiyi.setdefault(source_key, node)
            elif source == "hongguo" and source_key:
                hongguo.setdefault(source_key, node)
    return Taxonomy(iqiyi=iqiyi, hongguo=hongguo)


def load_taxonomy(path: Path | None = None) -> Taxonomy:
    """读取题材字典；解析失败降级为空字典（全部进未归类），不抛 500。"""
    global _taxonomy_cache, _taxonomy_warned_mtime
    path = path or _TAXONOMY_PATH
    with _taxonomy_lock:
        try:
            stat = path.stat()
        except OSError as exc:
            logger.warning("[demand_map] 题材字典不可读（%s），全部按未归类处理", exc)
            return Taxonomy(iqiyi={}, hongguo={})
        mtime_ns, size = stat.st_mtime_ns, stat.st_size
        if _taxonomy_cache and _taxonomy_cache[0] == mtime_ns and _taxonomy_cache[1] == size:
            return _taxonomy_cache[2]
        try:
            parsed = _parse_taxonomy(path)
        except Exception as exc:  # noqa: BLE001 - 字典坏掉不能拖垮接口
            if _taxonomy_warned_mtime != mtime_ns:
                logger.warning(
                    "[demand_map] 题材字典解析失败（%s），本次全部按未归类处理", exc
                )
                _taxonomy_warned_mtime = mtime_ns
            parsed = Taxonomy(iqiyi={}, hongguo={})
        _taxonomy_cache = (mtime_ns, size, parsed)
        return parsed


def _reset_taxonomy_cache() -> None:
    """测试用：清空缓存，避免 monkeypatch 路径后读到旧数据。"""
    global _taxonomy_cache, _taxonomy_warned_mtime
    with _taxonomy_lock:
        _taxonomy_cache = None
        _taxonomy_warned_mtime = None


# ---------------------------------------------------------------------------
# 归类
# ---------------------------------------------------------------------------
def _iqiyi_words(fields: dict[str, Any]) -> list[str]:
    words: list[str] = []
    board_filter = fields.get("board_filter")
    if isinstance(board_filter, str) and board_filter.strip():
        words.append(board_filter.strip())
    tags = fields.get("genre_tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str) and tag.strip():
                words.append(tag.strip())
    list_name = fields.get("list_name")
    if isinstance(list_name, str) and list_name.strip():
        word = list_name.strip()
        if word.endswith("榜"):
            word = word[:-1]
        if word:
            words.append(word)
    # 去重但保留顺序
    seen: set[str] = set()
    out: list[str] = []
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _pick_node(candidates: Sequence[MapNode]) -> MapNode | None:
    if not candidates:
        return None
    # exact 优先；同优先级按出现顺序（board_filter > genre_tags > list_name）。
    return min(candidates, key=lambda n: (0 if n.mapping_type == "exact" else 1, candidates.index(n)))


def classify(source_key: str, fields: dict[str, Any], taxonomy: Taxonomy) -> MapNode | None:
    """把一条榜单记录归到字典节点；对不上返回 None（= 未归类）。"""
    if source_key in ("iqiyi_anime", "iqiyi_short"):
        namespace = "anime" if source_key == "iqiyi_anime" else "short"
        candidates: list[MapNode] = []
        for word in _iqiyi_words(fields):
            node = taxonomy.iqiyi.get(f"{namespace}/{word}")
            if node is not None:
                candidates.append(node)
        return _pick_node(candidates)
    if source_key == "hongguo_hot_ai":
        genre = fields.get("genre")
        if not isinstance(genre, str) or not genre.strip():
            category = fields.get("category")
            if isinstance(category, str) and category.strip():
                genre = category.strip().split("·")[0]
        if isinstance(genre, str) and genre.strip():
            return taxonomy.hongguo.get(f"ai-drama/{genre.strip()}")
        return None
    # 起点等其它源：v0.1 字典没有该源分类，不猜（taxonomy.md §3.5）。
    return None


def _cell_of(node: MapNode | None) -> tuple[str, str]:
    if node is None:
        return UNCLASSIFIED_LABEL, ""
    if node.level == "L1":
        return node.name, ""
    return L2_GROUP_LABEL, node.name


# ---------------------------------------------------------------------------
# 数值提取
# ---------------------------------------------------------------------------
def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def item_heat(fields: dict[str, Any]) -> float | None:
    """单条记录的热度：heat > 实时热度 > votes；其它指标（飙升幅度等）不算热度。"""
    direct = _as_number(fields.get("heat"))
    if direct is not None:
        return direct
    if (fields.get("metric_name") or "") == "实时热度":
        heat = _as_number(fields.get("metric_value"))
        if heat is not None:
            return heat
    boards = fields.get("boards")
    if isinstance(boards, list):
        values = []
        for board in boards:
            if isinstance(board, dict) and board.get("metric_name") == "实时热度":
                value = _as_number(board.get("metric_value"))
                if value is not None:
                    values.append(value)
        if values:
            return max(values)
    votes = _as_number(fields.get("votes"))
    if votes is not None:
        return votes
    return None


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------
@dataclass
class _Row:
    source_key: str
    day: date
    item_key: str
    rank: int | None
    heat: float | None
    title: str
    url: str
    node: MapNode | None
    l1: str
    l2: str


PLATFORM_LABELS: dict[str, str] = {
    "iqiyi_anime": "爱奇艺",
    "iqiyi_short": "爱奇艺",
    "hongguo_hot_ai": "红果",
    "qidian_yuepiao": "起点读书",
    "qidian_newbook": "起点读书",
    "qidian_category:catid21": "起点读书",
}


def _cell_items(cell_rows: Sequence[_Row], limit: int = TOP_N) -> list[dict[str, Any]]:
    """每个格子最多 20 条真实条目（最新有数据日、按排名升序），没有就是空数组。

    只做只读展示：title 真实作品名，不进入任何生成提示词。
    """
    dates = sorted({row.day for row in cell_rows})
    if not dates:
        return []
    latest = dates[-1]
    best: dict[str, _Row] = {}
    for row in cell_rows:
        if row.day != latest or row.rank is None or not row.title:
            continue
        key = row.url.strip() or row.item_key
        current = best.get(key)
        if current is None or row.rank < (current.rank or 10**9):
            best[key] = row
    ranked = sorted(best.values(), key=lambda r: (r.rank or 10**9, r.item_key))
    return [
        {
            "title": row.title,
            "platform": PLATFORM_LABELS.get(row.source_key, row.source_key),
            "url": row.url,
            "rank": row.rank,
            "heat": row.heat,
            "date": row.day.isoformat(),
        }
        for row in ranked[:limit]
    ]


def _median(values: Iterable[float]) -> float | None:
    values = list(values)
    if not values:
        return None
    result = statistics.median(values)
    return int(result) if float(result).is_integer() else round(result, 1)


def _top_keys(rows: Sequence[_Row], day: date, n: int = TOP_N) -> set[str]:
    keys = {
        row.item_key for row in rows
        if row.day == day and row.rank is not None and row.rank <= n
    }
    return keys


def _cell_metrics(
    cell_rows: Sequence[_Row],
    form: FormSpec,
    source_days: dict[str, set[date]],
    days_available: int,
) -> dict[str, Any]:
    dates = sorted({row.day for row in cell_rows})
    latest = dates[-1] if dates else None
    samples = len({row.item_key for row in cell_rows})
    heat_median = None
    heat_sources: set[str] = set()
    if latest is not None:
        for row in cell_rows:
            if row.day == latest and row.heat is not None:
                heat_sources.add(row.source_key)
        heat_values = [row.heat for row in cell_rows if row.day == latest and row.heat is not None]
        heat_median = _median(heat_values)

    # ---- 每个源一条换手率曲线，再取均值（不跨源重新排名） ----
    turnovers: list[float] = []
    churns: list[float] = []
    new_faces = 0
    new_faces_used = False
    new_faces_lookbacks: list[int] = []
    source_has_pair = False

    for source in form.sources:
        days = sorted(source_days.get(source, set()))
        if len(days) < 2:
            continue
        source_has_pair = True
        prev_day, cur_day = days[-2], days[-1]
        src_rows = [row for row in cell_rows if row.source_key == source]
        prev_top = _top_keys(src_rows, prev_day)
        cur_top = _top_keys(src_rows, cur_day)
        # 该源在格子里两天都没有进入 topN → 没有可比的榜单面，不参与均值。
        if not prev_top and not cur_top:
            continue

        turnovers.append(len(prev_top ^ cur_top) / float(2 * TOP_N))

        common = prev_top & cur_top
        if common:
            ranks_prev = {row.item_key: row.rank for row in src_rows if row.day == prev_day}
            ranks_cur = {row.item_key: row.rank for row in src_rows if row.day == cur_day}
            deltas = [
                abs((ranks_cur[key] or 0) - (ranks_prev[key] or 0))
                for key in common
                if ranks_prev.get(key) is not None and ranks_cur.get(key) is not None
            ]
            if deltas:
                churns.append(sum(deltas) / len(deltas))

        if cur_top:
            lookback = min(NEW_FACES_LOOKBACK_DAYS, len(days) - 1)
            prior_days = days[:-1][-lookback:]
            history = {row.item_key for row in src_rows if row.day in prior_days}
            new_faces += len(cur_top - history)
            new_faces_used = True
            new_faces_lookbacks.append(lookback)

    turnover = round(sum(turnovers) / len(turnovers), 4) if turnovers else None
    churn = round(sum(churns) / len(churns), 2) if churns else None
    new_value: int | None = new_faces if new_faces_used and days_available >= 2 else None

    lookback_note = None
    if new_faces_used:
        lookbacks = sorted(set(new_faces_lookbacks))
        if lookbacks and lookbacks[-1] < NEW_FACES_LOOKBACK_DAYS:
            lookback_note = (
                f"新面孔按 {lookbacks[-1]} 日窗口计算（历史不足 7 天）"
            )

    metrics = {
        "top_n": TOP_N,
        "turnover_top_n": turnover if days_available >= DAYS_REQUIRED_FOR_TURNOVER else None,
        "new_faces": new_value,
        "heat_median": heat_median,
        "rank_churn": churn if days_available >= DAYS_REQUIRED_FOR_TURNOVER else None,
        "samples": samples,
        "days": len(dates),
    }

    notes: list[str] = []
    if days_available < DAYS_REQUIRED_FOR_TURNOVER:
        notes.append("仅 1 天样本，换手率/新面孔不可算")
    elif not source_has_pair:
        notes.append("窗口内没有同一来源的相邻两天，换手率/新面孔不可算")
    else:
        if turnover is None:
            notes.append("窗口内该题材没有进入 topN 的条目，换手率不可算")
        if new_value is None:
            notes.append("窗口内没有可比较的 topN 数据，新面孔不可算")
        if turnover is not None and churn is None:
            notes.append("两日无共同 topN 条目，名次变动不可算")
        if lookback_note:
            notes.append(lookback_note)

    unmapped = sum(1 for row in cell_rows if row.node is None)
    if unmapped == len(cell_rows):
        notes.append("分类未对齐 taxonomy（未归类）")
    elif unmapped:
        notes.append("部分条目未对齐 taxonomy")
    coarse = sum(
        1 for row in cell_rows
        if row.node is not None and row.node.mapping_type != "exact"
    )
    if coarse:
        notes.append("部分题材为 coarse 映射，粒度较粗")
    l1, l2 = cell_rows[0].l1, cell_rows[0].l2
    if l2 and l1 == L2_GROUP_LABEL:
        notes.append("L2 主题分格（字典未定义 L1 父级）")
    if len(heat_sources) > 1:
        notes.append("热度口径跨源不可比，中位数仅参考")

    approx = (
        days_available < DAYS_REQUIRED_FOR_TURNOVER
        or coarse > 0
    )
    quality = {
        "approx": approx,
        "note": "；".join(notes) if notes else None,
    }
    return {"metrics": metrics, "quality": quality}


def _build_cells(
    form: FormSpec,
    rows: Sequence[_Row],
    source_days: dict[str, set[date]],
    days_available: int,
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[_Row]] = {}
    for row in rows:
        groups.setdefault((row.l1, row.l2), []).append(row)

    cells: list[dict[str, Any]] = []
    for (l1, l2), cell_rows in groups.items():
        built = _cell_metrics(cell_rows, form, source_days, days_available)
        items = _cell_items(cell_rows)
        cells.append({
            "genre_l1": l1,
            "genre_l2": l2,
            **built,
            "items": items,
            # 兼容当前前端已实现的扩展点读取；以 items 为准，前端切到 items 后
            # 这个别名可以删掉（数据完全相同，不额外编造）。
            "entries": items,
        })
    # 「未归类」永远放最后，其余按样本量降序；同组内按 L2 名稳定排序。
    cells.sort(key=lambda c: (
        1 if c["genre_l1"] == UNCLASSIFIED_LABEL else 0,
        -(c["metrics"]["samples"] or 0),
        c["genre_l1"],
        c["genre_l2"],
    ))
    return cells


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
async def build_demand_map(session, days: int = DEFAULT_DAYS) -> dict[str, Any]:
    tz: ZoneInfo = resolve_timezone(settings.INSPIRATION_TIMEZONE)
    today = datetime.now(tz).date()
    days = max(1, min(MAX_DAYS, int(days)))
    date_to = today
    date_from = today - timedelta(days=days - 1)

    result = await session.execute(
        select(
            InspirationSnapshot.source_key,
            InspirationSnapshot.snapshot_date,
            InspirationSnapshot.item_key,
            InspirationSnapshot.rank_pos,
            InspirationSnapshot.fields_json,
        ).where(
            InspirationSnapshot.source_key.in_(USED_SOURCES),
            InspirationSnapshot.snapshot_date >= date_from,
            InspirationSnapshot.snapshot_date <= date_to,
        )
    )
    raw_rows = result.all()

    taxonomy = load_taxonomy()
    source_days: dict[str, set[date]] = {}
    by_form: dict[str, list[_Row]] = {form.form: [] for form in FORMS}
    source_to_form = {source: form for form in FORMS for source in form.sources}
    for raw in raw_rows:
        source_key = raw[0]
        day = raw[1]
        item_key = raw[2]
        rank = raw[3]
        try:
            fields = json.loads(raw[4] or "{}")
        except (TypeError, ValueError):
            logger.warning(
                "[demand_map] 跳过 fields_json 解析失败的快照: %s/%s item=%s type=%s",
                source_key, day, item_key, type(raw[4]).__name__,
            )
            continue
        if not isinstance(fields, dict):
            fields = {}
        form = source_to_form.get(source_key)
        if form is None:
            continue
        source_days.setdefault(source_key, set()).add(day)
        node = classify(source_key, fields, taxonomy)
        l1, l2 = _cell_of(node)
        title = fields.get("title")
        url = fields.get("url")
        by_form[form.form].append(
            _Row(
                source_key=source_key,
                day=day,
                item_key=item_key,
                rank=rank if isinstance(rank, int) else None,
                heat=item_heat(fields),
                title=title.strip() if isinstance(title, str) else "",
                url=url.strip() if isinstance(url, str) else "",
                node=node,
                l1=l1,
                l2=l2,
            )
        )

    days_available = len({day for days in source_days.values() for day in days})

    forms: list[dict[str, Any]] = []
    if source_days:
        for form in FORMS:
            forms.append({
                "form": form.form,
                "label": form.label,
                "sources": list(form.sources),
                "cells": _build_cells(
                    form, by_form[form.form], source_days, days_available
                ),
            })

    return {
        "generated_at": datetime.now(tz).isoformat(timespec="seconds"),
        "window": {
            "days": days,
            "from": date_from.isoformat(),
            "to": date_to.isoformat(),
        },
        "sufficiency": {
            "days_available": days_available,
            "days_required_for_turnover": DAYS_REQUIRED_FOR_TURNOVER,
            "ready": days_available >= DAYS_REQUIRED_FOR_TURNOVER,
        },
        "forms": forms,
        "unavailable": list(UNAVAILABLE_ITEMS),
        "legend": dict(LEGEND),
    }

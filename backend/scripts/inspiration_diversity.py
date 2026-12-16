#!/usr/bin/env python3
"""W248 灵感多样性基线/验收指标（只读，不启应用、不连 LLM）。

用法：
    python scripts/inspiration_diversity.py --db /root/.novel-tts/data/app.db
    python scripts/inspiration_diversity.py --db ... --days 7 --as-of 2026-12-16
    python scripts/inspiration_diversity.py --db ... --json > baseline.json

口径（全部基于 `inspiration_items` / `inspiration_item_sources` / `inspiration_runs`）：

- 源集中度：窗口内条目来源链接按来源计数，top1 占比（目标 ≤40%）。
- 题材覆盖：窗口内可见条目的一级题材去重数 / 24，top1 占比（≥8、≤30%）。
- 7 天重复率：窗口内按时间升序，标题与更早条目 SequenceMatcher ≥0.85 的
  「额外重复条目」占比（目标 ≤10%）。有 `duplicate_of_id` 时同时输出标记率；
  历史库没有该列，标题口径是同一规则的近似。
- 跨天同书名复现：窗口内条目中，标题在更早 30 天出现过（同 0.85 口径）的
  占比（目标 ≤20%）。
- 新条目 30 天未见 cell：窗口 30 天内带 `demand_cell_id` 的条目中，该 cell
  在更早 30 天未出现的占比（目标 100%）；旧库无该列 → null。
- api 矩阵周覆盖：窗口内 `inspiration_runs.query_plan_json` 的
  (channel, genre) 去重组合 / (有矩阵的运行日期数 × 3)（目标 ≥80%）。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

#: 与 profile.TAG/题材口径一致：24 个一级题材
GENRE_MAJORS = (
    "玄幻", "奇幻", "仙侠", "武侠", "都市", "历史", "军事", "游戏",
    "体育", "科幻", "悬疑", "灵异恐怖", "现实", "职场", "校园",
    "现代言情", "古代言情", "幻想言情", "年代种田", "耽美", "百合",
    "N次元", "无限流", "短篇其他",
)
TITLE_RATIO = 0.85
_PUNCT_RE = re.compile(
    r"[\s\-—_|:：,，.。!！?？\"'“”‘’()（）\[\]【】《》<>/\\]+"
)


def norm_title(text: str) -> str:
    return _PUNCT_RE.sub("", text or "").strip().lower()


def ratios(rows: list[dict], earlier: list[str], *, cutoff: datetime) -> int:
    """rows 中标题命中 earlier（≥0.85）的条数。"""
    hit = 0
    for row in rows:
        title = norm_title(row["title"])
        if not title or row["created_at"] >= cutoff:
            continue
        if any(
            difflib.SequenceMatcher(None, title, prev).ratio() >= TITLE_RATIO
            for prev in earlier
        ):
            hit += 1
    return hit


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone())


def _pct(n: int, d: int) -> float | None:
    return round(n / d, 3) if d else None


def compute(db_path: str, *, days: int = 7, as_of: str | None = None) -> dict:
    if not Path(db_path).is_file():
        raise SystemExit(f"数据库不存在：{db_path}")
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    if not _table_exists(conn, "inspiration_items"):
        raise SystemExit("库内没有 inspiration_items 表，确认 --db 指向主库")
    item_cols = _columns(conn, "inspiration_items")
    run_cols = _columns(conn, "inspiration_runs")
    has_dup = "duplicate_of_id" in item_cols
    has_cell = "demand_cell_id" in item_cols
    has_plan = "query_plan_json" in run_cols

    max_created = conn.execute(
        "SELECT MAX(created_at) FROM inspiration_items"
    ).fetchone()[0]
    if as_of:
        end_day = date.fromisoformat(as_of)
    elif max_created:
        end_day = datetime.fromisoformat(max_created).date()
    else:
        end_day = date.today()
    end = datetime.combine(end_day + timedelta(days=1), datetime.min.time())
    start = end - timedelta(days=days)
    prev30 = start - timedelta(days=30)

    def rows_between(lo: datetime, hi: datetime,
                     select: str = "title, genre_major, created_at") -> list[dict]:
        cur = conn.execute(
            f"SELECT {select} FROM inspiration_items "
            "WHERE created_at >= ? AND created_at < ? ORDER BY created_at, id",
            (lo.isoformat(sep=" "), hi.isoformat(sep=" ")),
        )
        return [dict(r) for r in cur.fetchall()]

    win = rows_between(start, end)
    total = len(win)

    # 源集中度 / 各源贡献（按链接与按条目两种口径）
    if _table_exists(conn, "inspiration_item_sources"):
        src_rows = conn.execute(
            "SELECT s.source_id, s.title, i.id AS item_id "
            "FROM inspiration_item_sources s JOIN inspiration_items i ON i.id=s.item_id "
            "WHERE i.created_at >= ? AND i.created_at < ?",
            (start.isoformat(sep=" "), end.isoformat(sep=" ")),
        ).fetchall()
        link_counts = Counter(int(r["source_id"]) for r in src_rows if r["source_id"] is not None)
        item_counts = Counter(
            int(r["source_id"]) for r in src_rows if r["source_id"] is not None
        )
        # 每源条目数（去重 item）
        per_source_items = Counter()
        seen: set[tuple[int, int]] = set()
        for r in src_rows:
            if r["source_id"] is None:
                continue
            key = (int(r["source_id"]), int(r["item_id"]))
            if key not in seen:
                seen.add(key)
                per_source_items[int(r["source_id"])] += 1
        top_link = link_counts.most_common(1)[0] if link_counts else (None, 0)
        total_links = sum(link_counts.values())
    else:
        link_counts = item_counts = per_source_items = Counter()
        top_link = (None, 0)
        total_links = 0

    # 题材覆盖
    genres = Counter(
        str(r.get("genre_major") or "") for r in win if str(r.get("genre_major") or "")
    )
    top_genre = genres.most_common(1)[0] if genres else (None, 0)

    # 7 天重复率：额外重复（同一标题/近似标题在窗口内第二次及以后）
    repeat = 0
    earlier_titles: list[str] = []
    for r in win:
        t = norm_title(r["title"])
        if t and any(
            difflib.SequenceMatcher(None, t, prev).ratio() >= TITLE_RATIO
            for prev in earlier_titles
        ):
            repeat += 1
        if t:
            earlier_titles.append(t)
    flagged = 0
    if has_dup:
        flagged = sum(
            1 for r in rows_between(start, end, "duplicate_of_id")
            if r.get("duplicate_of_id") is not None
        )

    # 跨天同书名复现：更早 30 天出现过的标题
    prior_rows = rows_between(prev30, start)
    prior_titles = [norm_title(r["title"]) for r in prior_rows if norm_title(r["title"])]
    recurrence = 0
    for r in win:
        t = norm_title(r["title"])
        if t and any(
            difflib.SequenceMatcher(None, t, prev).ratio() >= TITLE_RATIO
            for prev in prior_titles
        ):
            recurrence += 1

    # 新条目 30 天未见 cell
    cell_stats = None
    if has_cell:
        rows30 = rows_between(start - timedelta(days=23), end, "demand_cell_id, created_at")
        seen_cells: dict[str, list[datetime]] = {}
        unseen = total_cell = 0
        for r in rows30:
            cell = r.get("demand_cell_id")
            if not cell:
                continue
            c_at = datetime.fromisoformat(r["created_at"])
            if c_at < start:
                seen_cells.setdefault(str(cell), []).append(c_at)
                continue
            total_cell += 1
            prior = seen_cells.get(str(cell), [])
            if not any(prev >= start - timedelta(days=30) for prev in prior):
                unseen += 1
            seen_cells.setdefault(str(cell), []).append(c_at)
        cell_stats = {
            "items_with_cell": total_cell,
            "unseen_cell": unseen,
            "rate": _pct(unseen, total_cell),
        }

    # api 矩阵周覆盖
    matrix_stats = None
    if has_plan:
        runs = conn.execute(
            "SELECT run_date, query_plan_json FROM inspiration_runs "
            "WHERE run_date >= ? AND run_date < ? AND query_plan_json IS NOT NULL "
            "AND query_plan_json != ''",
            (start.date().isoformat(), end.date().isoformat()),
        ).fetchall()
        combos: set[tuple[str, str]] = set()
        run_days: set[str] = set()
        for r in runs:
            try:
                plan = json.loads(r["query_plan_json"] or "{}")
            except ValueError:
                continue
            queries = plan.get("queries") if isinstance(plan, dict) else None
            if not isinstance(queries, list):
                continue
            run_days.add(str(r["run_date"]))
            for q in queries:
                if isinstance(q, dict):
                    combos.add((str(q.get("channel") or ""), str(q.get("genre") or "")))
        expected = len(run_days) * 3
        matrix_stats = {
            "run_days": len(run_days),
            "unique_combos": len(combos),
            "expected": expected,
            "coverage": _pct(len(combos), expected),
            "week_absolute": _pct(len(combos), 21),
        }

    source_contrib = [
        {
            "source_id": sid,
            "links": link_counts.get(sid, 0),
            "items": per_source_items.get(sid, 0),
            "share": _pct(link_counts.get(sid, 0), total_links),
        }
        for sid in sorted(link_counts)
    ]

    return {
        "db": str(Path(db_path).resolve()),
        "window": {"start": start.date().isoformat(), "end": end_day.isoformat(),
                   "days": days},
        "schema": {"duplicate_of_id": has_dup, "demand_cell_id": has_cell,
                   "query_plan_json": has_plan},
        "items": total,
        "source_concentration": {
            "total_links": total_links,
            "top_source_id": top_link[0],
            "top_links": top_link[1],
            "top_share": _pct(top_link[1], total_links),
            "sources": source_contrib,
            "target": 0.4,
        },
        "genre_coverage": {
            "distinct": len(genres),
            "total_known": len([g for g in genres if g in GENRE_MAJORS]),
            "target_distinct": 8,
            "top_genre": top_genre[0],
            "top_count": top_genre[1],
            "top_share": _pct(top_genre[1], total),
            "target_top_share": 0.3,
        },
        "duplicate_7d": {
            "total": total,
            "extra_title_repeats": repeat,
            "duplicate_of_id_flagged": flagged if has_dup else None,
            "duplicate_of_id_rate": _pct(flagged, total) if has_dup else None,
            "title_approximation_rate": _pct(repeat, total),
            "target": 0.1,
            "basis": "duplicate_of_id" if has_dup else "title>=0.85 (historical proxy)",
        },
        "cross_day_title_recurrence": {
            "items": total,
            "seen_in_prior_30d": recurrence,
            "rate": _pct(recurrence, total),
            "target": 0.2,
        },
        "new_cell_30d_unseen": cell_stats,
        "api_matrix_week": matrix_stats,
        "pass": {
            "source_concentration": (
                _pct(top_link[1], total_links) is not None
                and (_pct(top_link[1], total_links) or 0) <= 0.4
            ),
            "genre_coverage": (
                len([g for g in genres if g in GENRE_MAJORS]) >= 8
                and (_pct(top_genre[1], total) or 0) <= 0.3
            ),
            "duplicate_7d": (_pct(repeat, total) or 0) <= 0.1,
            "cross_day_title_recurrence": (_pct(recurrence, total) or 0) <= 0.2,
            "new_cell_30d_unseen": (
                cell_stats is not None and (cell_stats["rate"] or 0) >= 1.0
            ),
            "api_matrix_week": (
                matrix_stats is not None and (matrix_stats["coverage"] or 0) >= 0.8
            ),
        },
    }


def render_text(data: dict) -> str:
    w = data["window"]
    lines = [
        f"灵感多样性指标（只读）  {w['start']} ~ {w['end']}  {w['days']} 天",
        f"库：{data['db']}   条目：{data['items']}",
        f"schema：duplicate_of_id={data['schema']['duplicate_of_id']} "
        f"demand_cell_id={data['schema']['demand_cell_id']} "
        f"query_plan_json={data['schema']['query_plan_json']}",
        "",
        "[源集中度] 目标 top1 ≤40%",
    ]
    sc = data["source_concentration"]
    lines.append(
        f"  来源链接 {sc['total_links']}，top 源 {sc['top_source_id']} "
        f"{sc['top_links']} 条 = {_fmt_pct(sc['top_share'])}  "
        f"{'PASS' if data['pass']['source_concentration'] else 'FAIL'}"
    )
    for s in sc["sources"]:
        lines.append(
            f"    source {s['source_id']}: links={s['links']} items={s['items']} "
            f"share={_fmt_pct(s['share'])}"
        )
    gc = data["genre_coverage"]
    lines += [
        "",
        "[7 天题材覆盖] 目标 ≥8/24 且 top1 ≤30%",
        f"  去重题材 {gc['distinct']}（已知一级题材 {gc['total_known']}/24），"
        f"top1={gc['top_genre']} {gc['top_count']} 条={_fmt_pct(gc['top_share'])}  "
        f"{'PASS' if data['pass']['genre_coverage'] else 'FAIL'}",
        "",
        "[7 天重复率] 目标 ≤10%",
    ]
    du = data["duplicate_7d"]
    lines.append(
        f"  额外重复 {du['extra_title_repeats']}/{du['total']} = "
        f"{_fmt_pct(du['title_approximation_rate'])}（{du['basis']}）  "
        f"duplicate_of_id 标记率={_fmt_pct(du['duplicate_of_id_rate'])}  "
        f"{'PASS' if data['pass']['duplicate_7d'] else 'FAIL'}"
    )
    cr = data["cross_day_title_recurrence"]
    lines += [
        "",
        "[跨天同书名复现] 目标 ≤20%",
        f"  {cr['seen_in_prior_30d']}/{cr['items']} = {_fmt_pct(cr['rate'])}  "
        f"{'PASS' if data['pass']['cross_day_title_recurrence'] else 'FAIL'}",
        "",
        "[新条目 30 天未见 cell] 目标 100%",
    ]
    if data["new_cell_30d_unseen"]:
        cs = data["new_cell_30d_unseen"]
        lines.append(
            f"  {cs['unseen_cell']}/{cs['items_with_cell']} = {_fmt_pct(cs['rate'])}  "
            f"{'PASS' if data['pass']['new_cell_30d_unseen'] else 'FAIL'}"
        )
    else:
        lines.append("  N/A（历史库无 demand_cell_id 或窗口内无带 cell 条目）")
    lines += ["", "[api 矩阵周覆盖] 目标 ≥80%"]
    mx = data["api_matrix_week"]
    if mx:
        lines.append(
            f"  {mx['unique_combos']}/{mx['expected']} = {_fmt_pct(mx['coverage'])}"
            f"（{mx['run_days']} 个运行日；对整周 21 组合={_fmt_pct(mx['week_absolute'])}）  "
            f"{'PASS' if data['pass']['api_matrix_week'] else 'FAIL'}"
        )
    else:
        lines.append("  N/A（历史库无 query_plan_json 或窗口内无矩阵运行）")
    return "\n".join(lines)


def _fmt_pct(value) -> str:
    return "N/A" if value is None else f"{value * 100:.1f}%"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="灵感多样性只读指标（W248）")
    ap.add_argument("--db", required=True, help="SQLite 主库路径")
    ap.add_argument("--days", type=int, default=7, help="窗口天数，默认 7")
    ap.add_argument("--as-of", dest="as_of", help="窗口结束日 YYYY-MM-DD，默认库内最新条目日期")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    data = compute(args.db, days=max(1, args.days), as_of=args.as_of)
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else render_text(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())

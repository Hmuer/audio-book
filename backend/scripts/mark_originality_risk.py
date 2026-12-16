#!/usr/bin/env python3
"""W250 D：存量原创风险标记 + 重复合并（默认 dry-run）。

用法：
  python scripts/mark_originality_risk.py --db /root/.novel-tts/data/app.db
  python scripts/mark_originality_risk.py --db /root/.novel-tts/data/app.db --apply

原则：
- **不硬编项目 id**：项目一律按 `drama_projects.source_inspiration_id` 关联；
- 只标记，不删条目、不改 `status`（adopted 与项目状态零变化）；
- 重复合并只用 `duplicate_of_id`，canonical 取「有项目依赖的那条」，否则最早；
- 同源直改（item 标题 ≈ 来源标题）只标记 review，不合并；
- 幂等：第二次 --apply 不新增证据行、不再改 duplicate_of_id。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.inspiration.originality import (  # noqa: E402
    ELEMENT_CODES,
    MANUAL_MODEL,
    elements_hash,
    element_overlap,
    find_library_matches,
    item_duplicate_review_only,
    local_elements,
    normalize_text,
    normalize_title,
    title_similarity,
)

REVIEW_MODEL = MANUAL_MODEL  # W272：人工证据来源标记，gate 依此判人工优先
REVIEW_PROMPT = "w250"
ALLOWED_ITEM_COLS = {"duplicate_of_id", "originality_status", "updated_at"}
ALLOWED_PROJECT_COLS = {"originality_risk", "originality_check_id", "updated_at"}


def _db_path(arg: str | None) -> str:
    if arg:
        return arg
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///"):]
    return "/root/.novel-tts/data/app.db"


def _jdump(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def _norm_platform(url: str) -> str:
    host = (url or "").split("//", 1)[-1].split("/", 1)[0].lower()
    if "qidian" in host:
        return "起点中文网"
    if "fanqie" in host or "changdunovel" in host:
        return "番茄小说"
    return urlparse(url).netloc or "未知平台"


def load_rows(conn: sqlite3.Connection) -> tuple[list[dict], list[dict], dict[int, list[dict]]]:
    conn.row_factory = sqlite3.Row
    items = [dict(r) for r in conn.execute(
        "SELECT id,title,logline,theme,protagonist_json,genre_major,genre_minor,"
        "status,originality_status,duplicate_of_id,created_at,updated_at "
        "FROM inspiration_items ORDER BY id"
    )]
    projects = [dict(r) for r in conn.execute(
        "SELECT id,title,status,source_inspiration_id,originality_risk,"
        "originality_check_id,updated_at FROM drama_projects ORDER BY id"
    )]
    sources: dict[int, list[dict]] = {}
    for r in conn.execute(
        "SELECT item_id,source_id,title,url,fetched_at,excerpt FROM inspiration_item_sources "
        "ORDER BY item_id, sort_order, id"
    ):
        sources.setdefault(int(r["item_id"]), []).append(dict(r))
    for item in items:
        item["sources"] = sources.get(int(item["id"]), [])
    return items, projects, sources


def _has_source_exact_title(item: dict) -> bool:
    for s in item.get("sources", []):
        if s.get("title") and title_similarity(item.get("title", ""), s["title"]) >= 0.85:
            return True
    return False


def build_duplicate_groups(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """返回 (可合并组, 仅复核组)。组内 canonical 由项目依赖决定。"""
    by_id = {int(i["id"]): i for i in items}
    parent = {i: i for i in by_id}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
        # 统一根为更小 id，便于报告稳定

    for i, a in by_id.items():
        for j, b in by_id.items():
            if j <= i:
                continue
            matches = find_library_matches(a, [b])
            if not matches:
                continue
            m = matches[0]
            strong = "title" in m["channels"] or "text" in m["channels"]
            elem_title_core = (
                "elements" in m["channels"]
                and "title_core" in m["channels"]
            )
            if strong or elem_title_core:
                union(i, j)

    groups: dict[int, list[dict]] = {}
    for i in by_id:
        groups.setdefault(find(i), []).append(by_id[i])
    merge_groups = [g for g in groups.values() if len(g) > 1]

    # 仅复核：一条是「标题≈自己来源标题」的同源直改，另一条不是同源直改，
    # 且两条共享来源 URL/书名。两边都同源直改的（11/13/15）走普通合并。
    review_pairs: list[dict] = []
    seen: set[tuple[int, int]] = set()
    for i, a in by_id.items():
        if not _has_source_exact_title(a):
            continue
        candidates: list[tuple[dict, dict]] = []
        for j, b in by_id.items():
            if j == i or _has_source_exact_title(b):
                continue
            # 已在同一合并组里的走普通合并，不再重复算复核
            if find(i) == find(j):
                continue
            # 对方若在合并组里，复核指向该组的 canonical（2/8/12 → 2）
            group = groups.get(find(j), [])
            if len(group) > 1:
                b = min(group, key=lambda x: int(x["id"]))
            src_a = {(s.get("url") or "", s.get("source_id")) for s in a.get("sources", [])}
            src_b = {(s.get("url") or "", s.get("source_id")) for s in b.get("sources", [])}
            if not (src_a & src_b):
                continue
            # 同源即使相似度不够（14 vs 2）也进复核，避免把同源直改当原创
            matches = find_library_matches(a, [b])
            candidates.append((b, matches[0] if matches else {"channels": []}))
        if not candidates:
            continue
        other = min((b for b, _m in candidates), key=lambda x: int(x["id"]))
        match = next(m for b, m in candidates if int(b["id"]) == int(other["id"]))
        key = tuple(sorted((i, int(other["id"]))))
        if key in seen:
            continue
        seen.add(key)
        review_pairs.append({"item": a, "other": other, "match": match})
    return merge_groups, review_pairs


def choose_canonical(group: list[dict], project_item_ids: set[int]) -> tuple[dict, list[dict]]:
    with_project = [x for x in group if int(x["id"]) in project_item_ids]
    if len(with_project) == 1:
        canonical = with_project[0]
    elif len(with_project) > 1:
        return with_project[0], []  # 多项目依赖：不自动合并，交给调用方标 review
    else:
        canonical = min(group, key=lambda x: int(x["id"]))
    members = [x for x in group if int(x["id"]) != int(canonical["id"])]
    return canonical, members


def _quote(text: str, limit: int = 160) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def build_evidence(item: dict) -> dict:
    e = local_elements(item)
    sources = item.get("sources", [])
    src = sources[0] if sources else {}
    hits = []
    if src:
        hits.append({
            "manual": True,
            # W272：人工证据的来源标记（不靠新列）；gate 以 manual/model 判优先级
            "source": "manual",
            "title": src.get("title") or "",
            "platform": _norm_platform(src.get("url") or ""),
            "url": src.get("url") or "",
            "fetched_at": src.get("fetched_at") or "",
            "matched_elements": ["E1", "E3", "E4"],
            "evidence": [{
                "element": "E1",
                "item_quote": _quote(item.get("logline") or item.get("theme") or ""),
                "work_quote": _quote(src.get("excerpt") or src.get("title") or ""),
            }],
            "risk": "high",
            "reason": "存量项目与已知同源作品高度重合（人工标记，见 W250 报告）",
        })
    return {
        "elements": e,
        "hash": elements_hash(e),
        "hits": hits,
    }


def plan_changes(items: list[dict], projects: list[dict]) -> dict:
    by_id = {int(i["id"]): i for i in items}
    project_item_ids = {
        int(p["source_inspiration_id"]) for p in projects
        if p.get("source_inspiration_id") is not None
    }
    for item in items:
        item["has_project"] = int(item["id"]) in project_item_ids
    merge_groups, review_pairs = build_duplicate_groups(items)
    plans: list[dict] = []
    for group in merge_groups:
        canonical, members = choose_canonical(group, project_item_ids)
        if not members:
            # 多个项目依赖同组：不合并，全部标复核
            for x in group:
                plans.append({"kind": "review", "item": x, "other": canonical})
            continue
        for m in members:
            plans.append({"kind": "merge", "canonical": canonical, "member": m})
    # 同源复核对（2/14）：不写 duplicate_of_id
    for pair in review_pairs:
        plans.append({"kind": "review", "item": pair["item"], "other": pair["other"]})

    # 风险标记：所有有项目的灵感 + 已 adopted 的灵感
    risk_items: dict[int, str] = {}
    for p in projects:
        sid = p.get("source_inspiration_id")
        if sid is not None and int(sid) in by_id:
            risk_items[int(sid)] = "project"
    for item in items:
        if item.get("status") == "adopted":
            risk_items.setdefault(int(item["id"]), "item")
    for iid, scope in risk_items.items():
        plans.append({"kind": "risk", "item": by_id[iid], "scope": scope})

    # 去重计划：同一 canonical/member 只留一次；review 去重
    seen_merge: set[tuple[int, int]] = set()
    seen_review: set[tuple[int, int]] = set()
    out: list[dict] = []
    for p in plans:
        if p["kind"] == "merge":
            key = (int(p["canonical"]["id"]), int(p["member"]["id"]))
            if key not in seen_merge:
                seen_merge.add(key)
                out.append(p)
        elif p["kind"] == "review":
            key = tuple(sorted((int(p["item"]["id"]), int(p["other"]["id"]))))
            if key not in seen_review:
                seen_review.add(key)
                out.append(p)
        else:
            out.append(p)
    return {
        "plans": out,
        "merge_groups": merge_groups,
        "review_pairs": review_pairs,
        "risk_items": risk_items,
        "project_item_ids": project_item_ids,
    }


def print_plan(plan: dict, items: list[dict], projects: list[dict]) -> None:
    print(f"重复合并组：{len(plan['merge_groups'])}；同源复核组：{len(plan['review_pairs'])}")
    for g in plan["merge_groups"]:
        ids = ",".join(str(x["id"]) for x in g)
        print(f"  - 组 [{ids}]「{g[0]['title']}」")
    for pair in plan["review_pairs"]:
        print(f"  - 复核 {pair['item']['id']}「{pair['item']['title']}」 ↔ "
              f"{pair['other']['id']}「{pair['other']['title']}」")
    merge = [p for p in plan["plans"] if p["kind"] == "merge"]
    print(f"duplicate_of_id 写入：{len(merge)} 条")
    for p in merge:
        print(f"  - {p['member']['id']}「{p['member']['title']}」 → "
              f"{p['canonical']['id']}「{p['canonical']['title']}」")
    risk = [p for p in plan["plans"] if p["kind"] == "risk"]
    print(f"原创高风险标记（不删、不改 status）：{len(risk)} 条")
    for p in risk:
        print(f"  - item {p['item']['id']}「{p['item']['title']}」 scope={p['scope']}")
    print(f"项目 originality_risk=high：{len(projects)} 个")
    print("DRY-RUN：未写数据库；加 --apply 执行")


def _current_check(conn: sqlite3.Connection, item_id: int) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM inspiration_originality_check "
        "WHERE item_id=? AND is_current=1 ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def apply_plan(conn: sqlite3.Connection, plan: dict, projects: list[dict]) -> dict:
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    changed = {"duplicate": 0, "item_risk": 0, "check": 0, "project": 0}
    conn.row_factory = sqlite3.Row
    review_ids = {
        int(p["item"]["id"]) for p in plan["plans"] if p["kind"] == "review"
    }

    # 1) 重复合并
    for p in plan["plans"]:
        if p["kind"] != "merge":
            continue
        member, canonical = p["member"], p["canonical"]
        if member.get("duplicate_of_id") == canonical["id"]:
            continue
        conn.execute(
            "UPDATE inspiration_items SET duplicate_of_id=?, updated_at=? WHERE id=?",
            (int(canonical["id"]), now, int(member["id"])),
        )
        changed["duplicate"] += 1

    # 2) 逐条风险证据 + item 状态
    for p in plan["plans"]:
        if p["kind"] != "risk":
            continue
        item = p["item"]
        scope = p["scope"]
        evidence = build_evidence(item)
        # 同源直改（14）先标 review，不合并不放行；其余存量项目标 blocked/high
        status = "review" if int(item["id"]) in review_ids else "blocked"
        err = ("同源直改待人工复核，未合并" if status == "review"
               else "存量已知同源作品，人工标记")
        check = _current_check(conn, int(item["id"]))
        if (check is None or check.get("model") != REVIEW_MODEL
                or check.get("status") != status):
            if check is not None:
                conn.execute(
                    "UPDATE inspiration_originality_check SET is_current=0 WHERE id=?",
                    (int(check["id"]),),
                )
            cur = conn.execute(
                "INSERT INTO inspiration_originality_check "
                "(item_id,gate_scope,checked_at,status,risk_level,score,elements_hash,"
                "elements_json,queries_json,hits_json,model,prompt_version,latency_ms,"
                "cost_cny,error,is_current) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    int(item["id"]), scope, now, status, "high", 3.0,
                    evidence["hash"], _jdump(evidence["elements"].model_dump()),
                    "[]", _jdump(evidence["hits"]), REVIEW_MODEL, REVIEW_PROMPT,
                    0, None, err,
                ),
            )
            check_id = int(cur.lastrowid)
            changed["check"] += 1
        else:
            check_id = int(check["id"])
        if str(item.get("originality_status") or "") != status:
            conn.execute(
                "UPDATE inspiration_items SET originality_status=?, updated_at=? "
                "WHERE id=?", (status, now, int(item["id"]))
            )
            changed["item_risk"] += 1

    # 3) 项目标记（不存在的 item 也标，但无证据指针）
    for proj in projects:
        sid = proj.get("source_inspiration_id")
        check_id = None
        if sid is not None:
            check = _current_check(conn, int(sid))
            if check and check.get("model") == REVIEW_MODEL:
                check_id = int(check["id"])
        if (str(proj.get("originality_risk") or "") != "high"
                or proj.get("originality_check_id") != check_id):
            conn.execute(
                "UPDATE drama_projects SET originality_risk='high', "
                "originality_check_id=?, updated_at=? WHERE id=?",
                (check_id, now, proj["id"]),
            )
            changed["project"] += 1
    return changed


def snapshot(conn: sqlite3.Connection) -> dict:
    conn.row_factory = sqlite3.Row
    items = {
        int(r["id"]): dict(r) for r in conn.execute("SELECT * FROM inspiration_items")
    }
    projects = {
        str(r["id"]): dict(r) for r in conn.execute("SELECT * FROM drama_projects")
    }
    return {"items": items, "projects": projects}


def assert_safe(before: dict, after: dict) -> None:
    for iid, row in before["items"].items():
        new = after["items"].get(iid)
        if new is None:
            continue
        for key, old in row.items():
            if key in ALLOWED_ITEM_COLS:
                continue
            assert new[key] == old, f"item {iid}.{key} 被意外改动：{old} -> {new[key]}"
    for pid, row in before["projects"].items():
        new = after["projects"].get(pid)
        if new is None:
            continue
        for key, old in row.items():
            if key in ALLOWED_PROJECT_COLS:
                continue
            assert new[key] == old, f"project {pid}.{key} 被意外改动：{old} -> {new[key]}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None, help="SQLite 数据库路径（默认 DATABASE_URL）")
    ap.add_argument("--apply", action="store_true", help="实际写入；默认 dry-run")
    args = ap.parse_args(argv)
    db = _db_path(args.db)
    if not Path(db).exists():
        print(f"数据库不存在：{db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(db)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "inspiration_originality_check" not in tables:
            print("缺少 inspiration_originality_check 表：请先部署含 W250 迁移的版本",
                  file=sys.stderr)
            return 3
        items, projects, _ = load_rows(conn)
        plan = plan_changes(items, projects)
        print_plan(plan, items, projects)
        if not args.apply:
            return 0
        before = snapshot(conn)
        with conn:
            changed = apply_plan(conn, plan, projects)
        after = snapshot(conn)
        assert_safe(before, after)
        # 业务断言
        adopted = [i for i in after["items"].values() if i["status"] == "adopted"]
        assert len(adopted) == 4, f"adopted 条目数变了：{len(adopted)}"
        for i in adopted:
            old = before["items"][int(i["id"])]
            assert i["status"] == old["status"], f"adopted {i['id']} status 被改"
        assert len(after["projects"]) == len(before["projects"]), "项目数变了"
        for pid, p in after["projects"].items():
            assert p["status"] == before["projects"][pid]["status"], f"项目 {pid} status 被改"
        groups = len(plan["merge_groups"]) + len(plan["review_pairs"])
        if groups != 4:
            print(f"注意：重复组实际 {groups}（设计基线 4；存量条目可能被并行清理删除）")
        print(f"APPLIED：{changed}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

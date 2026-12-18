#!/usr/bin/env python3
"""W336：标题硬信号的离线复算 / 重判（不跑检索、不调 LLM）。

背景：`originality.py` 的判定表只比「我们自己写的要素」，同名作品它根本不看——
灵感 item23「剑骨焚天」因此在懒人听书《剑骨焚天有声小说全集（共127集）》就在
候选里的情况下仍判 passed。W336 加了确定性同名规则后，本脚本用**库里已存的证据**
（`inspiration_originality_check.elements_json` / `hits_json`）离线复算一遍：

  - 默认 dry-run：列出「会从 passed/review 翻成 review 的条目」与「不动的条目」；
  - `--apply`：对会翻的条目 append-only 补一条新证据（旧 current 置 0、不覆盖历史），
    并把 `inspiration_items.originality_status` 同步成 review；
  - 幂等：当前证据已经是撞名结论时不做任何写入，重跑输出「0 变更」；
  - 生产库写入前自动备份 `<db>.<时间>.preauth-title`。

用法：
    /root/.novel-tts/.venv/bin/python scripts/originality_title_impact.py
    /root/.novel-tts/.venv/bin/python scripts/originality_title_impact.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.inspiration import originality as o  # noqa: E402

DEFAULT_DB = "/root/.novel-tts/data/app.db"
#: 重判证据的 gate_scope（与 MACHINE_SCOPES 对齐：人工触发的一次完整重查）
RECHECK_SCOPE = "recheck"
#: 允许被本脚本改动的 item 列（其余列一律不许动）
ALLOWED_ITEM_COLS = frozenset({"originality_status", "updated_at"})


def db_path(arg: str | None) -> str:
    if arg:
        return arg
    url = str(os.environ.get("DATABASE_URL") or "")
    if url.startswith("sqlite"):
        # sqlite+aiosqlite:////root/.novel-tts/data/app.db
        tail = url.split("///", 1)[-1]
        if tail:
            return tail if tail.startswith("/") else "/" + tail
    if Path(DEFAULT_DB).exists():
        return DEFAULT_DB
    raise SystemExit("找不到数据库：请用 --db 指定 sqlite 文件路径")


def jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def jload(raw, default):
    try:
        val = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def current_check(conn: sqlite3.Connection, item_id: int) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM inspiration_originality_check "
        "WHERE item_id=? AND is_current=1 ORDER BY id DESC LIMIT 1",
        (int(item_id),),
    ).fetchone()
    return dict(row) if row else None


def is_manual(row: dict) -> bool:
    """人工证据判据（同 `is_manual_check`，但脚本手里是 dict，不是 ORM 对象）。"""
    model = str(row.get("model") or "").strip().lower()
    if model == o.MANUAL_MODEL or model.endswith("-manual"):
        return True
    if str(row.get("gate_scope") or "").strip() == "manual":
        return True
    hits = jload(row.get("hits_json"), [])
    return any(isinstance(h, dict) and bool(h.get("manual")) for h in hits)


def manual_floor(conn: sqlite3.Connection, item_id: int) -> dict | None:
    """最近一条人工证据（不要求 is_current），与 gate_item 的口径一致。"""
    conn.row_factory = sqlite3.Row
    for row in conn.execute(
        "SELECT * FROM inspiration_originality_check WHERE item_id=? "
        "ORDER BY id DESC LIMIT 200",
        (int(item_id),),
    ).fetchall():
        d = dict(row)
        if is_manual(d):
            return d
    return None


def plan_item(conn: sqlite3.Connection, item: dict) -> dict:
    """单条条目的复算结论：不写库。"""
    chk = current_check(conn, item["id"])
    info = {
        "item_id": int(item["id"]), "title": item.get("title") or "",
        "item_status": item.get("originality_status") or "",
        "check_id": None, "check_status": "", "live_status": "",
        "mine": [], "collisions": [], "change": None, "skip": "",
        "elements_json": None, "queries_json": "[]", "hits_json": "[]",
        "model": "", "floor": None,
    }
    if chk is None:
        info["skip"] = "无证据（未检查过）"
        return info
    title_core = str(jload(chk.get("elements_json"), {}).get("title_core") or "")
    hits = jload(chk.get("hits_json"), [])
    mine = o.own_titles(item, o.OriginalityElements(title_core=title_core))
    collisions = o.title_collisions(mine, hits)
    floor = manual_floor(conn, item["id"])
    cur_is_manual = is_manual(chk)
    info.update({
        "check_id": int(chk["id"]), "check_status": str(chk.get("status") or ""),
        "live_status": str(chk.get("status") or ""), "mine": mine,
        "collisions": collisions, "elements_json": chk.get("elements_json"),
        "queries_json": chk.get("queries_json") or "[]",
        "hits_json": chk.get("hits_json") or "[]",
        "model": str(chk.get("model") or ""),
        "manual": cur_is_manual,
        "floor": (None if floor is None else {
            "check_id": int(floor["id"]), "status": floor.get("status"),
            "model": floor.get("model"),
        }),
    })
    live = str(chk.get("status") or "")
    # 硬规则（Chief 要求写进脚本，不只是注释）：只翻「非人工来源的 passed」。
    if collisions and live == "passed" and cur_is_manual:
        info["skip"] = ("撞名但当前证据是人工来源（manual）→ 不翻，人工结论受保护")
    elif collisions and live == "passed":
        info["change"] = {
            "from": live, "to": o.TITLE_COLLISION_STATUS,
            "risk": o.TITLE_COLLISION_RISK, "score": o.TITLE_COLLISION_SCORE,
            "error": o.title_collision_note(collisions),
        }
    elif collisions and live == "review":
        info["skip"] = "已是 review（同级，无需改写）"
    elif collisions and live == "blocked":
        info["skip"] = "已是 blocked（闸门更严，无需改）"
    elif collisions and live == "unknown":
        info["skip"] = "unknown（保住重查通道，撞名不改写 unknown）"
    elif not collisions:
        info["skip"] = "未命中同名"
    else:
        info["skip"] = f"当前状态 {live} 不在升级口径内"
    # 人工证据 floor：人工 blocked 在闸门里直接 409，机器结论根本不会重算
    if floor is not None and str(floor.get("status") or "") == "blocked":
        info["skip"] += "；人工 blocked floor，闸门不再跑机器检查"
    return info


def build_plans(conn: sqlite3.Connection) -> list[dict]:
    conn.row_factory = sqlite3.Row
    items = [dict(r) for r in conn.execute(
        "SELECT * FROM inspiration_items ORDER BY id").fetchall()]
    return [plan_item(conn, it) for it in items]


def print_plans(plans: list[dict], apply: bool) -> None:
    changing = [p for p in plans if p["change"]]
    print(f"共 {len(plans)} 条灵感；会翻的 {len(changing)} 条\n")
    print("== 会翻的条目 ==")
    for p in changing:
        print(f"  item {p['item_id']}《{p['title']}》 {p['change']['from']} → "
              f"{p['change']['to']}  check#{p['check_id']}")
        print(f"    我的标题：{p['mine']}")
        for c in p["collisions"]:
            print(f"    候选同名[{c['kind']}] {c['platform']}：{c['title']}")
        print(f"    error → {p['change']['error']}")
        if p["floor"]:
            print(f"    人工 floor：check#{p['floor']['check_id']} "
                  f"{p['floor']['status']} ({p['floor']['model']})")
    print("\n== 不动的条目 ==")
    for p in plans:
        if p["change"]:
            continue
        manual_tag = "（人工证据）" if p.get("manual") else ""
        print(f"  item {p['item_id']}《{p['title']}》 "
              f"{p['check_status'] or '-'}{manual_tag}：{p['skip']}")
    if apply:
        print("\n（--apply）")


def snapshot(conn: sqlite3.Connection) -> dict:
    conn.row_factory = sqlite3.Row
    return {
        "items": {int(r["id"]): dict(r) for r in conn.execute(
            "SELECT * FROM inspiration_items")},
        "checks": {int(r["id"]): dict(r) for r in conn.execute(
            "SELECT * FROM inspiration_originality_check")},
    }


def assert_safe(before: dict, after: dict) -> None:
    for iid, row in before["items"].items():
        new = after["items"].get(iid)
        if new is None:
            raise AssertionError(f"item {iid} 消失")
        for key, old in row.items():
            if key in ALLOWED_ITEM_COLS:
                continue
            if new[key] != old:
                raise AssertionError(f"item {iid}.{key} 被意外改动：{old} -> {new[key]}")
    for cid, row in before["checks"].items():
        new = after["checks"].get(cid)
        if new is None:
            continue
        for key, old in row.items():
            if key == "is_current":
                continue  # 旧 current 允许置 0
            if new[key] != old:
                raise AssertionError(f"check {cid}.{key} 被改写：{old} -> {new[key]}")


def flagged_hits(p: dict) -> tuple[list, list]:
    queries = jload(p["queries_json"], [])
    hits = jload(p["hits_json"], [])
    o.mark_title_collisions(hits, p["collisions"])
    return queries, hits


def already_applied(p: dict) -> bool:
    """幂等判据：当前证据已是本规则产出的撞名结论。"""
    cur = p.get("_current") or {}
    return (
        str(cur.get("status") or "") == o.TITLE_COLLISION_STATUS
        and str(cur.get("error") or "").startswith("title_collision:")
    )


def apply_plans(conn: sqlite3.Connection, plans: list[dict]) -> dict:
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    changed = {"check": 0, "item": 0, "skipped": 0}
    before = snapshot(conn)
    for p in plans:
        if not p["change"]:
            continue
        if p.get("manual") or is_manual(p.get("_current") or {}):
            # 硬规则（Chief 要求）：只翻非人工来源的 passed，人工证据一律跳过
            print(f"  跳过 item {p['item_id']}：当前证据是人工来源（manual），不翻")
            changed["skipped"] += 1
            continue
        if already_applied(p):
            changed["skipped"] += 1
            continue
        queries, hits = flagged_hits(p)
        conn.execute(
            "UPDATE inspiration_originality_check SET is_current=0 "
            "WHERE item_id=? AND is_current=1", (p["item_id"],))
        cur = conn.execute(
            "INSERT INTO inspiration_originality_check "
            "(item_id,gate_scope,checked_at,status,risk_level,score,elements_hash,"
            "elements_json,queries_json,hits_json,model,prompt_version,latency_ms,"
            "cost_cny,error,is_current) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                p["item_id"], RECHECK_SCOPE, now, p["change"]["to"],
                p["change"]["risk"], p["change"]["score"],
                p["_current"].get("elements_hash"), p["elements_json"],
                jdump(queries), jdump(hits), p["model"] or None,
                o.PROMPT_VERSION, 0, None, p["change"]["error"],
            ),
        )
        new_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE inspiration_items SET originality_status=?, updated_at=? "
            "WHERE id=?", (p["change"]["to"], now, p["item_id"]))
        changed["check"] += 1
        changed["item"] += 1
        print(f"  写入 item {p['item_id']}：{p['change']['from']} → "
              f"{p['change']['to']}（新证据 check#{new_id}，"
              f"旧 check#{p['check_id']} is_current=0）")
    after = snapshot(conn)
    assert_safe(before, after)
    return changed


def backup(db: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = f"{db}.{stamp}.preauth-title"
    src_con = sqlite3.connect(db)
    dst_con = sqlite3.connect(dst)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    return dst


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None, help="SQLite 路径（默认 DATABASE_URL / 生产库）")
    ap.add_argument("--apply", action="store_true", help="实际写入；默认 dry-run")
    args = ap.parse_args(argv)

    db = db_path(args.db)
    print(f"库：{db}\n")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        plans = build_plans(con)
    finally:
        con.close()
    # 幂等判据要当前 evidence（build_plans 已经读过一次，这里复用）
    con2 = sqlite3.connect(db)
    try:
        for p in plans:
            p["_current"] = current_check(con2, p["item_id"])
        print_plans(plans, args.apply)
        if not args.apply:
            print("\nDRY-RUN：未写数据库；加 --apply 执行（写入前会自动备份）")
            return 0
        if not any(p["change"] for p in plans):
            print("\n0 变更：没有需要重判的条目")
            return 0
        print(f"\n备份：{backup(db)}")
        changed = apply_plans(con2, plans)
        con2.commit()
        print(f"\n完成：新证据 {changed['check']} 条，同步 item {changed['item']} 条，"
              f"幂等跳过 {changed['skipped']} 条")
        return 0
    finally:
        con2.close()


if __name__ == "__main__":
    raise SystemExit(main())

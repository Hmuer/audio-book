"""W376：单个漫剧项目的确定性专名重命名（默认 dry-run，不写库）。

用途：W375 专名查重闸门探测出撞名的角色/场景名后，把**一个项目**内的旧名
确定性地替换成新名。只动本项目的数据，不碰 `inspiration_items`、不碰其它项目。

设计要点
--------
- **单趟替换**：把「全名 + 派生称呼」合成一个按长度降序的交替正则，一趟
  `re.sub` 完成——不会出现「旧名换成新名后又命中下一条规则」的级联。
- **范围白名单**（表 × 字段），只改内容字段，不改 id / 路径 / key / hash /
  status / error 等标识与诊断字段；同项目内：
  - `drama_projects`（title/logline/hook/theme/protagonist_json/outline_json/
    script_source_text/frozen_reason）
  - `drama_assets`（name/desc_json/profile_json/drama_function）
  - `drama_asset_states`（label/overrides_json/locked_prompt；经 asset 归属本项目）
  - `drama_episodes`（title/synopsis/prev_summary/logline/script_json/scenes_json/
    outline_json/continuity_state_json/risk_warn_json）
  - `drama_shots`（scene_desc/lines_json/characterAction/sceneTags/
    lightingAndAtmosphere/audioEffects/shot_language_json/staging/eyeline/
    image_prompt/video_prompt/image_prompt_override/video_prompt_override/
    preflight_warn_json/speaker_warn_json/image_qa_json/ref_manifest_json/
    asset_state_map_json）
  - `drama_volumes`（title/summary）
  - `drama_facts`（fact_key/fact_value）
  - `drama_content_version`：**只改每个对象的当前版本（MAX(version) 行）**，
    并重算 `content_hash`；历史版本行原样保留（审计/回滚用），在报告里计数。
- **不改**：`drama_generation_task.progress_json/error`（历史任务日志与诊断）、
  `drama_episodes.error`、各表 id/路径/key/hash/status、`inspiration_items`、
  其它项目。
- 幂等：第二次 `--apply` 应该 0 变更；替换后自动复扫「旧名残留」必须为 0。
- 防半截名：替换前报告旧名是否被其它**已知专名**包含（如「林晚」被「林晚晴」
  包含）；替换后复扫旧名残留；JSON 字段按原文替换（名字里不含 JSON 特殊字符）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .content_versions import canonical_json, content_hash

# ---------------------------------------------------------------------------
# 范围白名单（按表）
# ---------------------------------------------------------------------------

PROJECT_COLUMNS = (
    "title", "logline", "hook", "theme", "protagonist_json", "outline_json",
    "script_source_text", "frozen_reason",
)
ASSET_COLUMNS = ("name", "desc_json", "profile_json", "drama_function")
ASSET_STATE_COLUMNS = ("label", "overrides_json", "locked_prompt")
EPISODE_COLUMNS = (
    "title", "synopsis", "prev_summary", "logline", "script_json", "scenes_json",
    "outline_json", "continuity_state_json", "risk_warn_json",
)
SHOT_COLUMNS = (
    "scene_desc", "lines_json", "characterAction", "sceneTags",
    "lightingAndAtmosphere", "audioEffects", "shot_language_json", "staging",
    "eyeline", "image_prompt", "video_prompt", "image_prompt_override",
    "video_prompt_override", "preflight_warn_json", "speaker_warn_json",
    "image_qa_json", "ref_manifest_json", "asset_state_map_json",
)
VOLUME_COLUMNS = ("title", "summary")
FACT_COLUMNS = ("fact_key", "fact_value")

#: 按 drama_id 直接归属本项目的表（含 `id` 主键，逐个字段更新用）。
DRAMA_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "drama_projects": PROJECT_COLUMNS,  # 主键是 id = drama_id
    "drama_assets": ASSET_COLUMNS,
    "drama_asset_states": ASSET_STATE_COLUMNS,  # 经 asset_id JOIN 归属本项目
    "drama_episodes": EPISODE_COLUMNS,
    "drama_shots": SHOT_COLUMNS,
    "drama_volumes": VOLUME_COLUMNS,
    "drama_facts": FACT_COLUMNS,
}

#: 明确不动的表/字段（写进报告，避免以为漏了）。
SKIPPED = {
    "drama_generation_task": "历史任务日志/诊断（progress_json/error）——不是展示内容",
    "drama_episodes.error": "生成错误诊断文本",
    "drama_content_version_history": "非当前版本的历史行（保留审计/回滚）",
    "inspiration_items": "其它模块的数据，按工单要求不动",
}


class RenameError(RuntimeError):
    """重命名前置校验失败（撞名/别名冲突/JSON 损坏等）；apply 会整体回滚。"""


@dataclass
class NameRename:
    """一个旧名的重命名规则：全名 + 派生称呼（昵称/简称）。"""

    old: str
    new: str
    aliases: dict[str, str] = field(default_factory=dict)

    def keys(self) -> dict[str, str]:
        """全部待替换字面量（全名 + 别名）→ 新字面量。"""
        out = {self.old: self.new}
        for k, v in self.aliases.items():
            if k not in out:
                out[k] = v
        return out


#: W376 选定方案（检索查重 0 命中；保留姓氏、新名与原名等长，派生称呼同步）。
W376_SPECS: list[NameRename] = [
    NameRename("林晚", "林葭", {"晚晚": "葭葭"}),
    NameRename("苏小满", "苏小禾", {"小满": "小禾"}),
    NameRename("周叙", "周宥", {}),
    NameRename("苏曼", "苏沅", {}),
]


def build_replacement_map(specs: Iterable[NameRename]) -> tuple[dict[str, str], dict[str, str]]:
    """合并规则 → `(替换表, 字面量→旧名归属)`。

    校验：① 同一字面量不能映射到两个不同新名；② 新字面量不能等于任何旧字面量
    （否则幂等复跑会二次替换）；③ 新名字面量之间不互相包含（避免半截名）。
    """
    repl: dict[str, str] = {}
    owner: dict[str, str] = {}
    for spec in specs:
        if not spec.old or not spec.new:
            raise RenameError("旧名和新名都不能为空")
        if spec.old == spec.new:
            raise RenameError(f"旧名与新名相同：{spec.old}")
        for key, value in spec.keys().items():
            if not key or not value:
                raise RenameError(f"替换项为空：{spec}")
            if key in repl and repl[key] != value:
                raise RenameError(f"字面量冲突：{key} → {repl[key]} / {value}")
            repl[key] = value
            owner[key] = spec.old
    keys = set(repl)
    for key, value in repl.items():
        if value in keys:
            raise RenameError(f"新名 {value} 与待替换字面量 {key} 冲突（会级联/不幂等）")
        # 新名里若包含某个旧字面量，第二次运行会被再替换一次（不幂等）→ 拒绝
        for k in keys:
            if k in value:
                raise RenameError(f"新名 {value} 包含待替换字面量 {k}（复跑不幂等）")
    return repl, owner


def _compile(repl: Mapping[str, str]):
    keys = sorted(repl, key=len, reverse=True)
    return re.compile("|".join(re.escape(k) for k in keys))


def replace_text(text: Any, rx: re.Pattern[str], repl: Mapping[str, str],
                 counts: dict[str, int] | None = None) -> tuple[Any, int]:
    """单趟替换；返回 (新文本, 命中数)。非 str 原样返回。"""
    if not isinstance(text, str) or not text:
        return text, 0

    def _sub(m: re.Match[str]) -> str:
        key = m.group(0)
        if counts is not None:
            counts[key] = counts.get(key, 0) + 1
        return repl[key]

    new, n = rx.subn(_sub, text)
    return new, n


# ---------------------------------------------------------------------------
# 表访问
# ---------------------------------------------------------------------------

def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _select_rows(conn: sqlite3.Connection, table: str, drama_id: str) -> list[sqlite3.Row]:
    if table == "drama_projects":
        return list(conn.execute(
            "SELECT * FROM drama_projects WHERE id = ?", (drama_id,)))
    if table == "drama_asset_states":
        return list(conn.execute(
            "SELECT s.* FROM drama_asset_states s JOIN drama_assets a "
            "ON a.id = s.asset_id WHERE a.drama_id = ?", (drama_id,)))
    return list(conn.execute(f"SELECT * FROM {table} WHERE drama_id = ?", (drama_id,)))


def _latest_content_versions(conn: sqlite3.Connection,
                             drama_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT cv.* FROM drama_content_version cv WHERE cv.drama_id = ? AND "
        "cv.version = (SELECT MAX(x.version) FROM drama_content_version x "
        "WHERE x.drama_id = cv.drama_id AND x.target_type = cv.target_type "
        "AND x.target_id = cv.target_id)", (drama_id,)))


def _content_version_groups(conn: sqlite3.Connection,
                            drama_id: str) -> tuple[int, int]:
    """(对象数, 版本行总数)；用于报告历史版本规模。"""
    objs = conn.execute(
        "SELECT COUNT(*) FROM (SELECT DISTINCT target_type, target_id "
        "FROM drama_content_version WHERE drama_id = ?)", (drama_id,)).fetchone()[0]
    rows = conn.execute(
        "SELECT COUNT(*) FROM drama_content_version WHERE drama_id = ?",
        (drama_id,)).fetchone()[0]
    return int(objs), int(rows)


# ---------------------------------------------------------------------------
# 计划 / 应用
# ---------------------------------------------------------------------------

def _empty_counter() -> dict[str, int]:
    return {}


def _add_counter(dst: dict[str, int], src: Mapping[str, int]) -> None:
    for k, v in src.items():
        dst[k] = dst.get(k, 0) + v


def _add_owner(dst: dict[str, int], counts: Mapping[str, int],
               owner: Mapping[str, str]) -> None:
    """按「字面量→旧名归属」聚合命中数（同一字段里全名+别名同时出现也要累加）。"""
    for k, v in counts.items():
        o = owner[k]
        dst[o] = dst.get(o, 0) + v


def plan_rename(conn: sqlite3.Connection, drama_id: str,
                specs: Iterable[NameRename]) -> dict[str, Any]:
    """只读生成重命名计划（dry-run）：逐表/逐字段/逐名字计数 + 冲突检查 + 残留扫描。"""
    specs = list(specs)
    repl, owner = build_replacement_map(specs)
    rx = _compile(repl)
    conn.row_factory = sqlite3.Row
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "project_id": drama_id,
        "dry_run": True,
        "specs": [{"old": s.old, "new": s.new, "aliases": dict(s.aliases)} for s in specs],
        "replacement_map": repl,
        "length_delta": {k: len(v) - len(k) for k, v in repl.items()},
        "tables": {},
        "by_name": {},
        "by_literal": {},
        "total_replacements": 0,
        "content_versions": {},
        "collisions": {},
        "skipped": dict(SKIPPED),
    }
    total_hits = 0
    by_name: dict[str, int] = {}
    by_literal: dict[str, int] = {}

    for table, columns in DRAMA_TABLE_COLUMNS.items():
        if table not in {str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}:
            report["tables"][table] = {"missing": True}
            continue
        have = _table_columns(conn, table)
        cols = [c for c in columns if c in have]
        rows = _select_rows(conn, table, drama_id)
        tree: dict[str, Any] = {"rows_scanned": len(rows), "rows_changed": 0,
                                "fields": {}, "hits": 0}
        for row in rows:
            row_hits = 0
            row_changed = False
            for col in cols:
                val = row[col]
                if not isinstance(val, str) or not val:
                    continue
                counts: dict[str, int] = {}
                new_val, _ = replace_text(val, rx, repl, counts)
                if not counts:
                    continue
                row_hits += sum(counts.values())
                row_changed = True
                f = tree["fields"].setdefault(col, {"rows": 0, "hits": 0, "by_literal": {}})
                f["rows"] += 1
                f["hits"] += sum(counts.values())
                _add_counter(f["by_literal"], counts)
                _add_counter(by_literal, counts)
                _add_owner(by_name, counts, owner)
            if row_changed:
                tree["rows_changed"] += 1
                tree["hits"] += row_hits
                total_hits += row_hits
        tree["fields"] = tree["fields"]
        report["tables"][table] = tree
        # 唯一键冲突检查：改名后新 name / fact_key 是否与未改名的既有行冲突
        if table == "drama_assets":
            names_after = []
            for r in rows:
                nm = r["name"]
                if isinstance(nm, str):
                    nm = replace_text(nm, rx, repl, None)[0]
                names_after.append((r["kind"], nm))
            dup = sorted({x for x in names_after if names_after.count(x) > 1})
            if dup:
                report["collisions"]["drama_assets_name"] = [
                    {"kind": k, "name": n} for k, n in dup]
        if table == "drama_facts":
            keys_after = []
            for r in rows:
                k = r["fact_key"]
                if isinstance(k, str):
                    k = replace_text(k, rx, repl, None)[0]
                keys_after.append(k)
            dup = sorted({k for k in keys_after if keys_after.count(k) > 1})
            if dup:
                report["collisions"]["drama_facts_fact_key"] = dup

    # content_version：只算当前版本（MAX(version)），历史行只统计不改
    cv_latest = _latest_content_versions(conn, drama_id)
    cv_tree: dict[str, Any] = {
        "rows_latest": len(cv_latest), "rows_latest_changed": 0,
        "hits_latest": 0, "by_literal_latest": {}, "hash_errors": [],
    }
    latest_ids = set()
    for row in cv_latest:
        latest_ids.add(row["id"] if "id" in row.keys() else row[0])
    for row in cv_latest:
        rid = row["id"]
        raw = row["content_json"] or ""
        counts = {}
        new_raw, _ = replace_text(raw, rx, repl, counts)
        if not counts:
            continue
        try:
            content = json.loads(new_raw)
        except Exception as e:  # noqa: BLE001
            cv_tree["hash_errors"].append(
                {"id": rid, "target_type": row["target_type"],
                 "target_id": row["target_id"], "error": str(e)[:200]})
            continue
        cv_tree["rows_latest_changed"] += 1
        n = sum(counts.values())
        cv_tree["hits_latest"] += n
        _add_counter(cv_tree["by_literal_latest"], counts)
        _add_counter(by_literal, counts)
        _add_owner(by_name, counts, owner)
    total_hits += cv_tree["hits_latest"]

    # 历史版本（非当前）只统计，用于报告说明
    all_cv = list(conn.execute(
        "SELECT id, target_type, target_id, version, content_json "
        "FROM drama_content_version WHERE drama_id = ?", (drama_id,)))
    hist_hits: dict[str, int] = {}
    hist_rows = 0
    for row in all_cv:
        if row["id"] in latest_ids:
            continue
        c: dict[str, int] = {}
        replace_text(row["content_json"] or "", rx, repl, c)
        if c:
            hist_rows += 1
            _add_counter(hist_hits, c)
    objs, cv_rows = _content_version_groups(conn, drama_id)
    cv_tree["objects"] = objs
    cv_tree["rows_total"] = cv_rows
    cv_tree["history_rows_untouched"] = cv_rows - len(cv_latest)
    cv_tree["history_rows_with_old"] = hist_rows
    cv_tree["history_hits_untouched"] = sum(hist_hits.values())
    report["content_versions"] = cv_tree

    report["by_name"] = by_name
    report["by_literal"] = by_literal
    report["total_replacements"] = total_hits
    # 半截名/包含关系检查：只针对本项目的资产名（角色/场景/道具）。
    asset_rows = list(conn.execute(
        "SELECT name FROM drama_assets WHERE drama_id = ?", (drama_id,)))
    names_before = [str(r["name"] or "") for r in asset_rows]
    contain_before: dict[str, list[str]] = {}
    for key in repl:
        hit = sorted({n for n in names_before if key in n and n != key})
        if hit:
            contain_before[key] = hit
    names_after = [replace_text(n, rx, repl, None)[0] for n in names_before]
    contain_after: dict[str, list[str]] = {}
    for value in sorted(set(repl.values())):
        hit = sorted({n for n in names_after if value in n and n != value})
        if hit:
            contain_after[value] = hit
    report["containment"] = {
        "old_in_asset_names": contain_before,
        "new_in_asset_names": contain_after,
    }
    return report


def _verify_clean(conn: sqlite3.Connection, drama_id: str,
                  specs: Iterable[NameRename]) -> dict[str, Any]:
    """复扫：本项目范围内（当前内容，不含历史版本）旧字面量是否还有残留。"""
    repl, _owner = build_replacement_map(specs)
    rx = _compile(repl)
    left: dict[str, int] = {}
    where: list[dict[str, Any]] = []
    for table, columns in DRAMA_TABLE_COLUMNS.items():
        if table not in {str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}:
            continue
        have = _table_columns(conn, table)
        cols = [c for c in columns if c in have]
        for row in _select_rows(conn, table, drama_id):
            rid = row["id"] if "id" in row.keys() else None
            for col in cols:
                val = row[col]
                if not isinstance(val, str) or not val:
                    continue
                for m in rx.finditer(val):
                    left[m.group(0)] = left.get(m.group(0), 0) + 1
                    if len(where) < 20:
                        where.append({"table": table, "id": rid, "field": col,
                                      "literal": m.group(0)})
    for row in _latest_content_versions(conn, drama_id):
        raw = row["content_json"] or ""
        for m in rx.finditer(raw):
            left[m.group(0)] = left.get(m.group(0), 0) + 1
            if len(where) < 20:
                where.append({"table": "drama_content_version", "id": row["id"],
                              "field": "content_json", "literal": m.group(0)})
    return {"remaining": left, "samples": where, "clean": not left}


def apply_rename(conn: sqlite3.Connection, drama_id: str,
                 specs: Iterable[NameRename]) -> dict[str, Any]:
    """执行重命名（单事务）。先跑 dry-run 计划做前置校验；有任何冲突/异常即抛错并回滚。"""
    specs = list(specs)
    repl, _owner = build_replacement_map(specs)
    rx = _compile(repl)
    conn.row_factory = sqlite3.Row
    plan = plan_rename(conn, drama_id, specs)
    if plan["collisions"]:
        raise RenameError(f"唯一键冲突，拒绝写入：{plan['collisions']}")
    if plan["content_versions"].get("hash_errors"):
        raise RenameError(
            f"content_version JSON 无法解析，拒绝写入：{plan['content_versions']['hash_errors']}")

    touched: dict[str, int] = {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, columns in DRAMA_TABLE_COLUMNS.items():
            if table not in {str(r[0]) for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}:
                continue
            have = _table_columns(conn, table)
            cols = [c for c in columns if c in have]
            n_rows = 0
            for row in _select_rows(conn, table, drama_id):
                changes: dict[str, Any] = {}
                for col in cols:
                    val = row[col]
                    if not isinstance(val, str) or not val:
                        continue
                    new_val, n = replace_text(val, rx, repl, None)
                    if n:
                        changes[col] = new_val
                if not changes:
                    continue
                sets = ", ".join(f"{c} = ?" for c in changes)
                conn.execute(
                    f"UPDATE {table} SET {sets} WHERE id = ?",
                    [*changes.values(), row["id"]],
                )
                n_rows += 1
            touched[table] = n_rows

        n_cv = 0
        for row in _latest_content_versions(conn, drama_id):
            raw = row["content_json"] or ""
            new_raw, n = replace_text(raw, rx, repl, None)
            if not n:
                continue
            content = json.loads(new_raw)  # plan 阶段已校验可解析
            new_json = canonical_json(content)
            digest = content_hash(content)
            conn.execute(
                "UPDATE drama_content_version SET content_json = ?, content_hash = ? "
                "WHERE id = ?", (new_json, digest, row["id"]))
            n_cv += 1
        touched["drama_content_version"] = n_cv
        verify = _verify_clean(conn, drama_id, specs)
        if not verify["clean"]:
            raise RenameError(f"替换后仍有旧名残留，回滚：{verify}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "applied_at": datetime.now(UTC).isoformat(),
        "project_id": drama_id, "dry_run": False,
        "rows_touched": touched, "plan": plan, "verify": verify,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_specs(args: argparse.Namespace) -> list[NameRename]:
    if args.preset:
        if args.preset != "w376":
            raise SystemExit(f"未知 preset：{args.preset}")
        return [NameRename(s.old, s.new, dict(s.aliases)) for s in W376_SPECS]
    specs: list[NameRename] = []
    by_old: dict[str, NameRename] = {}
    for item in args.map or []:
        if "=" not in item:
            raise SystemExit(f"--map 需要 OLD=NEW：{item}")
        old, new = item.split("=", 1)
        spec = NameRename(old.strip(), new.strip())
        specs.append(spec)
        by_old[spec.old] = spec
    for item in args.alias or []:
        if "=" not in item:
            raise SystemExit(f"--alias 需要 OLD=NEW：{item}")
        old, new = item.split("=", 1)
        old, new = old.strip(), new.strip()
        target = args.alias_of
        if target:
            if target not in by_old:
                raise SystemExit(f"--alias-of 必须匹配某个 --map 的旧名：{target}")
            by_old[target].aliases[old] = new
        else:
            # 无 --alias-of：给所有规格中的某个名字归到唯一包含它的旧名
            cand = [s for s in specs if old and old in s.old]
            if len(cand) != 1:
                raise SystemExit(f"别名 {old} 归属不唯一，请加 --alias-of OLD")
            cand[0].aliases[old] = new
    if not specs:
        raise SystemExit("必须给 --preset 或至少一个 --map OLD=NEW")
    return specs


def _print_report(report: dict[str, Any]) -> None:
    tag = "DRY-RUN" if report.get("dry_run", True) else "APPLIED"
    print(f"== W376 rename [{tag}] project={report['project_id']} ==")
    for s in report.get("specs", []):
        alias = "，别名 " + "、".join(f"{k}→{v}" for k, v in s["aliases"].items()) \
            if s.get("aliases") else ""
        print(f"  {s['old']} → {s['new']}{alias}")
    print(f"  总替换次数：{report.get('total_replacements', 0)}")
    print(f"  按旧名：{report.get('by_name', {})}")
    print(f"  按字面量：{report.get('by_literal', {})}")
    for table, tree in report.get("tables", {}).items():
        if tree.get("missing"):
            print(f"  [{table}] 表不存在，跳过")
            continue
        if not tree.get("hits"):
            print(f"  [{table}] rows={tree['rows_scanned']} 无变更")
            continue
        print(f"  [{table}] rows={tree['rows_scanned']} changed={tree['rows_changed']} "
              f"hits={tree['hits']}")
        for col, f in tree["fields"].items():
            print(f"      {col}: rows={f['rows']} hits={f['hits']} {f['by_literal']}")
    cv = report.get("content_versions", {})
    if cv:
        print(f"  [drama_content_version] 对象={cv.get('objects')} "
              f"当前版本行={cv.get('rows_latest')} changed={cv.get('rows_latest_changed')} "
              f"hits={cv.get('hits_latest')}")
        print(f"      历史版本行={cv.get('history_rows_untouched')}（不动）"
              f" 其中含旧名行={cv.get('history_rows_with_old')} "
              f"命中={cv.get('history_hits_untouched')}")
    if report.get("collisions"):
        print(f"  冲突：{report['collisions']}")
    print(f"  不动的范围：{report.get('skipped')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="漫剧项目专名确定性重命名（默认 dry-run，不写库）")
    ap.add_argument("--db", default="/root/.novel-tts/data/app.db")
    ap.add_argument("--project-id", required=True)
    ap.add_argument("--preset", choices=["w376"], default=None)
    ap.add_argument("--map", action="append", default=[],
                    help="OLD=NEW（全名），可重复")
    ap.add_argument("--alias", action="append", default=[],
                    help="OLD=NEW（昵称/简称），可重复")
    ap.add_argument("--alias-of", default=None,
                    help="--alias 归属的旧名（默认自动按包含关系推断）")
    ap.add_argument("--apply", action="store_true",
                    help="真正写库（默认只 dry-run）；写前会先备份建议手工做")
    ap.add_argument("--json-out", default=None, help="把完整计划/结果写入 JSON 文件")
    args = ap.parse_args(argv)
    specs = _parse_specs(args)

    if args.apply:
        conn = sqlite3.connect(args.db)
        try:
            result = apply_rename(conn, args.project_id, specs)
        finally:
            conn.close()
        report = result["plan"]
        _print_report(report)
        print(f"  已写入行数：{result['rows_touched']}")
        print(f"  复扫旧名残留：{result['verify']['remaining']} "
              f"clean={result['verify']['clean']}")
        payload = result
    else:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        try:
            report = plan_rename(conn, args.project_id, specs)
        finally:
            conn.close()
        _print_report(report)
        payload = report
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  JSON → {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

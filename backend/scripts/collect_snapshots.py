#!/usr/bin/env python3
"""W255：每日榜单历史快照采集（默认 dry-run，`--apply` 才写库）。

用法：
  python scripts/collect_snapshots.py --db /tmp/app-copy.db
  python scripts/collect_snapshots.py --db /tmp/app-copy.db --apply
  python scripts/collect_snapshots.py --db ... --source hongguo_hot_ai
  python scripts/collect_snapshots.py --db ... --date 2026-12-17
  python scripts/collect_snapshots.py --db ... --json

注意：
- 默认 7 个源：起点月票/新书/分类（catid21）、红果热播 AI 短剧、百度实时热搜、
  爱奇艺漫剧榜（4 子榜）、爱奇艺短剧榜（12 子榜，子榜 id 从页面现取）。
- dry-run 仍会真实抓取（否则无法知道行数），只是不写库。
- `--date` 只标记批次和起点分类榜月份，**不能回填历史页**。
- 403/429 不重试；单源失败只记录，不影响其它源；全部失败 exit 2。
- 生产库只允许先复制到 /tmp 再 `--apply`，本脚本不会替你复制。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.db.models import (  # noqa: E402
    Base,
    InspirationSnapshot,
    InspirationSnapshotRun,
)
from app.services.inspiration.snapshots import (  # noqa: E402
    DEFAULT_TIMEOUT,
    MIN_SOURCE_INTERVAL,
    SourceResult,
    available_source_keys,
    collect_all,
    collect_and_persist,
    local_today,
    summary_dict,
)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="每日榜单历史快照采集（默认 dry-run）")
    p.add_argument("--db", default="data/app.db", help="SQLite 主库路径（apply 时必填且必须已存在）")
    p.add_argument("--source", action="append", default=None,
                   help="只采一个/多个源，可重复或逗号分隔；默认注册表全部源")
    p.add_argument("--date", default=None, help="快照批次日期 YYYY-MM-DD（默认本地今天）")
    p.add_argument("--apply", action="store_true", help="真正写库；不带时只打印 dry-run")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="单源 HTTP 超时秒")
    p.add_argument("--interval", type=float, default=MIN_SOURCE_INTERVAL, help="源间隔秒，默认 1.2")
    p.add_argument("--json", action="store_true", help="额外输出机器可读摘要")
    return p.parse_args(argv)


def _keys(raw: list[str] | None) -> list[str] | None:
    if not raw:
        return None
    keys: list[str] = []
    for item in raw:
        for key in str(item).split(","):
            key = key.strip()
            if key and key not in keys:
                keys.append(key)
    return keys or None


def _print_results(summary: dict, *, applied: bool) -> None:
    print(f"snapshot date: {summary['date']}  mode: {'APPLY' if applied else 'DRY-RUN'}")
    print(f"{'source_key':30s} {'status':7s} {'http':5s} {'ms':>6s} {'rows':>5s} {'list':>5s}  error")
    for item in summary["sources"]:
        print(
            f"{item['source_key']:30s} {item['status']:7s} "
            f"{str(item['http_status'] or '-'):>5s} {str(item['latency_ms'] or '-'):>6s} "
            f"{item['item_count']:>5d} {str(item['list_size'] or '-'):>5s}  "
            f"{item['error'] or ''}"
        )
    print(
        "summary: ok={ok_sources} empty={empty_sources} failed={failed_sources} "
        "rows={planned_rows}".format(**summary)
    )
    if applied:
        print(f"written: {summary['planned_rows']} snapshot rows + "
              f"{summary['source_count']} source-run rows")
    else:
        print(f"dry-run: 未写库；--apply 将写入 {summary['planned_rows']} 行 + "
              f"{summary['source_count']} 条源状态")


def _exit_code(results: list[SourceResult]) -> int:
    if results and all(r.status == "failed" for r in results):
        return 2
    return 0


async def _apply(db_path: Path, summary: dict, results: list[SourceResult]) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            # 只建快照两表；不跑全量 create_all，避免在存量库上意外建别的表。
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[InspirationSnapshot.__table__, InspirationSnapshotRun.__table__],
                )
            )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await collect_and_persist(session, results, dry_run=False)
    finally:
        await engine.dispose()


async def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.date:
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            print(f"非法 --date: {args.date!r}，需要 YYYY-MM-DD", file=sys.stderr)
            return 1
    else:
        day = local_today()
    keys = _keys(args.source)
    available = available_source_keys()
    if keys:
        unknown = [k for k in keys if k not in available]
        if unknown:
            print(f"未知 --source: {', '.join(unknown)}；可用: "
                  f"{', '.join(available)}", file=sys.stderr)
            return 1
    if args.apply:
        db_path = Path(args.db).expanduser()
        if not db_path.is_file():
            print(f"apply 拒绝：数据库不存在 {db_path}（先复制生产库到 /tmp 再执行）",
                  file=sys.stderr)
            return 1

    try:
        results = await collect_all(
            day=day, keys=keys, timeout=args.timeout, interval=args.interval,
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1

    summary = summary_dict(results, dry_run=not args.apply)
    summary["date"] = day.isoformat()
    _print_results(summary, applied=args.apply)
    if args.apply:
        await _apply(Path(args.db).expanduser(), summary, results)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, default=str))
    return _exit_code(results)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

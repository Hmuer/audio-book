#!/usr/bin/env python3
"""产物存储运维 CLI：存量回填 + 对象存储前缀清理（删除失败后的手动重试）。

用法（在仓库根目录执行，用服务同一套 venv 与 NOVEL_TTS_HOME）：

    # 只统计、不上传
    python backend/scripts/artifacts.py backfill --dry-run

    # 真实回填（可中断续跑，重复执行幂等）
    python backend/scripts/artifacts.py backfill

    # 分批，每次最多上传 200 个文件
    python backend/scripts/artifacts.py backfill --limit 200

    # 只回填某一类（chapters / final / sources）
    python backend/scripts/artifacts.py backfill --kinds chapters,final

    # 删除项目/任务后如果对象存储清理失败，按日志里的 kind/id 重试清理
    python backend/scripts/artifacts.py purge --kind project --id <project_id>
    python backend/scripts/artifacts.py purge --kind novel --id <job_id>
    python backend/scripts/artifacts.py purge --kind drama --id <drama_id>

环境：优先使用 `NOVEL_TTS_HOME`（默认 `~/.novel-tts`）下的数据目录与 `.env`，
与 systemd 服务的运行配置保持一致；STORAGE_* 等运行时配置从 app.db 的 app_settings 回填。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _bootstrap_env() -> Path:
    """在导入 backend 之前固定数据目录，避免 CLI 读写仓库下的 ./data。"""
    home = Path(os.environ.get("NOVEL_TTS_HOME") or (Path.home() / ".novel-tts"))
    env_file = home / ".env"
    if env_file.is_file():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file, override=False)
        except Exception:  # noqa: BLE001  .env 读不到不致命，继续用默认值
            pass
    data_dir = home / "data"
    # 与 start.sh 一致：派生的路径优先于 .env 里的旧值
    os.environ["DATA_DIR"] = str(data_dir)
    os.environ["AUDIO_DIR"] = str(data_dir / "audio")
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{data_dir / 'app.db'}"
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    return data_dir


async def _load_runtime_config() -> None:
    """建库并从 app.db 回填运行时配置（STORAGE_* 存在这里，不读会退回 local）。"""
    from backend.app.db.session import init_db
    from backend.app.core.config import (
        _init_persistable_keys,
        load_providers_config_from_disk,
        load_runtime_settings_async,
    )

    await init_db()
    _init_persistable_keys()
    load_providers_config_from_disk()
    await load_runtime_settings_async()


def _print_stats(title: str, stats: dict, *, dry_run: bool) -> None:
    from backend.app.services.backfill import BackfillStats

    total = {"scanned": 0, "skipped": 0, "archived": 0, "failed": 0,
             "missing": 0, "bytes": 0, "elapsed": 0.0}
    print(f"\n== {title} ==")
    for kind, st in stats.items():
        assert isinstance(st, BackfillStats)
        d = st.as_dict()
        for k in total:
            total[k] += d[k]
        action = "待上传" if dry_run else "新归档"
        print(f"  {kind:<9} 扫描 {d['scanned']:>5} | 已归档跳过 {d['skipped']:>5} | "
              f"{action} {d['archived']:>5} | 失败 {d['failed']:>5} | "
              f"本地缺失 {d['missing']:>5} | {d['bytes'] / 1048576:.2f} MiB | "
              f"{d['elapsed']:.1f}s")
    print(f"  {'合计':<8} 扫描 {total['scanned']:>5} | 已归档跳过 {total['skipped']:>5} | "
          f"{'待上传' if dry_run else '新归档'} {total['archived']:>5} | "
          f"失败 {total['failed']:>5} | 本地缺失 {total['missing']:>5} | "
          f"{total['bytes'] / 1048576:.2f} MiB")
    if dry_run:
        print("  （--dry-run：未实际上传，未写入任何 key）")


async def _cmd_backfill(args: argparse.Namespace) -> int:
    from backend.app.services.backfill import run_backfill
    from backend.app.services.storage import get_storage

    await _load_runtime_config()
    storage = get_storage()
    if not storage.archives_remotely:
        print("对象存储未启用（STORAGE_BACKEND=local），无需回填。")
        return 0
    kinds = [k.strip() for k in str(args.kinds).split(",") if k.strip()]
    stats = await run_backfill(kinds=kinds, dry_run=args.dry_run, limit=args.limit)
    _print_stats("存量产物回填" + ("（dry-run）" if args.dry_run else ""), stats,
                 dry_run=args.dry_run)
    return 1 if any(st.failed for st in stats.values()) else 0


async def _cmd_purge(args: argparse.Namespace) -> int:
    from backend.app.services import purge

    await _load_runtime_config()
    handlers = {
        "project": purge.purge_project,
        "novel": purge.purge_novel_job,
        "drama": purge.purge_drama,
    }
    if args.kind not in handlers:
        print(f"未知 kind: {args.kind}（可选 {', '.join(handlers)}）", file=sys.stderr)
        return 2
    res = await handlers[args.kind](args.id)
    print(f"== purge {args.kind}={args.id} ==")
    print(f"  前缀: {', '.join(res.get('prefixes') or [])}")
    print(f"  已删除对象: {res.get('objects', 0)} | 失败前缀: {res.get('failed', 0)}"
          f"{'（未启用对象存储，已跳过）' if res.get('skipped') else ''}")
    return 1 if res.get("failed") else 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="产物存储运维：存量回填 / 前缀清理")
    sub = parser.add_subparsers(dest="command", required=True)

    bf = sub.add_parser("backfill", help="把存量章节正文 / 成稿 / 源文件补传到对象存储")
    bf.add_argument("--dry-run", action="store_true", help="只统计，不上传、不写 key")
    bf.add_argument("--limit", type=int, default=None,
                    help="每类本次最多上传/失败 N 个文件（已归档的不计入，可反复执行推进）")
    bf.add_argument("--kinds", default="chapters,final,sources",
                    help="回填类别，逗号分隔（默认全部）")
    bf.set_defaults(func=_cmd_backfill)

    pg = sub.add_parser("purge", help="按前缀清理对象存储（删除失败后的手动重试）")
    pg.add_argument("--kind", required=True, choices=["project", "novel", "drama"])
    pg.add_argument("--id", required=True, help="项目 / 小说任务 / 漫剧 id")
    pg.set_defaults(func=_cmd_purge)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _bootstrap_env()
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

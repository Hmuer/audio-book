#!/usr/bin/env python3
"""W147 一次性迁移：删除 app_settings 里遗留的敏感凭据明文行。

背景：`S3_ACCESS_KEY` / `S3_SECRET_KEY` 曾可通过设置页写入 app_settings，随每一份库备份
扩散（备份文件权限 644）。改造后敏感凭据**只允许来自 .env / 环境变量**，本脚本负责把
已经落库的明文行清掉。

⚠️ 删除前必须先确认 .env 已提供同名键，否则该值会彻底消失、且**改变运行行为**
（例：S3_ACCESS_KEY 缺失 → 对象存储归档失效）。脚本对「环境未提供」的键默认**拒绝删除**，
需要 `--force` 才强删（强删后请立刻补 .env 并重启）。

用法（部署窗口；在仓库根目录执行，与服务同一套 venv）：

    set -a && . /root/.novel-tts/.env && set +a
    /root/.novel-tts/.venv/bin/python backend/scripts/purge_plaintext_settings.py          # 只体检
    /root/.novel-tts/.venv/bin/python backend/scripts/purge_plaintext_settings.py --apply  # 执行删除

    # 只处理指定键（默认处理所有敏感键）
    ... --keys S3_ACCESS_KEY,S3_SECRET_KEY --apply

删除后如何验证：
    1) sqlite3 "$NOVEL_TTS_HOME/data/app.db" "select key from app_settings where key like '%KEY%' or key like '%SECRET%';"
       → 应只剩非敏感键（如 NARRATOR_VOICE... 不含 KEY/SECRET 的键）；
    2) 重启服务后 GET /api/settings，S3_ACCESS_KEY 应为 `***<末4位>`（说明值来自 .env），
       若是空串则说明 .env 没配上；
    3) 日志不应再出现 `[runtime_settings] app_settings 里仍有 N 个敏感键明文`。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _bootstrap_env() -> Path:
    """与 scripts/artifacts.py 一致：固定数据目录到 NOVEL_TTS_HOME，避免读写仓库 ./data。"""
    home = Path(os.environ.get("NOVEL_TTS_HOME") or (Path.home() / ".novel-tts"))
    env_file = home / ".env"
    if env_file.is_file():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file, override=False)
        except Exception:  # noqa: BLE001  .env 读不到不致命（--keys 仍可检查）
            pass
    data_dir = home / "data"
    os.environ["DATA_DIR"] = str(data_dir)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{data_dir / 'app.db'}"
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    return data_dir


async def purge_sensitive_rows(*, apply: bool = False, force: bool = False,
                               only_keys: set[str] | None = None) -> dict:
    """核心逻辑（可单测）：返回 {"rows": [...], "deleted": [...], "blocked": [...]}。

    - `rows`：命中的敏感键（只给键名与值长度，绝不返回值本身）；
    - `blocked`：环境变量/.env 未提供、默认不删的键（删了会改变运行行为）；
    - `apply=False` 为体检模式，不写库。
    """
    from sqlalchemy import delete, select

    from backend.app.core.config import is_sensitive_setting_key, settings
    from backend.app.db.models import AppSetting
    from backend.app.db.session import get_session_factory

    factory = get_session_factory()
    out: dict = {"rows": [], "deleted": [], "blocked": []}

    async with factory() as s:
        rows = (await s.execute(select(AppSetting.key, AppSetting.value))).all()
        targets: list[tuple[str, str]] = []
        for key, value in rows:
            if not isinstance(key, str) or not is_sensitive_setting_key(key):
                continue
            if only_keys and key.upper() not in only_keys:
                continue
            targets.append((key, str(value or "")))

        for key, raw in targets:
            env_value = str(getattr(settings, key, "") or "").strip()
            covered = bool(env_value)
            out["rows"].append({
                "key": key, "value_len": len(raw), "env_covered": covered,
            })
            if covered or force:
                if apply:
                    await s.execute(delete(AppSetting).where(AppSetting.key == key))
                    out["deleted"].append(key)
            else:
                out["blocked"].append(key)
        if apply and out["deleted"]:
            await s.commit()

        # 删除后再回读一次，给出「还剩什么」的实证
        remaining = [
            k for (k,) in (await s.execute(select(AppSetting.key))).all()
            if isinstance(k, str) and is_sensitive_setting_key(k)
        ]
        out["remaining_after"] = sorted(remaining)
    return out


async def _main_async(args: argparse.Namespace) -> int:
    only = None
    if args.keys:
        only = {k.strip().upper() for k in args.keys.split(",") if k.strip()}
    res = await purge_sensitive_rows(apply=args.apply, force=args.force, only_keys=only)

    if not res["rows"]:
        print("[purge] app_settings 里没有遗留的敏感键明文，无需处理。")
        return 0
    print("[purge] 命中的敏感键（不打印值，只给长度）：")
    for r in res["rows"]:
        print(f"  - {r['key']}  value_len={r['value_len']}  "
              f".env/环境变量已提供={'是' if r['env_covered'] else '否'}")
    if res["blocked"]:
        print("\n[purge] ⛔ 以下键在 .env/环境变量里没有值，默认不删（删了会改变运行行为）：")
        print("        " + ", ".join(res["blocked"]))
        print("        请先把它们写进 .env（部署窗口），再执行 --apply；")
        print("        确需强删可加 --force（强删后必须补 .env 并重启）。")
    if not args.apply:
        print("\n[purge] 体检模式：未修改任何数据。确认无误后加 --apply 执行删除。")
        return 0
    print(f"\n[purge] 已删除 {len(res['deleted'])} 行：{', '.join(res['deleted']) or '（无）'}")
    print(f"[purge] 删除后 app_settings 中仍是敏感键的：{res['remaining_after'] or '（无）'}")
    return 1 if res["blocked"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="删除 app_settings 里遗留的敏感凭据明文行（W147 一次性迁移）",
    )
    parser.add_argument("--apply", action="store_true",
                        help="真正执行删除（默认只体检）")
    parser.add_argument("--force", action="store_true",
                        help="连 .env 未提供的键也删（会改变运行行为，慎用）")
    parser.add_argument("--keys", default="",
                        help="只处理这些键（逗号分隔；默认全部敏感键）")
    args = parser.parse_args(argv)
    _bootstrap_env()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
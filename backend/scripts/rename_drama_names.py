#!/usr/bin/env python3
"""W376：漫剧单项目专名确定性重命名（默认 dry-run，不写生产库）。

用法（上线时由运维执行；先备份！）：
  # 1) 备份（含 -wal/-shm；sqlite3 .backup 最稳）
  sqlite3 /root/.novel-tts/data/app.db ".backup '/root/.novel-tts/data/app.db.bak.w376'"
  # 2) dry-run，看每表每字段计数 / 冲突 / 旧名残留（只读，不改库）
  /root/.novel-tts/.venv/bin/python scripts/rename_drama_names.py \
      --db /root/.novel-tts/data/app.db \
      --project-id 59ee841678014b01bcc448109e0fb9b2 --preset w376 \
      --json-out /opt/audio-book/verify/w376/dry_run.json
  # 3) 确认 dry-run 无冲突后 apply（单事务；写完自动复扫旧名残留）
  /root/.novel-tts/.venv/bin/python scripts/rename_drama_names.py \
      --db /root/.novel-tts/data/app.db \
      --project-id 59ee841678014b01bcc448109e0fb9b2 --preset w376 --apply \
      --json-out /opt/audio-book/verify/w376/apply.json
  # 4) 复判：再跑一次 dry-run，total_replacements 应为 0
  # 5) 复判 30 集 precheck（persisted 视图）+ 专名闸门对 4 个新名 0 命中

也可不用 preset，显式给：
  --map 林晚=林窈 --map 苏小满=苏小禾 --map 周叙=周宥 --map 苏曼=苏沅 \
  --alias 晚晚=窈窈 --alias 小满=小禾
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.drama.rename_names import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

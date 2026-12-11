"""W145：分段缓存 GC 时间戳路径回归测试。

根因：`services/build.py` 曾在**模块导入时**调用 `_run_seg_cache_gc_if_needed()`；
未加载运行时配置的进程（脚本/测试，cwd 在仓库内）会把 `AUDIO_DIR` 回退成相对
`data/audio`，于是把 `.seg_cache_gc_ts` 写进工作目录。这里锁定两条防线：
1) 导入模块不再产生任何 GC 副作用；2) 相对 AUDIO_DIR 一律跳过 GC。
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from backend.app.core.config import settings
from backend.app.services import build

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_relative_audio_dir_skips_gc(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "AUDIO_DIR", Path("data/audio"))
    with caplog.at_level(logging.WARNING):
        build._run_seg_cache_gc_if_needed(force=True)
    assert not (tmp_path / "data" / "audio" / ".seg_cache_gc_ts").exists()
    assert "不是绝对路径" in caplog.text


def test_absolute_audio_dir_still_collects(tmp_path, monkeypatch):
    audio_dir = tmp_path / "isolated_audio"
    audio_dir.mkdir()
    monkeypatch.setattr(settings, "AUDIO_DIR", audio_dir)
    build._run_seg_cache_gc_if_needed(force=True)
    assert (audio_dir / ".seg_cache_gc_ts").is_file()


def test_import_build_has_no_gc_side_effect(tmp_path):
    """子进程用默认配置（无 DATA_DIR/AUDIO_DIR）从临时 cwd 导入 build：
    不得在 cwd 下创建 data/audio/.seg_cache_gc_ts。"""
    env = os.environ.copy()
    for key in ("DATA_DIR", "AUDIO_DIR", "DATABASE_URL", "STORAGE_BACKEND",
                "INSPIRATION_ENABLED"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", "import backend.app.services.build"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    # autouse fixture 已建好 tmp_path/data/audio；旧代码会在导入时往里写时间戳
    assert not (tmp_path / "data" / "audio" / ".seg_cache_gc_ts").exists()


def test_no_module_level_gc_call_left_in_source():
    source = (REPO_ROOT / "backend" / "app" / "services" / "build.py").read_text(
        encoding="utf-8")
    for line in source.splitlines():
        assert not line.startswith("_run_seg_cache_gc_if_needed("), \
            "build.py 不得再有模块级 GC 调用（导入副作用）"
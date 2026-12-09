"""W71：LibTV CLI 图片/视频通道（fake CLI，离线）。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path

import pytest

from backend.app.ai.image_context import media_gen_context
from backend.app.ai.providers.libtv_cli import LibTVCliError, run_libtv
from backend.app.ai.providers.libtv_image import LibTVImageProvider
from backend.app.db.models import DramaProject

_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

_FAKE = r'''#!/usr/bin/env python3
import base64, json, os, pathlib, sys, time
args = sys.argv[1:]
log = os.environ.get("FAKE_LIBTV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")
mode = os.environ.get("FAKE_LIBTV_MODE", "ok")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
if mode == "fail":
    sys.stderr.write("boom: unauthorized 10001"); sys.exit(3)
if args[:2] == ["project", "create"]:
    print(json.dumps({"status": "success", "uuid": "a" * 32})); sys.exit(0)
if args[:2] == ["project", "list"]:
    name = args[args.index("--name") + 1]
    print(json.dumps({"projectMetaList": [{"name": name, "uuid": "a" * 32}]}, ensure_ascii=False)); sys.exit(0)
if args[:2] == ["account", "info"]:
    print(json.dumps({"activeAccount": {"memberAccount": {"effective": True}}})); sys.exit(0)
if args[:2] == ["node", "create"]:
    if mode == "sleep":
        time.sleep(5)
    print(json.dumps({"status": "success", "node": args[2]}, ensure_ascii=False)); sys.exit(0)
if args and args[0] == "download":
    out = pathlib.Path(args[args.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
    node = args[args.index("-n") + 1]
    if "vid" in node:
        (out / (node + ".mp4")).write_bytes(b"FAKEMP4")
    else:
        (out / (node + ".png")).write_bytes(PNG)
    sys.exit(0)
if args and args[0] == "upload":
    sys.exit(0)
sys.exit(0)
'''


@pytest.fixture()
def fake_cli(tmp_path, monkeypatch):
    path = tmp_path / "libtv"
    path.write_text(_FAKE, encoding="utf-8")
    path.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_LIBTV_LOG", str(log))
    monkeypatch.setenv("FAKE_LIBTV_MODE", "ok")
    from backend.app.core.config import settings
    monkeypatch.setattr(settings, "LIBTV_CLI_PATH", str(path))
    monkeypatch.setattr(settings, "DRAMA_IMAGE_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(settings, "LIBTV_IMAGE_MODEL", "General Image 3")
    monkeypatch.setattr(settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(settings, "LIBTV_IMAGE_TIMEOUT_SECONDS", 30)
    return log


def _calls(log: Path) -> list[list[str]]:
    if not log.is_file():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]


async def _seed_project(db_session, pid="dlibtv"):
    db_session.add(DramaProject(id=pid, title="工科状元 EP1"))
    await db_session.commit()
    return pid


@pytest.mark.asyncio
async def test_image_provider_factory_and_generate_with_refs(
    _isolate_data_dir, db_session, fake_cli,
):
    from backend.app.ai.factory import get_image_provider

    pid = await _seed_project(db_session)
    with media_gen_context(drama_id=pid, request_key="shot_1"):
        provider = get_image_provider()
    assert isinstance(provider, LibTVImageProvider)
    assert provider.supports_ref_images() is True
    assert provider.ref_image_channel() == "libtv"

    prompt = '中文提示 "引号" {{Node 7}}'
    data = await provider.generate(
        prompt, aspect_ratio="9:16", ref_images=[_PNG_1PX, _PNG_1PX],
    )
    assert data.startswith(b"\x89PNG")

    calls = _calls(fake_cli)
    names = [c[0] for c in calls]
    assert names.count("project") == 1, "首次创建画布且只创建一次"
    assert names.count("upload") == 2
    node_calls = [c for c in calls if c[:2] == ["node", "create"]]
    assert len(node_calls) == 1
    args = node_calls[0]
    assert "-p" in args and args[args.index("-p") + 1] == "a" * 32
    assert "--prompt" in args and args[args.index("--prompt") + 1] == prompt
    assert "-s" in args and "model=General Image 3" in args
    assert "ratio=9:16" in args
    lefts = [args[i + 1] for i, a in enumerate(args) if a == "--left"]
    assert len(lefts) == 2
    dl = [c for c in calls if c and c[0] == "download"][0]
    assert "--watermark" in dl and dl[dl.index("--watermark") + 1] == "false"
    # 项目 UUID 已回写
    db_session.expire_all()
    row = await db_session.get(DramaProject, pid)
    assert row.libtv_project_uuid == "a" * 32


@pytest.mark.asyncio
async def test_project_mapping_is_idempotent(_isolate_data_dir, db_session, fake_cli):
    pid = await _seed_project(db_session, "dlibtv2")
    from backend.app.ai.providers.libtv_cli import ensure_project_uuid

    first = await ensure_project_uuid(pid)
    second = await ensure_project_uuid(pid)
    assert first == second == "a" * 32
    creates = [c for c in _calls(fake_cli) if c[:2] == ["project", "create"]]
    assert len(creates) == 1


@pytest.mark.asyncio
async def test_cli_nonzero_exit_becomes_chinese_error(
    _isolate_data_dir, db_session, fake_cli, monkeypatch,
):
    monkeypatch.setenv("FAKE_LIBTV_MODE", "fail")
    pid = await _seed_project(db_session, "dlibtv3")
    provider = LibTVImageProvider("General Image 3", drama_id=pid, request_key="x")
    with pytest.raises(LibTVCliError) as ei:
        await provider.generate("x", aspect_ratio="9:16")
    msg = str(ei.value)
    assert "LibTV" in msg and "boom" in msg


@pytest.mark.asyncio
async def test_cli_timeout_kills_process(_isolate_data_dir, db_session, fake_cli, monkeypatch):
    from backend.app.core.config import settings

    pid = await _seed_project(db_session, "dlibtv4")
    db_session.expire_all()
    row = await db_session.get(DramaProject, pid)
    row.libtv_project_uuid = "a" * 32
    await db_session.commit()
    monkeypatch.setenv("FAKE_LIBTV_MODE", "sleep")
    monkeypatch.setattr(settings, "LIBTV_IMAGE_TIMEOUT_SECONDS", 1)
    provider = LibTVImageProvider("General Image 3", drama_id=pid, request_key="x")
    with pytest.raises(LibTVCliError) as ei:
        await provider.generate("x", aspect_ratio="9:16")
    assert "超时" in str(ei.value)


@pytest.mark.asyncio
async def test_cover_without_drama_context_falls_back(
    _isolate_data_dir, fake_cli,
):
    from backend.app.ai.factory import get_image_provider

    # 无 media_gen_context 时不能返回 LibTV provider（封面继续走 HTTP 通道/None）
    provider = get_image_provider()
    assert not isinstance(provider, LibTVImageProvider)


@pytest.mark.asyncio
async def test_video_provider_submit_poll_download(_isolate_data_dir, db_session, fake_cli):
    from backend.app.ai.factory import get_video
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider

    pid = await _seed_project(db_session, "dlibtv5")
    from backend.tests.test_image_provider_url import _png

    frame = Path(str(fake_cli.parent / "frame.png"))
    frame.write_bytes(_png(72, 128))
    with media_gen_context(drama_id=pid, request_key="ep1"):
        provider = get_video()
    assert isinstance(provider, LibTVVideoProvider)

    task_id = await provider.submit(
        "工科状元，金殿复试", image_path=str(frame), seconds=5, idem_key="k1",
    )
    state = None
    for _ in range(100):
        state = await provider.poll(task_id)
        if state["status"] in ("ready", "failed", "gone"):
            break
        await asyncio.sleep(0.05)
    assert state is not None and state["status"] == "ready", state

    dest = fake_cli.parent / "video_out"
    path = await provider.download(task_id, str(dest), filename="shot_1.mp4")
    assert Path(path).is_file() and Path(path).read_bytes() == b"FAKEMP4"
    node = [c for c in _calls(fake_cli) if c[:2] == ["node", "create"]][0]
    assert "model=HappyWan" in node and "duration=5" in node and "ratio=9:16" in node


def test_libtv_migration_adds_project_column(tmp_path):
    from sqlalchemy import create_engine, text

    from backend.app.db import session as sessmod

    db = tmp_path / "legacy2.db"
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drama_projects ("
            "id VARCHAR(64) PRIMARY KEY, title VARCHAR(256), "
            "source_inspiration_id INTEGER)"
        ))
        conn.execute(text("INSERT INTO drama_projects (id, title) VALUES ('p1', 't')"))
        sessmod._migrate_existing_sync(conn)
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(drama_projects)")).fetchall()}
        assert "libtv_project_uuid" in cols
    eng.dispose()


def test_libtv_settings_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    expect = {
        "DRAMA_IMAGE_PROVIDER": "str",
        "DRAMA_VIDEO_PROVIDER": "str",
        "LIBTV_CLI_PATH": "str",
        "LIBTV_IMAGE_MODEL": "str",
        "LIBTV_VIDEO_MODEL": "str",
        "LIBTV_IMAGE_TIMEOUT_SECONDS": "int",
        "LIBTV_VIDEO_TIMEOUT_SECONDS": "int",
    }
    for key, typ in expect.items():
        assert key in _EDITABLE_SETTINGS, key
        assert _EDITABLE_SETTINGS[key][0] == typ, key
        assert _EDITABLE_SETTINGS[key][1] == "AI漫剧", key
    assert settings.DRAMA_IMAGE_PROVIDER == "magpie"
    assert settings.DRAMA_VIDEO_PROVIDER == "magpie"


def test_fit_ref_pads_dark_color():
    """参考图补边必须是 #141619（白边会污染暗场）。真实 ffmpeg 取样验证。"""
    import subprocess

    from backend.app.services.drama.util import fit_image_to
    from backend.tests.test_image_provider_url import _png

    white = _png(8, 8, rgb=(255, 255, 255))
    out = fit_image_to(white, 72, 128)
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0",
         "-vf", "crop=1:1:36:0,format=rgb24", "-f", "rawvideo", "pipe:1"],
        input=out, capture_output=True, timeout=30,
    )
    assert proc.returncode == 0 and len(proc.stdout) >= 3
    r, g, b = proc.stdout[:3]
    assert abs(r - 0x14) <= 2 and abs(g - 0x16) <= 2 and abs(b - 0x19) <= 2, (r, g, b)

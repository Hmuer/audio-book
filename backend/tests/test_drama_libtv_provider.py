"""W71：LibTV CLI 图片/视频通道（fake CLI，离线）。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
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
state_dir = pathlib.Path(os.environ["FAKE_LIBTV_STATE"]) if os.environ.get("FAKE_LIBTV_STATE") else None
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
    if os.environ.get("FAKE_LIBTV_ACCOUNT_FAIL") == "1":
        sys.stderr.write("HTTP 401 unauthorized"); sys.exit(3)
    print(json.dumps({"user": {"uuid": "u1"}, "activeAccount": {"memberAccount": {"effective": True}}})); sys.exit(0)
if args and args[0] == "upload":
    sys.exit(0)

def state_path(node):
    return state_dir / (node + ".json")

if args[:2] == ["node", "create"]:
    if mode == "sleep":
        time.sleep(5)
    node = args[2]
    if state_dir is not None and "-t" in args and args[args.index("-t") + 1] == "video":
        state_dir.mkdir(parents=True, exist_ok=True)
        state_path(node).write_text(json.dumps({
            "nodeKey": "v-" + node[-8:], "nodeType": "video", "name": node,
            "data": {"name": node, "nodeType": "video", "url": []},
        }, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"status": "success", "node": node}, ensure_ascii=False)); sys.exit(0)

if args and args[0] == "node" and len(args) >= 2 and args[1] not in ("create", "list", "delete"):
    node = args[1]
    if state_dir is None or not state_path(node).is_file():
        sys.stderr.write("节点不存在：" + node); sys.exit(3)
    data = json.loads(state_path(node).read_text(encoding="utf-8"))
    if "--run" in args:
        if os.environ.get("FAKE_LIBTV_NO_TASKINFO") == "1":
            sys.exit(0)
        sleep = float(os.environ.get("FAKE_LIBTV_RUN_SLEEP", "0"))
        if sleep:
            time.sleep(sleep)
        st = int(os.environ.get("FAKE_LIBTV_RUN_STATUS", "2"))
        ti = {"taskId": "t1", "loading": st in (0, 1), "status": st, "progressPercent": 100 if st == 2 else 40}
        if st in (3, 4):
            ti["failedReason"] = "上游失败"
        data["data"]["taskInfo"] = ti
        if st == 2:
            data["data"]["url"] = ["https://example.com/fake.mp4"]
            data["data"]["taskResult"] = json.dumps({"videos": [{"originalPath": "https://example.com/fake.mp4"}]})
        state_path(node).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"status": "success", "taskInfo": ti}, ensure_ascii=False)); sys.exit(0)
    print(json.dumps(data, ensure_ascii=False)); sys.exit(0)

if args and args[0] == "download":
    out = pathlib.Path(args[args.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
    node = args[args.index("-n") + 1]
    if "vid" in node:
        (out / (node + ".mp4")).write_bytes(b"FAKEMP4")
    else:
        (out / (node + ".png")).write_bytes(PNG)
    sys.exit(0)
sys.exit(0)
'''



@pytest.fixture()
def fake_cli(tmp_path, monkeypatch):
    path = tmp_path / "libtv"
    path.write_text(_FAKE, encoding="utf-8")
    path.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("FAKE_LIBTV_LOG", str(log))
    monkeypatch.setenv("FAKE_LIBTV_STATE", str(state))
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
    # 真实 schema 字段是 resolution；传 quality 不会生效（CLI 不认该字段）
    assert "resolution=1K" in args and "quality=1K" not in args
    lefts = [args[i + 1] for i, a in enumerate(args) if a == "--left"]
    assert len(lefts) == 2
    # 契约：带参考图入边必须显式 modeType=image2image（CLI 校验，64eac9a 实测）。
    # 没有该断言时，重构丢掉 -s modeType=image2image 后单测仍全绿、真实生成必挂。
    assert "modeType=image2image" in args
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
async def _wait_final(provider, task_id: str, tries: int = 200) -> dict:
    state: dict = {"status": "pending"}
    for _ in range(tries):
        state = await provider.poll(task_id)
        if state["status"] in ("ready", "failed", "gone"):
            return state
        await asyncio.sleep(0.03)
    return state


def _video_task_id(node: str, created: int | None = None) -> str:
    return f"libtv:{'a' * 32}:{node}:{int(created if created is not None else time.time())}"


@pytest.mark.asyncio
async def test_video_submit_creates_node_without_run_then_poll_ready(
    _isolate_data_dir, db_session, fake_cli,
):
    from backend.app.ai.factory import get_video
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider
    from backend.tests.test_image_provider_url import _png

    pid = await _seed_project(db_session, "dlibtv5")
    frame = Path(str(fake_cli.parent / "frame.png"))
    frame.write_bytes(_png(72, 128))
    with media_gen_context(drama_id=pid, request_key="ep1"):
        provider = get_video()
    assert isinstance(provider, LibTVVideoProvider)

    task_id = await provider.submit(
        "工科状元，金殿复试", image_path=str(frame), seconds=5, idem_key="k1",
    )
    assert task_id.startswith("libtv:") and task_id.count(":") == 3
    node_name = task_id.split(":")[2]

    calls = _calls(fake_cli)
    create = [c for c in calls if c[:2] == ["node", "create"]][0]
    # 真实命令字面断言：只建节点，不 run；低画质 + 首帧模式
    assert "--run" not in create
    assert "model=HappyWan" in create
    assert "duration=5" in create and "ratio=9:16" in create
    assert "resolution=480P" in create
    assert "modeType=frames2video" in create and "--left" in create
    assert "-p" in create and create[create.index("-p") + 1] == "a" * 32

    # 等后台触发；触发命令必须是对已建节点的 node <名> --run
    run_call = None
    for _ in range(200):
        for c in _calls(fake_cli):
            if c[:2] == ["node", node_name] and "--run" in c:
                run_call = c
                break
        if run_call:
            break
        await asyncio.sleep(0.03)
    assert run_call == ["node", node_name, "-p", "a" * 32, "--run"]

    state = await _wait_final(provider, task_id)
    assert state["status"] == "ready", state

    # 模拟服务重启：新 provider 实例、无任何内存状态，仍能从画布恢复 ready
    fresh = LibTVVideoProvider("HappyWan", drama_id=pid)
    assert (await fresh.poll(task_id))["status"] == "ready"

    dest = fake_cli.parent / "video_out"
    path = await provider.download(task_id, str(dest), filename="shot_1.mp4")
    assert Path(path).is_file() and Path(path).read_bytes() == b"FAKEMP4"


@pytest.mark.asyncio
async def test_video_poll_reads_canvas_status(_isolate_data_dir, fake_cli, monkeypatch):
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider

    state_dir = Path(os.environ["FAKE_LIBTV_STATE"])
    node = "ab_vid_status"
    (state_dir / f"{node}.json").write_text(json.dumps({
        "nodeKey": "v-x", "data": {"url": [], "taskInfo": {
            "taskId": "t1", "loading": True, "status": 1, "progressPercent": 40,
        }},
    }), encoding="utf-8")
    provider = LibTVVideoProvider("HappyWan")
    state = await provider.poll(_video_task_id(node))
    assert state["status"] == "rendering" and state.get("progress") == 40

    (state_dir / f"{node}.json").write_text(json.dumps({
        "nodeKey": "v-x", "data": {"url": [], "taskInfo": {
            "taskId": "t1", "loading": False, "status": 4, "failedReason": "",
        }},
    }), encoding="utf-8")
    failed = await provider.poll(_video_task_id(node))
    assert failed["status"] == "failed" and "超时" in failed["error"]


@pytest.mark.asyncio
async def test_video_missing_node_is_gone(_isolate_data_dir, fake_cli):
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider

    provider = LibTVVideoProvider("HappyWan")
    state = await provider.poll(_video_task_id("does_not_exist"))
    assert state["status"] == "gone" and "不存在" in state["error"]


@pytest.mark.asyncio
async def test_video_no_taskinfo_retriggers_after_grace(_isolate_data_dir, fake_cli):
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider

    state_dir = Path(os.environ["FAKE_LIBTV_STATE"])
    node = "ab_vid_retrigger"
    (state_dir / f"{node}.json").write_text(json.dumps({
        "nodeKey": "v-y", "data": {"url": []},
    }), encoding="utf-8")
    provider = LibTVVideoProvider("HappyWan")
    task_id = _video_task_id(node, created=time.time() - 300)
    first = await provider.poll(task_id)
    assert first["status"] == "rendering"
    state = await _wait_final(provider, task_id)
    assert state["status"] == "ready", state
    runs = [c for c in _calls(fake_cli) if c[:2] == ["node", node] and "--run" in c]
    assert runs, "宽限期后应补触发 --run"


@pytest.mark.asyncio
async def test_probe_login_failure_is_chinese(_isolate_data_dir, fake_cli, monkeypatch):
    from backend.app.ai.providers.libtv_cli import LibTVCliError, probe_login

    monkeypatch.setenv("FAKE_LIBTV_ACCOUNT_FAIL", "1")
    with pytest.raises(LibTVCliError) as ei:
        await probe_login()
    assert "登录态探针失败" in str(ei.value)


@pytest.mark.asyncio
async def test_video_stage_calls_probe(_isolate_data_dir, fake_cli, monkeypatch):
    from backend.app.ai.providers.libtv_cli import LibTVCliError
    from backend.app.services.drama import video as video_mod

    async def _boom():
        raise LibTVCliError("HTTP 401 unauthorized")

    monkeypatch.setattr(
        "backend.app.ai.providers.libtv_cli.probe_login", _boom,
    )
    with pytest.raises(LibTVCliError):
        await video_mod._probe_libtv_login_if_needed()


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
        "LIBTV_IMAGE_QUALITY": "str",
        "LIBTV_VIDEO_RESOLUTION": "str",
        "LIBTV_IMAGE_TIMEOUT_SECONDS": "int",
        "LIBTV_VIDEO_TIMEOUT_SECONDS": "int",
    }
    for key, typ in expect.items():
        assert key in _EDITABLE_SETTINGS, key
        assert _EDITABLE_SETTINGS[key][0] == typ, key
        assert _EDITABLE_SETTINGS[key][1] == "AI漫剧", key
    assert settings.DRAMA_IMAGE_PROVIDER == "magpie"
    assert settings.DRAMA_VIDEO_PROVIDER == "magpie"
    assert settings.LIBTV_IMAGE_QUALITY == "1K"
    assert settings.LIBTV_VIDEO_RESOLUTION == "480P"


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

"""W77：LibTV Seed Audio TTS provider（fake CLI 离线）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.app.ai.image_context import media_gen_context
from backend.app.ai.providers.libtv_cli import LibTVCliError
from backend.app.ai.providers.libtv_tts import (
    LibTVTTSProvider, map_voice_id,
)
from backend.app.db.models import DramaProject

_FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, wave
args = sys.argv[1:]
log = os.environ.get("FAKE_LIBTV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")
mode = os.environ.get("FAKE_LIBTV_MODE", "ok")
if mode == "fail":
    sys.stderr.write("boom: unauthorized 10001"); sys.exit(3)
if args[:2] == ["project", "create"]:
    print(json.dumps({"status": "success", "uuid": "a" * 32})); sys.exit(0)
if args[:2] == ["project", "list"]:
    name = args[args.index("--name") + 1]
    print(json.dumps({"projectMetaList": [{"name": name, "uuid": "a" * 32}]}, ensure_ascii=False)); sys.exit(0)
if args[:2] == ["account", "info"]:
    print(json.dumps({"user": {"uuid": "u1"},
                      "activeAccount": {"memberAccount": {"effective": True}}})); sys.exit(0)
if args[:2] == ["node", "create"]:
    print(json.dumps({"status": "success", "node": args[2]}, ensure_ascii=False)); sys.exit(0)
if args and args[0] == "download":
    out = pathlib.Path(args[args.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
    node = args[args.index("-n") + 1]
    path = out / (node + ".wav")
    w = wave.open(str(path), "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(44100)
    w.writeframes(b"\0\0" * int(0.5 * 44100))
    w.close()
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
    monkeypatch.setattr(settings, "LIBTV_TTS_TIMEOUT_SECONDS", 60)
    return log


def _calls(log: Path) -> list[list[str]]:
    if not log.is_file():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]


async def _seed_project(db_session, pid="dtts"):
    db_session.add(DramaProject(id=pid, title="配音测试"))
    await db_session.commit()
    return pid


def _node_create(calls) -> list[str]:
    return [c for c in calls if c[:2] == ["node", "create"]][0]


def test_voice_mapping_by_f0_gradient():
    assert map_voice_id("libtv_v_seed15_original_23") == "libtv_v_seed15_original_23"
    assert map_voice_id("libtv:libtv_v_seed15_original_15") == "libtv_v_seed15_original_15"
    # 老年男声 → 最低 F0 的 12
    assert map_voice_id("Chinese (Mandarin)_Humorous_Elder") == "libtv_v_seed15_original_12"
    assert map_voice_id("minimax:Chinese (Mandarin)_Humorous_Elder") == "libtv_v_seed15_original_12"
    # 少年 → 13/15；成熟中年 → 11/14
    assert map_voice_id("Chinese (Mandarin)_Pure-hearted_Boy") == "libtv_v_seed15_original_13"
    assert map_voice_id("Chinese (Mandarin)_Gentleman") == "libtv_v_seed15_original_14"
    # 未知女声/男声兜底
    assert map_voice_id("Unknown_Female_Voice") == "libtv_v_seed15_original_24"
    assert map_voice_id("Unknown_Male_Voice") == "libtv_v_seed15_original_11"


@pytest.mark.asyncio
async def test_synthesize_command_and_duration(_isolate_data_dir, db_session, fake_cli):
    pid = await _seed_project(db_session)
    with media_gen_context(drama_id=pid, request_key="tts_1"):
        provider = LibTVTTSProvider()
        mp3, duration_ms = await provider.synthesize_to_bytes(
            "你好世界，今天复试", "Chinese (Mandarin)_Humorous_Elder",
            emotion="angry", speed=0.9, pitch=-3,
        )

    assert isinstance(mp3, bytes) and len(mp3) > 1000
    # ffprobe 实测约 500ms（fake 写 0.5s wav）
    assert 300 <= duration_ms <= 900, duration_ms

    args = _node_create(_calls(fake_cli))
    assert "-t" in args and args[args.index("-t") + 1] == "audio"
    assert "model=Seed Audio 1.5" in args
    # 关键：默认 1 是纯音乐，必须显式 0 才出人声
    assert "force_instrumental=0" in args
    assert "language=zh" in args
    assert "voiceCard=libtv_v_seed15_original_12" in args  # 老年映射
    assert "expression=丰富" in args
    assert "speech_rate=-10" in args
    assert "pitch_rate=-3" in args
    assert "--prompt" in args and args[args.index("--prompt") + 1] == "你好世界，今天复试"
    assert "--run" in args
    assert "-p" in args and args[args.index("-p") + 1] == "a" * 32
    dl = [c for c in _calls(fake_cli) if c and c[0] == "download"][0]
    assert "--watermark" in dl and dl[dl.index("--watermark") + 1] == "false"


@pytest.mark.asyncio
async def test_nonzero_exit_becomes_chinese_error(
    _isolate_data_dir, db_session, fake_cli, monkeypatch,
):
    monkeypatch.setenv("FAKE_LIBTV_MODE", "fail")
    pid = await _seed_project(db_session, "dtts_fail")
    with media_gen_context(drama_id=pid, request_key="tts_2"):
        provider = LibTVTTSProvider()
        with pytest.raises(LibTVCliError) as ei:
            await provider.synthesize_to_bytes("台词", "libtv_v_seed15_original_11")
    msg = str(ei.value)
    assert "LibTV" in msg and "boom" in msg


@pytest.mark.asyncio
async def test_list_voices_48_with_known_genders():
    provider = LibTVTTSProvider()
    voices = await provider.list_voices()
    assert len(voices) == 48
    assert voices[0]["id"] == "libtv_v_seed15_original_01"
    assert voices[10]["gender"] == "male"
    assert voices[20]["gender"] == "female"
    assert all(v["id"].startswith("libtv_v_seed15_original_") for v in voices)


def test_registry_routes_settings_tts_provider_libtv(monkeypatch):
    from backend.app.ai import factory
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "TTS_PROVIDER", "libtv")
    monkeypatch.setattr(factory, "_tts_instance", None)
    monkeypatch.setattr(factory, "_tts_instances", {})
    monkeypatch.setattr(factory, "_tts_default_instance", None)
    tts = factory.get_tts()
    assert isinstance(tts, LibTVTTSProvider)
    assert tts.provider == "libtv"
    assert factory._resolve_provider_name(None) == "libtv"


def test_registry_has_libtv_entry():
    from backend.app.ai.factory import TTSRegistry

    assert "libtv" in TTSRegistry and TTSRegistry["libtv"][0] == "libtv"

def test_tts_timeout_setting_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["LIBTV_TTS_TIMEOUT_SECONDS"][0] == "int"
    assert _EDITABLE_SETTINGS["LIBTV_TTS_TIMEOUT_SECONDS"][1] == "AI漫剧"
    assert settings.LIBTV_TTS_TIMEOUT_SECONDS == 600

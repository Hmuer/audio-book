"""W229：场景数据闸门（付费出图前的 L0 阻断 / L1 只告警）。

全部离线：不调 provider、不生成媒体、不花钱。覆盖：
- 纯函数规则：off 不判；L0 五类；L1 四类；未知模式按 off；
- 单镜生成：block 模式在付费前拦下（provider 0 次调用、落 failed、写 scene_gate）；
  warn 模式只记录照常出图；off 模式不写 scene_gate；
- 整集批量：批前逐镜判一次，block 模式整批不进上游（0 次调用）。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import scene_gate

DRAMA = "d_w229"
EP = "ep_w229"


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 64, h: int = 114, rgb=(90, 120, 160)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _scene(**kw) -> dict:
    base = {"id": 100, "name": "齐衍的破屋小院", "kind": "scene",
            "has_image": True, "status": "ready"}
    base.update(kw)
    return base


def _entry(source: str, asset_id=None, status="ready", index=1) -> dict:
    return {"source": source, "asset_id": asset_id, "status": status,
            "prompt_index": index}


# ------------------------------------------------------------------ 纯规则 --

def test_off_mode_still_judges_every_problem():
    """W234：off 只是「不影响流程」，检测照做（页面要能看到问题镜）。"""
    issues = scene_gate.evaluate(
        mode="off", scene_asset_id=None, manifest=[], scene_desc="画外传来声音，孤峰石台那边有回应",
        other_scene_names=["孤峰石台"], ref_limit=4, truncated=True,
    )
    rules = {i["rule"] for i in issues}
    assert {"sg_scene_unbound", "sg_offscreen_words",
            "sg_desc_other_scene"} <= rules


def test_unknown_mode_falls_back_to_off():
    assert scene_gate.normalize_mode("BLOCK") == "block"
    assert scene_gate.normalize_mode("banana") == "off"
    assert scene_gate.normalize_mode("") == "off"
    assert scene_gate.is_known_mode("banana") is False


def test_l0_scene_unbound():
    issues = scene_gate.evaluate(mode="block", scene_asset_id=None)
    assert [i["rule"] for i in issues] == ["sg_scene_unbound"]
    assert issues[0]["kind"] == "L0"


def test_l0_scene_missing_and_not_scene_and_no_image():
    missing = scene_gate.evaluate(mode="block", scene_asset_id=999, scene_asset=None)
    assert [i["rule"] for i in missing] == ["sg_scene_missing"]

    wrong_kind = scene_gate.evaluate(
        mode="block", scene_asset_id=10,
        scene_asset=_scene(id=10, name="齐衍", kind="character"))
    assert [i["rule"] for i in wrong_kind] == ["sg_scene_not_scene"]

    no_image = scene_gate.evaluate(
        mode="block", scene_asset_id=100,
        scene_asset=_scene(has_image=False, status="draft"))
    assert [i["rule"] for i in no_image] == ["sg_scene_no_image"]


def test_l0_multi_space_from_manifest_entries():
    manifest = [_entry("character", 10, index=1), _entry("scene", 100, index=2),
                _entry("scene", 101, index=3)]
    issues = scene_gate.evaluate(
        mode="block", scene_asset_id=100, scene_asset=_scene(), manifest=manifest)
    assert [i["rule"] for i in issues] == ["sg_multi_space"]
    assert issues[0]["kind"] == "L0"

    # 同一场景资产出现两次不算跨空间
    same = [_entry("scene", 100, index=1), _entry("scene", 100, index=2)]
    assert scene_gate.evaluate(
        mode="block", scene_asset_id=100, scene_asset=_scene(), manifest=same) == []


def test_l0_ref_bad_status():
    manifest = [_entry("character", 10, status="draft", index=1),
                _entry("scene", 100, status="ready", index=2)]
    issues = scene_gate.evaluate(
        mode="block", scene_asset_id=100, scene_asset=_scene(), manifest=manifest)
    assert [i["rule"] for i in issues] == ["sg_ref_bad_status"]


def test_l1_rules_never_emit_l0():
    manifest = [_entry("character", 10, index=1), _entry("character", 12, index=2),
                _entry("scene", 100, index=3), _entry("scene", 100, index=4)]
    issues = scene_gate.evaluate(
        mode="block", scene_asset_id=100, scene_asset=_scene(), manifest=manifest,
        asset_ids=[10, 12], character_names={10: "齐衍", 12: "沈砺"},
        scene_characters={10}, scene_desc="另一端慕真人在孤峰石台听见回音，画外音",
        other_scene_names=["孤峰石台"], ref_limit=2, truncated=True,
    )
    rules = {i["rule"] for i in issues}
    assert rules == {"sg_desc_other_scene", "sg_offscreen_character",
                     "sg_offscreen_words", "sg_ref_truncated"}
    assert all(i["kind"] == "L1" for i in issues)


# ------------------------------------------------------------ 单镜生成接线 --

class _Image:
    provider = "libtv"
    model = "General Image 3"

    def __init__(self, frames=None):
        self.frames = list(frames or [_png()])
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        return self.frames[min(self.calls - 1, len(self.frames) - 1)]


async def _seed(shots: list[dict]) -> dict:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=DRAMA, owner_user_id=1, title="w229",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=EP, owner_user_id=1, drama_id=DRAMA, idx=1,
                           title="第 1 集", status="scripted",
                           scenes_json=json.dumps([
                               {"scene_no": "1-1", "scene_asset_id": None,
                                "characters": [10], "content": "报名台前排队"},
                           ], ensure_ascii=False),
                           created_at=_now(), updated_at=_now()))
        for item in shots:
            s.add(DramaShot(
                owner_user_id=1, drama_id=DRAMA, episode_id=EP,
                idx=int(item["idx"]), scene_no="1-1",
                scene_desc=item.get("scene_desc", "齐衍站在报名台前"),
                eyeline="{}", staging="{}", duration_sec=5,
                shot_size="中景", emotion="calm",
                asset_ids_json=item.get("asset_ids_json", "[]"),
                scene_asset_id=item.get("scene_asset_id"),
                image_status=item.get("image_status", "pending"),
                video_status="pending", lines_json="[]",
            ))
        await s.commit()
        rows = (await s.execute(
            select(DramaShot.id, DramaShot.idx).where(DramaShot.episode_id == EP)
        )).all()
        return {int(idx): int(sid) for sid, idx in rows}


def _patch(monkeypatch, prov, mode: str) -> None:
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_QA_ENABLED", False)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_SCENE_GATE_MODE", mode)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps({
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    }))
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)


async def _shot(shot_id: int) -> DramaShot:
    async with get_session_factory()() as s:
        return await s.get(DramaShot, int(shot_id))


async def _gen(shot_id: int) -> None:
    from backend.app.services.drama import shots as shots_mod

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, DRAMA)
    await shots_mod.generate_shot_image(DRAMA, 1, shot_id, project)


@pytest.mark.asyncio
async def test_block_mode_stops_before_paid_call(
    _isolate_data_dir, db_session, monkeypatch,
):
    ids = await _seed([{"idx": 1}])  # scene_asset_id 为空 → L0 场景未绑定
    await init_db()
    prov = _Image()
    _patch(monkeypatch, prov, "block")

    await _gen(ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 0, "block 模式必须在任何上游提交之前拦下"
    assert shot.image_status == "failed"
    assert (shot.error or "").startswith("场景闸门未通过")
    qa = json.loads(shot.image_qa_json or "{}")
    gate = qa["scene_gate"]
    assert gate["mode"] == "block" and gate["l0_count"] >= 1
    assert gate["issues"][0]["rule"] == "sg_scene_unbound"


@pytest.mark.asyncio
async def test_warn_mode_records_but_still_generates(
    _isolate_data_dir, db_session, monkeypatch,
):
    ids = await _seed([{"idx": 1}])
    await init_db()
    prov = _Image()
    _patch(monkeypatch, prov, "warn")

    await _gen(ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 1, "warn 模式不得改变出图流程"
    assert shot.image_status == "ready"
    gate = json.loads(shot.image_qa_json or "{}")["scene_gate"]
    assert gate["mode"] == "warn" and gate["l0_count"] >= 1


@pytest.mark.asyncio
async def test_off_mode_still_writes_gate_but_does_not_block(
    _isolate_data_dir, db_session, monkeypatch,
):
    """W234：off 也检测并记录；流程不受影响（照常出图、不中断）。"""
    ids = await _seed([{"idx": 1}])
    await init_db()
    prov = _Image()
    _patch(monkeypatch, prov, "off")

    await _gen(ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 1, "off 不得影响出图流程"
    qa = json.loads(shot.image_qa_json or "{}")
    gate = qa["scene_gate"]
    assert gate["mode"] == "off" and gate["l0_count"] >= 1
    assert gate["issues"][0]["rule"] == "sg_scene_unbound"


@pytest.mark.asyncio
async def test_batch_gate_blocks_whole_batch_before_upstream(
    _isolate_data_dir, db_session, monkeypatch,
):
    ids = await _seed([{"idx": 1}, {"idx": 2}])
    await init_db()
    prov = _Image()
    _patch(monkeypatch, prov, "block")

    from backend.app.services.drama import shots as shots_mod

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, DRAMA)
    res = await shots_mod.generate_episode_shots(DRAMA, 1, EP, project)

    assert prov.calls == 0
    assert res["gate_blocked"] == 2 and res["total"] == 2
    for idx in (1, 2):
        shot = await _shot(ids[idx])
        assert shot.image_status == "failed"
        assert "场景闸门未通过" in (shot.error or "")
        gate = json.loads(shot.image_qa_json or "{}")["scene_gate"]
        assert gate["mode"] == "block"
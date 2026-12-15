"""W190：漫剧视频「首帧保障」——无首帧 fail-closed + 三层补救，绝不静默走纯文生。

覆盖（全部 mock / 本地 fixture，不真生成、零积分）：
1. provider：无首帧 / 文件不存在 / 读不出尺寸 → 直接抛，零上游动作；
2. provider：有首帧 → frames2video + --left（不出现纯文生分支）；
3. 缺图 → 重试出图成功 → 提交（source=retry_generated）；
4. 重试失败 → 同场前镜尾帧 → 提交（source=prev_shot_last_frame）；
5. 无前镜 → 角色定妆图 → 提交（source=character_ref）；
6. 全不可得 → blocked，视频上游调用 0 次、usage 0 行；
7. 跨场首镜 → 定妆图，**不得**用前场末帧。
细化（Chief 追加）：第 2 层判据是「镜头是否连续」，按分镜字段自动判定——
同场+动作连续+无时间跳跃+非正反打才用末帧；反打/过肩反切/主观镜头 → 定妆图；
时间跳跃/跳切 → 资产图；末帧还要过黑帧/运动模糊/人物结构闸门，不过就退资产图。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.ai.providers.libtv_cli import LibTVCliError
from backend.app.db.models import (
    DramaAsset,
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaUsage,
)
from backend.app.db.session import get_session_factory


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 64, h: int = 96) -> bytes:
    raw = b"".join(b"\x00" + bytes((30, 60, 120)) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _write_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_png())
    return path


class _Prov:
    provider = "libtv"
    model = "HappyWan"

    def __init__(self):
        self.submits: list[tuple] = []

    async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
        self.submits.append((prompt, image_path, seconds, idem_key))
        return "vid_w190"

    async def poll(self, task_id):
        return {"status": "ready", "url": "https://x/v.mp4"}

    async def download(self, task_id, dest_dir, filename=None):
        p = Path(dest_dir) / (filename or "out.mp4")
        p.write_bytes(b"MP4DATA")
        return str(p)


async def _seed(drama_id: str, ep_id: str, shots: list[dict], *,
                assets: list[dict] | None = None) -> dict:
    """seed 项目/集/镜/资产；返回 {shot_idx: id, "assets": [id...]}。"""
    ids: dict = {"assets": []}
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="w190", style="2D国漫厚涂",
                           episodes_target=2, duration_target_sec=60, aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="voiced", video_status="pending",
                           created_at=_now(), updated_at=_now()))
        asset_ids: list[int] = []
        for a in assets or []:
            row = DramaAsset(owner_user_id=1, drama_id=drama_id, kind=a["kind"],
                             name=a["name"], image_path=a["image_path"],
                             desc_json="{}", profile_json="{}", status="imaged",
                             created_at=_now(), updated_at=_now())
            s.add(row)
            await s.flush()
            asset_ids.append(int(row.id))
        for item in shots:
            s.add(DramaShot(
                owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=int(item["idx"]),
                scene_no=item.get("scene_no"),
                scene_desc=item.get("scene_desc", "林昭贴墙移动"),
                eyeline=item.get("eyeline", "{}"),
                staging=item.get("staging", "{}"),
                image_path=item.get("image_path"),
                image_status="ready" if item.get("image_path") else "failed",
                duration_sec=5, video_status=item.get("video_status", "pending"),
                video_path=item.get("video_path"),
                asset_ids_json=json.dumps(item.get("asset_ids") or []),
                lines_json="[]",
            ))
        await s.commit()
        rows = (await s.execute(
            select(DramaShot.id, DramaShot.idx).where(DramaShot.episode_id == ep_id)
        )).all()
        ids.update({int(idx): int(sid) for sid, idx in rows})
    ids["assets"] = asset_ids
    return ids


async def _patch(monkeypatch, prov) -> object:
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import video as video_mod

    async def _noop():
        return None

    monkeypatch.setattr(ai_factory, "get_video", lambda: prov)
    monkeypatch.setattr(ai_factory, "_magpie_video_factory", lambda: prov)
    monkeypatch.setattr(video_mod, "_probe_libtv_login_if_needed", _noop)
    return video_mod


async def _usage_rows(drama_id: str) -> list[DramaUsage]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == drama_id)
        )).scalars().all())


# ---------------------------------------------------------------- 1) provider --

def _libtv_provider(drama: str = "d_w190"):
    from backend.app.ai.providers.libtv_video import LibTVVideoProvider

    return LibTVVideoProvider("HappyWan", drama_id=drama)


@pytest.mark.asyncio
async def test_provider_refuses_without_valid_first_frame(monkeypatch, tmp_path):
    from backend.app.ai.providers import libtv_video as mod

    calls: list[str] = []

    async def _fake_project(_drama):
        calls.append("project")
        return "uuid-1"

    async def _fake_run(args, *, timeout, cwd=None):
        calls.append("run")
        return ""

    monkeypatch.setattr(mod, "ensure_project_uuid", _fake_project)
    monkeypatch.setattr(mod, "run_libtv", _fake_run)
    prov = _libtv_provider()

    with pytest.raises(LibTVCliError) as ei:
        await prov.submit("镜头推进", image_path=None, seconds=5)
    assert "纯文生" in str(ei.value) and "首帧" in str(ei.value)

    with pytest.raises(LibTVCliError):
        await prov.submit("镜头推进", image_path=str(tmp_path / "missing.png"), seconds=5)

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"\x89PNG\r\n\x1a\n" + b"garbage")
    with pytest.raises(LibTVCliError):
        await prov.submit("镜头推进", image_path=str(broken), seconds=5)

    assert calls == [], "预检必须在建画布/建节点之前：零上游动作"


@pytest.mark.asyncio
async def test_provider_with_frame_uses_frames2video(monkeypatch, tmp_path):
    from backend.app.ai.providers import libtv_video as mod

    img = _write_png(tmp_path / "frame.png")
    seen: list[list[str]] = []

    async def _fake_project(_drama):
        return "uuid-1"

    async def _fake_run(args, *, timeout, cwd=None):
        seen.append(list(args))
        return ""

    monkeypatch.setattr(mod, "ensure_project_uuid", _fake_project)
    monkeypatch.setattr(mod, "run_libtv", _fake_run)
    monkeypatch.setattr(mod.LibTVVideoProvider, "_ensure_trigger", lambda *a, **k: None)
    await _libtv_provider().submit("镜头推进", image_path=str(img), seconds=5, idem_key="k1")

    node_create = next(a for a in seen if a[:2] == ["node", "create"])
    assert "modeType=frames2video" in node_create
    assert "--left" in node_create, "必须挂首帧入边（无图不允许纯文生）"


# ------------------------------------------------- 2) 缺图 → 重试出图成功 ------

@pytest.mark.asyncio
async def test_missing_image_retries_generation_then_submits(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_r2", "ep_r2"
    await _seed(drama, ep, [{"idx": 1, "scene_no": "1", "image_path": None}])
    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)
    frame = _write_png(tmp_path / "retried.png")

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        shot.image_path = str(frame)
        shot.image_status = "ready"

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 1 and len(prov.submits) == 1
    assert prov.submits[0][1] == str(frame)
    assert states[-1]["first_frames"]["1"] == "retry_generated"
    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().first()
        assert "retry_generated" in (shot.preflight_warn_json or "")


# --------------------------------------- 3) 重试失败 → 前镜末帧 → 提交成功 -----

@pytest.mark.asyncio
async def test_retry_failed_uses_prev_shot_last_frame(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_r3", "ep_r3"
    prev_video = tmp_path / "shot_1.mp4"
    prev_video.write_bytes(b"PREVMP4")
    ids = await _seed(drama, ep, [
        {"idx": 1, "scene_no": "1", "image_path": str(_write_png(tmp_path / "s1.png")),
         "video_status": "ready", "video_path": str(prev_video)},
        {"idx": 2, "scene_no": "1", "image_path": None},
    ])
    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    def _fake_extract(video_path, out_path):
        Path(out_path).write_bytes(_png())
        return True

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    monkeypatch.setattr(video_mod, "_extract_last_frame", _fake_extract)
    # 工作流测试不校验帧质量（闸门另有专测），否则纯色 fixture 会被判黑帧
    monkeypatch.setattr(video_mod, "_tail_frame_quality",
                        lambda path: {"ok": True, "reason": "ok"})
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 2 and len(prov.submits) == 1
    tail = (Path(video_mod.settings.DATA_DIR) / "drama" / drama / "video"
            / f"first_frame_shot_{ids[2]}.png")
    assert prov.submits[0][1] == str(tail), "同场前镜必须用尾帧当首帧"
    assert states[-1]["first_frames"]["2"] == "prev_shot_last_frame"


# ------------------------------------------------ 4) 无前镜 → 角色定妆图 -------

@pytest.mark.asyncio
async def test_no_prev_uses_character_reference(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_r4", "ep_r4"
    char_png = _write_png(tmp_path / "char.png")
    ids = await _seed(drama, ep, [{"idx": 1, "scene_no": "1", "image_path": None}],
                      assets=[{"kind": "character", "name": "林昭",
                               "image_path": str(char_png)}])
    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().first()
        shot.asset_ids_json = json.dumps(ids["assets"])
        await s.commit()

    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 1 and len(prov.submits) == 1
    assert prov.submits[0][1] == str(char_png), "无前镜时用角色定妆图"
    assert states[-1]["first_frames"]["1"] == "character_ref"


# ------------------------------------------- 5) 全不可得 → blocked / 零上游 -----

@pytest.mark.asyncio
async def test_all_remediation_failed_blocks_without_upstream(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_r5", "ep_r5"
    await _seed(drama, ep, [{"idx": 1, "scene_no": "1", "image_path": None}])
    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    res = await video_mod.generate_episode_video(drama, 1, ep)

    assert prov.submits == [], "全不可得时视频上游调用必须为 0"
    assert res.get("failed", 0) == 0 and res.get("ready", 0) == 0
    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().first()
        assert shot.video_status == "blocked"
        assert "纯文生" in (shot.error or "") and "首帧" in (shot.error or "")
        assert "none" in (shot.preflight_warn_json or "")
    assert await _usage_rows(drama) == [], "不得产生任何 usage 行（零扣费）"


# --------------------------------- 6) 跨场首镜 → 定妆图，不得用前场末帧 -------

@pytest.mark.asyncio
async def test_cross_scene_first_shot_uses_character_not_prev_tail(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_r6", "ep_r6"
    prev_video = tmp_path / "shot_1.mp4"
    prev_video.write_bytes(b"PREVMP4")
    char_png = _write_png(tmp_path / "char6.png")
    ids = await _seed(drama, ep, [
        {"idx": 1, "scene_no": "A", "image_path": str(_write_png(tmp_path / "a1.png")),
         "video_status": "ready", "video_path": str(prev_video)},
        {"idx": 2, "scene_no": "B", "image_path": None},
    ], assets=[{"kind": "character", "name": "林昭", "image_path": str(char_png)}])
    async with get_session_factory()() as s:
        shot2 = await s.get(DramaShot, ids[2])
        shot2.asset_ids_json = json.dumps(ids["assets"])
        await s.commit()

    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    tail_calls: list[str] = []

    def _fake_extract(video_path, out_path):
        tail_calls.append(str(out_path))
        Path(out_path).write_bytes(_png())
        return True

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    monkeypatch.setattr(video_mod, "_extract_last_frame", _fake_extract)
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 2
    assert tail_calls == [], "跨场首镜不得抽前场末帧"
    assert prov.submits[0][1] == str(char_png)
    assert states[-1]["first_frames"]["2"] == "character_ref"

# ------------------------------------- 7) 判据：连续性自动判定（纯函数） ------

def _shot(**kw):
    from types import SimpleNamespace
    base = dict(id=1, idx=1, scene_no="1", scene_desc="林昭贴墙前进",
                asset_ids_json="[1, 2]", lines_json="[]", scene_asset_id=None,
                staging="{}", eyeline="{}", shot_language_json="{}",
                chain_from_shot_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _assets(*ids):
    from types import SimpleNamespace
    return {i: SimpleNamespace(id=i, kind="character", image_path="") for i in ids}


def test_verdict_continuous_when_same_scene_same_positions():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1)
    cur = _shot(id=2, idx=2)
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is True and v["reason"] == "continuous"
    assert v["fields"]["scene_no"] == "1" and v["fields"]["prev_idx"] == 1


def test_verdict_reverse_cut_on_mirrored_positions():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1, staging=json.dumps({"focusAssetId": 1, "participants": [
        {"assetId": 1, "screenPosition": "right_middle", "bodyFacing": "left",
         "visibility": "single_clear_face"}]}))
    cur = _shot(id=2, idx=2, staging=json.dumps({"focusAssetId": 1, "participants": [
        {"assetId": 1, "screenPosition": "left_middle", "bodyFacing": "right",
         "visibility": "single_clear_face"}]}))
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is False
    assert v["reason"].startswith("reverse_cut")
    assert v["fields"]["screenPosition"] == "left_middle"


def test_verdict_reverse_on_camera_contact():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1)
    cur = _shot(id=2, idx=2, eyeline=json.dumps({
        "cameraContact": "intent_pov", "contactSource": "generated"}))
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is False and "reverse_or_pov" in v["reason"]


def test_verdict_time_jump_from_shot_text():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1)
    cur = _shot(id=2, idx=2, scene_desc="次日清晨，林昭再次来到山门")
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is False and v["reason"].startswith("time_jump")
    assert "次日" in (v["fields"]["time_words"] or [])


def test_verdict_cross_scene_never_tail():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1, scene_no="A")
    cur = _shot(id=2, idx=2, scene_no="B")
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is False and v["reason"] == "cross_scene"


def test_verdict_explicit_chain_is_continuous():
    from backend.app.services.drama import video as video_mod

    a = _assets(1, 2)
    prev = _shot(id=1, idx=1)
    cur = _shot(id=2, idx=2, chain_from_shot_id=1)
    v = video_mod._continuity_verdict(cur, prev, a)
    assert v["continuous"] is True and v["reason"] == "explicit_chain"


# -------------------------------- 8) 反打/时间跳跃 → 走资产图，不抽末帧 --------

@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["reverse", "time_jump"])
async def test_reverse_or_time_jump_uses_asset_not_tail(
    case, _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = f"d_rv_{case}", f"ep_rv_{case}"
    prev_video = tmp_path / "shot_1.mp4"
    prev_video.write_bytes(b"PREVMP4")
    char_png = _write_png(tmp_path / "char_rv.png")
    cur_kw = {"idx": 2, "scene_no": "1", "image_path": None}
    if case == "reverse":
        cur_kw["eyeline"] = json.dumps({"cameraContact": "intent_pov"})
    else:
        cur_kw["scene_desc"] = "次日清晨，林昭再次来到山门"
    ids = await _seed(drama, ep, [
        {"idx": 1, "scene_no": "1", "image_path": str(_write_png(tmp_path / "s1.png")),
         "video_status": "ready", "video_path": str(prev_video)},
        cur_kw,
    ], assets=[{"kind": "character", "name": "林昭", "image_path": str(char_png)}])
    async with get_session_factory()() as s:
        shot2 = await s.get(DramaShot, ids[2])
        shot2.asset_ids_json = json.dumps(ids["assets"])
        await s.commit()

    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    tail_calls: list[str] = []

    def _fake_extract(video_path, out_path):
        tail_calls.append(str(out_path))
        Path(out_path).write_bytes(_png())
        return True

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    monkeypatch.setattr(video_mod, "_extract_last_frame", _fake_extract)
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 2
    assert tail_calls == [], f"{case} 不得抽前镜末帧"
    assert prov.submits[0][1] == str(char_png)
    assert states[-1]["first_frames"]["2"] == "character_ref"
    assert states[-1]["first_frame_notes"]["2"]["basis"]["reason"].startswith(
        "reverse" if case == "reverse" else "time_jump")


# --------------------------- 9) 末帧过不了质量闸门 → 退回资产图 --------------

@pytest.mark.asyncio
async def test_tail_frame_gate_failure_falls_back_to_asset(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_gate", "ep_gate"
    prev_video = tmp_path / "shot_1.mp4"
    prev_video.write_bytes(b"PREVMP4")
    char_png = _write_png(tmp_path / "char_gate.png")
    ids = await _seed(drama, ep, [
        {"idx": 1, "scene_no": "1", "image_path": str(_write_png(tmp_path / "s1.png")),
         "video_status": "ready", "video_path": str(prev_video)},
        {"idx": 2, "scene_no": "1", "image_path": None},
    ], assets=[{"kind": "character", "name": "林昭", "image_path": str(char_png)}])
    async with get_session_factory()() as s:
        shot2 = await s.get(DramaShot, ids[2])
        shot2.asset_ids_json = json.dumps(ids["assets"])
        await s.commit()

    prov = _Prov()
    video_mod = await _patch(monkeypatch, prov)

    async def _fake_retry(shot, *, drama_id, owner_user_id):
        return None

    def _fake_extract(video_path, out_path):
        Path(out_path).write_bytes(_png())  # 纯色帧：黑帧/模糊/无人 三重不过
        return True

    monkeypatch.setattr(video_mod, "_retry_shot_image_once", _fake_retry)
    monkeypatch.setattr(video_mod, "_extract_last_frame", _fake_extract)
    states: list[dict] = []

    async def _cb(state):
        states.append(dict(state))

    res = await video_mod.generate_episode_video(drama, 1, ep, progress_cb=_cb)
    assert res["ready"] == 2
    note = states[-1]["first_frame_notes"]["2"]
    assert note["source"] == "character_ref", "瑕疵末帧必须退回资产图"
    assert note["gate"]["ok"] is False
    assert "black_frame" in note["gate"]["reason"]
    assert note["gate"]["check"] == "proxy_no_face_model"
    assert prov.submits[0][1] == str(char_png)

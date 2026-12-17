"""W304：终检三态（产品口径 incomplete-spec-20261217）。

口径（先坏后缺）：
- `blocked` = 任一适用项 `defective`（文件在但坏了 / QA blocking）；
- `incomplete` = 无 defective，但缺件（`missing`）或无法确认（`unverifiable`，原因 verify_error）；
- `pass` = 适用项全部 present，或 `not_applicable` / `legacy`（历史未检不判缺件）；
- **旧片**：缺 qa_report / manifest 判 `legacy`，下载放行但标「历史未检」；
- **存储分叉**：本地看文件可解码（key 空不是缺件）；s3 看 key + 缓存 + manifest 对账；
- 没有任何接口能把状态直接写成 pass（状态永远由核验计算）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.core import config as cfgmod
from backend.app.core.config import settings
from backend.app.db.models import (
    DramaEpisode,
    DramaProject,
    DramaShot,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import completeness, postcheck, qa_gates, scenes as scenes_mod
from backend.tests.media_fixtures import (
    attach_report,
    make_srt,
    make_tiny_mp4,
    passing_report,
    write_local_compose,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


def _png(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"w304")
    return path


async def _seed(
    drama_id: str = "d_w304", ep_id: str = "ep_w304", *, shots: int = 2,
    with_script: bool = True, variant_files: tuple[str, ...] = ("full",),
    dialogue: bool = True, report: bool = True,
) -> dict:
    """建项目 + 集 + N 镜（真实图片/视频文件）+ 成片与字幕（给定 variant）。"""
    await init_db()
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="W304 三态",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        raw = scenes_mod.dump_scenes(
            [{"scene_no": "1-1", "content": "场景正文"}],
            {"expected_shots": shots, "declared_shots": shots,
             "declared_by_scene": {"1-1": shots}},
        ) if shots else None
        script = json.dumps({"scenes": [{"scene_no": "1-1"}],
                             "beats": ["起", "承"]}) if with_script else None
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="video_ready",
                           video_status="ready", scenes_json=raw,
                           script_json=script, created_at=_now(), updated_at=_now()))
        await s.flush()
        base = __import__("pathlib").Path(settings.DATA_DIR) / "drama" / drama_id
        for i in range(1, shots + 1):
            img = _png(base / "shots" / f"shot_{i}.png")
            vid = make_tiny_mp4(base / "video" / f"shot_{i}.mp4")
            s.add(DramaShot(
                owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=i,
                scene_no="1-1", scene_desc=f"镜{i}", duration_sec=5,
                asset_ids_json="[]",
                lines_json=json.dumps([{"text": "台词一句", "speaker_asset_id": 0}]
                                      if dialogue else []),
                image_path=str(img), image_key=None, image_status="ready",
                video_path=str(vid), video_key=None, video_status="ready",
                audio_status="pending",
            ))
        await s.commit()
    for variant in variant_files:
        write_local_compose(drama_id, ep_id, variant)
    if report and variant_files:
        key = completeness.compose_storage_key(drama_id, ep_id, variant_files[0])
        async with get_session_factory()() as s:
            row = await s.get(DramaEpisode, ep_id)
            row.compose_key = key
            await s.commit()
            await attach_report(
                s, ep_id, passing_report(ep_id, key), drama_id=drama_id,
            )
    return {"drama_id": drama_id, "episode_id": ep_id}


async def _rows(drama_id: str, ep_id: str):
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, ep_id)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == ep_id).order_by(DramaShot.idx)
        )).scalars().all()
    return ep, shots


async def _inspect(seed: dict, variant: str = "full", **kw):
    ep, shots = await _rows(seed["drama_id"], seed["episode_id"])
    if "report" not in kw:
        key = str(getattr(ep, "compose_key", "") or "")
        report = None
        if key:
            async with get_session_factory()() as s:
                from backend.app.db.models import DramaGenerationTask
                rows = (await s.execute(
                    select(DramaGenerationTask).where(
                        DramaGenerationTask.episode_id == seed["episode_id"],
                        DramaGenerationTask.stage == "compose",
                    ).order_by(DramaGenerationTask.created_at.desc()).limit(10)
                )).scalars().all()
            for task in rows:
                try:
                    progress = json.loads(task.progress_json or "{}")
                except (TypeError, ValueError):
                    continue
                rep_ = progress.get("qa_report") if isinstance(progress, dict) else None
                if isinstance(rep_, dict) and rep_.get("compose_key") == key:
                    report = rep_
                    break
        kw["report"] = report
    return await completeness.inspect_episode(
        drama_id=seed["drama_id"], episode=ep, shots=shots, variant=variant, **kw,
    )


def _item_by_kind(inspection: dict, kind: str) -> dict:
    return next(x for x in inspection["items"] if x["kind"] == kind)


# ------------------------------------------------------------- 1) 齐件 --

@pytest.mark.asyncio
async def test_complete_episode_is_pass(_isolate_data_dir):
    seed = await _seed()
    inspection = await _inspect(seed)
    assert inspection["status"] == "pass", inspection["items"]
    assert all(x["state"] in ("present", "not_applicable", "legacy")
               for x in inspection["items"]), inspection["items"]


# --------------------------------------------------------- 2) 缺字幕 --

@pytest.mark.asyncio
async def test_missing_subtitle_is_incomplete_not_blocked(_isolate_data_dir):
    seed = await _seed()
    srt = __import__("pathlib").Path(settings.DATA_DIR) / "drama" / seed["drama_id"] / "compose" / f"ep{seed['episode_id'][:8]}_full.srt"
    srt.unlink()
    inspection = await _inspect(seed)
    assert inspection["status"] == "incomplete"
    item = _item_by_kind(inspection, "subtitle")
    assert item["state"] == "missing" and item["reason"] == "subtitle_missing"


# ---------------------------------------------- 2b) 解析 0 条 → L0 --

@pytest.mark.asyncio
async def test_parse_zero_shots_is_l0_incomplete(_isolate_data_dir):
    """有剧本、声明 3 镜、落库 0 行 → shot_parse missing + level=L0 → incomplete。"""
    seed = await _seed(shots=0, report=False)
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, seed["episode_id"])
        ep.scenes_json = scenes_mod.dump_scenes(
            [{"scene_no": "1-1", "content": "场景"}],
            {"expected_shots": 3, "declared_shots": 3,
             "declared_by_scene": {"1-1": 3}},
        )
        ep.created_at = datetime(2026, 12, 19)
        ep.updated_at = datetime(2026, 12, 19)
        await s.commit()
    inspection = await _inspect(seed, variant="storyboard")
    assert inspection["status"] == "incomplete"
    item = _item_by_kind(inspection, "shot_parse")
    assert item["state"] == "missing" and item["reason"] == "shot_parse_missing"
    assert item.get("level") == "L0"
    assert "解析 0 条" in item["message"]


# --------------------------------------------------- 3) 缺 2 镜视频 --

@pytest.mark.asyncio
async def test_missing_shot_videos_is_incomplete_with_ids(_isolate_data_dir):
    seed = await _seed(shots=4)
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == seed["episode_id"])
            .order_by(DramaShot.idx)
        )).scalars().all()
        missing_ids = [int(rows[1].id), int(rows[3].id)]
        for idx in (1, 3):
            rows[idx].video_path = None
            rows[idx].video_status = "pending"
        await s.commit()
    inspection = await _inspect(seed)
    assert inspection["status"] == "incomplete"
    item = _item_by_kind(inspection, "shot_video")
    assert item["state"] == "missing"
    assert sorted(item["evidence"]["missing_shot_ids"]) == sorted(missing_ids)
    assert "还有 2 个分镜没出视频" in item["message"]


# --------------------------------------------------------- 4) 成片损坏 --

@pytest.mark.asyncio
async def test_corrupted_final_video_is_blocked(_isolate_data_dir):
    seed = await _seed()
    out = __import__("pathlib").Path(settings.DATA_DIR) / "drama" / seed["drama_id"] / "compose" / f"ep{seed['episode_id'][:8]}_full.mp4"
    out.write_bytes(b"not-a-video")
    inspection = await _inspect(seed)
    assert inspection["status"] == "blocked"
    item = _item_by_kind(inspection, "final_video")
    assert item["state"] == "defective"


# ------------------------------------------------------ 5) 无台词集 --

@pytest.mark.asyncio
async def test_no_dialogue_marks_subtitle_and_audio_not_applicable(
    _isolate_data_dir,
):
    seed = await _seed(dialogue=False)
    inspection = await _inspect(seed)
    assert _item_by_kind(inspection, "subtitle")["state"] == "not_applicable"
    assert _item_by_kind(inspection, "audio_track")["state"] == "not_applicable"
    assert inspection["status"] == "pass", inspection["items"]


# --------------------------------------------------------- 6) 图文版 --

@pytest.mark.asyncio
async def test_storyboard_does_not_require_shot_videos(_isolate_data_dir):
    seed = await _seed(variant_files=("storyboard",))
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == seed["episode_id"])
        )).scalars().all()
        for row in rows:
            row.video_path = None
            row.video_status = "pending"
        await s.commit()
    inspection = await _inspect(seed, variant="storyboard")
    assert _item_by_kind(inspection, "shot_video")["state"] == "not_applicable"
    assert inspection["status"] == "pass", inspection["items"]


# ------------------------------------------- 7) 本地 key 空不误报 --

@pytest.mark.asyncio
async def test_local_mode_empty_keys_are_pass(_isolate_data_dir, monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "STORAGE_BACKEND", "local")
    seed = await _seed()
    inspection = await _inspect(seed)
    assert inspection["storage"] == "local"
    assert _item_by_kind(inspection, "archive")["state"] == "not_applicable"
    assert inspection["status"] == "pass", inspection["items"]


# ---------------------------------------------------- 8) 正常成片已写 --

def test_healthy_compose_report_status_pass(monkeypatch):
    monkeypatch.setattr(postcheck, "probe_av_spec", lambda _p: {
        "video_seconds": 10.0, "audio_seconds": 10.0, "has_audio": True,
        "video_codec": "h264", "audio_codec": "aac", "width": 720, "height": 1280,
        "bit_rate": "1000000",
    })
    report = postcheck.build_qa_report(
        video="/tmp/none.mp4", episode_id="ep1", compose_key="k/ep.mp4",
        missing_items=[], shots_snapshot={"expected_shots": 2, "declared_shots": 2},
        inspection={"status": "pass", "items": [
            {"kind": "final_video", "state": "present"},
        ]},
    )
    assert report["overall"]["status"] == "pass"
    assert report["overall"]["missing_items"] == []
    assert report["inspection"]["status"] == "pass"


# ------------------------------------------------ 9) s3 归档对账 --

class _FakeStorage:
    archives_remotely = True

    def __init__(self, *, present: set[str] | None = None, broken: bool = False):
        self.present = set(present or ())
        self.broken = broken

    async def exists(self, key):
        if self.broken:
            raise TimeoutError("s3 timeout")
        return key in self.present


@pytest.mark.asyncio
async def test_s3_upload_failed_is_incomplete_archive(_isolate_data_dir, monkeypatch):
    """key 空 + 本地有文件 + s3 → 内容项 present，archive=missing(not_archived)。"""
    monkeypatch.setattr(cfgmod.settings, "STORAGE_BACKEND", "s3")
    seed = await _seed(report=False)  # 无 compose_key = 上传失败/从未归档
    storage = _FakeStorage(present=set())
    inspection = await _inspect(seed, storage=storage)
    assert _item_by_kind(inspection, "final_video")["state"] == "present"
    arch = _item_by_kind(inspection, "archive")
    assert arch["state"] == "missing" and arch["reason"] == "not_archived"
    assert inspection["status"] == "incomplete"


@pytest.mark.asyncio
async def test_s3_manifest_mismatch_is_incomplete(_isolate_data_dir, monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "STORAGE_BACKEND", "s3")
    seed = await _seed()
    ep_id, drama_id = seed["episode_id"], seed["drama_id"]
    key = completeness.compose_storage_key(drama_id, ep_id, "full")
    out = __import__("pathlib").Path(settings.DATA_DIR) / "drama" / drama_id / "compose" / f"ep{ep_id[:8]}_full.mp4"
    man = __import__("pathlib").Path(settings.DATA_DIR) / "drama" / drama_id / "manifest.json"
    man.write_text(json.dumps({"schema_version": 1, "entries": [
        {"kind": "compose", "key_or_url": key, "size_bytes": out.stat().st_size + 999},
    ]}), encoding="utf-8")
    storage = _FakeStorage(present={key, key[:-4] + ".srt"})
    inspection = await _inspect(seed, storage=storage)
    arch = _item_by_kind(inspection, "archive")
    assert arch["state"] == "missing" and arch["reason"] == "archive_mismatch"
    assert inspection["status"] == "incomplete"


@pytest.mark.asyncio
async def test_s3_unreachable_is_unverifiable_incomplete(_isolate_data_dir, monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "STORAGE_BACKEND", "s3")
    seed = await _seed()
    storage = _FakeStorage(broken=True)
    inspection = await _inspect(seed, storage=storage)
    assert inspection["status"] == "incomplete"
    assert any(x["state"] == "unverifiable" for x in inspection["items"])


# --------------------------------------------------------- 10) 旧片 --

@pytest.mark.asyncio
async def test_legacy_episode_without_report_passes_with_marker(
    _isolate_data_dir, admin_token,
):
    """老片无 qa_report → legacy（历史未检），不判 incomplete；下载放行并带响应头。"""
    seed = await _seed(report=False)
    # 把集改老（created_at/updated_at 早于切点）
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, seed["episode_id"])
        ep.created_at = datetime(2026, 12, 1)
        ep.updated_at = datetime(2026, 12, 1)
        ep.compose_key = completeness.compose_storage_key(
            seed["drama_id"], seed["episode_id"], "full")
        await s.commit()
    inspection = await _inspect(seed)
    assert _item_by_kind(inspection, "qa_report")["state"] == "legacy"
    assert inspection["status"] == "pass", inspection["items"]

    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/episodes/{seed['episode_id']}/download-ticket",
                         params={"variant": "full"})
        assert r.status_code == 200, r.text
        r2 = await c.get(f"/api/drama/episodes/{seed['episode_id']}/download"
                         f"?variant=full&ticket={r.json()['url'].split('ticket=')[1]}")
        assert r2.status_code in (200, 302), r2.text
        assert r2.headers.get("X-Drama-Inspection") == "pass"
        assert r2.headers.get("X-Drama-Legacy")


# ------------------------------------------------ 11) QA blocking --

@pytest.mark.asyncio
async def test_qa_blocking_report_is_blocked(_isolate_data_dir):
    seed = await _seed()
    report = passing_report(seed["episode_id"], None, status="blocked")
    ep, shots = await _rows(seed["drama_id"], seed["episode_id"])
    inspection = await completeness.inspect_episode(
        drama_id=seed["drama_id"], episode=ep, shots=shots, variant="full",
        report=report,
    )
    assert inspection["status"] == "blocked"
    assert _item_by_kind(inspection, "qa_report")["reason"] == "qa_blocked"


# ------------------------------------------- A7：image_qa 空不卡下载 --

@pytest.mark.asyncio
async def test_empty_image_qa_json_does_not_block(_isolate_data_dir):
    """产品点名：image_qa_json 为空**不能**导致历史集被卡（78/80/84 不是缺件样本）。"""
    seed = await _seed()
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == seed["episode_id"])
        )).scalars().all()
        for row in rows:
            row.image_qa_json = "{}"
        await s.commit()
    inspection = await _inspect(seed)
    assert _item_by_kind(inspection, "shot_image")["state"] == "not_applicable"
    assert inspection["status"] == "pass", inspection["items"]


# ------------------------------------------------ 12) 旧报告兼容 --

def test_legacy_overall_shapes_are_mapped():
    assert qa_gates.overall_status({"blocking": True, "unknown": False}) == "blocked"
    assert qa_gates.overall_status({"blocking": False, "unknown": True}) == "unknown"
    assert qa_gates.overall_status({"blocking": False, "unknown": False}) == "pass"
    assert qa_gates.overall_status({"status": "incomplete", "missing_items": []}) == "incomplete"
    assert qa_gates.overall_status(None) == "unknown"
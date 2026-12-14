"""W172：版本 manifest——追加不重复不丢、可统计废弃版本与占用。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backend.app.db.models import DramaEpisode, DramaProject, DramaShot
from backend.app.db.session import get_session_factory
from backend.app.services.drama import archive as archive_mod
from backend.app.services.drama import manifest as manifest_mod


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeStorage:
    archives_remotely = True

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []

    async def archive(self, *, key, local_path, content_type=None):
        self.objects[key] = Path(local_path).read_bytes()
        return True

    async def put_bytes(self, *, key, data, content_type=None):
        self.objects[key] = data
        self.puts.append(key)
        return True

    async def read_bytes(self, key, *, max_bytes=8 * 1024 * 1024):
        return self.objects.get(key)

    async def fetch_to(self, *, key, dest):
        return False

    async def delete_prefix(self, prefix):
        return 0


@pytest.fixture
def fake_storage(monkeypatch):
    fake = _FakeStorage()
    monkeypatch.setattr(manifest_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)
    return fake


async def _seed_shot(shot_id: int, *, image_key=None, image_path=None,
                     video_key=None, video_task_id=None) -> None:
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_man", title="t", budget_cny=8.0, spent_cny=0.0))
        s.add(DramaEpisode(id="e1", owner_user_id=1, drama_id="d_man", idx=1,
                          title="第 1 集", status="draft", video_status="pending_model",
                          created_at=_now(), updated_at=_now()))
        s.add(DramaShot(id=shot_id, owner_user_id=1, drama_id="d_man", episode_id="e1",
                        idx=1, scene_desc="x", image_path=image_path,
                        image_key=image_key, video_key=video_key,
                        video_task_id=video_task_id, asset_ids_json="[]",
                        lines_json="[]"))
        await s.commit()


@pytest.mark.asyncio
async def test_append_is_idempotent_and_keeps_attempts(_isolate_data_dir, db_session,
                                                       fake_storage):
    first = await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="drama/d_man/image/shot_1.png",
        size_bytes=100, archived=True,
    )
    dup = await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="drama/d_man/image/shot_1.png",
        size_bytes=100, archived=True,
    )
    assert first is not None and dup is None
    second = await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="drama/d_man/image/shot_1_v2.png",
        size_bytes=50, archived=True,
    )
    assert second["attempt"] == 2
    data = json.loads(manifest_mod.manifest_path("d_man").read_text(encoding="utf-8"))
    assert len(data["entries"]) == 2
    assert [e["attempt"] for e in data["entries"]] == [1, 2]
    # 每条都上传到 COS 前缀（后一次覆盖前一次，内容是最新的完整清单）
    assert fake_storage.puts[-1] == "drama/d_man/manifest.json"
    uploaded = json.loads(fake_storage.objects["drama/d_man/manifest.json"])
    assert len(uploaded["entries"]) == 2


@pytest.mark.asyncio
async def test_manifest_survives_missing_local_via_cos(_isolate_data_dir, db_session,
                                                       fake_storage):
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="k1", size_bytes=10, archived=True,
    )
    manifest_mod.manifest_path("d_man").unlink()
    data = await manifest_mod.load_manifest("d_man")
    assert len(data["entries"]) == 1
    # 回源后写回本地缓存
    assert manifest_mod.manifest_path("d_man").is_file()


@pytest.mark.asyncio
async def test_corrupt_local_manifest_is_preserved_not_silently_lost(
    _isolate_data_dir, db_session, fake_storage,
):
    path = manifest_mod.manifest_path("d_man")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="k1", archived=True,
    )
    kept = list(path.parent.glob("manifest.json.corrupt-*"))
    assert kept and kept[0].read_text(encoding="utf-8") == "{broken"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1


@pytest.mark.asyncio
async def test_local_mode_still_records_versions(_isolate_data_dir, db_session, monkeypatch):
    class _Local(_FakeStorage):
        archives_remotely = False

    local = _Local()
    monkeypatch.setattr(manifest_mod, "get_storage", lambda: local)
    entry = await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="/data/drama/d_man/shots/shot_1.png",
        size_bytes=7, archived=False,
    )
    assert entry["archived"] is False
    assert local.puts == []  # 本地模式不上传


@pytest.mark.asyncio
async def test_archive_callback_appends_manifest_entry(_isolate_data_dir, db_session,
                                                      fake_storage, tmp_path):
    await _seed_shot(1)
    path = tmp_path / "shot_1.png"
    path.write_bytes(b"PNGDATA")
    await archive_mod._archive_and_record("d_man", "image", path, None, None)
    data = json.loads(manifest_mod.manifest_path("d_man").read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1
    entry = data["entries"][0]
    assert entry["shot_id"] == 1 and entry["kind"] == "image"
    assert entry["key_or_url"] == "drama/d_man/image/shot_1.png"
    assert entry["size_bytes"] == 7 and entry["archived"] is True


@pytest.mark.asyncio
async def test_archive_failure_still_records_local_version(_isolate_data_dir, db_session,
                                                          monkeypatch, tmp_path):
    class _Broken(_FakeStorage):
        async def archive(self, *, key, local_path, content_type=None):
            return False

    monkeypatch.setattr(archive_mod, "get_storage", lambda: _Broken())
    monkeypatch.setattr(manifest_mod, "get_storage", lambda: _Broken())
    await _seed_shot(2)
    path = tmp_path / "shot_2.png"
    path.write_bytes(b"X")
    await archive_mod._archive_and_record("d_man", "image", path, None, None)
    data = json.loads(manifest_mod.manifest_path("d_man").read_text(encoding="utf-8"))
    assert data["entries"][0]["archived"] is False
    assert data["entries"][0]["key_or_url"].endswith("shot_2.png")


@pytest.mark.asyncio
async def test_manifest_stats_counts_superseded_versions(_isolate_data_dir, db_session,
                                                        fake_storage):
    await _seed_shot(1, image_key="drama/d_man/image/shot_1_new.png",
                     video_task_id="vid_new")
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="drama/d_man/image/shot_1_old.png",
        size_bytes=100, archived=True,
    )
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="image", key_or_url="drama/d_man/image/shot_1_new.png",
        size_bytes=200, archived=True,
    )
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="video", key_or_url="drama/d_man/video/shot_1_old.mp4",
        task_id="vid_old", size_bytes=5000, archived=True,
    )
    await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="video", key_or_url="drama/d_man/video/shot_1.mp4",
        task_id="vid_new", size_bytes=6000, archived=True,
    )
    stats = await manifest_mod.manifest_stats("d_man")
    assert stats["total_entries"] == 4
    assert stats["superseded_entries"] == 2
    assert stats["superseded_bytes"] == 100 + 5000
    assert stats["by_kind"]["image"]["superseded_bytes"] == 100
    assert stats["by_kind"]["video"]["superseded_bytes"] == 5000


@pytest.mark.asyncio
async def test_manifest_ignores_non_shot_kinds(_isolate_data_dir, db_session, fake_storage):
    """音频/成片/定妆图不进版本 manifest（只统计每镜出图/出视频）。"""
    assert await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="audio", key_or_url="k", archived=True,
    ) is None
    assert await manifest_mod.append_entry(
        "d_man", shot_id=1, kind="compose", key_or_url="k", archived=True,
    ) is None
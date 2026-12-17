"""漫剧产物归档 / 回源 / 本地清理单测（mock storage，离线）。"""
from __future__ import annotations

import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
    DramaShot,
)
from backend.app.db.session import get_session_factory
from backend.app.services.drama import archive as archive_mod
from backend.app.services.drama import shots as shots_mod


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w=256, h=456, rgb=(30, 60, 120)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _FakeStorage:
    """记录 archive/fetch/delete 调用；fail_archive=True 时 archive 抛错。"""

    archives_remotely = True

    def __init__(self, *, fail_archive: bool = False, fetch_ok: bool = True,
                 payload: bytes = b"PNGDATA"):
        self.fail_archive = fail_archive
        self.fetch_ok = fetch_ok
        self.payload = payload
        self.archived: list[tuple[str, bytes]] = []
        self.fetched: list[str] = []
        self.deleted_prefixes: list[str] = []
        self.deleted_keys: list[str] = []

    async def archive(self, *, key, local_path, content_type=None):
        if self.fail_archive:
            raise RuntimeError("cos down")
        self.archived.append((key, Path(local_path).read_bytes()))
        return True

    async def fetch_to(self, *, key, dest):
        self.fetched.append(key)
        if not self.fetch_ok:
            return False
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payload)
        return True

    def url(self, key, *, filename=None, disposition="inline"):
        return None

    async def delete_key(self, key):
        self.deleted_keys.append(key)

    async def delete_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)
        return 0


class _FakeImage:
    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None, ref_images=None):
        return _png()


async def _seed(drama_id="d_arch"):
    project = DramaProject(
        id=drama_id, owner_user_id=1, title="归档测试", logline="", audience="male",
        genre_major="玄幻", genre_minor="东方玄幻", theme="逆袭", hook="钩子",
        style="2D国漫厚涂", episodes_target=10, duration_target_sec=90,
        aspect_ratio="9:16", budget_cny=8.0, spent_cny=0.0,
        created_at=_now(), updated_at=_now(),
    )
    ep_id = f"ep_{drama_id}"
    async with get_session_factory()() as s:
        s.add(project)
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id,
                           idx=1, title="第 1 集", status="assets_ready",
                           video_status="pending_model", created_at=_now(),
                           updated_at=_now()))
        s.add(DramaShot(owner_user_id=1, drama_id=drama_id, episode_id=ep_id,
                        idx=1, scene_desc="林昭贴墙移动", asset_ids_json="[]",
                        lines_json="[]"))
        await s.commit()
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
        )).scalars().first()
        return project, shot.id, ep_id


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


# ---------------------------------------------------------------------------
# 归档
# ---------------------------------------------------------------------------

def test_object_key_and_local_path():
    key = archive_mod.object_key("d1", "image", "shot_1.png")
    assert key == "drama/d1/image/shot_1.png"
    assert archive_mod.local_path_for(key).name == "shot_1.png"


@pytest.mark.asyncio
async def test_generate_archives_and_records_key(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.ai import factory as ai_factory
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    project, shot_id, _ep = await _seed()
    fake = _FakeStorage()
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())

    await shots_mod.generate_shot_image(project.id, 1, shot_id, project)
    await archive_mod.flush_archives()

    expected = f"drama/{project.id}/image/shot_{shot_id}.png"
    assert [k for k, _ in fake.archived] == [expected]
    assert fake.archived[0][1].startswith(b"\x89PNG")
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.image_key == expected
        assert shot.image_status == "ready"
        assert Path(shot.image_path).is_file(), "归档后本地文件必须保留"


@pytest.mark.asyncio
async def test_archive_failure_does_not_block(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.ai import factory as ai_factory
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    project, shot_id, _ep = await _seed("d_arch_fail")
    fake = _FakeStorage(fail_archive=True)
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())

    await shots_mod.generate_shot_image(project.id, 1, shot_id, project)
    await archive_mod.flush_archives()

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.image_status == "ready", "归档失败不能影响出片"
        assert shot.image_key is None
        assert Path(shot.image_path).is_file()


@pytest.mark.asyncio
async def test_local_storage_backend_skips_archive(_isolate_data_dir, db_session,
                                                   monkeypatch):
    from backend.app.ai import factory as ai_factory
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    project, shot_id, _ep = await _seed("d_arch_local")

    class _Local:
        archives_remotely = False

    monkeypatch.setattr(archive_mod, "get_storage", lambda: _Local())
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())

    await shots_mod.generate_shot_image(project.id, 1, shot_id, project)
    await archive_mod.flush_archives()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.image_key is None and shot.image_status == "ready"


# ---------------------------------------------------------------------------
# 回源读取
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_media_read_falls_back_to_object_storage(_isolate_data_dir, admin_token,
                                                      monkeypatch):
    from backend.app.api import drama_routes

    from backend.app.core import config as cfgmod

    project, shot_id, _ep = await _seed("d_arch_read")
    missing = Path(cfgmod.settings.DATA_DIR) / "drama" / project.id / "shots" / "missing.png"
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        shot.image_path = str(missing)
        shot.image_key = f"drama/{project.id}/image/shot_{shot_id}.png"
        shot.image_status = "ready"
        await s.commit()

    fake = _FakeStorage(payload=b"FROMCOS")
    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)

    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/shots/{shot_id}/image")
        assert r.status_code == 200, r.text
        assert r.content == b"FROMCOS"
    assert fake.fetched == [f"drama/{project.id}/image/shot_{shot_id}.png"]


@pytest.mark.asyncio
async def test_media_read_404_when_fetch_fails(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import drama_routes

    project, shot_id, _ep = await _seed("d_arch_404")
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        shot.image_path = None
        shot.image_key = f"drama/{project.id}/image/shot_{shot_id}.png"
        await s.commit()

    fake = _FakeStorage(fetch_ok=False)
    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/shots/{shot_id}/image")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_download_episode_falls_back_to_compose_key(_isolate_data_dir, admin_token,
                                                          monkeypatch):
    from backend.app.api import drama_routes

    project, _shot_id, ep_id = await _seed("d_arch_dl")
    from backend.tests.media_fixtures import seed_ready_episode

    async with get_session_factory()() as _s:
        await seed_ready_episode(_s, drama_id=project.id, ep_id=ep_id,
                                 count=1, images=True, videos=False, dialogue=False)
    key = f"drama/{project.id}/compose/ep{ep_id[:8]}_storyboard.mp4"
    # W304：远端模式判缺件看 key + 对象存在；下载还必须有当前报告且 pass
    from backend.app.core import config as _cfgmod
    from backend.app.db.models import DramaGenerationTask
    import json as _json

    monkeypatch.setattr(_cfgmod.settings, "STORAGE_BACKEND", "s3")
    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, ep_id)
        ep.compose_key = key
        s.add(DramaGenerationTask(
            id="drama_task_arch_dl", drama_id=project.id, episode_id=ep_id,
            stage="compose", status="success",
            progress_json=_json.dumps({"qa_report": {
                "schema_version": "drama-qa/v1", "report_id": "qa_arch_dl",
                "episode_id": ep_id, "compose_key": key,
                "overall": {"status": "pass", "missing_items": []},
                "gates": [], "comparable_ratio": None,
            }}),
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    class _RemoteFake(_FakeStorage):
        async def exists(self, k: str) -> bool:
            # 成片与旁挂字幕都在对象存储里
            return k in (key, key[:-4] + ".srt")

    fake = _RemoteFake(payload=b"MP4FROMCOS")
    from backend.app.services import storage as storage_mod

    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    monkeypatch.setattr(archive_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/episodes/{ep_id}/download?variant=storyboard")
        assert r.status_code == 200, r.text
        assert r.content == b"MP4FROMCOS"
    assert fake.fetched == [key]


# ---------------------------------------------------------------------------
# 本地清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cleanup_removes_asr_cache_sidecars(_isolate_data_dir, admin_token):
    """W109：ASR 段落缓存（shot_x.asr.json）没有 DB key，也要随清理删掉。"""
    from backend.app.core import config as cfgmod

    project, shot_id, ep_id = await _seed("d_arch_asr")
    data_dir = Path(cfgmod.settings.DATA_DIR)
    video = data_dir / "drama" / project.id / "video" / f"shot_{shot_id}.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"MP4")
    cache = video.with_suffix(".asr.json")
    cache.write_text('{"version": 1, "fingerprint": {}, "segments": []}', encoding="utf-8")

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        shot.video_path = str(video)
        shot.video_key = f"drama/{project.id}/video/{video.name}"
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{project.id}/cleanup-local")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["asr_cache_deleted"] == 1
        assert body["deleted_files"] >= 1  # 视频本体 + 缓存

    assert not video.exists(), "已归档视频应被清理"
    assert not cache.exists(), "ASR 缓存必须一并清理"





@pytest.mark.asyncio
async def test_cleanup_deletes_only_archived_local_files(_isolate_data_dir, admin_token):
    from backend.app.core import config as cfgmod

    project, shot_id, ep_id = await _seed("d_arch_clean")
    data_dir = Path(cfgmod.settings.DATA_DIR)

    archived_file = data_dir / "drama" / project.id / "shots" / "shot_1.png"
    archived_file.parent.mkdir(parents=True, exist_ok=True)
    archived_file.write_bytes(b"PNG")
    unarchived_file = data_dir / "drama" / project.id / "shots" / "shot_2.png"
    unarchived_file.write_bytes(b"PNG2")

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        shot.image_path = str(archived_file)
        shot.image_key = f"drama/{project.id}/image/shot_1.png"
        shot2 = DramaShot(owner_user_id=1, drama_id=project.id, episode_id=ep_id, idx=2,
                          scene_desc="未归档镜", asset_ids_json="[]", lines_json="[]")
        shot2.image_path = str(unarchived_file)
        s.add(shot2)
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{project.id}/cleanup-local")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["deleted_files"] == 1 and body["kept_remote"] is True

    assert not archived_file.exists(), "已归档文件应被清理"
    assert unarchived_file.exists(), "未归档文件不得删除"


@pytest.mark.asyncio
async def test_cleanup_refused_while_generating(_isolate_data_dir, admin_token):
    project, _shot_id, ep_id = await _seed("d_arch_busy")
    async with get_session_factory()() as s:
        s.add(DramaGenerationTask(
            id="task_busy", owner_user_id=1, drama_id=project.id, episode_id=ep_id,
            stage="video", status="running", created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{project.id}/cleanup-local")
        assert r.status_code == 409

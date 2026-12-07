"""删除语义：删项目/任务 = 删云端产物（DB 先提交，COS 失败不回滚），前缀防误删。"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from backend.app.core.config import settings
from backend.app.db.models import CreationJob, Project
from backend.app.db.session import get_session_factory
from backend.app.services import project as project_mod
from backend.app.services import purge
from backend.app.services.storage import media_key


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeStorage:
    archives_remotely = True

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.purged: list[str] = []

    async def delete_prefix(self, prefix: str) -> int:
        if self.fail:
            raise RuntimeError("cos down")
        self.purged.append(prefix)
        return 2

    async def archive(self, *, key, local_path, content_type=None):
        return True


@pytest.fixture
def fake_storage(monkeypatch):
    fake = _FakeStorage()
    monkeypatch.setattr(purge, "get_storage", lambda: fake)
    monkeypatch.setattr(settings, "S3_PREFIX", "")
    return fake


def _client(token):
    from httpx import ASGITransport, AsyncClient

    from backend.app.main import app
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


# ---------------------------------------------------------------------------
# 有声书项目
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_project_delete_purges_media_and_source_prefixes(_isolate_data_dir,
                                                               db_session, fake_storage):
    src = Path(settings.DATA_DIR) / "uploads" / "proj_p_del.txt"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("书", encoding="utf-8")
    async with get_session_factory()() as s:
        s.add(Project(project_id="p_del", name="待删", status="ready",
                      source_file_path=str(src), source_file_key="projects/p_del/source/x.txt",
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    await project_mod.delete_project("p_del")

    assert fake_storage.purged == [
        media_key("p_del", "", "") + "/",       # 音频/封面/构建产物前缀
        "projects/p_del/source/",               # 源文件前缀
    ]
    assert fake_storage.purged[0] == "p_del/"
    async with get_session_factory()() as s:
        assert await s.get(Project, "p_del") is None
    assert not src.exists()


@pytest.mark.asyncio
async def test_project_delete_survives_cloud_failure(_isolate_data_dir, db_session,
                                                     monkeypatch):
    fake = _FakeStorage(fail=True)
    monkeypatch.setattr(purge, "get_storage", lambda: fake)
    monkeypatch.setattr(settings, "S3_PREFIX", "")
    async with get_session_factory()() as s:
        s.add(Project(project_id="p_fail", name="x", status="ready",
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    await project_mod.delete_project("p_fail")  # 不得抛

    async with get_session_factory()() as s:
        assert await s.get(Project, "p_fail") is None
    assert fake.purged == []


# ---------------------------------------------------------------------------
# 小说任务
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_novel_job_delete_purges_novel_prefix(_isolate_data_dir, db_session,
                                                    admin_token, fake_storage):
    async with get_session_factory()() as s:
        s.add(CreationJob(job_id="job_del", content_type="novel", title="书",
                          status="draft", created_at=_now(), updated_at=_now()))
        await s.commit()
    local = Path(settings.DATA_DIR) / "novel" / "job_del" / "chapters" / "1.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("正文", encoding="utf-8")

    async with _client(admin_token) as c:
        r = await c.delete("/api/novel/jobs/job_del")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] is True

    assert fake_storage.purged == ["novel/job_del/"]
    async with get_session_factory()() as s:
        assert await s.get(CreationJob, "job_del") is None
    assert not (Path(settings.DATA_DIR) / "novel" / "job_del").exists()


# ---------------------------------------------------------------------------
# 漫剧（保持原有行为，仅统一到 purge 入口）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_drama_delete_purges_drama_prefix(_isolate_data_dir, admin_token,
                                                fake_storage):
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects", json={
            "title": "待删漫剧", "logline": "卖点", "audience": "male",
            "genre_major": "玄幻", "genre_minor": "东方玄幻", "theme": "主题",
            "hook": "钩子", "style": "2D国漫厚涂", "episodes_target": 1,
            "duration_target_sec": 90, "aspect_ratio": "9:16",
        })
        assert r.status_code == 200, r.text
        drama_id = r.json()["id"]
        r = await c.delete(f"/api/drama/projects/{drama_id}")
        assert r.status_code == 200, r.text

    assert fake_storage.purged == [f"drama/{drama_id}/"]


# ---------------------------------------------------------------------------
# 前缀防误删 / local 模式
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_id", ["", "  ", ".", "..", "a/b", "../etc",
                                    "projects", "novel", "drama", "x" * 200])
def test_purge_rejects_unsafe_ids(bad_id):
    with pytest.raises(ValueError):
        purge.project_media_prefix(bad_id)
    with pytest.raises(ValueError):
        purge.project_source_prefix(bad_id)
    with pytest.raises(ValueError):
        purge.novel_prefix(bad_id)
    with pytest.raises(ValueError):
        purge.drama_prefix(bad_id)


def test_purge_prefixes_are_project_scoped(monkeypatch):
    monkeypatch.setattr(settings, "S3_PREFIX", "")
    assert purge.project_media_prefix("abc123") == "abc123/"
    assert purge.project_source_prefix("abc123") == "projects/abc123/source/"
    assert purge.novel_prefix("abc123") == "novel/abc123/"
    assert purge.drama_prefix("abc123") == "drama/abc123/"
    # 配置了 S3_PREFIX 时音频前缀跟随，源文件/小说/漫剧前缀不变
    monkeypatch.setattr(settings, "S3_PREFIX", "prod")
    assert purge.project_media_prefix("abc123") == "prod/abc123/"


@pytest.mark.asyncio
async def test_purge_skips_when_storage_local(monkeypatch):
    monkeypatch.setattr(settings, "S3_PREFIX", "")

    class _Local:
        archives_remotely = False

        async def delete_prefix(self, prefix):  # pragma: no cover - 不应被调用
            raise AssertionError("local 模式不应调用 delete_prefix")

    monkeypatch.setattr(purge, "get_storage", lambda: _Local())
    res = await purge.purge_project("p_local")
    assert res["skipped"] is True and res["objects"] == 0 and res["failed"] == 0
    assert await purge.purge_novel_job("job_local") == {
        "kind": "novel", "id": "job_local", "objects": 0, "failed": 0,
        "skipped": True, "prefixes": ["novel/job_local/"],
    }


@pytest.mark.asyncio
async def test_purge_reports_failure_without_raising(monkeypatch):
    fake = _FakeStorage(fail=True)
    monkeypatch.setattr(purge, "get_storage", lambda: fake)
    monkeypatch.setattr(settings, "S3_PREFIX", "")
    res = await purge.purge_novel_job("job_bad")
    assert res["failed"] == 1 and res["objects"] == 0
    assert res["prefixes"] == ["novel/job_bad/"]

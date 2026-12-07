"""通用产物归档（小说正文/成稿、项目源文件）单测（mock storage，离线）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.db.models import CreationJob, NovelChapterDraft, Project
from backend.app.db.session import get_session_factory
from backend.app.services import artifacts
from backend.app.services import project as project_mod
from backend.app.services.novel import files as novel_files
from backend.app.services.novel import orchestrator
from backend.app.services.novel.schemas import ChapterMeta


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeStorage:
    archives_remotely = True

    def __init__(self, *, fail_archive: bool = False, payload: bytes = b"RESTORED"):
        self.fail_archive = fail_archive
        self.payload = payload
        self.archived: list[tuple[str, bytes]] = []
        self.fetched: list[str] = []

    async def archive(self, *, key, local_path, content_type=None):
        if self.fail_archive:
            raise RuntimeError("cos down")
        self.archived.append((key, Path(local_path).read_bytes()))
        return True

    async def fetch_to(self, *, key, dest):
        self.fetched.append(key)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payload)
        return True


@pytest.fixture
def fake_storage(monkeypatch):
    fake = _FakeStorage()
    monkeypatch.setattr(artifacts, "get_storage", lambda: fake)
    return fake


# ---------------------------------------------------------------------------
# 通用归档工具
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_archive_file_success_and_failure(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    fake = _FakeStorage()
    monkeypatch.setattr(artifacts, "get_storage", lambda: fake)
    assert await artifacts.archive_file("x/a.txt", f) is True
    assert fake.archived == [("x/a.txt", b"hello")]

    fake_fail = _FakeStorage(fail_archive=True)
    monkeypatch.setattr(artifacts, "get_storage", lambda: fake_fail)
    assert await artifacts.archive_file("x/a.txt", f) is False


@pytest.mark.asyncio
async def test_fetch_to_restores_file(tmp_path, monkeypatch, fake_storage):
    dest = tmp_path / "sub" / "b.txt"
    assert await artifacts.fetch_to("x/b.txt", dest) is True
    assert dest.read_bytes() == b"RESTORED"
    assert fake_storage.fetched == ["x/b.txt"]


# ---------------------------------------------------------------------------
# 小说章节正文
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_novel_draft_archives_and_records_key(_isolate_data_dir, db_session,
                                                    fake_storage):
    version = await orchestrator._save_draft(
        "job_arch", 1, "第一章正文", ChapterMeta(title="第一章"),
    )
    await artifacts.flush_archives()

    key = f"novel/job_arch/chapters/00001_v{version}.txt"
    assert fake_storage.archived and fake_storage.archived[0][0] == key
    async with get_session_factory()() as s:
        row = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == "job_arch")
        )).scalars().first()
        assert row.body_key == key
        assert Path(row.body_path).is_file(), "归档后本地文件必须保留"


@pytest.mark.asyncio
async def test_novel_draft_archive_failure_does_not_block(_isolate_data_dir, db_session,
                                                          monkeypatch):
    monkeypatch.setattr(artifacts, "get_storage",
                        lambda: _FakeStorage(fail_archive=True))
    version = await orchestrator._save_draft(
        "job_fail", 1, "正文", ChapterMeta(title="第一章"),
    )
    await artifacts.flush_archives()
    async with get_session_factory()() as s:
        row = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == "job_fail")
        )).scalars().first()
        assert row.version == version
        assert row.body_key is None
        assert Path(row.body_path).is_file()


@pytest.mark.asyncio
async def test_novel_chapter_restores_when_local_missing(_isolate_data_dir, db_session,
                                                         fake_storage):
    missing = (Path(__import__("backend.app.core.config", fromlist=["settings"]).settings.DATA_DIR)
               / "novel" / "job_res" / "chapters" / "00001_v1.txt")
    async with get_session_factory()() as s:
        s.add(NovelChapterDraft(job_id="job_res", chapter_idx=1, version=1,
                                title="第一章", body_path=str(missing),
                                body_key="novel/job_res/chapters/00001_v1.txt",
                                status="final", created_at=_now(), updated_at=_now()))
        await s.commit()

    restored = await novel_files.ensure_chapter_files("job_res")
    assert restored == 1
    assert missing.is_file() and missing.read_bytes() == b"RESTORED"
    assert fake_storage.fetched == ["novel/job_res/chapters/00001_v1.txt"]


@pytest.mark.asyncio
async def test_finalize_archives_final_md(_isolate_data_dir, db_session, fake_storage,
                                          monkeypatch):
    from backend.app.core.config import settings

    def _fake_assemble(title, chapters, metadata):
        return "# 成稿"

    monkeypatch.setattr(orchestrator.exporter, "assemble_markdown", _fake_assemble)

    body = Path(settings.DATA_DIR) / "novel" / "job_fin" / "chapters" / "00001_v1.txt"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text("正文", encoding="utf-8")
    async with get_session_factory()() as s:
        s.add(CreationJob(job_id="job_fin", content_type="novel", title="书",
                          status="draft", created_at=_now(), updated_at=_now()))
        s.add(NovelChapterDraft(job_id="job_fin", chapter_idx=1, version=1,
                                title="第一章", body_path=str(body), status="final",
                                created_at=_now(), updated_at=_now()))
        await s.commit()

    await orchestrator.finalize_job("job_fin")
    await artifacts.flush_archives()

    final = Path(settings.DATA_DIR) / "novel" / "job_fin" / "final.md"
    assert final.is_file() and final.read_text(encoding="utf-8") == "# 成稿"
    async with get_session_factory()() as s:
        job = await s.get(CreationJob, "job_fin")
        assert job.final_md_key == "novel/job_fin/final.md"


# ---------------------------------------------------------------------------
# 有声书项目源文件
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_project_source_archived_and_restored(_isolate_data_dir, db_session,
                                                    fake_storage):
    async with get_session_factory()() as s:
        s.add(Project(project_id="p_src", name="源文件书", status="imported",
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    from backend.app.services.project import _store_imported_source
    await _store_imported_source("p_src", b"book text", "夜海灯塔.txt", "utf-8",
                                 ".txt", None)
    await artifacts.flush_archives()

    async with get_session_factory()() as s:
        p = await s.get(Project, "p_src")
        assert p.source_file_key == "projects/p_src/source/proj_p_src.txt"
        path = Path(p.source_file_path)
        assert path.is_file() and path.read_bytes() == b"book text"

        path.unlink()
        from backend.app.services.project import _ensure_source_local
        assert await _ensure_source_local(p) is True
        assert path.read_bytes() == b"RESTORED"
    assert "projects/p_src/source/proj_p_src.txt" in fake_storage.fetched


@pytest.mark.asyncio
async def test_project_source_archive_failure_does_not_block(_isolate_data_dir, db_session,
                                                             monkeypatch):
    monkeypatch.setattr(artifacts, "get_storage",
                        lambda: _FakeStorage(fail_archive=True))
    async with get_session_factory()() as s:
        s.add(Project(project_id="p_fail", name="x", status="imported",
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    from backend.app.services.project import _store_imported_source
    await _store_imported_source("p_fail", b"text", "a.txt", "utf-8", ".txt", None)
    await artifacts.flush_archives()

    async with get_session_factory()() as s:
        p = await s.get(Project, "p_fail")
        assert p.source_file_key is None
        assert Path(p.source_file_path).is_file()

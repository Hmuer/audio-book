"""存量产物回填：幂等、失败不写 key、dry-run 不上传、limit 可续跑。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.db.models import CreationJob, NovelChapterDraft, Project
from backend.app.db.session import get_session_factory
from backend.app.services import backfill


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeStorage:
    archives_remotely = True

    def __init__(self, *, fail_archive: bool = False, raise_archive: bool = False):
        self.fail_archive = fail_archive
        self.raise_archive = raise_archive
        self.objects: set[str] = set()
        self.archived: list[tuple[str, int]] = []
        self.exists_calls: list[str] = []

    async def archive(self, *, key, local_path, content_type=None):
        if self.raise_archive:
            raise RuntimeError("cos down")
        if self.fail_archive:
            return False
        self.archived.append((key, Path(local_path).stat().st_size))
        self.objects.add(key)
        return True

    async def exists(self, key):
        self.exists_calls.append(key)
        return key in self.objects

    async def fetch_to(self, *, key, dest):
        return False

    async def delete_prefix(self, prefix):
        return 0


async def _seed(tmp_path: Path, *, with_missing_local: bool = False) -> dict:
    """建三类存量：章节正文、成稿、项目源文件（本地文件真实存在）。"""
    base = Path(settings.DATA_DIR)
    chapter = base / "novel" / "job_bf" / "chapters" / "00001_v1.txt"
    final = base / "novel" / "job_bf" / "final.md"
    source = base / "uploads" / "proj_p_bf.txt"
    for p, text in ((chapter, "第一章正文"), (final, "# 成稿"), (source, "整本书")):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    if with_missing_local:
        chapter.unlink()

    async with get_session_factory()() as s:
        s.add(CreationJob(
            job_id="job_bf", content_type="novel", title="书", status="draft",
            result_json=json.dumps({"final_md": str(final)}, ensure_ascii=False),
            created_at=_now(), updated_at=_now(),
        ))
        s.add(NovelChapterDraft(
            job_id="job_bf", chapter_idx=1, version=1, title="第一章",
            body_path=str(chapter), status="final",
            created_at=_now(), updated_at=_now(),
        ))
        s.add(Project(project_id="p_bf", name="源文件书", status="imported",
                      source_file_path=str(source),
                      created_at=_now(), updated_at=_now()))
        await s.commit()
    return {"chapter": chapter, "final": final, "source": source}


async def _keys():
    async with get_session_factory()() as s:
        draft = (await s.execute(select(NovelChapterDraft))).scalars().one()
        job = await s.get(CreationJob, "job_bf")
        project = await s.get(Project, "p_bf")
        return draft.body_key, job.final_md_key, project.source_file_key


@pytest.mark.asyncio
async def test_backfill_archives_all_three_kinds_and_keeps_local(_isolate_data_dir,
                                                                 db_session, tmp_path):
    paths = await _seed(tmp_path)
    fake = _FakeStorage()
    stats = await backfill.run_backfill(storage=fake)

    assert {k: v.archived for k, v in stats.items()} == {
        "chapters": 1, "final": 1, "sources": 1,
    }
    assert {k: v.failed for k, v in stats.items()} == {
        "chapters": 0, "final": 0, "sources": 0,
    }
    body_key, final_key, source_key = await _keys()
    assert body_key == "novel/job_bf/chapters/00001_v1.txt"
    assert final_key == "novel/job_bf/final.md"
    assert source_key == "projects/p_bf/source/proj_p_bf.txt"
    assert fake.objects == {body_key, final_key, source_key}
    # 回填不是清理：本地文件必须都还在
    assert all(p.is_file() for p in paths.values())


@pytest.mark.asyncio
async def test_backfill_is_idempotent_second_run_all_skipped(_isolate_data_dir,
                                                             db_session, tmp_path):
    await _seed(tmp_path)
    fake = _FakeStorage()
    await backfill.run_backfill(storage=fake)
    first_calls = len(fake.archived)

    stats = await backfill.run_backfill(storage=fake)
    assert {k: v.skipped for k, v in stats.items()} == {
        "chapters": 1, "final": 1, "sources": 1,
    }
    assert all(v.archived == 0 for v in stats.values())
    assert len(fake.archived) == first_calls == 3
    # 判定跳过前确实查了远端对象
    assert "novel/job_bf/chapters/00001_v1.txt" in fake.exists_calls


@pytest.mark.asyncio
async def test_backfill_dry_run_uploads_nothing_and_writes_no_key(_isolate_data_dir,
                                                                  db_session, tmp_path):
    await _seed(tmp_path)
    fake = _FakeStorage()
    stats = await backfill.run_backfill(storage=fake, dry_run=True)

    assert {k: v.archived for k, v in stats.items()} == {
        "chapters": 1, "final": 1, "sources": 1,
    }
    assert sum(v.bytes for v in stats.values()) > 0
    assert fake.archived == []
    assert await _keys() == (None, None, None)


@pytest.mark.asyncio
async def test_backfill_failure_does_not_write_key_but_keeps_local(_isolate_data_dir,
                                                                   db_session, tmp_path):
    paths = await _seed(tmp_path)
    fake = _FakeStorage(raise_archive=True)
    stats = await backfill.run_backfill(storage=fake)

    assert {k: v.failed for k, v in stats.items()} == {
        "chapters": 1, "final": 1, "sources": 1,
    }
    assert all(v.archived == 0 for v in stats.values())
    assert await _keys() == (None, None, None)
    assert all(p.is_file() for p in paths.values())


@pytest.mark.asyncio
async def test_backfill_local_storage_skips_everything(_isolate_data_dir, db_session,
                                                       tmp_path):
    await _seed(tmp_path)
    fake = _FakeStorage()
    fake.archives_remotely = False
    stats = await backfill.run_backfill(storage=fake)

    assert all(v.scanned == 0 and v.skipped == 0 for v in stats.values())
    assert fake.archived == []
    assert await _keys() == (None, None, None)


@pytest.mark.asyncio
async def test_backfill_limit_progresses_across_runs(_isolate_data_dir, db_session,
                                                     tmp_path):
    """limit 按「实际上传」计数：反复执行能持续推进，不被已归档记录卡住。"""
    base = Path(settings.DATA_DIR)
    async with get_session_factory()() as s:
        for idx in (1, 2, 3):
            path = base / "novel" / "job_lim" / "chapters" / f"0000{idx}_v1.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"第{idx}章", encoding="utf-8")
            s.add(NovelChapterDraft(
                job_id="job_lim", chapter_idx=idx, version=1, title=f"第{idx}章",
                body_path=str(path), status="final",
                created_at=_now(), updated_at=_now(),
            ))
        await s.commit()

    fake = _FakeStorage()
    first = await backfill.backfill_chapters(storage=fake, limit=1)
    assert first.archived == 1
    second = await backfill.backfill_chapters(storage=fake, limit=1)
    assert second.archived == 1 and second.skipped == 1
    third = await backfill.backfill_chapters(storage=fake, limit=1)
    assert third.archived == 1 and third.skipped == 2
    done = await backfill.backfill_chapters(storage=fake, limit=1)
    assert done.archived == 0 and done.skipped == 3
    assert len(fake.archived) == 3


@pytest.mark.asyncio
async def test_backfill_missing_local_counts_and_skips(_isolate_data_dir, db_session,
                                                       tmp_path):
    await _seed(tmp_path, with_missing_local=True)
    fake = _FakeStorage()
    stats = await backfill.run_backfill(storage=fake, kinds=("chapters", "final"))

    assert stats["chapters"].missing == 1
    assert stats["chapters"].archived == 0
    assert stats["chapters"].failed == 0
    assert stats["final"].archived == 1


@pytest.mark.asyncio
async def test_backfill_repairs_key_whose_object_is_gone(_isolate_data_dir, db_session,
                                                         tmp_path):
    """DB 有 key 但远端对象已丢失 → 用同一个 key 重传修复，不新建 key。"""
    await _seed(tmp_path)
    async with get_session_factory()() as s:
        draft = (await s.execute(select(NovelChapterDraft))).scalars().one()
        draft.body_key = "novel/job_bf/chapters/00001_v1.txt"  # 远端并不存在
        await s.commit()

    fake = _FakeStorage()  # objects 为空 → exists 返回 False
    stats = await backfill.backfill_chapters(storage=fake)
    assert stats.archived == 1 and stats.skipped == 0
    assert fake.archived[0][0] == "novel/job_bf/chapters/00001_v1.txt"
    body_key, _, _ = await _keys()
    assert body_key == "novel/job_bf/chapters/00001_v1.txt"

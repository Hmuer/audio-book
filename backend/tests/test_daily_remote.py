"""日报对象存储层测试（用内存 FakeStorage，不访问真实 COS）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest_plugins = ("pytest_asyncio",)

DATE = "2025-11-24"


class FakeStorage:
    name = "fake"
    archives_remotely = True

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def archive(self, *, key: str, local_path: Path, content_type: str | None = None) -> bool:
        self.objects[key] = local_path.read_bytes()
        return True

    async def put_bytes(self, *, key: str, data: bytes, content_type: str | None = None) -> bool:
        self.objects[key] = bytes(data)
        return True

    async def fetch_to(self, *, key: str, dest: Path) -> bool:
        data = self.objects.get(key)
        if data is None:
            return False
        dest.write_bytes(data)
        return True

    async def read_bytes(self, key: str, *, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
        return self.objects.get(key)

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    async def delete_key(self, key: str) -> None:
        self.objects.pop(key, None)

    async def delete_prefix(self, prefix: str) -> int:
        keys = [k for k in self.objects if k.startswith(prefix)]
        for k in keys:
            self.objects.pop(k, None)
        return len(keys)

    async def exists(self, key: str) -> bool:
        return key in self.objects

    def url(self, key: str, *, filename: str | None = None, disposition: str = "inline") -> str:
        return f"https://cos.example/{key}"


@pytest.fixture
def fake_storage(monkeypatch, tmp_path):
    from backend.app.core import config as cfgmod
    from backend.app.services import storage as storage_mod

    fake = FakeStorage()
    monkeypatch.setattr(cfgmod.settings, "DAILY_OUTPUT_DIR", tmp_path / "daily")
    monkeypatch.setattr(cfgmod.settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    (tmp_path / "daily").mkdir(parents=True, exist_ok=True)
    return fake


def _seed(tmp_path: Path) -> None:
    from backend.app.core.mp3_util import make_silent_mp3
    from backend.app.services.daily import store

    base = store.issue_dir(DATE)
    base.mkdir(parents=True, exist_ok=True)
    (base / store.AUDIO_NAME).write_bytes(make_silent_mp3(500))
    (base / store.SCRIPT_NAME).write_text("各位好，这是口播稿。", encoding="utf-8")
    (base / store.SHOWNOTES_NAME).write_text("# 本期简介\n\n- 信源", encoding="utf-8")
    (base / store.SUBTITLES_LRC_NAME).write_text("[00:00:00.000]各位好\n", encoding="utf-8")
    (base / store.SUBTITLES_NAME).write_text("1\n00:00:00,000 --> 00:00:01,000\n各位好\n", encoding="utf-8")
    meta = {
        "date": DATE, "title": "测试标题", "created_at": "2025-11-24T08:00:00",
        "duration_ms": 500, "item_count": 1, "topics": [], "sections": {},
        "stats": {}, "review": {"decision": "approve"},
        "show": {"title": "科技前沿日报"},
    }
    store.write_json(base / store.META_NAME, meta)


@pytest.mark.asyncio
async def test_archive_upload_and_delete_local(fake_storage, tmp_path):
    from backend.app.services.daily import remote, store

    _seed(tmp_path)
    meta = store.load_meta(DATE)
    assert await remote.archive_issue(DATE, meta) is True

    keys = set(fake_storage.objects)
    assert remote.key(DATE, store.META_NAME) in keys
    assert remote.key(DATE, store.AUDIO_NAME) in keys
    assert remote.key(DATE, "package.zip") in keys
    assert not store.issue_dir(DATE).exists(), "归档成功后必须删除本地目录"

    # 远端回源：详情/列表/去重数据都可用
    remote_meta = await store.ameta(DATE)
    assert remote_meta["title"] == "测试标题"
    detail = await store.aread_issue(DATE)
    assert "口播稿" in detail["script_md"]
    assert detail["issue"]["has_audio"] is True
    assert [i["date"] for i in await store.alist_issues()] == [DATE]
    assert (await store.aprevious_topics(days=7)) == []


@pytest.mark.asyncio
async def test_archive_failure_keeps_local(fake_storage, tmp_path, monkeypatch):
    from backend.app.services.daily import remote, store

    _seed(tmp_path)

    async def broken_archive(**_kwargs) -> bool:
        return False

    monkeypatch.setattr(fake_storage, "archive", broken_archive)
    assert await remote.archive_issue(DATE, store.load_meta(DATE)) is False
    assert store.issue_dir(DATE).is_dir(), "归档失败时必须保留本地文件"

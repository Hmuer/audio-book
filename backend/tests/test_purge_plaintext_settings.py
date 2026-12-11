"""W147 一次性迁移脚本：清理 app_settings 里遗留的敏感凭据明文行。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from backend.app.db.models import AppSetting
from backend.app.db.session import get_session_factory
from backend.scripts.purge_plaintext_settings import purge_sensitive_rows


async def _seed(rows: dict[str, object]) -> None:
    factory = get_session_factory()
    async with factory() as s:
        async with s.begin():
            for k, v in rows.items():
                stmt = sqlite_insert(AppSetting).values(key=k, value=json.dumps(v))
                stmt = stmt.on_conflict_do_update(
                    index_elements=[AppSetting.key],
                    set_={"value": stmt.excluded.value},
                )
                await s.execute(stmt)


async def _keys() -> set[str]:
    factory = get_session_factory()
    async with factory() as s:
        return {k for (k,) in (await s.execute(select(AppSetting.key))).all()}


@pytest.fixture(autouse=True)
def _clean_env_secrets(monkeypatch):
    """默认把「环境提供」设为空，避免宿主环境变量影响判定。"""
    from backend.app.core import config as cfg

    for k in ("S3_ACCESS_KEY", "S3_SECRET_KEY", "LLM_API_KEY"):
        monkeypatch.setattr(cfg.settings, k, "")


@pytest.mark.asyncio
async def test_dry_run_reports_without_deleting(_isolate_data_dir, db_session):
    await _seed({
        "S3_ACCESS_KEY": "AKID-plain-in-db-1234",
        "S3_SECRET_KEY": "sk-plain-in-db-5678",
        "NOVEL_CHAPTER_WORDS": 3000,   # 非敏感，必须保留
    })
    res = await purge_sensitive_rows(apply=False)
    assert {r["key"] for r in res["rows"]} == {"S3_ACCESS_KEY", "S3_SECRET_KEY"}
    assert res["deleted"] == []
    assert set(res["blocked"]) == {"S3_ACCESS_KEY", "S3_SECRET_KEY"}
    assert await _keys() == {"S3_ACCESS_KEY", "S3_SECRET_KEY", "NOVEL_CHAPTER_WORDS"}


@pytest.mark.asyncio
async def test_apply_deletes_only_env_covered_rows(_isolate_data_dir, db_session, monkeypatch):
    """默认只删「.env/环境变量已提供」的键，避免删完凭据彻底消失。"""
    from backend.app.core import config as cfg

    await _seed({
        "S3_ACCESS_KEY": "AKID-plain-in-db-1234",
        "S3_SECRET_KEY": "sk-plain-in-db-5678",
        "NOVEL_CHAPTER_WORDS": 3000,
    })
    monkeypatch.setattr(cfg.settings, "S3_ACCESS_KEY", "env-provided-value")

    res = await purge_sensitive_rows(apply=True)
    assert res["deleted"] == ["S3_ACCESS_KEY"]
    assert res["blocked"] == ["S3_SECRET_KEY"], "环境未提供的键默认不删"
    assert res["remaining_after"] == ["S3_SECRET_KEY"]
    assert await _keys() == {"S3_SECRET_KEY", "NOVEL_CHAPTER_WORDS"}


@pytest.mark.asyncio
async def test_force_deletes_uncovered(_isolate_data_dir, db_session):
    await _seed({"S3_ACCESS_KEY": "AKID-plain-in-db-1234",
                 "S3_SECRET_KEY": "sk-plain-in-db-5678"})
    res = await purge_sensitive_rows(apply=True, force=True)
    assert sorted(res["deleted"]) == ["S3_ACCESS_KEY", "S3_SECRET_KEY"]
    assert res["remaining_after"] == []
    assert "NOVEL_CHAPTER_WORDS" not in await _keys()


@pytest.mark.asyncio
async def test_only_keys_filter(_isolate_data_dir, db_session):
    await _seed({"S3_ACCESS_KEY": "a", "S3_SECRET_KEY": "b"})
    res = await purge_sensitive_rows(apply=True, force=True, only_keys={"S3_SECRET_KEY"})
    assert res["deleted"] == ["S3_SECRET_KEY"]
    assert await _keys() == {"S3_ACCESS_KEY"}


@pytest.mark.asyncio
async def test_no_rows_is_noop(_isolate_data_dir, db_session):
    await _seed({"NOVEL_CHAPTER_WORDS": 3000})
    res = await purge_sensitive_rows(apply=True)
    assert res["rows"] == [] and res["deleted"] == []


def test_sensitive_key_rule_covers_reported_keys():
    """规则必须覆盖审计点名的键，且不误伤额度类参数。"""
    from backend.app.core.config import is_sensitive_setting_key

    for k in ("S3_ACCESS_KEY", "S3_SECRET_KEY", "LLM_API_KEY", "TTS_API_KEY",
              "DAILY_FEED_KEY", "INSPIRATION_ALERT_WEBHOOK", "JWT_SECRET"):
        assert is_sensitive_setting_key(k), k
    for k in ("NOVEL_CHAPTER_MAX_TOKENS", "NOVEL_CONTEXT_TOKEN_BUDGET",
              "DRAMA_IMAGE_PROVIDER", "NOVEL_CHAPTER_WORDS", "PORT"):
        assert not is_sensitive_setting_key(k), k
# -*- coding: utf-8 -*-
"""W393 名称台账：同项目唯一、幂等、锁定、留痕、owner 隔离、旧库补列。

全部直接打 service 层（`db_session` fixture 已 init_db），不经 HTTP；
HTTP 契约在 `test_naming_api_w393.py` 里测。
"""
from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.app.db.session import init_db
from backend.app.services.naming import NamingError
from backend.app.services.naming.ledger import (
    adopt_entry,
    clear_slot,
    list_entries,
    project_name_list,
    set_lock,
    write_entry,
)


async def _write(session, *, slot="protagonist", kind="P", name="陆沉舟", owner_user_id=1,
                 owner_type="inspiration", owner_id="1", **kw):
    return await write_entry(session, owner_user_id=owner_user_id, owner_type=owner_type,
                             owner_id=owner_id, slot=slot, kind=kind, name=name, **kw)


# ------------------------------------------------------------------ 基本写入
async def test_write_and_read_back(db_session):
    result = await _write(db_session)
    assert result["created"] is True
    entry = result["entry"]
    assert entry["name"] == "陆沉舟"
    assert entry["slot"] == "protagonist"
    assert entry["owner_type"] == "inspiration"
    assert entry["owner_id"] == "1"
    assert "normalized_name" not in entry  # 归一化只在库里比对，不对外暴露
    assert entry["name"] == "陆沉舟"
    listed = await list_entries(db_session, owner_user_id=1, owner_type="inspiration", owner_id="1")
    assert [e["slot"] for e in listed] == ["protagonist"]
    assert await project_name_list(db_session, owner_user_id=1,
                                   owner_type="inspiration", owner_id="1") == ["陆沉舟"]


async def test_same_name_same_slot_is_idempotent(db_session):
    first = await _write(db_session)
    row_id = first["entry"]["id"]
    second = await _write(db_session, name="陆沉舟", locked=True)
    assert second["entry"]["id"] == row_id, "同槽位同名写不应产生新行"
    assert second["entry"]["locked"] is True
    rows = await list_entries(db_session, owner_user_id=1, owner_type="inspiration",
                              owner_id="1", include_superseded=True)
    assert len(rows) == 1
    assert rows[0]["locked"] is True


async def test_different_name_supersedes_and_keeps_history(db_session):
    first = await _write(db_session)
    await _write(db_session, name="林晚晴")
    active = await list_entries(db_session, owner_user_id=1, owner_type="inspiration", owner_id="1")
    assert len(active) == 1 and active[0]["name"] == "林晚晴"
    history = await list_entries(db_session, owner_user_id=1, owner_type="inspiration",
                                 owner_id="1", include_superseded=True)
    assert len(history) == 2
    assert {h["name"] for h in history} == {"陆沉舟", "林晚晴"}
    assert [h for h in history if h["superseded"]][0]["name"] == "陆沉舟"


# ------------------------------------------------------------------ 唯一性
async def test_same_project_cross_slot_same_name_conflicts(db_session):
    await _write(db_session, slot="protagonist", kind="P", name="青云")
    with pytest.raises(NamingError) as exc:
        await _write(db_session, slot="master", kind="P", name="青云")
    assert exc.value.code == "name_conflict"
    # 归一化后比对：全角/空白差异也算同一个人名
    with pytest.raises(NamingError):
        await _write(db_session, slot="master", kind="P", name=" 青 云 ")


async def test_cross_project_same_name_is_allowed(db_session):
    await _write(db_session, owner_id="1", name="陆沉舟")
    # 不同项目（owner_id 变）
    other = await _write(db_session, owner_id="2", name="陆沉舟")
    assert other["created"] is True
    # 另一个用户的另一个项目：也放行（owner_id 是全局唯一 id，跨用户同名不该互相阻断）
    other_user = await _write(db_session, owner_user_id=2, owner_id="9", name="陆沉舟")
    assert other_user["created"] is True


async def test_partial_unique_index_blocks_duplicate_active_name(db_session):
    """DB 侧兜底：绕过 service 直接插两行同名活跃记录必须被部分唯一索引挡住。"""
    await db_session.execute(text(
        "INSERT INTO name_ledger (owner_user_id, owner_type, owner_id, slot, kind, name,"
        " normalized_name, tone_json, tags_json, source, locked, superseded, created_at, updated_at)"
        " VALUES (1, 'inspiration', '1', 'a', 'P', '陆沉舟', '陆沉舟', '[]', '[]', 'manual', 0, 0,"
        " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    ))
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await db_session.execute(text(
            "INSERT INTO name_ledger (owner_user_id, owner_type, owner_id, slot, kind, name,"
            " normalized_name, tone_json, tags_json, source, locked, superseded, created_at, updated_at)"
            " VALUES (1, 'inspiration', '1', 'b', 'P', '陆沉舟', '陆沉舟', '[]', '[]', 'manual', 0, 0,"
            " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        ))
    await db_session.rollback()


async def test_superseded_rows_do_not_block_name_reuse(db_session):
    await _write(db_session, slot="a", name="陆沉舟")
    await _write(db_session, slot="a", name="林晚晴")   # a 槽换名，旧行 superseded
    result = await _write(db_session, slot="b", name="陆沉舟")
    assert result["created"] is True


# ------------------------------------------------------------------ 锁定与清除
async def test_lock_blocks_rename(db_session):
    await _write(db_session, name="青云宗")
    locked = await set_lock(db_session, owner_user_id=1, owner_type="inspiration",
                            owner_id="1", slot="protagonist", locked=True)
    assert locked["entry"]["locked"] is True
    with pytest.raises(NamingError) as exc:
        await _write(db_session, name="林晚晴")
    assert exc.value.code == "slot_locked"
    assert "青云宗" in exc.value.detail
    await set_lock(db_session, owner_user_id=1, owner_type="inspiration",
                   owner_id="1", slot="protagonist", locked=False)
    result = await _write(db_session, name="林晚晴")
    assert result["entry"]["name"] == "林晚晴"


async def test_lock_unknown_slot_raises(db_session):
    with pytest.raises(NamingError) as exc:
        await set_lock(db_session, owner_user_id=1, owner_type="inspiration",
                       owner_id="1", slot="ghost", locked=True)
    assert "还没有记录" in exc.value.detail


async def test_clear_keeps_trace(db_session):
    await _write(db_session, name="陆沉舟", locked=True)
    cleared = await clear_slot(db_session, owner_user_id=1, owner_type="inspiration",
                               owner_id="1", slot="protagonist")
    assert cleared["entry"]["name"] is None
    assert cleared["entry"]["locked"] is False
    names = await project_name_list(db_session, owner_user_id=1,
                                    owner_type="inspiration", owner_id="1")
    assert names == []
    history = await list_entries(db_session, owner_user_id=1, owner_type="inspiration",
                                 owner_id="1", include_superseded=True)
    assert {h["name"] for h in history} == {"陆沉舟", None}


# ------------------------------------------------------------------ 归属隔离 / 校验
async def test_owner_isolation(db_session):
    await _write(db_session, owner_user_id=1, owner_id="7", name="陆沉舟")
    assert await list_entries(db_session, owner_user_id=2, owner_type="inspiration",
                              owner_id="7") == []
    assert await list_entries(db_session, owner_user_id=1, owner_type="inspiration",
                              owner_id="8") == []


async def test_handwritten_name_only_rejects_template_and_control(db_session):
    # 禁词不再是台账硬拦（手填名可有意为之）；{{ }} 与控制字符必须拒
    ok = await _write(db_session, name="青云宗")
    assert ok["entry"]["name"] == "青云宗"
    for bad in ("{{name}}", "}}", "陆\x00沉舟"):
        with pytest.raises(NamingError):
            await _write(db_session, name=bad)


async def test_invalid_owner_and_slot(db_session):
    with pytest.raises(NamingError) as exc:
        await write_entry(db_session, owner_user_id=1, owner_type="bad", owner_id="1",
                          slot="a", kind="P", name="x")
    assert "owner_type" in exc.value.detail
    with pytest.raises(NamingError):
        await write_entry(db_session, owner_user_id=1, owner_type="inspiration", owner_id="1",
                          slot="", kind="P", name="x")
    with pytest.raises(NamingError):
        await write_entry(db_session, owner_user_id=1, owner_type="inspiration", owner_id="1",
                          slot="a", kind="NOPE", name="x")


async def test_adopt_entry_writes_single_candidate(db_session):
    cand = {"name": "沈砺", "pinyin": "shěn lì", "tone": ["冷"], "tags": ["tone:冷"]}
    result = await adopt_entry(db_session, owner_user_id=1, owner_type="novel",
                               owner_id="abc", slot="protagonist", kind="P",
                               candidate=cand, seed=42, naming_version="v1",
                               stage_version="1")
    assert result["created"] is True
    entry = result["entry"]
    assert entry["name"] == "沈砺" and entry["source"] == "auto"
    assert entry["seed"] == 42 and entry["naming_version"] == "v1"


# ------------------------------------------------------------------ 旧库迁移
async def test_legacy_db_migration_is_idempotent(tmp_path, monkeypatch):
    """旧库（无 name_ledger、inspiration_items 无 name_slots_json）→ init_db 连跑两次。"""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE inspiration_items (
            id INTEGER NOT NULL PRIMARY KEY,
            owner_user_id INTEGER,
            run_id VARCHAR(64) NOT NULL,
            item_date DATE NOT NULL,
            title VARCHAR(256) NOT NULL,
            dedupe_key VARCHAR(64) NOT NULL,
            status VARCHAR(16) DEFAULT 'new',
            originality_status VARCHAR(16) DEFAULT 'unknown',
            created_at DATETIME,
            updated_at DATETIME
        );
        INSERT INTO inspiration_items (owner_user_id, run_id, item_date, title, dedupe_key)
        VALUES (1, 'r1', '2026-01-01', '旧条目', 'k1');
        """
    )
    conn.commit()
    conn.close()

    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from backend.app.db import session as sessmod

    sessmod._engine = None
    sessmod._session_factory = None

    await init_db()
    await init_db()  # 幂等

    conn = sqlite3.connect(db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(inspiration_items)")}
    assert "name_slots_json" in cols, "补列清单没有生效"
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "name_ledger" in tables, "新表没有 create_all 出来"
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(name_ledger)")}
    assert "ux_name_ledger_slot" in indexes
    assert "ux_name_ledger_active_name" in indexes
    old_rows = conn.execute("SELECT COUNT(*) FROM inspiration_items").fetchone()[0]
    assert old_rows == 1, "旧数据被迁移弄丢了"
    conn.close()

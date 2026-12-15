"""W204：P0 数据库层（新表/新列/索引/旧库 ALTER）契约一致性测试。

契约：docs/research/drama-2026-12/contracts-editing-versioning-qa.md §A.5 / §B.1 / §C.2 / §D.2

覆盖：
1. 新库建全（3 张新表 + 7 处新列）；
2. 旧库（缺新列/新表）启动迁移后补齐，旧行默认值正确；
3. 连续迁移两次不重复、不报错；
4. 索引与唯一约束存在（含行为验证：重复 attempt 被唯一约束拒绝）；
5. 契约列出的每个字段逐字段存在（防漏）。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

# ---------------------------------------------------------------------------
# 契约字段清单（逐字段断言，名字照抄契约）
# ---------------------------------------------------------------------------

EXPECTED_TABLE_COLUMNS: dict[str, set[str]] = {
    # §B.1
    "drama_content_version": {
        "id", "drama_id", "target_type", "target_id", "version",
        "content_json", "content_hash", "source", "base_version", "task_id",
        "edit_note", "actor_user_id", "locked", "created_at",
    },
    # §A.5
    "drama_content_invalidation": {
        "id", "drama_id", "source_version_id", "source_target_type",
        "source_target_id", "affected_episode_ids_json",
        "affected_shot_ids_json", "status", "decision_note",
        "decided_by_user_id", "created_at", "decided_at",
    },
    # §D.2
    "drama_shot_candidates": {
        "id", "drama_id", "episode_id", "shot_id", "kind", "attempt",
        "path", "key", "prompt_hash", "model", "qa_json", "status",
        "created_at", "selected_at", "selected_by_user_id",
    },
}

# 7 处新列（§C.2 三列 + §A.5 两列 + §D.2 两列）
EXPECTED_NEW_COLUMNS: dict[str, dict[str, str]] = {
    "drama_usage": {
        "refund_state": "VARCHAR(16)",
        "object_type": "VARCHAR(16)",
        "object_id": "VARCHAR(64)",
    },
    "drama_episodes": {
        "content_stale_json": "TEXT",
        "quality_retry_count": "INTEGER",
    },
    "drama_shots": {
        "image_attempt": "INTEGER",
        "image_qa_json": "TEXT",
    },
}

EXPECTED_INDEXES: dict[str, set[str]] = {
    "drama_content_version": {
        "ux_drama_content_version", "ix_drama_content_version_target",
        "ix_drama_content_version_drama_id",
    },
    "drama_content_invalidation": {"ix_drama_content_invalidation_drama"},
    "drama_shot_candidates": {
        "ux_drama_shot_candidates_attempt",
        "ix_drama_shot_candidates_shot_kind_status",
        "ix_drama_shot_candidates_drama_id",
        "ix_drama_shot_candidates_episode_id",
        "ix_drama_shot_candidates_shot_id",
    },
    "drama_usage": {"ix_drama_usage_object"},
}


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _columns(session, table: str) -> dict[str, dict]:
    rows = (await session.execute(text(f"PRAGMA table_info({table})"))).all()
    # cid, name, type, notnull, dflt_value, pk
    return {r[1]: {"type": r[2], "notnull": r[3], "default": r[4], "pk": r[5]}
            for r in rows}


async def _index_names(session, table: str) -> dict[str, bool]:
    """返回 {索引名: 是否唯一}（含 SQLite 自动索引）。"""
    rows = (await session.execute(text(f"PRAGMA index_list({table})"))).all()
    return {r[1]: bool(r[2]) for r in rows}


async def _seed_legacy_rows(session) -> None:
    """插入旧数据，用于断言「删列后重新 ALTER」的默认值。

    用 ORM 插入（省去几十个 NOT NULL 列），随后测试把新列 DROP 再让迁移重新 ADD，
    旧行就落到契约要求的默认值上——与升级前旧行的迁移结果等价。
    """
    from backend.app.db.models import (
        DramaEpisode, DramaProject, DramaShot, DramaUsage,
    )

    session.add(DramaProject(id="d_legacy", title="旧项目", budget_cny=8.0, spent_cny=0.0))
    session.add(DramaEpisode(
        id="ep_legacy", drama_id="d_legacy", idx=1, title="第1集",
        status="draft", video_status="pending_model", text_status="draft",
    ))
    session.add(DramaShot(
        drama_id="d_legacy", episode_id="ep_legacy", idx=1, scene_desc="旧镜",
        asset_ids_json="[]", lines_json="[]", duration_sec=5,
        image_status="ready", audio_status="pending", video_status="pending",
    ))
    session.add(DramaUsage(
        drama_id="d_legacy", episode_id="ep_legacy", stage="shots", model="libtv:x",
        kind="image", calls=1, chars=1, cost_cny=0.0, cny_unknown=False,
        estimated=True, status="succeeded", attempt=1,
    ))
    await session.commit()


# ---------------------------------------------------------------------------
# ① 新库建全
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fresh_db_has_all_new_tables_and_columns(_isolate_data_dir, db_session):
    for table, expected in EXPECTED_TABLE_COLUMNS.items():
        cols = await _columns(db_session, table)
        assert cols, f"新库缺少表 {table}"
        assert set(cols) == expected, f"{table} 字段与契约不一致"

    for table, expected in EXPECTED_NEW_COLUMNS.items():
        cols = await _columns(db_session, table)
        for col, typ in expected.items():
            assert col in cols, f"{table}.{col} 缺失"
            assert typ.split("(")[0] in cols[col]["type"].upper(), (
                f"{table}.{col} 类型应为 {typ}，实际 {cols[col]['type']}"
            )


# ---------------------------------------------------------------------------
# ② 旧库迁移 + 旧行默认值
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_legacy_db_migrates_columns_and_defaults(_isolate_data_dir, db_session):
    from backend.app.db.session import get_session_factory, init_db

    await _seed_legacy_rows(db_session)

    # 退回 W204 之前形态：删新列 + 删新表（模拟升级前的生产库）。
    # 注意：SQLite 不允许删被索引引用的列 —— 先删依赖索引，迁移会重建它。
    try:
        await db_session.execute(text("DROP INDEX IF EXISTS ix_drama_usage_object"))
        for table, cols in EXPECTED_NEW_COLUMNS.items():
            for col in cols:
                await db_session.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
    except Exception as e:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
        pytest.skip(f"sqlite 不支持 DROP COLUMN，跳过旧库列迁移回归: {e}")
    for table in EXPECTED_TABLE_COLUMNS:
        await db_session.execute(text(f"DROP TABLE {table}"))
    await db_session.commit()

    await init_db()
    await init_db()  # 幂等：重复启动不报错

    async with get_session_factory()() as s:
        # 列补齐
        for table, expected in EXPECTED_NEW_COLUMNS.items():
            cols = await _columns(s, table)
            for col in expected:
                assert col in cols, f"迁移后 {table}.{col} 仍缺失"
        # 表重建
        for table, expected in EXPECTED_TABLE_COLUMNS.items():
            cols = await _columns(s, table)
            assert set(cols) == expected, f"迁移后 {table} 字段不全"

        # 旧行默认值（§A.5 / §D.2 / §C.2）
        ep = (await s.execute(text(
            "SELECT content_stale_json, quality_retry_count FROM drama_episodes "
            "WHERE id='ep_legacy'"
        ))).one()
        assert ep[0] == "{}", "旧集 content_stale_json 默认 '{}'"
        assert int(ep[1]) == 0
        shot = (await s.execute(text(
            "SELECT image_attempt, image_qa_json FROM drama_shots WHERE episode_id='ep_legacy'"
        ))).one()
        assert int(shot[0]) == 0 and shot[1] is None
        usage = (await s.execute(text(
            "SELECT refund_state, object_type, object_id FROM drama_usage "
            "WHERE drama_id='d_legacy'"
        ))).one()
        assert usage[0] == "not_applicable"
        assert usage[1] is None and usage[2] is None


# ---------------------------------------------------------------------------
# ③ 连续迁移两次不重复
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_migration_twice_is_idempotent(_isolate_data_dir, db_session):
    from backend.app.db.session import get_session_factory, init_db

    await init_db()
    async with get_session_factory()() as s:
        before = {t: await _columns(s, t) for t in EXPECTED_TABLE_COLUMNS}
        before_cols = {t: await _columns(s, t) for t in EXPECTED_NEW_COLUMNS}
        before_idx = {t: await _index_names(s, t) for t in EXPECTED_INDEXES}
    await init_db()
    async with get_session_factory()() as s:
        for t in EXPECTED_TABLE_COLUMNS:
            assert await _columns(s, t) == before[t], f"{t} 第二次迁移后列变了"
        for t in EXPECTED_NEW_COLUMNS:
            assert await _columns(s, t) == before_cols[t]
        for t in EXPECTED_INDEXES:
            assert await _index_names(s, t) == before_idx[t], f"{t} 索引集合变了"
        # 列不重复：同名列只能出现一次
        rows = (await s.execute(text("PRAGMA table_info(drama_usage)"))).all()
        names = [r[1] for r in rows]
        assert len(names) == len(set(names))


# ---------------------------------------------------------------------------
# ④ 索引与唯一约束
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_indexes_and_unique_constraints(_isolate_data_dir, db_session):
    for table, expected in EXPECTED_INDEXES.items():
        idx = await _index_names(db_session, table)
        missing = expected - set(idx)
        assert not missing, f"{table} 缺少索引: {missing}"
    version_idx = await _index_names(db_session, "drama_content_version")
    cand_idx = await _index_names(db_session, "drama_shot_candidates")
    usage_idx = await _index_names(db_session, "drama_usage")
    assert version_idx["ux_drama_content_version"] is True
    assert cand_idx["ux_drama_shot_candidates_attempt"] is True
    assert usage_idx["ix_drama_usage_object"] is False

    # 唯一约束行为验证：同 (shot_id, kind, attempt) 第二笔必须失败
    await db_session.execute(text(
        "INSERT INTO drama_shot_candidates (drama_id, episode_id, shot_id, kind, attempt, "
        "prompt_hash, status, created_at) VALUES ('d', 'e', 7, 'image', 1, 'h', "
        "'generated', :now)"
    ), {"now": _now()})
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await db_session.execute(text(
            "INSERT INTO drama_shot_candidates (drama_id, episode_id, shot_id, kind, attempt, "
            "prompt_hash, status, created_at) VALUES ('d', 'e', 7, 'image', 1, 'h2', "
            "'generated', :now)"
        ), {"now": _now()})
        await db_session.commit()
    await db_session.rollback()

    # 内容版本唯一约束行为验证
    await db_session.execute(text(
        "INSERT INTO drama_content_version (drama_id, target_type, target_id, version, "
        "content_json, content_hash, source, locked, created_at) "
        "VALUES ('d', 'episode_script', 'e1', 1, '{}', 'hash1', 'ai', 0, :now)"
    ), {"now": _now()})
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await db_session.execute(text(
            "INSERT INTO drama_content_version (drama_id, target_type, target_id, version, "
            "content_json, content_hash, source, locked, created_at) "
            "VALUES ('d', 'episode_script', 'e1', 1, '{}', 'hash2', 'human', 1, :now)"
        ), {"now": _now()})
        await db_session.commit()
    await db_session.rollback()


# ---------------------------------------------------------------------------
# ⑤ 契约字段逐项存在 + NOT NULL 约束
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_every_contract_column_present(_isolate_data_dir, db_session):
    for table, expected in EXPECTED_TABLE_COLUMNS.items():
        actual = set(await _columns(db_session, table))
        for col in expected:
            assert col in actual, f"契约字段缺失: {table}.{col}"

    for table, expected in EXPECTED_NEW_COLUMNS.items():
        actual = await _columns(db_session, table)
        for col in expected:
            assert col in actual, f"契约字段缺失: {table}.{col}"

    # NOT NULL 列（契约里「可空=否」的）：迁移后必须非空
    usage_cols = await _columns(db_session, "drama_usage")
    assert usage_cols["refund_state"]["notnull"] == 1
    assert usage_cols["object_type"]["notnull"] == 0
    assert usage_cols["object_id"]["notnull"] == 0
    ep_cols = await _columns(db_session, "drama_episodes")
    assert ep_cols["content_stale_json"]["notnull"] == 1
    assert ep_cols["quality_retry_count"]["notnull"] == 1
    shot_cols = await _columns(db_session, "drama_shots")
    assert shot_cols["image_attempt"]["notnull"] == 1
    assert shot_cols["image_qa_json"]["notnull"] == 0
    version_cols = await _columns(db_session, "drama_content_version")
    for col in ("drama_id", "target_type", "target_id", "version",
                "content_json", "content_hash", "source", "locked", "created_at"):
        assert version_cols[col]["notnull"] == 1, f"drama_content_version.{col} 应为 NOT NULL"
    assert version_cols["base_version"]["notnull"] == 0
    assert version_cols["task_id"]["notnull"] == 0
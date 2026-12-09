"""W78 资产状态版本（数据层 + 出图取值）单测。

覆盖：建表/加列的幂等迁移、既有资产 backfill default v1、分镜空映射回退 default、
分镜指定状态时 prompt 与参考图取该版本、图片按版本命名且永不覆盖旧版本。
"""
from __future__ import annotations

import struct
import zlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from backend.app.core.config import settings
from backend.app.db.models import DramaAsset, DramaAssetState, DramaProject
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import asset_states, assets as assets_mod
from backend.app.services.drama import shots as shots_mod


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w=8, h=8, rgb=(30, 60, 120)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _FakeImage:
    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None, ref_images=None):
        return _png()


async def _seed_asset(
    session, *, drama_id="d1", kind="character", name="张羽",
    desc_json='{"locked_prompt": "深灰连帽卫衣"}', image_path=None, image_key=None,
) -> int:
    row = DramaAsset(
        owner_user_id=1, drama_id=drama_id, kind=kind, name=name,
        desc_json=desc_json, profile_json="{}", image_path=image_path,
        image_key=image_key, status="imaged" if image_path else "draft",
        created_at=_now(), updated_at=_now(),
    )
    session.add(row)
    await session.commit()
    return row.id


async def _seed_project(drama_id="d1") -> DramaProject:
    project = DramaProject(
        id=drama_id, owner_user_id=1, title="状态测试", logline="", audience="male",
        genre_major="玄幻", genre_minor="东方玄幻", theme="逆袭", hook="钩子",
        style="2D国漫厚涂", episodes_target=10, duration_target_sec=90,
        aspect_ratio="9:16", budget_cny=100.0, spent_cny=0.0,
        created_at=_now(), updated_at=_now(),
    )
    async with get_session_factory()() as s:
        s.add(project)
        await s.commit()
    return project


async def _states(asset_id: int) -> list[DramaAssetState]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaAssetState)
            .where(DramaAssetState.asset_id == asset_id)
            .order_by(DramaAssetState.version)
        )).scalars().all())


def _shot(**kw) -> SimpleNamespace:
    base = dict(
        id=1, idx=1, drama_id="d1", episode_id="e1", scene_no=None, scene_desc="走廊对峙",
        asset_ids_json="[]", scene_asset_id=None, emotion="calm", camera_move="static",
        asset_state_map_json="{}",
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# 迁移：建表 / 加列 / 回填 / 幂等
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_migration_creates_table_and_column(_isolate_data_dir, db_session):
    tables = {r[0] for r in (await db_session.execute(
        text("SELECT name FROM sqlite_master WHERE type='table'")
    )).fetchall()}
    assert "drama_asset_states" in tables

    cols = {r[1] for r in (await db_session.execute(
        text("PRAGMA table_info(drama_shots)")
    )).fetchall()}
    assert "asset_state_map_json" in cols

    st_cols = {r[1] for r in (await db_session.execute(
        text("PRAGMA table_info(drama_asset_states)")
    )).fetchall()}
    assert {
        "id", "asset_id", "state_key", "label", "overrides_json", "locked_prompt",
        "image_path", "image_key", "image_seed", "image_status", "version",
        "created_at", "updated_at",
    } <= st_cols


@pytest.mark.asyncio
async def test_old_db_migration_backfills_default_and_is_idempotent(
    _isolate_data_dir, db_session,
):
    """把库退回「旧形态」（无状态表、分镜无映射列），连续跑两次迁移：不报错、不重复插。"""
    img = str(settings.DATA_DIR / "old_asset.png")
    a1 = await _seed_asset(db_session, name="张羽", image_path=img, image_key="k/a1.png")
    a2 = await _seed_asset(db_session, name="王振",
                           desc_json='{"desc": "无 locked 的资产"}', image_path=None)

    await db_session.execute(text("DROP TABLE IF EXISTS drama_asset_states"))
    try:
        await db_session.execute(text("ALTER TABLE drama_shots DROP COLUMN asset_state_map_json"))
    except Exception:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
        pytest.skip("sqlite 不支持 DROP COLUMN，跳过旧库列迁移回归")
    await db_session.commit()

    await init_db()   # 建表 + 加列 + 回填
    await init_db()   # 幂等：重复执行不报错、不重复
    await init_db()

    s1 = await _states(a1)
    s2 = await _states(a2)
    assert len(s1) == 1 and len(s2) == 1, "每条资产恰好一条 default 状态"
    row = s1[0]
    assert row.state_key == "default" and row.version == 1
    assert row.locked_prompt == "深灰连帽卫衣"
    assert row.image_path == img and row.image_key == "k/a1.png"
    assert row.image_status == "imaged"
    assert s2[0].image_status == "pending" and s2[0].locked_prompt is None
    # 分镜映射列已补回
    cols = {r[1] for r in (await db_session.execute(
        text("PRAGMA table_info(drama_shots)")
    )).fetchall()}
    assert "asset_state_map_json" in cols


@pytest.mark.asyncio
async def test_backfill_skips_asset_with_existing_state(_isolate_data_dir, db_session):
    aid = await _seed_asset(db_session)
    await db_session.execute(text("DELETE FROM drama_asset_states"))
    await db_session.commit()
    async with get_session_factory()() as s:
        s.add(DramaAssetState(asset_id=aid, state_key="default", label="人工",
                              overrides_json="{}", locked_prompt="人工锚", version=1))
        await s.commit()

    await init_db()
    rows = await _states(aid)
    assert len(rows) == 1 and rows[0].locked_prompt == "人工锚", "已有状态行的资产不得重复回填"


# ---------------------------------------------------------------------------
# 分镜取状态：空映射回退 default / 显式映射优先 / 串资产映射作废
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_map_falls_back_to_default(_isolate_data_dir, db_session):
    aid = await _seed_asset(db_session)
    await init_db()
    (default,) = [r for r in await _states(aid) if r.state_key == "default"]

    shot = _shot(asset_ids_json=f"[{aid}]")
    resolved = asset_states.resolve_shot_states(shot, await asset_states.load_states("d1"))
    assert resolved[aid].id == default.id


@pytest.mark.asyncio
async def test_mapped_state_wins_and_prompt_uses_its_locked_prompt(
    _isolate_data_dir, db_session, monkeypatch,
):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    aid = await _seed_asset(db_session, desc_json='{"locked_prompt": "平时：深灰卫衣"}')
    await init_db()
    async with get_session_factory()() as s:
        hurt = DramaAssetState(asset_id=aid, state_key="hurt", label="受伤",
                               overrides_json="{}", locked_prompt="左臂缠绷带、额头贴创可贴",
                               version=1)
        s.add(hurt)
        await s.commit()
        hurt_id = hurt.id

    states = await asset_states.load_states("d1")
    shot = _shot(asset_ids_json=f"[{aid}]",
                 asset_state_map_json=f'{{"{aid}": {hurt_id}}}')
    resolved = asset_states.resolve_shot_states(shot, states)
    assert resolved[aid].id == hurt_id

    assets = {aid: SimpleNamespace(id=aid, kind="character", name="张羽",
                                   desc_json='{"locked_prompt": "平时：深灰卫衣"}',
                                   profile_json="{}")}
    prompt = shots_mod.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, assets, states=resolved,
    )
    assert "左臂缠绷带" in prompt, "prompt 必须取到该状态的 locked_prompt"
    assert "深灰卫衣" not in prompt, "不得再复述 default 形态"
    assert "状态：受伤" in prompt


@pytest.mark.asyncio
async def test_map_to_other_asset_state_falls_back_to_default(_isolate_data_dir, db_session):
    a1 = await _seed_asset(db_session, name="张羽")
    a2 = await _seed_asset(db_session, name="王振")
    await init_db()
    other = (await _states(a2))[0]

    shot = _shot(asset_ids_json=f"[{a1}]", asset_state_map_json=f'{{"{a1}": {other.id}}}')
    resolved = asset_states.resolve_shot_states(shot, await asset_states.load_states("d1"))
    assert resolved[a1].asset_id == a1, "映射指向别人的行必须作废并回退 default"


# ---------------------------------------------------------------------------
# 图片命名：同状态新版本不同文件名，旧图不覆盖
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_state_image_filenames_are_versioned_and_never_overwrite(
    _isolate_data_dir, db_session,
):
    assert (asset_states.state_image_filename(7, 3, 1)
            != asset_states.state_image_filename(7, 4, 1))
    assert (asset_states.state_image_filename(7, 3, 1)
            != asset_states.state_image_filename(7, 3, 2))
    assert asset_states.state_image_filename(7, 3, 2) == "asset_7_state_3_v2.png"

    first = _png(rgb=(10, 10, 10))
    second = _png(rgb=(200, 200, 200))
    p1 = await assets_mod._save_local_image("d1", "assets", 7, first, state_id=3, version=1)
    p2 = await assets_mod._save_local_image("d1", "assets", 7, second, state_id=3, version=2)
    assert p1 != p2
    from pathlib import Path
    assert Path(p1).read_bytes() == first, "旧版本文件内容不得被覆盖"
    assert Path(p2).read_bytes() == second


@pytest.mark.asyncio
async def test_state_for_image_bumps_version_when_imaged(_isolate_data_dir, db_session):
    aid = await _seed_asset(db_session, image_path="/tmp/old.png")
    await init_db()
    factory = get_session_factory()
    async with factory() as s:
        asset = await s.get(DramaAsset, aid)
        row = await asset_states.state_for_image(s, asset)
        await s.commit()
        assert int(row.version) == 2, "已有图的状态重出图必须开新版本"
        assert row.image_path is None and row.image_status == "pending"
    rows = await _states(aid)
    assert [int(r.version) for r in rows] == [1, 2]
    assert rows[0].image_path == "/tmp/old.png", "旧版本行保持不可变"


# ---------------------------------------------------------------------------
# 出图落盘：状态行与资产字段同步，文件名带 state/version
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_generate_asset_image_writes_state_file_and_syncs_asset(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.ai import factory as ai_factory

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeImage())
    project = await _seed_project()
    aid = await _seed_asset(db_session, desc_json='{"locked_prompt": "深灰连帽卫衣"}')
    await init_db()

    await assets_mod.generate_asset_image(project.id, 1, aid, project)
    rows = await _states(aid)
    assert len(rows) == 1
    v1 = rows[0]
    from pathlib import Path
    assert Path(v1.image_path).name == f"asset_{aid}_state_{v1.id}_v1.png"
    assert v1.image_status == "imaged"
    async with get_session_factory()() as s:
        asset = await s.get(DramaAsset, aid)
        assert asset.image_path == v1.image_path, "default 状态同步回资产字段"
        assert asset.image_seed is not None and asset.status == "imaged"

    # 重出图（seed_offset=1）：新版本、新文件名，旧文件仍在
    await assets_mod.generate_asset_image(project.id, 1, aid, project, seed_offset=1)
    rows = await _states(aid)
    assert [int(r.version) for r in rows] == [1, 2]
    v1_path = Path(rows[0].image_path)
    v2_path = Path(rows[1].image_path)
    assert v1_path != v2_path and v1_path.is_file() and v2_path.is_file()


@pytest.mark.asyncio
async def test_failed_regeneration_drops_empty_version(
    _isolate_data_dir, db_session, monkeypatch,
):
    """已有图的状态重出图失败：撤掉本次空版本，当前版本仍是上一张好图。"""
    from backend.app.ai import factory as ai_factory
    from pathlib import Path

    class _Boom:
        def supports_ref_images(self) -> bool:
            return False

        async def generate(self, *a, **kw):
            raise RuntimeError("provider down")

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _Boom())
    project = await _seed_project()
    old = str(settings.DATA_DIR / "old_asset.png")
    Path(old).write_bytes(_png())
    aid = await _seed_asset(db_session, image_path=old)
    await init_db()

    with pytest.raises(RuntimeError):
        await assets_mod.generate_asset_image(project.id, 1, aid, project, seed_offset=1)

    rows = await _states(aid)
    assert [int(r.version) for r in rows] == [1], "失败的空版本必须撤掉"
    assert rows[0].image_path == old and rows[0].image_status == "imaged"
    async with get_session_factory()() as s:
        asset = await s.get(DramaAsset, aid)
        assert asset.status == "failed", "失败状态仍要标出来，供页面提示重试"


# ---------------------------------------------------------------------------
# 参考图：按分镜映射取对应版本的图
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ref_images_use_mapped_state_image(_isolate_data_dir, db_session):
    from pathlib import Path

    base = Path(settings.DATA_DIR) / "states"
    base.mkdir(parents=True, exist_ok=True)
    p_v1 = base / "v1.png"
    p_v2 = base / "v2.png"
    p_v1.write_bytes(_png(rgb=(5, 5, 5)))
    p_v2.write_bytes(_png(rgb=(240, 240, 240)))

    aid = await _seed_asset(db_session, image_path=str(p_v1))
    await init_db()
    async with get_session_factory()() as s:
        default_row = (await s.execute(
            select(DramaAssetState).where(DramaAssetState.asset_id == aid)
        )).scalars().first()
        default_row.image_path = str(p_v2)   # default 当前版本用新图
        hurt = DramaAssetState(asset_id=aid, state_key="hurt", label="受伤",
                               overrides_json="{}", version=1, image_path=str(p_v1),
                               image_status="imaged")
        s.add(hurt)
        await s.commit()
        hurt_id = hurt.id

    states = await asset_states.load_states("d1")
    assets = {aid: SimpleNamespace(id=aid, kind="character", name="张羽",
                                   image_path=str(p_v1), status="imaged")}

    shot_old = _shot(asset_ids_json=f"[{aid}]", asset_state_map_json=f'{{"{aid}": {hurt_id}}}')
    refs_old, manifest_old = shots_mod.ref_images_and_manifest(
        shot_old, assets, drama_id="d1", aspect="9:16", states=asset_states.resolve_shot_states(
            shot_old, states),
    )
    assert manifest_old[0]["state_id"] == hurt_id and manifest_old[0]["state_key"] == "hurt"

    shot_new = _shot(asset_ids_json=f"[{aid}]")   # 空映射 → default 当前版本
    refs_new, manifest_new = shots_mod.ref_images_and_manifest(
        shot_new, assets, drama_id="d1", aspect="9:16", states=asset_states.resolve_shot_states(
            shot_new, states),
    )
    assert manifest_new[0]["state_version"] == 1
    assert refs_old[0] != refs_new[0], "不同状态版本必须取到不同的参考图"
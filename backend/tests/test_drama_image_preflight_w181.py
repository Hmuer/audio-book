"""W181：出图成本预检必须挂在**上游提交之前**（fail-closed，零上游调用）。

覆盖（W181 要求四项）：
a. 图片价缺失 + 未配 override → 抛 `DramaCostUnknownError`，上游调用 0 次、无 usage 行；
b. 配 `DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL` + REASON → 单张放行、`estimated=True`、
   写 `cost_audit.jsonl`；
c. 一次多张 + 价缺失 → 拒绝（即使配了 override）；
d. 价格表有明确单价 → 正常放行、`estimated=False`。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaAsset,
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaUsage,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama.usage import DramaCostUnknownError


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps(table, ensure_ascii=False),
    )


def _set_override(monkeypatch, credits: float, reason: str) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", credits)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", reason)


def _png(w: int = 8, h: int = 8) -> bytes:
    raw = b"".join(b"\x00" + bytes((30, 60, 120)) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _FakeLibTVImage:
    """LibTV 图片 provider 替身：只数调用次数，不真的出图。"""

    provider = "libtv"
    model = "General Image 3"

    def __init__(self) -> None:
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        return _png()


@pytest.fixture(autouse=True)
def _clear_warn_once():
    from backend.app.services.drama import usage as usage_mod

    usage_mod._ZERO_PRICE_WARNED.clear()
    usage_mod._MISSING_CREDIT_WARNED.clear()
    usage_mod._FALLBACK_WARNED.clear()


async def _seed_episode(db_session, *, shots: int = 1, drama_id: str = "d_pre") -> DramaEpisode:
    project = DramaProject(
        id=drama_id, owner_user_id=1, title="预检测试", style="2D国漫厚涂",
        episodes_target=1, duration_target_sec=30, aspect_ratio="9:16",
        budget_cny=8.0, spent_cny=0.0, status="draft",
        created_at=_now(), updated_at=_now(),
    )
    ep = DramaEpisode(
        id=f"ep_{drama_id}", drama_id=drama_id, idx=1, title="第 1 集",
        created_at=_now(), updated_at=_now(),
    )
    db_session.add_all([project, ep])
    for idx in range(1, shots + 1):
        db_session.add(DramaShot(
            drama_id=drama_id, episode_id=ep.id, idx=idx,
            scene_desc="林昭贴墙移动", asset_ids_json="[]", lines_json="[]",
            image_status="pending",
        ))
    await db_session.commit()
    return ep


async def _usage_rows(drama_id: str) -> list[DramaUsage]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == drama_id)
        )).scalars().all())


def _patch_provider(monkeypatch, fake) -> None:
    from backend.app.ai import factory as ai_factory

    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: fake)


def _patch_archive(monkeypatch) -> None:
    from backend.app.services.drama import assets as assets_mod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)
    monkeypatch.setattr(assets_mod, "archive_in_background", lambda *a, **k: None)


# ------------------------------------------------------------------ 用例 a --

@pytest.mark.asyncio
async def test_shot_image_without_price_raises_before_upstream(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 0.0)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "")
    _set_prices(monkeypatch, {"image_per_call": 0.57})  # 无 image_credits_per_call_by_model
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)

    ep = await _seed_episode(db_session, drama_id="d_pre_a")
    async with get_session_factory()() as s:
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == "d_pre_a")
        )).scalars().one()
        project = await s.get(DramaProject, "d_pre_a")

    with pytest.raises(DramaCostUnknownError):
        await shots_mod.generate_shot_image("d_pre_a", 1, shot.id, project)

    assert fake.calls == 0, "预检失败必须零上游调用（不是先出图再抛错）"
    assert await _usage_rows("d_pre_a") == [], "预检失败不得写 usage 行"
    async with get_session_factory()() as s:
        row = await s.get(DramaShot, shot.id)
        assert row.image_status == "failed", "要留下可读失败原因，不能停在 pending"
        assert "单价缺失" in (row.error or "")


@pytest.mark.asyncio
async def test_asset_image_without_price_raises_before_upstream(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import assets as assets_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 0.0)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "")
    _set_prices(monkeypatch, {"image_per_call": 0.57})
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)
    await init_db()

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_pre_b", owner_user_id=1, title="预检", style="2D国漫厚涂",
                           episodes_target=1, duration_target_sec=30, aspect_ratio="9:16",
                           budget_cny=8.0, spent_cny=0.0, status="draft",
                           created_at=_now(), updated_at=_now()))
        asset = DramaAsset(owner_user_id=1, drama_id="d_pre_b", kind="character",
                           name="张羽", desc_json='{"locked_prompt": "深灰连帽卫衣"}',
                           profile_json="{}", status="draft",
                           created_at=_now(), updated_at=_now())
        s.add(asset)
        await s.commit()
        aid = asset.id
        project = await s.get(DramaProject, "d_pre_b")

    with pytest.raises(DramaCostUnknownError):
        await assets_mod.generate_asset_image("d_pre_b", 1, aid, project)

    assert fake.calls == 0, "预检失败必须零上游调用"
    assert await _usage_rows("d_pre_b") == []
    async with get_session_factory()() as s:
        row = await s.get(DramaAsset, aid)
        assert row.status == "failed"


# ------------------------------------------------------------------ 用例 b --

@pytest.mark.asyncio
async def test_single_image_with_override_passes_and_audits(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    _set_prices(monkeypatch, {"image_per_call": 0.57})
    _set_override(monkeypatch, 3.5, "临时按 3.5 积分/张估算")
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)

    await _seed_episode(db_session, drama_id="d_pre_c")
    async with get_session_factory()() as s:
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == "d_pre_c")
        )).scalars().one()
        project = await s.get(DramaProject, "d_pre_c")

    await shots_mod.generate_shot_image("d_pre_c", 1, shot.id, project)

    assert fake.calls == 1, "配了 override 就必须真的出图（只放行单张）"
    rows = await _usage_rows("d_pre_c")
    assert len(rows) == 1
    assert rows[0].credits == 3.5
    assert rows[0].estimated is True

    from backend.app.core.config import settings as cfgmod_settings
    audit = (cfgmod_settings.DATA_DIR / "drama" / "d_pre_c" / "cost_audit.jsonl")
    assert audit.is_file(), "override 必须写审计（cost_audit.jsonl）"
    lines = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x]
    assert lines and lines[-1]["credits_estimate"] == 3.5
    assert "3.5 积分/张" in lines[-1]["reason"]


# ------------------------------------------------------------------ 用例 c --

@pytest.mark.asyncio
async def test_batch_images_with_override_still_refused(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    _set_prices(monkeypatch, {"image_per_call": 0.57})
    _set_override(monkeypatch, 3.5, "临时按 3.5 积分/张估算")
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)

    ep = await _seed_episode(db_session, shots=2, drama_id="d_pre_d")
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_pre_d")

    with pytest.raises(DramaCostUnknownError):
        await shots_mod.generate_episode_shots(
            "d_pre_d", 1, ep.id, project,
        )
    assert fake.calls == 0, "多张 + 未知价必须在任何一张提交前拒绝"
    assert await _usage_rows("d_pre_d") == []


@pytest.mark.asyncio
async def test_batch_assets_with_override_still_refused(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import assets as assets_mod

    _set_prices(monkeypatch, {"image_per_call": 0.57})
    _set_override(monkeypatch, 3.5, "临时按 3.5 积分/张估算")
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)
    await init_db()

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_pre_e", owner_user_id=1, title="预检", style="2D国漫厚涂",
                           episodes_target=1, duration_target_sec=30, aspect_ratio="9:16",
                           budget_cny=8.0, spent_cny=0.0, status="draft",
                           created_at=_now(), updated_at=_now()))
        for name in ("张羽", "林昭"):
            s.add(DramaAsset(owner_user_id=1, drama_id="d_pre_e", kind="character",
                             name=name, desc_json='{"locked_prompt": "深灰连帽卫衣"}',
                             profile_json="{}", status="draft",
                             created_at=_now(), updated_at=_now()))
        await s.commit()
        project = await s.get(DramaProject, "d_pre_e")

    with pytest.raises(DramaCostUnknownError):
        await assets_mod.generate_episode_assets("d_pre_e", 1, "ep_x", project)
    assert fake.calls == 0
    assert await _usage_rows("d_pre_e") == []


# ------------------------------------------------------------------ 用例 d --

@pytest.mark.asyncio
async def test_explicit_image_price_passes_not_estimated(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 0.0)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "")
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })
    fake = _FakeLibTVImage()
    _patch_provider(monkeypatch, fake)
    _patch_archive(monkeypatch)

    await _seed_episode(db_session, drama_id="d_pre_f")
    async with get_session_factory()() as s:
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == "d_pre_f")
        )).scalars().one()
        project = await s.get(DramaProject, "d_pre_f")

    await shots_mod.generate_shot_image("d_pre_f", 1, shot.id, project)

    assert fake.calls == 1
    rows = await _usage_rows("d_pre_f")
    assert len(rows) == 1
    assert rows[0].credits == 2.0
    assert rows[0].estimated is False, "显式价格表 ≠ 估算，必须能进积分熔断"
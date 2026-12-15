"""W221：图像积分 = 基础价 + 每张参考图加价（实际张数），旧固定价兼容。"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaUsage,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import shots as shots_mod
from backend.app.services.drama.usage import (
    DramaCostUnknownError,
    assert_image_cost_known,
    estimate_generation_cost,
)


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES",
                        json.dumps(table, ensure_ascii=False))


NEW_TABLE = {
    "image_credits_per_call_by_model": {
        "libtv:General Image 3": {"base": 6, "per_ref_image": 1},
        "libtv:Seedream 5.5": {"base": 5, "per_ref_image": 1},
    },
}


def test_general_image3_base_plus_refs(monkeypatch):
    _set_prices(monkeypatch, NEW_TABLE)
    got = [
        estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv",
            calls=1, ref_images=n,
        ).credits
        for n in range(5)
    ]
    assert got == [6.0, 7.0, 8.0, 9.0, 10.0], "0/1/2/3/4 张参考图 → 6/7/8/9/10"


def test_seedream_base_plus_refs(monkeypatch):
    _set_prices(monkeypatch, NEW_TABLE)
    b0 = estimate_generation_cost(
        "image", "libtv:Seedream 5.5", provider="libtv", calls=1, ref_images=0)
    b1 = estimate_generation_cost(
        "image", "libtv:Seedream 5.5", provider="libtv", calls=1, ref_images=1)
    assert (b0.credits, b1.credits) == (5.0, 6.0)


def test_legacy_fixed_price_ignores_ref_count(monkeypatch):
    """旧格式（数字）继续可用：固定 6 分，不因参考图变价、也不报错。"""
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 6},
    })
    for n in (0, 2, 4):
        cost = estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv",
            calls=1, ref_images=n,
        )
        assert cost.credits == 6.0
        assert cost.estimated is False


def test_unconfigured_price_stays_null_for_video(monkeypatch):
    """未配置单价维持现行行为：视频 credits=NULL + cny_unknown，绝不写 0。"""
    _set_prices(monkeypatch, {"video_credits_per_sec_by_model": {}})
    cost = estimate_generation_cost(
        "video", "libtv:UnknownModel", provider="libtv", seconds=5,
        credit_key="libtv:UnknownModel@480P",
    )
    assert cost.credits is None
    assert cost.cost_cny == 0.0 and cost.cny_unknown is True


def test_unconfigured_image_price_still_fail_closed(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})

    class _P:
        provider = "libtv"
        model = "General Image 3"

    with pytest.raises(DramaCostUnknownError):
        assert_image_cost_known(_P(), calls=1, ref_images=2)


def test_video_price_not_affected_by_ref_images(monkeypatch):
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    cost = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=5,
        credit_key="libtv:HappyWan@480P", ref_images=4,
    )
    assert cost.credits == 36.0, "视频按秒计价，ref_images 必须被忽略"


# ------------------------------------------------- 调用点：真实张数还是上限 --

def _png(w: int = 256, h: int = 456) -> bytes:
    raw = b"".join(b"\x00" + bytes((30, 60, 120)) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _RefImage:
    provider = "libtv"
    model = "General Image 3"

    def __init__(self):
        self.ref_counts: list[int] = []

    def supports_ref_images(self) -> bool:
        return True

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.ref_counts.append(len(ref_images or []))
        return _png()


@pytest.mark.asyncio
async def test_shot_usage_uses_actual_ref_count_not_limit(
    _isolate_data_dir, db_session, monkeypatch,
):
    """上限 4 张、实际只送 2 张 → 记账 8 分（不是 10）。"""
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod

    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w221", owner_user_id=1, title="W221", style="2D",
                           aspect_ratio="9:16", budget_cny=60.0, spent_cny=0.0,
                           created_at=now, updated_at=now))
        s.add(DramaEpisode(id="ep_w221", owner_user_id=1, drama_id="d_w221", idx=1,
                           title="第 1 集", status="scripted",
                           created_at=now, updated_at=now))
        s.add(DramaShot(owner_user_id=1, drama_id="d_w221", episode_id="ep_w221",
                        idx=1, scene_no="1", scene_desc="街道店铺", duration_sec=5,
                        image_status="pending", video_status="pending",
                        asset_ids_json="[]", lines_json="[]",
                        preflight_warn_json="{}"))
        await s.commit()
        shot = (await s.execute(select(DramaShot))).scalars().one()

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    _set_prices(monkeypatch, NEW_TABLE)
    prov = _RefImage()
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)

    def _fake_refs(shot, assets, **kw):
        return [_png(), _png()], [{"source": "character", "hash": "a"},
                                    {"source": "character", "hash": "b"}]

    monkeypatch.setattr(shots_mod, "ref_images_and_manifest", _fake_refs)
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_w221")
    await shots_mod.generate_shot_image("d_w221", 1, int(shot.id), project)

    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
    assert prov.ref_counts == [2], "provider 实际只收到 2 张参考图"
    assert row.credits == 8.0, "6 基础 + 2×1；不是按 _MAX_REF_IMAGES=4 算的 10"
    assert row.status == "succeeded"
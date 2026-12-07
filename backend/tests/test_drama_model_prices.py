"""漫剧单价表按模型区分：video_per_sec_by_model / image_per_call_by_model。

背景：MAGI-2 畅用期 0 元/秒，Seedance 实测 1.3 元/秒；一刀切会把账算错。
规则：先按 model id 精确匹配 `*_by_model`，未命中回退全局单价。
"""
from __future__ import annotations

import json

import pytest

from backend.app.services.drama.usage import estimate_cost


def _prices(monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps({
        "image_per_call": 0.57,
        "image_per_call_by_model": {"opendesign/nano-banana-2": 0.57},
        "video_per_sec": 1.3,
        "video_per_sec_by_model": {
            "opendesign/magi-2": 0.0,
            "opendesign/doubao-seedance-2-5-flash-261115": 1.3,
        },
    }))


def test_video_price_hits_model_override(monkeypatch):
    """MAGI-2 记 0，Seedance Flash 5 秒记 6.5 元。"""
    _prices(monkeypatch)
    assert estimate_cost("video", chars=5, model="opendesign/magi-2") == 0.0
    assert estimate_cost(
        "video", chars=5, model="opendesign/doubao-seedance-2-5-flash-261115",
    ) == 6.5


def test_video_price_falls_back_to_global(monkeypatch):
    """未登记的新模型 → 全局 video_per_sec；不传 model 也走全局。"""
    _prices(monkeypatch)
    assert estimate_cost("video", chars=5, model="opendesign/wan-2.7") == 6.5
    assert estimate_cost("video", chars=5) == 6.5


def test_image_price_hits_model_override_and_calls(monkeypatch):
    _prices(monkeypatch)
    assert estimate_cost("image", chars=0, calls=1, model="opendesign/nano-banana-2") == 0.57
    assert estimate_cost("image", chars=0, calls=3, model="opendesign/nano-banana-2") == 1.71
    # 未命中 / 未传 model → 全局 0.57
    assert estimate_cost("image", chars=0, calls=1, model="opendesign/gpt-image-2") == 0.57
    assert estimate_cost("image", chars=0, calls=1) == 0.57


@pytest.mark.parametrize("bad_table", [
    ["opendesign/magi-2"],                 # 不是 dict
    {"opendesign/magi-2": "not-a-number"},  # 值不可转换
    None,
])
def test_bad_by_model_table_falls_back_to_global(monkeypatch, bad_table):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps({
        "video_per_sec": 1.3,
        "video_per_sec_by_model": bad_table,
    }))
    assert estimate_cost("video", chars=5, model="opendesign/magi-2") == 6.5


def test_broken_prices_json_returns_zero(monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", "{not json")
    assert estimate_cost("video", chars=5, model="opendesign/magi-2") == 0.0


def test_default_price_table_has_model_overrides():
    """代码默认值必须是实测价，且含按模型覆盖项（不能只剩全局）。"""
    from backend.app.core.config import Settings

    default = Settings.model_fields["DRAMA_MODEL_PRICES"].default
    prices = json.loads(default)
    assert prices["video_per_sec"] == 1.3
    assert prices["video_per_sec_by_model"]["opendesign/magi-2"] == 0.0
    assert prices["video_per_sec_by_model"][
        "opendesign/doubao-seedance-2-5-flash-261115"] == 1.3
    assert prices["image_per_call"] == 0.57
    assert prices["image_per_call_by_model"]["opendesign/nano-banana-2"] == 0.57


@pytest.mark.asyncio
async def test_record_video_cost_uses_model_override(_isolate_data_dir, db_session,
                                                    monkeypatch):
    """真实记账：MAGI-2 写 0 元，Seedance 写 6.5 元，并累加 spent_cny。"""
    from sqlalchemy import select

    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaShot, DramaUsage
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import video as video_mod

    _prices(monkeypatch)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_price", title="t", budget_cny=8.0, spent_cny=0.0))
        await s.commit()

    shot = DramaShot(duration_sec=5)

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", "opendesign/magi-2")
    await video_mod._record_video_cost("d_price", "ep1", 1, shot)

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL",
                        "opendesign/doubao-seedance-2-5-flash-261115")
    await video_mod._record_video_cost("d_price", "ep1", 1, shot)

    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaUsage).order_by(DramaUsage.id)
        )).scalars().all()
        assert [(r.model, r.cost_cny) for r in rows] == [
            ("opendesign/magi-2", 0.0),
            ("opendesign/doubao-seedance-2-5-flash-261115", 6.5),
        ]
        proj = await s.get(DramaProject, "d_price")
        assert round(proj.spent_cny, 6) == 6.5

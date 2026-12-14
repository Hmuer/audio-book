"""W172：积分账本盲区修复——fail-closed、override 审计、估算价不进熔断。"""
from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import select

from backend.app.services.drama.usage import (
    CostOverride,
    DramaBudgetExceeded,
    DramaCostUnknownError,
    assert_image_cost_known,
    check_budget,
    estimate_generation_cost,
    image_billing_key,
    record_usage,
)


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps(table, ensure_ascii=False),
    )


def _clear_override(monkeypatch) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 0.0)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "")


class _ImageProvider:
    """最小的图片 provider 形状（计费与预检都只读这两个属性）。"""

    def __init__(self, model: str = "General Image 3", provider: str = "libtv") -> None:
        self.model = model
        self.provider = provider


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _clear_override(monkeypatch)
    from backend.app.services.drama import usage as usage_mod

    usage_mod._MISSING_CREDIT_WARNED.clear()
    usage_mod._FALLBACK_WARNED.clear()


# ---------------------------------------------------------------------------
# fail-closed
# ---------------------------------------------------------------------------

def test_image_multi_without_price_is_refused(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    with pytest.raises(DramaCostUnknownError, match="一次生成 3 张"):
        estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv", calls=3,
        )
    # 多张即使给了 override 也拒绝：估算值乘 N 会把误差放大
    with pytest.raises(DramaCostUnknownError):
        estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv", calls=2,
            override=CostOverride(credits=1.0, reason="手工估算", actor="tester"),
        )


def test_image_single_without_override_is_refused(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    with pytest.raises(DramaCostUnknownError, match="override"):
        estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv", calls=1,
        )


def test_image_single_with_settings_override_still_refuses_multi(monkeypatch):
    """设置项覆盖只救单张，不能绕过「多张 fail-closed」。"""
    from backend.app.core import config as cfgmod

    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL", 2.0)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON", "按 2 积分/张")
    bill = estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
    )
    assert bill.credits == 2.0 and bill.override_used and bill.estimated
    with pytest.raises(DramaCostUnknownError):
        estimate_generation_cost(
            "image", "libtv:General Image 3", provider="libtv", calls=2,
        )


def test_image_with_explicit_price_is_not_estimated(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {"libtv:General Image 3": 4}})
    bill = estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
    )
    assert bill.credits == 4.0
    assert bill.estimated is False and bill.override_used is False


def test_builtin_video_fallback_is_estimated(monkeypatch):
    """7.2 积分/秒是内置兜底价：仍要记账，但必须标 estimated（不进熔断）。"""
    _set_prices(monkeypatch, {"video_per_sec": 1.3})  # 无积分键 → 用兜底
    bill = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=10,
        credit_key="libtv:HappyWan@480P",
    )
    assert bill.credits == 72.0
    assert bill.estimated is True


# ---------------------------------------------------------------------------
# 预检接口（交给 后端·漫剧 在 shots.py 挂一行）
# ---------------------------------------------------------------------------

def test_image_billing_key_prefixes_libtv():
    assert image_billing_key(_ImageProvider("General Image 3", "libtv")) == (
        "libtv:General Image 3", "libtv",
    )
    assert image_billing_key(_ImageProvider("opendesign/nano-banana-2", "magpie")) == (
        "opendesign/nano-banana-2", "magpie",
    )


def test_assert_image_cost_known_raises_before_generation(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    with pytest.raises(DramaCostUnknownError):
        assert_image_cost_known(_ImageProvider(), calls=1)


def test_assert_image_cost_known_passes_with_price(monkeypatch):
    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {"libtv:General Image 3": 4}})
    bill = assert_image_cost_known(_ImageProvider(), calls=1)
    assert bill.credits == 4.0


# ---------------------------------------------------------------------------
# override 审计
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_single_override_writes_audit_record(_isolate_data_dir, db_session,
                                                   caplog, monkeypatch):
    from backend.app.core.config import settings
    from backend.app.db.models import DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory

    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    bill = estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
        override=CostOverride(credits=3.5, reason="临时按 3.5 积分/张", actor="tester"),
    )
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_audit", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
    with caplog.at_level(logging.WARNING, logger="backend.app.services.drama.usage"):
        async with get_session_factory()() as s:
            await record_usage(
                s, drama_id="d_audit", episode_id="e1", stage="shots",
                model="libtv:General Image 3", kind="image", calls=1,
                owner_user_id=7, bill=bill,
            )
            await s.commit()
    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
        assert row.credits == 3.5
        assert row.estimated is True
    assert "cost-audit" in caplog.text
    assert "临时按 3.5 积分/张" in caplog.text

    audit = settings.DATA_DIR / "drama" / "d_audit" / "cost_audit.jsonl"
    lines = audit.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["owner_user_id"] == 7
    assert rec["credits_estimate"] == 3.5
    assert "临时按 3.5 积分/张" in rec["reason"]
    assert rec["at"] and rec["drama_id"] == "d_audit"


# ---------------------------------------------------------------------------
# 熔断只看已知价
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_estimated_credits_do_not_trip_fuse(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 100.0)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_est", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_est", episode_id="e1", stage="shot", model="libtv:x",
            kind="image", calls=1, credits=500.0, estimated=True, cny_unknown=True,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await check_budget(s, "d_est")  # 估算价再大也不进熔断

    async with get_session_factory()() as s:
        await record_usage(
            s, drama_id="d_est", episode_id="e2", stage="shot", model="libtv:x",
            kind="image", calls=1, credits=120.0, estimated=False, cny_unknown=True,
        )
        await s.commit()
    async with get_session_factory()() as s:
        with pytest.raises(DramaBudgetExceeded, match="积分预算"):
            await check_budget(s, "d_est")


@pytest.mark.asyncio
async def test_bill_estimated_flag_flows_into_row(_isolate_data_dir, db_session, monkeypatch):
    """bill.estimated=False 才计入熔断；调用方只要传 bill 就自动带上标记。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory

    _set_prices(monkeypatch, {"video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2}})
    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 100.0)
    bill = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=30,
        credit_key="libtv:HappyWan@480P",
    )
    assert bill.estimated is False and bill.credits == 216.0
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_bill", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_bill", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=30, owner_user_id=1, bill=bill,
        )
        await s.commit()
    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
        assert row.estimated is False and row.credits == 216.0
        with pytest.raises(DramaBudgetExceeded, match="积分预算"):
            await check_budget(s, "d_bill")
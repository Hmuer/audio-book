"""W150 漫剧记账：LibTV 积分账本 / CNY 未知标记 / 积分预算 / 旧库迁移。

覆盖要求（W150）：
- 视频、分镜图、定妆图三个媒体调用点走同一计费入口，且不再硬编码 `cost=0`；
- LibTV 生成写真实 credits；单价缺失写 NULL + warning；汇率未知不算已计价；
- LibTV 不回落全局 CNY 单价（否则两集就会撞爆预算）；
- 积分预算能拦住；历史行 credits=NULL 不回填。
"""
from __future__ import annotations

import inspect
import json
import logging

import pytest
from sqlalchemy import select, text

from backend.app.services.drama.usage import (
    DramaBudgetExceeded,
    check_budget,
    credit_cny_rate,
    credit_unit_price,
    estimate_generation_cost,
    prices_with_defaults,
    record_usage,
)


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps(table, ensure_ascii=False),
    )


@pytest.fixture(autouse=True)
def _clear_warn_once():
    """warning 去重集合是进程级的，逐用例清空，保证 caplog 断言稳定。"""
    from backend.app.services.drama import usage as usage_mod

    usage_mod._ZERO_PRICE_WARNED.clear()
    usage_mod._MISSING_CREDIT_WARNED.clear()
    usage_mod._FALLBACK_WARNED.clear()
    yield


# ---------------------------------------------------------------------------
# 计费入口
# ---------------------------------------------------------------------------

def test_missing_credit_table_falls_back_to_builtin(monkeypatch):
    """生产旧价格表没有积分键时，用内置 7.2 积分/秒兜底 → 120 秒记 864 积分。"""
    _set_prices(monkeypatch, {"video_per_sec": 1.3})
    bill = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=120,
        credit_key="libtv:HappyWan@480P",
    )
    assert bill.credits == 864.0
    # 汇率未知：CNY 记 0，但必须标未知（不能当免费）
    assert bill.cost_cny == 0.0
    assert bill.cny_unknown is True


def test_explicit_empty_credit_table_disables_fallback(monkeypatch, caplog):
    """显式空表 = 明确「没有单价」→ credits 记 NULL 并 warning，绝不写 0。"""
    _set_prices(monkeypatch, {"video_credits_per_sec_by_model": {}})
    with caplog.at_level(logging.WARNING, logger="backend.app.services.drama.usage"):
        bill = estimate_generation_cost(
            "video", "libtv:HappyWan", provider="libtv", seconds=120,
            credit_key="libtv:HappyWan@480P",
        )
    assert bill.credits is None
    assert bill.cost_cny == 0.0 and bill.cny_unknown is True
    assert "缺少积分单价" in caplog.text


def test_libtv_never_falls_back_to_global_cny_price(monkeypatch):
    """全局 video_per_sec=1.3 绝不能套到 LibTV 上（120 秒会算成 156 元）。"""
    _set_prices(monkeypatch, {
        "video_per_sec": 1.3,
        "video_credits_per_sec_by_model": {},
    })
    bill = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=120,
        credit_key="libtv:HappyWan@480P",
    )
    assert bill.cost_cny == 0.0
    assert bill.credits is None


def test_credit_rate_converts_to_cny(monkeypatch):
    from backend.app.core import config as cfgmod

    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", 0.01)
    bill = estimate_generation_cost(
        "video", "libtv:HappyWan", provider="libtv", seconds=120,
        credit_key="libtv:HappyWan@480P",
    )
    assert bill.credits == 864.0
    assert bill.cost_cny == 8.64
    assert bill.cny_unknown is False


def test_libtv_image_without_price_is_refused_not_recorded_as_zero(monkeypatch, caplog):
    """W172 改判：图片积分价缺失不再「记 NULL 混过去」，而是 fail-closed 拒绝。"""
    from backend.app.services.drama.usage import DramaCostUnknownError

    _set_prices(monkeypatch, {"image_credits_per_call_by_model": {}})
    with caplog.at_level(logging.WARNING, logger="backend.app.services.drama.usage"):
        with pytest.raises(DramaCostUnknownError, match="override"):
            estimate_generation_cost(
                "image", "libtv:General Image 3", provider="libtv", calls=1,
            )
    assert "缺少积分单价" in caplog.text


def test_non_libtv_still_uses_cny_table(monkeypatch):
    _set_prices(monkeypatch, {
        "video_per_sec": 1.3,
        "video_per_sec_by_model": {"opendesign/wan-2.7": 0.72},
    })
    bill = estimate_generation_cost(
        "video", "opendesign/wan-2.7", provider="magpie", seconds=5,
    )
    assert bill.credits is None
    assert bill.cost_cny == 3.6
    assert bill.cny_unknown is False


def test_three_media_call_sites_share_one_entry():
    """视频/分镜图/定妆图都必须走统一计费入口，且不再写死 0。

    W181 起图片两个调用点改为「提交前预检 assert_image_cost_known（内部仍走
    estimate_generation_cost）+ 预检结果 bill 直接记账」，所以按能力断言而不是函数名。
    """
    from backend.app.services.drama import assets, shots, video

    for mod in (assets, shots, video):
        src = inspect.getsource(mod)
        assert ("estimate_generation_cost" in src or "assert_image_cost_known" in src), \
            f"{mod.__name__} 未接入统一计费入口"
        assert "cost = 0.0" not in src, f"{mod.__name__} 仍硬编码 cost=0"
        assert "LibTV 消耗站内积分" not in src, f"{mod.__name__} 仍把 LibTV 成本当 0"

    # 图片调用点（W181）：预检必须出现在上游 generate 之前，且账单复用不重算
    for mod in (assets, shots):
        src = inspect.getsource(mod)
        assert "assert_image_cost_known(" in src, f"{mod.__name__} 未挂出图成本预检"
        assert "bill=bill" in src, f"{mod.__name__} 记账未复用预检账单"
        assert (src.index("assert_image_cost_known(")
                < src.index("image_provider.generate(")), \
            f"{mod.__name__} 预检排在了上游提交之后"
    # W221：分镜图记账必须按**本次实际发出的参考图张数**（不是 _MAX_REF_IMAGES 上限）
    assert "ref_images=len(refs or [])" in inspect.getsource(shots)
    # 定妆图也必须识别 libtv（旧实现按 0.57 元/张真记 CNY，口径不一致）
    assert 'image_model = f"libtv:{image_model}"' in inspect.getsource(assets)
    assert 'image_model = f"libtv:{image_model}"' in inspect.getsource(shots)


def test_builtin_fallback_matches_config_default():
    """usage.py 的兜底必须与 config 默认价格表一致，避免两处漂移。"""
    from backend.app.core.config import Settings

    default = json.loads(Settings.model_fields["DRAMA_MODEL_PRICES"].default)
    assert default["video_credits_per_sec_by_model"]["libtv:HappyWan@480P"] == 7.2
    from backend.app.services.drama import usage as usage_mod

    assert (
        default["video_credits_per_sec_by_model"]
        == usage_mod._DEFAULT_CREDIT_PRICES["video_credits_per_sec_by_model"]
    )


def test_credit_unit_price_reads_table_and_rejects_bad_values(monkeypatch):
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {
            "libtv:HappyWan@480P": 7.2,
            "libtv:Broken": "not-a-number",
        },
    })
    assert credit_unit_price("video", "libtv:HappyWan@480P") == 7.2
    assert credit_unit_price("video", "libtv:Broken") is None
    assert credit_unit_price("video", "libtv:Missing") is None
    assert credit_unit_price("audio", "whatever") is None


def test_credit_rate_default_is_unknown_and_never_negative(monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", 0.0)
    assert credit_cny_rate() == 0.0
    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", -1.0)
    assert credit_cny_rate() == 0.0
    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", 0.02)
    assert credit_cny_rate() == 0.02


def test_prices_with_defaults_keeps_explicit_tables(monkeypatch):
    _set_prices(monkeypatch, {"video_credits_per_sec_by_model": {"x": 1}})
    prices = prices_with_defaults()
    assert prices["video_credits_per_sec_by_model"] == {"x": 1}


# ---------------------------------------------------------------------------
# 落库（credits / cny_unknown）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_record_usage_persists_credits_and_flag(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory

    db_session.add(DramaProject(id="d_cred", title="t", budget_cny=8.0, spent_cny=0.0))
    await db_session.commit()

    async with get_session_factory()() as s:
        await record_usage(
            s, drama_id="d_cred", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", calls=1, chars=120, cost_cny=0.0,
            credits=864.0, cny_unknown=True,
        )
        await s.commit()

    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
        assert row.credits == 864.0
        assert row.cny_unknown is True
        assert row.cost_cny == 0.0
        proj = await s.get(DramaProject, "d_cred")
        assert proj.spent_cny == 0.0  # 汇率未知：不累加 CNY


@pytest.mark.asyncio
async def test_record_video_cost_libtv_records_credits(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaShot, DramaUsage
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import video as video_mod

    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", 0.0)

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_vid", title="t", budget_cny=8.0, spent_cny=0.0))
        await s.commit()

    await video_mod._record_video_usage(
        "d_vid", "e1", 1, DramaShot(id=1, duration_sec=30),
        attempt=1, output_ok=True,
    )

    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
        assert row.model == "libtv:HappyWan"
        assert row.chars == 30
        assert row.credits == 216.0
        assert row.cost_cny == 0.0
        assert row.cny_unknown is True
        assert row.estimated is False, "显式积分单价 → 计入积分熔断（W207 起短视频同口径）"
        proj = await s.get(DramaProject, "d_vid")
        assert proj.spent_cny == 0.0


@pytest.mark.asyncio
async def test_record_video_cost_libtv_with_rate_adds_cny(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import video as video_mod

    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_CREDIT_CNY", 0.01)

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_vid2", title="t", budget_cny=8.0, spent_cny=0.0))
        await s.commit()

    await video_mod._record_video_usage(
        "d_vid2", "e1", 1, DramaShot(id=2, duration_sec=30),
        attempt=1, output_ok=True,
    )

    async with get_session_factory()() as s:
        proj = await s.get(DramaProject, "d_vid2")
        assert round(proj.spent_cny, 6) == 2.16


@pytest.mark.asyncio
async def test_record_video_cost_magpie_keeps_legacy_cny(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaShot, DramaUsage
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import video as video_mod

    _set_prices(monkeypatch, {
        "video_per_sec": 1.3,
        "video_per_sec_by_model": {"opendesign/wan-2.7": 0.72},
    })
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "magpie")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", "opendesign/wan-2.7")

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_vid3", title="t", budget_cny=8.0, spent_cny=0.0))
        await s.commit()

    await video_mod._record_video_usage(
        "d_vid3", "e1", 1, DramaShot(id=3, duration_sec=5),
        attempt=1, output_ok=True,
    )

    async with get_session_factory()() as s:
        row = (await s.execute(select(DramaUsage))).scalars().one()
        assert row.credits is None
        assert row.cny_unknown is False
        assert row.cost_cny == 3.6


# ---------------------------------------------------------------------------
# 积分预算
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_credit_budget_blocks_when_exceeded(
    _isolate_data_dir, db_session, monkeypatch,
):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 1000.0)

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_bud", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        # W172：只有显式价格（estimated=False）才计入积分熔断；这里模拟已知价
        await record_usage(
            s, drama_id="d_bud", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=120, credits=900.0, cny_unknown=True, estimated=False,
        )
        await s.commit()

    async with get_session_factory()() as s:
        await check_budget(s, "d_bud")  # 900 < 1000：放行

    async with get_session_factory()() as s:
        await record_usage(
            s, drama_id="d_bud", episode_id="e2", stage="video", model="libtv:HappyWan",
            kind="video", chars=30, credits=150.0, cny_unknown=True, estimated=False,
        )
        await s.commit()

    async with get_session_factory()() as s:
        with pytest.raises(DramaBudgetExceeded, match="积分预算"):
            await check_budget(s, "d_bud")


@pytest.mark.asyncio
async def test_credit_budget_ignores_null_credits(_isolate_data_dir, db_session, monkeypatch):
    """历史行 / 单价缺失行 credits=NULL，不能算成 0 已用也不能触发拦截。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 10.0)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_null", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_null", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=120, credits=None, cny_unknown=True,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await check_budget(s, "d_null")


@pytest.mark.asyncio
async def test_credit_budget_disabled_by_default(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_off", title="t", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_off", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=600, credits=4320.0, cny_unknown=True,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await check_budget(s, "d_off")  # 默认 0 = 未启用


@pytest.mark.asyncio
async def test_credit_budget_scoped_per_project(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 100.0)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_a", title="a", budget_cny=0.0, spent_cny=0.0))
        s.add(DramaProject(id="d_b", title="b", budget_cny=0.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_a", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=60, credits=500.0, cny_unknown=True, estimated=False,
        )
        await s.commit()
    async with get_session_factory()() as s:
        with pytest.raises(DramaBudgetExceeded):
            await check_budget(s, "d_a")
        await check_budget(s, "d_b")  # 另一项目不受影响


# ---------------------------------------------------------------------------
# 旧库迁移
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_old_db_migration_adds_credit_columns_and_keeps_history_null(
    _isolate_data_dir, db_session,
):
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory, init_db

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_old", title="t", budget_cny=8.0, spent_cny=0.0))
        await s.commit()
        await record_usage(
            s, drama_id="d_old", episode_id="e1", stage="video", model="libtv:HappyWan",
            kind="video", chars=10, credits=72.0, cny_unknown=True,
        )
        await s.commit()

    # 退回旧形态（无 credits / cny_unknown），模拟升级前的生产库
    for col in ("credits", "cny_unknown"):
        try:
            await db_session.execute(text(f"ALTER TABLE drama_usage DROP COLUMN {col}"))
        except Exception:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
            pytest.skip("sqlite 不支持 DROP COLUMN，跳过旧库列迁移回归")
    await db_session.commit()

    await init_db()
    await init_db()  # 幂等

    async with get_session_factory()() as s:
        cols = {
            row[1] for row in
            (await s.execute(text("PRAGMA table_info(drama_usage)"))).all()
        }
        assert {"credits", "cny_unknown"} <= cols
        old = (await s.execute(text(
            "SELECT credits, cny_unknown FROM drama_usage WHERE drama_id='d_old'"
        ))).one()
        assert old[0] is None, "历史行 credits 不回填"
        assert int(old[1] or 0) == 0

        # 补列后新写入正常
        await record_usage(
            s, drama_id="d_old", episode_id="e2", stage="video", model="libtv:HappyWan",
            kind="video", chars=5, credits=36.0, cny_unknown=False, cost_cny=0.36,
        )
        await s.commit()
        row = (await s.execute(text(
            "SELECT credits, cny_unknown FROM drama_usage WHERE episode_id='e2'"
        ))).one()
        assert float(row[0]) == 36.0
        assert int(row[1]) == 0

# ---------------------------------------------------------------------------
# 只读接口：积分/未知标记可见
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_usage_endpoint_exposes_credits_and_unknown_flag(
    _isolate_data_dir, db_session, admin_token,
):
    from httpx import ASGITransport, AsyncClient

    from backend.app.db.models import DramaProject
    from backend.app.main import app

    db_session.add(DramaProject(id="d_api", title="t", budget_cny=0.0, spent_cny=0.0))
    await db_session.commit()
    await record_usage(
        db_session, drama_id="d_api", episode_id="e1", stage="video",
        model="libtv:HappyWan", kind="video", chars=120, credits=864.0, cny_unknown=True,
    )
    await record_usage(
        db_session, drama_id="d_api", episode_id="e2", stage="video",
        model="libtv:HappyWan", kind="video", chars=5, credits=None, cny_unknown=True,
    )
    await record_usage(
        db_session, drama_id="d_api", episode_id="e1", stage="script",
        model="llm", kind="llm", chars=1000, cost_cny=0.5,
    )
    await db_session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as c:
        r = await c.get("/api/drama/projects/d_api/usage")
    assert r.status_code == 200, r.text
    items = {it["stage"]: it for it in r.json()["items"]}
    # 同阶段两行合计：credits 累加 864（NULL 行不参与），cny_unknown=True
    assert items["video"]["credits"] == 864.0
    assert items["video"]["cny_unknown"] is True
    assert items["video"]["cost_cny"] == 0.0
    # 非 LibTV 行历史用 NULL credits，接口不能返回 0（那是"免费"的误导）
    assert items["script"]["credits"] is None
    assert items["script"]["cny_unknown"] is False


# ---------------------------------------------------------------------------
# 真实出图路径（分镜图 / 定妆图）也必须记积分
# ---------------------------------------------------------------------------

def _png(w: int = 256, h: int = 456) -> bytes:
    import struct
    import zlib

    raw = b"".join(b"\x00" + bytes((30, 60, 120)) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _FakeLibTVImage:
    provider = "libtv"
    model = "General Image 3"

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        return _png()


@pytest.mark.asyncio
async def test_shot_image_libtv_records_credits_and_zero_cny(
    _isolate_data_dir, db_session, monkeypatch,
):
    from datetime import UTC, datetime

    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaEpisode, DramaProject, DramaShot, DramaUsage
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeLibTVImage())
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)

    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_shotc", title="t", style="2D国漫厚涂",
                           aspect_ratio="9:16", budget_cny=8.0, spent_cny=0.0,
                           created_at=now, updated_at=now))
        s.add(DramaEpisode(id="ep_shotc", drama_id="d_shotc", idx=1, title="第 1 集",
                           created_at=now, updated_at=now))
        s.add(DramaShot(drama_id="d_shotc", episode_id="ep_shotc", idx=1,
                        scene_desc="林昭贴墙移动", asset_ids_json="[]",
                        lines_json="[]"))
        await s.commit()
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.drama_id == "d_shotc")
        )).scalars().one()
        project = await s.get(DramaProject, "d_shotc")

    await shots_mod.generate_shot_image("d_shotc", 1, shot.id, project)

    async with get_session_factory()() as s:
        row = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == "d_shotc")
        )).scalars().one()
        assert row.model == "libtv:General Image 3"
        assert row.credits == 2.0
        assert row.cost_cny == 0.0
        assert row.cny_unknown is True
        proj = await s.get(DramaProject, "d_shotc")
        assert proj.spent_cny == 0.0


@pytest.mark.asyncio
async def test_asset_image_libtv_no_longer_charged_057(
    _isolate_data_dir, db_session, monkeypatch,
):
    from datetime import UTC, datetime

    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaAsset, DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory, init_db
    from backend.app.services.drama import assets as assets_mod

    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _FakeLibTVImage())
    monkeypatch.setattr(assets_mod, "archive_in_background", lambda *a, **k: None)

    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_astc", title="t", style="2D国漫厚涂",
                           aspect_ratio="9:16", budget_cny=8.0, spent_cny=0.0,
                           created_at=now, updated_at=now))
        await s.commit()

    aid = None
    async with get_session_factory()() as s:
        asset = DramaAsset(owner_user_id=1, drama_id="d_astc", kind="character",
                           name="张羽", desc_json='{"locked_prompt": "深灰连帽卫衣"}',
                           profile_json="{}", status="draft",
                           created_at=now, updated_at=now)
        s.add(asset)
        await s.commit()
        aid = asset.id
    await init_db()

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_astc")
    await assets_mod.generate_asset_image("d_astc", 1, aid, project)

    async with get_session_factory()() as s:
        row = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == "d_astc")
        )).scalars().one()
        assert row.model == "libtv:General Image 3"
        assert row.credits == 2.0
        assert row.cost_cny == 0.0
        assert row.cny_unknown is True
        proj = await s.get(DramaProject, "d_astc")
        # 关键回归：LibTV 定妆图不再按 0.57 元/张真记 CNY
        assert proj.spent_cny == 0.0

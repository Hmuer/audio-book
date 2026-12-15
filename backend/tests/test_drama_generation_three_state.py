"""W207（契约 §C / §F.2 P3）：三个媒体调用点的生成记账三态接线。

覆盖要求（派单口径）：
1. 分镜图 / 定妆图 / 视频 三条路径各 3 例：成功、上游失败、产物为空；
2. 异常路径一定落账（提交失败、轮询失败、取回失败、产物为空）；
3. `attempt` 按对象递增（同一镜第 N 次写 N）；
4. `upstream_failed` 不计熔断（credits=0，不触发积分预算）；
5. 同一次生成重复记账只写一行（attempt 作幂等键）。

全部 mock / 本地 fixture：不真生成、零积分、零媒体。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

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
from backend.app.services.drama import generation_accounting as acct


# ---------------------------------------------------------------- fixtures --

def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 256, h: int = 456) -> bytes:
    raw = b"".join(b"\x00" + bytes((30, 60, 120)) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _set_prices(monkeypatch, table: dict) -> None:
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(
        cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps(table, ensure_ascii=False),
    )


async def _seed_project_episode(drama_id: str, ep_id: str) -> None:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="w207",
                           style="2D国漫厚涂", episodes_target=1,
                           duration_target_sec=60, aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="scripted",
                           created_at=_now(), updated_at=_now()))
        await s.commit()


async def _seed_shot(drama_id: str, ep_id: str, *, image_path: str | None = None,
                     duration_sec: int = 5, idx: int = 1) -> int:
    async with get_session_factory()() as s:
        shot = DramaShot(owner_user_id=1, drama_id=drama_id, episode_id=ep_id,
                         idx=idx, scene_no="1", scene_desc="林昭贴墙移动",
                         eyeline="{}", staging="{}", duration_sec=duration_sec,
                         image_path=image_path,
                         image_status="ready" if image_path else "pending",
                         video_status="pending", asset_ids_json="[]",
                         lines_json="[]")
        s.add(shot)
        await s.commit()
        return int(shot.id)


async def _usage_rows(drama_id: str) -> list[DramaUsage]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == drama_id)
            .order_by(DramaUsage.attempt, DramaUsage.id)
        )).scalars().all())


# ------------------------------------------------------------------ images --

class _Image:
    provider = "libtv"
    model = "General Image 3"

    def __init__(self, data=None):
        self.data = _png() if data is None else data
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


async def _patch_image(monkeypatch, prov) -> None:
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import assets as assets_mod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)
    monkeypatch.setattr(assets_mod, "archive_in_background", lambda *a, **k: None)
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })


async def _gen_shot(drama_id: str, shot_id: int) -> None:
    from backend.app.services.drama import shots as shots_mod

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, drama_id)
    await shots_mod.generate_shot_image(drama_id, 1, shot_id, project)


# ------------------------------------------------------------------- video --

class _Video:
    provider = "libtv"
    model = "HappyWan"

    def __init__(self, *, submit_error: Exception | None = None,
                 poll: dict | None = None, download_error: Exception | None = None,
                 url: str = "https://x/v.mp4"):
        self.submit_error = submit_error
        self.poll_result = poll or {"status": "ready", "url": url}
        self.download_error = download_error
        self.submits: list[tuple] = []

    async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
        self.submits.append((prompt, image_path, seconds, idem_key))
        if self.submit_error is not None:
            raise self.submit_error
        return "vid_w207"

    async def poll(self, task_id):
        return dict(self.poll_result)

    async def download(self, task_id, dest_dir, filename=None):
        if self.download_error is not None:
            raise self.download_error
        p = Path(dest_dir) / (filename or "out.mp4")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MP4DATA")
        return str(p)


async def _patch_video(monkeypatch, prov) -> object:
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import video as video_mod

    async def _noop():
        return None

    monkeypatch.setattr(ai_factory, "get_video", lambda: prov)
    monkeypatch.setattr(ai_factory, "_magpie_video_factory", lambda: prov)
    monkeypatch.setattr(video_mod, "_probe_libtv_login_if_needed", _noop)
    # 测试不等轮询间隔（生产默认 10s，最小 5s）
    monkeypatch.setattr(video_mod, "_poll_start_seconds", lambda: 0.0)
    return video_mod


async def _gen_video(video_mod, drama_id: str, ep_id: str, shot_id: int,
                     prov) -> str:
    from backend.app.core.config import settings

    video_dir = Path(settings.DATA_DIR) / "drama" / drama_id / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    return await video_mod._generate_one_shot(
        prov, shot, drama_id=drama_id, episode_id=ep_id, owner_user_id=1,
        video_dir=video_dir, timeout=30, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={int(shot_id)},
    )


# ------------------------------------------------------------------ shot 图 --

@pytest.mark.asyncio
async def test_shot_image_success_records_succeeded_row(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_w207_ok", "ep_w207_ok"
    await _seed_project_episode(drama, ep)
    sid = await _seed_shot(drama, ep)
    await init_db()
    prov = _Image()
    await _patch_image(monkeypatch, prov)

    await _gen_shot(drama, sid)

    rows = await _usage_rows(drama)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "succeeded"
    assert row.credits == 2.0
    assert row.object_type == "shot" and row.object_id == str(sid)
    assert row.attempt == 1 and row.refund_state == "not_applicable"
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, sid)
    assert shot.image_status == "ready" and shot.image_path
    assert prov.calls == 1


@pytest.mark.asyncio
async def test_shot_image_provider_error_writes_upstream_failed(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_w207_bad", "ep_w207_bad"
    await _seed_project_episode(drama, ep)
    sid = await _seed_shot(drama, ep)
    await init_db()
    await _patch_image(monkeypatch, _Image(RuntimeError("provider down")))

    await _gen_shot(drama, sid)

    rows = await _usage_rows(drama)
    assert len(rows) == 1, "出图异常也必须落账（不允许账本 0 行）"
    row = rows[0]
    assert row.status == "upstream_failed"
    assert row.credits == 0.0
    assert row.refunded_credits is None
    assert row.refund_state == "not_applicable"
    assert "provider down" in (row.reason or "")
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, sid)
    assert shot.image_status == "failed"


@pytest.mark.asyncio
async def test_shot_image_empty_product_is_upstream_failed(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_w207_empty", "ep_w207_empty"
    await _seed_project_episode(drama, ep)
    sid = await _seed_shot(drama, ep)
    await init_db()
    await _patch_image(monkeypatch, _Image(b""))

    await _gen_shot(drama, sid)

    rows = await _usage_rows(drama)
    assert len(rows) == 1 and rows[0].status == "upstream_failed"
    assert "空产物" in (rows[0].reason or "")
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, sid)
    assert shot.image_status == "failed", "0 字节绝不能标 ready"


@pytest.mark.asyncio
async def test_shot_image_attempt_increments_per_shot(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_w207_att", "ep_w207_att"
    await _seed_project_episode(drama, ep)
    sid = await _seed_shot(drama, ep)
    await init_db()
    await _patch_image(monkeypatch, _Image())

    await _gen_shot(drama, sid)
    await _gen_shot(drama, sid)

    rows = await _usage_rows(drama)
    assert [r.attempt for r in rows] == [1, 2], "同一镜第 N 次生成写 N"
    assert all(r.object_id == str(sid) and r.object_type == "shot" for r in rows)


# ---------------------------------------------------------------- 幂等记账 --

@pytest.mark.asyncio
async def test_record_media_generation_idempotent_per_attempt(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_w207_idem", "ep_w207_idem"
    await _seed_project_episode(drama, ep)
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })
    from backend.app.services.drama.usage import estimate_generation_cost

    bill = estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
    )
    for _ in range(2):
        async with get_session_factory()() as s:
            settlement = await acct.record_media_generation(
                s, drama_id=drama, episode_id=ep, stage="shots", kind="image",
                model="libtv:General Image 3", bill=bill, object_type="shot",
                object_id=77, output_ok=True, attempt=1, owner_user_id=1,
            )
            await s.commit()
    assert settlement.status == "succeeded"
    rows = await _usage_rows(drama)
    assert len(rows) == 1, "同一次生成重复记账只写一行（attempt 作幂等键）"
    assert rows[0].attempt == 1 and rows[0].credits == 2.0


# ---------------------------------------------------------------- 定妆图 --

@pytest.mark.asyncio
async def test_asset_image_success_records_object_state(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama = "d_w207_asset"
    await _seed_project_episode(drama, "ep_w207_asset")
    await init_db()
    await _patch_image(monkeypatch, _Image())

    from backend.app.services.drama import assets as assets_mod

    async with get_session_factory()() as s:
        asset = DramaAsset(owner_user_id=1, drama_id=drama, kind="character",
                           name="林昭", desc_json='{"locked_prompt": "灰色风衣"}',
                           profile_json="{}", status="draft",
                           created_at=_now(), updated_at=_now())
        s.add(asset)
        await s.commit()
        aid = int(asset.id)
        project = await s.get(DramaProject, drama)

    await assets_mod.generate_asset_image(drama, 1, aid, project)

    rows = await _usage_rows(drama)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "succeeded" and row.credits == 2.0
    assert row.object_type == "asset_state"
    assert row.object_id and row.object_id.isdigit()
    assert row.attempt == 1


@pytest.mark.asyncio
async def test_asset_image_failure_writes_upstream_failed(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama = "d_w207_asset_fail"
    await _seed_project_episode(drama, "ep_w207_asset_fail")
    await init_db()
    await _patch_image(monkeypatch, _Image(RuntimeError("provider down")))

    from backend.app.services.drama import assets as assets_mod

    async with get_session_factory()() as s:
        asset = DramaAsset(owner_user_id=1, drama_id=drama, kind="character",
                           name="林昭", desc_json='{"locked_prompt": "灰色风衣"}',
                           profile_json="{}", status="draft",
                           created_at=_now(), updated_at=_now())
        s.add(asset)
        await s.commit()
        aid = int(asset.id)
        project = await s.get(DramaProject, drama)

    with pytest.raises(RuntimeError):
        await assets_mod.generate_asset_image(drama, 1, aid, project)

    rows = await _usage_rows(drama)
    assert len(rows) == 1, "定妆图异常也必须落账"
    assert rows[0].status == "upstream_failed"
    assert rows[0].credits == 0.0 and rows[0].attempt == 1
    async with get_session_factory()() as s:
        asset = await s.get(DramaAsset, aid)
    assert asset.status == "failed"


# ------------------------------------------------------------------ 视频 --

@pytest.mark.asyncio
async def test_video_success_records_credits(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_w207_vid", "ep_w207_vid"
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    await _seed_project_episode(drama, ep)
    frame = tmp_path / "frame.png"
    frame.write_bytes(_png())
    sid = await _seed_shot(drama, ep, image_path=str(frame), duration_sec=5)
    await init_db()
    prov = _Video()
    video_mod = await _patch_video(monkeypatch, prov)

    outcome = await _gen_video(video_mod, drama, ep, sid, prov)
    assert outcome == "ready"

    rows = await _usage_rows(drama)
    assert len(rows) == 1
    row = rows[0]
    assert row.stage == "video" and row.kind == "video"
    assert row.status == "succeeded"
    assert row.credits == 36.0 and row.attempt == 1
    assert row.object_type == "shot" and row.object_id == str(sid)


@pytest.mark.asyncio
async def test_video_terminal_failure_records_refund_evidence(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_w207_vidfail", "ep_w207_vidfail"
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    await _seed_project_episode(drama, ep)
    frame = tmp_path / "frame.png"
    frame.write_bytes(_png())
    sid = await _seed_shot(drama, ep, image_path=str(frame), duration_sec=5)
    await init_db()
    prov = _Video(poll={"status": "failed", "error": "上游 OOM"})
    video_mod = await _patch_video(monkeypatch, prov)

    outcome = await _gen_video(video_mod, drama, ep, sid, prov)
    assert outcome == "failed"

    rows = await _usage_rows(drama)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "upstream_failed" and row.credits == 0.0
    assert row.refunded_credits == 36.0
    assert row.refund_state == "terminal_confirmed", "LibTV 终态失败 → 平台自动退积分"
    assert "上游 OOM" in (row.reason or "")


@pytest.mark.asyncio
async def test_video_submit_exception_records_unconfirmed_failure(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_w207_vidsub", "ep_w207_vidsub"
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    await _seed_project_episode(drama, ep)
    frame = tmp_path / "frame.png"
    frame.write_bytes(_png())
    sid = await _seed_shot(drama, ep, image_path=str(frame), duration_sec=5)
    await init_db()
    prov = _Video(submit_error=RuntimeError("提交超时"))
    video_mod = await _patch_video(monkeypatch, prov)

    outcome = await _gen_video(video_mod, drama, ep, sid, prov)
    assert outcome == "failed"

    rows = await _usage_rows(drama)
    assert len(rows) == 1, "提交失败也是异常路径，必须落账"
    row = rows[0]
    assert row.status == "upstream_failed"
    assert row.refunded_credits is None
    assert row.refund_state == "not_applicable", "未确认终态不写退款证据"


@pytest.mark.asyncio
async def test_video_missing_product_is_upstream_failed(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_w207_vidprod", "ep_w207_vidprod"
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    await _seed_project_episode(drama, ep)
    frame = tmp_path / "frame.png"
    frame.write_bytes(_png())
    sid = await _seed_shot(drama, ep, image_path=str(frame), duration_sec=5)
    await init_db()
    prov = _Video(poll={"status": "ready", "url": ""},
                  download_error=RuntimeError("download 404"))
    video_mod = await _patch_video(monkeypatch, prov)
    monkeypatch.setattr(video_mod, "_FETCH_ATTEMPTS", 1)
    monkeypatch.setattr(video_mod, "_FETCH_RETRY_DELAY_SECONDS", 0.0)

    outcome = await _gen_video(video_mod, drama, ep, sid, prov)
    assert outcome == "failed"

    rows = await _usage_rows(drama)
    assert len(rows) == 1
    assert rows[0].status == "upstream_failed"
    assert "取回失败" in (rows[0].reason or "")


# ------------------------------------------------------------ 不计熔断 --

@pytest.mark.asyncio
async def test_upstream_failed_not_counted_in_credit_budget(
    _isolate_data_dir, db_session, monkeypatch,
):
    """上游失败 credits=0，额度再小也不触发熔断（否则退款行会误伤整个项目）。"""
    from backend.app.core import config as cfgmod
    from backend.app.services.drama.usage import check_budget

    monkeypatch.setattr(cfgmod.settings, "DRAMA_BUDGET_CREDITS_PER_PROJECT", 1.0)
    drama, ep = "d_w207_budget", "ep_w207_budget"
    await _seed_project_episode(drama, ep)
    await _seed_shot(drama, ep)
    _set_prices(monkeypatch, {
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    })
    from backend.app.services.drama.usage import estimate_generation_cost

    bill = estimate_generation_cost(
        "image", "libtv:General Image 3", provider="libtv", calls=1,
    )
    async with get_session_factory()() as s:
        await acct.record_media_generation(
            s, drama_id=drama, episode_id=ep, stage="shots", kind="image",
            model="libtv:General Image 3", bill=bill, object_type="shot",
            object_id=1, output_ok=False, upstream_status="failed", attempt=1,
        )
        await s.commit()
    async with get_session_factory()() as s:
        await check_budget(s, drama)  # 不抛即通过

# ---------------------------------------------------- 账本写失败不吞结果 --

@pytest.mark.asyncio
async def test_accounting_failure_does_not_block_shot_ready(
    _isolate_data_dir, db_session, monkeypatch,
):
    """记账写库失败只 warning：图已经出了就必须标 ready，不能因账本失败回滚产物。"""
    drama, ep = "d_w207_bookfail", "ep_w207_bookfail"
    await _seed_project_episode(drama, ep)
    sid = await _seed_shot(drama, ep)
    await init_db()
    await _patch_image(monkeypatch, _Image())

    from backend.app.services.drama import shots as shots_mod

    async def _boom(*a, **k):
        raise RuntimeError("usage db down")

    monkeypatch.setattr(shots_mod, "record_media_generation", _boom)
    await _gen_shot(drama, sid)

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, sid)
    assert shot.image_status == "ready" and Path(shot.image_path).is_file()
    assert await _usage_rows(drama) == []


@pytest.mark.asyncio
async def test_accounting_failure_does_not_block_video_ready(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_w207_vbookfail", "ep_w207_vbookfail"
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_PROVIDER", "libtv")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_MODEL", "HappyWan")
    monkeypatch.setattr(cfgmod.settings, "LIBTV_VIDEO_RESOLUTION", "480P")
    _set_prices(monkeypatch, {
        "video_credits_per_sec_by_model": {"libtv:HappyWan@480P": 7.2},
    })
    await _seed_project_episode(drama, ep)
    frame = tmp_path / "frame.png"
    frame.write_bytes(_png())
    sid = await _seed_shot(drama, ep, image_path=str(frame), duration_sec=5)
    await init_db()
    prov = _Video()
    video_mod = await _patch_video(monkeypatch, prov)

    async def _boom(*a, **k):
        raise RuntimeError("usage db down")

    monkeypatch.setattr(video_mod, "record_media_generation", _boom)
    outcome = await _gen_video(video_mod, drama, ep, sid, prov)
    assert outcome == "ready"
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, sid)
    assert shot.video_status == "ready" and shot.video_path

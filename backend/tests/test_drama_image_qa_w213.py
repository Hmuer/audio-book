"""W213：确定性图像质检接入（P4 可用子集）。

覆盖（全部 mock / 本地 fixture，零媒体、零积分）：
- IQ1 规格：坏文件/无法解码 → blocked 且**不自动重试**；正常图 → pass/ready。
- IQ5 同图复用：命中 → 自动重试（attempt 递增、新候选）；不同图 → 不触发。
- IQ2/IQ3：黑帧/糊帧 → 只 warn，图仍是 ready（不阻断不重试）。
- 文字字面核对：prompt 有「…」且 OCR 不可用 → warn 降级、不崩；无字面要求不跑 OCR。
- 重试上限：超单镜/整集上限 → blocked 且保留候选。
- 候选表：每次成功出图一行，attempt 递增；人工选中 → ready。
- 人工重跑：不增自动重试计数（仍记账）。
- 合成闸门：blocked / 无可用画面 → 拒绝合成。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.db.models import (
    DramaEpisode,
    DramaProject,
    DramaShot,
    DramaShotCandidate,
    DramaUsage,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import image_qa


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 256, h: int = 456, rgb=(30, 60, 120)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _noise_png(w: int = 256, h: int = 456, seed: int = 1) -> bytes:
    """带噪声的图：避免与另一张纯色图被判同图，且字节数过 IQ1 下限。"""
    import random

    rnd = random.Random(seed)
    rows = []
    for _y in range(h):
        rows.append(b"\x00" + bytes(rnd.randrange(256) for _ in range(w * 3)))

    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


class _Image:
    provider = "libtv"
    model = "General Image 3"

    def __init__(self, frames: list[bytes]):
        self.frames = list(frames)
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        idx = min(self.calls - 1, len(self.frames) - 1)
        return self.frames[idx]


async def _seed(drama_id: str, ep_id: str, shots: list[dict]) -> dict:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="w213",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="scripted",
                           created_at=_now(), updated_at=_now()))
        for item in shots:
            s.add(DramaShot(
                owner_user_id=1, drama_id=drama_id, episode_id=ep_id,
                idx=int(item["idx"]), scene_no="1",
                scene_desc=item.get("scene_desc", "林昭贴墙移动"),
                eyeline="{}", staging="{}", duration_sec=5,
                image_path=item.get("image_path"),
                image_status=item.get("image_status", "pending"),
                video_status="pending", asset_ids_json="[]", lines_json="[]",
            ))
        await s.commit()
        rows = (await s.execute(
            select(DramaShot.id, DramaShot.idx).where(DramaShot.episode_id == ep_id)
        )).all()
        return {int(idx): int(sid) for sid, idx in rows}


async def _patch_image(monkeypatch, prov) -> None:
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_QA_ENABLED", True)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps({
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    }))
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)


async def _gen(drama_id: str, shot_id: int, *, manual: bool = False) -> None:
    from backend.app.services.drama import shots as shots_mod

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, drama_id)
    await shots_mod.generate_shot_image(
        drama_id, 1, shot_id, project, manual=manual,
    )


async def _shot(shot_id: int) -> DramaShot:
    async with get_session_factory()() as s:
        return await s.get(DramaShot, int(shot_id))


async def _candidates(shot_id: int) -> list[DramaShotCandidate]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaShotCandidate).where(
                DramaShotCandidate.shot_id == int(shot_id))
            .order_by(DramaShotCandidate.attempt)
        )).scalars().all())


async def _usage(drama_id: str) -> list[DramaUsage]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == drama_id)
            .order_by(DramaUsage.id)
        )).scalars().all())


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


# ------------------------------------------------------- IQ1 规格（2 例） --

@pytest.mark.asyncio
async def test_iq1_broken_file_blocks_without_retry(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_qa_iq1", "ep_qa_iq1"
    ids = await _seed(drama, ep, [{"idx": 1}])
    await init_db()
    prov = _Image([b"\x89PNG\r\n\x1a\n" + b"garbage"])  # 可写入、不可解码
    await _patch_image(monkeypatch, prov)

    await _gen(drama, ids[1])

    shot = await _shot(ids[1])
    assert shot.image_status == "blocked"
    assert "IQ1_spec" in (shot.error or "")
    assert prov.calls == 1, "IQ1 不自动重试（重试也没用）"
    cands = await _candidates(ids[1])
    assert len(cands) == 1 and cands[0].status == "qa_failed"
    qa = json.loads(shot.image_qa_json or "{}")
    assert qa["status"] == "fail" and qa["issues"][0]["severity"] == "fail"


@pytest.mark.asyncio
async def test_iq1_valid_image_passes(_isolate_data_dir, db_session, monkeypatch):
    drama, ep = "d_qa_iq1_ok", "ep_qa_iq1_ok"
    ids = await _seed(drama, ep, [{"idx": 1}])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png()]))

    await _gen(drama, ids[1])

    shot = await _shot(ids[1])
    assert shot.image_status == "ready" and shot.error is None
    qa = json.loads(shot.image_qa_json or "{}")
    assert qa["status"] == "pass"


# -------------------------------------------------------- IQ5 同图复用 --

@pytest.mark.asyncio
async def test_iq5_duplicate_triggers_auto_retry(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_qa_iq5", "ep_qa_iq5"
    neg = tmp_path / "neg.png"
    neg.write_bytes(_png())          # 与第一次生成完全同图
    ids = await _seed(drama, ep, [
        {"idx": 1, "image_path": str(neg), "image_status": "ready"},
        {"idx": 2},
    ])
    await init_db()
    prov = _Image([_png(), _noise_png(seed=7)])  # 第 1 张重复 → 第 2 张通过
    await _patch_image(monkeypatch, prov)

    await _gen(drama, ids[2])

    shot = await _shot(ids[2])
    assert prov.calls == 2, "命中同图复用必须自动重试一次"
    assert shot.image_status == "ready"
    qa = json.loads(shot.image_qa_json or "{}")
    assert qa["status"] == "pass", "重试后应记录最后一次的通过结果"
    cands = await _candidates(ids[2])
    assert [c.attempt for c in cands] == [1, 2]
    assert cands[0].status == "qa_failed" and cands[1].status in ("qa_passed", "generated")
    # 两次都照常记账（第一次 quality_rejected，第二次成功）
    statuses = [r.status for r in await _usage(drama)]
    assert statuses == ["quality_rejected", "succeeded"]


@pytest.mark.asyncio
async def test_iq5_distinct_image_not_flagged(_isolate_data_dir, db_session, tmp_path,
                                              monkeypatch):
    drama, ep = "d_qa_iq5_ok", "ep_qa_iq5_ok"
    other = tmp_path / "other.png"
    other.write_bytes(_noise_png(seed=3))
    ids = await _seed(drama, ep, [
        {"idx": 1, "image_path": str(other), "image_status": "ready"},
        {"idx": 2},
    ])
    await init_db()
    prov = _Image([_noise_png(seed=11)])
    await _patch_image(monkeypatch, prov)

    await _gen(drama, ids[2])

    shot = await _shot(ids[2])
    assert prov.calls == 1 and shot.image_status == "ready"


# ------------------------------------------------ IQ2/IQ3 只 warn 不阻断 --

@pytest.mark.asyncio
async def test_iq2_dark_frame_warn_only(_isolate_data_dir, db_session, monkeypatch):
    drama, ep = "d_qa_dark", "ep_qa_dark"
    ids = await _seed(drama, ep, [{"idx": 1}])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png(rgb=(2, 2, 2))]))

    await _gen(drama, ids[1])

    shot = await _shot(ids[1])
    assert shot.image_status == "ready", "黑帧只 warn，不得阻断"
    qa = json.loads(shot.image_qa_json or "{}")
    codes = {i.get("detail", "") for i in qa.get("issues", [])}
    assert any("IQ2_dark_blown" in c for c in codes)
    assert qa["status"] == "pass" and all(
        i["severity"] == "warn" for i in qa["issues"] if i.get("rule") == "IQ2_dark_blown")


@pytest.mark.asyncio
async def test_iq3_blur_warn_not_blocked(_isolate_data_dir, db_session, monkeypatch):
    drama, ep = "d_qa_blur", "ep_qa_blur"
    ids = await _seed(drama, ep, [{"idx": 1}])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png()]))  # 纯色 → 拉普拉斯方差低

    await _gen(drama, ids[1])

    shot = await _shot(ids[1])
    assert shot.image_status == "ready"
    qa = json.loads(shot.image_qa_json or "{}")
    assert any(i.get("rule") == "IQ3_blur" for i in qa["issues"])


# ------------------------------------------------ 文字字面核对（OCR 降级） --

@pytest.mark.asyncio
async def test_text_literal_ocr_unavailable_degrades_to_warn(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_qa_ocr", "ep_qa_ocr"
    ids = await _seed(drama, ep, [
        {"idx": 1, "scene_desc": "牌匾上写着「青云宗」三个大字"},
    ])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png()]))
    monkeypatch.setattr(image_qa, "_OCR_IMPL", False)  # 模拟没装 OCR

    await _gen(drama, ids[1])

    shot = await _shot(ids[1])
    assert shot.image_status == "ready", "OCR 不可用必须降级为 warn，不能崩/阻断"
    qa = json.loads(shot.image_qa_json or "{}")
    assert qa["status"] == "pass"
    assert any("OCR 不可用" in i.get("detail", "") for i in qa["issues"])


@pytest.mark.asyncio
async def test_text_literal_not_checked_without_quotes(
    _isolate_data_dir, db_session, monkeypatch,
):
    drama, ep = "d_qa_noquote", "ep_qa_noquote"
    ids = await _seed(drama, ep, [{"idx": 1, "scene_desc": "林昭贴墙移动"}])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png()]))

    called: list[str] = []
    monkeypatch.setattr(image_qa, "ocr_text",
                        lambda path, timeout=12: (called.append(str(path)) or (False, "")))
    await _gen(drama, ids[1])
    assert called == [], "prompt 没有「…」时不该跑 OCR"


# ------------------------------------------------------- 重试上限 blocked --

@pytest.mark.asyncio
async def test_retry_limit_blocks_and_keeps_candidates(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.core import config as cfgmod

    drama, ep = "d_qa_limit", "ep_qa_limit"
    neg = tmp_path / "neg.png"
    neg.write_bytes(_png())
    ids = await _seed(drama, ep, [
        {"idx": 1, "image_path": str(neg), "image_status": "ready"},
        {"idx": 2},
    ])
    await init_db()
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_QA_MAX_RETRIES_PER_SHOT", 1)
    prov = _Image([_png()])  # 每次都重复
    await _patch_image(monkeypatch, prov)

    await _gen(drama, ids[2])

    shot = await _shot(ids[2])
    assert prov.calls == 2, "上限 1 次：初次 + 1 次自动重试"
    assert shot.image_status == "blocked"
    assert (shot.error or "").startswith("qa_retry_exhausted")
    cands = await _candidates(ids[2])
    assert [c.attempt for c in cands] == [1, 2]
    assert all(c.status == "qa_failed" for c in cands)
    async with get_session_factory()() as s:
        ep_row = await s.get(DramaEpisode, ep)
    assert int(ep_row.quality_retry_count) == 2, "最后一次也计数（契约 §E.2）"


@pytest.mark.asyncio
async def test_manual_regenerate_does_not_bump_counters(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    drama, ep = "d_qa_manual", "ep_qa_manual"
    neg = tmp_path / "neg.png"
    neg.write_bytes(_png())
    ids = await _seed(drama, ep, [
        {"idx": 1, "image_path": str(neg), "image_status": "ready"},
        {"idx": 2},
    ])
    await init_db()
    await _patch_image(monkeypatch, _Image([_png()]))  # 重复 → QA fail

    await _gen(drama, ids[2], manual=True)

    shot = await _shot(ids[2])
    async with get_session_factory()() as s:
        ep_row = await s.get(DramaEpisode, ep)
    assert shot.image_status == "blocked", "人工重跑只出一张，不合格就 blocked"
    assert int(shot.image_attempt or 0) == 0
    assert int(ep_row.quality_retry_count or 0) == 0, "人工重跑不增自动重试计数"
    assert any(r.status == "quality_rejected" for r in await _usage(drama)), "仍要记账"


# ------------------------------------------------ 人工选中 / 候选接口 --

@pytest.mark.asyncio
async def test_candidate_select_and_unblock_api(admin_token, _isolate_data_dir):
    drama, ep = "d_qa_api", "ep_qa_api"
    ids = await _seed(drama, ep, [{"idx": 1}])
    await init_db()
    path = Path(__import__("backend.app.core.config", fromlist=["settings"]).settings.DATA_DIR)
    good = path / "drama" / drama / "shots" / "cand_good.png"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_bytes(_png())
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
        shot.image_status = "blocked"
        shot.error = "qa_retry_exhausted: IQ5_duplicate"
        shot.image_attempt = 2
        cand = DramaShotCandidate(
            drama_id=drama, episode_id=ep, shot_id=ids[1], kind="image",
            attempt=2, path=str(good), prompt_hash="sha256:x", model="libtv:General Image 3",
            qa_json=json.dumps({"status": "fail", "issues": [
                {"code": "other", "severity": "fail", "element": "",
                 "detail": "同图复用", "rule": "IQ5_duplicate"}]}),
            status="qa_failed",
        )
        s.add(cand)
        await s.commit()
        cid = int(cand.id)

    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["image_status"] == "blocked"
        assert body["limits"]["per_shot"] >= 3
        assert body["candidates"][0]["id"] == cid
        assert "select_candidate" in body["actions"]

        r = await c.post(f"/api/drama/shots/{ids[1]}/candidates/{cid}/select")
        assert r.status_code == 200, r.text
        assert r.json()["image_status"] == "ready"

        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates")
        assert r.json()["image_status"] == "ready"
        assert r.json()["actions"] == []

    async with get_session_factory()() as s:
        rows = list((await s.execute(
            select(DramaShotCandidate).where(DramaShotCandidate.shot_id == ids[1])
        )).scalars().all())
    assert rows[0].status == "selected" and rows[0].selected_by_user_id == 1


# ------------------------------------------------------------- 合成闸门 --

@pytest.mark.asyncio
async def test_compose_gate_blocks_blocked_shot(_isolate_data_dir, db_session):
    drama, ep = "d_qa_compose", "ep_qa_compose"
    await _seed(drama, ep, [{"idx": 1, "image_status": "blocked"}])
    from backend.app.services.drama import compose as compose_mod

    with pytest.raises(image_qa.ComposeMediaInvalid):
        await compose_mod.compose_storyboard_mp4(drama, ep, "9:16", "full")


@pytest.mark.asyncio
async def test_compose_gate_blocks_unreadable_media(_isolate_data_dir, db_session,
                                                    tmp_path):
    drama, ep = "d_qa_compose_bad", "ep_qa_compose_bad"
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not-a-png")
    await _seed(drama, ep, [{"idx": 1, "image_path": str(bad), "image_status": "ready"}])
    from backend.app.services.drama import compose as compose_mod

    with pytest.raises(image_qa.ComposeMediaInvalid):
        await compose_mod.compose_storyboard_mp4(drama, ep, "9:16", "full")
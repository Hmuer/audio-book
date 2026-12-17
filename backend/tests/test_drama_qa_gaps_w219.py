"""W219：前端联调三缺口——候选预览、结构化 blocked、整集 QA 放行。

全部 mock / 本地 fixture，零媒体、零积分。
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
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import shots as shots_mod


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


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed(drama="d_w219", ep="ep_w219", *, shots: int = 2) -> dict:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama, owner_user_id=1, title="W219", style="2D",
                           aspect_ratio="9:16", budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep, owner_user_id=1, drama_id=drama, idx=1,
                           title="第 1 集", status="scripted",
                           created_at=_now(), updated_at=_now()))
        for i in range(1, shots + 1):
            s.add(DramaShot(owner_user_id=1, drama_id=drama, episode_id=ep, idx=i,
                            scene_no="1", scene_desc="场景", duration_sec=5,
                            image_status="pending", video_status="pending",
                            asset_ids_json="[]", lines_json="[]",
                            preflight_warn_json="{}"))
        await s.commit()
        rows = (await s.execute(
            select(DramaShot.id, DramaShot.idx).where(DramaShot.episode_id == ep)
        )).all()
        return {int(idx): int(sid) for sid, idx in rows}


# ------------------------------------------------------- 1) 候选图预览 --

@pytest.mark.asyncio
async def test_candidate_preview_image_200_and_404(_isolate_data_dir, db_session,
                                                   admin_token, tmp_path):
    ids = await _seed(shots=1)
    img = tmp_path / "cand.png"
    img.write_bytes(_png())
    async with get_session_factory()() as s:
        cand = DramaShotCandidate(
            drama_id="d_w219", episode_id="ep_w219", shot_id=ids[1], kind="image",
            attempt=1, path=str(img), prompt_hash="sha256:x", model="libtv:General Image 3",
            status="qa_passed",
        )
        s.add(cand)
        await s.commit()
        cid = int(cand.id)

    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates/{cid}/image")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("image/")

        # 候选不存在 → 404
        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates/999999/image")
        assert r.status_code == 404
        # 候选存在但文件丢失 → 404（不 500）
        Path(img).unlink()
        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates/{cid}/image")
        assert r.status_code == 404

        # 列表里带 preview_url（相对路径，可直接用）
        r = await c.get(f"/api/drama/shots/{ids[1]}/candidates")
        assert r.status_code == 200
        assert r.json()["candidates"][0]["preview_url"] == (
            f"/api/drama/shots/{ids[1]}/candidates/{cid}/image")


# --------------------------------------------------- 2) 结构化 blocked --

@pytest.mark.asyncio
async def test_blocked_reason_all_enum_values(_isolate_data_dir, db_session):
    ids = await _seed(shots=1)
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
        for reason in shots_mod.BLOCKED_REASONS:
            shots_mod.set_shot_blocked(shot, reason, f"{reason} 的细节")
            fields = shots_mod.shot_blocked_fields(shot)
            assert fields == {"blocked_reason": reason,
                              "blocked_detail": f"{reason} 的细节"}
            assert shot.image_status == "blocked"
            assert shot.error == f"{reason}: {reason} 的细节", "error 保留兼容"
        with pytest.raises(ValueError):
            shots_mod.set_shot_blocked(shot, "not_a_reason")


@pytest.mark.asyncio
async def test_blocked_fields_exposed_in_episode_api(_isolate_data_dir, db_session,
                                                    admin_token):
    ids = await _seed(shots=1)
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
        shots_mod.set_shot_blocked(shot, "image_qa_spec_failed", "IQ1_spec")
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.get("/api/drama/episodes/ep_w219")
        assert r.status_code == 200, r.text
        row = r.json()["shots"][0]
        assert row["blocked_reason"] == "image_qa_spec_failed"
        assert row["blocked_detail"] == "IQ1_spec"
        assert row["error"] == "image_qa_spec_failed: IQ1_spec"  # 旧前端兼容


@pytest.mark.asyncio
async def test_budget_exhaustion_blocks_with_budget_reason(_isolate_data_dir,
                                                           db_session, monkeypatch):
    ids = await _seed(shots=1)
    await init_db()
    from backend.app.services.drama.usage import DramaBudgetExceeded

    async def _broke(*a, **k):
        raise DramaBudgetExceeded("预算已用尽")

    monkeypatch.setattr(shots_mod, "check_budget", _broke)
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, "d_w219")
    await shots_mod.generate_shot_image("d_w219", 1, ids[1], project)

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
    fields = shots_mod.shot_blocked_fields(shot)
    assert shot.image_status == "blocked"
    assert fields["blocked_reason"] == "budget_blocked"
    assert "预算已用尽" in (fields["blocked_detail"] or "")


# --------------------------------------------- 3) 整集 QA 放行 --

@pytest.mark.asyncio
async def test_episode_unblock_only_touches_qa_blocked(_isolate_data_dir, db_session,
                                                       admin_token):
    ids = await _seed(shots=2)
    async with get_session_factory()() as s:
        qa = await s.get(DramaShot, ids[1])
        budget = await s.get(DramaShot, ids[2])
        shots_mod.set_shot_blocked(qa, "qa_retry_exhausted", "IQ5_duplicate")
        shots_mod.set_shot_blocked(budget, "budget_blocked", "积分耗尽")
        qa.image_attempt = 3
        await s.commit()

    async with _client(admin_token) as c:
        r = await c.post("/api/drama/qa/episodes/ep_w219/unblock",
                         json={"reason_code": "manual_qa_unblock", "reason": "人工确认画面可用"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert [x["shot_id"] for x in body["unblocked"]] == [ids[1]]
        assert [x["shot_id"] for x in body["skipped"]] == [ids[2]]
        assert body["counts_reset"] is False

    async with get_session_factory()() as s:
        qa = await s.get(DramaShot, ids[1])
        budget = await s.get(DramaShot, ids[2])
    assert qa.image_status == "pending" and qa.error is None
    assert qa.image_attempt == 3, "放行不重置质量重试计数"
    audit = json.loads(qa.preflight_warn_json)
    assert audit["unblocked"]["reason"] == "人工确认画面可用"
    assert audit["unblocked"]["previous"]["reason"] == "qa_retry_exhausted"
    assert budget.image_status == "blocked", "预算 blocked 不受影响"
    assert json.loads(budget.preflight_warn_json)["blocked"]["reason"] == "budget_blocked"


@pytest.mark.asyncio
async def test_unblocked_shot_can_continue_generation(_isolate_data_dir, db_session,
                                                      monkeypatch):
    """放行后该镜能继续出图（不再是 blocked 死状态）。"""
    ids = await _seed(shots=1)
    await init_db()

    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod

    class _Img:
        provider = "libtv"
        model = "General Image 3"

        def supports_ref_images(self):
            return False

        async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                           ref_images=None):
            return _png()

    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_MODEL_PRICES", json.dumps({
        "image_credits_per_call_by_model": {"libtv:General Image 3": 2.0},
    }))
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: _Img())
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
        shots_mod.set_shot_blocked(shot, "qa_failed_manual", "人工重跑不合格")
        await s.commit()
        project = await s.get(DramaProject, "d_w219")

    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
        shots_mod.clear_shot_blocked(shot, reason="人工放行", user_id=1)
        await s.commit()

    await shots_mod.generate_shot_image("d_w219", 1, ids[1], project)
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, ids[1])
    assert shot.image_status == "ready", "放行后可继续生成并成功"
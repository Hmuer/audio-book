"""W91：成片下载票据（短时效 HMAC，浏览器原生下载）。"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.api.drama_routes import _make_download_ticket
from backend.app.core.config import settings
from backend.app.db.models import DramaEpisode, DramaProject


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed(db_session, ep_id="ep_ticket1", pid="d_ticket"):
    db_session.add(DramaProject(id=pid, owner_user_id=1, title="下载票据",
                                status="composed", created_at=_now(), updated_at=_now()))
    db_session.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=pid, idx=1,
                                title="第1集", status="composed",
                                video_status="ready", created_at=_now(), updated_at=_now()))
    await db_session.commit()
    base = Path(settings.DATA_DIR) / "drama" / pid / "compose"
    base.mkdir(parents=True, exist_ok=True)
    (base / f"ep{ep_id[:8]}_storyboard.mp4").write_bytes(b"FAKE-MP4")
    (base / f"ep{ep_id[:8]}_full.mp4").write_bytes(b"FAKE-MP4-FULL")
    return pid


def _client(token=None):
    from backend.app.main import app
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers=headers)


@pytest.mark.asyncio
async def test_ticket_download_without_bearer(_isolate_data_dir, db_session, admin_token):
    await _seed(db_session)
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/episodes/ep_ticket1/download-ticket?variant=storyboard")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["expires_in"] == 60 and "ticket=" in body["url"]
        url = body["url"]
    # 浏览器 <a href> 场景：无 Authorization，仅 ticket
    async with _client() as c:
        r = await c.get(url)
        assert r.status_code == 200
        assert r.content == b"FAKE-MP4"


@pytest.mark.asyncio
async def test_bearer_path_unchanged(_isolate_data_dir, db_session, admin_token):
    await _seed(db_session)
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/episodes/ep_ticket1/download?variant=storyboard")
        assert r.status_code == 200 and r.content == b"FAKE-MP4"


@pytest.mark.asyncio
async def test_expired_ticket_403(_isolate_data_dir, db_session):
    await _seed(db_session)
    ticket = _make_download_ticket("ep_ticket1", "storyboard", ttl=-1)
    async with _client() as c:
        r = await c.get(f"/api/drama/episodes/ep_ticket1/download?variant=storyboard&ticket={ticket}")
        assert r.status_code == 403 and "过期" in r.json()["detail"]


@pytest.mark.asyncio
async def test_ticket_wrong_ep_or_variant_403(_isolate_data_dir, db_session):
    await _seed(db_session)
    ticket = _make_download_ticket("ep_ticket1", "storyboard")
    async with _client() as c:
        r = await c.get(f"/api/drama/episodes/ep_other/download?variant=storyboard&ticket={ticket}")
        assert r.status_code == 403
        r = await c.get(f"/api/drama/episodes/ep_ticket1/download?variant=full&ticket={ticket}")
        assert r.status_code == 403


@pytest.mark.asyncio
async def test_no_ticket_no_login_401(_isolate_data_dir, db_session):
    await _seed(db_session)
    async with _client() as c:
        r = await c.get("/api/drama/episodes/ep_ticket1/download?variant=storyboard")
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_tampered_ticket_403(_isolate_data_dir, db_session):
    await _seed(db_session)
    ticket = _make_download_ticket("ep_ticket1", "storyboard")
    body, sig = ticket.split(".", 1)
    forged = body + "." + ("0" * len(sig))
    async with _client() as c:
        r = await c.get(f"/api/drama/episodes/ep_ticket1/download?variant=storyboard&ticket={forged}")
        assert r.status_code == 403

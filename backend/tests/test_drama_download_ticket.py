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
    """W304 起下载闸门要求：本地成片可解码 + 字幕 + 当前报告 pass，否则 409。"""
    from backend.tests.media_fixtures import attach_report, passing_report, write_local_compose

    key = f"drama/{pid}/compose/ep{ep_id[:8]}_storyboard.mp4"
    db_session.add(DramaProject(id=pid, owner_user_id=1, title="下载票据",
                                status="composed", created_at=_now(), updated_at=_now()))
    db_session.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=pid, idx=1,
                                title="第1集", status="composed", compose_key=key,
                                video_status="ready", created_at=_now(), updated_at=_now()))
    await db_session.commit()
    from backend.tests.media_fixtures import seed_ready_episode

    await seed_ready_episode(db_session, drama_id=pid, ep_id=ep_id, count=1,
                             images=True, videos=False, dialogue=False)
    write_local_compose(pid, ep_id, "storyboard")
    write_local_compose(pid, ep_id, "full")
    await attach_report(db_session, ep_id, passing_report(ep_id, key), drama_id=pid)
    return pid


def _compose_bytes(pid: str, ep_id: str, variant: str) -> bytes:
    return (Path(settings.DATA_DIR) / "drama" / pid / "compose"
            / f"ep{ep_id[:8]}_{variant}.mp4").read_bytes()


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
        assert r.status_code == 200, r.text
        assert r.content == _compose_bytes("d_ticket", "ep_ticket1", "storyboard")


@pytest.mark.asyncio
async def test_bearer_path_unchanged(_isolate_data_dir, db_session, admin_token):
    await _seed(db_session)
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/episodes/ep_ticket1/download?variant=storyboard")
        assert r.status_code == 200, r.text
        assert r.content == _compose_bytes("d_ticket", "ep_ticket1", "storyboard")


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


# ---------------------------------------------------------------------------
# W95：已归档成片 302 直连对象存储；预签名不可用回退本地流式
# ---------------------------------------------------------------------------

class _RemoteStorage:
    """已归档成片的对象存储替身：记录签名参数，可按需模拟签名不可用。"""

    archives_remotely = True

    def __init__(self, *, presign: bool = True, exists: bool = False):
        self._presign = presign
        self._exists = exists
        self.sign_calls: list[dict] = []

    async def exists(self, key: str) -> bool:
        return self._exists

    def url(self, key, *, filename=None, disposition="inline", expires_in=3600):
        self.sign_calls.append({"key": key, "filename": filename,
                                "disposition": disposition, "expires_in": expires_in})
        if not self._presign:
            return None
        from urllib.parse import quote
        return (f"https://cos.example.com/{key}?sign=1&expires={expires_in}"
                f"&fn={quote(str(filename))}")


@pytest.mark.asyncio
async def test_archived_compose_redirects_to_cos_302(_isolate_data_dir, db_session,
                                                     admin_token, monkeypatch):
    from backend.app.api import drama_routes

    pid = await _seed(db_session)
    ep_id = "ep_ticket1"
    key = f"drama/{pid}/compose/ep{ep_id[:8]}_storyboard.mp4"
    ep = await db_session.get(DramaEpisode, ep_id)
    ep.compose_key = key
    await db_session.commit()

    fake = _RemoteStorage()
    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/episodes/{ep_id}/download?variant=storyboard")
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(f"https://cos.example.com/{key}")
    assert "sign=1" in loc and "expires=60" in loc
    # 可读中文文件名（UTF-8 百分号编码），且按附件下载：
    # 项目名_第NN集_版本_YYYYMMDD.mp4（不含内部 id、集号补零）
    from urllib.parse import quote
    assert quote("下载票据_第01集_图文版_") in loc
    assert ".mp4" in loc
    assert fake.sign_calls and fake.sign_calls[0]["disposition"] == "attachment"


@pytest.mark.asyncio
async def test_presign_failure_falls_back_to_local_200(_isolate_data_dir, db_session,
                                                       admin_token, monkeypatch):
    from backend.app.api import drama_routes

    pid = await _seed(db_session)
    ep_id = "ep_ticket1"
    ep = await db_session.get(DramaEpisode, ep_id)
    ep.compose_key = f"drama/{pid}/compose/ep{ep_id[:8]}_storyboard.mp4"
    await db_session.commit()

    fake = _RemoteStorage(presign=False)
    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/episodes/{ep_id}/download?variant=storyboard")
    assert r.status_code == 200, r.text
    assert r.content == _compose_bytes(pid, ep_id, "storyboard")


@pytest.mark.asyncio
async def test_compose_key_of_other_variant_not_signed(_isolate_data_dir, db_session,
                                                       admin_token, monkeypatch):
    """DB 只存最近一次合成 key：请求 storyboard 时不得拿 full 的 key 去签名。"""
    from backend.app.api import drama_routes

    pid = await _seed(db_session)
    ep_id = "ep_ticket1"
    ep = await db_session.get(DramaEpisode, ep_id)
    ep.compose_key = f"drama/{pid}/compose/ep{ep_id[:8]}_full.mp4"
    await db_session.commit()
    # W304：报告必须与当前 compose_key 一致；本地 storyboard/full 成片与字幕都真实存在
    from backend.tests.media_fixtures import attach_report, passing_report

    await attach_report(db_session, ep_id, passing_report(ep_id, ep.compose_key),
                        drama_id=pid)

    fake = _RemoteStorage(exists=False)
    monkeypatch.setattr(drama_routes, "get_storage", lambda: fake)
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/episodes/{ep_id}/download?variant=storyboard")
    assert r.status_code == 200, r.text
    assert r.content == _compose_bytes("d_ticket", "ep_ticket1", "storyboard")
    assert all("_full.mp4" not in c["key"] for c in fake.sign_calls)

"""magpie 视频通道（/v1/videos）provider 与 video 阶段编排单测（mock httpx，离线）。"""
from __future__ import annotations

import base64
import json
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from backend.app.ai.providers import magpie_video as mv
from backend.app.ai.providers.magpie_video import (
    MagpieVideoProvider,
    build_image_reference,
    clamp_duration,
    idempotency_key,
    image_to_data_url,
    model_caps,
    resolve_resolution,
)
from sqlalchemy import select

from backend.app.db.models import DramaEpisode, DramaShot
from backend.app.db.session import get_session_factory
from backend.app.services.drama import video as video_mod


def _png(w=8, h=8, rgb=(30, 60, 120)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _Transport:
    """记录请求并按序返回预设响应；用于 mock httpx.AsyncClient。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def patch_sleep(monkeypatch):
    """mock sleep，并让编排用的单调时钟随 sleep 推进（避免超时用例真等）。"""
    calls: list[float] = []
    clock = {"t": 1000.0}

    async def _sleep(sec):
        calls.append(sec)
        clock["t"] += float(sec)

    monkeypatch.setattr(mv.asyncio, "sleep", _sleep)
    monkeypatch.setattr(video_mod.asyncio, "sleep", _sleep)
    monkeypatch.setattr(video_mod.time, "monotonic", lambda: clock["t"])
    return calls


def _client(transport: _Transport):
    def _factory(timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(transport.handler), timeout=timeout)

    return _factory


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_submit_builds_data_url_and_idempotency_key(tmp_path, monkeypatch):
    img = tmp_path / "shot_1.png"
    img.write_bytes(_png())
    transport = _Transport([
        httpx.Response(200, json={"id": "vid_abc"}),
    ])
    monkeypatch.setattr(mv, "_new_client", _client(transport))
    p = MagpieVideoProvider(model="opendesign/x", api_key="k", base_url="https://magpie.test/v1")

    task_id = await p.submit("镜头推进", image_path=str(img), seconds=5, idem_key="key-1")

    assert task_id == "vid_abc"
    req = transport.requests[0]
    assert req.method == "POST" and str(req.url) == "https://magpie.test/v1/videos"
    assert req.headers["Idempotency-Key"] == "key-1"
    assert req.headers["Authorization"] == "Bearer k"
    body = json.loads(req.content)
    expected = "data:image/png;base64," + base64.b64encode(_png()).decode()
    # 实测：input_reference 必须是对象 {"image_url": data URL}，传字符串会 400
    assert body["input_reference"] == {"image_url": expected}
    assert body["input_reference"]["image_url"].startswith("data:image/png;base64,")
    assert body["model"] == "opendesign/x" and body["prompt"] == "镜头推进"
    assert body["duration"] == 5


def test_clamp_duration_per_model(tmp_path):
    seedance = "opendesign/doubao-seedance-2-5-flash-261115"
    # Seedance 4–30
    assert clamp_duration(3, seedance) == 4
    assert clamp_duration(5, seedance) == 5
    assert clamp_duration(40, seedance) == 30
    # MAGI-2 只能 4/5
    assert clamp_duration(9, "opendesign/magi-2") == 5
    assert clamp_duration(3, "opendesign/magi-2") == 4
    # 未知模型保守 4–5
    assert clamp_duration(9, "some/unknown") == 5
    assert model_caps(seedance)["duration_max"] == 30
    # resolution 回退到模型默认
    assert resolve_resolution(seedance, "720p") == "720p"
    assert resolve_resolution(seedance, "1080p") == "720p"
    assert resolve_resolution("opendesign/magi-2", "720p") == "1080p"
    assert resolve_resolution("opendesign/wan-2.7", "1080p") == "1080p"

    jpg = tmp_path / "a.jpg"
    jpg.write_bytes(b"\xff\xd8\xff" + b"0" * 20)
    assert image_to_data_url(str(jpg)).startswith("data:image/jpeg;base64,")
    assert build_image_reference(str(jpg)) == {
        "image_url": image_to_data_url(str(jpg)),
    }
    assert idempotency_key("a", 1) == idempotency_key("a", 1)
    assert idempotency_key("a", 1) != idempotency_key("a", 2)


@pytest.mark.asyncio
async def test_submit_includes_resolution_but_never_ratio(tmp_path, monkeypatch):
    img = tmp_path / "shot.png"
    img.write_bytes(_png())
    transport = _Transport([httpx.Response(200, json={"id": "vid_r"})])
    monkeypatch.setattr(mv, "_new_client", _client(transport))
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_RESOLUTION", "1080p")
    p = MagpieVideoProvider(model="opendesign/doubao-seedance-2-5-flash-261115",
                            api_key="k", base_url="https://magpie.test/v1")
    await p.submit("镜头", image_path=str(img), seconds=5)
    body = json.loads(transport.requests[0].content)
    # 网关带 ratio 即 400（实测），请求体绝不能出现该字段
    assert "ratio" not in body
    # Seedance 不支持 1080p → 回退 720p
    assert body["resolution"] == "720p"
    assert body["duration"] == 5


@pytest.mark.asyncio
async def test_submit_retries_same_key_on_5xx_then_succeeds(monkeypatch, patch_sleep):
    transport = _Transport([
        httpx.Response(502, text="bad gateway"),
        httpx.ConnectError("boom"),
        httpx.Response(200, json={"id": "vid_retry"}),
    ])
    monkeypatch.setattr(mv, "_new_client", _client(transport))
    p = MagpieVideoProvider(model="m", api_key="k", base_url="https://magpie.test/v1")

    task_id = await p.submit("x", seconds=5, idem_key="same-key")

    assert task_id == "vid_retry"
    assert len(transport.requests) == 3
    assert {r.headers["Idempotency-Key"] for r in transport.requests} == {"same-key"}
    assert patch_sleep == [2.0, 4.0]


@pytest.mark.asyncio
async def test_submit_4xx_not_retried_and_reports_gateway_message(monkeypatch):
    transport = _Transport([
        httpx.Response(400, json={"error": {"message": "say what to film in prompt",
                                            "type": "invalid_request_error"}}),
    ])
    monkeypatch.setattr(mv, "_new_client", _client(transport))
    p = MagpieVideoProvider(model="m", api_key="k", base_url="https://magpie.test/v1")

    with pytest.raises(RuntimeError) as ei:
        await p.submit("x", seconds=5)
    assert "HTTP 400" in str(ei.value) and "say what to film in prompt" in str(ei.value)
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_submit_empty_prompt_rejected_locally():
    p = MagpieVideoProvider(model="m", api_key="k", base_url="https://magpie.test/v1")
    with pytest.raises(ValueError):
        await p.submit("   ", seconds=5)


# ---------------------------------------------------------------------------
# poll / download
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_maps_status(monkeypatch):
    cases = [
        ({"status": "queued"}, "pending"),
        ({"status": "in_progress", "progress": 40}, "rendering"),
        ({"status": "completed", "url": "https://x/v.mp4"}, "ready"),
        ({"status": "failed", "error": {"message": "render blew up"}}, "failed"),
    ]
    for payload, expected in cases:
        transport = _Transport([httpx.Response(200, json=payload)])
        monkeypatch.setattr(mv, "_new_client", _client(transport))
        p = MagpieVideoProvider(model="m", api_key="k", base_url="https://magpie.test/v1")
        out = await p.poll("vid_1")
        assert out["status"] == expected, payload
        if expected == "ready":
            assert out["url"] == "https://x/v.mp4"
        if expected == "failed":
            assert out["error"] == "render blew up"


@pytest.mark.asyncio
async def test_download_writes_mp4(tmp_path, monkeypatch):
    transport = _Transport([httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"x" * 64,
                                            headers={"content-type": "video/mp4"})])
    monkeypatch.setattr(mv, "_new_client", _client(transport))
    p = MagpieVideoProvider(model="m", api_key="k", base_url="https://magpie.test/v1")

    path = await p.download("vid_1", str(tmp_path / "out"), filename="shot_7.mp4")

    assert Path(path).read_bytes().startswith(b"\x00\x00\x00\x18ftyp")
    assert str(transport.requests[0].url) == "https://magpie.test/v1/videos/vid_1/content"


# ---------------------------------------------------------------------------
# 工厂：DRAMA_VIDEO_MODEL 为空 = 未配置
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_video_none_when_model_unset(_isolate_data_dir, monkeypatch):
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", "")
    monkeypatch.setattr(cfgmod, "get_active", lambda kind: ("magpie", "m", {
        "id": "magpie", "base_url": "https://magpie.test/v1", "api_key": "k",
    }))
    assert ai_factory.get_video() is None

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_MODEL", "opendesign/magi-2")
    prov = ai_factory.get_video()
    assert isinstance(prov, MagpieVideoProvider)
    assert prov.model == "opendesign/magi-2" and prov.base_url == "https://magpie.test/v1"

    # 激活视频厂商 id 是 opendesign、base_url 指向 magpie 时同样走该通道
    monkeypatch.setattr(cfgmod, "get_active", lambda kind: ("opendesign", "m", {
        "id": "opendesign", "base_url": "https://magpie.test/v1", "api_key": "k",
    }))
    assert isinstance(ai_factory.get_video(), MagpieVideoProvider)


def test_settings_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["DRAMA_VIDEO_MODEL"][1] == "AI漫剧"
    assert _EDITABLE_SETTINGS["DRAMA_VIDEO_POLL_INTERVAL_SEC"][0] == "int"
    assert _EDITABLE_SETTINGS["DRAMA_VIDEO_RESOLUTION"][0] == "str"
    assert "DRAMA_VIDEO_RATIO" not in _EDITABLE_SETTINGS
    # 默认用实测可用的 Seedance 2.5 Flash（720p、最快）
    assert settings.DRAMA_VIDEO_MODEL == "opendesign/doubao-seedance-2-5-flash-261115"
    assert settings.DRAMA_VIDEO_POLL_INTERVAL_SEC == 10
    assert settings.DRAMA_VIDEO_RESOLUTION == "720p"
    assert not hasattr(settings, "DRAMA_VIDEO_RATIO")
    # 单镜超时上限 35 分钟
    assert settings.DRAMA_VIDEO_TIMEOUT_SECONDS == 2100


# ---------------------------------------------------------------------------
# video 阶段编排：轮询退避 / 超时 / 落盘 / 记账
# ---------------------------------------------------------------------------

async def _seed_episode(drama_id: str, ep_id: str, n_shots: int = 1, tmp_path: Path | None = None):
    tmp = tmp_path
    async with get_session_factory()() as s:
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="voiced", video_status="pending_model",
                           created_at=_now(), updated_at=_now()))
        for i in range(1, n_shots + 1):
            img = tmp / f"shot_{i}.png"
            img.write_bytes(_png())
            s.add(DramaShot(owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=i,
                            scene_desc="林昭贴墙移动", image_path=str(img), image_status="ready",
                            duration_sec=5, video_status="pending",
                            asset_ids_json="[]", lines_json="[]"))
        await s.commit()


@pytest.mark.asyncio
async def test_episode_video_ready_downloads_and_records_cost(_isolate_data_dir, db_session,
                                                              tmp_path, monkeypatch, patch_sleep):
    ep_id = "ep_v1"
    await _seed_episode("d_v1", ep_id, tmp_path=tmp_path)

    class _Prov:
        def __init__(self):
            self.polls = 0
            self.submits: list[tuple] = []

        async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
            self.submits.append((prompt, seconds, idem_key))
            return "vid_1"

        async def poll(self, task_id):
            self.polls += 1
            return {"status": "rendering"} if self.polls == 1 else {"status": "ready",
                                                                     "url": "https://x/v.mp4"}

        async def download(self, task_id, dest_dir, filename=None):
            p = Path(dest_dir) / filename
            p.write_bytes(b"MP4DATA")
            return str(p)

    from backend.app.ai import factory as ai_factory

    prov = _Prov()
    monkeypatch.setattr(ai_factory, "get_video", lambda: prov)
    monkeypatch.setattr(ai_factory, "_magpie_video_factory", lambda: prov)

    res = await video_mod.generate_episode_video("d_v1", 1, ep_id)

    assert res["ready"] == 1 and res["failed"] == 0
    prompt, seconds, key = prov.submits[0]
    assert "图生视频" in prompt and "林昭贴墙移动" in prompt and seconds == 5
    # 退避：10s → 20s（封顶 30s）
    assert patch_sleep == [10.0, 20.0]
    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().first()
        assert shot.video_status == "ready"
        assert shot.video_path.endswith("shot_1.mp4") and Path(shot.video_path).read_bytes() == b"MP4DATA"
        ep = await s.get(DramaEpisode, ep_id)
        assert ep.status == "video_ready" and ep.video_status == "ready"


@pytest.mark.asyncio
async def test_episode_video_timeout_marks_failed(_isolate_data_dir, db_session, tmp_path,
                                                 monkeypatch, patch_sleep):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_VIDEO_TIMEOUT_SECONDS", 60)
    await _seed_episode("d_v2", "ep_v2", tmp_path=tmp_path)

    class _Prov:
        async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
            return "vid_2"

        async def poll(self, task_id):
            return {"status": "rendering"}

    from backend.app.ai import factory as ai_factory

    monkeypatch.setattr(ai_factory, "get_video", lambda: _Prov())
    res = await video_mod.generate_episode_video("d_v2", 1, "ep_v2")
    assert res["failed"] == 1
    async with get_session_factory()() as s:
        shot = (await s.execute(select(DramaShot))).scalars().first()
        assert shot.video_status == "failed" and "超时" in (shot.error or "")


@pytest.mark.asyncio
async def test_episode_video_without_model_pending(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.ai import factory as ai_factory

    monkeypatch.setattr(ai_factory, "get_video", lambda: None)
    res = await video_mod.generate_episode_video("d_v3", 1, "ep_none")
    assert res == {"status": "pending_model"}


@pytest.mark.asyncio
async def test_single_shot_regenerate_really_generates(_isolate_data_dir, db_session,
                                                      tmp_path, monkeypatch, patch_sleep):
    """页面「重新生成视频」必须真的出片：只跑该镜，并收敛本集状态。

    回归：该接口曾经只把 video_status 置成 pending 就返回，没有任何后台任务，
    页面永远停在 pending（用户点了没有任何反应）。
    """
    await _seed_episode("d_v4", "ep_v4", n_shots=2, tmp_path=tmp_path)
    async with get_session_factory()() as s:
        shots = (await s.execute(select(DramaShot).order_by(DramaShot.idx))).scalars().all()
        target = shots[1]
        # 第一镜已就绪，第二镜待补跑
        shots[0].video_status = "ready"
        shots[0].video_path = str(tmp_path / "shot_1.mp4")
        (tmp_path / "shot_1.mp4").write_bytes(b"OLD")
        await s.commit()
        target_id = target.id

    class _Prov:
        def __init__(self):
            self.submits: list[str] = []

        async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
            self.submits.append(image_path or "")
            return "vid_4"

        async def poll(self, task_id):
            return {"status": "ready", "url": "https://x/v4.mp4"}

        async def download(self, task_id, dest_dir, filename=None):
            p = Path(dest_dir) / (filename or "v.mp4")
            p.write_bytes(b"MP4DATA")
            return str(p)

    from backend.app.ai import factory as ai_factory

    prov = _Prov()
    monkeypatch.setattr(ai_factory, "get_video", lambda: prov)

    res = await video_mod.generate_shot_video("d_v4", 1, target_id)

    assert res["shot"] == "ready" and res["ready"] == 2
    assert len(prov.submits) == 1, "只应生成被点的那一镜"
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, target_id)
        assert shot.video_status == "ready" and Path(shot.video_path).read_bytes() == b"MP4DATA"
        ep = await s.get(DramaEpisode, "ep_v4")
        assert ep.video_status == "ready" and ep.status == "video_ready"

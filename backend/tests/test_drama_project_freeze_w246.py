"""W246：项目冻结（停止投入）——守卫覆盖与「不锁整理」边界。

覆盖：
1. 冻结/解冻 API + 项目详情/列表字段；重复冻结幂等；解冻显式恢复；
2. 冻结后所有生成/导出入口被拒（409 + code=PROJECT_FROZEN），且 **provider 未被调用**：
   API 层（阶段提交、单镜图片/配音/视频、资产单张/单状态、预算放行、下载票据/下载）
   与**服务层直调**（shots/assets/tts/video/compose/pipeline/queue/season_text）；
3. 解冻后恢复生成；未冻结项目行为不变；其它项目不受影响；
4. 冻结**不阻止**文本编辑/内容版本/只读接口。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from backend.app.core.config import settings
from backend.app.db.models import (
    DramaAsset,
    DramaAssetState,
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
    DramaQueueItem,
    DramaShot,
    DramaUsage,
)
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import content_versions as cv
from backend.app.services.drama.freeze import ProjectFrozen


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"w246-freeze"


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed(drama_id: str = "d_w246", *, seed: int = 1) -> dict:
    await init_db()
    ep_id = f"{drama_id}_ep1"
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title=f"冻结测试{seed}",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="scripted",
                           scenes_json="[]", created_at=_now(), updated_at=_now()))
        asset = DramaAsset(owner_user_id=1, drama_id=drama_id, kind="character",
                           name="林昭", desc_json='{"locked_prompt": "灰衣"}',
                           profile_json="{}", status="imaged")
        s.add(asset)
        await s.flush()
        s.add(DramaAssetState(
            asset_id=int(asset.id), state_key="default", label="默认",
            overrides_json="{}", locked_prompt="灰衣", version=1,
            image_status="imaged", created_at=_now(), updated_at=_now(),
        ))
        shot = DramaShot(
            owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=1,
            scene_no="1-1", scene_desc="林昭站在报名台前", duration_sec=5,
            image_prompt="AI 图稿", video_prompt="AI 视频稿",
            image_status="pending", video_status="pending", audio_status="pending",
            asset_ids_json=json.dumps([int(asset.id)]), lines_json="[]",
            staging="{}", eyeline="{}", shot_size="中景", emotion="calm",
            scene_asset_id=None,
        )
        s.add(shot)
        await s.commit()
        return {"drama_id": drama_id, "episode_id": ep_id,
                "asset_id": int(asset.id), "shot_id": int(shot.id)}


class _Counter:
    """统一计数假 provider：被调用就 +1（用于断言「冻结时一次都没调」）。"""

    provider = "fake"
    model = "fake-image"

    def __init__(self):
        self.calls = 0

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, *a, **kw):
        self.calls += 1
        return _png()

    async def submit(self, *a, **kw):
        self.calls += 1
        return "task_fake"

    async def poll(self, *a, **kw):
        self.calls += 1
        return {"status": "succeeded", "video_path": None}

    async def download(self, *a, **kw):
        self.calls += 1
        return _png()

    async def synthesize(self, *a, **kw):
        self.calls += 1
        return b"mp3"


def _patch_providers(monkeypatch) -> dict:
    from backend.app.ai import factory as ai_factory
    from backend.app.core import config as cfgmod
    from backend.app.services.drama import shots as shots_mod

    counter = _Counter()
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: counter)
    monkeypatch.setattr(ai_factory, "get_tts", lambda *a, **k: counter)
    monkeypatch.setattr(ai_factory, "get_video", lambda *a, **k: counter)
    monkeypatch.setattr(ai_factory, "get_llm", lambda *a, **k: counter)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(cfgmod.settings, "DRAMA_IMAGE_QA_ENABLED", False)
    monkeypatch.setattr(cfgmod.settings, "DRAMA_SCENE_GATE_MODE", "off")
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)
    return counter


async def _freeze(seed: dict, reason: str = "内容要素照搬，停止投入") -> dict:
    async with _client(_TOKEN[0]) as c:
        r = await c.post(f"/api/drama/projects/{seed['drama_id']}/freeze",
                         json={"reason": reason})
        assert r.status_code == 200, r.text
        return r.json()


_TOKEN: list[str] = []


@pytest.fixture
def token_holder():
    return _TOKEN


async def _project(drama_id: str) -> DramaProject:
    async with get_session_factory()() as s:
        return await s.get(DramaProject, drama_id)


def _expect_frozen(coro):
    return pytest.raises(ProjectFrozen)


# ---------------------------------------------------------------- 1) API --

@pytest.mark.asyncio
async def test_freeze_unfreeze_api_and_fields(_isolate_data_dir, admin_token):
    _TOKEN[:] = [admin_token]
    seed = await _seed()
    body = await _freeze(seed)
    assert body["frozen_at"] and body["frozen_reason"] == "内容要素照搬，停止投入"

    # 详情 + 列表都带字段
    async with _client(admin_token) as c:
        r = await c.get(f"/api/drama/projects/{seed['drama_id']}")
        assert r.status_code == 200
        assert r.json()["frozen_at"] and r.json()["frozen_reason"]
        r = await c.get("/api/drama/projects")
        item = next(x for x in r.json()["items"] if x["id"] == seed["drama_id"])
        assert item["frozen_at"] and item["frozen_reason"]

        # 重复冻结幂等：时间/原因不被刷新
        first = (await _project(seed["drama_id"])).frozen_at
        r = await c.post(f"/api/drama/projects/{seed['drama_id']}/freeze",
                         json={"reason": "另一个原因"})
        assert r.status_code == 200
        frozen = await _project(seed["drama_id"])
        assert frozen.frozen_at == first
        assert frozen.frozen_reason == "内容要素照搬，停止投入"

        # 解冻（W321：冻结中的项目必须带授权理由）
        r = await c.post(f"/api/drama/projects/{seed['drama_id']}/unfreeze",
                         json={"reason_code": "manual_unfreeze",
                               "reason": "人工确认恢复项目投入"})
        assert r.status_code == 200 and r.json()["frozen_at"] is None
        # 幂等：已解冻再解冻仍 200，且不重复写授权行
        r = await c.post(f"/api/drama/projects/{seed['drama_id']}/unfreeze")
        assert r.status_code == 200 and "authorization_id" not in r.json()


# --------------------------------------------- 2) 冻结后 API 入口全被拒 --

@pytest.mark.asyncio
async def test_frozen_blocks_every_api_generation_entry(
    _isolate_data_dir, admin_token, monkeypatch,
):
    _TOKEN[:] = [admin_token]
    counter = _patch_providers(monkeypatch)
    seed = await _seed()
    await _freeze(seed)

    from backend.app.api import drama_routes
    monkeypatch.setattr(drama_routes, "get_active",
                        lambda kind: ("fake-provider", "fake-model", "fake"))

    async with _client(admin_token) as c:
        cases = [
            ("阶段提交（媒体）", "post", f"/api/drama/projects/{seed['drama_id']}/stage/shots",
             {"episode_id": seed["episode_id"]}),
            ("阶段提交（文本）", "post", f"/api/drama/projects/{seed['drama_id']}/stage/outline",
             {}),
            ("全季文本", "post", f"/api/drama/projects/{seed['drama_id']}/season-text", {}),
            ("单镜图片", "post", f"/api/drama/shots/{seed['shot_id']}/regenerate-image", None),
            ("单镜配音", "post", f"/api/drama/shots/{seed['shot_id']}/regenerate-audio", None),
            ("单镜视频", "post", f"/api/drama/shots/{seed['shot_id']}/regenerate-video", None),
            ("资产图片", "post", f"/api/drama/assets/{seed['asset_id']}/regenerate-image", None),
            ("预算放行", "post", f"/api/drama/projects/{seed['drama_id']}/unblock", None),
            ("下载票据", "post", f"/api/drama/episodes/{seed['episode_id']}"
                                "/download-ticket?variant=storyboard", None),
            ("下载成片", "get", f"/api/drama/episodes/{seed['episode_id']}"
                               "/download?variant=storyboard", None),
        ]
        for name, method, url, payload in cases:
            r = await getattr(c, method)(url, **({"json": payload} if payload else {}))
            assert r.status_code == 409, f"{name} 应 409，实际 {r.status_code}: {r.text}"
            assert r.json()["detail"]["code"] == "PROJECT_FROZEN", name
            assert r.json()["detail"]["frozen_reason"], name

        # 状态级资产重出图同样拒
        r = await c.post(f"/api/drama/assets/{seed['asset_id']}/states/1/regenerate-image")
        assert r.status_code in (404, 409)  # 先校验 state 归属；不存在 → 404
    assert counter.calls == 0, "冻结时不得调用任何 provider"

    # 没有留下任何任务/队列行
    async with get_session_factory()() as s:
        tasks = int((await s.execute(
            select(func.count()).select_from(DramaGenerationTask)
            .where(DramaGenerationTask.drama_id == seed["drama_id"])
        )).scalar_one())
    assert tasks == 0


# --------------------------------------- 3) 服务层直调同样被拦 --

@pytest.mark.asyncio
async def test_frozen_blocks_service_level_entries(
    _isolate_data_dir, admin_token, monkeypatch,
):
    _TOKEN[:] = [admin_token]
    counter = _patch_providers(monkeypatch)
    seed = await _seed()
    # 冻结时也要保证 scene-gate 不写、不花钱：直接写库冻结
    async with get_session_factory()() as s:
        p = await s.get(DramaProject, seed["drama_id"])
        p.frozen_at = _now()
        p.frozen_reason = "冻结"
        await s.commit()
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, seed["drama_id"])
        shot = await s.get(DramaShot, seed["shot_id"])
        asset = await s.get(DramaAsset, seed["asset_id"])

    from backend.app.services.drama import assets as assets_mod
    from backend.app.services.drama import compose as compose_mod
    from backend.app.services.drama import pipeline as pipeline_mod
    from backend.app.services.drama import queue as queue_mod
    from backend.app.services.drama import season_text as season_mod
    from backend.app.services.drama import shots as shots_mod
    from backend.app.services.drama import tts as tts_mod
    from backend.app.services.drama import video as video_mod

    with pytest.raises(ProjectFrozen):
        await shots_mod.generate_shot_image(
            seed["drama_id"], 1, seed["shot_id"], project)
    with pytest.raises(ProjectFrozen):
        await shots_mod.generate_episode_shots(
            seed["drama_id"], 1, seed["episode_id"], project)
    with pytest.raises(ProjectFrozen):
        await assets_mod.generate_asset_image(
            seed["drama_id"], 1, seed["asset_id"], project)
    with pytest.raises(ProjectFrozen):
        await assets_mod.generate_episode_assets(
            seed["drama_id"], 1, seed["episode_id"], project)
    with pytest.raises(ProjectFrozen):
        await tts_mod.generate_episode_tts(
            seed["drama_id"], 1, seed["episode_id"], None)
    with pytest.raises(ProjectFrozen):
        await tts_mod.synthesize_shot(seed["drama_id"], 1, seed["shot_id"], None)
    with pytest.raises(ProjectFrozen):
        await video_mod.generate_episode_video(seed["drama_id"], 1, seed["episode_id"])
    with pytest.raises(ProjectFrozen):
        await video_mod.generate_shot_video(seed["drama_id"], 1, seed["shot_id"])
    with pytest.raises(ProjectFrozen):
        await compose_mod.compose_storyboard_mp4(
            seed["drama_id"], seed["episode_id"], "9:16", "storyboard")
    with pytest.raises(ProjectFrozen):
        await compose_mod.compose_video_mp4(
            seed["drama_id"], seed["episode_id"], "9:16", "full")
    with pytest.raises(ProjectFrozen):
        await pipeline_mod.run_stage(
            "task_x", seed["drama_id"], seed["episode_id"], "shots", 1)
    with pytest.raises(ProjectFrozen):
        await queue_mod.submit(seed["drama_id"], seed["episode_id"], "shots", 1)
    with pytest.raises(ProjectFrozen):
        await season_mod.submit_season_text(seed["drama_id"], 1)
    assert counter.calls == 0, "服务层入口也必须在上游调用之前拦住"

    async with get_session_factory()() as s:
        tasks = int((await s.execute(
            select(func.count()).select_from(DramaGenerationTask)
            .where(DramaGenerationTask.drama_id == seed["drama_id"])
        )).scalar_one())
        queues = int((await s.execute(
            select(func.count()).select_from(DramaQueueItem)
            .where(DramaQueueItem.drama_id == seed["drama_id"])
        )).scalar_one())
    assert tasks == 0 and queues == 0


# -------------------------------- 4) 冻结不锁整理（文本/版本/只读） --

@pytest.mark.asyncio
async def test_frozen_allows_text_edits_versions_and_reads(
    _isolate_data_dir, admin_token, monkeypatch,
):
    _TOKEN[:] = [admin_token]
    _patch_providers(monkeypatch)
    seed = await _seed()
    await cv.ensure_content_schema()
    await _freeze(seed)

    async with _client(admin_token) as c:
        # 项目大纲（纯文本）可保存
        r = await c.patch(f"/api/drama/content/project_outline/{seed['drama_id']}", json={
            "expected_version": 0,
            "content": {"synopsis": "冻结后仍可整理文本", "selling_points": ["p1"]},
        })
        assert r.status_code == 200, r.text
        # 资产字段化编辑可保存
        r = await c.patch(f"/api/drama/content/asset_profile/{seed['asset_id']}", json={
            "expected_version": 0,
            "content": {"name": "林昭", "profile": {"look": "灰衣"},
                        "desc": {"locked_prompt": "灰衣"}},
        })
        assert r.status_code == 200, r.text
        # 提示词 override 可写（只影响下次生成，不触发）
        r = await c.put(f"/api/drama/shots/{seed['shot_id']}/prompt-override",
                        json={"image_prompt": "人工稿"})
        assert r.status_code == 200, r.text
        # 只读接口正常
        for url in (f"/api/drama/projects/{seed['drama_id']}",
                    f"/api/drama/episodes/{seed['episode_id']}",
                    f"/api/drama/episodes/{seed['episode_id']}/qa-summary",
                    f"/api/drama/projects/{seed['drama_id']}/usage"):
            assert (await c.get(url)).status_code == 200, url


# -------------------------------- 5) 解冻恢复 + 其它项目不受影响 --

@pytest.mark.asyncio
async def test_unfreeze_restores_generation_and_other_project_unaffected(
    _isolate_data_dir, admin_token, monkeypatch,
):
    _TOKEN[:] = [admin_token]
    counter = _patch_providers(monkeypatch)
    seed = await _seed("d_w246_a", seed=1)
    other = await _seed("d_w246_b", seed=2)
    await _freeze(seed)

    async with get_session_factory()() as s:
        project_other = await s.get(DramaProject, other["drama_id"])
    # 其它项目照常生成
    await _gen(other["drama_id"], other["shot_id"], project_other)
    assert counter.calls == 1, "冻结只影响被冻项目"

    # 解冻后恢复
    async with _client(admin_token) as c:
        r = await c.post(f"/api/drama/projects/{seed['drama_id']}/unfreeze",
                         json={"reason_code": "manual_unfreeze",
                               "reason": "人工确认恢复项目投入"})
        assert r.status_code == 200
    async with get_session_factory()() as s:
        project = await s.get(DramaProject, seed["drama_id"])
    await _gen(seed["drama_id"], seed["shot_id"], project)
    assert counter.calls == 2


async def _gen(drama_id: str, shot_id: int, project) -> None:
    from backend.app.services.drama import shots as shots_mod

    await shots_mod.generate_shot_image(drama_id, 1, shot_id, project)
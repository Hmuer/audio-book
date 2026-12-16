"""W234：质检「只记录不重跑」+ 人工提示词 override。

覆盖：
1. `DRAMA_SCENE_GATE_MODE=off` 仍检测并写 `image_qa_json.scene_gate`（流程不受影响）；
2. 三模式差异只在阻断（off/warn 照常出图，block 拦 L0）；
3. `GET /episodes/{id}` 的 shots 透出 `image_qa` / `image_prompt_version` /
   `image_prompt_override` / `image_prompt_effective`；
4. `GET /episodes/{id}/qa-summary` 分类计数正确；
5. `PUT /shots/{id}/prompt-override` 写入/生效/清除，且**不触发任何生成**。
"""
from __future__ import annotations

import json
import struct
import zlib
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.db.models import DramaEpisode, DramaProject, DramaShot, DramaUsage
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import content_versions as cv
from backend.app.services.drama import shot_language


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(w: int = 64, h: int = 114, rgb=(80, 110, 150)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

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


class _Image:
    provider = "fake"
    model = "fake-image"

    def __init__(self):
        self.calls = 0
        self.prompts: list[str] = []

    def supports_ref_images(self) -> bool:
        return False

    async def generate(self, prompt, *, aspect_ratio, negative_prompt=None,
                       ref_images=None):
        self.calls += 1
        self.prompts.append(str(prompt))
        return _png()


async def _seed(shots: list[dict], *, drama_id: str = "d_w234",
                ep_id: str = "ep_w234") -> dict[int, int]:
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="w234",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="scripted",
                           scenes_json=json.dumps([
                               {"scene_no": "1-1", "scene_asset_id": None,
                                "characters": [], "content": "报名台前"},
                           ], ensure_ascii=False),
                           created_at=_now(), updated_at=_now()))
        for item in shots:
            s.add(DramaShot(
                owner_user_id=1, drama_id=drama_id, episode_id=ep_id,
                idx=int(item["idx"]), scene_no=item.get("scene_no", "1-1"),
                scene_desc=item.get("scene_desc", "齐衍站在报名台前"),
                image_prompt=item.get("image_prompt", "AI 计算稿"),
                video_prompt=item.get("video_prompt", "AI 视频稿"),
                image_status=item.get("image_status", "pending"),
                video_status=item.get("video_status", "pending"),
                image_qa_json=item.get("image_qa_json"),
                image_prompt_version=item.get("image_prompt_version"),
                asset_ids_json=item.get("asset_ids_json", "[]"),
                lines_json="[]", staging="{}", eyeline="{}",
                shot_size="中景", emotion="calm",
            ))
        await s.commit()
        rows = (await s.execute(select(DramaShot.id, DramaShot.idx)
                                .where(DramaShot.episode_id == ep_id))).all()
        return {int(idx): int(sid) for sid, idx in rows}


def _patch_image(monkeypatch, prov, mode: str) -> None:
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import shots as shots_mod

    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot")
    monkeypatch.setattr(settings, "DRAMA_IMAGE_QA_ENABLED", False)
    monkeypatch.setattr(settings, "DRAMA_SCENE_GATE_MODE", mode)
    monkeypatch.setattr(ai_factory, "get_image_provider", lambda: prov)
    monkeypatch.setattr(shots_mod, "archive_in_background", lambda *a, **k: None)


async def _gen(drama_id: str, shot_id: int) -> None:
    from backend.app.services.drama import shots as shots_mod

    async with get_session_factory()() as s:
        project = await s.get(DramaProject, drama_id)
    await shots_mod.generate_shot_image(drama_id, 1, shot_id, project)


async def _shot(shot_id: int) -> DramaShot:
    async with get_session_factory()() as s:
        return await s.get(DramaShot, int(shot_id))


# ------------------------------------------------- 1) off 仍检测并记录 --

@pytest.mark.asyncio
async def test_off_mode_generates_and_records_scene_gate(
    _isolate_data_dir, monkeypatch,
):
    await init_db()
    ids = await _seed([{"idx": 1}])  # scene_asset_id 为空 → L0
    prov = _Image()
    _patch_image(monkeypatch, prov, "off")

    await _gen("d_w234", ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 1, "off 不得影响出图流程"
    assert shot.image_status == "ready"
    gate = json.loads(shot.image_qa_json or "{}")["scene_gate"]
    assert gate["mode"] == "off"
    assert gate["l0_count"] >= 1 and gate["issues"][0]["rule"] == "sg_scene_unbound"
    assert gate["image_prompt_version"] == shot_language.PROMPT_VERSION
    assert gate["at"] and gate["error"] is None


# ---------------------------------------------- 2) 三模式差异只在阻断 --

@pytest.mark.asyncio
async def test_warn_mode_same_flow_as_off(_isolate_data_dir, monkeypatch):
    await init_db()
    ids = await _seed([{"idx": 1}])
    prov = _Image()
    _patch_image(monkeypatch, prov, "warn")

    await _gen("d_w234", ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 1 and shot.image_status == "ready"
    gate = json.loads(shot.image_qa_json or "{}")["scene_gate"]
    assert gate["mode"] == "warn" and gate["l0_count"] >= 1


@pytest.mark.asyncio
async def test_block_mode_is_the_only_difference(_isolate_data_dir, monkeypatch):
    await init_db()
    ids = await _seed([{"idx": 1}])
    prov = _Image()
    _patch_image(monkeypatch, prov, "block")

    await _gen("d_w234", ids[1])

    shot = await _shot(ids[1])
    assert prov.calls == 0 and shot.image_status == "failed"
    gate = json.loads(shot.image_qa_json or "{}")["scene_gate"]
    assert gate["mode"] == "block" and gate["l0_count"] >= 1


# ------------------------------------------- 3) 分镜透出 QA/override --

@pytest.mark.asyncio
async def test_shot_public_exposes_qa_and_prompt_fields(
    _isolate_data_dir, db_session, admin_token,
):
    await init_db()
    qa = {"schema_version": 1, "status": "warn",
          "issues": [{"code": "IQ2_black", "severity": "warn", "detail": "偏暗"}],
          "scene_gate": {"mode": "off", "issues": [
              {"rule": "sg_offscreen_words", "kind": "L1", "msg": "画外表述"}],
              "l0_count": 0, "l1_count": 1}}
    ids = await _seed([
        {"idx": 1, "image_prompt": "AI 稿一", "image_qa_json": json.dumps(qa),
         "image_prompt_version": shot_language.PROMPT_VERSION},
        {"idx": 2, "image_prompt": "AI 稿二"},
    ])
    async with _client(admin_token) as c:
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "人工稿一"})
        assert r.status_code == 200, r.text
        r = await c.get("/api/drama/episodes/ep_w234")
        assert r.status_code == 200, r.text
        shots = {int(s["idx"]): s for s in r.json()["shots"]}

    first, second = shots[1], shots[2]
    assert first["image_qa"]["status"] == "warn"
    assert first["image_qa"]["scene_gate"]["l1_count"] == 1
    assert first["image_prompt_version"] == shot_language.PROMPT_VERSION
    assert first["image_prompt_override"] == "人工稿一"
    assert first["image_prompt_effective"] == "人工稿一"
    assert second["image_prompt_override"] == ""
    assert second["image_prompt_effective"] == "AI 稿二"


# --------------------------------------------------- 4) qa-summary --

@pytest.mark.asyncio
async def test_qa_summary_counts_and_categories(
    _isolate_data_dir, db_session, admin_token,
):
    await init_db()
    shot_a = {
        "schema_version": 1, "status": "fail",
        "issues": [{"code": "IQ5_reuse", "severity": "fail", "detail": "同图复用"}],
        "scene_gate": {"mode": "off", "issues": [
            {"rule": "sg_scene_unbound", "kind": "L0", "msg": "未绑场景"}],
            "l0_count": 1, "l1_count": 0},
    }
    shot_b = {
        "schema_version": 1, "status": "warn",
        "issues": [{"code": "IQ2_black", "severity": "warn", "detail": "偏暗"}],
    }
    ids = await _seed([
        {"idx": 1, "image_qa_json": json.dumps(shot_a)},
        {"idx": 2, "image_qa_json": json.dumps(shot_b)},
        {"idx": 3, "image_qa_json": None},
    ])
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/episodes/ep_w234/qa-summary")
        assert r.status_code == 200, r.text
        body = r.json()

    counts = body["counts"]
    assert counts["total_shots"] == 3 and counts["shots_with_issues"] == 2
    assert counts["scene_gate_L0"] == 1
    assert counts["image_qa_fail"] == 1
    assert counts["image_qa_warn"] == 1
    by_id = {int(x["shot_id"]): x for x in body["items"]}
    cats = {i["category"] for i in by_id[ids[1]]["issues"]}
    assert cats == {"scene_gate_L0", "image_qa_fail"}
    assert {i["category"] for i in by_id[ids[2]]["issues"]} == {"image_qa_warn"}
    assert by_id[ids[3]]["issues"] == []
    assert by_id[ids[1]]["idx"] == 1 and "status" in by_id[ids[1]]


@pytest.mark.asyncio
async def test_qa_summary_counts_distinct_shots(
    _isolate_data_dir, db_session, admin_token,
):
    """同一镜命中两条同类问题，分类计数只算 1 镜（页面文案是「x 镜」）。"""
    await init_db()
    shot = {
        "schema_version": 1, "status": "warn", "issues": [],
        "scene_gate": {"mode": "off", "issues": [
            {"rule": "sg_offscreen_words", "kind": "L1", "msg": "画外表述"},
            {"rule": "sg_scene_name_mismatch", "kind": "L1", "msg": "场景名不符"},
        ], "l0_count": 0, "l1_count": 2},
    }
    ids = await _seed([
        {"idx": 1, "image_qa_json": json.dumps(shot)},
        {"idx": 2, "image_qa_json": None},
    ])
    async with _client(admin_token) as c:
        r = await c.get("/api/drama/episodes/ep_w234/qa-summary")
        assert r.status_code == 200, r.text
        body = r.json()
    counts = body["counts"]
    assert counts["scene_gate_L1"] == 1, counts
    assert counts["shots_with_issues"] == 1, counts
    by_id = {int(x["shot_id"]): x for x in body["items"]}
    assert len([i for i in by_id[ids[1]]["issues"]
                if i["category"] == "scene_gate_L1"]) == 2


# ------------------------------------------------ 5) override 生命周期 --

@pytest.mark.asyncio
async def test_override_write_effective_and_clear(
    _isolate_data_dir, db_session, admin_token,
):
    await init_db()
    await cv.ensure_content_schema()
    ids = await _seed([{"idx": 1, "image_prompt": "AI 稿", "video_prompt": "AI 视频"}])
    async with _client(admin_token) as c:
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "人工稿", "edit_note": "手改构图"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["image_prompt_effective"] == "人工稿"
        assert body["version"] == 1 and body["note"] == "手改构图"

        # 只改 image，video override 保持（未传 = 不改）
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"video_prompt": "人工视频稿"})
        assert r.status_code == 200 and r.json()["image_prompt_override"] == "人工稿"
        assert r.json()["video_prompt_effective"] == "人工视频稿"

        # 空串 = 清除 override 回到 AI 稿
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": ""})
        assert r.status_code == 200
        assert r.json()["image_prompt_override"] == ""
        assert r.json()["image_prompt_effective"] == "AI 稿"
        assert r.json()["video_prompt_override"] == "人工视频稿"


@pytest.mark.asyncio
async def test_override_is_used_by_next_generation(
    _isolate_data_dir, monkeypatch, admin_token,
):
    ids = await _seed([{"idx": 1, "image_prompt": "AI 稿"}])
    await init_db()
    await cv.ensure_content_schema()
    async with _client(admin_token) as c:
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "人工稿：雨夜街口"})
        assert r.status_code == 200, r.text

    prov = _Image()
    _patch_image(monkeypatch, prov, "off")
    await _gen("d_w234", ids[1])
    assert prov.calls == 1
    assert "人工稿：雨夜街口" in prov.prompts[0], "下次生成必须用人工稿"


@pytest.mark.asyncio
async def test_override_does_not_trigger_any_generation(
    _isolate_data_dir, monkeypatch, admin_token,
):
    ids = await _seed([{"idx": 1, "image_status": "ready",
                        "image_prompt": "AI 稿"}])
    await init_db()
    await cv.ensure_content_schema()

    def _boom():
        raise AssertionError("override 不得触发任何生成")

    from backend.app.ai import factory as ai_factory
    monkeypatch.setattr(ai_factory, "get_image_provider", _boom)
    async with _client(admin_token) as c:
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "人工稿"})
        assert r.status_code == 200, r.text

    shot = await _shot(ids[1])
    assert shot.image_status == "stale", "按契约 A.3-3 标 stale（不删产物、不重跑）"
    async with get_session_factory()() as s:
        usage = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == "d_w234")
        )).scalars().all()
    assert usage == [], "不得产生任何用量/扣费"


@pytest.mark.asyncio
async def test_override_expected_version_conflict(
    _isolate_data_dir, db_session, admin_token,
):
    await init_db()
    await cv.ensure_content_schema()
    ids = await _seed([{"idx": 1}])
    async with _client(admin_token) as c:
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "稿一"})
        assert r.status_code == 200
        r = await c.put(f"/api/drama/shots/{ids[1]}/prompt-override",
                        json={"image_prompt": "稿二", "expected_version": 99})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "CONTENT_VERSION_CONFLICT"
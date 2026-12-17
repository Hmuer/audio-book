"""W315：单镜判坏 → 整集 blocked + 授权留痕（append-only）。

件 1：`completeness.shot_defect` 只认**已持久化**的坏标记
（`image_qa_json.status/status`、`human_label/labels/labels_v2/review_label/verdict=bad`、
`image_status=blocked`）；`image_qa_json` 为空 ≠ 坏。
78/80/84 现场（fixture）三条镜的 `image_qa_json` 都是空，人工 labels 只存在于
`verify/w195_vision_qa/labels_v2.json`（未落库）——所以真实数据当前无法判 blocked，
本测试用 fixture 数据构造「标记落库后」的行为，并断言空标记保持 pass（不许放宽判据）。

件 2：授权行 append-only、理由强校验、系统 actor、authorization_id 落任务 progress。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.app.core import config as cfgmod
from backend.app.db.models import DramaAuthorization, DramaGenerationTask
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.drama import authorizations as auth_mod
from backend.app.services.drama import completeness, qa_gates


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _fixture() -> dict:
    from pathlib import Path

    path = Path(__file__).parent / "fixtures" / "drama_defects_78_80_84.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _shot_obj(row: dict, *, image_qa: object = None, image_status: str | None = None):
    """按 fixture 的 shot 行造一个轻量对象（只读字段）。"""
    sh = dict(row.get("shot") or {})
    return type("_S", (), {
        "id": int(sh.get("id") or row.get("shot_id") or 0),
        "idx": int(sh.get("idx") or 0),
        "image_qa_json": image_qa if image_qa is not None else sh.get("image_qa_json"),
        "image_status": image_status if image_status is not None else sh.get("image_status"),
        "lines_json": "[]",
    })()


# ---------------------------------------------------------- 件 1：判定 --

def test_fixture_shots_have_no_persisted_bad_mark():
    """现场真相：78/80/84 的 image_qa_json 都是 None（坏标签只在人工文件，未落库）。"""
    for row in _fixture()["shots"]:
        assert row["shot"]["image_qa_json"] is None
        assert completeness.shot_defect(_shot_obj(row)) is None, row["shot_id"]
    facts = _fixture()["defect_facts"]
    assert facts["78"]["verdict"] == "bad"
    assert facts["84"]["verdict"] == "bad"
    assert facts["80"]["verdict"].startswith("good")


@pytest.mark.parametrize("marks, expect_blocked", [
    ({"status": "fail"}, True),
    ({"human_label": {"label": "bad"}}, True),
    ({"labels_v2": {"label": "bad"}}, True),
    ({"review_label": {"verdict": "bad"}}, True),
    ({"overall": {"status": "fail"}}, True),
    ({"human_label": {"label": "good"}}, False),
    ({}, False),
    (None, False),
])
def test_shot_defect_matrix(marks, expect_blocked):
    row = _fixture()["shots"][0]
    shot = _shot_obj(row, image_qa=json.dumps(marks) if isinstance(marks, dict) else None)
    defect = completeness.shot_defect(shot)
    assert (defect is not None) is expect_blocked
    if defect:
        assert defect["kind"] == "shot_quality" and defect["shot_id"] == 78


def test_image_status_blocked_is_defect():
    row = _fixture()["shots"][0]
    assert completeness.shot_defect(
        _shot_obj(row, image_status="blocked"))["reason"] == "shot_quality_bad"


def test_defects_make_overall_blocked_before_missing():
    """先坏后缺：有缺陷时即使有缺件也是 blocked。"""
    overall = qa_gates.overall_from_gates(
        [], missing_items=[{"kind": "subtitle", "state": "missing"}],
        defects=[{"kind": "shot_quality", "shot_id": 78}],
    )
    assert overall["status"] == "blocked"


def test_episode_status_with_defects_is_blocked_and_lists_defects():
    defect = {"kind": "shot_quality", "shot_id": 78, "idx": 1,
              "message": "镜1 质检判坏", "reasons": ["status_fail"]}
    status, items = completeness.episode_qa_status(
        scenes_json=None, shot_count=2, report=None, compose_key="k",
        status="composed", defects=[defect],
    )
    assert status == "blocked"
    item = next(x for x in items if x["kind"] == "shot_quality")
    assert item["state"] == "defective"
    assert item["evidence"]["defects"][0]["shot_id"] == 78


def test_pure_shell_episode_not_flagged():
    status, items = completeness.episode_qa_status(
        scenes_json=None, shot_count=0, report=None, compose_key=None,
        status="draft", defects=[],
    )
    assert status is None and items == []


# ------------------------------------------------------ 件 2：授权留痕 --

def test_reason_validation():
    assert auth_mod.normalize_reason("人工确认后重跑一镜") == "人工确认后重跑一镜"
    for bad, code in (
        ("", "AUTHORIZATION_REASON_REQUIRED"),
        ("   ", "AUTHORIZATION_REASON_REQUIRED"),
        ("12345", "AUTHORIZATION_REASON_INVALID"),
        ("x" * 201, "AUTHORIZATION_REASON_TOO_LONG"),
        ("我的密钥 sk-xxx", "AUTHORIZATION_REASON_SENSITIVE"),
        ("价格 0.3 元", "AUTHORIZATION_REASON_SENSITIVE"),
    ):
        with pytest.raises(auth_mod.AuthorizationInvalid) as ei:
            auth_mod.normalize_reason(bad)
        assert ei.value.code == code


def _client(token: str) -> AsyncClient:
    from backend.app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {token}"})


async def _seed_project(drama_id: str = "d_auth") -> None:
    from backend.app.db.models import DramaProject

    await init_db()
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="授权测试",
                           style="2D国漫厚涂", aspect_ratio="9:16",
                           budget_cny=60.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        await s.commit()


@pytest.mark.asyncio
async def test_unblock_requires_reason_and_records_authorization(
    _isolate_data_dir, admin_token,
):
    await _seed_project()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_auth/unblock", json={})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"].startswith("AUTHORIZATION_")
        r = await c.post("/api/drama/projects/d_auth/unblock",
                         json={"reason_code": "manual_unblock",
                               "reason": "已确认预算充足，人工放行"})
        assert r.status_code == 200, r.text
        auth_id = r.json()["authorization_id"]
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row is not None
        assert row.action == "unblock_project" and row.actor_kind == "user"
        assert row.actor_user_id == 1 and row.reason_code == "manual_unblock"
        assert "d_auth" in row.scope_ids_json


@pytest.mark.asyncio
async def test_paid_rerun_requires_reason(_isolate_data_dir, admin_token):
    from backend.app.db.models import DramaAsset, DramaEpisode, DramaShot

    await _seed_project("d_auth2")
    async with get_session_factory()() as s:
        s.add(DramaEpisode(id="ep_auth2", owner_user_id=1, drama_id="d_auth2",
                           idx=1, title="第 1 集", created_at=_now(), updated_at=_now()))
        shot = DramaShot(owner_user_id=1, drama_id="d_auth2", episode_id="ep_auth2",
                         idx=1, scene_desc="镜一", asset_ids_json="[]", lines_json="[]")
        asset = DramaAsset(owner_user_id=1, drama_id="d_auth2", kind="character",
                           name="角色", desc_json="{}", profile_json="{}")
        s.add_all([shot, asset])
        await s.commit()
        shot_id, asset_id = int(shot.id), int(asset.id)

    async with _client(admin_token) as c:
        for url in (f"/api/drama/shots/{shot_id}/regenerate-image",
                    f"/api/drama/shots/{shot_id}/regenerate-audio",
                    f"/api/drama/assets/{asset_id}/regenerate-image",
                    "/api/drama/projects/d_auth2/stage/shots"):
            r = await c.post(url, json={})
            assert r.status_code == 422, (url, r.text)
        # 理由非法（纯数字）同样 422
        r = await c.post(f"/api/drama/shots/{shot_id}/regenerate-image",
                         json={"reason_code": "x", "reason": "12345"})
        assert r.status_code == 422
        # 合法理由 → 受理解，且授权行存在
        r = await c.post(f"/api/drama/shots/{shot_id}/regenerate-image",
                         json={"reason_code": "manual_regen",
                               "reason": "人工确认手部崩坏需要重出"})
        assert r.status_code == 202, r.text
        auth_id = r.json()["authorization_id"]
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row.action == "regenerate_paid"
        assert row.scope_kind == "shot" and str(shot_id) in row.scope_ids_json


@pytest.mark.asyncio
async def test_stage_authorization_id_lands_in_task_progress(
    _isolate_data_dir, admin_token,
):
    await _seed_project("d_auth3")
    async with get_session_factory()() as s:
        from backend.app.db.models import DramaEpisode
        s.add(DramaEpisode(id="ep_auth3", owner_user_id=1, drama_id="d_auth3",
                           idx=1, title="第 1 集", created_at=_now(), updated_at=_now()))
        await s.commit()
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_auth3/stage/outline",
                         json={"reason_code": "manual_rerun",
                               "reason": "人工确认大纲需要重跑"})
        assert r.status_code == 202, r.text
        task_id = r.json()["task_id"]
    async with get_session_factory()() as s:
        task = await s.get(DramaGenerationTask, task_id)
        progress = json.loads(task.progress_json or "{}")
        auth_id = progress.get("authorization_id")
        assert isinstance(auth_id, int)
        assert await s.get(DramaAuthorization, auth_id) is not None


@pytest.mark.asyncio
async def test_authorization_is_append_only(_isolate_data_dir, admin_token):
    """append-only：没有 UPDATE/DELETE 路由；授权行只增不改。"""
    await _seed_project("d_auth4")
    async with _client(admin_token) as c:
        r = await c.post("/api/drama/projects/d_auth4/unblock",
                         json={"reason_code": "manual", "reason": "人工放行预算"})
        auth_id = r.json()["authorization_id"]
        # 没有任何管理端点可改/删授权行
        for method, url in (("patch", f"/api/drama/authorizations/{auth_id}"),
                            ("delete", f"/api/drama/authorizations/{auth_id}"),
                            ("put", f"/api/drama/authorizations/{auth_id}")):
            if method == "delete":
                resp = await c.delete(url)
            else:
                resp = await getattr(c, method)(url, json={"reason": "x"})
            assert resp.status_code in (404, 405), (method, resp.status_code)
    async with get_session_factory()() as s:
        row = await s.get(DramaAuthorization, auth_id)
        assert row.reason == "人工放行预算"


def test_system_authorization_uses_actor_kind_system():
    row = auth_mod.build_authorization_row(
        action="regenerate_paid", reason_code="system_image_qa_retry",
        reason="图像质检不合格自动重出（系统）", actor_user_id=None,
        scope_kind="shot", scope_ids=[78, "d1"],
    )
    assert row.actor_kind == "system" and row.actor_user_id is None
    assert row.reason_code == "system_image_qa_retry"
    assert row.evidence_hash.startswith("sha256:")
    with pytest.raises(auth_mod.AuthorizationInvalid):
        auth_mod.build_authorization_row(
            action="unblock_project", reason_code="", reason="", actor_user_id=None,
            scope_kind="project", scope_ids=["d1"],
        )
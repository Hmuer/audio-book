"""W107：结构重复风险评分（只告警 / 按项目聚合 / 分位数与样本量）。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _shot(idx, *, scene=1, camera="static", desc="甲站在殿中", dur=5):
    return SimpleNamespace(idx=idx, scene_asset_id=scene, camera_move=camera,
                           scene_desc=desc, duration_sec=dur)


# ---------------------------------------------------------------------------
# 四类指标
# ---------------------------------------------------------------------------

def test_scene_reuse_metrics():
    from backend.app.services.drama.risk import compute_metrics

    m = compute_metrics([_shot(1, scene=1), _shot(2, scene=1), _shot(3, scene=2),
                         _shot(4, scene=2), _shot(5, scene=2)])
    assert m["scene_reuse_max_run"] == 3          # 场2 连续 3 次
    assert m["scene_reuse_rate"] == pytest.approx(0.6)  # 5 镜 2 个场景
    # 无场景 id → 0，不能报错
    assert compute_metrics([_shot(1, scene=0)])["scene_reuse_rate"] == 0


def test_camera_static_ratio():
    from backend.app.services.drama.risk import compute_metrics

    m = compute_metrics([_shot(1, camera="static"), _shot(2, camera="push_in"),
                         _shot(3, camera="static"), _shot(4, camera="static")])
    assert m["camera_static_ratio"] == pytest.approx(0.75)


def test_desc_similarity():
    from backend.app.services.drama.risk import compute_metrics

    m = compute_metrics([
        _shot(1, desc="沈砚站在殿中，抬头看皇帝"),
        _shot(2, desc="沈砚站在殿中，抬头看皇帝"),
        _shot(3, desc="御花园里落着雪"),
    ])
    assert m["desc_sim_max"] == pytest.approx(1.0)
    assert 0 < m["desc_sim_mean"] < 1
    # 只有一条可用描述时无意义
    only = compute_metrics([_shot(1, desc="甲"), _shot(2, desc="")])
    assert only["desc_sim_max"] is None and only["desc_sim_mean"] is None


def test_duration_distribution():
    from backend.app.services.drama.risk import compute_metrics

    m = compute_metrics([_shot(1, dur=5), _shot(2, dur=5), _shot(3, dur=5), _shot(4, dur=5)])
    assert m["duration_var"] == 0 and m["duration_range"] == 0

    m = compute_metrics([_shot(1, dur=4), _shot(2, dur=6), _shot(3, dur=30)])
    assert m["duration_range"] == 26
    assert m["duration_var"] > 50


def test_percentiles():
    from backend.app.services.drama.risk import _percentile

    values = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert _percentile(values, 0.50) == pytest.approx(5.5)
    assert _percentile(values, 0.90) == pytest.approx(9.1)
    assert _percentile([], 0.5) is None
    assert _percentile([7], 0.9) == 7


# ---------------------------------------------------------------------------
# 聚合与落库
# ---------------------------------------------------------------------------

async def _seed_project(db_session, *, episodes=10, shots_per_ep=4, passed=True,
                        static_ratio=0.5, desc="甲站在殿中", volume="vol_1"):
    from backend.app.db.models import DramaEpisode, DramaProject, DramaShot

    existing = await db_session.get(DramaProject, "d_risk")
    if existing is None:
        db_session.add(DramaProject(id="d_risk", owner_user_id=1, title="p",
                                    created_at=_now(), updated_at=_now()))
        await db_session.commit()
    start = int((await db_session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == "d_risk")
    )).scalars().all().__len__())
    for i in range(start + 1, start + episodes + 1):
        ep_id = f"ep_risk_{i}"
        db_session.add(DramaEpisode(id=ep_id, drama_id="d_risk", idx=i, volume_id=volume,
                                    status="composed" if passed else "scripted",
                                    created_at=_now(), updated_at=_now()))
        static_n = int(round(shots_per_ep * static_ratio))
        for j in range(1, shots_per_ep + 1):
            db_session.add(DramaShot(
                drama_id="d_risk", episode_id=ep_id, idx=j, scene_no=str(j),
                scene_asset_id=(j % 2) + 1, camera_move="static" if j <= static_n else "push_in",
                scene_desc=f"{desc}{j}", duration_sec=20 if i % 2 else 10,
            ))
    await db_session.commit()


@pytest.mark.asyncio
async def test_risk_reports_aggregate_and_mark_insufficient_samples(
    _isolate_data_dir, db_session,
):
    from backend.app.services.drama.risk import run_risk_check

    await _seed_project(db_session, episodes=3, shots_per_ep=4)
    result = await run_risk_check("d_risk", "ep_risk_1")
    assert result["n"]["episode_shots"] == 4
    assert result["n"]["volume_shots"] == 12
    assert result["n"]["project_shots"] == 12
    assert result["n"]["project_episodes"] == 3
    assert result["insufficient_samples"] is True
    assert any("样本不足" in x for x in result["notes"])
    # 分位数一定输出（即便样本少）
    assert set(result["baseline"]) >= {"n", "p50", "p70", "p90"}
    assert result["baseline"]["p50"]["camera_static_ratio"] is not None


@pytest.mark.asyncio
async def test_risk_enough_samples_no_note_and_persists(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama.risk import run_risk_check

    await _seed_project(db_session, episodes=10, shots_per_ep=4)
    result = await run_risk_check("d_risk", "ep_risk_1")
    # 本集 4 镜 → 单集不出结论；但本卷 40 镜 + 10 集基线 → 聚合样本充足
    assert result["insufficient_samples"] is False
    assert result["n"]["baseline_episodes"] == 10
    assert any("仅 4 个镜头" in x and "仅供参考" in x for x in result["notes"])

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "ep_risk_1")
        body = json.loads(ep.risk_warn_json or "{}")
        assert body["version"] == result["version"]
        assert ep.error is None  # 绝不污染 error
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "ep_risk_1")
        )).scalars().first()
        warns = json.loads(shot.preflight_warn_json or "[]")
        assert isinstance(warns, list)


@pytest.mark.asyncio
async def test_risk_warns_when_above_p90(_isolate_data_dir, db_session):
    """当前集 static 占比远高于基线 → 出告警（只描述位置，不用硬阈值）。"""
    from backend.app.services.drama.risk import run_risk_check

    # 基线卷：10 集、25% static；当前卷（vol_2）：10 集全 static
    await _seed_project(db_session, episodes=10, shots_per_ep=4, static_ratio=0.25)
    await _seed_project(db_session, episodes=10, shots_per_ep=4, static_ratio=1.0,
                        desc="完全一样的描述", volume="vol_2", passed=False)

    result = await run_risk_check("d_risk", "ep_risk_11")
    rules = {w["rule"] for w in result["warnings"]}
    assert "risk_camera_static_ratio" in rules
    msg = next(w["msg"] for w in result["warnings"]
               if w["rule"] == "risk_camera_static_ratio")
    assert "p90" in msg and "基线" in msg


@pytest.mark.asyncio
async def test_risk_overwrites_previous_risk_warnings(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama.risk import run_risk_check

    await _seed_project(db_session, episodes=10, shots_per_ep=4)
    await run_risk_check("d_risk", "ep_risk_1")
    await run_risk_check("d_risk", "ep_risk_1")
    async with get_session_factory()() as s:
        shot = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == "ep_risk_1")
        )).scalars().first()
        warns = json.loads(shot.preflight_warn_json or "[]")
    risk_items = [w for w in warns if str(w.get("rule", "")).startswith("risk_")]
    assert len(risk_items) == len({w["rule"] for w in risk_items})  # 不重复累积


@pytest.mark.asyncio
async def test_risk_disabled_switch(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama.risk import run_risk_check

    monkeypatch.setattr(settings, "DRAMA_RISK_WARN", False)
    assert await run_risk_check("d_risk", "ep_risk_1") == {"skipped": "disabled"}


def test_risk_setting_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    assert _EDITABLE_SETTINGS["DRAMA_RISK_WARN"][0] == "bool"
    assert _EDITABLE_SETTINGS["DRAMA_RISK_WARN"][1] == "AI漫剧"
    assert settings.DRAMA_RISK_WARN is True


# ---------------------------------------------------------------------------
# 不阻断：指标离谱也照常进 video
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_video_not_blocked_by_risk(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.db.models import DramaEpisode, DramaGenerationTask, DramaProject, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import pipeline as pipeline_mod
    from backend.app.services.drama import risk as risk_mod

    db_session.add(DramaProject(id="d_nb", owner_user_id=1, title="p", budget_cny=8.0,
                                spent_cny=0.0, created_at=_now(), updated_at=_now()))
    db_session.add(DramaEpisode(id="ep_nb", drama_id="d_nb", idx=1, volume_id="v",
                                status="voiced", created_at=_now(), updated_at=_now()))
    for j in range(1, 5):
        db_session.add(DramaShot(drama_id="d_nb", episode_id="ep_nb", idx=j,
                                 scene_no="1", scene_asset_id=1, camera_move="static",
                                 scene_desc="一模一样", duration_sec=30))
    db_session.add(DramaGenerationTask(id="task_nb", owner_user_id=1, drama_id="d_nb",
                                       episode_id="ep_nb", stage="video", status="running",
                                       created_at=_now(), updated_at=_now()))
    await db_session.commit()

    calls: list[str] = []

    async def _fake_video(drama_id, owner, episode_id, *, progress_cb=None):
        calls.append(episode_id)
        return {"ready": 4, "failed": 0, "skipped": 0, "total": 4}

    async def _outrageous(drama_id, episode_id):
        raise AssertionError("不应阻断")

    monkeypatch.setattr(pipeline_mod.video_mod, "generate_episode_video", _fake_video)
    # 真实 risk 会跑；这里不 monkeypatch，验证它不抛错
    await pipeline_mod.run_stage("task_nb", "d_nb", "ep_nb", "video", 1)
    assert calls == ["ep_nb"]

    async with get_session_factory()() as s:
        ep = await s.get(DramaEpisode, "ep_nb")
        assert json.loads(ep.risk_warn_json or "{}").get("version") == risk_mod.RISK_VERSION


@pytest.mark.asyncio
async def test_risk_failure_does_not_block_video(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.db.models import DramaGenerationTask
    from backend.app.services.drama import pipeline as pipeline_mod

    await _seed_project(db_session, episodes=2)
    db_session.add(DramaGenerationTask(id="task_rf", owner_user_id=1, drama_id="d_risk",
                                       episode_id="ep_risk_1", stage="video",
                                       status="running", created_at=_now(),
                                       updated_at=_now()))
    await db_session.commit()

    async def _boom(*a, **k):
        raise RuntimeError("risk exploded")

    monkeypatch.setattr(pipeline_mod.risk_mod, "run_risk_check", _boom)
    called: list = []

    async def _fake_video(drama_id, owner, episode_id, *, progress_cb=None):
        called.append(episode_id)
        return {"ready": 1, "failed": 0, "skipped": 0, "total": 1}

    monkeypatch.setattr(pipeline_mod.video_mod, "generate_episode_video", _fake_video)
    await pipeline_mod.run_stage("task_rf", "d_risk", "ep_risk_1", "video", 1)
    assert called == ["ep_risk_1"]
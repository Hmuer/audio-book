"""W97：台词覆盖闸门（拼音比对 + 每镜出片后 ASR 校验 + compose 拒绝）。"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app.db.session import get_session_factory


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png() -> bytes:
    # 1x1 PNG（与 test_drama_video 一致的占位首帧）
    import base64
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )


# ---------------------------------------------------------------------------
# 纯函数：拼音覆盖率
# ---------------------------------------------------------------------------

def test_coverage_ratio_exact_and_homophone():
    from backend.app.services.drama.dialogue_check import coverage_ratio

    line = "根骨低劣，除名。下一个。"
    # ASR 实测同音误判：低劣→低裂、测灵根→侧铃根、玉符→御夫
    assert coverage_ratio(line, "根骨低裂除名下一个") == 1.0
    assert coverage_ratio("孩子，那枚玉符……来历不明。", "孩子那枚御夫来历不明") == 1.0


def test_coverage_ratio_single_midline_mismatch_is_not_penalized():
    """W109：句中一处 ASR 异读（唰地→刷得，de≠di）不该把整句从 0.98 砍到 0.63。"""
    from backend.app.services.drama.dialogue_check import coverage_ratio

    line = "冷柜霜面唰地退开，窗外云层被顶高了一截。"
    transcript = "冷贵双面刷得退开 窗外云层被顶高了一截"  # 柜/贵、霜/双 同音，地/得 异读
    assert coverage_ratio(line, transcript) >= 0.9

    # 整句没念仍然要判出来（不能因为改口径变成「什么都没说也给高分」）
    assert coverage_ratio(line, "借道行一次扣一门分数") < 0.3


def test_coverage_ratio_missing_line_is_low():
    from backend.app.services.drama.dialogue_check import coverage_ratio

    line = "老人家，您别拦我，我还能再争一句。"
    # 转写里只有别的台词、完全没这句
    assert coverage_ratio(line, "第七次了这回总该轮到我了吧") < 0.3


def test_line_texts_supports_dict_and_object():
    from backend.app.services.drama.dialogue_check import line_texts

    assert line_texts([{"text": "甲"}, {"text": " "}]) == ["甲"]

    class _L:
        text = "乙"

    assert line_texts([_L(), {"text": "丙"}]) == ["乙", "丙"]


def test_coverage_skips_when_no_lines_or_disabled(monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama import dialogue_check as dc

    res = dc.coverage("/nonexistent.mp4", [])
    assert res["checked"] is False and res["passed"] is True

    monkeypatch.setattr(settings, "DRAMA_DIALOGUE_VERIFY_ENABLED", False)
    res = dc.coverage("/nonexistent.mp4", [{"text": "甲"}])
    assert res["checked"] is False


def test_coverage_reports_errors_without_blocking(monkeypatch, tmp_path):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")

    def _boom(path):
        raise RuntimeError("model missing")

    monkeypatch.setattr(dc, "transcribe_segments", _boom)
    res = dc.coverage(video, [{"text": "甲"}])
    assert res["checked"] is False and res["passed"] is True
    assert "model missing" in res["check_error"]


def test_model_dir_missing_gives_clear_error(monkeypatch, tmp_path):
    from backend.app.core.config import settings
    from backend.app.services.drama import dialogue_check as dc

    monkeypatch.setattr(settings, "DRAMA_ASR_MODEL_DIR", str(tmp_path / "nope"))
    old = dc._MODEL
    dc._MODEL = None
    try:
        with pytest.raises(RuntimeError, match="模型目录不存在"):
            dc._load_model()
    finally:
        dc._MODEL = old


def test_coverage_scores_lines(monkeypatch, tmp_path):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(dc, "transcribe_segments", lambda p: [
        {"start_ms": 0, "end_ms": 2000, "text": "第七次了这回总该轮到我了吧"},
    ])
    res = dc.coverage(video, [
        {"text": "第七次了，这回总该轮到我了吧。"},
        {"text": "老人家，您别拦我，我还能再争一句。"},
    ])
    assert res["checked"] is True and res["passed"] is False
    assert res["avg"] < 0.7 and len(res["low_lines"]) == 1
    assert "老人家" in res["low_lines"][0]["text"]


# ---------------------------------------------------------------------------
# 两档护栏（W110）：<0.45 才重生成；0.45~0.7 只标 dialogue_warn 不花钱
# ---------------------------------------------------------------------------

def test_classify_two_tiers(monkeypatch):
    from backend.app.core.config import settings
    from backend.app.services.drama import dialogue_check as dc

    monkeypatch.setattr(settings, "DRAMA_DIALOGUE_MIN_COVERAGE", 0.7)
    monkeypatch.setattr(settings, "DRAMA_DIALOGUE_REGEN_COVERAGE", 0.45)

    assert dc.classify({"checked": True, "min": 0.30}) == "fail"
    assert dc.classify({"checked": True, "min": 0.44}) == "fail"
    assert dc.classify({"checked": True, "min": 0.45}) == "warn"
    assert dc.classify({"checked": True, "min": 0.63}) == "warn"
    assert dc.classify({"checked": True, "min": 0.70}) == "pass"
    assert dc.classify({"checked": False, "min": None}) == "skip"
    assert dc.classify(None) == "skip"


def test_quoted_text_only_is_scored():
    """叙事包装句只拿引号内文本算覆盖（W110）。"""
    from backend.app.services.drama.dialogue_check import coverage, spoken_text

    line = "冷柜里传来一句含糊的：‘有没有人……帮帮忙……’"
    assert spoken_text(line) == "有没有人……帮帮忙……"
    assert spoken_text("没有引号的一句台词。") == "没有引号的一句台词。"
    assert spoken_text("两段：‘甲’与‘乙’") == "甲乙"


def test_coverage_uses_quoted_part(monkeypatch, tmp_path):
    from backend.app.services.drama import dialogue_check as dc

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(dc, "transcribe_segments", lambda p: [
        {"start_ms": 0, "end_ms": 2000, "text": "有没有人帮帮忙"},
    ])
    res = dc.coverage(video, [{"text": "冷柜里传来一句含糊的：‘有没有人……帮帮忙……’"}])
    assert res["checked"] is True and res["min"] >= 0.9  # 引号外包装词不算


@pytest.mark.asyncio
async def test_warn_tier_does_not_regenerate(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    from backend.app.db.models import DramaShot
    from backend.app.core.config import settings
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlgw", "ep_dlgw", tmp_path, lines=["这句其实念了七成。"])
    monkeypatch.setattr(settings, "DRAMA_DIALOGUE_MIN_COVERAGE", 0.7)
    monkeypatch.setattr(settings, "DRAMA_DIALOGUE_REGEN_COVERAGE", 0.45)
    _coverage_seq(monkeypatch, [_fail(0.5)])
    prov = _Prov()
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    outcome = await video_mod._generate_one_shot(
        prov, shot, drama_id="d_dlgw", episode_id="ep_dlgw", owner_user_id=1,
        video_dir=video_dir, timeout=60, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={shot_id},
    )
    assert outcome == "dialogue_warn"
    assert len(prov.submits) == 1  # 没有重生成
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.video_status == "dialogue_warn"
        assert shot.error is None
        warns = json.loads(shot.preflight_warn_json or "[]")
        assert any(w["rule"] == "dialogue_coverage" for w in warns)


@pytest.mark.asyncio
async def test_low_tier_regenerates_and_recovers_to_warn(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlgr", "ep_dlgr", tmp_path, lines=["这句视频里基本没说。"])
    _coverage_seq(monkeypatch, [_fail(0.2), _fail(0.5)])  # 第一次 <0.45 → 重生成；重生成后 0.5
    prov = _Prov()
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    outcome = await video_mod._generate_one_shot(
        prov, shot, drama_id="d_dlgr", episode_id="ep_dlgr", owner_user_id=1,
        video_dir=video_dir, timeout=60, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={shot_id},
    )
    assert outcome == "dialogue_warn"
    assert len(prov.submits) == 2
    async with get_session_factory()() as s:
        assert (await s.get(DramaShot, shot_id)).video_status == "dialogue_warn"


@pytest.mark.asyncio
async def test_dialogue_warn_does_not_block_compose(
    _isolate_data_dir, db_session, tmp_path, monkeypatch,
):
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.db.session import get_session_factory
    from backend.app.services.drama import compose as cm
    from sqlalchemy import select

    img = tmp_path / "i.png"
    img.write_bytes(_png())
    db_session.add(DramaEpisode(id="ep_warn1", drama_id="d_warn1", idx=1, status="voiced",
                                created_at=_now(), updated_at=_now()))
    db_session.add(DramaShot(drama_id="d_warn1", episode_id="ep_warn1", idx=1,
                             scene_desc="x", duration_sec=5, lines_json="[]",
                             image_path=str(img)))
    await db_session.commit()
    async with get_session_factory()() as s2:
        shot = (await s2.execute(select(DramaShot))).scalars().one()
        shot.video_status = "dialogue_warn"
        await s2.commit()

    calls: list = []

    def _fake(args, cwd):
        calls.append(args)
        Path(cwd, args[-1]).write_bytes(b"X")

    monkeypatch.setattr(cm, "_run_ffmpeg", _fake)
    monkeypatch.setattr(cm, "archive_in_background", lambda *a, **k: None)
    out = await cm.compose_storyboard_mp4("d_warn1", "ep_warn1", "9:16", "storyboard")
    assert Path(out).is_file()


# ---------------------------------------------------------------------------
# video.py：不达标重生成 1 次；仍不达标标 dialogue_failed
# ---------------------------------------------------------------------------

@pytest.fixture
def patch_sleep(monkeypatch):
    """mock asyncio.sleep，并让单调时钟随 sleep 推进。"""
    from backend.app.services.drama import video as video_mod

    clock = {"t": 1000.0}

    async def _sleep(sec):
        clock["t"] += float(sec)

    monkeypatch.setattr(video_mod.asyncio, "sleep", _sleep)
    monkeypatch.setattr(video_mod.time, "monotonic", lambda: clock["t"])


async def _seed(drama_id: str, ep_id: str, tmp_path: Path, *, lines: list[str],
                video_status: str = "pending"):
    from backend.app.db.models import DramaEpisode, DramaProject, DramaShot

    img = tmp_path / "shot_1.png"
    img.write_bytes(_png())
    async with get_session_factory()() as s:
        s.add(DramaProject(id=drama_id, owner_user_id=1, title="p", budget_cny=8.0,
                           spent_cny=0.0, created_at=_now(), updated_at=_now()))
        s.add(DramaEpisode(id=ep_id, owner_user_id=1, drama_id=drama_id, idx=1,
                           title="第 1 集", status="voiced", video_status="pending",
                           created_at=_now(), updated_at=_now()))
        shot = DramaShot(owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=1,
                         scene_desc="沈砚端坐殿中", image_path=str(img),
                         image_status="ready", duration_sec=5, video_status=video_status,
                         asset_ids_json="[]",
                         lines_json=json.dumps([{"text": x} for x in lines],
                                               ensure_ascii=False))
        s.add(shot)
        await s.commit()
        return shot.id


class _Prov:
    def __init__(self):
        self.submits: list[dict] = []
        self.polls = 0

    async def submit(self, prompt, image_path=None, seconds=5, *, idem_key=None):
        self.submits.append({"prompt": prompt, "key": idem_key, "seconds": seconds})
        return f"vid_{len(self.submits)}"

    async def poll(self, task_id):
        return {"status": "ready", "url": f"https://x/{task_id}.mp4"}

    async def download(self, task_id, dest_dir, filename=None):
        path = Path(dest_dir) / filename
        path.write_bytes(b"MP4-" + task_id.encode())
        return str(path)


def _coverage_seq(monkeypatch, results):
    """按调用顺序返回预设覆盖率结果（每次出片后调用一次）。"""
    from backend.app.services.drama import dialogue_check as dc

    seq = list(results)

    def _fake(video_path, lines):
        return seq.pop(0)

    monkeypatch.setattr(dc, "coverage", _fake)


def _fail(min_score=0.2):
    return {"checked": True, "passed": False, "avg": min_score, "min": min_score,
            "low_lines": [{"text": "老人家，您别拦我", "cover": min_score}],
            "check_error": None}


def _pass():
    return {"checked": True, "passed": True, "avg": 1.0, "min": 1.0,
            "low_lines": [], "check_error": None}


@pytest.mark.asyncio
async def test_dialogue_fail_then_retry_passes(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlg1", "ep_dlg1", tmp_path, lines=["老人家，您别拦我，我还能再争一句。"])
    prov = _Prov()
    _coverage_seq(monkeypatch, [_fail(), _pass()])

    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    outcome = await video_mod._generate_one_shot(
        prov, shot, drama_id="d_dlg1", episode_id="ep_dlg1", owner_user_id=1,
        video_dir=video_dir, timeout=60, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={shot_id},
    )

    assert outcome == "ready"
    assert len(prov.submits) == 2
    assert "台词完整性修正" in prov.submits[1]["prompt"]
    assert "老人家，您别拦我" in prov.submits[1]["prompt"]
    assert prov.submits[0]["key"] != prov.submits[1]["key"]  # 换键，避免网关返回旧任务
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.video_status == "ready"
        warns = json.loads(shot.preflight_warn_json or "[]")
        assert any(w["rule"] == "dialogue_coverage" for w in warns)


@pytest.mark.asyncio
async def test_dialogue_fail_twice_marks_dialogue_failed(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep, caplog,
):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlg2", "ep_dlg2", tmp_path, lines=["老人家，您别拦我，我还能再争一句。"])
    prov = _Prov()
    _coverage_seq(monkeypatch, [_fail(), _fail(0.15)])

    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    with caplog.at_level("WARNING", logger="backend.app.services.drama.video"):
        outcome = await video_mod._generate_one_shot(
            prov, shot, drama_id="d_dlg2", episode_id="ep_dlg2", owner_user_id=1,
            video_dir=video_dir, timeout=60, prev_shot=None, assets={},
            episode_idx=1, episode_shot_ids={shot_id},
        )

    assert outcome == "dialogue_failed"
    assert len(prov.submits) == 2
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.video_status == "dialogue_failed"
        assert "台词覆盖不足" in (shot.error or "")
        assert "老人家" in (shot.error or "")
        warns = json.loads(shot.preflight_warn_json or "[]")
        assert any(w["rule"] == "dialogue_coverage" for w in warns)
    assert any("台词校验最终未通过" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_manual_retry_after_dialogue_failed_uses_new_key(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    """dialogue_failed 镜重跑必须换幂等键，否则网关返回旧任务、等于没重跑。"""
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlg5", "ep_dlg5", tmp_path,
                          lines=["老人家，您别拦我。"], video_status="dialogue_failed")
    _coverage_seq(monkeypatch, [_pass(), _pass()])
    prov = _Prov()
    video_dir = tmp_path / "video"
    video_dir.mkdir()

    keys: list[str] = []
    for _ in range(2):
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, shot_id)
        await video_mod._generate_one_shot(
            prov, shot, drama_id="d_dlg5", episode_id="ep_dlg5", owner_user_id=1,
            video_dir=video_dir, timeout=60, prev_shot=None, assets={},
            episode_idx=1, episode_shot_ids={shot_id},
        )
        keys.append(prov.submits[-1]["key"])
        async with get_session_factory()() as s:
            shot = await s.get(DramaShot, shot_id)
            shot.video_status = "dialogue_failed"
            await s.commit()

    assert len(keys) == 2 and keys[0] != keys[1]


@pytest.mark.asyncio
async def test_no_lines_skips_asr(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import dialogue_check as dc
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlg3", "ep_dlg3", tmp_path, lines=[])
    called: list = []
    monkeypatch.setattr(dc, "coverage", lambda *a, **k: called.append(a) or _pass())
    prov = _Prov()
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    outcome = await video_mod._generate_one_shot(
        prov, shot, drama_id="d_dlg3", episode_id="ep_dlg3", owner_user_id=1,
        video_dir=video_dir, timeout=60, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={shot_id},
    )
    assert outcome == "ready" and len(prov.submits) == 1
    assert called == []  # 无台词镜不触发 ASR，省 CPU


@pytest.mark.asyncio
async def test_asr_error_only_warns(
    _isolate_data_dir, db_session, tmp_path, monkeypatch, patch_sleep,
):
    from backend.app.db.models import DramaShot
    from backend.app.services.drama import dialogue_check as dc
    from backend.app.services.drama import video as video_mod

    shot_id = await _seed("d_dlg4", "ep_dlg4", tmp_path, lines=["甲说了一句话。"])
    monkeypatch.setattr(dc, "coverage", lambda *a, **k: {
        "checked": False, "passed": True, "avg": None, "min": None,
        "low_lines": [], "check_error": "RuntimeError: model missing",
    })
    prov = _Prov()
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
    outcome = await video_mod._generate_one_shot(
        prov, shot, drama_id="d_dlg4", episode_id="ep_dlg4", owner_user_id=1,
        video_dir=video_dir, timeout=60, prev_shot=None, assets={},
        episode_idx=1, episode_shot_ids={shot_id},
    )
    assert outcome == "ready" and len(prov.submits) == 1  # 转写异常不阻塞、不重生成
    async with get_session_factory()() as s:
        shot = await s.get(DramaShot, shot_id)
        assert shot.video_status == "ready"
        warns = json.loads(shot.preflight_warn_json or "[]")
        assert any(w["rule"] == "dialogue_check_error" and "model missing" in w["msg"]
                   for w in warns)


# ---------------------------------------------------------------------------
# compose：存在 dialogue_failed 时拒绝合成
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_compose_refuses_when_dialogue_failed(_isolate_data_dir, db_session, tmp_path):
    from backend.app.db.models import DramaEpisode, DramaShot
    from backend.app.services.drama import compose as compose_mod

    img = tmp_path / "i.png"
    img.write_bytes(_png())
    async with get_session_factory()() as s:
        s.add(DramaEpisode(id="ep_dlgc", drama_id="d_dlgc", idx=1, status="voiced",
                           created_at=_now(), updated_at=_now()))
        s.add(DramaShot(drama_id="d_dlgc", episode_id="ep_dlgc", idx=3,
                        scene_desc="x", duration_sec=5, lines_json="[]",
                        image_path=str(img), video_status="dialogue_failed",
                        error="台词覆盖不足（最低 0.20 / 阈值 0.70）：「老人家，您别拦我」覆盖 0.20"))
        await s.commit()

    with pytest.raises(RuntimeError) as ei:
        await compose_mod.compose_video_mp4("d_dlgc", "ep_dlgc", "9:16")
    msg = str(ei.value)
    assert "台词覆盖校验未通过，拒绝合成" in msg
    assert "镜3" in msg and "老人家" in msg
    # 图文版是 video_status != ready 时的回退路径，也不能绕过闸门
    with pytest.raises(RuntimeError, match="拒绝合成"):
        await compose_mod.compose_storyboard_mp4("d_dlgc", "ep_dlgc", "9:16", "storyboard")


# ---------------------------------------------------------------------------
# 设置项登记
# ---------------------------------------------------------------------------

def test_dialogue_settings_registered():
    from backend.app.api.routes import _EDITABLE_SETTINGS
    from backend.app.core.config import settings

    for key, typ in (
        ("DRAMA_DIALOGUE_VERIFY_ENABLED", "bool"),
        ("DRAMA_ASR_MODEL_DIR", "str"),
        ("DRAMA_DIALOGUE_MIN_COVERAGE", "float"),
    ):
        assert _EDITABLE_SETTINGS[key][0] == typ
        assert _EDITABLE_SETTINGS[key][1] == "AI漫剧"
    assert settings.DRAMA_DIALOGUE_VERIFY_ENABLED is True
    assert settings.DRAMA_DIALOGUE_MIN_COVERAGE == 0.7
    assert settings.DRAMA_ASR_MODEL_DIR == "/root/asr-models"


# ---------------------------------------------------------------------------
# 真实 ASR（slow）：本机有模型 + 真实漫剧分镜视频时才跑
# ---------------------------------------------------------------------------

_REAL_VIDEO = Path(
    "/root/.novel-tts/data/drama/4f5ec60ba9df463085744507da82bb2d/video/shot_78.mp4"
)
_REAL_LINES = [
    "第七次了，这回总该轮到我了吧。",
    "沈师兄，我根骨是差了点，可我能吃苦。",
    "根骨低劣，除名。下一个。",
    "我七次了！七次！你们连个测灵根的机会都不给？",
    "老人家，您别拦我，我还能再争一句。",
    "孩子，那枚玉符……来历不明，别轻示于人。",
]


@pytest.mark.slow
def test_real_asr_coverage_on_episode_video(tmp_path):
    pytest.importorskip("faster_whisper")
    pytest.importorskip("pypinyin")
    from backend.app.core.config import settings
    from backend.app.services.drama import dialogue_check as dc

    model_dir = Path(settings.DRAMA_ASR_MODEL_DIR)
    if not _REAL_VIDEO.is_file() or not model_dir.is_dir():
        pytest.skip("本机缺少真实分镜视频或 ASR 模型")

    # 拷到临时目录再跑：coverage 会写同目录 *.asr.json，不能污染生产产物目录
    video = tmp_path / _REAL_VIDEO.name
    video.write_bytes(_REAL_VIDEO.read_bytes())
    res = asyncio.run(asyncio.to_thread(dc.coverage, video,
                                        [{"text": x} for x in _REAL_LINES]))
    assert res["checked"] is True, res
    assert res["min"] >= 0.7, res  # 实测 6 句同音误判仍全部 1.0

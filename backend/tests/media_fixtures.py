"""W304 测试夹具：真实可解码的极小 mp4 / 字幕 / 通过状态的 QA 报告。

下载闸门在 W304 起要求「本地模式看文件可解码」+「必须有当前报告且 pass」，
所以下载相关用例需要真实的 mp4 与报告，不能再用 b"FAKE-MP4" 占位。
"""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from backend.app.core.config import settings


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def make_tiny_mp4(path: Path, *, seconds: float = 0.6) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=12:d={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(path)],
        check=True, capture_output=True,
    )
    return path


def make_srt(path: Path) -> Path:
    path = Path(path)
    path.write_text("1\n00:00:00,000 --> 00:00:00,500\n测试字幕\n", encoding="utf-8")
    return path


def local_compose_paths(drama_id: str, episode_id: str, variant: str) -> tuple[Path, Path]:
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "compose"
    base.mkdir(parents=True, exist_ok=True)
    mp4 = base / f"ep{episode_id[:8]}_{variant}.mp4"
    srt = mp4.with_suffix(".srt")
    return mp4, srt


def write_local_compose(drama_id: str, episode_id: str, variant: str) -> tuple[Path, Path]:
    """写一份真实可解码的成片 + 字幕（本地模式）。"""
    mp4, srt = local_compose_paths(drama_id, episode_id, variant)
    if not mp4.is_file():
        make_tiny_mp4(mp4)
    make_srt(srt)
    return mp4, srt


def passing_report(episode_id: str, compose_key: str | None, *,
                   missing_items: list | None = None,
                   status: str = "pass") -> dict:
    """一份 pass 的 drama-qa/v1 报告（W304 新 overall 形状）。"""
    return {
        "schema_version": "drama-qa/v1",
        "report_id": f"qa_{episode_id[:8]}_pass",
        "episode_id": str(episode_id),
        "created_at": "2026-12-17T00:00:00Z",
        "compose_key": compose_key,
        "media_sha256": None,
        "comparable_ratio": None,
        "gates": [],
        "overall": {"status": status, "missing_items": list(missing_items or [])},
    }


async def attach_report(db_session, episode_id: str, report: dict, *, drama_id: str) -> str:
    """把报告挂到最近一条 compose 任务（不存在就建一条），返回 task_id。"""
    from sqlalchemy import select

    from backend.app.db.models import DramaGenerationTask

    task_id = f"drama_task_qa_{episode_id[:8]}"
    task = (await db_session.execute(
        select(DramaGenerationTask).where(
            DramaGenerationTask.episode_id == episode_id,
            DramaGenerationTask.stage == "compose",
        ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
    )).scalars().first()
    if task is None:
        task = DramaGenerationTask(
            id=task_id, drama_id=drama_id, episode_id=episode_id,
            stage="compose", status="success",
            progress_json=json.dumps({"qa_report": report}),
            created_at=_now(), updated_at=_now(),
        )
        db_session.add(task)
    else:
        progress = json.loads(task.progress_json or "{}")
        progress["qa_report"] = report
        task.progress_json = json.dumps(progress)
        task_id = task.id
    await db_session.commit()
    return task_id


async def seed_ready_episode(
    db_session, *, drama_id: str, ep_id: str, count: int = 2,
    images: bool = True, videos: bool = False, dialogue: bool = False,
) -> list[int]:
    """把一集补齐成「已生成剧本 + 分镜行（可含图/视频）」的最小可交付形态。"""
    import json
    from datetime import datetime, timezone

    from backend.app.db.models import DramaEpisode, DramaShot

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ep = await db_session.get(DramaEpisode, ep_id)
    assert ep is not None, f"episode {ep_id} 不存在"
    ep.script_json = json.dumps({"scenes": [{"scene_no": "1-1"}], "beats": ["起", "承"]})
    ep.scenes_json = json.dumps({
        "schema_version": "drama-scenes/v2",
        "scenes": [{"scene_no": "1-1", "content": "场景"}],
        "snapshot": {"expected_shots": count, "declared_shots": count,
                     "declared_by_scene": {"1-1": count}},
    }, ensure_ascii=False)
    base = Path(settings.DATA_DIR) / "drama" / drama_id
    from sqlalchemy import select

    from backend.app.db.models import DramaShot as _Shot

    existing = (await db_session.execute(
        select(_Shot).where(_Shot.episode_id == ep_id).order_by(_Shot.idx)
    )).scalars().all()
    by_idx = {int(x.idx): x for x in existing}
    shot_ids: list[int] = []
    for i in range(1, count + 1):
        kwargs = {}
        if images:
            img = base / "shots" / f"shot_{i}.png"
            img.parent.mkdir(parents=True, exist_ok=True)
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x")
            kwargs.update(image_path=str(img), image_status="ready")
        if videos:
            vid = make_tiny_mp4(base / "video" / f"shot_{i}.mp4")
            kwargs.update(video_path=str(vid), video_status="ready")
        lines = json.dumps([{"text": "台词", "speaker_asset_id": 0}]
                           if dialogue else [])
        shot = by_idx.get(i)
        if shot is not None:  # 已存在就补齐（不新增行，避开 (episode_id, idx) 唯一索引）
            shot.scene_desc = f"镜{i}"
            shot.duration_sec = 5
            shot.lines_json = lines
            for k, v in kwargs.items():
                setattr(shot, k, v)
            shot_ids.append(int(shot.id))
            continue
        shot = DramaShot(
            owner_user_id=1, drama_id=drama_id, episode_id=ep_id, idx=i,
            scene_no="1-1", scene_desc=f"镜{i}", duration_sec=5,
            asset_ids_json="[]", lines_json=lines, **kwargs,
        )
        db_session.add(shot)
        await db_session.flush()
        shot_ids.append(int(shot.id))
    await db_session.commit()
    return shot_ids

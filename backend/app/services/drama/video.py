"""视频阶段编排：BaseVideoProvider submit/poll/cancel（§8.6）。无激活模型返回 pending_model。"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaEpisode, DramaShot
from ...db.session import get_session_factory

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SECONDS = 12


async def generate_episode_video(
    drama_id: str, owner_user_id: int | None, episode_id: str,
) -> dict:
    """逐镜提交视频模型 + 轮询；失败镜标 failed 可跳过。无激活模型返回 pending_model。"""
    from ...ai.factory import get_video

    provider = get_video()
    if provider is None:
        # 未配置视频模型不是失败：video_status 保持 pending_model
        async with get_session_factory()() as s:
            episode = await s.get(DramaEpisode, episode_id)
            if episode is not None:
                episode.video_status = "pending_model"
                await s.commit()
        return {"status": "pending_model"}

    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()

    timeout = max(1, int(settings.DRAMA_VIDEO_TIMEOUT_SECONDS))
    for shot in shots:
        if shot.video_status == "ready":
            continue
        if not shot.image_path:
            shot.video_status = "skipped"
            continue
        try:
            prompt = f"首帧图生视频：{shot.scene_desc or ''} 运镜：{shot.camera_move or 'static'} 时长 {shot.duration_sec}s"
            task_id = await provider.submit(
                prompt, image_path=shot.image_path, seconds=int(shot.duration_sec or 5),
            )
            await _set_video_status(shot.id, "submitted", task_id=task_id)
            result = await _poll_until_done(provider, task_id, timeout)
            if result.get("status") == "ready" and result.get("url"):
                await _set_video_status(shot.id, "ready", url=result.get("url"))
            else:
                await _set_video_status(shot.id, "failed", error=result.get("error"))
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 单镜视频失败 shot=%s: %s: %s", shot.id, type(e).__name__, e)
            await _set_video_status(shot.id, "failed", error=f"{type(e).__name__}: {e}")

    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        ready = sum(1 for x in latest if x.video_status == "ready")
        skipped = sum(1 for x in latest if x.video_status in ("skipped", "failed"))
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            if ready == len(latest) and latest:
                episode.video_status = "ready"
                episode.status = "video_ready"
            elif ready > 0:
                episode.video_status = "partial"
            elif skipped == len(latest) and latest:
                episode.video_status = "skipped"
        await s.commit()
    return {"ready": ready, "total": len(latest)}


async def _poll_until_done(provider, task_id: str, timeout: int) -> dict:
    waited = 0.0
    while waited < timeout:
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        waited += _POLL_INTERVAL_SECONDS
        result = await provider.poll(task_id)
        if result.get("status") in ("ready", "failed", "cancelled"):
            return result
    return {"status": "failed", "error": f"视频轮询超时（{timeout}s）"}


async def _set_video_status(shot_id: int, status: str, *, task_id: str | None = None, url: str | None = None, error: str | None = None) -> None:
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        shot.video_status = status
        if task_id is not None:
            shot.video_task_id = task_id
        if url is not None:
            shot.video_path = url
        if error is not None:
            shot.error = (error or "")[:500]
        await s.commit()

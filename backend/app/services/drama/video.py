"""视频阶段编排：BaseVideoProvider submit/poll/download（§8.6）。无激活模型返回 pending_model。

出片是分钟级慢任务（实测 Seedance 2.5 Flash 约 40–60 秒/5 秒镜头，MAGI-2 约 3.5 分钟）：
轮询从 `DRAMA_VIDEO_POLL_INTERVAL_SEC`（默认 10s）起指数退避、封顶 30 秒；
单镜上限 `DRAMA_VIDEO_TIMEOUT_SECONDS`（默认 35 分钟）；提交失败用同一个
Idempotency-Key 重试，不会重复建任务。产物取回后落 drama 产物目录。
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaEpisode, DramaShot
from ...db.session import get_session_factory
from .usage import check_budget, estimate_cost, record_usage

logger = logging.getLogger(__name__)

_POLL_MAX_SECONDS = 30.0  # 实测 Seedance 40–60s 出片，30 秒封顶足够
_DEFAULT_TIMEOUT_SECONDS = 35 * 60


def _poll_start_seconds() -> float:
    return max(5.0, float(settings.DRAMA_VIDEO_POLL_INTERVAL_SEC or 10))


def _timeout_seconds() -> int:
    return max(60, int(settings.DRAMA_VIDEO_TIMEOUT_SECONDS or _DEFAULT_TIMEOUT_SECONDS))


def build_video_prompt(shot: DramaShot) -> str:
    """图生视频提示词：首帧 + 画面描述 + 运镜 + 情绪（首帧图由 provider 以 data URL 传入）。"""
    lines = [f"以给定首帧图为起点做图生视频。画面：{shot.scene_desc or ''}"]
    if shot.camera_move and shot.camera_move != "static":
        lines.append(f"运镜：{shot.camera_move}")
    if shot.emotion:
        lines.append(f"情绪基调：{shot.emotion}")
    lines.append(f"时长 {int(shot.duration_sec or 5)} 秒，动作连贯、人物外观与首帧保持一致。")
    return "。".join(x for x in lines if x.strip())


async def _generate_one_shot(
    provider, shot, *, drama_id: str, episode_id: str, owner_user_id: int | None,
    video_dir: Path, timeout: int,
) -> str:
    """单镜出片（提交 → 轮询 → 取回）；返回 ready / failed / skipped。"""
    if not shot.image_path:
        await _set_video_status(shot.id, "skipped")
        return "skipped"
    idem_key = _shot_idempotency_key(drama_id, episode_id, shot)
    try:
        prompt = build_video_prompt(shot)
        await _set_video_status(shot.id, "pending", error=None)
        task_id = await provider.submit(
            prompt, image_path=shot.image_path,
            seconds=int(shot.duration_sec or 5), idem_key=idem_key,
        )
        await _set_video_status(shot.id, "submitted", task_id=task_id, prompt=prompt)
        result = await _poll_until_done(provider, task_id, timeout)
        if result.get("status") == "ready":
            # 优先取回 MP4 落本地；取回失败则保留网关返回的远端 URL
            local = await _fetch_video(provider, task_id, video_dir, shot)
            await _record_video_cost(drama_id, episode_id, owner_user_id, shot)
            await _set_video_status(
                shot.id, "ready", url=local or result.get("url") or "", error=None,
            )
            return "ready"
        await _set_video_status(shot.id, "failed", error=result.get("error"))
        return "failed"
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 单镜视频失败 shot=%s: %s: %s", shot.id, type(e).__name__, e)
        await _set_video_status(shot.id, "failed", error=f"{type(e).__name__}: {e}")
        return "failed"


async def _reconcile_episode_video(episode_id: str) -> dict:
    """按本集所有镜头状态收敛 episode.video_status / status。"""
    factory = get_session_factory()
    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        ready_now = sum(1 for x in latest if x.video_status == "ready")
        skipped_now = sum(1 for x in latest if x.video_status in ("skipped", "failed"))
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            if ready_now == len(latest) and latest:
                episode.video_status = "ready"
                episode.status = "video_ready"
            elif ready_now > 0:
                episode.video_status = "partial"
            elif skipped_now == len(latest) and latest:
                episode.video_status = "skipped"
            await s.commit()
    return {"ready": ready_now, "skipped": skipped_now, "total": len(latest)}


async def generate_episode_video(
    drama_id: str, owner_user_id: int | None, episode_id: str,
) -> dict:
    """逐镜提交视频模型 + 轮询 + 取回；失败镜标 failed 可跳过。无激活模型返回 pending_model。"""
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
        await check_budget(s, drama_id)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()

    timeout = _timeout_seconds()
    video_dir = Path(settings.DATA_DIR) / "drama" / drama_id / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    failed = skipped = 0
    for shot in shots:
        if shot.video_status == "ready" and shot.video_path and Path(shot.video_path).is_file():
            continue
        outcome = await _generate_one_shot(
            provider, shot, drama_id=drama_id, episode_id=episode_id,
            owner_user_id=owner_user_id, video_dir=video_dir, timeout=timeout,
        )
        if outcome == "failed":
            failed += 1
        elif outcome == "skipped":
            skipped += 1

    summary = await _reconcile_episode_video(episode_id)
    return {"ready": summary["ready"], "failed": failed, "skipped": skipped,
            "total": summary["total"]}


async def generate_shot_video(
    drama_id: str, owner_user_id: int | None, shot_id: int,
) -> dict:
    """单镜补跑（页面「重新生成视频」）：只跑这一镜，再收敛本集状态。"""
    from ...ai.factory import get_video

    provider = get_video()
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return {"status": "missing"}
        episode_id = shot.episode_id
    if provider is None:
        await _set_video_status(shot_id, "pending_model")
        return {"status": "pending_model"}

    video_dir = Path(settings.DATA_DIR) / "drama" / drama_id / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    try:
        async with factory() as s:
            await check_budget(s, drama_id)
        outcome = await _generate_one_shot(
            provider, shot, drama_id=drama_id, episode_id=episode_id,
            owner_user_id=owner_user_id, video_dir=video_dir,
            timeout=_timeout_seconds(),
        )
    except Exception as e:  # noqa: BLE001  预算熔断等前置失败也要落到镜头状态
        logger.warning("[drama] 单镜补跑前置失败 shot=%s: %s: %s", shot_id, type(e).__name__, e)
        await _set_video_status(shot_id, "failed", error=f"{type(e).__name__}: {e}")
        outcome = "failed"
    summary = await _reconcile_episode_video(episode_id)
    return {"shot": outcome, **summary}


def _shot_idempotency_key(drama_id: str, episode_id: str, shot: DramaShot) -> str:
    """同 (drama, episode, shot, 首帧路径, 时长) 的重试共用一个幂等键。"""
    from ...ai.providers.magpie_video import idempotency_key

    return idempotency_key(drama_id, episode_id, shot.id, shot.image_path,
                           int(shot.duration_sec or 5))


async def _poll_until_done(provider, task_id: str, timeout: int) -> dict:
    """指数退避轮询：起始 DRAMA_VIDEO_POLL_INTERVAL_SEC（默认 10s），封顶 30s；超时按失败处理。"""
    deadline = time.monotonic() + timeout
    interval = _poll_start_seconds()
    result: dict = {"status": "pending"}
    while time.monotonic() < deadline:
        await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        try:
            result = await provider.poll(task_id)
        except Exception as e:  # noqa: BLE001
            # 单次轮询失败不致命：继续退避重试，直到终态或超时
            logger.info("[drama] 视频轮询暂时失败 task=%s: %s: %s",
                        task_id, type(e).__name__, e)
            result = {"status": "rendering"}
        if result.get("status") in ("ready", "failed"):
            return result
        interval = min(_POLL_MAX_SECONDS, interval * 2)
    return {"status": "failed", "error": f"视频轮询超时（>{timeout}s）"}


async def _fetch_video(provider, task_id: str, video_dir: Path, shot: DramaShot) -> str:
    """取回 MP4 落本地；provider 不支持 download 或取回失败时返回空串（调用方回退远端 URL）。"""
    downloader = getattr(provider, "download", None)
    if callable(downloader):
        try:
            return await downloader(task_id, str(video_dir), filename=f"shot_{shot.id}.mp4")
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 视频取回失败，保留远端链接 shot=%s: %s", shot.id, e)
    return ""


async def _record_video_cost(drama_id: str, episode_id: str, owner_user_id: int | None,
                             shot: DramaShot) -> None:
    """视频成本：按 DRAMA_MODEL_PRICES.video_per_sec 计；当前通道无限畅用时单价为 0（estimated）。"""
    seconds = int(shot.duration_sec or 5)
    cost = estimate_cost("video", chars=seconds, calls=1)
    async with get_session_factory()() as s:
        await record_usage(
            s, drama_id=drama_id, episode_id=episode_id, stage="video",
            model=(settings.DRAMA_VIDEO_MODEL or "video"), kind="video",
            calls=1, chars=seconds, cost_cny=cost, owner_user_id=owner_user_id,
        )
        await s.commit()


async def _set_video_status(shot_id: int, status: str, *, task_id: str | None = None,
                            url: str | None = None, prompt: str | None = None,
                            error: str | None = None) -> None:
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        shot.video_status = status
        if task_id is not None:
            shot.video_task_id = task_id
        if url:
            shot.video_path = url
        if prompt is not None:
            shot.video_prompt = prompt
        if error is not None:
            shot.error = error[:500] if error else None
        await s.commit()

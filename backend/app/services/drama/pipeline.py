"""阶段状态机：stage 分派 → 业务模块执行 → 集/任务状态推进 + 预算熔断（§8.5/§14.1）。"""
from __future__ import annotations

import json
import logging

from sqlalchemy import select

from ...ai.factory import get_llm
from ...db.models import DramaEpisode, DramaGenerationTask, DramaProject
from ...db.session import get_session_factory
from . import assets as assets_mod
from . import compose as compose_mod
from . import script as script_mod
from . import shots as shots_mod
from . import tts as tts_mod
from . import video as video_mod
from .usage import check_budget

logger = logging.getLogger(__name__)

STAGES = ("script", "assets", "shots", "tts", "video", "compose")


async def _progress(task_id: str, stage: str, payload: dict) -> None:
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is not None:
            task.stage = stage
            task.progress_json = json.dumps(payload, ensure_ascii=False)
            await s.commit()


async def run_stage(
    task_id: str, drama_id: str, episode_id: str, stage: str, owner_user_id: int | None,
) -> None:
    """执行一个阶段（由 drama.queue 的 claim → 执行 调用）。失败抛异常，queue 置 failed。"""
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        episode = await s.get(DramaEpisode, episode_id)
        if project is None or episode is None:
            raise RuntimeError("项目或集不存在")
        await check_budget(s, drama_id)
        project_aspect = project.aspect_ratio or "9:16"
        narrator_voice_id = project.narrator_voice_id

    if stage == "script":
        await _progress(task_id, stage, {"step": "llm"})
        llm = get_llm()
        result = await script_mod.generate_script(llm, project, episode.idx, episode.prev_summary or "")
        await script_mod.persist_script(drama_id, owner_user_id, episode_id, result)
        await _progress(task_id, stage, {"done": len(result.shots)})

    elif stage == "assets":
        await _progress(task_id, stage, {"step": "llm"})
        llm = get_llm()
        factory = get_session_factory()
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            synopsis = ep.synopsis if ep else ""
        shots_brief = await _shots_brief(episode_id)
        result = await assets_mod.generate_assets(llm, project, synopsis, shots_brief)
        n = await assets_mod.persist_assets(drama_id, owner_user_id, project, result)
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            if ep is not None:
                ep.status = "assets_ready"
                await s.commit()
        await _progress(task_id, stage, {"done": n})

    elif stage == "shots":
        await _progress(task_id, stage, {"step": "images"})
        res = await shots_mod.generate_episode_shots(drama_id, owner_user_id, episode_id, project)
        await _progress(task_id, stage, res)

    elif stage == "tts":
        await _progress(task_id, stage, {"step": "tts"})
        res = await tts_mod.generate_episode_tts(drama_id, owner_user_id, episode_id, narrator_voice_id)
        await _progress(task_id, stage, res)

    elif stage == "video":
        await _progress(task_id, stage, {"step": "video"})
        res = await video_mod.generate_episode_video(drama_id, owner_user_id, episode_id)
        await _progress(task_id, stage, res)

    elif stage == "compose":
        await _progress(task_id, stage, {"step": "ffmpeg"})
        factory = get_session_factory()
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            variant = "full" if (ep.video_status == "ready" if ep else False) else "storyboard"
        out = await compose_mod.compose_storyboard_mp4(drama_id, episode_id, project_aspect, variant)
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            if ep is not None:
                ep.status = "composed"
                await s.commit()
        await _progress(task_id, stage, {"output": out})

    else:
        raise RuntimeError(f"未知阶段：{stage}")


async def _shots_brief(episode_id: str) -> str:
    from ...db.models import DramaShot

    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
    parts = []
    for shot in shots[:24]:
        parts.append(f"镜{shot.idx}: {shot.scene_desc or ''} 台词:{_lines_text(shot)}")
    return "\n".join(parts)[:4000]


def _lines_text(shot) -> str:
    try:
        lines = json.loads(shot.lines_json or "[]")
    except (TypeError, ValueError):
        return ""
    return " / ".join(str(l.get("text") or "") for l in lines if l.get("text"))[:200]

"""阶段状态机：stage 分派 → 业务模块执行 → 集/任务状态推进 + 预算熔断（§8.5/§14.1）。

阶段顺序（W66 起）：outline（项目级）→ volumes（项目级，卷纲）→ episode_outline
（项目级，按卷批量集纲）→ script（每集，读上下文包）→ assets → shots → tts →
video → compose。
"""
from __future__ import annotations

import json
import logging

from ...ai.factory import get_llm
from ...core.config import settings
from ...db.models import DramaEpisode, DramaGenerationTask, DramaProject
from ...db.session import get_session_factory
from . import assets as assets_mod
from . import compose as compose_mod
from . import facts as facts_mod
from . import outline as outline_mod
from . import script as script_mod
from . import volumes as volumes_mod
from . import risk as risk_mod
from . import shots as shots_mod
from . import tts as tts_mod
from . import video as video_mod
from .usage import check_budget

logger = logging.getLogger(__name__)

STAGES = (
    "outline", "volumes", "episode_outline", "script",
    "assets", "shots", "tts", "video", "compose",
)
# 项目级阶段：不需要 episode_id
PROJECT_STAGES = ("outline", "volumes", "episode_outline")


async def _progress(task_id: str, stage: str, payload: dict) -> None:
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is not None:
            task.stage = stage
            task.progress_json = json.dumps(payload, ensure_ascii=False)
            await s.commit()


async def run_stage(
    task_id: str, drama_id: str, episode_id: str | None, stage: str,
    owner_user_id: int | None,
) -> None:
    """执行一个阶段（由 drama.queue 的 claim → 执行 调用）。失败抛异常，queue 置 failed。"""
    if stage not in STAGES:
        raise RuntimeError(f"未知阶段：{stage}")

    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        if project is None:
            raise RuntimeError("项目不存在")
        episode = await s.get(DramaEpisode, episode_id) if episode_id else None
        if stage not in PROJECT_STAGES and episode is None:
            raise RuntimeError("集不存在")
        await check_budget(s, drama_id)
        project_aspect = project.aspect_ratio or "9:16"
        narrator_voice_id = project.narrator_voice_id

    if stage == "outline":
        await _progress(task_id, stage, {"step": "llm"})
        llm = get_llm()
        result = await outline_mod.generate_outline(llm, project)
        counts = await outline_mod.persist_outline(
            drama_id, owner_user_id, project, result,
        )
        await _progress(task_id, stage, {"done": counts})

    elif stage == "volumes":
        await _progress(task_id, stage, {"step": "llm"})
        res = await volumes_mod.run_volumes_stage(drama_id, owner_user_id)
        await _progress(task_id, stage, res)

    elif stage == "episode_outline":
        await _progress(task_id, stage, {"step": "llm"})
        res = await volumes_mod.run_episode_outline_stage(drama_id, owner_user_id)
        await _progress(task_id, stage, res)

    elif stage == "script":
        await _progress(task_id, stage, {"step": "llm"})
        llm = get_llm()
        ctx = await script_mod.load_project_context(drama_id)
        ep_ctx = await script_mod.load_episode_context(drama_id, episode_id)
        hook = await script_mod.previous_hook(drama_id, int(episode.idx))
        result = await script_mod.generate_script(
            llm, project, int(episode.idx), episode.prev_summary or "",
            outline=ctx["outline"], characters=ctx["characters"],
            scenes=ctx["scenes"], props=ctx["props"], prev_hook=hook,
            context=ep_ctx, episode_id=episode_id, owner_user_id=owner_user_id,
        )
        await script_mod.persist_script(drama_id, owner_user_id, episode_id, result)
        # 事实抽取 / 集末状态 / 使用记录（失败只 warning，不影响剧本任务）
        fact_res = await facts_mod.update_episode_facts(
            llm, drama_id, episode_id, int(episode.idx), result,
            owner_user_id=owner_user_id,
        )
        # 滚动触发：当前卷完成率 ≥80% 或剩余 ≤5 集 → 预生成下一卷
        prefetch = await volumes_mod.maybe_prefetch_next_volume(drama_id, owner_user_id)
        await _progress(task_id, stage, {
            "done": len(result.shots), "facts": fact_res, "prefetch": prefetch,
        })

    elif stage == "assets":
        await _progress(task_id, stage, {"step": "images"})
        res = await assets_mod.generate_episode_assets(
            drama_id, owner_user_id, episode_id, project,
        )
        await _progress(task_id, stage, res)

    elif stage == "shots":
        await _progress(task_id, stage, {"step": "images"})
        res = await shots_mod.generate_episode_shots(drama_id, owner_user_id, episode_id, project)
        await _progress(task_id, stage, res)

    elif stage == "tts":
        await _progress(task_id, stage, {"step": "tts"})
        if not bool(getattr(settings, "DRAMA_TTS_ENABLED", False)):
            # 默认关：成片直接用视频自带对白，tts 阶段只做占位标记，不合成不报错
            res = await tts_mod.skip_episode_tts(drama_id, owner_user_id, episode_id)
        else:
            res = await tts_mod.generate_episode_tts(
                drama_id, owner_user_id, episode_id, narrator_voice_id,
            )
        await _progress(task_id, stage, res)

    elif stage == "video":
        # W107：script 之后、video 之前做结构重复评估（只告警，任何异常都不影响出片）
        try:
            await risk_mod.run_risk_check(drama_id, episode_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("[drama] 结构风险评估失败（跳过）ep=%s: %s: %s",
                           (episode_id or "")[:8], type(e).__name__, e)
        await _progress(task_id, stage, {"step": "video"})

        async def _video_progress(state: dict) -> None:
            # 每完成一镜更新一次：{"step":"video","done":n,"total":N,"ready":x,"failed":y}
            await _progress(task_id, stage, {"step": "video", **state})

        res = await video_mod.generate_episode_video(
            drama_id, owner_user_id, episode_id, progress_cb=_video_progress,
        )
        await _progress(task_id, stage, {"step": "video", **res})

    elif stage == "compose":
        await _progress(task_id, stage, {"step": "ffmpeg"})
        factory = get_session_factory()
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            variant = "full" if (ep.video_status == "ready" if ep else False) else "storyboard"
        # 完整版：分镜视频 + 配音 + 字幕；无视频仍走图文版（静帧）
        if variant == "full":
            out = await compose_mod.compose_video_mp4(
                drama_id, episode_id, project_aspect, variant,
            )
        else:
            out = await compose_mod.compose_storyboard_mp4(
                drama_id, episode_id, project_aspect, variant,
            )
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            if ep is not None:
                ep.status = "composed"
                await s.commit()
        await _progress(task_id, stage, {"output": out})

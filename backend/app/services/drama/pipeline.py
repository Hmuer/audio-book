"""阶段状态机：stage 分派 → 业务模块执行 → 集/任务状态推进 + 预算熔断（§8.5/§14.1）。

阶段顺序（W66 起）：outline（项目级）→ volumes（项目级，卷纲）→ episode_outline
（项目级，按卷批量集纲）→ script（每集，读上下文包）→ assets → shots → tts →
video → compose。
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from ...ai.factory import get_llm
from ...core.config import settings
from ...db.models import DramaEpisode, DramaGenerationTask, DramaProject
from ...db.session import get_session_factory
from . import assets as assets_mod
from . import compose as compose_mod
from . import facts as facts_mod
from . import outline as outline_mod
from . import postcheck
from . import proper_collision
from . import names as names_mod
from . import script as script_mod
from . import volumes as volumes_mod
from . import risk as risk_mod
from . import shots as shots_mod
from .freeze import ensure_project_writable
from . import tts as tts_mod
from . import video as video_mod
from .usage import check_budget

logger = logging.getLogger(__name__)


def _readable_failure(exc: Exception) -> str:
    """把异常压成一句可读原因（去掉 `RuntimeError: 剧本生成失败：` 这类重复前缀）。"""
    text = f"{type(exc).__name__}: {exc}"
    prefixes = ("RuntimeError: 剧本生成失败：", "RuntimeError: ", "剧本生成失败：",
                "PrecheckBlocked: ", "ValidationError: ")
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if text.startswith(prefix):
                text = text[len(prefix):]
                changed = True
                break
    return text.strip()[:1000] or "剧本生成失败（无详细信息）"


async def _mark_script_failed(episode_id: str | None, exc: Exception) -> None:
    """W368 P1-4：单集剧本失败 → `status=failed` + `error`（可读原因）并写日志。"""
    if not episode_id:
        return
    reason = _readable_failure(exc)
    factory = get_session_factory()
    try:
        async with factory() as s:
            episode = await s.get(DramaEpisode, episode_id)
            if episode is None:
                return
            episode.status = "failed"
            episode.error = reason
            await s.commit()
        logger.warning("[drama] 单集剧本失败：ep=%s 已标记 failed：%s",
                       episode_id[:8], reason[:200])
    except Exception as mark_err:  # noqa: BLE001 - 标记失败不能掩盖原始错误
        logger.warning("[drama] 标记单集剧本失败状态时出错 ep=%s: %s: %s",
                       episode_id[:8], type(mark_err).__name__, mark_err)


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


async def _progress_merge(task_id: str, stage: str, payload: dict) -> None:
    """合并式进度写入：保留 compose 期间写入的 `qa_report`（W174-B 契约 §3.3）。

    通用 `_progress` 是整体覆写，只能用在不承载 QA 报告的阶段；compose 的最终
    `output` 摘要必须走这里，否则会把 qa_report 覆盖掉。
    """
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is None:
            return
        try:
            progress = json.loads(task.progress_json or "{}")
        except (TypeError, ValueError):
            progress = {}
        if not isinstance(progress, dict):
            progress = {}
        progress.update(payload)
        task.stage = stage
        task.progress_json = json.dumps(progress, ensure_ascii=False)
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
        # W246：冻结守卫（阶段执行的唯一服务层入口；队列/脚本直调也拦）
        await ensure_project_writable(s, drama_id, f"阶段 {stage}")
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
        # W399：outline 入口幂等自愈起名（有 slots 且台账缺名时生成推荐名并采用）
        await _progress(task_id, stage, {"step": "names"})
        name_ctx = await names_mod.ensure_names_for_project(drama_id)
        await _progress(task_id, stage, {"step": "llm"})
        llm = get_llm()
        # W375：生成侧注入「库内已用名清单」禁止跨作品重名（零成本、只读）
        used_names: list[str] = []
        try:
            async with get_session_factory()() as s:
                used_names = await proper_collision.used_names_for_prompt(s, drama_id)
        except Exception as e:  # noqa: BLE001 - 清单读取失败不阻断大纲生成
            logger.warning("[drama] 已用名清单读取失败（跳过注入）: %s: %s",
                           type(e).__name__, e)
        result = await outline_mod.generate_outline(
            llm, project, used_names=used_names, name_ctx=name_ctx)
        counts = await outline_mod.persist_outline(
            drama_id, owner_user_id, project, result,
        )
        # W375：落库后立刻做一次本地专名查重（零成本，append-only 记录 + warning）
        try:
            async with get_session_factory()() as s:
                proj = await s.get(DramaProject, drama_id)
                if proj is not None:
                    await proper_collision.run_local_check(s, proj)
                await s.commit()
        except Exception as e:  # noqa: BLE001 - 本地查重失败不阻断
            logger.warning("[drama] 大纲后本地专名查重失败（跳过）: %s: %s",
                           type(e).__name__, e)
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
        try:
            llm = get_llm()
            ctx = await script_mod.load_project_context(drama_id)
            ep_ctx = await script_mod.load_episode_context(drama_id, episode_id)
            hook = await script_mod.previous_hook(drama_id, int(episode.idx))
            name_ctx = await names_mod.load_name_context_for_project(drama_id)
            result = await script_mod.generate_script(
                llm, project, int(episode.idx), episode.prev_summary or "",
                outline=ctx["outline"], characters=ctx["characters"],
                scenes=ctx["scenes"], props=ctx["props"], prev_hook=hook,
                context=ep_ctx, episode_id=episode_id, owner_user_id=owner_user_id,
                name_ctx=name_ctx,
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
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # W368 P1-4：单集剧本失败必须把集标 `failed` + 可读 `error`。
            # 此前只把任务置 failed、集停在 draft，用户看不到失败（W349/W367 都撞过）。
            # W352 的「失败集可重跑失败阶段」依赖这个状态：提交重跑会回落 draft 并清 error。
            await _mark_script_failed(episode_id, e)
            raise

    elif stage == "assets":
        # W375：出图前专名查重闸门（本地 + 检索）；blocked/unknown 在这里拦住，不花出图钱
        await proper_collision.ensure_proper_gate(drama_id, stage="assets")
        await _progress(task_id, stage, {"step": "images"})
        res = await assets_mod.generate_episode_assets(
            drama_id, owner_user_id, episode_id, project,
        )
        await _progress(task_id, stage, res)

    elif stage == "shots":
        # W375：出图前专名查重闸门（名称未变时复用 24h 内的结论，不重复发检索）
        await proper_collision.ensure_proper_gate(drama_id, stage="shots")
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
        # 契约 §3.4「当前新合成不得在报告写失败时标 composed」：合成产物照常保留
        # （已归档、可下载），但状态不推进；任务成功、进度里带 qa_report_missing
        # 供前端/运维定位，重跑 compose 只重跑 ffmpeg（不产生付费生成）。
        qa_state = await postcheck.qa_report_state(
            episode_id, compose_key=f"drama/{drama_id}/compose/{Path(out).name}", video=out,
        )
        async with factory() as s:
            ep = await s.get(DramaEpisode, episode_id)
            if ep is not None:
                if qa_state["ok"]:
                    ep.status = "composed"
                else:
                    ep.error = (f"qa_report_missing: {qa_state.get('reason') or 'unknown'}"
                                f"（合成产物已生成但质检报告未落库，未标记 composed）")[:500]
                await s.commit()
        await _progress_merge(task_id, stage, {
            "step": "ffmpeg", "output": out,
            "qa_report_missing": not qa_state["ok"],
            "qa_report_id": qa_state.get("report_id"),
            "qa_report_reason": qa_state.get("reason"),
        })

"""三层大纲（W66 阶段 1）：卷纲 + 卷索引、按卷批量集纲、滚动预生成。

- `volumes` 阶段（项目级）：一次规划一卷（卷纲），并顺带给出后续卷标题索引；
- `episode_outline` 阶段（项目级）：一次生成一整卷的逐集纲；
- 集纲失败标 `degraded` 并退回模板，不阻塞整卷；
- 滚动触发：当前卷脚本完成率 ≥80% 或剩余 ≤5 集时，预生成下一卷卷纲+集纲。
"""
from __future__ import annotations

import json
import logging

from sqlalchemy import func, select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaVolume
from ...db.session import get_session_factory
from .prompts import (
    EPISODE_OUTLINE_PROMPT,
    EPISODE_OUTLINE_SYSTEM,
    VOLUME_PROMPT,
    VOLUME_SYSTEM,
)
from .schemas import EpisodeOutlineBatch, VolumePlanResult
from .usage import estimate_cost, record_usage
from .util import jdump, jload

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (2.0, 6.0)
# 滚动触发阈值（用户已定）：完成率 ≥80% 或剩余 ≤5 集
TRIGGER_READY_RATIO = 0.8
TRIGGER_REMAINING = 5


def _volume_size() -> int:
    return max(1, int(settings.DRAMA_VOLUME_SIZE or 20))


def _outline_block(project: DramaProject) -> str:
    data = jload(project.outline_json, {}) or {}
    lines = [
        f"标题：{project.title or ''}",
        f"卖点：{project.logline or ''}",
        f"受众：{project.audience or ''}",
        f"题材：{project.genre_major or ''} / {project.genre_minor or ''}",
        f"主题：{project.theme or ''}",
        f"故事简介：{data.get('synopsis') or ''}",
        f"核心看点：{'；'.join(data.get('selling_points') or []) or '（未提供）'}",
        f"主角：{data.get('protagonist') or '（未提供）'}",
        f"主要阻力：{data.get('antagonist_force') or '（未提供）'}",
        f"题材与口味：{data.get('genre_taste') or ''}",
        f"总集数：{int(project.episodes_target or 1)}；单集时长：{int(project.duration_target_sec or 90)} 秒",
    ]
    return "\n".join(x for x in lines if x.strip())


def _volumes_block(volumes: list[DramaVolume]) -> str:
    planned = [v for v in volumes if (v.summary or "").strip()]
    if not planned:
        return "（尚无已生成卷纲；本卷是第 1 卷）"
    return "\n".join(
        f"- 第{v.seq}卷《{v.title or ''}》：{(v.summary or '')[:400]}"
        for v in sorted(planned, key=lambda x: int(x.seq))[-6:]
    )


async def _volume_context(drama_id: str) -> tuple[DramaProject | None, list[DramaVolume]]:
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        volumes = list((await s.execute(
            select(DramaVolume).where(DramaVolume.drama_id == drama_id).order_by(DramaVolume.seq)
        )).scalars().all())
    return project, volumes


def pick_volume_to_plan(volumes: list[DramaVolume]) -> DramaVolume | None:
    """最早「卷纲为空且前序卷纲都已完成」的卷；都规划完返回 None。"""
    ordered = sorted(volumes, key=lambda v: int(v.seq))
    for v in ordered:
        if not (v.summary or "").strip():
            return v
        # 前序都 planned 才轮到后面的卷
    return None


def pick_volume_to_outline(
    volumes: list[DramaVolume], episodes: list[DramaEpisode],
) -> DramaVolume | None:
    """最早「有集缺集纲且卷纲已生成」的卷；都完成返回 None。"""
    by_vol: dict[str, list[DramaEpisode]] = {}
    for ep in episodes:
        by_vol.setdefault(str(ep.volume_id or ""), []).append(ep)
    ordered = sorted(volumes, key=lambda v: int(v.seq))
    for v in ordered:
        eps = by_vol.get(v.id) or []
        if not eps:
            continue
        if not (v.summary or "").strip():
            # 前面的卷纲没生成 → 直接返回该卷，由调用方报清晰错误
            if any(not (e.outline_json or "").strip() for e in eps):
                return v
            continue
        if any(not (e.outline_json or "").strip() for e in eps):
            return v
    return None


async def generate_volume_plan(
    llm, project: DramaProject, seq: int, volumes: list[DramaVolume],
) -> VolumePlanResult:
    size = _volume_size()
    first_ep = (seq - 1) * size + 1
    total_eps = max(1, int(project.episodes_target or 1))
    last_ep = min(seq * size, total_eps)
    total_volumes = (total_eps + size - 1) // size
    prompt = VOLUME_PROMPT.format(
        seq=seq,
        outline_block=_outline_block(project),
        volumes_block=_volumes_block(volumes),
        first_ep=first_ep,
        last_ep=last_ep,
        count=max(1, last_ep - first_ep + 1),
        total_volumes=total_volumes,
        seq_next=seq + 1,
        index_n=5,
    )
    last: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            result = await llm.chat_structured(
                prompt, VolumePlanResult, system_prompt=VOLUME_SYSTEM,
                temperature=0.6, max_tokens=3000, max_retries=1,
            )
            if not (result.summary or "").strip():
                raise ValueError("卷纲为空")
            result.seq = int(seq)
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= len(_RETRY_DELAYS):
                break
            logger.warning("[drama] 卷纲生成失败（第 %d 次重试）: %s: %s",
                           attempt + 1, type(e).__name__, e)
            import asyncio
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"卷纲生成失败：{type(last).__name__}: {last}")


async def persist_volume_plan(
    drama_id: str, result: VolumePlanResult, prompt_chars: int = 0,
) -> dict:
    factory = get_session_factory()
    async with factory() as s:
        vol = (await s.execute(
            select(DramaVolume).where(
                DramaVolume.drama_id == drama_id, DramaVolume.seq == int(result.seq),
            )
        )).scalar_one_or_none()
        if vol is None:
            vol = DramaVolume(
                id=f"vol_{int(result.seq):04d}", drama_id=drama_id, seq=int(result.seq),
                title=result.title or f"第 {result.seq} 卷", summary=result.summary,
                status="ready",
            )
            s.add(vol)
        else:
            vol.title = result.title or vol.title or f"第 {result.seq} 卷"
            vol.summary = result.summary
            vol.status = "ready"
        # 卷索引：只补后续卷的标题，不写卷纲
        indexed = 0
        for item in result.index or []:
            seq = int(item.seq)
            if not (item.title or "").strip():
                continue
            row = (await s.execute(
                select(DramaVolume).where(
                    DramaVolume.drama_id == drama_id, DramaVolume.seq == seq,
                )
            )).scalar_one_or_none()
            if row is not None and not (row.title or "").strip():
                row.title = item.title.strip()
                indexed += 1
        if prompt_chars:
            cost = estimate_cost("llm", chars=prompt_chars)
            await record_usage(
                s, drama_id=drama_id, episode_id=None, stage="volumes", model="llm",
                kind="llm", calls=1, chars=prompt_chars, cost_cny=cost,
            )
        await s.commit()
    return {"seq": int(result.seq), "indexed": indexed}


async def _characters_block(drama_id: str) -> str:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
    return "、".join(a.name for a in rows) or "（无）"


async def _prev_volume_state(drama_id: str, seq: int) -> str:
    if seq <= 1:
        return "（无，本卷是首卷）"
    factory = get_session_factory()
    async with factory() as s:
        prev_vol = (await s.execute(
            select(DramaVolume).where(
                DramaVolume.drama_id == drama_id, DramaVolume.seq == seq - 1,
            )
        )).scalar_one_or_none()
        if prev_vol is None:
            return "（无）"
        last_ep = (await s.execute(
            select(DramaEpisode).where(
                DramaEpisode.drama_id == drama_id, DramaEpisode.volume_id == prev_vol.id,
            ).order_by(DramaEpisode.idx.desc()).limit(1)
        )).scalars().first()
    if last_ep is None:
        return "（无）"
    return (last_ep.continuity_state_json or "(上一卷末状态未记录)")[:2000]


async def generate_episode_outlines(
    llm, project: DramaProject, volume: DramaVolume, episodes: list[DramaEpisode],
) -> EpisodeOutlineBatch:
    size = _volume_size()
    first_ep = (int(volume.seq) - 1) * size + 1
    last_ep = first_ep + max(1, len(episodes)) - 1
    prompt = EPISODE_OUTLINE_PROMPT.format(
        seq=int(volume.seq),
        first_ep=first_ep,
        last_ep=last_ep,
        count=max(1, len(episodes)),
        outline_block=_outline_block(project),
        volume_summary=(volume.summary or "")[:2000],
        characters_block=await _characters_block(project.id),
        prev_state=await _prev_volume_state(project.id, int(volume.seq)),
    )
    last: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            result = await llm.chat_structured(
                prompt, EpisodeOutlineBatch, system_prompt=EPISODE_OUTLINE_SYSTEM,
                temperature=0.6, max_tokens=8000, max_retries=1,
            )
            result.volume_seq = int(volume.seq)
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= len(_RETRY_DELAYS):
                break
            logger.warning("[drama] 集纲生成失败（第 %d 次重试）卷=%s: %s: %s",
                           attempt + 1, volume.seq, type(e).__name__, e)
            import asyncio
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"集纲生成失败：{type(last).__name__}: {last}")


def _degraded_outline(ep: DramaEpisode, volume: DramaVolume) -> dict:
    """集纲失败/缺失的模板兜底（标记 degraded，下游照常写剧本）。"""
    return {
        "idx": int(ep.idx),
        "logline": f"第 {ep.idx} 集：{volume.title or ('第 %s 卷' % volume.seq)}推进",
        "conflict": "（集纲生成失败，按卷纲与上下文件模板推进）",
        "key_events": [],
        "closing_hook": "",
        "characters": [],
        "_degraded": True,
    }


async def persist_episode_outlines(
    drama_id: str, volume: DramaVolume, episodes: list[DramaEpisode],
    batch: EpisodeOutlineBatch | None, prompt_chars: int = 0,
) -> dict:
    """逐集落库：有有效集纲 → outline_ready；缺失/为空 → degraded 模板。"""
    items = {}
    for item in (batch.episodes if batch is not None else []):
        items[int(item.idx)] = item
    factory = get_session_factory()
    async with factory() as s:
        vol = (await s.execute(
            select(DramaVolume).where(DramaVolume.id == volume.id)
        )).scalar_one_or_none()
        ready = degraded = 0
        for ep_ref in episodes:
            ep = await s.get(DramaEpisode, ep_ref.id)
            if ep is None:
                continue
            item = items.get(int(ep.idx))
            if item is not None and (item.logline or "").strip():
                payload = {
                    "idx": int(ep.idx), "logline": item.logline,
                    "conflict": item.conflict, "key_events": list(item.key_events or []),
                    "closing_hook": item.closing_hook,
                    "characters": list(item.characters or []),
                    "_sources": "agent",
                }
                ep.logline = item.logline[:200]
                ep.outline_json = jdump(payload)
                ep.text_status = "outline_ready"
                ready += 1
            else:
                payload = _degraded_outline(ep, vol or volume)
                ep.logline = payload["logline"][:200]
                ep.outline_json = jdump(payload)
                ep.text_status = "degraded"
                degraded += 1
            ep.updated_at = ep.updated_at  # 触发 onupdate 语义由 commit 处理
        if vol is not None:
            vol.status = "ready"
        if prompt_chars:
            cost = estimate_cost("llm", chars=prompt_chars)
            await record_usage(
                s, drama_id=drama_id, episode_id=None, stage="episode_outline", model="llm",
                kind="llm", calls=1, chars=prompt_chars, cost_cny=cost,
            )
        await s.commit()
    if degraded:
        logger.warning("[drama] 集纲降级：卷=%s ready=%d degraded=%d", volume.seq, ready, degraded)
    return {"ready": ready, "degraded": degraded}


async def run_volumes_stage(drama_id: str, owner_user_id: int | None) -> dict:
    """volumes 阶段：规划最早未完成的卷。"""
    project, volumes = await _volume_context(drama_id)
    if project is None:
        raise RuntimeError("项目不存在")
    target = pick_volume_to_plan(volumes)
    if target is None:
        return {"skipped": True, "reason": "all_volumes_planned"}
    from ...ai.factory import get_llm
    llm = get_llm()
    prompt_chars = len(_outline_block(project)) + 800
    try:
        result = await generate_volume_plan(llm, project, int(target.seq), volumes)
    except Exception:
        async with get_session_factory()() as s:
            row = await s.get(DramaVolume, target.id)
            if row is not None:
                row.status = "failed"
                await s.commit()
        raise
    res = await persist_volume_plan(drama_id, result, prompt_chars=prompt_chars)
    # 卷纲完成后，若已触发滚动条件，补集纲任务
    await maybe_prefetch_next_volume(drama_id, owner_user_id)
    return {**res, "skipped": False}


async def run_episode_outline_stage(drama_id: str, owner_user_id: int | None) -> dict:
    """episode_outline 阶段：一次生成一整卷的逐集纲。"""
    project, volumes = await _volume_context(drama_id)
    if project is None:
        raise RuntimeError("项目不存在")
    factory = get_session_factory()
    async with factory() as s:
        episodes = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id).order_by(DramaEpisode.idx)
        )).scalars().all())
        if project.outline_json is None:
            raise RuntimeError("请先生成大纲与设定")
        target = pick_volume_to_outline(volumes, episodes)
        if target is None:
            return {"skipped": True, "reason": "all_episodes_outlined"}
        if not (target.summary or "").strip():
            raise RuntimeError(f"第 {target.seq} 卷卷纲尚未生成，请先执行 volumes 阶段")
        vol_eps = [e for e in episodes if e.volume_id == target.id]
        if not vol_eps:
            return {"skipped": True, "reason": "empty_volume"}
    from ...ai.factory import get_llm
    llm = get_llm()
    prompt_chars = 2000 + len(target.summary or "")
    batch: EpisodeOutlineBatch | None = None
    try:
        batch = await generate_episode_outlines(llm, project, target, vol_eps)
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 整卷集纲失败，全部降级处理 卷=%s: %s: %s",
                       target.seq, type(e).__name__, e)
        batch = None
    res = await persist_episode_outlines(
        drama_id, target, vol_eps, batch, prompt_chars=prompt_chars,
    )
    await maybe_prefetch_next_volume(drama_id, owner_user_id)
    return {**res, "volume_seq": int(target.seq), "skipped": False}


async def volume_progress(drama_id: str) -> list[dict]:
    """每卷进度（供滚动触发与 API 复用）。"""
    factory = get_session_factory()
    async with factory() as s:
        volumes = list((await s.execute(
            select(DramaVolume).where(DramaVolume.drama_id == drama_id).order_by(DramaVolume.seq)
        )).scalars().all())
        eps = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        )).scalars().all())
    by_vol: dict[str, list[DramaEpisode]] = {}
    for e in eps:
        by_vol.setdefault(str(e.volume_id or ""), []).append(e)
    out: list[dict] = []
    for v in volumes:
        rows = by_vol.get(v.id) or []
        total = len(rows)
        text_ready = sum(1 for e in rows if (e.text_status or "draft") in ("scripted", "confirmed"))
        # media_ready_count：真正「能出片」只算 composed（收紧口径）
        media_ready = sum(1 for e in rows if str(e.status or "") == "composed")
        # media_progress_count：视频就绪及以后（含 composed/exported），供进度条展示
        media_progress = sum(
            1 for e in rows
            if str(e.status or "draft") in ("video_ready", "composed", "exported")
        )
        out.append({
            "seq": int(v.seq), "title": v.title or f"第 {v.seq} 卷",
            "summary": v.summary or "", "status": v.status,
            "episode_count": total, "text_ready_count": text_ready,
            "media_ready_count": media_ready,
            "media_progress_count": media_progress,
        })
    return out


async def maybe_prefetch_next_volume(drama_id: str, owner_user_id: int | None) -> dict:
    """滚动触发：当前卷脚本完成率 ≥80% 或剩余 ≤5 集时，预生成下一卷卷纲+集纲。"""
    project, volumes = await _volume_context(drama_id)
    if project is None or not volumes:
        return {"triggered": False}
    factory = get_session_factory()
    async with factory() as s:
        eps = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        )).scalars().all())
    by_vol: dict[str, list[DramaEpisode]] = {}
    for e in eps:
        by_vol.setdefault(str(e.volume_id or ""), []).append(e)
    ordered = sorted(volumes, key=lambda v: int(v.seq))
    current = None
    for v in ordered:
        rows = by_vol.get(v.id) or []
        if not rows:
            continue
        ready = sum(1 for e in rows if (e.text_status or "draft") in ("scripted", "confirmed"))
        if ready < len(rows):
            current = v
            break
    if current is None:
        return {"triggered": False, "reason": "all_volumes_scripted"}
    rows = by_vol.get(current.id) or []
    ready = sum(1 for e in rows if (e.text_status or "draft") in ("scripted", "confirmed"))
    total = len(rows)
    completion = (ready / total) if total else 0.0
    remaining = total - ready
    if not (completion >= TRIGGER_READY_RATIO or remaining <= TRIGGER_REMAINING):
        return {"triggered": False, "completion": round(completion, 3), "remaining": remaining}
    if not bool(getattr(settings, "DRAMA_AUTO_PREFETCH", False)):
        # 安全闸门：自动预生成默认关闭，避免建满 1000 集后立刻烧 LLM 额度
        logger.info(
            "[drama] 达到预生成阈值，自动预生成已关闭"
            "（DRAMA_AUTO_PREFETCH=false）卷=%s completion=%.2f remaining=%d",
            current.seq, completion, remaining,
        )
        return {
            "triggered": False, "reason": "auto_prefetch_disabled",
            "completion": round(completion, 3), "remaining": remaining,
        }
    nxt = next((v for v in ordered if int(v.seq) == int(current.seq) + 1), None)
    if nxt is None:
        return {"triggered": False, "reason": "no_next_volume"}
    nxt_eps = by_vol.get(nxt.id) or []
    need_volume = not (nxt.summary or "").strip()
    need_outline = any(not (e.outline_json or "").strip() for e in nxt_eps)
    if not need_volume and not need_outline:
        return {"triggered": False, "reason": "next_volume_ready"}
    from . import queue as drama_queue
    submitted = []
    if need_volume:
        await drama_queue.submit(drama_id, None, "volumes", owner_user_id)
        submitted.append("volumes")
    if need_outline and not need_volume:
        # 卷纲已存在才提交集纲，保证队列顺序（volumes 完成后会再次触发）
        await drama_queue.submit(drama_id, None, "episode_outline", owner_user_id)
        submitted.append("episode_outline")
    logger.info("[drama] 滚动预生成 卷=%s→%s completion=%.2f remaining=%d submitted=%s",
                current.seq, nxt.seq, completion, remaining, submitted)
    return {"triggered": True, "submitted": submitted, "completion": round(completion, 3)}


async def count_volumes(drama_id: str) -> int:
    factory = get_session_factory()
    async with factory() as s:
        return int((await s.execute(
            select(func.count()).select_from(DramaVolume).where(DramaVolume.drama_id == drama_id)
        )).scalar_one())
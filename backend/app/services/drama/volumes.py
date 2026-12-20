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
from pydantic import BaseModel, Field

from .schemas import EpisodeOutlineBatch, VolumePlanResult
from .llm_budget import chat_structured_for_stage
from . import names as names_mod
from .usage import estimate_cost, record_usage
from .util import jdump, jload

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (2.0, 6.0)
# 滚动触发阈值（用户已定）：完成率 ≥80% 或剩余 ≤5 集
TRIGGER_READY_RATIO = 0.8
TRIGGER_REMAINING = 5


def _volume_size() -> int:
    return max(1, int(settings.DRAMA_VOLUME_SIZE or 20))


def _outline_block(project: DramaProject, name_ctx: dict | None = None) -> str:
    data = jload(project.outline_json, {}) or {}
    name_ctx = names_mod.resolve_name_ctx(project, name_ctx)
    fields = names_mod.render_project_fields(project, name_ctx)
    lines = [
        f"标题：{fields.get('title') or ''}",
        f"卖点：{fields.get('logline') or ''}",
        f"受众：{project.audience or ''}",
        f"题材：{project.genre_major or ''} / {project.genre_minor or ''}",
        f"主题：{fields.get('theme') or ''}",
        f"故事简介：{data.get('synopsis') or ''}",
        f"核心看点：{'；'.join(data.get('selling_points') or []) or '（未提供）'}",
        f"主角：{data.get('protagonist') or '（未提供）'}",
        f"主要阻力：{data.get('antagonist_force') or '（未提供）'}",
        f"题材与口味：{data.get('genre_taste') or ''}",
        f"总集数：{int(project.episodes_target or 1)}；单集时长：{int(project.duration_target_sec or 90)} 秒",
    ]
    mapping = names_mod.normalize_name_context(name_ctx).get("mapping") or {}
    return names_mod.sanitize_for_prompt(
        "\n".join(x for x in lines if x.strip()), mapping,
    )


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
    *, name_ctx: dict | None = None,
) -> VolumePlanResult:
    if name_ctx is None:
        name_ctx = await names_mod.load_name_context_for_project(str(project.id))
    size = _volume_size()
    first_ep = (seq - 1) * size + 1
    total_eps = max(1, int(project.episodes_target or 1))
    last_ep = min(seq * size, total_eps)
    total_volumes = (total_eps + size - 1) // size
    prompt = VOLUME_PROMPT.format(
        seq=seq,
        outline_block=_outline_block(project, name_ctx),
        available_names_block=names_mod.available_names_block(name_ctx),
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
            # W188：卷纲同样走统一预算（截断升档；3000 会被长思考吃光）
            result = await chat_structured_for_stage(
                stage="volume_outline", llm=llm, prompt=prompt,
                schema=VolumePlanResult, system_prompt=VOLUME_SYSTEM,
                temperature=0.6, max_retries=1, drama_id=project.id,
                owner_user_id=getattr(project, "owner_user_id", None),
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
        # W205：卷纲 AI 版本
        from .content_versions import record_ai_content
        await record_ai_content(
            s, drama_id=drama_id, target_type="volume_outline",
            target_id=await _volume_row_id(s, drama_id, int(result.seq)),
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


class EpisodeOutlineRaw(BaseModel):
    """集纲批的**宽松** schema（W201 P0）。

    先用它接住模型响应，再抢救成 `EpisodeOutlineBatch`：模型偶发把
    key_events/characters 输出成数字（0/1/2）、或把事件写成对象；直接按严格
    schema 校验会连挂 3 次、整任务硬失败。抢救失败才带字段级纠偏重试。
    """

    volume_seq: int = 1
    episodes: list[dict] = Field(default_factory=list)


def _as_event_text(item) -> str | None:
    """把「事件」项尽量还原成一句中文；数字无法还原（返回 None）。"""
    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, dict):
        for key in ("text", "event", "description", "beat", "name", "summary"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None
    return None


def _map_character(item, names: list[str], prev_chars: list[str],
                   *, one_based: bool) -> str | None:
    """角色项：字符串直接用；数字按索引映射到角色名单/上一集角色。"""
    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, int):
        idx = item - 1 if one_based else item
        if 0 <= idx < len(names):
            return names[idx]
        if 0 <= item < len(prev_chars):
            return prev_chars[item]
    return None


def _is_one_based(items: list, names_len: int) -> bool:
    """判断数字数组成员是 1-based 还是 0-based。

    出现 0 必是 0-based；只有「没有 0 且最大下标超出 0-based 范围」才判 1-based
    （否则 [1] 这种单元素数组会被误判，把「林晓」映射成「沈默」）。
    """
    nums = [x for x in items if isinstance(x, int)]
    if not nums:
        return False
    if 0 in nums:
        return False
    return min(nums) >= 1 and max(nums) >= names_len


def salvage_episode_outlines(
    raw: EpisodeOutlineRaw, *, character_names: list[str],
    prev_characters: list[str] | None = None,
) -> tuple[EpisodeOutlineBatch | None, dict]:
    """把集纲批的形状问题做**可逆**修复；返回 (结果, 留痕)。

    留痕 `schema_salvaged` 会写进任务进度与日志：key_events/characters 各自
    修复了多少项、有多少集无法修复。全部可修复才返回 batch；否则返回 None，
    由调用方带字段级纠偏重试（而不是直接判死）。
    """
    prev_chars = list(prev_characters or [])
    fixed_events = fixed_chars = 0
    unfixable: list[str] = []
    episodes: list[dict] = []
    for i, item in enumerate(raw.episodes or []):
        if not isinstance(item, dict):
            unfixable.append(f"episodes[{i}] 不是对象")
            continue
        ep = dict(item)
        for fld in ("logline", "conflict", "closing_hook"):
            ep[fld] = ep.get(fld) if isinstance(ep.get(fld), str) else ""
        raw_events = ep.get("key_events")
        events: list[str] = []
        if isinstance(raw_events, list):
            for ev in raw_events:
                text = _as_event_text(ev)
                if text:
                    events.append(text)
                    if not isinstance(ev, str):
                        fixed_events += 1
        if raw_events and not events:
            # 全是数字/无法还原的项：这一集无法抢救，交给纠偏重试
            unfixable.append(f"episodes[{i}].key_events 无法还原（{str(raw_events)[:40]}）")
        raw_chars = ep.get("characters")
        chars: list[str] = []
        if isinstance(raw_chars, list):
            one_based = _is_one_based(raw_chars, len(character_names))
            for ch in raw_chars:
                name = _map_character(ch, character_names, prev_chars,
                                      one_based=one_based)
                if name:
                    chars.append(name)
                    if not isinstance(ch, str):
                        fixed_chars += 1
        ep["key_events"] = events
        ep["characters"] = chars
        episodes.append(ep)
    trace = {
        "schema_salvaged": True,
        "fixed_key_events": fixed_events,
        "fixed_characters": fixed_chars,
        "unfixable": unfixable[:5],
        "episodes": len(episodes),
    }
    if unfixable:
        return None, trace
    try:
        batch = EpisodeOutlineBatch.model_validate(
            {"volume_seq": int(raw.volume_seq or 1), "episodes": episodes}
        )
    except Exception as e:  # noqa: BLE001  抢救后仍不合法 → 交纠偏
        trace["unfixable"] = [f"抢救后校验失败：{type(e).__name__}: {str(e)[:160]}"]
        return None, trace
    return batch, trace


async def generate_episode_outlines(
    llm, project: DramaProject, volume: DramaVolume, episodes: list[DramaEpisode],
    *, name_ctx: dict | None = None,
) -> EpisodeOutlineBatch:
    if name_ctx is None:
        name_ctx = await names_mod.load_name_context_for_project(str(project.id))
    size = _volume_size()
    first_ep = (int(volume.seq) - 1) * size + 1
    last_ep = first_ep + max(1, len(episodes)) - 1
    prompt = EPISODE_OUTLINE_PROMPT.format(
        seq=int(volume.seq),
        first_ep=first_ep,
        last_ep=last_ep,
        count=max(1, len(episodes)),
        outline_block=_outline_block(project, name_ctx),
        available_names_block=names_mod.available_names_block(name_ctx),
        volume_summary=(volume.summary or "")[:2000],
        characters_block=await _characters_block(project.id),
        prev_state=await _prev_volume_state(project.id, int(volume.seq)),
    )
    # W201 P0：角色名单（抢救数字数组时按序号映射回名字）
    character_names = [a.name for a in await _character_assets(project.id) if a.name]
    prev_characters: list[str] = []
    last: Exception | None = None
    correction = ""
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            # W188：集纲同样走统一预算（8000 会让多集批被截断）
            # W201 P0：先用宽松 schema 接住，再抢救形状（数字数组等）
            raw = await chat_structured_for_stage(
                stage="episode_outline", llm=llm,
                prompt=prompt + correction,
                schema=EpisodeOutlineRaw,
                system_prompt=EPISODE_OUTLINE_SYSTEM,
                temperature=0.6, max_retries=1, drama_id=project.id,
                owner_user_id=getattr(project, "owner_user_id", None),
            )
            result, trace = salvage_episode_outlines(
                raw, character_names=character_names,
                prev_characters=prev_characters,
            )
            if result is None:
                raise ValueError(
                    "集纲字段无法抢救："
                    + "；".join(trace.get("unfixable") or [])[:400]
                )
            if trace.get("fixed_key_events") or trace.get("fixed_characters"):
                logger.warning(
                    "[drama] 集纲 schema_salvaged 卷=%s fixed_events=%d "
                    "fixed_characters=%d（已可继续，不判死）",
                    volume.seq, trace.get("fixed_key_events"),
                    trace.get("fixed_characters"),
                )
            if any((ep.characters for ep in result.episodes)):
                prev_characters = list(result.episodes[-1].characters or [])
            result.volume_seq = int(volume.seq)
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            correction = _episode_outline_correction(e)
            if attempt >= len(_RETRY_DELAYS):
                break
            logger.warning("[drama] 集纲生成失败（第 %d 次重试）卷=%s: %s: %s",
                           attempt + 1, volume.seq, type(e).__name__, e)
            import asyncio
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"集纲生成失败：{type(last).__name__}: {last}")


async def _volume_row_id(s, drama_id: str, seq: int) -> str:
    """卷主键是字符串（不是自增 id），按 (drama_id, seq) 取真实 id。"""
    from sqlalchemy import select as _select
    row = (await s.execute(
        _select(DramaVolume.id).where(
            DramaVolume.drama_id == drama_id, DramaVolume.seq == int(seq),
        )
    )).scalar_one_or_none()
    return str(row or f"vol_missing_{seq}")


async def _character_assets(drama_id: str) -> list[DramaAsset]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            ).order_by(DramaAsset.id)
        )).scalars().all()
    return list(rows)


def _episode_outline_correction(err: Exception) -> str:
    """集纲字段级纠偏（沿用 outline 的通用解析，补集纲专属硬规则）。"""
    from .outline import _format_validation_issues

    issues = _format_validation_issues(err) or [f"- {str(err)[:300]}"]
    return (
        "\n\n【格式纠正：集纲字段不合法，请逐条修正后重新输出完整 JSON】\n"
        + "\n".join(issues[:10])
        + "\n硬规则：key_events 必须是中文字符串数组（禁止 0/1/2 之类的序号/数字），"
        "characters 必须是角色名单里的名字（禁止 0/1/2 或资产 id），"
        "每集必须有 logline/conflict/key_events/closing_hook/characters 五个字段。"
    )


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
        # W205：本卷每集集纲 AI 版本
        from .content_versions import record_ai_content
        for ep in episodes:
            try:
                await record_ai_content(
                    s, drama_id=drama_id, target_type="episode_outline",
                    target_id=ep.id,
                )
            except Exception as exc:  # noqa: BLE001  单集版本失败不拖垮整卷
                logger.warning("[drama] 集纲版本写入失败 ep=%s: %s: %s",
                               ep.id[:8], type(exc).__name__, exc)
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
    name_ctx = await names_mod.load_name_context_for_project(drama_id)
    prompt_chars = len(_outline_block(project, name_ctx)) + 800
    try:
        result = await generate_volume_plan(
            llm, project, int(target.seq), volumes, name_ctx=name_ctx,
        )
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
    name_ctx = await names_mod.load_name_context_for_project(drama_id)
    prompt_chars = 2000 + len(target.summary or "")
    batch: EpisodeOutlineBatch | None = None
    try:
        batch = await generate_episode_outlines(
            llm, project, target, vol_eps, name_ctx=name_ctx,
        )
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
            # W210：补主键（前端卷纲编辑按 id 定位）；seq 保留，旧客户端不受影响
            "id": v.id,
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

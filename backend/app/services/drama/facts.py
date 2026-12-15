"""事实库（W66 阶段 1）：粗粒度事实抽取、当前值维护、使用记录、集末状态快照。

设计约束（用户已定）：
- 粗粒度：每集 20–40 条事实，不做逐句引用；
- 抽取失败只 warning，不能让剧本任务失败；
- 事实用于剧本上下文包，`drama_facts` 存当前值，`drama_fact_usage` 存「哪集用了哪条事实的哪个值」。
"""
from __future__ import annotations

import logging

from sqlalchemy import delete, select

from ...db.models import DramaAsset, DramaEpisode, DramaFact, DramaFactUsage
from ...db.session import get_session_factory
from .prompts import FACT_PROMPT, FACT_SYSTEM
from .schemas import FACT_TYPES, FactExtractionResult
from .llm_budget import chat_structured_for_stage
from .usage import estimate_cost, record_usage
from .util import jload

logger = logging.getLogger(__name__)

FACT_PER_EPISODE_LIMIT = 40


def format_facts_block(facts: list[DramaFact]) -> str:
    if not facts:
        return "（事实库为空：本集是首次抽取，请建立基础事实）"
    lines = []
    for f in sorted(facts, key=lambda x: (x.fact_type or "", x.fact_key)):
        lines.append(
            f"- [{f.fact_type}] {f.fact_key} = {f.fact_value} "
            f"(首见第{f.first_episode_idx}集，更新于第{f.updated_episode_idx}集)"
        )
    return "\n".join(lines)


async def load_facts(drama_id: str) -> list[DramaFact]:
    factory = get_session_factory()
    async with factory() as s:
        return list((await s.execute(
            select(DramaFact).where(DramaFact.drama_id == drama_id)
        )).scalars().all())


async def _characters_block(drama_id: str) -> str:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaAsset).where(
                DramaAsset.drama_id == drama_id, DramaAsset.kind == "character",
            )
        )).scalars().all()
    return "、".join(a.name for a in rows) or "（无）"


def _script_excerpt(episode: DramaEpisode, result, limit: int = 6000) -> str:
    import json as _json

    if result is not None:
        raw = result.model_dump_json()
    else:
        raw = (episode.script_json or "") + (episode.scenes_json or "")
    return raw[:limit]


async def build_fact_prompt(drama_id: str, episode: DramaEpisode, result=None) -> str:
    facts = await load_facts(drama_id)
    chars = await _characters_block(drama_id)
    return FACT_PROMPT.format(
        facts_block=format_facts_block(facts),
        script_block=_script_excerpt(episode, result),
        characters_block=chars,
    )


async def extract_facts(llm, drama_id: str, episode: DramaEpisode, result=None) -> FactExtractionResult | None:
    """LLM 抽取事实；失败返回 None（调用方只 warning）。"""
    prompt = await build_fact_prompt(drama_id, episode, result)
    try:
        # W188：同样走统一预算（4000 会被长思考吃光 → 连续性总是 unknown）
        out = await chat_structured_for_stage(
            stage="facts", llm=llm, prompt=prompt, schema=FactExtractionResult,
            system_prompt=FACT_SYSTEM, temperature=0.2, max_retries=1,
            drama_id=drama_id, episode_id=str(getattr(episode, "id", "") or ""),
            owner_user_id=getattr(episode, "owner_user_id", None),
        )
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 事实抽取失败（不阻塞剧本）episode=%s: %s: %s",
                       episode.id[:8], type(e).__name__, e)
        return None


async def persist_facts(
    drama_id: str, episode_id: str, idx: int, extraction: FactExtractionResult | None,
    owner_user_id: int | None = None, *, prompt_chars: int = 0,
) -> dict:
    """写事实当前值 + 本集使用记录 + 集末状态快照（幂等：先清本集 usage 再写）。"""
    if extraction is None:
        return {"facts": 0, "usage": 0, "continuity": False}
    facts = [f for f in (extraction.facts or []) if (f.fact_key or "").strip()][:FACT_PER_EPISODE_LIMIT]
    if len(extraction.facts or []) > FACT_PER_EPISODE_LIMIT:
        logger.warning("[drama] 事实超量（%d > %d），已截断 episode=%s",
                       len(extraction.facts or []), FACT_PER_EPISODE_LIMIT, episode_id[:8])
    valid = [f for f in facts if f.fact_type in FACT_TYPES]

    factory = get_session_factory()
    async with factory() as s:
        await check_budget_for_facts(s, drama_id)
        existing = {
            f.fact_key: f for f in (await s.execute(
                select(DramaFact).where(DramaFact.drama_id == drama_id)
            )).scalars().all()
        }
        # 幂等：本集重跑时先清掉旧使用记录
        await s.execute(delete(DramaFactUsage).where(DramaFactUsage.episode_id == episode_id))
        usage_n = 0
        for item in valid:
            cur = existing.get(item.fact_key)
            if cur is None:
                cur = DramaFact(
                    drama_id=drama_id, fact_key=item.fact_key, fact_value=item.fact_value,
                    fact_type=item.fact_type, first_episode_idx=int(idx),
                    updated_episode_idx=int(idx),
                )
                s.add(cur)
                existing[item.fact_key] = cur
            else:
                if (cur.fact_value or "") != item.fact_value or cur.fact_type != item.fact_type:
                    cur.fact_value = item.fact_value
                    cur.fact_type = item.fact_type
                    cur.updated_episode_idx = int(idx)
            s.add(DramaFactUsage(
                episode_id=episode_id, fact_key=item.fact_key,
                fact_value_snapshot=item.fact_value,
            ))
            usage_n += 1

        episode = await s.get(DramaEpisode, episode_id)
        continuity_written = False
        if episode is not None and extraction.continuity_state is not None:
            import json as _json
            episode.continuity_state_json = _json.dumps(
                extraction.continuity_state or {}, ensure_ascii=False,
            )
            continuity_written = True
        if valid:
            cost = estimate_cost("llm", chars=max(1, prompt_chars))
            await record_usage(
                s, drama_id=drama_id, episode_id=episode_id, stage="facts", model="llm",
                kind="llm", calls=1, chars=max(1, prompt_chars), cost_cny=cost,
                owner_user_id=owner_user_id,
            )
        await s.commit()
    return {"facts": len(valid), "usage": usage_n, "continuity": continuity_written}


async def check_budget_for_facts(session, drama_id: str) -> None:
    """事实阶段也要受预算熔断约束（复用统一实现）。"""
    from .usage import check_budget
    await check_budget(session, drama_id)


async def update_episode_facts(
    llm, drama_id: str, episode_id: str, idx: int, result=None, *,
    owner_user_id: int | None = None,
) -> dict:
    """剧本生成后的后处理：抽取 → 落库。任何失败都只 warning。"""
    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
    if episode is None:
        return {"facts": 0, "usage": 0, "continuity": False, "error": "episode_missing"}
    try:
        prompt = await build_fact_prompt(drama_id, episode, result)
        extraction = await extract_facts(llm, drama_id, episode, result)
        if extraction is None:
            return {"facts": 0, "usage": 0, "continuity": False, "error": "extract_failed"}
        return await persist_facts(
            drama_id, episode_id, idx, extraction, owner_user_id,
            prompt_chars=len(prompt),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 事实落库失败（不阻塞剧本）episode=%s: %s: %s",
                       episode_id[:8], type(e).__name__, e)
        return {"facts": 0, "usage": 0, "continuity": False, "error": type(e).__name__}


async def load_continuity(episode: DramaEpisode | None) -> dict:
    if episode is None:
        return {}
    return jload(episode.continuity_state_json, {}) or {}
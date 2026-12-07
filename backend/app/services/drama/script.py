"""剧本阶段：每集一次 LLM 调用产出 ⑤（分场正文 + 逐镜分镜）（§8.1.5）。

- 输入：项目级四层压缩摘要（outline_json + drama_assets）+ 原著节选 + 集号 +
  前情摘要 + 上集钩子；
- 一次调用同时产出本集元信息（script_json）、分场正文（scenes_json）与逐镜分镜；
- 落库前做引用完整性 / 用户指定字段 / 分场分镜对应校验，失败整次生成失败（重试后抛错）。
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaAsset, DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from .prompts import CAMERA_MAP, EMOTION_MAP, SCRIPT_PROMPT, SCRIPT_SYSTEM
from .schemas import ScriptResult, script_max_shots, validate_script_result
from .usage import check_budget, estimate_cost, record_usage
from .util import jdump, jload

logger = logging.getLogger(__name__)

EMOTIONS = tuple(EMOTION_MAP.keys())
CAMERA_MOVES = tuple(CAMERA_MAP.keys())
_RETRY_DELAYS = (2.0, 8.0)


def _shot_count(duration_sec: int, shot_seconds: int, max_shots: int) -> int:
    return max(6, min(max_shots, round(duration_sec / max(1, shot_seconds))))


def _outline_block(project: DramaProject, outline: dict | None) -> str:
    data = outline if isinstance(outline, dict) else {}
    lines = [
        f"标题：{project.title or ''}",
        f"卖点：{project.logline or ''}",
        f"受众：{project.audience or ''}",
        f"题材：{project.genre_major or ''} / {project.genre_minor or ''}",
        f"视觉风格：{project.style or '2D国漫厚涂'}",
        f"故事简介：{data.get('synopsis') or project.theme or ''}",
        f"核心看点：{'；'.join(data.get('selling_points') or []) or '（未提供）'}",
        f"主角：{data.get('protagonist') or '（未提供）'}",
        f"主要阻力：{data.get('antagonist_force') or '（未提供）'}",
        f"题材与口味：{data.get('genre_taste') or ''}",
    ]
    return "\n".join(x for x in lines if x.strip())


def _key_note(asset: DramaAsset, idx: int) -> str:
    eps = jload(asset.key_episodes_json, [])
    if isinstance(eps, list) and idx in [int(x) for x in eps if str(x).isdigit()]:
        return "（本集为关键集，需体现弧光节点）"
    return ""


def _assets_block(
    characters: list[DramaAsset], scenes: list[DramaAsset], props: list[DramaAsset],
    current_idx: int,
) -> str:
    if not (characters or scenes or props):
        return "（项目级设定尚未生成；本次不得引用不存在的 id）"
    lines: list[str] = []
    for a in characters:
        p = jload(a.profile_json, {})
        lines.append(
            f"角色 id={a.id} 名称={a.name} 类型={a.role_type or p.get('role_type') or ''} "
            f"语言风格={p.get('speech_style', '')} 破绽={p.get('speech_flaw', '')} "
            f"被逼急={p.get('under_pressure', '')} 称呼规则={p.get('addressing_rules', '')} "
            f"记忆点={p.get('memory_hook', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])} "
            f"弧光={p.get('arc', '')} 作用={a.drama_function or p.get('drama_function', '')}"
            f"{_key_note(a, current_idx)}"
        )
    for a in scenes:
        p = jload(a.profile_json, {})
        lines.append(
            f"场景 id={a.id} 名称={a.name} 类型={a.role_type or p.get('scene_type') or ''} "
            f"戏剧作用={p.get('drama_function', '')} "
            f"空间限制={p.get('action_constraints', '')} "
            f"可复用位置={p.get('reusable_positions', '')} "
            f"外观锚={jload(a.desc_json, {}).get('locked_prompt', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])}"
            f"{_key_note(a, current_idx)}"
        )
    for a in props:
        p = jload(a.profile_json, {})
        lines.append(
            f"道具 id={a.id} 名称={a.name} 类型={a.role_type or p.get('prop_type') or ''} "
            f"戏剧作用={p.get('drama_function', '')} "
            f"使用边界={p.get('usage_boundary', '')} "
            f"外观锚={jload(a.desc_json, {}).get('locked_prompt', '')} "
            f"首出集={a.first_episode or 1} 关键集={jload(a.key_episodes_json, [])}"
            f"{_key_note(a, current_idx)}"
        )
    return "\n".join(lines)


def build_script_prompt(
    project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
) -> str:
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    max_shots = max(6, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))
    duration_sec = int(project.duration_target_sec or 90)
    source_block = ""
    if (project.script_source_text or "").strip():
        source = (project.script_source_text or "")[:20000]
        source_block = f"原著文本（节选，供改编参考，不得改写用户原文）：\n{source}\n"

    # 只在「首次出场 ≤ 本集」的资产里选，减少无关干扰；关键集提示在 _assets_block 标注
    def _eligible(items: list[DramaAsset]) -> list[DramaAsset]:
        return [a for a in items if int(a.first_episode or 1) <= idx]

    characters = _eligible(characters or [])
    scenes = _eligible(scenes or [])
    props = _eligible(props or [])

    return SCRIPT_PROMPT.format(
        idx=idx,
        outline_block=_outline_block(project, outline),
        assets_block=_assets_block(characters, scenes, props, idx),
        duration_sec=duration_sec,
        shot_seconds=shot_seconds,
        shot_count=_shot_count(duration_sec, shot_seconds, max_shots),
        max_shots=max_shots,
        prev_summary=prev_summary or "（第 1 集无前情摘要）",
        prev_hook=prev_hook or "（无）",
        source_block=source_block,
        emotions="、".join(EMOTIONS),
        camera_moves="、".join(CAMERA_MOVES),
    )


def _id_sets(
    characters: list[DramaAsset], scenes: list[DramaAsset], props: list[DramaAsset],
) -> tuple[set[int], set[int], set[int]]:
    return ({a.id for a in characters}, {a.id for a in scenes}, {a.id for a in props})


async def load_project_context(drama_id: str) -> dict:
    """读取 script 阶段所需的项目级设定（outline + 三类资产）。"""
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
    return {
        "outline": jload(project.outline_json, {}) if project is not None else {},
        "characters": [a for a in rows if a.kind == "character"],
        "scenes": [a for a in rows if a.kind == "scene"],
        "props": [a for a in rows if a.kind == "prop"],
    }


async def generate_script(
    llm, project: DramaProject, idx: int, prev_summary: str, *,
    outline: dict | None = None,
    characters: list[DramaAsset] | None = None,
    scenes: list[DramaAsset] | None = None,
    props: list[DramaAsset] | None = None,
    prev_hook: str = "",
) -> ScriptResult:
    """LLM 生成 ⑤；结构 / 引用完整性校验失败自动重试 2 次（2s/8s）。"""
    characters = characters or []
    scenes = scenes or []
    props = props or []
    prompt = build_script_prompt(
        project, idx, prev_summary, outline=outline,
        characters=characters, scenes=scenes, props=props, prev_hook=prev_hook,
    )
    max_shots = script_max_shots()
    char_ids, scene_ids, prop_ids = _id_sets(characters, scenes, props)
    last: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            result = await llm.chat_structured(
                prompt,
                ScriptResult,
                system_prompt=SCRIPT_SYSTEM,
                temperature=0.7,
                max_tokens=8000,
                max_retries=1,
            )
            result.idx = int(result.idx or idx)
            # 老项目没有项目级资产清单时无法做引用校验（API 层已拦截 script 提交）
            if char_ids or scene_ids or prop_ids:
                validate_script_result(
                    result,
                    idx=idx,
                    duration_target_sec=int(project.duration_target_sec or 90),
                    max_shots=max_shots,
                    character_ids=char_ids,
                    scene_ids=scene_ids,
                    prop_ids=prop_ids,
                )
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= len(_RETRY_DELAYS):
                break
            logger.warning("[drama] 剧本校验失败（第 %d 次重试）: %s", attempt + 1,
                           type(e).__name__)
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"剧本生成失败：{type(last).__name__}: {last}")


def speaker_binding_warnings(
    spec, scene_chars: dict[str, set[int]], scene_chars_by_asset: dict[int, set[int]],
) -> list[dict]:
    """说话人绑定校验：台词 speaker 必须在本镜 asset_ids 或所属场景 characters 中。

    旁白（speaker_asset_id=0）跳过。只标注、不阻断生成。
    """
    allowed: set[int] = set()
    for aid in (spec.asset_ids or []):
        try:
            allowed.add(int(aid))
        except (TypeError, ValueError):
            continue
    if spec.scene_no:
        allowed |= scene_chars.get(spec.scene_no, set())
    if spec.scene_asset_id is not None:
        allowed |= scene_chars_by_asset.get(int(spec.scene_asset_id), set())

    out: list[dict] = []
    for j, line in enumerate(spec.lines or []):
        try:
            spk = int(line.speaker_asset_id or 0)
        except (TypeError, ValueError):
            spk = 0
        if not spk or spk in allowed:
            continue
        out.append({
            "line_index": j,
            "speaker_asset_id": spk,
            "text": (line.text or "").strip()[:60],
            "note": "说话人不在本镜出场角色/所属场景角色中",
        })
    return out


async def persist_script(
    drama_id: str, owner_user_id: int | None, episode_id: str, result: ScriptResult,
) -> int:
    """整批落库：episode 元信息 + script_json / scenes_json + 整批替换分镜 + LLM 记账。"""
    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is None:
            raise ValueError("集不存在")
        await check_budget(s, drama_id)
        episode.title = (result.title or "")[:256]
        episode.synopsis = result.synopsis
        episode.prev_summary = result.prev_summary or None
        episode.script_json = jdump({
            "idx": int(result.idx),
            "genre_taste": result.genre_taste,
            "beats": result.beats,
            "atmosphere": result.atmosphere,
            "carry_over": result.carry_over,
            "hook": result.hook,
            "asset_refs": result.asset_refs.model_dump(),
            "target_duration_sec": int(result.target_duration_sec),
            "_sources": {
                "idx": "user",
                "target_duration_sec": "user",
                "genre_taste": "agent",
                "beats": "agent",
                "atmosphere": "agent",
                "carry_over": "agent",
                "hook": "agent",
                "asset_refs": "agent",
                "synopsis": "agent",
            },
        })
        episode.scenes_json = jdump([x.model_dump() for x in result.scenes])
        episode.status = "scripted"
        episode.error = None
        # 整批替换旧镜：先删后 flush，释放 (episode_id, idx) 唯一索引
        old = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        for shot in old:
            await s.delete(shot)
        await s.flush()
        scene_chars: dict[str, set[int]] = {}
        scene_chars_by_asset: dict[int, set[int]] = {}
        for block in result.scenes:
            chars = {int(x) for x in (block.characters or [])}
            if block.scene_no:
                scene_chars[block.scene_no] = chars
            if block.scene_asset_id is not None:
                scene_chars_by_asset[int(block.scene_asset_id)] = chars
        for i, spec in enumerate(result.shots, 1):
            warns = speaker_binding_warnings(spec, scene_chars, scene_chars_by_asset)
            if warns:
                logger.warning(
                    "[drama] 说话人绑定告警 episode=%s shot_idx=%d: %s",
                    episode_id[:8], i, warns,
                )
            s.add(DramaShot(
                owner_user_id=owner_user_id,
                drama_id=drama_id,
                episode_id=episode_id,
                idx=i,
                scene_no=spec.scene_no,
                scene_desc=(spec.scene_desc or "")[:1024],
                asset_ids_json=jdump(spec.asset_ids or []),
                scene_asset_id=spec.scene_asset_id,
                emotion=spec.emotion,
                camera_move=spec.camera_move,
                duration_sec=int(spec.duration_sec or 5),
                lines_json=jdump([line.model_dump() for line in spec.lines]),
                speaker_warn_json=jdump(warns),
                image_status="pending",
                audio_status="pending",
            ))
        episode.shots_version = int(episode.shots_version or 0) + 1
        raw = result.model_dump_json()
        cost = estimate_cost("llm", chars=len(raw))
        await record_usage(
            s, drama_id=drama_id, episode_id=episode_id, stage="script", model="llm",
            kind="llm", calls=1, chars=len(raw), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    return len(result.shots)


async def previous_hook(drama_id: str, idx: int) -> str:
    """上一集钩子（作为本集 carry_over 的依据，§8.1.9）。"""
    if idx <= 1:
        return ""
    factory = get_session_factory()
    async with factory() as s:
        prev = (await s.execute(
            select(DramaEpisode).where(
                DramaEpisode.drama_id == drama_id, DramaEpisode.idx == idx - 1,
            )
        )).scalar_one_or_none()
        if prev is None:
            return ""
        meta = jload(prev.script_json, {})
        return str(meta.get("hook") or "")


def outline_summary(project: DramaProject) -> str:
    """项目级四层是否已生成（供 API 依赖链校验复用）。"""
    return project.outline_json or ""

"""项目级四层设定生成：outline 阶段（§8.1.1–8.1.4 / §8.1.8）。

- 一次 LLM 调用产出 ①②③④，整体校验后落库；
- 资产按 `(drama_id, kind, name)` 业务键 upsert：已存在保留 id、只更新字段（id 稳定性）；
- `profile_json._locked_by_user` 中的字段重跑时跳过，不覆盖用户编辑；
- `voice_id` / `image_path` / `image_seed` / `status` 重跑不覆盖；
- `total_episodes` / `episode_duration_sec` 不向 LLM 索取，由代码从项目字段写入。
"""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import select

from ...db.models import DramaAsset, DramaProject
from ...db.session import get_session_factory
from . import names as names_mod
from .prompts import OUTLINE_SYSTEM, render_outline_prompt
from .schemas import (
    CharacterSpec,
    OutlineResult,
    PropSpec,
    SceneSpec,
    validate_outline_result,
)
from .llm_budget import chat_structured_for_stage
from .usage import check_budget, estimate_cost, record_usage
from .util import jdump, jload

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (2.0, 8.0)
_AGENT = "agent"
_USER = "user"

#: 重跑 outline 时永不覆盖的资产列（§8.1.8）
_NEVER_OVERWRITE = ("voice_id", "image_path", "image_seed", "status")


def creation_mode_of(project: DramaProject) -> str:
    return "adaptation" if (project.script_source_text or "").strip() else "original"


def build_outline_prompt(project: DramaProject, *,
                         used_names: list[str] | None = None,
                         name_ctx: dict | None = None) -> str:
    # W399：项目源字段里的占位符在进入 LLM 前按台账替换；未解析/跳过时清掉
    name_ctx = names_mod.resolve_name_ctx(project, name_ctx)
    fields = names_mod.render_project_fields(project, name_ctx)
    protagonist = jload(fields.get("protagonist_json") or "{}", {})
    if isinstance(protagonist, dict) and protagonist:
        protagonist_text = json.dumps(protagonist, ensure_ascii=False)[:2000]
    else:
        protagonist_text = "（未提供）"
    source_block = ""
    if (fields.get("script_source_text") or "").strip():
        source = (fields.get("script_source_text") or "")[:20000]
        source_block = f"\n原著文本（节选，改编依据，用户提供，不得改写事实）：\n{source}\n"
    # W375：生成侧注入「已用名清单」禁止与库内其它作品重名
    from .prompts import render_used_names_block

    used_names_block = render_used_names_block(list(used_names or []))
    available_names_block = names_mod.available_names_block(name_ctx)
    return render_outline_prompt(
        title=fields.get("title") or "",
        logline=fields.get("logline") or "",
        audience=project.audience or "男频",
        genre_major=project.genre_major or "",
        genre_minor=project.genre_minor or "",
        theme=fields.get("theme") or "",
        hook=fields.get("hook") or "",
        style=project.style or "2D国漫厚涂",
        episodes_target=int(project.episodes_target or 1),
        duration_target_sec=int(project.duration_target_sec or 90),
        creation_mode=creation_mode_of(project),
        protagonist=protagonist_text,
        source_block=source_block,
        used_names_block=used_names_block,
        available_names_block=available_names_block,
    )



def _format_validation_issues(err, result=None) -> list[str]:
    """把 pydantic ValidationError 拆成「字段路径 + 约束/实际值」的人读条目。

    不针对 memory_hook 写死：任何字段的校验失败都走同一条通道，将来新增约束
    也能自动带进纠偏提示（W188）。`result` 用于给 characters[i] 补上角色名。
    """
    from pydantic import ValidationError

    if not isinstance(err, ValidationError):
        text = str(err).strip()
        return [f"- {text[:300]}"] if text else []

    lines: list[str] = []
    for item in err.errors():
        loc = list(item.get("loc") or ())
        path = ""
        for part in loc:
            if isinstance(part, int):
                path += f"[{part}]"
            else:
                path = f"{path}.{part}" if path else str(part)
        msg = str(item.get("msg") or "").replace("Value error, ", "").strip()
        name = ""
        try:
            if len(loc) >= 2 and loc[0] == "characters" and result is not None:
                char = result.characters[int(loc[1])]
                name = f"（角色「{getattr(char, 'name', '')}」）"
        except (AttributeError, IndexError, TypeError, ValueError):
            name = ""
        lines.append(f"- {path}{name}：{msg}")
    return lines


def _field_level_correction(err, *, hard: bool, result=None) -> str:
    """字段级纠偏提示：追加在原 prompt 之后，不改动原 prompt。"""
    issues = _format_validation_issues(err, result)
    if not issues:
        return ""
    head = ("\n\n【第 2 次格式纠正：上一次仍不达标，请逐条核对下列字段】"
            if hard else
            "\n\n【格式纠正：下列字段不符合要求，请逐条修正后重新输出】")
    tail = (
        "\n请重新输出**完整** JSON（不要只给改动片段、不要解释、不要 markdown）。"
        "字数不足的字段请补足具体细节（服饰/动作/随身物/神情/记忆点等），"
        "不要用标点、重复字或不相关信息凑字数；不要降低其它字段的质量。"
    )
    return head + "\n" + "\n".join(issues) + tail


async def generate_outline(llm, project: DramaProject, *,
                           used_names: list[str] | None = None,
                           name_ctx: dict | None = None) -> OutlineResult:
    """LLM 生成四层设定；校验失败自动重试 2 次（2s/8s）。

    W375：`used_names` = 库内其它作品的已用专名清单（注入提示词，禁止重名）。
    """
    if name_ctx is None:
        name_ctx = await names_mod.load_name_context_for_project(str(project.id))
    prompt = build_outline_prompt(project, used_names=used_names, name_ctx=name_ctx)
    last: Exception | None = None
    correction = ""
    for attempt in range(len(_RETRY_DELAYS) + 1):
        result = None
        try:
            # W188：预算 32768（设置 DRAMA_LLM_MAX_TOKENS）+ 截断升档 65536；
            # 8000 会让长大纲被截断（实测 outline 3 次 finish_reason=length）。
            result = await chat_structured_for_stage(
                stage="outline",
                llm=llm,
                prompt=prompt + correction,
                schema=OutlineResult,
                system_prompt=OUTLINE_SYSTEM,
                temperature=0.6,
                max_retries=1,
                drama_id=project.id,
                owner_user_id=getattr(project, "owner_user_id", None),
            )
            validate_outline_result(result, project)
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            # W188：字段级纠偏——把「哪个字段、要求什么、上次多少」写进下一轮 prompt。
            # 质量门槛不动，让模型按提示重写；第 2 次重试时提示更硬。
            correction = _field_level_correction(
                e, hard=attempt >= 1, result=result,
            )
            if attempt >= len(_RETRY_DELAYS):
                break
            logger.warning(
                "[drama] outline 校验失败（第 %d 次重试，%s）: %s%s",
                attempt + 1, "字段级纠偏" if correction else "无纠偏信息",
                type(e).__name__,
                ("" if correction else f": {str(e)[:200]}"),
            )
            await asyncio.sleep(_RETRY_DELAYS[attempt])
    assert last is not None
    raise RuntimeError(f"大纲设定生成失败：{type(last).__name__}: {last}")


# ---------------------------------------------------------------------------
# 落库：业务键 upsert
# ---------------------------------------------------------------------------

def _character_profile(spec: CharacterSpec) -> dict:
    return {
        "profile": spec.profile,
        "tags": spec.tags,
        "speech_style": spec.speech_style,
        "speech_flaw": spec.speech_flaw,
        "memory_hook": spec.memory_hook,
        "arc": spec.arc,
        "under_pressure": spec.under_pressure,
        "addressing_rules": spec.addressing_rules,
        "first_episode": spec.first_episode,
        "key_episodes": spec.key_episodes,
    }


def _scene_profile(spec: SceneSpec) -> dict:
    return {
        "scene_type": spec.scene_type,
        "drama_function": spec.drama_function,
        "action_constraints": spec.action_constraints,
        "reusable_positions": spec.reusable_positions,
        "first_episode": spec.first_episode,
        "key_episodes": spec.key_episodes,
        "locked_prompt": spec.locked_prompt,
    }


def _prop_profile(spec: PropSpec) -> dict:
    return {
        "prop_type": spec.prop_type,
        "drama_function": spec.drama_function,
        "usage_boundary": spec.usage_boundary,
        "first_episode": spec.first_episode,
        "key_episodes": spec.key_episodes,
        "locked_prompt": spec.locked_prompt,
    }


def _merge_profile(old: dict, new: dict, locked: set[str]) -> dict:
    """合并设定：`_locked_by_user` 中的字段保留旧值（含旧来源标注）。"""
    merged = dict(old)
    old_sources = old.get("_sources") if isinstance(old.get("_sources"), dict) else {}
    new_sources = new.get("_sources") if isinstance(new.get("_sources"), dict) else {}
    sources = dict(old_sources)
    for key, value in new.items():
        if key in ("_sources", "_locked_by_user"):
            continue
        if key in locked:
            continue
        merged[key] = value
        if key in new_sources:
            sources[key] = new_sources[key]
    merged["_sources"] = sources
    merged["_locked_by_user"] = sorted(locked)
    return merged


def _apply_asset(
    asset: DramaAsset | None,
    *,
    drama_id: str,
    owner_user_id: int | None,
    kind: str,
    name: str,
    profile: dict,
    desc: dict,
    role_type: str | None,
    drama_function: str | None,
    gender: str | None,
    first_episode: int | None,
    key_episodes: list[int],
) -> DramaAsset:
    anchor = (profile.get("memory_hook") if kind == "character"
              else profile.get("locked_prompt")) or ""
    desc = dict(desc)
    if anchor:
        desc["locked_prompt"] = anchor

    if asset is None:
        return DramaAsset(
            owner_user_id=owner_user_id,
            drama_id=drama_id,
            kind=kind,
            name=name,
            gender=gender,
            role_type=role_type,
            drama_function=drama_function,
            profile_json=jdump(profile),
            desc_json=jdump(desc),
            first_episode=first_episode,
            key_episodes_json=jdump(key_episodes),
            status="draft",
        )

    old_profile = jload(asset.profile_json, {})
    locked = {
        str(x) for x in (old_profile.get("_locked_by_user") or [])
        if isinstance(x, str)
    }
    merged = _merge_profile(old_profile, profile, locked)
    asset.role_type = role_type or asset.role_type
    asset.drama_function = drama_function or asset.drama_function
    if kind == "character" and gender:
        asset.gender = gender
    asset.first_episode = first_episode if first_episode is not None else asset.first_episode
    asset.key_episodes_json = jdump(key_episodes)
    asset.profile_json = jdump(merged)

    old_desc = jload(asset.desc_json, {})
    new_desc = {k: v for k, v in old_desc.items()}
    # 出图文字锚：character 的 memory_hook 与场景/道具的 locked_prompt
    anchor_locked = "locked_prompt" in locked or (
        kind == "character" and "memory_hook" in locked
    )
    if not anchor_locked:
        anchor = (profile.get("memory_hook") if kind == "character"
                  else profile.get("locked_prompt")) or ""
        if anchor:
            new_desc["locked_prompt"] = anchor
    if "desc" in desc:
        new_desc["desc"] = desc["desc"]
    asset.desc_json = jdump(new_desc)
    return asset


async def persist_outline(
    drama_id: str, owner_user_id: int | None, project: DramaProject, result: OutlineResult,
) -> dict:
    """整体落库（一个事务）：outline_json + 三类资产 upsert + LLM 记账。"""
    factory = get_session_factory()
    async with factory() as s:
        await check_budget(s, drama_id)
        # W399：资产 profile_json.name_slot 记录该资产名对应的起名槽位
        slot_by_name = await names_mod.name_slot_by_name(s, project)
        rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
        by_key = {(a.kind, a.name): a for a in rows}

        counts = {"characters": 0, "scenes": 0, "props": 0}
        sources = {
            "synopsis": _AGENT, "selling_points": _AGENT, "protagonist": _AGENT,
            "antagonist_force": _AGENT, "genre_taste": _AGENT,
            "creation_mode": _USER, "source_note": _USER,
            "total_episodes": _USER, "episode_duration_sec": _USER,
        }

        for spec in result.characters:
            profile = _character_profile(spec)
            profile["role_type"] = spec.role_type
            profile["gender"] = spec.gender
            profile["drama_function"] = spec.drama_function
            profile["_sources"] = {k: _AGENT for k in (
                "profile", "tags", "speech_style", "speech_flaw", "memory_hook",
                "arc", "under_pressure", "addressing_rules", "role_type", "gender",
                "drama_function", "first_episode", "key_episodes",
            )}
            slot = slot_by_name.get(spec.name)
            if slot:
                profile["name_slot"] = slot
                profile["_sources"]["name_slot"] = _USER
            asset = _apply_asset(
                by_key.get(("character", spec.name)),
                drama_id=drama_id, owner_user_id=owner_user_id, kind="character",
                name=spec.name, profile=profile,
                desc={"desc": spec.profile}, role_type=spec.role_type,
                drama_function=spec.drama_function, gender=spec.gender,
                first_episode=spec.first_episode, key_episodes=spec.key_episodes,
            )
            if ("character", spec.name) not in by_key:
                s.add(asset)
                by_key[("character", spec.name)] = asset
            counts["characters"] += 1

        for spec in result.scenes:
            profile = _scene_profile(spec)
            profile["_sources"] = {k: _AGENT for k in profile}
            slot = slot_by_name.get(spec.name)
            if slot:
                profile["name_slot"] = slot
                profile["_sources"]["name_slot"] = _USER
            asset = _apply_asset(
                by_key.get(("scene", spec.name)),
                drama_id=drama_id, owner_user_id=owner_user_id, kind="scene",
                name=spec.name, profile=profile,
                desc={"desc": spec.drama_function}, role_type=spec.scene_type,
                drama_function=spec.drama_function, gender=None,
                first_episode=spec.first_episode, key_episodes=spec.key_episodes,
            )
            if ("scene", spec.name) not in by_key:
                s.add(asset)
                by_key[("scene", spec.name)] = asset
            counts["scenes"] += 1

        for spec in result.props:
            profile = _prop_profile(spec)
            profile["_sources"] = {k: _AGENT for k in profile}
            slot = slot_by_name.get(spec.name)
            if slot:
                profile["name_slot"] = slot
                profile["_sources"]["name_slot"] = _USER
            asset = _apply_asset(
                by_key.get(("prop", spec.name)),
                drama_id=drama_id, owner_user_id=owner_user_id, kind="prop",
                name=spec.name, profile=profile,
                desc={"desc": spec.drama_function}, role_type=spec.prop_type,
                drama_function=spec.drama_function, gender=None,
                first_episode=spec.first_episode, key_episodes=spec.key_episodes,
            )
            if ("prop", spec.name) not in by_key:
                s.add(asset)
                by_key[("prop", spec.name)] = asset
            counts["props"] += 1

        outline = result.outline
        project_row = await s.get(DramaProject, drama_id)
        if project_row is not None:
            project_row.outline_json = jdump({
                "synopsis": outline.synopsis,
                "selling_points": outline.selling_points,
                "protagonist": outline.protagonist,
                "antagonist_force": outline.antagonist_force,
                "genre_taste": outline.genre_taste,
                "creation_mode": outline.creation_mode,
                "source_note": outline.source_note,
                # 用户指定字段以项目列为准，LLM 不输出
                "total_episodes": int(project_row.episodes_target or 1),
                "episode_duration_sec": int(project_row.duration_target_sec or 90),
                "_sources": sources,
            })

        # W205：AI 落库同事务写内容版本（同 hash 幂等；人工锁定会抛 ContentLocked）
        from .content_versions import record_ai_content
        await record_ai_content(
            s, drama_id=drama_id, target_type="project_outline", target_id=drama_id,
        )
        raw = result.model_dump_json()
        cost = estimate_cost("llm", chars=len(raw))
        await record_usage(
            s, drama_id=drama_id, episode_id=None, stage="outline", model="llm",
            kind="llm", calls=1, chars=len(raw), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    logger.info("[drama] outline 落库 drama=%s characters=%d scenes=%d props=%d",
                drama_id[:8], counts["characters"], counts["scenes"], counts["props"])
    return counts

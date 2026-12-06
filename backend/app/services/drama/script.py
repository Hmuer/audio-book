"""剧本分镜：LLM 结构化输出 + Pydantic 校验 + 整批落库（§8.1）。"""
from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from ...core.config import settings
from ...db.models import DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from .prompts import CAMERA_MAP, EMOTION_MAP, SCRIPT_PROMPT, SCRIPT_SYSTEM

logger = logging.getLogger(__name__)

EMOTIONS = tuple(EMOTION_MAP.keys())
CAMERA_MOVES = tuple(CAMERA_MAP.keys())


class ShotLine(BaseModel):
    speaker_asset_id: int = 0  # 0=旁白
    text: str = ""
    emotion: str = "calm"


class ShotSpec(BaseModel):
    idx: int = 1
    scene_desc: str = ""
    asset_ids: list[int] = Field(default_factory=list)
    scene_asset_id: int | None = None
    emotion: str = "calm"
    camera_move: str = "static"
    duration_sec: int = 5
    lines: list[ShotLine] = Field(default_factory=list)

    @field_validator("emotion")
    @classmethod
    def _v_emotion(cls, v: str) -> str:
        v = (v or "calm").strip()
        if v not in EMOTIONS:
            raise ValueError(f"emotion 非法：{v}")
        return v

    @field_validator("camera_move")
    @classmethod
    def _v_camera(cls, v: str) -> str:
        v = (v or "static").strip()
        if v not in CAMERA_MOVES:
            raise ValueError(f"camera_move 非法：{v}")
        return v


class ScriptResult(BaseModel):
    title: str = ""
    synopsis: str = ""
    prev_summary: str = ""
    shots: list[ShotSpec] = Field(default_factory=list)


def _shot_count(duration_sec: int, shot_seconds: int, max_shots: int) -> int:
    return max(6, min(max_shots, round(duration_sec / max(1, shot_seconds))))


def build_script_prompt(project: DramaProject, idx: int, prev_summary: str) -> str:
    shot_seconds = max(1, int(settings.DRAMA_SHOT_SECONDS))
    max_shots = max(1, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))
    source_block = ""
    if (project.script_source_text or "").strip():
        source = (project.script_source_text or "")[:20000]
        source_block = f"\n原著文本（节选，供改编参考）：\n{source}\n"

    import json

    try:
        protagonist = json.loads(project.protagonist_json or "{}")
    except (TypeError, ValueError):
        protagonist = {}
    protagonist_text = json.dumps(protagonist, ensure_ascii=False)[:2000]

    return SCRIPT_PROMPT.format(
        title=project.title or "",
        logline=project.logline or "",
        audience=project.audience or "男频",
        genre_major=project.genre_major or "",
        genre_minor=project.genre_minor or "",
        theme=project.theme or "",
        hook=project.hook or "",
        protagonist=protagonist_text,
        style=project.style or "2D国漫厚涂",
        source_block=source_block,
        idx=idx,
        duration_sec=int(project.duration_target_sec or 90),
        shot_seconds=shot_seconds,
        shot_count=_shot_count(int(project.duration_target_sec or 90), shot_seconds, max_shots),
        max_shots=max_shots,
        prev_summary=prev_summary or "（第 1 集无前情摘要）",
        emotions="、".join(EMOTIONS),
        camera_moves="、".join(CAMERA_MOVES),
    )


async def generate_script(llm, project: DramaProject, idx: int, prev_summary: str) -> ScriptResult:
    """LLM 生成剧本分镜；校验失败自动重试 2 次（2s/8s）。"""
    prompt = build_script_prompt(project, idx, prev_summary)
    max_shots = max(1, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))
    last: Exception | None = None
    for attempt in range(3):
        try:
            result = await llm.chat_structured(
                prompt,
                ScriptResult,
                system_prompt=SCRIPT_SYSTEM,
                temperature=0.7,
                max_tokens=8000,
                max_retries=1,
            )
            if not result.shots:
                raise ValueError("分镜表为空")
            if len(result.shots) > max_shots:
                raise ValueError(f"镜数 {len(result.shots)} 超过上限 {max_shots}")
            if not result.title.strip():
                result.title = f"第 {idx} 集"
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= 2:
                break
            delay = (2.0, 8.0)[attempt]
            logger.warning("[drama] 剧本校验失败（第 %d 次重试）: %s", attempt + 1, type(e).__name__)
            await asyncio.sleep(delay)
    assert last is not None
    raise RuntimeError(f"剧本生成失败：{type(last).__name__}: {last}")


async def persist_script(
    drama_id: str, owner_user_id: int | None, episode_id: str, result: ScriptResult,
) -> int:
    """整批落库：更新 episode title/synopsis/prev_summary + 整批替换该集旧镜 + 记 LLM 成本。"""
    import json

    from .usage import estimate_cost, record_usage

    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is None:
            raise ValueError("集不存在")
        episode.title = (result.title or "")[:256]
        episode.synopsis = result.synopsis
        episode.prev_summary = result.prev_summary or None
        episode.status = "scripted"
        episode.error = None
        # 删除旧镜，整批替换
        old = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        for shot in old:
            await s.delete(shot)
        for spec in result.shots:
            s.add(DramaShot(
                owner_user_id=owner_user_id,
                drama_id=drama_id,
                episode_id=episode_id,
                idx=int(spec.idx),
                scene_desc=(spec.scene_desc or "")[:1024],
                asset_ids_json=json.dumps(spec.asset_ids or [], ensure_ascii=False),
                scene_asset_id=spec.scene_asset_id,
                emotion=spec.emotion,
                camera_move=spec.camera_move,
                duration_sec=int(spec.duration_sec or 5),
                lines_json=json.dumps(
                    [l.model_dump() for l in spec.lines], ensure_ascii=False,
                ),
                image_status="pending",
                audio_status="pending",
            ))
        episode.shots_version = int(episode.shots_version or 0) + 1
        cost = estimate_cost("llm", chars=len(result.model_dump_json()))
        await record_usage(
            s, drama_id=drama_id, episode_id=episode_id, stage="script", model="llm",
            kind="llm", calls=1, chars=len(result.model_dump_json()), cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    return len(result.shots)

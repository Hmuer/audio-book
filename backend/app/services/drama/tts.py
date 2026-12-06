"""配音：逐镜逐句 TTS + 拼接 + 响度（§8.4）。stale 镜优先，ready 跳过。"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select

from ...core.config import settings
from ...core.mp3_util import concat_mp3_files, make_silent_mp3, mp3_duration_ms
from ...db.models import DramaAsset, DramaEpisode, DramaShot
from ...db.session import get_session_factory
from .usage import check_budget, estimate_cost, record_usage
from .util import jload

logger = logging.getLogger(__name__)

_SENTENCE_GAP_MS = 250
_PARAGRAPH_GAP_MS = 1500


async def _voice_map(drama_id: str, narrator_voice_id: str | None) -> dict[int, str]:
    """asset_id → voice_id（0=旁白）。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(DramaAsset).where(DramaAsset.drama_id == drama_id))).scalars().all()
    mapping: dict[int, str] = {0: narrator_voice_id or ""}
    for a in rows:
        if a.kind == "character" and a.voice_id:
            mapping[a.id] = a.voice_id
    return mapping


async def synthesize_shot(
    drama_id: str, owner_user_id: int | None, shot_id: int,
    narrator_voice_id: str | None,
) -> None:
    """合成单镜音频：逐句 TTS + 句间静音 + 拼接。失败标 failed，不抛。"""
    from ...ai.factory import get_tts

    tts = get_tts()
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        voice_map = await _voice_map(drama_id, narrator_voice_id)
        lines = jload(shot.lines_json, []) or []
        await check_budget(s, drama_id)

    parts: list[bytes] = []
    total_chars = 0
    for i, line in enumerate(lines):
        text = (line.get("text") or "").strip()
        if not text:
            continue
        speaker = int(line.get("speaker_asset_id") or 0)
        voice_id = voice_map.get(speaker) or voice_map.get(0) or ""
        if not voice_id:
            raise RuntimeError(f"台词无可用音色（speaker_asset_id={speaker}），请先在设定页绑定角色音色")
        emotion = line.get("emotion") or "calm"
        try:
            mp3, _dur = await tts.synthesize_to_bytes(
                text, voice_id, emotion=emotion,
            )
        except Exception as e:  # noqa: BLE001
            await _mark_shot_audio_failed(shot_id, f"{type(e).__name__}: {e}")
            return
        parts.append(mp3)
        total_chars += len(text)
        if i < len(lines) - 1:
            parts.append(make_silent_mp3(_SENTENCE_GAP_MS))
    if not parts:
        await _mark_shot_audio_failed(shot_id, "该镜无台词")
        return

    merged = concat_mp3_files(*parts)
    base = Path(settings.DATA_DIR) / "drama" / drama_id / "audio"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"shot_{shot_id}.mp3"
    path.write_bytes(merged)
    duration_ms = mp3_duration_ms(merged)

    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        shot.audio_path = str(path)
        shot.audio_status = "ready"
        shot.error = None
        cost = estimate_cost("tts", chars=total_chars, calls=len(lines))
        await record_usage(
            s, drama_id=drama_id, episode_id=shot.episode_id, stage="tts", model="tts",
            kind="tts", calls=len(lines), chars=total_chars, cost_cny=cost,
            owner_user_id=owner_user_id,
        )
        await s.commit()
    logger.info("[drama] 分镜配音完成 shot=%s dur_ms=%s", shot_id, duration_ms)


async def _mark_shot_audio_failed(shot_id: int, error: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is not None:
            shot.audio_status = "failed"
            shot.error = (error or "")[:500]
            await s.commit()


async def generate_episode_tts(
    drama_id: str, owner_user_id: int | None, episode_id: str,
    narrator_voice_id: str | None,
) -> dict:
    """逐镜配音（stale/failed 优先，ready 跳过）；写回集时长与 voiced 状态。"""
    factory = get_session_factory()
    async with factory() as s:
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        await check_budget(s, drama_id)

    todo = [s for s in shots if s.audio_status in ("pending", "failed", "stale")]
    for shot in todo:
        await synthesize_shot(drama_id, owner_user_id, shot.id, narrator_voice_id)

    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        episode = await s.get(DramaEpisode, episode_id)
        total_sec = 0
        ready = 0
        failed = 0
        for x in latest:
            if x.audio_path and x.audio_status == "ready":
                try:
                    total_sec += round(mp3_duration_ms(Path(x.audio_path).read_bytes()) / 1000)
                except OSError:
                    pass
                ready += 1
            elif x.audio_status == "failed":
                failed += 1
        if episode is not None:
            episode.duration_actual_sec = total_sec or None
            if ready >= len(latest) - failed and failed == 0 and latest:
                episode.status = "voiced"
            episode.error = None
        await s.commit()
    return {"ready": ready, "failed": failed, "total": len(latest)}
